"""Совместимый шим: модуль перенесён в :mod:`core.conversation.context`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.context", run_name="__main__", alter_sys=True)
else:
    from core.conversation import context as _target

    sys.modules[__name__] = _target
