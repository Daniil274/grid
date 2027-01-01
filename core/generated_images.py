"""Совместимый шим: модуль перенесён в :mod:`core.models.generated_images`."""

import sys

if __name__ == "__main__":
    import runpy

    runpy.run_module("core.models.generated_images", run_name="__main__", alter_sys=True)
else:
    from core.models import generated_images as _target

    sys.modules[__name__] = _target
