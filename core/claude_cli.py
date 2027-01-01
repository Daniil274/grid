"""Совместимый шим: модуль перенесён в :mod:`core.models.claude_cli`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.claude_cli", run_name="__main__", alter_sys=True)
else:
    from core.models import claude_cli as _target

    sys.modules[__name__] = _target
