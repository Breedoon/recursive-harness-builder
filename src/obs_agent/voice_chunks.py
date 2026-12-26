"""Stream sample-exact, pause-cut WAVs into the existing bounded voice lane."""

from __future__ import annotations

import asyncio
import math
import tempfile
import wave
from array import array
from collections.abc import AsyncIterator
from pathlib import Path

_RATE = 16000
_BYTES_PER_SECOND = 2 * _RATE
_WINDOW_SECONDS = 180  # 5.76 MB PCM, under both voice-asr limits
_FRAME_SAMPLES = _RATE // 50  # 20 ms
_LOOKBACK_FRAMES = 40 * 50
_MIN_PAUSE_FRAMES = 14  # 280 ms, with a quiet margin on both sides of the cut


def _pause_cut(pcm: bytes) -> int:
    """Return a byte offset inside a real pause, or defer to whole-audio ASR."""
    samples = array("h", pcm[-2 * _FRAME_SAMPLES * _LOOKBACK_FRAMES:])
    energies = []
    for i in range(0, len(samples), _FRAME_SAMPLES):
        frame = samples[i:i + _FRAME_SAMPLES]
        energies.append(sum(sample * sample for sample in frame) // len(frame))
    pauses = []
    start = None
    for i, energy in enumerate(energies):
        # Use the quieter side of a level change so a loud utterance can't
        # make the first words of the next, much softer one look silent.
        left = sorted(energies[max(0, i - 100):i + 1])
        right = sorted(energies[i:i + 101])
        spoken_level = min(left[len(left) * 9 // 10], right[len(right) * 9 // 10])
        if energy <= min(260**2, max(8**2, spoken_level // 64)):
            if start is None:
                start = i
        elif start is not None:
            if i - start >= _MIN_PAUSE_FRAMES:
                pauses.append((i - start, i))
            start = None
    if start is not None and len(energies) - start >= _MIN_PAUSE_FRAMES:
        pauses.append((len(energies) - start, len(energies)))
    if not pauses:
        raise ValueError("no safe pause for voice chunk")
    # Prefer a gap between phrases (0.8 s, then 0.5 s), using the latest
    # one within each tier. Leave half of the full gap on either side.
    length, end = max(pauses, key=lambda x: (x[0] >= 40, x[0] >= 25, x[1] if x[0] >= 25 else x[0], x[1]))
    center = end - (length + 1) // 2
    return len(pcm) - 2 * _FRAME_SAMPLES * (len(energies) - center)


def _write_pcm(path: Path, pcm: memoryview) -> None:
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, _RATE, 0, "NONE", "not compressed"))
        out.writeframes(pcm)


def _write_chunk(path: Path, pcm: bytes, *, cut_at_pause: bool) -> int:
    end = _pause_cut(pcm) if cut_at_pause else len(pcm)
    _write_pcm(path, memoryview(pcm)[:end])
    return end


async def _finish_write(func, *args, **kwargs):
    # The worker must finish before the generator removes its private folder.
    writer = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(writer)
    except asyncio.CancelledError:
        await asyncio.gather(writer, return_exceptions=True)
        raise


def _recut(path: Path, horizon_percent: int) -> tuple[Path, Path, float] | None:
    with wave.open(str(path)) as source:
        frames = source.getnframes()
        pcm = source.readframes(frames)
    if frames < 45 * _RATE:
        return None
    horizon = (frames * horizon_percent // 100 // _FRAME_SAMPLES) * _FRAME_SAMPLES * 2
    try:
        cut = _pause_cut(pcm[:horizon])
    except ValueError:
        return None
    if cut < len(pcm) // 4:
        return None
    left, right = path.with_name("recut-left.wav"), path.with_name("recut-right.wav")
    _write_pcm(left, memoryview(pcm)[:cut])
    _write_pcm(right, memoryview(pcm)[cut:])
    return left, right, cut / _BYTES_PER_SECOND


async def recut(path: Path, horizon_percent: int) -> tuple[Path, Path, float] | None:
    """Split a rejected WAV at a second pause, preserving its exact samples."""
    return await _finish_write(_recut, path, horizon_percent)


async def chunks(audio: Path, workspace: Path, duration: float) -> AsyncIterator[tuple[Path, float, float]]:
    """Yield (file, start, end). No overlap, silence removal, seek, or re-decode."""
    if not math.isfinite(duration) or duration <= _WINDOW_SECONDS:
        raise ValueError("invalid long voice duration")
    # Decode once. The reader pauses ffmpeg at twice its limit: about one
    # window of PCM can get ahead while the GPU decodes, not a whole recording.
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1",
        "-protocol_whitelist", "file,pipe", "-i", str(audio.resolve()),
        "-map", "0:a:0", "-ac", "1", "-ar", str(_RATE), "-f", "s16le", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=_WINDOW_SECONDS * _BYTES_PER_SECOND // 2,
    )
    carry = b""
    start = 0
    try:
        with tempfile.TemporaryDirectory(prefix="voice-chunks-", dir=workspace) as work:
            path = Path(work) / "chunk.wav"
            while True:
                remaining = duration - start / _BYTES_PER_SECOND
                # Don't strand a few spoken words in an almost context-free tail.
                seconds = int(remaining) - 40 if 175 <= remaining <= 210 else _WINDOW_SECONDS
                window = seconds * _BYTES_PER_SECOND
                try:
                    pcm = carry + await asyncio.wait_for(proc.stdout.readexactly(window - len(carry)), 8.0)
                    at_end = False
                except asyncio.IncompleteReadError as exc:
                    pcm = carry + exc.partial
                    at_end = True
                    if await proc.wait() != 0:
                        raise ValueError("voice PCM decoding failed") from None
                if (start + len(pcm)) / _BYTES_PER_SECOND > duration + 5 or len(pcm) % 2:
                    raise ValueError("voice PCM does not match the advertised duration")
                if at_end and abs((start + len(pcm)) / _BYTES_PER_SECOND - duration) > 5:
                    raise ValueError("voice PCM does not match the advertised duration")
                if not pcm:
                    return
                end = await _finish_write(_write_chunk, path, pcm, cut_at_pause=not at_end)
                yield path, start / _BYTES_PER_SECOND, (start + end) / _BYTES_PER_SECOND
                start += end
                if at_end:
                    return
                carry = pcm[end:]
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        # Drain the bounded pipe even on cancellation: waiting on a process
        # with an unread stdout transport can otherwise hang after SIGKILL.
        await proc.communicate()
