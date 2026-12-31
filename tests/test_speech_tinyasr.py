"""The TinyASR provider, against a stand-in for its command."""

import os
import stat

import pytest

from telegram_mcp import speech, transcription
from telegram_mcp.speech.tinyasr import TinyAsr, _segments

OUTPUT = (
    '{"language":"uk","pieces":[[{"text":"Привіт,","start":0.5,"end":0.9},'
    '{"text":"світе.","start":1.0,"end":1.4}],[{"text":"Далі","start":2.0,"end":2.3}]]}'
)


@pytest.fixture
def install(tmp_path, monkeypatch):
    def make(script, decoder="printf pcm"):
        for name, body in (
            ("tinyasr-cli", script),
            ("ffmpeg", decoder),
            ("en-ru-uk.tzf", ""),
            ("silero_vad.onnx", ""),
            ("tinylid.bin", ""),
        ):
            path = tmp_path / name
            path.write_text("#!/bin/sh\n" + body)
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("TINYASR_DIR", str(tmp_path))
        monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
        return tmp_path

    return make


@pytest.mark.asyncio
async def test_words_become_sentences_with_times(install):
    install(f"cat > /dev/null; echo '{OUTPUT}'")
    result = await transcription.transcribe_audio(b"audio", "tinyasr")
    assert result["status"] == "ok" and result["lang"] == "uk"
    assert result["text"] == "Привіт, світе. Далі"
    assert result["segments"][0] == {"start": 0.5, "end": 1.4, "text": "Привіт, світе."}


@pytest.mark.asyncio
async def test_failures_are_reported(install, monkeypatch):
    install("cat > /dev/null; echo broken model >&2; exit 1")
    assert "broken model" in (await transcription.transcribe_audio(b"x", "tinyasr"))["error"]
    install('cat > /dev/null; echo \'{"language":null,"pieces":[]}\'', decoder="exit 1")
    assert "decoded" in (await transcription.transcribe_audio(b"x", "tinyasr"))["error"]
    install('cat > /dev/null; echo \'{"language":null,"pieces":[]}\'')
    assert "empty" in (await transcription.transcribe_audio(b"x", "tinyasr"))["error"]
    install("exec sleep 30")
    monkeypatch.setenv("TINYASR_TIMEOUT_SECONDS", "0.2")
    with pytest.raises(speech.SpeechError, match="longer"):
        await TinyAsr().transcribe(b"x", None)


def test_a_missing_installation_is_explained(monkeypatch, tmp_path):
    monkeypatch.setenv("TINYASR_DIR", str(tmp_path))
    assert transcription.engine_config_error("tinyasr")
    assert "tinyasr" in transcription.ENGINES


def test_long_speech_without_stops_is_split():
    words = [{"text": "а", "start": float(i), "end": i + 1.0} for i in range(40)]
    assert len(_segments(words)) == 3
