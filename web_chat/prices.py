"""Шим совместимости: модуль перенесён в ``web_chat.billing.prices``.

``python -m web_chat.prices`` продолжает работать через этот шим.
"""

import sys as _sys

if __name__ == "__main__":
    from web_chat.billing.prices import main as _main

    raise SystemExit(_main())

from web_chat.billing import prices as _impl

_sys.modules[__name__] = _impl
