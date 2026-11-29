"""The server's performance history: what it keeps, how it rolls up, what it flags.

Three things are covered here, each on its own terms:

- the collector: a request is one list append, a minute is one row, and a
  quarter of an hour is the roll-up of those rows (MAX for peaks, AVG for the
  base readings, SUM for the counters);
- the detector: a build that grew or slowed against the previous stable one,
  and an idle RSS that climbs while nothing runs;
- the API: the admin page's window and the trim button, which evicts, truncates
  the WALs and reports what it actually freed.
"""

import time

import pytest
from fastapi.testclient import TestClient

from tests.test_web_spaces import FakeSpace
from web_chat.accounts import passwords
from web_chat.accounts.http import SessionAuth
from web_chat.accounts.service import Accounts
from web_chat.accounts.store import AccountStore
from web_chat.perf_monitor import (
    PerfMonitor,
    classify_route,
)
from web_chat.server import WebChatServer
from web_chat.spaces import SpacePool

MIB = 1024 * 1024
PASSWORD = "correct horse battery"
SAME_SITE = {"Origin": "http://testserver"}


@pytest.fixture(autouse=True)
def cheap_hashing(monkeypatch):
    monkeypatch.setattr(passwords, "LOG2_N", 10)


def runtime_status(rss_mb=200, *, pss_mb=None, hot=2, known=10, sessions=3, db_mb=50, wal_mb=1, uptime=120):
    """A runtime status shaped like ``web_chat.server._runtime_status``."""
    return {
        "memory": {
            "rss": int(rss_mb * MIB),
            "pss": int((rss_mb if pss_mb is None else pss_mb) * MIB),
            "heap": {"fordblks": int(10 * MIB)},
        },
        "process": {"spaces": 1, "started_age_seconds": uptime},
        "spaces": [{"chats": {"chats_hot": hot, "chats_known": known}, "sessions": {"open": sessions}}],
        "database_bytes": {"total": int(db_mb * MIB), "wal": int(wal_mb * MIB)},
    }


def monitor(tmp_path, commit="aaaaaaa", instance="i-1", version="1.0"):
    return PerfMonitor(
        tmp_path / "perf_history.sqlite",
        build_info={"commit": commit, "version": version},
        instance_id=instance,
    )


def fill_minutes(perf, count, *, start, step=30, rss_mb=200, latency_ms=20.0, active_turns=0):
    """Record *count* minutes of one build, with the request that gives a latency."""
    rows = []
    for index in range(count):
        perf.record_request("GET", "/api/chat/conversations", latency_ms, 200)
        rows.append(perf.record_sample(runtime_status(rss_mb=rss_mb), active_turns=active_turns, now=start + index * step))
    return rows


# -- route classification ---------------------------------------------------------


@pytest.mark.parametrize(
    "method, path, basket",
    [
        ("GET", "/api/chat/conversations", "chat.list"),
        ("GET", "/api/chat/conversations/", "chat.list"),
        ("GET", "/api/chat/conversations/ctx-1", "chat.open"),
        ("GET", "/api/chat/conversations/ctx-1/messages/m-1/steps/s-1", "chat.step"),
        ("POST", "/api/chat/conversations/ctx-1/messages/m-1", "api.other"),
        ("GET", "/api/admin/server", "api.other"),
        ("GET", "/static/chat.js", None),
        ("GET", "/", None),
    ],
)
def test_routes_fall_into_canonical_baskets(method, path, basket):
    assert classify_route(method, path) == basket


def test_a_query_string_does_not_make_a_new_basket():
    assert classify_route("GET", "/api/chat/conversations?limit=20") == "chat.list"


# -- one minute -------------------------------------------------------------------


def test_a_minute_merges_latencies_and_counts_errors(tmp_path):
    perf = monitor(tmp_path)
    try:
        perf.record_request("GET", "/api/chat/conversations", 12.0, 200)
        perf.record_request("GET", "/api/chat/conversations", 30.0, 200)
        perf.record_request("GET", "/api/chat/conversations/ctx-1", 100.0, 500)
        perf.record_request("GET", "/api/admin/server", 5.0, 200)
        perf.record_loop_lag(2.0)
        perf.record_loop_lag(7.0)

        row = perf.record_sample(runtime_status(rss_mb=210), active_turns=0, now=1_000_000)

        assert row["chat_list_p50_ms"] == pytest.approx(21.0)
        assert row["chat_list_p95_ms"] >= 29.0
        assert row["chat_open_p95_ms"] == pytest.approx(100.0)
        assert row["chat_step_p95_ms"] is None  # no step read this minute
        assert (row["req_count"], row["error_count"]) == (4, 1)
        assert row["loop_lag_max_ms"] == pytest.approx(7.0)
        # Nothing ran: the reading is the floor a leak is measured from.
        assert row["idle_rss_bytes"] == int(210 * MIB)
        assert row["chats_hot"] == 2 and row["sessions_open"] == 3
    finally:
        perf.close()


def test_a_busy_minute_keeps_the_last_idle_reading(tmp_path):
    perf = monitor(tmp_path)
    try:
        perf.record_sample(runtime_status(rss_mb=200), active_turns=0, now=1_000_000)
        row = perf.record_sample(runtime_status(rss_mb=260), active_turns=2, now=1_000_060)

        assert row["rss_bytes"] == int(260 * MIB)
        assert row["idle_rss_bytes"] == int(200 * MIB)  # carried over from the idle minute
    finally:
        perf.close()


# -- rollup -----------------------------------------------------------------------


def test_a_quarter_hour_rolls_up_its_minutes(tmp_path):
    perf = monitor(tmp_path)
    try:
        bucket = 1_000_000 // 900 * 900
        perf.record_request("GET", "/api/chat/conversations", 10.0, 200)
        perf.record_sample(runtime_status(rss_mb=100, hot=2), now=bucket + 10)
        perf.record_request("GET", "/api/chat/conversations", 30.0, 500)
        perf.record_sample(runtime_status(rss_mb=300, hot=4), now=bucket + 20)
        perf.record_request("GET", "/api/chat/conversations", 20.0, 200)
        perf.record_sample(runtime_status(rss_mb=200, hot=6), now=bucket + 30)

        with perf._lock:
            rolled = perf._db.execute(
                "SELECT * FROM perf_samples_15m WHERE ts = ?", (bucket,)
            ).fetchone()

        assert rolled is not None
        # SUM of the counters, MAX of the peaks, AVG of the base readings.
        assert (rolled["req_count"], rolled["error_count"]) == (3, 1)
        assert rolled["rss_bytes"] == int(300 * MIB)
        assert rolled["pss_bytes"] == int(300 * MIB)
        assert rolled["chats_hot"] == pytest.approx((2 + 4 + 6) / 3)
    finally:
        perf.close()


def test_a_wide_window_does_not_count_the_filling_quarter_twice(tmp_path):
    """The quarter that holds "now" is in both tables; the page must see it once."""
    perf = monitor(tmp_path)
    try:
        now = 1_000_000.0
        bucket = int(now) // 900 * 900
        fill_minutes(perf, 2, start=bucket - 900 + 5, step=10)  # a finished quarter
        fill_minutes(perf, 3, start=bucket + 5, step=10)  # the one still filling

        rows = perf._fetched_rows("7d", None, 0, now=bucket + 30)

        # Both quarters' requests, each counted once: the finished one from its
        # rollup, the filling one from its minutes.
        assert sum(int(row["req_count"] or 0) for row in rows) == 5
        stamps = [int(row["ts"]) for row in rows]
        assert stamps == sorted(stamps), stamps
        assert bucket not in stamps, "the partial rollup is drawn beside its own minutes"
    finally:
        perf.close()


def test_the_rollup_is_idempotent(tmp_path):
    perf = monitor(tmp_path)
    try:
        bucket = 1_000_000 // 900 * 900
        fill_minutes(perf, 2, start=bucket + 5)
        perf.rollup(now=bucket + 5)
        perf.rollup(now=bucket + 5)
        with perf._lock:
            count = perf._db.execute(
                "SELECT COUNT(*) AS n FROM perf_samples_15m WHERE ts = ?", (bucket,)
            ).fetchone()["n"]
        assert count == 1
    finally:
        perf.close()


# -- start markers ----------------------------------------------------------------


def test_a_new_build_is_a_deploy(tmp_path):
    first = monitor(tmp_path, commit="aaaaaaa", instance="i-1")
    first.record_sample(runtime_status(), now=time.time())
    first.close()

    second = monitor(tmp_path, commit="bbbbbbb", instance="i-2")
    try:
        events = second._events(0)
        assert [event["kind"] for event in events] == ["deploy"]
        assert "aaaaaaa" in events[0]["title"] and "bbbbbbb" in events[0]["title"]
    finally:
        second.close()


def test_a_new_instance_is_a_restart_and_counts_it(tmp_path):
    first = monitor(tmp_path, commit="aaaaaaa", instance="i-1")
    first.record_sample(runtime_status(), now=time.time())
    first.close()

    third = monitor(tmp_path, commit="aaaaaaa", instance="i-2")
    try:
        restarts = third._build_rows()
        assert restarts[0]["build_commit"] == "aaaaaaa"
        assert restarts[0]["restarts"] == 1
        assert any(event["kind"] == "restart" for event in third._events(0))
    finally:
        third.close()


# -- the detector -----------------------------------------------------------------


def test_a_build_that_grew_and_slowed_is_a_regression(tmp_path):
    before = monitor(tmp_path, commit="aaaaaaa", instance="i-a")
    fill_minutes(before, 3, start=1_000_000, rss_mb=200, latency_ms=20.0)
    before.close()

    after = monitor(tmp_path, commit="bbbbbbb", instance="i-b")
    try:
        fill_minutes(after, 3, start=1_000_500, rss_mb=400, latency_ms=60.0)

        health = after.evaluate_health(now=1_000_600)

        assert health["status"] == "regression"
        assert health["baseline_commit"] == "aaaaaaa"
        metrics = {reg["metric"] for reg in health["regressions"]}
        assert "idle_rss" in metrics
        assert "chat_list_p95_ms" in metrics
        memory = next(reg for reg in health["regressions"] if reg["metric"] == "idle_rss")
        assert memory["ratio"] == pytest.approx(2.0)
    finally:
        after.close()


def test_a_build_that_held_steady_is_healthy(tmp_path):
    before = monitor(tmp_path, commit="aaaaaaa", instance="i-a")
    fill_minutes(before, 3, start=1_000_000)
    before.close()

    after = monitor(tmp_path, commit="bbbbbbb", instance="i-b")
    try:
        fill_minutes(after, 3, start=1_000_500)

        health = after.evaluate_health(now=1_000_600)

        assert health["status"] == "ok"
        assert health["regressions"] == []
    finally:
        after.close()


def test_a_climbing_idle_rss_is_a_drift(tmp_path):
    perf = monitor(tmp_path, commit="aaaaaaa", instance="i-leak")
    try:
        start = int(time.time()) - 3600
        for index in range(7):
            perf.record_sample(
                runtime_status(rss_mb=200 + index * 10), active_turns=0, now=start + index * 300,
            )

        health = perf.evaluate_health(now=start + 1800)

        assert health["status"] == "warn"
        assert health["memory_slope_mb_h"] == pytest.approx(120.0, rel=0.05)
        assert health["regressions"][0]["kind"] == "memory_drift"
    finally:
        perf.close()


def test_more_hot_chats_explain_a_rise_so_it_is_not_a_leak(tmp_path):
    perf = monitor(tmp_path, commit="aaaaaaa", instance="i-busy")
    try:
        start = int(time.time()) - 3600
        for index in range(7):
            perf.record_sample(
                runtime_status(rss_mb=200 + index * 10, hot=index),
                active_turns=0, now=start + index * 300,
            )

        health = perf.evaluate_health(now=start + 1800)

        assert health["memory_slope_mb_h"] == pytest.approx(0.0)
        assert not any(reg["kind"] == "memory_drift" for reg in health["regressions"])
    finally:
        perf.close()


# -- the ring ---------------------------------------------------------------------


def test_the_ring_forgets_what_fell_out_of_the_window(tmp_path):
    perf = monitor(tmp_path)
    try:
        now = int(time.time())
        perf.record_sample(runtime_status(), now=now - 25 * 3600)  # a minute older than a day
        perf.record_sample(runtime_status(), now=now)

        with perf._lock:
            count = perf._db.execute("SELECT COUNT(*) AS n FROM perf_samples_1m").fetchone()["n"]

        assert count == 1
    finally:
        perf.close()

    # The quarter-hour table keeps thirty days and drops the rest.
    perf = monitor(tmp_path / "quarter")
    try:
        now = int(time.time())
        perf.record_sample(runtime_status(), now=now - 31 * 86400)
        perf.record_sample(runtime_status(), now=now)
        with perf._lock:
            count = perf._db.execute("SELECT COUNT(*) AS n FROM perf_samples_15m").fetchone()["n"]
        assert count == 1
    finally:
        perf.close()


def test_an_empty_window_takes_a_fresh_sample(tmp_path):
    perf = monitor(tmp_path)
    try:
        payload = perf.query("24h", runtime_status(rss_mb=205), active_turns=0)
        assert payload["series"]["rss_mb"], "the page must have a point right after a restart"
        assert payload["series"]["rss_mb"][-1]["v"] == pytest.approx(205.0)
    finally:
        perf.close()


def test_events_carry_their_kind_and_time(tmp_path):
    perf = monitor(tmp_path)
    try:
        perf.record_event("trim", "Memory trimmed", "freed 4 MiB")
        events = perf.query("1h", runtime_status(), 0)["events"]
        assert events[-1]["kind"] == "trim"
        assert events[-1]["title"] == "Memory trimmed"
    finally:
        perf.close()


# -- the API ----------------------------------------------------------------------


def admin_client(tmp_path, role="admin"):
    store = AccountStore(tmp_path / "accounts.db")
    accounts = Accounts(store)
    accounts.create_user(role, PASSWORD, role=role)
    server = WebChatServer(
        _Deployment(), SpacePool(FakeSpace), auth=SessionAuth(accounts), warm_user=None,
        trusted_hosts=("testserver",), perf_path=tmp_path / "perf_history.sqlite",
    )
    client = TestClient(server.app, headers=SAME_SITE)
    response = client.post("/api/auth/login", json={"username": role, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return server, client, store


class _Deployment:
    """A server with accounts reads nothing of the deployment until a space is built."""


def test_the_history_endpoint_answers_a_window(tmp_path):
    server, client, store = admin_client(tmp_path)
    try:
        response = client.get("/api/admin/perf", params={"window": "24h"})

        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["window"] == "24h"
        assert set(payload) >= {"current_build", "health", "kpis", "series", "events", "builds", "runtime"}
        assert payload["health"]["status"] in {"ok", "warn", "regression"}
        assert payload["series"]["rss_mb"], "the first read samples the process"
        assert payload["kpis"]["rss_mb"] is not None
    finally:
        store.close()


def test_a_non_admin_cannot_read_the_history(tmp_path):
    server, client, store = admin_client(tmp_path, role="user")
    try:
        response = client.get("/api/admin/perf")
        assert response.status_code == 403
    finally:
        store.close()


def test_trim_returns_what_it_freed_and_records_the_marker(tmp_path):
    server, client, store = admin_client(tmp_path)
    try:
        response = client.post("/api/admin/perf/trim")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["ok"] is True
        assert set(body) >= {"rss_before", "rss_after", "freed_bytes", "runtime", "perf"}
        assert body["freed_bytes"] >= 0
        kinds = [event["kind"] for event in body["perf"]["events"]]
        assert "trim" in kinds
    finally:
        store.close()
