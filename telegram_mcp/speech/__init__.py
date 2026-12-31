"""Speech-to-text providers.

To replace the model, write a class with the SpeechProvider methods, add it to
PROVIDERS and select it with TELEGRAM_TRANSCRIBE_ENGINE=<name>. Nothing else changes.
A provider that calls another service is written the same way.
"""

from telegram_mcp.speech.base import Segment, SpeechError, SpeechProvider, SpeechResult
from telegram_mcp.speech.tinyasr import TinyAsr

PROVIDERS: dict[str, SpeechProvider] = {"tinyasr": TinyAsr()}

__all__ = ["PROVIDERS", "Segment", "SpeechError", "SpeechProvider", "SpeechResult"]
