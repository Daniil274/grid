"""
Notebook Tool — reading, editing, and creating Jupyter notebooks.
All paths are restricted to the agent's working directory.
"""

import json
import logging
from pathlib import Path
from typing import Optional

import sys

# Корень checkout (pyproject.toml + src/grid) или site-packages в wheel.
_GRID_ROOT = Path(__file__).resolve()
for _parent in _GRID_ROOT.parents:
    if (_parent / "pyproject.toml").is_file() and (_parent / "src" / "grid").is_dir():
        _GRID_ROOT = _parent
        break
else:
    _GRID_ROOT = _GRID_ROOT.parents[2]
sys.path.insert(0, str(_GRID_ROOT))

from agents import function_tool
from utils import confined_fs
from utils.path_utils import resolve_agent_path_auto, display_agent_path_auto

logger = logging.getLogger(__name__)

try:
    import nbformat
    HAS_NBFORMAT = True
except ImportError:
    HAS_NBFORMAT = False


def _resolve(filepath: str) -> tuple:
    """Returns (visible, resolved_str). Raises ValueError on sandbox escape."""
    visible = display_agent_path_auto(filepath)
    resolved = resolve_agent_path_auto(filepath)
    return visible, resolved


def _check_ipynb(path: Path, visible: str) -> Optional[str]:
    """Returns error string if path is not a valid .ipynb file."""
    if not path.exists():
        return f"❌ File not found: {visible}"
    if path.suffix != ".ipynb":
        return f"❌ Expected .ipynb file: {visible}"
    if not path.is_file():
        return f"❌ Not a file: {visible}"
    return None


# ---------------------------------------------------------------------------
# notebook_read
# ---------------------------------------------------------------------------

@function_tool
def notebook_read(
    filepath: str,
    include_output: bool = False,
) -> str:
    """
    Reads a Jupyter notebook (.ipynb).

    Args:
        filepath:       Path to the .ipynb file
        include_output: Include cell output

    Returns:
        Notebook structure with cells
    """
    try:
        visible, resolved = _resolve(filepath)
    except ValueError as exc:
        return str(exc)

    path = Path(resolved)
    err = _check_ipynb(path, visible)
    if err:
        return err

    try:
        # Try nbformat first
        if HAS_NBFORMAT:
            try:
                nb = nbformat.read(path, as_version=4)
                return _format_nb_nbformat(nb, visible, include_output)
            except Exception as exc:
                logger.warning(f"nbformat.read failed for {visible}: {exc}. Falling back to JSON.")

        # JSON fallback
        with confined_fs.open_file(path, "r", encoding="utf-8") as f:
            nb = json.load(f)
        return _format_nb_json(nb, visible, include_output)

    except Exception as exc:
        return f"❌ Error reading notebook: {exc}"


def _format_nb_nbformat(nb, visible: str, include_output: bool) -> str:
    lines = [
        f"📓 {visible}",
        f"Format: {nb.nbformat}.{nb.nbformat_minor}",
        "",
    ]
    kernel = nb.metadata.get("kernelspec", {}).get("display_name", "")
    if kernel:
        lines += [f"Kernel: {kernel}", ""]
    lines.append(f"Total cells: {len(nb.cells)}\n")

    for i, cell in enumerate(nb.cells, 1):
        lines.append(f"## Cell {i} [{cell.cell_type}]")
        source = cell.source
        if len(source) > 500:
            source = source[:500] + "..."
        if source:
            lang = "python" if cell.cell_type == "code" else ""
            lines += [f"```{lang}", source, "```"]

        if include_output and cell.cell_type == "code" and cell.outputs:
            lines.append("\nOutput:")
            for out in cell.outputs[:3]:
                otype = out.get("output_type", "")
                if otype == "stream":
                    text = out.get("text", "")
                    if len(text) > 300:
                        text = text[:300] + "..."
                    lines.append(f"[{out.get('name', 'stdout')}]\n{text}")
                elif otype in ("execute_result", "display_data"):
                    data = out.get("data", {})
                    plain = data.get("text/plain", "")
                    if isinstance(plain, list):
                        plain = "".join(plain)
                    if len(plain) > 300:
                        plain = plain[:300] + "..."
                    lines.append(plain)
        lines.append("")

    return "\n".join(lines)


def _format_nb_json(nb: dict, visible: str, include_output: bool) -> str:
    cells = nb.get("cells", [])
    metadata = nb.get("metadata", {})
    lines = [
        f"📓 {visible}",
        f"Format: {nb.get('nbformat', 4)}.{nb.get('nbformat_minor', 2)}",
        "",
    ]
    kernel = metadata.get("kernelspec", {}).get("display_name", "")
    if kernel:
        lines += [f"Kernel: {kernel}", ""]
    lines.append(f"Total cells: {len(cells)}\n")

    for i, cell in enumerate(cells, 1):
        cell_type = cell.get("cell_type", "unknown")
        source = cell.get("source", [])
        if isinstance(source, list):
            source = "".join(source)
        if len(source) > 500:
            source = source[:500] + "..."

        lines.append(f"## Cell {i} [{cell_type}]")
        if source:
            lang = "python" if cell_type == "code" else ""
            lines += [f"```{lang}", source, "```"]

        if include_output and cell_type == "code":
            outputs = cell.get("outputs", [])
            if outputs:
                lines.append(f"\nOutput ({len(outputs)} items)")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# notebook_edit
# ---------------------------------------------------------------------------

@function_tool
def notebook_edit(
    filepath: str,
    cell_index: int,
    new_source: str,
    cell_type: Optional[str] = None,
) -> str:
    """
    Edits a Jupyter notebook cell.

    Args:
        filepath:   Path to the .ipynb file
        cell_index: Cell index (1-based)
        new_source: New cell content
        cell_type:  Cell type ('code' or 'markdown', optional)

    Returns:
        Operation result
    """
    try:
        visible, resolved = _resolve(filepath)
    except ValueError as exc:
        return str(exc)

    path = Path(resolved)
    err = _check_ipynb(path, visible)
    if err:
        return err

    if cell_type and cell_type not in ("code", "markdown", "raw"):
        return f"❌ Invalid cell type: {cell_type}. Use: code, markdown, raw"

    # Try nbformat
    if HAS_NBFORMAT:
        try:
            nb = nbformat.read(path, as_version=4)

            if cell_index < 1 or cell_index > len(nb.cells):
                return f"❌ Index {cell_index} out of range (cells: {len(nb.cells)})"

            cell = nb.cells[cell_index - 1]
            cell.source = new_source
            if cell_type:
                cell.cell_type = cell_type
                if cell_type == "code" and not hasattr(cell, "outputs"):
                    cell.outputs = []
                    cell.execution_count = None

            nbformat.write(nb, path)
            return f"✅ Cell {cell_index} updated ({cell.cell_type})"

        except Exception as exc:
            logger.warning(f"nbformat edit failed for {visible}: {exc}. Falling back to JSON.")

    # JSON fallback
    try:
        with confined_fs.open_file(path, "r", encoding="utf-8") as f:
            nb = json.load(f)

        cells = nb.get("cells", [])
        if cell_index < 1 or cell_index > len(cells):
            return f"❌ Index {cell_index} out of range (cells: {len(cells)})"

        cell = cells[cell_index - 1]
        # nbformat spec: source must always be a list of strings
        cell["source"] = new_source.splitlines(keepends=True)
        if cell_type:
            cell["cell_type"] = cell_type

        with confined_fs.open_file(path, "w", encoding="utf-8") as f:
            json.dump(nb, f, indent=2, ensure_ascii=False)

        actual_type = cell.get("cell_type", "unknown")
        return f"✅ Cell {cell_index} updated ({actual_type})"

    except Exception as exc:
        return f"❌ Edit error: {exc}"


# ---------------------------------------------------------------------------
# notebook_create
# ---------------------------------------------------------------------------

@function_tool
def notebook_create(
    filepath: str,
    kernel: str = "python3",
) -> str:
    """
    Creates a new Jupyter notebook.

    Args:
        filepath: Path to save (.ipynb)
        kernel:   Kernel name (default python3)

    Returns:
        Operation result
    """
    try:
        visible, resolved = _resolve(filepath)
    except ValueError as exc:
        return str(exc)

    try:
        path = Path(resolved)
        if path.suffix != ".ipynb":
            path = path.with_suffix(".ipynb")
            visible = visible if visible.endswith(".ipynb") else visible + ".ipynb"

        if path.exists():
            return f"❌ File already exists: {visible}"

        confined_fs.make_dirs(path.parent)

        if HAS_NBFORMAT:
            nb = nbformat.v4.new_notebook()
            nb.metadata["kernelspec"] = {
                "display_name": kernel,
                "language": "python",
                "name": kernel,
            }
            nb.cells.append(nbformat.v4.new_markdown_cell("# New Notebook"))
            nbformat.write(nb, path)
        else:
            nb = {
                "cells": [
                    {
                        "cell_type": "markdown",
                        "metadata": {},
                        "source": ["# New Notebook"],
                    }
                ],
                "metadata": {
                    "kernelspec": {
                        "display_name": kernel,
                        "language": "python",
                        "name": kernel,
                    },
                    "language_info": {
                        "name": "python",
                    },
                },
                "nbformat": 4,
                "nbformat_minor": 5,
            }
            with confined_fs.open_file(path, "w", encoding="utf-8") as f:
                json.dump(nb, f, indent=2, ensure_ascii=False)

        return f"✅ Notebook created: {visible}"

    except Exception as exc:
        return f"❌ Creation error: {exc}"


# Where these tools act (utils.tool_isolation): in the server, inside the run's workspace
from utils.tool_isolation import WORKSPACE as _WORKSPACE  # noqa: E402

TOOL_ISOLATION = {
    "notebook_read": _WORKSPACE,
    "notebook_edit": _WORKSPACE,
    "notebook_create": _WORKSPACE,
}

# What these tools do (utils.tool_effects), for the action policy
from utils import tool_effects as _effects  # noqa: E402

TOOL_EFFECTS = {
    "notebook_read": _effects.read("filepath"),
    "notebook_edit": _effects.write("filepath"),
    "notebook_create": _effects.write("filepath"),
}
