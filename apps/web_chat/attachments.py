"""Шим совместимости: модуль перенесён в ``web_chat.files.attachments``."""

import sys as _sys

from web_chat.files import attachments as _impl

_sys.modules[__name__] = _impl
