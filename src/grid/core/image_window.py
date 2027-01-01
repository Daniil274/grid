"""Совместимый шим: модуль перенесён в :mod:`core.models.image_window`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.image_window", run_name="__main__", alter_sys=True)
else:
    from core.models import image_window as _target

    sys.modules[__name__] = _target
