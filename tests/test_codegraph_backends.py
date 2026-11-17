"""init_codegraph has one executor: the index GRID builds itself.

The tool used to walk a chain and prefer an external program. There is no chain
now - a machine with nothing but Python answers the same questions, so there is
nothing to install, to probe on PATH or to fall back from.
"""

from core import tool_backends
from tools import codegraph_tools
from utils.tool_requirements import unmet


def test_the_only_executor_is_the_built_in_index():
    backends = tool_backends.backends("init_codegraph")
    assert [backend.name for backend in backends] == ["codeindex"]
    assert all(backend.kind == "native" for backend in backends)


def test_the_resolved_executor_needs_no_external_program():
    resolution = tool_backends.resolve("init_codegraph")
    assert resolution.chosen is not None
    assert resolution.chosen.kind == "native"


def test_the_tool_requirement_is_met_by_the_built_in_index():
    assert unmet(codegraph_tools.TOOL_REQUIREMENTS["init_codegraph"]) == []
