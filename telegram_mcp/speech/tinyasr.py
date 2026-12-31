"""Telegram's TinyASR, run as a short-lived process.

``ffmpeg | tinyasr-cli`` exists only while a recording is transcribed, so an idle server
holds no model in memory. Build the command and fetch its model with
speech/tinyasr/build.sh, and point TINYASR_DIR at the result.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from telegram_mcp.speech.base import Segment, SpeechError, SpeechResult

SENTENCE_END = (".", "!", "?", "…")
MAX_SEGMENT_SECONDS = 15.0


def _timeout() -> float:
    try:
        return float(os.getenv("TINYASR_TIMEOUT_SECONDS", "") or 45)
    except ValueError:
        return 45.0


def _segments(words: list[dict]) -> list[Segment]:
    """Join timed words into sentences."""
    out: list[Segment] = []
    line: list[dict] = []
    for word in words:
        line.append(word)
        long = word["end"] - line[0]["start"] >= MAX_SEGMENT_SECONDS
        if long or word["text"].rstrip().endswith(SENTENCE_END):
            out.append(_join(line))
            line = []
    if line:
        out.append(_join(line))
    return out


def _join(words: list[dict]) -> Segment:
    text = " ".join(" ".join(word["text"] for word in words).split())
    return Segment(start=words[0]["start"], end=words[-1]["end"], text=text)


class TinyAsr:
    def __init__(self):
        self._one_at_a_time: Optional[asyncio.Semaphore] = None
        self._loop = None

    def _files(self) -> list[Path]:
        home = Path(os.getenv("TINYASR_DIR", "/opt/tinyasr"))
        model = os.getenv("TINYASR_MODEL", "en-ru-uk")
        return [
            home / name
            for name in ("tinyasr-cli", f"{model}.tzf", "silero_vad.onnx", "tinylid.bin")
        ]

    def unavailable(self) -> Optional[str]:
        if not shutil.which("ffmpeg"):
            return "tinyasr needs ffmpeg on this server."
        if not all(path.is_file() for path in self._files()):
            return (
                "TinyASR is not installed on this server (speech/tinyasr/build.sh, TINYASR_DIR)."
            )
        return None

    def _gate(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._one_at_a_time is None or self._loop is not loop:
            self._one_at_a_time, self._loop = asyncio.Semaphore(1), loop
        return self._one_at_a_time

    async def transcribe(self, audio: bytes, language: Optional[str]) -> SpeechResult:
        async with self._gate():
            # A file, not a pipe: MP4 video notes keep their index at the end.
            with tempfile.NamedTemporaryFile(prefix="tinyasr-") as source:
                source.write(audio)
                source.flush()
                output = await self._run(source.name, language)
        try:
            data = json.loads(output)
            words = [word for piece in data["pieces"] for word in piece]
            segments = _segments(words)
        except (ValueError, KeyError, TypeError) as e:
            raise SpeechError("unreadable model output") from e
        text = " ".join(segment.text for segment in segments)
        return SpeechResult(text=text, language=data["language"], segments=segments)

    async def _run(self, path: str, language: Optional[str]) -> bytes:
        cli, model, vad, lid = map(str, self._files())
        threads = os.getenv("TINYASR_THREADS", "2")
        read_end, write_end = os.pipe()
        processes = []
        try:
            try:
                processes.append(
                    await asyncio.create_subprocess_exec(
                        *("ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn"),
                        *("-ac", "1", "-ar", "16000", "-f", "f32le", "pipe:1"),
                        stdout=write_end,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                )
                processes.append(
                    await asyncio.create_subprocess_exec(
                        *(cli, model, vad, lid, language or "auto", threads),
                        stdin=read_end,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                )
            finally:
                os.close(read_end)
                os.close(write_end)
            decoder, recognizer = processes
            async with asyncio.timeout(_timeout()):
                output, errors = await recognizer.communicate()
                await decoder.wait()
            if recognizer.returncode:
                raise SpeechError(errors.decode("utf-8", "replace").strip()[:200] or "crashed")
            if decoder.returncode:
                raise SpeechError("the recording could not be decoded")
            return output
        except TimeoutError as e:
            raise SpeechError(f"took longer than {_timeout():g} s") from e
        except OSError as e:
            raise SpeechError(f"could not start: {e.strerror}") from e
        finally:
            for process in processes:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
