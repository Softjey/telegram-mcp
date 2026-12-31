"""The contract between the server and a speech-to-text model."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Protocol


class SpeechError(Exception):
    """A transcription failed; the text is shown to the caller."""


@dataclass
class Segment:
    start: float  # seconds
    end: float
    text: str


@dataclass
class SpeechResult:
    text: str
    language: Optional[str] = None
    segments: list[Segment] = field(default_factory=list)


class SpeechProvider(Protocol):
    def unavailable(self) -> Optional[str]:
        """Why this provider cannot run here, or None. Cheap: checked before downloads."""

    async def transcribe(self, audio: bytes, language: Optional[str]) -> SpeechResult:
        """Transcribe one recording in any common container. Raises SpeechError."""
