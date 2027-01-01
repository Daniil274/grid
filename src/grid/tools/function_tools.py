"""
Function tools for Grid agents - registry of the shared tools in tools/.

Tool modules are discovered automatically from the tools/ directory.
Each *_tools.py file that exports a dict named *_TOOLS is registered.
Modules are imported lazily — only when a specific tool is first requested.
"""

import importlib
import pkgutil
from pathlib import Path
from typing import Any, Dict, List, Optional
from . import file_tools as _file_tools
from . import git_tools as _git_tools
from .file_tools import FILE_TOOLS, TOOL_EFFECTS as _FILE_EFFECTS, TOOL_ISOLATION as _FILE_ISOLATION, get_file_tools
from .git_tools import (
    GIT_TOOLS,
    TOOL_EFFECTS as _GIT_EFFECTS,
    TOOL_ISOLATION as _GIT_ISOLATION,
    TOOL_REQUIREMENTS as _GIT_REQUIREMENTS,
    get_git_tools,
)

_eager_requirements: Dict[str, Any] = dict(_GIT_REQUIREMENTS)
_eager_isolation: Dict[str, str] = {**_FILE_ISOLATION, **_GIT_ISOLATION}
_eager_effects: Dict[str, Any] = {**_FILE_EFFECTS, **_GIT_EFFECTS}
#: {group key: its tools} declared by a module that wants one key in a config
#: to stand for several tools (``codegraph`` -> its nine questions).
_eager_groups: Dict[str, Any] = {
    **(getattr(_file_tools, "TOOL_GROUPS", None) or {}),
    **(getattr(_git_tools, "TOOL_GROUPS", None) or {}),
}
#: {tool_name: works on the chat's device too (module TOOL_EXECUTES_ON_DEVICE)}
_eager_device: Dict[str, bool] = {
    **(getattr(_file_tools, "TOOL_EXECUTES_ON_DEVICE", None) or {}),
    **(getattr(_git_tools, "TOOL_EXECUTES_ON_DEVICE", None) or {}),
}

# ============================================================================
# AUTO-DISCOVERY: find all *_tools.py in this package (tools/)
# Maps module_name -> list of *_TOOLS dict names to try
# ============================================================================

def _discover_tool_modules() -> Dict[str, str]:
    """
    Scan the tools/ package for *_tools.py files.
    Returns {dotted_module_path: dict_attr_name} for each candidate.
    Skips file_tools and git_tools (already loaded eagerly above).
    """
    skip = {"tools.file_tools", "tools.git_tools", "tools.function_tools"}
    result = {}
    tools_path = Path(__file__).parent
    for _, mod_name, _ in pkgutil.iter_modules([str(tools_path)]):
        if not mod_name.endswith("_tools"):
            continue
        full_name = f"tools.{mod_name}"
        if full_name in skip:
            continue
        # Convention: FOO_tools.py → FOO_TOOLS dict
        dict_attr = mod_name.upper()
        result[full_name] = dict_attr
    return result


_MODULE_MAP: Dict[str, str] = _discover_tool_modules()  # {mod_path: dict_attr}
_loaded_modules: Dict[str, Dict] = {}  # {mod_path: tool_dict}
_load_errors: Dict[str, str] = {}  # {mod_path: "ErrorType: message"}
_requirements: Dict[str, Any] = {}  # {tool_name: Requires}
_isolation: Dict[str, str] = {}  # {tool_name: where it acts (utils.tool_isolation)}
_effects: Dict[str, Any] = {}  # {tool_name: what it does (utils.tool_effects)}
_device: Dict[str, bool] = {}  # {tool_name: runs on the chat's device (TOOL_EXECUTES_ON_DEVICE)}
_groups: Dict[str, Any] = {}  # {group key: the tools it stands for (TOOL_GROUPS)}
_all_loaded = False


def _load_module(mod_path: str) -> Dict:
    if mod_path not in _loaded_modules:
        dict_attr = _MODULE_MAP[mod_path]
        try:
            mod = importlib.import_module(mod_path)
            _loaded_modules[mod_path] = getattr(mod, dict_attr, {})
            _requirements.update(getattr(mod, "TOOL_REQUIREMENTS", None) or {})
            _isolation.update(getattr(mod, "TOOL_ISOLATION", None) or {})
            _effects.update(getattr(mod, "TOOL_EFFECTS", None) or {})
            _device.update(getattr(mod, "TOOL_EXECUTES_ON_DEVICE", None) or {})
            _groups.update(getattr(mod, "TOOL_GROUPS", None) or {})
        except Exception as exc:
            _loaded_modules[mod_path] = {}
            _load_errors[mod_path] = f"{type(exc).__name__}: {exc}"
    return _loaded_modules[mod_path]


def load_errors() -> Dict[str, str]:
    """Shared tool modules that failed to import, with the reason."""
    _load_all_modules()
    return dict(_load_errors)


def tool_requirements(name: str) -> Any:
    """What shared tool *name* (or its alias) needs from the environment, or None."""
    lookup = TOOL_ALIASES.get(name, name)
    if lookup in FILE_TOOLS or lookup in GIT_TOOLS:
        return _eager_requirements.get(lookup)
    _load_all_modules()
    return _requirements.get(lookup)


def tool_isolation(name: str, project_loader: Optional[Any] = None) -> Optional[str]:
    """Where tool *name* acts (utils.tool_isolation), as the tool itself
    resolves: a project tool of *project_loader* first, then a shared tool.
    None when the tool declares nothing."""
    if project_loader is not None and project_loader.has_tool(name):
        return project_loader.isolation.get(name)
    lookup = TOOL_ALIASES.get(name, name)
    if lookup in _eager_isolation:
        return _eager_isolation[lookup]
    _load_all_modules()
    return _isolation.get(lookup)


def tool_effect(name: str, project_loader: Optional[Any] = None) -> Optional[Any]:
    """What tool *name* does (utils.tool_effects.Effect), as the tool itself
    resolves: a project tool of *project_loader* first, then a shared tool.
    None when the tool declares nothing."""
    if project_loader is not None and project_loader.has_tool(name):
        return project_loader.effects.get(name)
    lookup = TOOL_ALIASES.get(name, name)
    if lookup in _eager_effects:
        return _eager_effects[lookup]
    _load_all_modules()
    return _effects.get(lookup)


def tool_executes_on_device(name: str, project_loader: Optional[Any] = None) -> bool:
    """Whether tool *name* works where the code is, i.e. on the chat's device
    when the chat has one (a module declares ``TOOL_EXECUTES_ON_DEVICE``: True
    for it). A project tool of *project_loader* first, then a shared tool;
    False when the tool declares nothing, which keeps a server-hosted tool -
    the tracker, memory - on the server's own folder."""
    if project_loader is not None and project_loader.has_tool(name):
        return bool((getattr(project_loader, "device", None) or {}).get(name))
    lookup = TOOL_ALIASES.get(name, name)
    if lookup in _eager_device:
        return bool(_eager_device[lookup])
    _load_all_modules()
    return bool(_device.get(lookup))


def tool_group(name: str) -> tuple:
    """The tools a config key stands for when a module declares it as a group.

    One key in ``tools:`` may mean several tools - the code graph is nine
    questions behind one name (``codegraph``: ``tools.codegraph_tools``), and a
    config should not have to list them one by one. A key that is not a group is
    a single tool, and answers an empty tuple.
    """
    lookup = TOOL_ALIASES.get(name, name)
    if lookup in _eager_groups:
        return tuple(_eager_groups[lookup])
    _load_all_modules()
    return tuple(_groups.get(lookup, ()))


def group_of_tool(name: str) -> Optional[str]:
    """The group key whose tools include *name*, or None.

    Models name the tools they see (``codegraph_search``) where a config key is
    expected; the group it belongs to is what such a name means.
    """
    lookup = TOOL_ALIASES.get(name, name)
    _load_all_modules()
    for key, names in {**_eager_groups, **_groups}.items():
        if lookup in names:
            return key
    return None


def _load_all_modules() -> None:
    global _all_loaded
    if not _all_loaded:
        for mod_path in _MODULE_MAP:
            _load_module(mod_path)
        try:
            from tests.mock_tools import MOCK_TOOLS
            _loaded_modules["tests.mock_tools"] = MOCK_TOOLS
        except ImportError:
            pass
        _all_loaded = True


class _LazyToolsDict:
    """Dict-like proxy that auto-discovers and loads tool modules on demand."""

    def __contains__(self, name: str) -> bool:
        if name in FILE_TOOLS or name in GIT_TOOLS:
            return True
        for mod_path in _MODULE_MAP:
            if name in _load_module(mod_path):
                return True
        return False

    def __getitem__(self, name: str) -> Any:
        if name in FILE_TOOLS:
            return FILE_TOOLS[name]
        if name in GIT_TOOLS:
            return GIT_TOOLS[name]
        for mod_path in _MODULE_MAP:
            mod = _load_module(mod_path)
            if name in mod:
                return mod[name]
        raise KeyError(name)

    def keys(self):
        _load_all_modules()
        seen = set()
        for d in [FILE_TOOLS, GIT_TOOLS] + list(_loaded_modules.values()):
            for k in d:
                if k not in seen:
                    seen.add(k)
                    yield k

    def values(self):
        for k in self.keys():
            yield self[k]

    def items(self):
        for k in self.keys():
            yield k, self[k]

    def get(self, name: str, default=None):
        try:
            return self[name]
        except KeyError:
            return default


AVAILABLE_TOOLS = _LazyToolsDict()

# Alternative names that configs and models use for the same tools.
TOOL_ALIASES = {
    "read_file": "file_read",
    "read": "file_read",
    "write_file": "file_write",
    "write": "file_write",
    "list_files": "file_list",
    "search_files": "file_search",
    "edit_file_patch": "file_edit_patch",
    "replace_in_file": "file_replace",
    "delete_file": "file_delete",
    "append_to_file": "file_append",
}

def resolve_tool(name: str, project_loader: Optional[Any]) -> Optional[Any]:
    """The tool called *name*: a project tool of *project_loader* first, then a
    system tool (by name or alias); None when neither has it.

    The loader is the one of the config the tool is for (Config.project_tools_loader),
    passed explicitly: two systems - or two users' turns - resolving tools at the
    same time must each get their own system's project tools.
    """
    if project_loader is not None and project_loader.has_tool(name):
        tool = project_loader.get_tool(name)
        if tool:
            return tool
    # The alias first, so lazy modules of unrelated tools are not loaded.
    return AVAILABLE_TOOLS.get(TOOL_ALIASES.get(name, name))


def get_tools_by_names(tool_names: List[str]) -> List[Any]:
    """The tools called *tool_names*, through the process-wide project loader.

    For callers without a config at hand; an unknown name is logged and left
    out. Code that knows its config uses :func:`resolve_tool` with that
    config's loader instead.
    """
    from core.managers.project_tools_loader import get_project_loader

    project_loader = get_project_loader()
    tools = []
    for name in tool_names:
        tool = resolve_tool(name, project_loader)
        if tool is None:
            from utils.logger import Logger
            Logger(__name__).warning(f"Tool '{name}' not found in project or system tools")
            continue
        tools.append(tool)
    return tools

def get_all_tools() -> List[Any]:
    """
    Returns all available tools.
    
    Returns:
        List[Any]: List of all tool functions
    """
    return list(AVAILABLE_TOOLS.values())

def get_file_tools_list() -> List[Any]:
    """Returns only file tools."""
    return get_file_tools()

def get_git_tools_list() -> List[Any]:
    """Returns only Git tools."""
    return get_git_tools()

def get_available_tool_names() -> List[str]:
    """
    Returns the list of names of all available tools.
    
    Returns:
        List[str]: List of tool names
    """
    return list(AVAILABLE_TOOLS.keys()) + list(TOOL_ALIASES.keys())

def get_tool_info(tool_name: str) -> Dict[str, Any]:
    """
    Returns information about a tool.
    
    Args:
        tool_name: Tool name
        
    Returns:
        Dict[str, Any]: Tool information
    """
    # Get the real name via alias if needed
    actual_name = TOOL_ALIASES.get(tool_name, tool_name)
    
    if actual_name not in AVAILABLE_TOOLS:
        return {"error": f"Tool '{tool_name}' not found"}
    
    tool_func = AVAILABLE_TOOLS[actual_name]
    
    return {
        "name": actual_name,
        "alias": tool_name if tool_name != actual_name else None,
        "description": tool_func.__doc__ or "Description not available",
        "module": tool_func.__module__,
        "type": "file" if actual_name.startswith("file_") else "git" if actual_name.startswith("git_") else "other"
    }

# ============================================================================
# TOOL STATISTICS AND MONITORING  
# ============================================================================

def get_tool_stats() -> Dict[str, Any]:
    """
    Returns tool statistics.
    
    Returns:
        Dict[str, Any]: Tool statistics
    """
    file_tools_count = len([name for name in AVAILABLE_TOOLS.keys() if name.startswith('file_')])
    git_tools_count = len([name for name in AVAILABLE_TOOLS.keys() if name.startswith('git_')])
    
    return {
        "total_tools": len(AVAILABLE_TOOLS),
        "file_tools": file_tools_count,
        "git_tools": git_tools_count,
        "aliases": len(TOOL_ALIASES),
        "available_names": get_available_tool_names()
    }

# Module information
__version__ = "2.0.0"
__description__ = "Enhanced Grid Agent Tools with beautiful logging"
