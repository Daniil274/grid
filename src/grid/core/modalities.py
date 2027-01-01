"""Совместимый шим: модуль перенесён в :mod:`core.models.modalities`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.modalities", run_name="__main__", alter_sys=True)
else:
    from core.models import modalities as _target

    sys.modules[__name__] = _target
