"""Совместимый шим: модуль перенесён в :mod:`core.conversation.conversation_catalog`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.conversation.conversation_catalog", run_name="__main__", alter_sys=True)
else:
    from core.conversation import conversation_catalog as _target

    sys.modules[__name__] = _target
