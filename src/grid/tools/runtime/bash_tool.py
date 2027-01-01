"""
BashTool — executes shell commands with isolation by working directory.
"""

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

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
from utils.path_utils import (
    CONTAINER_WORKDIR,
    container_path,
    display_agent_path_auto,
    get_current_factory,
    resolve_agent_path_auto,
)
from utils.process_limits import run_host_command


# ---------------------------------------------------------------------------
# Dangerous-command patterns (Linux + Windows)
# ---------------------------------------------------------------------------
DANGEROUS_PATTERNS = [
    # Linux: deleting system directories
    r"rm\s+-[rf]{1,2}\s+/\s*$",
    r"rm\s+-[rf]{1,2}\s+/\s+",
    r"rm\s+-[rf]{1,2}\s+/(bin|boot|etc|lib|sbin|sys|usr|var)\b",
    r"rm\s+-[rf]{1,2}\s+~",
    r"rm\s+-[rf]{1,2}\s+\$HOME",
    # Fork bomb
    r":\(\)\s*\{\s*:\|:&\s*\};:",
    # Overwriting critical files
    r">\s*/etc/(passwd|shadow|sudoers|crontab)",
    # dd to devices
    r"dd\s+.*of=/dev/(sd|hd|nvme|disk)",
    # mkfs on partitions
    r"mkfs\b.*\s+/dev/",
    # Windows: dangerous commands
    r"format\s+[a-zA-Z]:\s*(/[a-zA-Z])*\s*$",
    r"del\s+/[fFsS].*\s+[a-zA-Z]:\\",
    r"rd\s+/[sS]\s+/[qQ]\s+[a-zA-Z]:\\",
    r"rmdir\s+/[sS]\s+/[qQ]\s+[a-zA-Z]:\\",
    r"reg\s+(delete|add)\s+HKLM",
    r"bcdedit",
    r"diskpart",
]

DANGEROUS_REGEX = [re.compile(p, re.IGNORECASE) for p in DANGEROUS_PATTERNS]

CAUTION_COMMANDS = {
    "rm", "rmdir", "mv", "cp", "dd", "mkfs", "fdisk", "parted",
    # Windows
    "del", "rd", "format", "move", "xcopy", "robocopy", "reg",
}

# sudo/doas prefixes that should be stripped before extracting the base command
PRIVILEGE_ESCALATION = {"sudo", "su", "doas", "run-as", "runas"}


def _extract_base_command(command: str) -> str:
    """Extract actual command name, skipping any privilege-escalation prefix."""
    parts = command.strip().lower().split()
    if not parts:
        return ""
    idx = 0
    while idx < len(parts) and parts[idx] in PRIVILEGE_ESCALATION:
        idx += 1
    cmd = parts[idx] if idx < len(parts) else ""
    # Strip directory path component (e.g. /bin/rm → rm, C:\Windows\rm.exe → rm)
    cmd = re.split(r"[/\\]", cmd)[-1]
    # Strip .exe/.bat suffix on Windows
    cmd = re.sub(r"\.(exe|bat|cmd|ps1)$", "", cmd)
    return cmd


def _is_dangerous(command: str) -> Optional[str]:
    """Return reason string if command is dangerous, else None."""
    for pattern in DANGEROUS_REGEX:
        if pattern.search(command):
            return f"Dangerous pattern detected: {pattern.pattern}"
    return None


def _is_caution(command: str) -> bool:
    return _extract_base_command(command) in CAUTION_COMMANDS


def _truncate(text: str, max_chars: int = 10000) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n\n... [truncated {len(text) - max_chars} characters] ..."


def _detect_encoding() -> str:
    """Return the appropriate encoding for subprocess output on this platform."""
    if sys.platform == "win32":
        # cmd.exe outputs in the OEM code page (CP866 for Russian Windows)
        return "oem"
    return "utf-8"


def _container_command(command: str, container_id: str, relative_dir: str, timeout: int) -> list:
    """``docker exec`` of *command* in the container, in the workspace
    directory *relative_dir*; ``timeout`` ends it inside the container too.

    A relative *relative_dir* is under the workspace mount; an absolute one is
    a container path already (/project/src, /user). The tool itself asks
    utils.path_utils.container_path for the directory it runs in.
    """
    if relative_dir.startswith("/"):
        workdir = relative_dir
    else:
        workdir = CONTAINER_WORKDIR if relative_dir in ("", ".") else f"{CONTAINER_WORKDIR}/{relative_dir}"
    return [
        "docker", "exec", "-i", "-w", workdir, container_id,
        "timeout", "-k", "5", str(timeout), "sh", "-c", command,
    ]


def _run_in_container(command: str, container_id: str, relative_dir: str, timeout: int) -> tuple:
    """Run *command* in the run's container; (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            _container_command(command, container_id, relative_dir, timeout),
            capture_output=True,
            timeout=timeout + 15,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"Command exceeded timeout of {timeout} seconds")
    if result.returncode == 124:
        raise TimeoutError(f"Command exceeded timeout of {timeout} seconds")
    return result.returncode, result.stdout, result.stderr


def _run_command(
    command: str, work_path: Path, timeout: int, env: Optional[dict] = None
) -> tuple:
    """
    Run *command* inside *work_path* on this machine and return (returncode, stdout, stderr).
    Only for runs without a container (see bash_tool).

    *env* is the environment the command inherits: a managed user's shell
    gets the server's environment with the operator's keys taken out
    (``_host_environment``), so ``env`` in that shell names nothing secret.
    """
    encoding = _detect_encoding()

    if sys.platform == "win32":
        # cmd.exe needs double-quoted paths and /d to change drives.
        # Strip embedded double-quotes from the path to avoid injection.
        safe_path = str(work_path).replace('"', "")
        shell_cmd = f'cd /d "{safe_path}" && {command}'
    else:
        # shlex.quote produces single-quoted strings, valid for sh/bash.
        import shlex
        shell_cmd = f"cd {shlex.quote(str(work_path))} && {command}"

    try:
        # In a process group of its own: a timeout ends what the command
        # started too, not only its shell (utils.process_limits).
        result = run_host_command(
            shell_cmd, shell=True, timeout=timeout, encoding=encoding, env=env
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        raise TimeoutError(f"Command exceeded timeout of {timeout} seconds")


def _host_environment(factory) -> Optional[dict]:
    """What a host shell may see: nothing of the operator's, for a managed user.

    A server that runs accounts builds its users' agents with a managed
    ModelAccess (core.model_access). Those agents' commands must not be able
    to read the operator's keys out of ``os.environ`` - ``.env`` and
    ``~/.grid/.env`` are in this process's environment, and a shell started
    from it inherits them all. The local, unmanaged run (a single user who
    is the operator) keeps its environment unchanged.
    """
    try:
        from core.credentials import scrubbed_environment
    except Exception:  # pragma: no cover - a deployment without core.credentials
        return None
    access = getattr(factory, "model_access", None)
    if not getattr(access, "managed", False):
        return None
    config = getattr(factory, "config", None)
    try:
        return scrubbed_environment(None, config)
    except Exception:  # pragma: no cover - never hand a shell the raw env on error
        import os
        return scrubbed_environment(os.environ, None)


def _device_target():
    """(target, error) where this run's commands go: the chat's device, or here."""
    try:
        from core.devices import execution
    except Exception:  # pragma: no cover - a deployment without devices
        return None, None
    try:
        return execution.chosen(), None
    except execution.DeviceError as exc:
        return None, f"❌ Execution error: {exc}"


def _device_output(answer: str, command: str, description: str, caution: str, timeout: int) -> str:
    """shell_exec's answer (exit code, stdout, stderr) in the shape bash_tool gives."""
    try:
        payload = json.loads(answer)
    except (TypeError, ValueError):
        payload = {"stdout": answer, "stderr": "", "exit_code": 0}
    if not isinstance(payload, dict):
        payload = {"stdout": answer, "stderr": "", "exit_code": 0}
    if payload.get("timed_out"):
        return f"⏱️ Command timed out on the device after {timeout} seconds"
    stdout = payload.get("stdout") or ""
    stderr = payload.get("stderr") or ""
    returncode = payload.get("exit_code", 0) or 0
    parts = []
    if description:
        parts.append(f"📋 {description}")
    parts.append(f"$ {command}")
    if stdout:
        parts.append(_truncate(stdout))
    if stderr:
        parts.append(f"stderr:\n{_truncate(stderr)}")
    if returncode != 0:
        parts.append(f"⚠️ Exit code: {returncode}")
    return caution + "\n\n".join(parts)


def _run_on_device(target, command: str, working_dir: str, timeout: int) -> str:
    """bash_tool on the device: shell_exec, keeping its arguments."""
    from core.devices import execution

    answer = execution.call(
        target,
        "shell_exec",
        {"command": command, "working_dir": working_dir or ".", "timeout": timeout},
    )
    return answer


@function_tool
def bash_tool(
    command: str,
    working_dir: str = ".",
    timeout: int = 60,
    description: str = "",
) -> str:
    """
    Executes shell commands in the working directory with security checks.

    Args:
        command:     Command to execute
        working_dir: Working directory (default current)
        timeout:     Timeout in seconds (1–300)
        description: Command description for display

    Returns:
        Execution result (stdout + stderr)
    """
    # --- Validate timeout --------------------------------------------------
    timeout = max(1, min(int(timeout), 300))

    # --- Security check ----------------------------------------------------
    danger_reason = _is_dangerous(command)
    if danger_reason:
        return f"❌ Command blocked: {danger_reason}"

    caution_prefix = "⚠️ Potentially dangerous command\n" if _is_caution(command) else ""

    # --- On the user's device, when the chat works on one ------------------
    target, failure = _device_target()
    if failure:
        return failure
    if target is not None:
        from core.devices import execution

        try:
            answer = _run_on_device(target, command, working_dir, timeout)
        except execution.DeviceError as exc:
            return f"❌ Execution error: {exc}"
        return _device_output(answer, command, description, caution_prefix, timeout)

    # --- Resolve working directory (sandbox enforced) ----------------------
    visible_dir = display_agent_path_auto(working_dir)
    try:
        resolved_dir = resolve_agent_path_auto(working_dir)
    except ValueError as exc:
        return f"❌ {exc}"

    work_path = Path(resolved_dir)
    if not work_path.exists():
        return f"❌ Working directory does not exist: {visible_dir}"
    if not work_path.is_dir():
        return f"❌ Path is not a directory: {visible_dir}"

    # --- Execute: in the run's container when it has one, else here -------
    factory = get_current_factory()
    container_id = getattr(factory, "container_id", None)
    try:
        if container_id:
            # The directory's path in the container comes from one mapper
            # (utils.path_utils.container_path), never from gluing the mount
            # prefix onto a display path: /user and /project are mounted at
            # their own paths, not under /workspace.
            container_dir = container_path(resolved_dir, factory)
            returncode, stdout, stderr = _run_in_container(command, container_id, container_dir, timeout)
        else:
            returncode, stdout, stderr = _run_command(
                command, work_path, timeout, env=_host_environment(factory)
            )
    except TimeoutError as exc:
        return f"⏱️ {exc}"
    except Exception as exc:
        return f"❌ Execution error: {exc}"

    # --- Format output -----------------------------------------------------
    parts = []
    if description:
        parts.append(f"📋 {description}")
    parts.append(f"$ {command}")
    if stdout:
        parts.append(_truncate(stdout))
    if stderr:
        parts.append(f"stderr:\n{_truncate(stderr)}")
    if returncode != 0:
        parts.append(f"⚠️ Exit code: {returncode}")

    return caution_prefix + "\n\n".join(parts)


# Where these tools act (utils.tool_isolation): commands run in the run's container when there is one
from utils.tool_isolation import CONTAINER as _CONTAINER  # noqa: E402

TOOL_ISOLATION = {
    "bash_tool": _CONTAINER,
}

# What these tools do (utils.tool_effects): the shell command is in `command`
from utils import tool_effects as _effects  # noqa: E402

TOOL_EFFECTS = {
    "bash_tool": _effects.run("command", "working_dir"),
}

#: A command runs where the code is: on the chat's device when it has one (the
#: node's ``shell_exec``), so an auto-run ``${working_directory}`` of it means
#: the device's own folder (read by core.factory.auto_run).
TOOL_EXECUTES_ON_DEVICE = {
    "bash_tool": True,
}
