"""
Project Tools Loader - dynamic loading of tools from project directories.

Allows projects (e.g., ISKOR-autotest) to have their own tools
without modifying the system root directory.
"""

import sys
import importlib
import importlib.machinery
import importlib.util
import inspect
import logging
import hashlib
from typing import Dict, Any, Optional
from pathlib import Path

from core.paths import resolve_tools_directory

logger = logging.getLogger("grid.project_tools_loader")


class ProjectToolsLoader:
    """
    Loader for tools from project directories.

    Supports dynamic import of modules and extraction of functions
    decorated with @function_tool.
    """

    def __init__(self, config_dir: str, tools_directory: str):
        """
        Initialize loader.

        Args:
            config_dir: Path to the project's config.yaml directory
            tools_directory: Relative path to the tools directory
        """
        self.config_dir = Path(config_dir).resolve()
        # Старые пути ``tools/...`` из конфигов работают и в checkout (src/grid/tools),
        # и в wheel (tools).
        self.tools_dir = resolve_tools_directory(self.config_dir, tools_directory)
        self._loaded_tools: Dict[str, Any] = {}
        self._module_cache: Dict[str, Any] = {}
        #: Tool files that failed to import: file name -> "ErrorType: message".
        self.load_errors: Dict[str, str] = {}
        #: Where each tool acts (module ``TOOL_ISOLATION``, utils.tool_isolation).
        self.isolation: Dict[str, str] = {}
        #: Whether each tool works on the chat's device (module
        #: ``TOOL_EXECUTES_ON_DEVICE``): an auto-run ``${working_directory}``
        #: of such a tool means that device's own folder, not the server's.
        self.device: Dict[str, bool] = {}
        #: What each tool does (module ``TOOL_EFFECTS``, utils.tool_effects).
        self.effects: Dict[str, Any] = {}
        #: What each tool needs from the environment (module ``TOOL_REQUIREMENTS``).
        self.requirements: Dict[str, Any] = {}

        logger.info(f"ProjectToolsLoader initialized: config_dir={self.config_dir}, tools_dir={self.tools_dir}")

    def load_project_tools(self) -> Dict[str, Any]:
        """
        Loads all tools from the project directory.

        Returns:
            Dict[str, Any]: Dictionary {tool_name: function}
        """
        if not self.tools_dir.exists():
            logger.warning(f"Tools directory does not exist: {self.tools_dir}")
            return {}

        if not self.tools_dir.is_dir():
            logger.error(f"Tools path is not a directory: {self.tools_dir}")
            return {}

        logger.info(f"Loading project tools from: {self.tools_dir}")

        # Add config_dir and the tools directory itself to sys.path for imports.
        # Keep them behind installed packages so tool files like click.py do not
        # shadow dependencies imported while project tools are loading.
        parent_dir = str(self.config_dir)
        if parent_dir not in sys.path:
            sys.path.append(parent_dir)
            logger.debug(f"Added to sys.path: {parent_dir}")
        tools_dir_str = str(self.tools_dir)
        if tools_dir_str not in sys.path:
            sys.path.append(tools_dir_str)
            logger.debug(f"Added to sys.path: {tools_dir_str}")

        # Scan .py files
        for file_path in self.tools_dir.glob("*.py"):
            if file_path.name.startswith("_"):
                continue  # Skip __init__.py and private modules

            module_name = file_path.stem
            self._load_module(module_name, file_path)

        logger.info(f"Loaded {len(self._loaded_tools)} project tools: {list(self._loaded_tools.keys())}")
        return self._loaded_tools

    def _shadows_other_package(self, top_level: str) -> bool:
        """Whether *top_level* is importable from somewhere other than config_dir."""
        config_dir = self.config_dir.resolve()
        search_path = [
            entry for entry in sys.path
            if entry and Path(entry).resolve() not in (config_dir, self.tools_dir.resolve())
        ]
        return importlib.machinery.PathFinder.find_spec(top_level, search_path) is not None

    def _load_module(self, module_name: str, file_path: Path) -> None:
        """
        Loads a module and extracts tools.

        Args:
            module_name: Module name
            file_path: Path to module file
        """
        module = None
        imported_module_name = None
        try:
            # Create the full module name for import.
            # Project tools may live outside config_dir, for example shared
            # tools used by multiple example configs.
            try:
                relative_path = file_path.relative_to(self.config_dir)
                parts = list(relative_path.parts[:-1]) + [relative_path.stem]
                full_module_name = ".".join(parts)
                if self._shadows_other_package(parts[0]):
                    # e.g. examples/coder/tools/file_tools.py must not claim
                    # 'tools.file_tools', which belongs to Grid's own tools package
                    # (several systems can be loaded in one process by the router).
                    raise ValueError(full_module_name)
            except ValueError:
                digest = hashlib.sha1(str(file_path.resolve()).encode("utf-8")).hexdigest()[:12]
                full_module_name = f"_project_tools_{digest}_{file_path.stem}"

            logger.debug(f"Loading module: {full_module_name} from {file_path}")

            # Import the module (reuse from sys.modules to avoid executing
            # module-level code twice — this breaks stderr/stdout wrappers on Windows).
            # BUT: if sys.modules already has another module with the same name
            # (e.g., Grid's own tools/file_tools.py vs example's tools/file_tools.py),
            # use a unique name to avoid collision.
            cached = sys.modules.get(full_module_name)
            if cached is not None:
                cached_file = getattr(cached, '__file__', None)
                if cached_file and Path(cached_file).resolve() == file_path.resolve():
                    module = cached  # Same file — safe to reuse
                else:
                    # Collision with another module — use a unique name
                    digest = hashlib.sha1(str(file_path.resolve()).encode("utf-8")).hexdigest()[:12]
                    full_module_name = f"_project_tools_{digest}_{file_path.stem}"
                    cached = sys.modules.get(full_module_name)
                    if cached is not None:
                        module = cached
                    else:
                        spec = importlib.util.spec_from_file_location(full_module_name, file_path)
                        if spec is None or spec.loader is None:
                            logger.error(f"Failed to create spec for {full_module_name}")
                            return
                        module = importlib.util.module_from_spec(spec)
                        sys.modules[full_module_name] = module
                        imported_module_name = full_module_name
                        spec.loader.exec_module(module)
            else:
                spec = importlib.util.spec_from_file_location(full_module_name, file_path)
                if spec is None or spec.loader is None:
                    logger.error(f"Failed to create spec for {full_module_name}")
                    return

                module = importlib.util.module_from_spec(spec)
                sys.modules[full_module_name] = module
                imported_module_name = full_module_name
                spec.loader.exec_module(module)

            self._module_cache[module_name] = module
            self.requirements.update(getattr(module, "TOOL_REQUIREMENTS", None) or {})
            self.isolation.update(getattr(module, "TOOL_ISOLATION", None) or {})
            self.device.update(getattr(module, "TOOL_EXECUTES_ON_DEVICE", None) or {})
            self.effects.update(getattr(module, "TOOL_EFFECTS", None) or {})

            # Extract tool functions
            tools_found = 0
            for name, obj in inspect.getmembers(module):
                if name.startswith("_"):
                    continue

                # Check if the type is a tool
                is_tool = False

                # 1. FunctionTool from agents SDK
                if type(obj).__name__ == 'FunctionTool':
                    is_tool = True

                # 2. Regular callable functions with agents SDK attributes
                elif callable(obj) and (hasattr(obj, '__wrapped__') or hasattr(obj, 'metadata')):
                    is_tool = True

                # 3. Functions from this module (for fallback decorator)
                elif callable(obj) and getattr(obj, '__module__', None) == full_module_name:
                    is_tool = True

                if is_tool:
                    self._loaded_tools[name] = obj
                    tools_found += 1
                    logger.debug(f"  Found tool: {name}")

            self.load_errors.pop(file_path.name, None)
            logger.info(f"Module {module_name}: loaded {tools_found} tools")

        except (Exception, SystemExit) as exc:
            # Optional dependencies may call sys.exit() at import time (e.g.
            # mouseinfo without Tk). They must not terminate the host server.
            # Never reuse a partially executed module on the next load attempt.
            if imported_module_name is not None and sys.modules.get(imported_module_name) is module:
                del sys.modules[imported_module_name]
            self.load_errors[file_path.name] = f"{type(exc).__name__}: {exc}"
            # Requirements declared before the failing import still explain it,
            # e.g. "works only on Windows" instead of "No module named 'win32gui'".
            self.requirements.update(getattr(module, "TOOL_REQUIREMENTS", None) or {})
            self.isolation.update(getattr(module, "TOOL_ISOLATION", None) or {})
            self.device.update(getattr(module, "TOOL_EXECUTES_ON_DEVICE", None) or {})
            self.effects.update(getattr(module, "TOOL_EFFECTS", None) or {})
            logger.error(f"Error loading module {module_name}: {exc}", exc_info=True)

    def get_tool(self, tool_name: str) -> Optional[Any]:
        """
        Get a tool by name.

        Args:
            tool_name: Tool name

        Returns:
            Tool function or None
        """
        return self._loaded_tools.get(tool_name)

    def add_tools(self, tools: Dict[str, Any]) -> None:
        """Make *tools* resolvable through this loader too; a tool it already
        has under a name keeps it."""
        for name, tool in tools.items():
            self._loaded_tools.setdefault(name, tool)

    def get_all_tools(self) -> Dict[str, Any]:
        """
        Returns all loaded tools.

        Returns:
            Dict[str, Any]: Dictionary of tools
        """
        return self._loaded_tools.copy()

    def has_tool(self, tool_name: str) -> bool:
        """
        Checks if a tool is available.

        Args:
            tool_name: Tool name

        Returns:
            bool: True if tool is loaded
        """
        return tool_name in self._loaded_tools


# ============================================================================
# Global instance management
# ============================================================================

_global_loader: Optional[ProjectToolsLoader] = None


def initialize_project_tools(config_dir: str, tools_directory: str) -> ProjectToolsLoader:
    """
    Initialize the global project tools loader.

    Args:
        config_dir: Path to directory with config.yaml
        tools_directory: Relative path to tools directory

    Returns:
        ProjectToolsLoader: Loader instance
    """
    global _global_loader

    _global_loader = ProjectToolsLoader(config_dir, tools_directory)
    _global_loader.load_project_tools()

    return _global_loader


def get_project_loader() -> Optional[ProjectToolsLoader]:
    """
    Returns the global project tools loader.

    Returns:
        Optional[ProjectToolsLoader]: Loader or None if not initialized
    """
    return _global_loader


def set_project_loader(loader: Optional[ProjectToolsLoader]) -> None:
    """Make *loader* the active one, e.g. when switching to another system's config."""
    global _global_loader
    _global_loader = loader


def clear_project_tools() -> None:
    """Clears the global loader."""
    global _global_loader
    _global_loader = None
