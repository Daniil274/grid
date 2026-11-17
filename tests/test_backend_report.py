"""The health report says which executor a tool will use, and why not the better one.

A tool with one executor has nothing to report. A tool with a chain must show
the chain as a call would find it: the chosen executor and a reason for each
one that stays unused. The report is advice, never a gate - a tool on a fallback
executor still works, and a broken report must not cost a run.
"""

import pytest

from core import tool_backends
from core.tool_backends import Backend
from core.tool_check import BackendChoice, backend_choices, backend_report, summarize_backends
from web_chat.views import backend_payload


def _native(problem=None):
    return Backend(tool="dummy", name="sqlite", kind="native", probe=lambda: problem)


def _external(problem=None):
    return Backend(tool="dummy", name="bd", kind="external", probe=lambda: problem)


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    monkeypatch.delenv(tool_backends.registry.PREFERENCE_ENV, raising=False)
    tool_backends.reset()
    yield
    tool_backends.reset()


def test_a_single_executor_is_not_a_choice():
    tool_backends.register(_native())
    assert backend_choices(["dummy"]) == []


def test_the_chain_names_the_chosen_executor_and_each_reason():
    tool_backends.register(_native(), _external("bd is not installed"))
    [choice] = backend_choices(["dummy"])
    assert (choice.tool, choice.chosen, choice.kind) == ("dummy", "sqlite", "native")
    assert choice.native is True
    assert choice.available == ("sqlite",)
    assert choice.order == ("sqlite", "bd")
    assert choice.reasons == {"bd": "bd is not installed"}
    assert "sqlite (native)" in choice.text()
    assert "bd is not installed" in choice.text()


def test_an_explicit_preference_shows_as_the_chosen_executor(monkeypatch):
    tool_backends.register(_native(), _external())
    monkeypatch.setenv(tool_backends.registry.PREFERENCE_ENV, "dummy:bd")
    [choice] = backend_choices(["dummy"])
    assert choice.chosen == "bd"
    assert choice.native is False


def test_no_working_executor_is_reported_rather_than_hidden():
    tool_backends.register(_native("sqlite3 is unavailable"), _external("bd is not installed"))
    [choice] = backend_choices(["dummy"])
    assert choice.chosen is None
    assert "no executor works here" in choice.text()
    assert "bd is not installed" in choice.text()


def test_tools_sharing_a_chain_read_as_one_line():
    first = Backend(tool="a", name="sqlite", kind="native", probe=lambda: None)
    second = Backend(tool="b", name="sqlite", kind="native", probe=lambda: None)
    tool_backends.register(
        first, second,
        Backend(tool="a", name="bd", kind="external", probe=lambda: "no bd"),
        Backend(tool="b", name="bd", kind="external", probe=lambda: "no bd"),
    )
    lines = summarize_backends(backend_choices(["a", "b"]))
    assert lines == ["tools a, b: sqlite (native) · not here: bd: no bd"]


def test_the_same_tool_named_by_two_agents_is_reported_once():
    tool_backends.register(_native(), _external())
    assert len(backend_choices(["dummy", "dummy"])) == 1


def test_a_system_report_reads_the_agents_it_is_given():
    tool_backends.register(_native(), _external())
    agent = type("Agent", (), {"tools": ["dummy"]})()
    config = type("Config", (), {"config": type("Grid", (), {"agents": {"main": agent}})()})()
    choices = backend_report(config)
    assert [choice.tool for choice in choices] == ["dummy"]
    assert backend_report(config, "main")[0].chosen == "sqlite"
    assert backend_report(config, "absent") == []


def test_a_choice_carries_the_executor_note():
    tool_backends.register(
        Backend(tool="dummy", name="sqlite", kind="native", probe=lambda: None, note="in-process"),
        _external("no bd"),
    )
    [choice] = backend_choices(["dummy"])
    assert choice.to_dict()["note"] == "in-process"
    assert "in-process" in choice.text()


def test_the_payload_survives_a_broken_report():
    def broken():
        raise RuntimeError("probe exploded")

    assert backend_payload(broken) == []


def test_the_payload_is_plain_json():
    tool_backends.register(_native(), _external("no bd"))
    payload = backend_payload(lambda: backend_choices(["dummy"]))
    assert payload[0]["tool"] == "dummy"
    assert payload[0]["chosen"] == "sqlite"
    assert payload[0]["reasons"] == {"bd": "no bd"}
    assert isinstance(backend_choices(["dummy"])[0], BackendChoice)
