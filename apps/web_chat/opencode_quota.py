"""Шим совместимости: модуль перенесён в ``web_chat.billing.opencode_quota``."""

import sys as _sys

from web_chat.billing import opencode_quota as _impl

_sys.modules[__name__] = _impl
