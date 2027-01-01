"""Review agents: a workbench per review, one turn at a time, proposals written only there."""

import asyncio
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.managers.project_tools_loader import ProjectToolsLoader
from schemas.schemas import ReviewPolicy
from utils.path_utils import factory_path_context
from web_chat.review.agents import CONVERSATION, DEFAULT_FIRST_REQUEST as FIRST_REQUEST, AnalysisBusy, ReviewAgents
from web_chat.review.store import Review, ReviewStore
from web_chat.review.workbench import Workbench

ROOT = Path(__file__).resolve().parent.parent
EVIDENCE = {
    "grid": {"commit": None, "changed": False},
    "target": {"context_id": "ctx-1", "message_id": "m2", "system": "engineering", "agent": "coder"},
    "conversation": {"title": "files", "messages": [
        {"role": "user", "content": "list the files"},
        {"role": "assistant", "agent": "coder", "content": "done: a.txt"},
    ]},
    "turn": {"steps": [{"kind": "tool", "title": "bash_tool", "body": "ls"}], "executions": []},
    "model_context": {"assembly": None, "instructions": None, "note": "Recorded for the latest answer only."},
    "agent_session": {"session_id": "agent_coder_ctx-1", "items": [{"role": "user", "content": "list the files"}]},
    "config": {"system": "engineering", "agent": {"name": "Coder", "tools": ["bash_tool"]}, "tools": {}, "models": {}},
}


def _review(review_id="r1", status="new") -> Review:
    return Review(
        id=review_id, created_at=1.0, user_id="u" * 32, username="alice", context_id="ctx-1", message_id="m2",
        system="engineering", agent="coder", note="it listed the wrong files", status=status, origin="user",
    )


# -- workbench ------------------------------------------------------------------------
def test_the_workbench_lays_out_the_evidence_to_read(tmp_path):
    bench = Workbench(tmp_path / "work" / "r1")

    bench.prepare(_review().to_dict(), EVIDENCE)

    case = bench.root / "case"
    assert "it listed the wrong files" in (case / "README.md").read_text(encoding="utf-8")
    conversation = (case / "conversation.md").read_text(encoding="utf-8")
    assert "## conversation#1 · assistant · coder  ← the reported answer" in conversation
    assert json.loads((case / "steps.json").read_text(encoding="utf-8"))[0]["title"] == "bash_tool"
    assert "latest answer only" in (case / "model_context.md").read_text(encoding="utf-8")
    assert (bench.root / "source" / "apps" / "web_chat" / "server.py").exists()
    assert "runs now" in (bench.root / "source" / "SOURCE.md").read_text(encoding="utf-8")
    assert not list((bench.root / "source").rglob("*.wav")) and not list((bench.root / "source").rglob("__pycache__"))


def test_one_unreadable_file_does_not_cost_the_review_its_source(tmp_path, monkeypatch):
    """A file the server cannot open is left out and counted, never fatal."""
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root reads a mode-000 file, so nothing is unreadable here")
    from web_chat.review import workbench as module

    repo = tmp_path / "repo"
    core = repo / "src" / "grid" / "core"
    core.mkdir(parents=True)
    (core / "kept.py").write_text("x = 1\n", encoding="utf-8")
    closed = core / "closed.yaml"
    closed.write_text("secret: 1\n", encoding="utf-8")
    closed.chmod(0o000)
    monkeypatch.setattr(module, "PROJECT_ROOT", repo)

    target = tmp_path / "out" / "source"
    note = module._write_source(target, None)

    assert (target / "src" / "grid" / "core" / "kept.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (target / "src" / "grid" / "core" / "closed.yaml").exists()
    assert "1 file(s) could not be read" in note


def test_the_source_is_the_answers_commit_when_the_checkout_has_it(tmp_path):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    if not head:
        pytest.skip("not a git checkout")
    bench = Workbench(tmp_path / "w")

    bench.prepare(_review().to_dict(), {**EVIDENCE, "grid": {"commit": head}})

    assert f"commit {head}" in (bench.root / "source" / "SOURCE.md").read_text(encoding="utf-8")
    assert (bench.root / "source" / "routing.yaml").exists()


def test_a_malformed_proposal_file_is_skipped(tmp_path):
    bench = Workbench(tmp_path / "w")
    bench.proposals_dir.mkdir(parents=True)
    (bench.proposals_dir / "1.json").write_text('{"title": "fix it"}', encoding="utf-8")
    (bench.proposals_dir / "2.json").write_text("not json", encoding="utf-8")

    assert bench.proposals() == [{"id": "1", "title": "fix it", "task": None}]


def test_a_page_report_workbench_names_the_page_not_an_answer(tmp_path):
    general = {
        **EVIDENCE,
        "kind": "general",
        "target": {"context_id": "", "message_id": "", "system": None, "agent": None, "turn_id": None},
        "client": {"page": "/grid/?project=1", "title": "Grid Chat"},
    }
    review = Review(
        id="r1", created_at=1.0, user_id="u" * 32, username="alice", context_id="", message_id="",
        system="/grid/?project=1", agent="", note="the site is slow", status="new", origin="user",
    )
    bench = Workbench(tmp_path / "work" / "r1")

    bench.prepare(review.to_dict(), general)

    readme = (bench.root / "README.md").read_text(encoding="utf-8")
    assert "report filed from /grid/?project=1" in readme and "None's answer" not in readme
    case = (bench.root / "case" / "README.md").read_text(encoding="utf-8")
    assert "page title: Grid Chat" in case and "proxy" in case


# -- turns ------------------------------------------------------------------------------
class FakeFactory:
    """Answers like the reviewer would: a message, and a proposal in the workbench."""

    def __init__(self, bench, manager, release=None):
        self.bench, self.manager, self.release = bench, manager, release
        self.asked, self.closed = [], False

    async def run_agent(self, agent, message, context_id, **kwargs):
        self.asked.append((agent, message, context_id))
        if self.release is not None:
            await self.release.wait()
        self.manager.activate_context(context_id)
        self.manager.add_message("user", message)
        self.manager.add_message("assistant", "The engineer read the wrong directory.")
        self.bench.proposals_dir.mkdir(exist_ok=True)
        (self.bench.proposals_dir / "p1.json").write_text(json.dumps({"title": "Say which directory"}), encoding="utf-8")
        return "done"

    async def cleanup(self):
        self.closed = True


def _agents(tmp_path, factories, release=None):
    store = ReviewStore(tmp_path / "reviews")
    store.add(_review(), EVIDENCE)

    def build(bench, manager):
        factory = FakeFactory(bench, manager, release)
        factories.append(factory)
        return factory

    return store, ReviewAgents(store, tmp_path / "reviews", build_factory=build)


async def _finish(agents, review_id="r1"):
    await asyncio.gather(agents._turns[review_id])


async def test_the_policy_names_the_opening_message_of_a_filed_review(tmp_path):
    factories = []
    store = ReviewStore(tmp_path / "reviews")
    store.add(_review(), EVIDENCE)

    def build(bench, manager):
        factory = FakeFactory(bench, manager)
        factories.append(factory)
        return factory

    agents = ReviewAgents(
        store, tmp_path / "reviews",
        policy=lambda: ReviewPolicy(first_request="Разбери жалобу со страницы."),
        build_factory=build,
    )

    await agents.ask("r1")
    await _finish(agents)

    assert factories[0].asked[0][1] == "Разбери жалобу со страницы."


async def test_the_first_turn_reviews_the_case_and_records_proposals(tmp_path):
    factories = []
    store, agents = _agents(tmp_path, factories)

    await agents.ask("r1")
    assert store.get("r1").status == "in_review"
    await _finish(agents)

    [factory] = factories
    assert factory.asked == [("reviewer", FIRST_REQUEST, CONVERSATION)] and factory.closed
    state = agents.state("r1")
    assert [m["content"] for m in state["messages"]] == [FIRST_REQUEST, "The engineer read the wrong directory."]
    assert state["proposals"][0]["title"] == "Say which directory" and not state["running"]
    assert store.get("r1").status == "proposed"


async def test_one_turn_runs_at_a_time_per_review(tmp_path):
    release = asyncio.Event()
    store, agents = _agents(tmp_path, [], release)

    await agents.ask("r1", "why?")
    with pytest.raises(AnalysisBusy):
        await agents.ask("r1", "and?")
    assert agents.state("r1")["running"]
    release.set()
    await _finish(agents)


async def test_a_failed_turn_is_reported_not_raised(tmp_path):
    store, agents = _agents(tmp_path, [])

    class Broken(FakeFactory):
        async def run_agent(self, agent, message, context_id, **kwargs):
            raise RuntimeError("the model is down")

    agents._build_factory = lambda bench, manager: Broken(bench, manager)
    await agents.ask("r1")
    await _finish(agents)

    assert agents.state("r1")["error"] == "RuntimeError: the model is down"
    assert store.get("r1").status == "in_review"


async def test_an_unknown_review_is_refused(tmp_path):
    _, agents = _agents(tmp_path, [])

    with pytest.raises(LookupError):
        await agents.ask("nope")


async def test_interrupted_result_is_visible_as_an_error(tmp_path):
    from core.interruption import Interruption, StopReason
    store, agents = _agents(tmp_path, [])

    class Interrupted(FakeFactory):
        async def run_agent(self, agent, message, context_id, **kwargs):
            assert kwargs["stream"] is True
            observer = kwargs["stream_observer"]
            observer.handle_event(SimpleNamespace(name="tool_called", item=SimpleNamespace(
                raw_item={"name": "read_file"}, type="tool_call_item")), agent_key=agent)
            stop = Interruption(reason=StopReason.ERROR, task=message, agent=agent, detail="No final report")
            self.manager.activate_context(context_id)
            self.manager.add_message("assistant", stop.summary(), metadata=stop.message_metadata(context_id=context_id, turn_id=None))
            return stop.summary()

    agents._build_factory = lambda bench, manager: Interrupted(bench, manager)
    await agents.ask("r1")
    await _finish(agents)
    state = agents.state("r1")
    assert "No final report" in state["error"]
    assert state["progress"]["tool_calls"] == 1
    assert "read_file" in state["progress"]["last_event"]
    assert store.get("r1").status == "in_review"


# -- the proposal tool ------------------------------------------------------------------
def _propose_change():
    loader = ProjectToolsLoader(str(ROOT / "examples" / "context-review"), "tools")
    return loader.load_project_tools()["propose_change"]


async def _propose(tool, workdir, **args):
    factory = SimpleNamespace(config=SimpleNamespace(get_working_directory=lambda: str(workdir)), container_id=None)
    with factory_path_context(factory):
        return await tool.on_invoke_tool(None, json.dumps(args))


async def test_a_proposal_is_written_into_the_workbench_only(tmp_path):
    tool = _propose_change()
    diff = "--- a/examples/coder/config.yaml\n+++ b/examples/coder/config.yaml\n@@ -1 +1 @@\n-a\n+b\n"

    answer = await _propose(
        tool, tmp_path, title="Say which directory", cause="prompt", summary="It guessed.",
        evidence=["steps#0"], change=diff, scenario="ask again", confidence="high",
    )

    assert answer.startswith("✅")
    [written] = (tmp_path / "proposals").glob("*.json")
    assert json.loads(written.read_text(encoding="utf-8"))["change"] == diff.strip()


@pytest.mark.parametrize(
    "changes,problem",
    [
        ({"cause": "vibes"}, "cause must be one of"),
        ({"evidence": []}, "evidence needs"),
        ({"change": "--- a/../../etc/passwd\n+++ b/../../etc/passwd\n"}, "must stay inside source/"),
        ({"change": "just words"}, "must be a unified diff"),
    ],
)
async def test_a_malformed_proposal_is_refused(tmp_path, changes, problem):
    args = {"title": "t", "cause": "prompt", "summary": "s", "evidence": ["steps#0"], **changes}

    answer = await _propose(_propose_change(), tmp_path, **args)

    assert answer.startswith("❌") and problem in answer
    assert not (tmp_path / "proposals").exists()


# -- the system ---------------------------------------------------------------------
async def test_the_context_review_system_builds_its_agents(tmp_path, monkeypatch):
    from core.agent_factory import AgentFactory
    from core.config.config import Config
    from core.context import ContextManager
    from tools.function_tools import resolve_tool
    from web_chat.review.agents import CONFIG_PATH

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    config = Config(str(CONFIG_PATH), str(tmp_path))
    for agent in config.config.agents.values():
        for name in agent.tools:
            tool = config.get_tool(name)
            if tool.type == "function":
                assert resolve_tool(name, config.project_tools_loader) is not None, name
    # Nothing that runs code, fetches or reaches outside the workbench: the two
    # tools that write (a proposal, the preliminary report) write inside it, and
    # read_recent_logs only reads the server's log tail, secrets scrubbed.
    granted = {name for agent in config.config.agents.values() for name in agent.tools}
    assert granted == {
        "file_read", "file_list", "file_search", "file_content_search",
        "propose_change", "save_triage_report", "read_recent_logs", "call_proposer",
    }

    factory = AgentFactory(
        config=config, working_directory=str(tmp_path),
        context_manager=ContextManager(persist_path=str(tmp_path / "c.json")),
        session_db_path=str(tmp_path / "s.db"), logs_directory=str(tmp_path / "logs"),
    )
    try:
        for key in ("reviewer", "proposer"):
            agent = await factory.create_agent(key)
            assert agent is not None
    finally:
        await factory.cleanup()


# -- routes -------------------------------------------------------------------------
def test_admins_start_an_analysis_and_follow_it(tmp_path):
    from fastapi.testclient import TestClient

    from schemas.schemas import ReviewPolicy
    from web_chat.identity import User
    from web_chat.review.desk import ReviewDesk
    from web_chat.server import WebChatServer
    from web_chat.spaces import SpacePool

    admin = User(id="b" * 32, username="boss", role="admin")
    store, agents = _agents(tmp_path, [])

    async def identify(connection):
        return admin

    def client(agents_or_none):
        desk = ReviewDesk(store, ReviewPolicy, agents=agents_or_none)
        server = WebChatServer(
            SimpleNamespace(voice_enabled=lambda: False), SpacePool(lambda user_id: None), identify=identify,
            warm_user=None, reviews=desk, trusted_hosts=("testserver",),
        )
        return TestClient(server.app, headers={"Origin": "http://testserver"})

    with client(agents) as http:
        started = http.post("/api/admin/reviews/r1/analysis", json={})
        assert started.status_code == 202
        assert http.post("/api/admin/reviews/nope/analysis", json={}).status_code == 404
        # The turn runs in the background on the app's loop; the state follows it.
        for _ in range(50):
            state = http.get("/api/admin/reviews/r1/analysis").json()
            if not state["running"]:
                break
            time.sleep(0.05)
        assert state["proposals"][0]["title"] == "Say which directory"
    assert client(None).get("/api/admin/reviews/r1/analysis").status_code == 404


# -- the triage report and the logs ------------------------------------------------------
def _tools():
    loader = ProjectToolsLoader(str(ROOT / "examples" / "context-review"), "tools")
    return loader, loader.load_project_tools()


REPORT_ARGS = dict(
    kind="bug", severity="high", title="The systems page renders nothing",
    summary="The page is blank after the last change.", root_cause="A missing import.",
    affected_files=["web_chat/js/systems/page.js"], recommendation="Import the icon.",
)


def test_the_triage_tools_are_plain_strict_json_schemas():
    """``List[str]`` and not ``Union[List[str], str]``: a provider's strict
    schema has no anyOf, so the agent could not call the tool at all."""
    _, tools = _tools()

    schema = tools["save_triage_report"].params_json_schema
    assert schema["properties"]["affected_files"]["type"] == "array"
    assert "anyOf" not in json.dumps(schema)
    assert tools["read_recent_logs"].params_json_schema["properties"]["lines"]["type"] == "integer"


def test_the_triage_tools_declare_what_they_do():
    from utils import tool_effects

    loader, _ = _tools()

    assert loader.effects["read_recent_logs"].kind == tool_effects.READ
    assert loader.effects["save_triage_report"].kind == tool_effects.WRITE


async def test_the_triage_report_is_written_into_the_workbench(tmp_path):
    _, tools = _tools()

    answer = await _propose(tools["save_triage_report"], tmp_path, **REPORT_ARGS)

    assert answer.startswith("✅")
    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["kind"] == "bug" and report["severity"] == "high"
    assert report["affected_files"] == ["web_chat/js/systems/page.js"]
    markdown = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert markdown.startswith("# The systems page renders nothing")
    assert "## Root cause" in markdown and "A missing import." in markdown
    assert "Import the icon." in markdown


async def test_a_kind_the_agent_reaches_for_is_mapped_to_a_known_one(tmp_path):
    _, tools = _tools()

    await _propose(tools["save_triage_report"], tmp_path, **{**REPORT_ARGS, "kind": "defect", "severity": "awful"})

    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["kind"] == "bug" and report["severity"] == "medium"


async def test_affected_files_are_kept_as_the_agent_named_them(tmp_path):
    _, tools = _tools()

    await _propose(tools["save_triage_report"], tmp_path,
                   **{**REPORT_ARGS, "affected_files": ["a.py", " b.py ", ""]})

    report = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert report["affected_files"] == ["a.py", "b.py"]


@pytest.mark.parametrize("changes,problem", [({"title": "  "}, "title is empty"), ({"summary": ""}, "summary is empty")])
async def test_a_report_without_a_title_or_a_summary_is_refused(tmp_path, changes, problem):
    _, tools = _tools()

    answer = await _propose(tools["save_triage_report"], tmp_path, **{**REPORT_ARGS, **changes})

    assert answer.startswith("❌") and problem in answer
    assert not (tmp_path / "report.json").exists()


async def test_the_log_tail_is_read_with_secrets_scrubbed(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key-1234567890")
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "server.log").write_text(
        "starting\nkey or-key-1234567890 leaked\nchat failed: boom\n", encoding="utf-8"
    )
    _, tools = _tools()

    answer = await _propose(tools["read_recent_logs"], tmp_path, lines=10)

    assert "chat failed: boom" in answer and "or-key-1234567890" not in answer
    assert "[redacted: OPENROUTER_API_KEY]" in answer


async def test_the_log_tail_can_be_narrowed_by_a_query(tmp_path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "server.log").write_text("a: fine\nb: boom\nc: fine\n", encoding="utf-8")
    _, tools = _tools()

    answer = await _propose(tools["read_recent_logs"], tmp_path, query="boom")

    assert "b: boom" in answer and "a: fine" not in answer


async def test_without_a_log_the_browser_report_is_shown(tmp_path):
    (tmp_path / "case").mkdir()
    (tmp_path / "case" / "client.json").write_text('{"page": "/systems", "errors": ["boom"]}', encoding="utf-8")
    _, tools = _tools()

    answer = await _propose(tools["read_recent_logs"], tmp_path)

    assert "client.json" in answer and '"/systems"' in answer


async def test_without_a_log_or_a_browser_report_the_agent_is_told_so(tmp_path):
    _, tools = _tools()

    answer = await _propose(tools["read_recent_logs"], tmp_path)

    assert "No server log" in answer and "case/" in answer


# -- the preliminary report in the workbench ---------------------------------------------
def test_the_workbench_reads_the_report_the_agents_wrote(tmp_path):
    bench = Workbench(tmp_path / "w")
    bench.root.mkdir(parents=True)
    assert bench.report() is None

    (bench.root / "report.json").write_text(json.dumps({"kind": "idea", "title": "t"}), encoding="utf-8")
    (bench.root / "report.md").write_text("# t\n", encoding="utf-8")

    report = bench.report()
    assert report["kind"] == "idea" and report["markdown"] == "# t\n"


def test_the_export_is_one_self_contained_markdown(tmp_path):
    bench = Workbench(tmp_path / "w")
    bench.root.mkdir(parents=True)
    (bench.root / "report.json").write_text(json.dumps({"kind": "bug", "severity": "high", "title": "Blank page",
                                                        "root_cause": "A missing import.",
                                                        "affected_files": ["a.js"], "recommendation": "Import it."}),
                                             encoding="utf-8")
    review = _review().to_dict()
    review["note"] = "the page is blank"
    evidence = {
        "target": {"context_id": "", "message_id": "", "system": "/systems", "agent": ""},
        "grid": {"commit": "abc", "changed": False},
        "client": {"page": "/systems", "errors": ["TypeError: x"]},
    }

    text = bench.export_markdown(review, evidence)

    assert text.startswith("# Blank page")
    assert "- Kind: bug" in text and "- Severity: high" in text
    assert "the page is blank" in text and "TypeError: x" in text
    assert "A missing import." in text and "Import it." in text
    assert "No conversation" in text and "/systems" in text


def test_a_review_the_agents_have_not_looked_at_exports_a_placeholder(tmp_path):
    bench = Workbench(tmp_path / "w")
    bench.root.mkdir(parents=True)

    text = bench.export_markdown(_review().to_dict(), EVIDENCE)

    assert "No analysis was written for this review yet." in text
    assert "it listed the wrong files" in text and "Reported by: alice" in text


# -- what a turn leaves behind ------------------------------------------------------------
async def test_a_turn_that_writes_only_a_report_is_ready_for_admins(tmp_path):
    store, agents = _agents(tmp_path, [])

    class Reporting(FakeFactory):
        async def run_agent(self, agent, message, context_id, **kwargs):
            self.manager.activate_context(context_id)
            self.manager.add_message("assistant", "It is a bug.")
            (self.bench.root / "report.json").write_text(json.dumps({"kind": "bug", "title": "t"}), encoding="utf-8")
            return "done"

    agents._build_factory = lambda bench, manager: Reporting(bench, manager)
    await agents.ask("r1")
    await _finish(agents)

    assert store.get("r1").status == "proposed"
    assert agents.state("r1")["report"]["kind"] == "bug"


async def test_an_autostarted_review_is_analysed_without_an_admin(tmp_path):
    store, agents = _agents(tmp_path, [])

    agents.autostart("r1")
    for _ in range(100):
        if "r1" in agents._turns:
            break
        await asyncio.sleep(0.01)
    await _finish(agents)

    assert store.get("r1").status == "proposed"
    assert agents.state("r1")["proposals"]


def test_autostart_outside_a_loop_leaves_the_review_to_an_admin(tmp_path):
    store, agents = _agents(tmp_path, [])

    agents.autostart("r1")

    assert agents._turns == {} and store.get("r1").status == "new"


# -- what the agents run on ----------------------------------------------------------------
def test_the_triage_agent_borrows_the_main_systems_model_when_its_own_does_not_resolve(tmp_path):
    class Definition:
        def __init__(self, model):
            self.model = model

        def model_keys(self):
            return [self.model] if isinstance(self.model, str) else list(self.model)

    triage = SimpleNamespace(agents={"reviewer": Definition("gone")}, models={}, providers={})
    base = SimpleNamespace(
        agents={"coder": Definition("fast")},
        models={"fast": SimpleNamespace(provider="openrouter", model_copy=lambda deep: "copied-model")},
        providers={"openrouter": SimpleNamespace(model_copy=lambda deep: "copied-provider")},
        settings=SimpleNamespace(default_agent="coder"),
    )
    store = ReviewStore(tmp_path / "reviews")
    agents = ReviewAgents(
        store, tmp_path / "reviews", agent="reviewer",
        default_config_getter=lambda: SimpleNamespace(config=base),
    )

    agents._adopt_operator_models(SimpleNamespace(config=triage))

    assert triage.agents["reviewer"].model == "fast"
    assert "fast" in triage.models and "openrouter" in triage.providers
    store.close()


def test_a_model_the_review_config_resolves_is_kept(tmp_path):
    class Definition:
        def __init__(self, model):
            self.model = model

        def model_keys(self):
            return [self.model] if isinstance(self.model, str) else list(self.model)

    triage = SimpleNamespace(
        agents={"reviewer": Definition("review-model")},
        models={"review-model": SimpleNamespace(provider="openrouter")},
        providers={"openrouter": SimpleNamespace()},
    )
    base = SimpleNamespace(
        agents={"coder": Definition("fast")}, models={"fast": SimpleNamespace(provider="openrouter")},
        providers={"openrouter": SimpleNamespace()}, settings=SimpleNamespace(default_agent="coder"),
    )
    store = ReviewStore(tmp_path / "reviews")
    agents = ReviewAgents(store, tmp_path / "reviews", agent="reviewer",
                          default_config_getter=lambda: SimpleNamespace(config=base))

    agents._adopt_operator_models(SimpleNamespace(config=triage))

    assert triage.agents["reviewer"].model == "review-model"
    store.close()
