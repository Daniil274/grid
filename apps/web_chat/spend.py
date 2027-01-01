"""Шим совместимости: модуль перенесён в ``web_chat.billing.spend``."""

import sys as _sys

from web_chat.billing import spend as _impl

_sys.modules[__name__] = _impl
