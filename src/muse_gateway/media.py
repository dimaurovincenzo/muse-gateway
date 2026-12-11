from __future__ import annotations

import io
import subprocess

MAX_IMG = 2 * 1024 * 1024
MAX_WAV = 2 * 1024 * 1024
IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


class MediaError(ValueError):
    pass


def sniff_image(data: bytes) -> str | None:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def prepare_image(data: bytes) -> tuple[bytes, str]:
    """Accepts JPEG/PNG/GIF/WebP; above 2 MiB (Muse limit) it is re-encoded as a smaller JPEG."""
    mime = sniff_image(data)
    if mime and len(data) <= MAX_IMG:
        return data, mime
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(data)).convert("RGB")
    except Exception as exc:  # noqa: BLE001
        raise MediaError("unreadable image") from exc
    im.thumbnail((2048, 2048))
    out = io.BytesIO()
    for q in (88, 80, 70, 60, 50):
        out = io.BytesIO()
        im.save(out, "JPEG", quality=q, optimize=True)
        if out.tell() <= MAX_IMG:
            return out.getvalue(), "image/jpeg"
        if q == 60:
            im.thumbnail((im.width * 3 // 4, im.height * 3 // 4))
    raise MediaError("image too large")


def audio_to_wav(data: bytes) -> bytes:
    """Any audio ffmpeg can read -> mono WAV 16 kHz (8 kHz if needed) within 2 MiB."""
    for rate in ("16000", "8000"):
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-ac", "1", "-ar", rate, "-f", "wav", "pipe:1"],
            input=data,
            capture_output=True,
            timeout=120,
        )
        if r.returncode != 0 or not r.stdout:
            raise MediaError("unreadable audio")
        if len(r.stdout) <= MAX_WAV:
            return r.stdout
    raise MediaError("audio too long: about 2 minutes max")


def sniff_audio(data: bytes) -> str:
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:4] == b"RIFF":
        return "audio/wav"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    return "application/octet-stream"


def to_ogg_opus(data: bytes) -> bytes:
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-c:a", "libopus", "-b:a", "48k", "-f", "ogg", "pipe:1"],
        input=data,
        capture_output=True,
        timeout=120,
    )
    if r.returncode != 0 or not r.stdout:
        raise MediaError("audio conversion failed")
    return r.stdout


def duration_s(data: bytes) -> float | None:
    """Real duration by decoding everything (ffprobe on a pipe cannot tell it for streamed MP3s)."""
    try:
        r = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
            input=data,
            capture_output=True,
            timeout=60,
        )
        return round(len(r.stdout) / 16000.0, 2) if r.returncode == 0 and r.stdout else None
    except (OSError, subprocess.SubprocessError):
        return None


SPEECH_FORMATS = {
    "mp3": ("audio/mpeg", ["-f", "mp3"]),
    "opus": ("audio/ogg", ["-c:a", "libopus", "-f", "ogg"]),
    "wav": ("audio/wav", ["-f", "wav"]),
    "flac": ("audio/flac", ["-f", "flac"]),
    "aac": ("audio/aac", ["-c:a", "aac", "-f", "adts"]),
    "pcm": ("audio/L16", ["-ac", "1", "-ar", "24000", "-f", "s16le"]),
}


def convert_audio(data: bytes, fmt: str) -> tuple[bytes, str]:
    mime, args = SPEECH_FORMATS[fmt]
    if fmt == "mp3" and sniff_audio(data) == "audio/mpeg":
        return data, mime
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", *args, "pipe:1"], input=data, capture_output=True, timeout=120
    )
    if r.returncode != 0 or not r.stdout:
        raise MediaError("audio conversion failed")
    return r.stdout, mime
