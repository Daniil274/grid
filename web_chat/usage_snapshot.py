"""Шим совместимости: модуль перенесён в ``web_chat.billing.usage_snapshot``."""

import sys as _sys

from web_chat.billing import usage_snapshot as _impl

_sys.modules[__name__] = _impl
