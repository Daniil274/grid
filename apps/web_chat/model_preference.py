"""Шим совместимости: модуль перенесён в ``web_chat.billing.model_preference``."""

import sys as _sys

from web_chat.billing import model_preference as _impl

_sys.modules[__name__] = _impl
