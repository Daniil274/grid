"""Шим совместимости: модуль перенесён в ``web_chat.media.ui_document``."""

import sys as _sys

from web_chat.media import ui_document as _impl

_sys.modules[__name__] = _impl
