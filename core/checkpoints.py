"""Совместимый шим: модуль перенесён в :mod:`core.conversation.checkpoints`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.checkpoints", run_name="__main__", alter_sys=True)
else:
    from core.conversation import checkpoints as _target

    sys.modules[__name__] = _target
