"""Совместимый шим: модуль перенесён в :mod:`core.conversation.context_budget`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.context_budget", run_name="__main__", alter_sys=True)
else:
    from core.conversation import context_budget as _target

    sys.modules[__name__] = _target
