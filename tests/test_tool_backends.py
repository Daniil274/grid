"""The backend chain: who carries a tool out, and what happens when it cannot."""

import pytest

from core import tool_backends
from core.tool_backends import Backend, BackendUnavailable, NoBackend, register, reset
from utils.tool_requirements import Requires, unmet


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    reset()
    monkeypatch.delenv("GRID_TOOL_BACKEND", raising=False)
    yield
    reset()


def test_native_beats_external_even_when_both_work():
    register(
        Backend(tool="demo", name="bd", kind="external", probe=lambda: None),
        Backend(tool="demo", name="sqlite", kind="native", probe=lambda: None),
    )
    resolution = tool_backends.resolve("demo")
    assert resolution.chosen.name == "sqlite"
    assert resolution.available == ("sqlite", "bd")


def test_an_unavailable_backend_is_named_with_its_reason():
    register(
        Backend(tool="demo", name="sqlite", kind="native", probe=lambda: "no sqlite3"),
        Backend(tool="demo", name="bd", kind="external", probe=lambda: None),
    )
    resolution = tool_backends.resolve("demo")
    assert resolution.chosen.name == "bd"
    assert resolution.reasons == {"sqlite": "no sqlite3"}


def test_an_explicit_choice_wins(monkeypatch):
    register(
        Backend(tool="demo", name="sqlite", kind="native", probe=lambda: None),
        Backend(tool="demo", name="bd", kind="external", probe=lambda: None),
    )
    monkeypatch.setenv("GRID_TOOL_BACKEND", "demo:bd")
    assert tool_backends.resolve("demo").chosen.name == "bd"


def test_the_chain_moves_on_only_when_a_backend_says_it_cannot():
    calls = []

    def native():
        calls.append("native")
        raise BackendUnavailable("sqlite", "database is busy")

    def external():
        calls.append("external")
        return "done"

    register(
        Backend(tool="demo", name="sqlite", kind="native", probe=lambda: None, call=native),
        Backend(tool="demo", name="bd", kind="external", probe=lambda: None, call=external),
    )
    assert tool_backends.call("demo") == "done"
    assert calls == ["native", "external"]


def test_an_error_that_is_not_unavailability_is_not_retried():
    calls = []

    def native():
        calls.append("native")
        raise RuntimeError("a real bug")

    def external():
        calls.append("external")
        return "done"

    register(
        Backend(tool="demo", name="sqlite", kind="native", probe=lambda: None, call=native),
        Backend(tool="demo", name="bd", kind="external", probe=lambda: None, call=external),
    )
    with pytest.raises(RuntimeError):
        tool_backends.call("demo")
    assert calls == ["native"]


def test_no_backend_at_all_lists_every_reason():
    register(Backend(tool="demo", name="bd", kind="external", probe=lambda: "bd is not on PATH"))
    with pytest.raises(NoBackend) as caught:
        tool_backends.call("demo")
    assert "bd is not on PATH" in str(caught.value)


def test_a_tool_with_a_working_backend_is_available_even_without_the_program():
    """The point of the change: a missing external program is no longer a problem."""
    requires = Requires(
        backends=(
            Backend(tool="demo", name="sqlite", kind="native", probe=lambda: None),
            Backend(tool="demo", name="bd", kind="external", probe=lambda: "bd is not on PATH"),
        ),
        programs=("bd",),
        hint="install bd",
    )
    assert unmet(requires) == []


def test_when_no_backend_works_the_reasons_of_all_of_them_are_given():
    requires = Requires(
        backends=(
            Backend(tool="demo", name="sqlite", kind="native", probe=lambda: "sqlite3 broken"),
            Backend(tool="demo", name="bd", kind="external", probe=lambda: "bd is not on PATH"),
        ),
        programs=("bd",),
    )
    reasons = unmet(requires)
    assert len(reasons) == 1
    assert "sqlite3 broken" in reasons[0]
    assert "bd is not on PATH" in reasons[0]


def test_a_platform_restricted_backend_is_unavailable_elsewhere():
    backend = Backend(tool="demo", name="uia", kind="platform",
                      platforms=("win32",), probe=lambda: None)
    reason = backend.reason()
    if __import__("sys").platform.startswith("win32"):
        assert reason is None
    else:
        assert "Windows" in reason


def test_the_tracker_tools_declare_only_the_built_in_executor():
    """One executor, not two: there is no second one to disagree with the first."""
    from tools import beads_tools

    chain = beads_tools.TOOL_REQUIREMENTS["beads_create"].backends
    assert [backend.name for backend in chain] == ["sqlite"]
    assert [backend.kind for backend in chain] == ["native"]
    assert "Nothing to install" in beads_tools.TOOL_REQUIREMENTS["beads_create"].hint

    # The registry is cleared by the fixture above; a module registers once, at import.
    for declared in beads_tools.TOOL_BACKENDS.values():
        register(*declared)
    resolution = tool_backends.resolve("beads_create")
    assert resolution.chosen.name == "sqlite"
    assert resolution.order == ("sqlite",)
