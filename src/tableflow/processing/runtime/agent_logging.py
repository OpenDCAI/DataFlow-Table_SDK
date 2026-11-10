"""Console-safe logging for the Processing interaction loop."""
# Portions adapted from SWE-agent (MIT); original copyright and permission
# notice: ../LICENSE.swe-agent and agent_state.py.
from __future__ import annotations

import logging
import os
import threading
from rich.logging import RichHandler
from rich.text import Text

def _interpret_level(level: int | str | None, *, default=logging.DEBUG) -> int:
    if not level:
        return default
    if isinstance(level, int):
        return level
    if level.isnumeric():
        return int(level)
    return getattr(logging, level.upper())

class _RichHandlerWithEmoji(RichHandler):
    def __init__(self, emoji: str, *args, **kwargs):
        """Subclass of RichHandler that adds an emoji to the log message."""
        super().__init__(*args, **kwargs)
        if not emoji.endswith(" "):
            emoji += " "
        self.emoji = emoji

    def _console_text(self, value: str) -> str:
        """Adapt only displayed text; UTF-8 audit handlers keep the original."""
        encoding = getattr(self.console.file, "encoding", None) or "utf-8"
        return value.encode(encoding, errors="backslashreplace").decode(encoding)

    def get_level_text(self, record: logging.LogRecord) -> Text:
        level_name = record.levelname.replace("WARNING", "WARN")
        return Text.styled(self._console_text(self.emoji + level_name).ljust(10), f"logging.level.{level_name.lower()}")

    def render_message(self, record: logging.LogRecord, message: str):
        return super().render_message(record, self._console_text(message))

_LOG_LOCK = threading.Lock()


def get_logger(name: str, *, emoji: str = "") -> logging.Logger:
    logger = logging.getLogger(name)
    with _LOG_LOCK:
        if not logger.hasHandlers():
            handler = _RichHandlerWithEmoji(emoji=emoji, show_time=False, show_path=False)
            level = os.environ.get("DF_PROCESSING_LOG_LEVEL", os.environ.get("SWE_AGENT_LOG_STREAM_LEVEL"))
            handler.setLevel(_interpret_level(level))
            logger.setLevel(logging.DEBUG)
            logger.addHandler(handler)
            logger.propagate = False
    return logger
