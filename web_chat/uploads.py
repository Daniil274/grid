"""Шим совместимости: модуль перенесён в ``web_chat.files.uploads``."""

import sys as _sys

from web_chat.files import uploads as _impl

_sys.modules[__name__] = _impl
