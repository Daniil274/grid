"""Совместимый шим: модуль перенесён в :mod:`core.conversation.decisions`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.decisions", run_name="__main__", alter_sys=True)
else:
    from core.conversation import decisions as _target

    sys.modules[__name__] = _target
