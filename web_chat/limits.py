"""Шим совместимости: модуль перенесён в ``web_chat.billing.limits``."""

import sys as _sys

from web_chat.billing import limits as _impl

_sys.modules[__name__] = _impl
