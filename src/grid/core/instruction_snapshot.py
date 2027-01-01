"""Совместимый шим: модуль перенесён в :mod:`core.conversation.instruction_snapshot`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.instruction_snapshot", run_name="__main__", alter_sys=True)
else:
    from core.conversation import instruction_snapshot as _target

    sys.modules[__name__] = _target
