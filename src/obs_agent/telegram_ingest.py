"""Telegram inbound media normalization and temp-file management."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import math
import mimetypes
import os
import re
import shutil
import signal
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from obs_agent.voice_chunks import chunks, recut

if TYPE_CHECKING:
    from telegram import Message, Update


_WHITESPACE_RE = re.compile(r"\s+")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_GPU_TRANSCRIPTION_BUSY = "GPU transcription busy; retry later"
_GPU_TRANSCRIPTION_UNSUPPORTED = (
    "GPU voice transcription supports notes up to 180 seconds during initial rollout; "
    "retry with a shorter note"
)
_GPU_TRANSCRIPTION_WAIT_EXPIRED = "GPU transcription wait expired; retry later"
_SAFE_TRANSCRIPTION_TERMINALS = (
    _GPU_TRANSCRIPTION_BUSY,
    _GPU_TRANSCRIPTION_UNSUPPORTED,
    _GPU_TRANSCRIPTION_WAIT_EXPIRED,
)
TranscriptionProgress = Callable[[str], Awaitable[None]]

logger = logging.getLogger(__name__)
_DEFAULT_FAST_VOICE = "/workspace/runtime/bin/voice-asr"
_TRANSCRIPTION_GPU_FIFO = Path("/workspace/runtime/transcription/run/gpu-fifo")
_FAST_MAX_SECONDS = 185.0
_FAST_CALL_TIMEOUT = 16.0
_DEFAULT_CPU_PYTHON = "/workspace/runtime/transcription/venv/bin/python"
_DEFAULT_CPU_SCRIPT = "/workspace/runtime/transcription/transcribe_faster_whisper.py"
_CPU_TRANSCRIPTION_PROGRESS = "GPU transcription unavailable; using CPU. This will take longer."
_CPU_OUTER_TIMEOUT_SECONDS = 1800.0
_GPU_FULL_OUTER_TIMEOUT_SECONDS = 5700.0
# A recording this long would outlive the CPU cap (a 79-minute note was killed
# at 30 minutes on 2026-12-25), so it waits for the GPU first.
LONG_VOICE_SECONDS = 600.0


def voice_seconds(voice: Any) -> float:
    value = getattr(voice, "duration", 0) or 0
    total = getattr(value, "total_seconds", None)
    return float(total() if total else value)


def _probe_gpu_ready_now() -> bool:
    """Use ordinary CUDA for short notes only when it can start now."""
    import urllib.request

    url = os.environ.get("OBS_TRANSCRIPTION_HEALTH_URL", "http://obs-transcription:8765/ready")
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=4.0) as response:
            value = json.loads(response.read())
        return value.get("ok") is True and value.get("ready_now") is True
    except Exception:
        return False


def write_voice_stage(folder: Path, stage: str, **fields: Any) -> None:
    """Persist operational timings without saving message text or Telegram tokens."""
    try:
        fd = os.open(folder / "timing.jsonl", os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as out:
            out.write(json.dumps({"at": time.time(), "stage": stage, **fields}) + "\n")
    except (OSError, TypeError, ValueError):
        logger.debug("Could not write voice stage %s", stage, exc_info=True)


@dataclass(frozen=True)
class DownloadedAttachment:
    kind: str
    original_filename: str
    stored_path: Path | None
    mime_type: str | None = None
    size_bytes: int | None = None
    download_error: str | None = None
    transcript_path: Path | None = None
    transcript_text: str | None = None
    transcription_error: str | None = None
    transcription_correlation_id: str | None = None
    message_id: int | None = None
    media_group_id: str | None = None
    unsupported_detail: str | None = None
    duration_seconds: float = 0.0


@dataclass(frozen=True)
class NormalizedInbound:
    agent_text: str
    attachments: list[DownloadedAttachment] = field(default_factory=list)
    user_warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _AttachmentSpec:
    kind: str
    source: Any
    original_filename: str
    mime_type: str | None
    size_bytes: int | None


# Names the process transcribing a voice message, beside its audio. A restart
# ends OBS alone, so the next start has to stop the transcription left running.
_RUNNER_MARK = "transcribing.pid"


async def _stop_left_over(folder: Path) -> None:
    try:
        pid = int((folder / _RUNNER_MARK).read_text())
        command = Path(f"/proc/{pid}/cmdline").read_bytes()
    except (OSError, ValueError):
        return
    if pid <= 1 or os.fsencode(f"{folder}/") not in command:
        return  # finished, or the number now belongs to something else
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pid, sig)
        except ProcessLookupError:
            return
        for _ in range(50):
            await asyncio.sleep(0.1)
            try:
                if not Path(f"/proc/{pid}/cmdline").read_bytes():
                    return
            except OSError:
                return


class TelegramInboundNormalizer:
    """Normalizes Telegram updates into one agent-facing string."""

    def __init__(
        self,
        *,
        temp_root: Path,
        transcription_script: Path,
        cpu_python: Path | None = None,
        cpu_script: Path | None = None,
        fast_voice_script: Path | None = None,
        voice_root: Path | None = None,
    ) -> None:
        self._temp_root = temp_root
        # Voice audio and transcripts outlive restarts; the temp root does not.
        self._voice_root = voice_root
        self._transcription_script = transcription_script
        self._cpu_python = cpu_python or Path(
            os.environ.get("OBS_TRANSCRIPTION_CPU_PYTHON", _DEFAULT_CPU_PYTHON)
        )
        self._cpu_script = cpu_script or Path(
            os.environ.get("OBS_TRANSCRIPTION_CPU_SCRIPT", _DEFAULT_CPU_SCRIPT)
        )
        self._fast_voice_script = fast_voice_script or Path(
            os.environ.get("OBS_FAST_VOICE_SCRIPT", _DEFAULT_FAST_VOICE)
        )
        self._long_voice_slot = asyncio.Lock()
        self._boot_id = uuid.uuid4().hex
        self._boot_root = self._temp_root / self._boot_id
        self._initialized = False

    @property
    def temp_root(self) -> Path:
        return self._temp_root

    @property
    def voice_root(self) -> Path | None:
        return self._voice_root

    @property
    def boot_root(self) -> Path:
        return self._boot_root

    def initialize(self) -> None:
        """Purge the temp root once and create a fresh boot-scoped workspace."""
        shutil.rmtree(self._temp_root, ignore_errors=True)
        self._boot_root.mkdir(parents=True, exist_ok=True)
        self._initialized = True

    async def normalize_update(
        self,
        update: Update,
        *,
        transcription_progress: TranscriptionProgress | None = None,
    ) -> NormalizedInbound:
        """Normalize a single Telegram update."""
        message = update.effective_message
        if message is None:
            return NormalizedInbound(agent_text="")
        return await self._normalize_messages(
            [message],
            transcription_progress=transcription_progress,
        )

    async def normalize_media_group(
        self,
        updates: list[Update],
        *,
        transcription_progress: TranscriptionProgress | None = None,
    ) -> NormalizedInbound:
        """Normalize a media-group album into one logical agent input."""
        messages = [update.effective_message for update in updates if update.effective_message is not None]
        if not messages:
            return NormalizedInbound(agent_text="")
        return await self._normalize_messages(
            messages,
            transcription_progress=transcription_progress,
        )

    async def _normalize_messages(
        self,
        messages: list[Message],
        *,
        transcription_progress: TranscriptionProgress | None,
    ) -> NormalizedInbound:
        self._ensure_initialized()
        first = messages[0]
        scope_id = str(first.media_group_id or first.message_id)
        message_dir = self._boot_root / str(first.chat_id) / scope_id
        message_dir.mkdir(parents=True, exist_ok=True)

        text_parts = self._collect_text_parts(messages)
        attachments: list[DownloadedAttachment] = []
        user_warnings: list[str] = []

        for message in messages:
            specs = self._extract_specs(message)
            if not specs and message.effective_attachment is not None:
                attachments.append(
                    DownloadedAttachment(
                        kind="unsupported",
                        original_filename="",
                        stored_path=None,
                        message_id=message.message_id,
                        media_group_id=message.media_group_id,
                        unsupported_detail=type(message.effective_attachment).__name__,
                    )
                )
                continue

            for spec in specs:
                downloaded = await self._download_spec(
                    spec,
                    message=message,
                    dest_dir=message_dir,
                    transcription_progress=transcription_progress,
                )
                attachments.append(downloaded)
                if downloaded.download_error:
                    user_warnings.append(
                        "attachment download failed inside Telegram; the agent received a system note with the error"
                    )
                if downloaded.transcription_error:
                    terminal_warning = next(
                        (
                            terminal
                            for terminal in _SAFE_TRANSCRIPTION_TERMINALS
                            if terminal in downloaded.transcription_error
                        ),
                        None,
                    )
                    user_warnings.append(
                        terminal_warning
                        or "voice transcription failed retryably; resend the voice note later if needed"
                    )

        agent_parts: list[str] = []
        if text_parts:
            agent_parts.append("\n\n".join(text_parts))
        for attachment in attachments:
            note = self._attachment_note(attachment)
            if note:
                agent_parts.append(note)
            if attachment.transcript_text:
                agent_parts.append(attachment.transcript_text)

        return NormalizedInbound(
            agent_text="\n\n".join(part for part in agent_parts if part.strip()),
            attachments=attachments,
            user_warnings=user_warnings,
        )

    def _ensure_initialized(self) -> None:
        if not self._initialized:
            self._boot_root.mkdir(parents=True, exist_ok=True)
            self._initialized = True

    def _collect_text_parts(self, messages: list[Message]) -> list[str]:
        parts: list[str] = []
        for message in messages:
            candidate = (message.text or message.caption or "").strip()
            if not candidate:
                continue
            if candidate not in parts:
                parts.append(candidate)
        return parts

    def _extract_specs(self, message: Message) -> list[_AttachmentSpec]:
        specs: list[_AttachmentSpec] = []
        if message.photo:
            photo = message.photo[-1]
            specs.append(
                _AttachmentSpec(
                    kind="photo",
                    source=photo,
                    original_filename=self._fallback_filename(
                        kind="photo",
                        file_unique_id=getattr(photo, "file_unique_id", None),
                        mime_type="image/jpeg",
                    ),
                    mime_type="image/jpeg",
                    size_bytes=getattr(photo, "file_size", None),
                )
            )
        if message.document:
            document = message.document
            specs.append(
                _AttachmentSpec(
                    kind="document",
                    source=document,
                    original_filename=document.file_name or self._fallback_filename(
                        kind="document",
                        file_unique_id=getattr(document, "file_unique_id", None),
                        mime_type=document.mime_type,
                    ),
                    mime_type=document.mime_type,
                    size_bytes=document.file_size,
                )
            )
        if message.video:
            video = message.video
            specs.append(
                _AttachmentSpec(
                    kind="video",
                    source=video,
                    original_filename=getattr(video, "file_name", None)
                    or self._fallback_filename(
                        kind="video",
                        file_unique_id=getattr(video, "file_unique_id", None),
                        mime_type=video.mime_type,
                    ),
                    mime_type=video.mime_type,
                    size_bytes=video.file_size,
                )
            )
        if message.voice:
            voice = message.voice
            specs.append(
                _AttachmentSpec(
                    kind="voice",
                    source=voice,
                    original_filename=self._fallback_filename(
                        kind="voice",
                        file_unique_id=getattr(voice, "file_unique_id", None),
                        mime_type=voice.mime_type or "audio/ogg",
                    ),
                    mime_type=voice.mime_type,
                    size_bytes=voice.file_size,
                )
            )
        if message.audio:
            audio = message.audio
            specs.append(
                _AttachmentSpec(
                    kind="audio",
                    source=audio,
                    original_filename=audio.file_name or self._fallback_filename(
                        kind="audio",
                        file_unique_id=getattr(audio, "file_unique_id", None),
                        mime_type=audio.mime_type,
                    ),
                    mime_type=audio.mime_type,
                    size_bytes=audio.file_size,
                )
            )
        if message.video_note:
            video_note = message.video_note
            specs.append(
                _AttachmentSpec(
                    kind="video_note",
                    source=video_note,
                    original_filename=self._fallback_filename(
                        kind="video_note",
                        file_unique_id=getattr(video_note, "file_unique_id", None),
                        mime_type="video/mp4",
                    ),
                    mime_type="video/mp4",
                    size_bytes=video_note.file_size,
                )
            )
        if message.animation:
            animation = message.animation
            specs.append(
                _AttachmentSpec(
                    kind="animation",
                    source=animation,
                    original_filename=getattr(animation, "file_name", None)
                    or self._fallback_filename(
                        kind="animation",
                        file_unique_id=getattr(animation, "file_unique_id", None),
                        mime_type=animation.mime_type,
                    ),
                    mime_type=animation.mime_type,
                    size_bytes=animation.file_size,
                )
            )
        if message.sticker:
            sticker = message.sticker
            specs.append(
                _AttachmentSpec(
                    kind="sticker",
                    source=sticker,
                    original_filename=self._fallback_filename(
                        kind="sticker",
                        file_unique_id=getattr(sticker, "file_unique_id", None),
                        mime_type="image/webp",
                    ),
                    mime_type="image/webp",
                    size_bytes=sticker.file_size,
                )
            )
        return specs

    async def _download_spec(
        self,
        spec: _AttachmentSpec,
        *,
        message: Message,
        dest_dir: Path,
        transcription_progress: TranscriptionProgress | None,
    ) -> DownloadedAttachment:
        if spec.kind == "voice" and self._voice_root is not None:
            dest_dir = self._voice_root / str(message.chat_id) / str(message.message_id)
            dest_dir.mkdir(parents=True, exist_ok=True)
            await _stop_left_over(dest_dir)
        kept = dest_dir / self._sanitize_filename(
            spec.original_filename, suffix=Path(spec.original_filename).suffix,
        )
        try:
            # A voice message resumed after a restart is already here.
            if (spec.kind == "voice" and self._voice_root is not None and kept.is_file()
                    and kept.stat().st_size == spec.size_bytes):
                stored_path = kept
            else:
                telegram_file = await spec.source.get_file()
                stored_path = await self._download_file(telegram_file, dest_dir, spec)
        except Exception as exc:
            detail = _normalize_whitespace(str(exc)) or type(exc).__name__
            return DownloadedAttachment(
                kind=spec.kind,
                original_filename=spec.original_filename,
                stored_path=None,
                mime_type=spec.mime_type,
                size_bytes=spec.size_bytes,
                download_error=detail,
                message_id=message.message_id,
                media_group_id=message.media_group_id,
            )

        downloaded = DownloadedAttachment(
            kind=spec.kind,
            original_filename=spec.original_filename,
            stored_path=stored_path,
            mime_type=spec.mime_type,
            size_bytes=spec.size_bytes,
            message_id=message.message_id,
            media_group_id=message.media_group_id,
        )

        if spec.kind != "voice":
            return downloaded

        transcript_path = stored_path.with_suffix(".md")
        title = transcript_path.stem
        correlation_id = uuid.uuid4().hex
        duration = voice_seconds(spec.source)
        try:
            # A restart may find the completed transcript before pending.json was
            # cleared. Its decode already has an ID; do not invent another one.
            cached = None
            if self._voice_root is not None and transcript_path.is_file():
                previous = transcript_path.read_text(encoding="utf-8", errors="replace")
                header, found, _ = previous.partition("# Transcript")
                prior_id = re.search(r'^correlation_id: "([0-9a-f]{32})"$', header, re.MULTILINE)
                if found and prior_id and _has_complete_status(header):
                    cached = previous
                    correlation_id = prior_id[1]
            write_voice_stage(dest_dir, "audio_ready", correlation_id=correlation_id, duration_seconds=duration)
            if cached is None:
                transcription_kwargs: dict[str, Any] = {
                    "audio_file": stored_path,
                    "title": title,
                    "dest_dir": dest_dir,
                    "correlation_id": correlation_id,
                }
                if duration > 0:
                    transcription_kwargs["duration"] = duration
                if transcription_progress is not None:
                    transcription_kwargs["transcription_progress"] = transcription_progress
                await self._run_transcription(**transcription_kwargs)
                cached = transcript_path.read_text(encoding="utf-8", errors="replace")
            transcript_text = _agent_transcript(cached, duration)
            write_voice_stage(dest_dir, "text_ready", correlation_id=correlation_id)
            return DownloadedAttachment(
                kind=downloaded.kind,
                original_filename=downloaded.original_filename,
                stored_path=downloaded.stored_path,
                mime_type=downloaded.mime_type,
                size_bytes=downloaded.size_bytes,
                transcript_path=transcript_path,
                transcript_text=transcript_text,
                transcription_correlation_id=correlation_id,
                message_id=downloaded.message_id,
                media_group_id=downloaded.media_group_id,
                duration_seconds=duration,
            )
        except Exception as exc:
            detail = _normalize_whitespace(str(exc)) or type(exc).__name__
            return DownloadedAttachment(
                kind=downloaded.kind,
                original_filename=downloaded.original_filename,
                stored_path=downloaded.stored_path,
                mime_type=downloaded.mime_type,
                size_bytes=downloaded.size_bytes,
                transcript_path=transcript_path,
                transcription_error=detail,
                transcription_correlation_id=correlation_id,
                message_id=downloaded.message_id,
                media_group_id=downloaded.media_group_id,
            )

    async def _download_file(self, telegram_file: Any, dest_dir: Path, spec: _AttachmentSpec) -> Path:
        suffix = self._guess_suffix(
            file_path=getattr(telegram_file, "file_path", None),
            mime_type=spec.mime_type,
            fallback_name=spec.original_filename,
        )
        sanitized_name = self._sanitize_filename(spec.original_filename, suffix=suffix)
        stored_path = dest_dir / sanitized_name
        await telegram_file.download_to_drive(custom_path=stored_path)
        return stored_path

    async def _run_transcription(
        self,
        *,
        audio_file: Path,
        title: str,
        dest_dir: Path,
        correlation_id: str,
        transcription_progress: TranscriptionProgress | None = None,
        duration: float = 0.0,
    ) -> None:
        """Try warm voice first. Short notes must not queue behind a busy GPU."""
        started = time.monotonic()

        async def report_progress(text: str) -> None:
            if transcription_progress is None:
                return
            try:
                await asyncio.wait_for(transcription_progress(text), timeout=10.0)
            except Exception:
                return

        kwargs: dict[str, Any] = {
            "audio_file": audio_file,
            "title": title,
            "dest_dir": dest_dir,
            "correlation_id": correlation_id,
            "report_progress": report_progress,
        }
        transcript = dest_dir / f"{title}.md"
        if 0 < duration <= _FAST_MAX_SECONDS:
            try:
                await self._run_fast_transcription(audio_file, transcript, correlation_id)
                return
            except Exception as exc:
                write_voice_stage(dest_dir, "fast_unavailable", correlation_id=correlation_id,
                                  error=type(exc).__name__)
        elif duration > _FAST_MAX_SECONDS:
            try:
                if self._long_voice_slot.locked():
                    raise RuntimeError("another long voice is using the fast lane")
                async with self._long_voice_slot:
                    await self._run_chunked_transcription(audio_file, transcript, correlation_id,
                                                          duration, report_progress)
                return
            except Exception as exc:
                write_voice_stage(dest_dir, "fast_chunked_unavailable", correlation_id=correlation_id,
                                  error=type(exc).__name__)
                started = time.monotonic()  # Give today's whole-file route its normal budget.

        long = duration > LONG_VOICE_SECONDS
        errors = []
        try:
            timeout = _GPU_FULL_OUTER_TIMEOUT_SECONDS
            if not long:
                if not await asyncio.wait_for(asyncio.to_thread(_probe_gpu_ready_now), timeout=4.0):
                    raise RuntimeError("not ready now")
                budget = float(os.environ.get("OBS_TRANSCRIPTION_GPU_FALLBACK_AFTER_SECONDS", "120"))
                timeout = max(budget, duration * 0.2) - (time.monotonic() - started)
                if timeout <= 0:
                    raise RuntimeError("short GPU budget elapsed")
            await self._run_gpu_transcription(**kwargs, outer_timeout=timeout, wait_for_slot=long)
            return
        except Exception as exc:
            errors.append(f"GPU: {_normalize_whitespace(str(exc)) or type(exc).__name__}")

        try:
            write_voice_stage(dest_dir, "cpu_fallback", correlation_id=correlation_id)
            await report_progress(_CPU_TRANSCRIPTION_PROGRESS)
            await self._run_cpu_transcription(
                **kwargs, timeout=max(_CPU_OUTER_TIMEOUT_SECONDS, duration * 1.5)
            )
            return
        except Exception as exc:
            errors.append(f"CPU: {_normalize_whitespace(str(exc)) or type(exc).__name__}")
        if not long:  # CPU failed too; queuing is better than losing the note.
            try:
                await self._run_gpu_transcription(
                    **kwargs, outer_timeout=_GPU_FULL_OUTER_TIMEOUT_SECONDS, wait_for_slot=True,
                )
                return
            except Exception as exc:
                errors.append(f"GPU (full wait): {_normalize_whitespace(str(exc)) or type(exc).__name__}")
        raise RuntimeError("voice transcription failed on GPU and CPU: " + " | ".join(errors))

    async def _run_fast_transcription(self, audio: Path, transcript: Path, correlation_id: str) -> None:
        data = await self._decode_fast_voice(audio, correlation_id)
        self._write_fast_transcript(transcript, data)
        write_voice_stage(transcript.parent, "fast_complete", correlation_id=correlation_id,
                          **{k: data.get(k) for k in ("queue_seconds", "audio_seconds", "decode_seconds")})

    async def _run_chunked_transcription(
        self, audio: Path, transcript: Path, correlation_id: str, duration: float,
        report_progress: TranscriptionProgress,
    ) -> None:
        started = last_report = time.monotonic()
        progress_task = None
        segments = []
        languages = set()
        ends = []
        totals = dict.fromkeys(("queue_seconds", "audio_seconds", "decode_seconds"), 0.0)
        quality_recuts = 0
        if not self._fast_voice_script.is_file():
            raise FileNotFoundError("local voice lane unavailable")

        async def decode(path: Path, span: float) -> dict[str, Any]:
            # Yield before each serial request, including a recut. Never take
            # the canonical lock or queue multiple long-voice requests.
            if (any(_TRANSCRIPTION_GPU_FIFO.glob("*.ticket.json"))
                    or (_TRANSCRIPTION_GPU_FIFO / "owner.json").exists()):
                raise RuntimeError("canonical transcription has GPU priority")
            reply = await self._decode_fast_voice(path, uuid.uuid4().hex)
            if not math.isclose(reply["duration_seconds"], span, abs_tol=0.005):
                raise ValueError("fast voice chunk duration mismatch")
            for key in totals:
                totals[key] += float(reply.get(key, 0) or 0)
            return reply

        def timing_issue(reply: dict[str, Any]) -> bool:
            return any(type(reply.get(key)) is int and reply[key] > 0
                       for key in ("segments_dropped_past_end", "segments_end_overrun"))

        def append(reply: dict[str, Any], start: float, end: float) -> None:
            if reply["status"] != "ok" or timing_issue(reply):
                raise ValueError("incomplete fast voice chunk")
            for segment in reply["segments"]:
                segments.append({**segment, "start": min(end, start + segment["start"]),
                                 "end": min(end, start + segment["end"])})
            if reply["segments"]:
                languages.add(reply["language"])
            ends.append(end)

        async def recover_timing(path: Path, span: float):
            # Try at most two distinct contexts, and only for valid replies
            # whose timeline overran. Never retry transport or no-speech failures.
            previous = None
            for horizon in (65, 45):
                split = await recut(path, horizon)
                if split is None or split[2] == previous:
                    continue
                left, right, offset = split
                previous = offset
                first = await decode(left, offset)
                if timing_issue(first):
                    continue
                if first["status"] != "ok":
                    break
                second = await decode(right, span - offset)
                if timing_issue(second):
                    continue
                if second["status"] == "ok":
                    return first, second, offset
                break
            raise ValueError("could not recover fast voice chunk timing")

        try:
            async with aclosing(chunks(audio, transcript.parent, duration)) as pieces:
                async for path, start, end in pieces:
                    result = await decode(path, end - start)
                    if timing_issue(result):
                        first, result, offset = await recover_timing(path, end - start)
                        middle = start + offset
                        append(first, start, middle)
                        start = middle
                        quality_recuts += 1
                    append(result, start, end)
                    now = time.monotonic()
                    if (duration >= LONG_VOICE_SECONDS and end < duration - 5
                            and now - last_report >= (15 if progress_task is None else 30)
                            and (progress_task is None or progress_task.done())):
                        last_report = now
                        progress_task = asyncio.create_task(report_progress(
                            f"Transcribing voice message: {min(99, int(100 * end / duration))}% of audio processed."
                        ))
        finally:
            if progress_task is not None:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
        if not ends:
            raise ValueError("empty long voice input")
        data = {"transcription_lane": "interactive_chunked", "status": "ok",
                "correlation_id": correlation_id, "device": "cuda", "compute_type": "float16",
                "model": result["model"], "language": next(iter(languages)) if len(languages) == 1 else (
                    "mul" if languages else "und"), "duration_seconds": round(ends[-1], 3),
                "chunk_ends_seconds": [round(x, 3) for x in ends], "segments": segments,
                "text": " ".join(s["text"] for s in segments), "seconds": time.monotonic() - started}
        self._write_fast_transcript(transcript, data)
        write_voice_stage(transcript.parent, "fast_chunked_complete", correlation_id=correlation_id,
                          chunks=len(ends), quality_recuts=quality_recuts, elapsed_seconds=data["seconds"], **totals)

    async def _decode_fast_voice(self, audio: Path, correlation_id: str) -> dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            str(self._fast_voice_script), str(audio), "--json", "--correlation-id", correlation_id,
            "--timeout", str(_FAST_CALL_TIMEOUT), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        communication = asyncio.create_task(proc.communicate())
        try:
            stdout, _ = await asyncio.wait_for(asyncio.shield(communication), timeout=_FAST_CALL_TIMEOUT + 0.5)
        except BaseException:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await asyncio.gather(communication, return_exceptions=True)
            raise
        if proc.returncode != 0:
            raise RuntimeError("local voice lane unavailable")
        data = json.loads(stdout)
        status = data.get("status")
        if (data.get("ok") is not True or data.get("correlation_id") != correlation_id
                or data.get("device") != "cuda" or data.get("compute_type") != "float16"
                or status not in {"ok", "degraded"}):
            raise RuntimeError("invalid local voice result")
        # The daemon constructs text by joining the segments. Short and long
        # notes use different representations, so both must say the same thing.
        text = _normalize_whitespace(data["text"])
        duration = float(data["duration_seconds"])
        if not 0 < duration <= _FAST_MAX_SECONDS or not isinstance(data["segments"], list):
            raise RuntimeError("invalid local voice duration or segments")
        segments = []
        previous_start = 0.0
        for segment in data["segments"]:
            start, end = float(segment["start"]), float(segment["end"])
            line = _normalize_whitespace(segment["text"])
            if not line or not previous_start <= start <= end <= duration:
                raise RuntimeError("invalid local voice segment")
            previous_start = start
            segments.append({"start": start, "end": end, "text": line})
        if text != " ".join(s["text"] for s in segments):
            raise RuntimeError("inconsistent local voice result")
        return {**data, "text": text, "duration_seconds": duration, "segments": segments}

    @staticmethod
    def _write_fast_transcript(transcript: Path, data: dict[str, Any]) -> None:
        note = "\n\n> [!warning] Automatic transcription may be incomplete." if data["status"] == "degraded" else ""
        metadata = {"transcription_status": data["status"], "transcription_engine": "faster-whisper",
                    "transcription_lane": data.get("transcription_lane", "interactive"),
                    **{k: data[k] for k in ("correlation_id", "device", "compute_type", "model", "language",
                                            "duration_seconds")},
                    "elapsed_seconds": data["seconds"]}
        if "chunk_ends_seconds" in data:
            metadata["chunk_ends_seconds"] = data["chunk_ends_seconds"]
        header = "\n".join(f"{key}: {json.dumps(value)}" for key, value in metadata.items())
        staged = transcript.with_suffix(f".{data['correlation_id']}.part")
        fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                text = data["text"] or "[No speech detected]"
                out.write(f"---\n{header}\n---\n\n# Transcript\n\n{text}{note}\n\n## Segments\n\n")
                for s in data["segments"]:
                    out.write(f"- `{s['start']:.3f}-{s['end']:.3f}` {s['text']}\n")
            staged.replace(transcript)
        finally:
            staged.unlink(missing_ok=True)

    async def _run_cpu_transcription(
        self,
        *,
        audio_file: Path,
        title: str,
        dest_dir: Path,
        correlation_id: str,
        report_progress: Callable[[str], Awaitable[None]],
        timeout: float = _CPU_OUTER_TIMEOUT_SECONDS,
    ) -> None:
        if not self._cpu_python.is_file() or not self._cpu_script.is_file():
            raise FileNotFoundError(
                f"CPU transcription runtime not found: {self._cpu_python} {self._cpu_script}"
            )
        transcript_path = dest_dir / f"{title}.md"
        transcript_path.unlink(missing_ok=True)
        # One CPU decode at a time (each uses all cores); later notes queue, never fail.
        slot_path = Path(
            os.environ.get(
                "OBS_TRANSCRIPTION_NORMALIZER_CPU_SLOT_LOCK",
                "/workspace/runtime/transcription/run/normalizer-cpu-slot.lock",
            )
        )
        slot_path.parent.mkdir(parents=True, exist_ok=True)
        slot = slot_path.open("a+")
        try:
            await _flock_wait(slot, timeout=timeout)
            child_env = {
                **os.environ,
                "OBS_TRANSCRIPTION_CORRELATION_ID": correlation_id,
                "OBS_TRANSCRIPTION_DEVICE": "cpu",
                "OBS_TRANSCRIPTION_COMPUTE_TYPE": "int8",
                "HF_HUB_OFFLINE": "1",
            }
            proc = await asyncio.create_subprocess_exec(
                str(self._cpu_python),
                str(self._cpu_script),
                str(audio_file),
                title,
                str(dest_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
                env=child_env,
            )
            (dest_dir / _RUNNER_MARK).write_text(str(proc.pid))
            try:
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=timeout
                )
            except BaseException:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    await proc.wait()
                transcript_path.unlink(missing_ok=True)
                raise
            if proc.returncode != 0:
                transcript_path.unlink(missing_ok=True)
                output = (stdout or b"").decode("utf-8", errors="replace")
                raise RuntimeError(
                    _normalize_whitespace(output)[-500:] or f"exit code {proc.returncode}"
                )
            if transcript_path.is_symlink() or not transcript_path.is_file():
                transcript_path.unlink(missing_ok=True)
                raise RuntimeError("CPU transcription exited without a transcript")
            transcript = transcript_path.read_text(encoding="utf-8", errors="strict")
            required = (
                f'correlation_id: "{correlation_id}"',
                'device: "cpu"',
                "# Transcript",
            )
            if any(value not in transcript for value in required) or not _has_complete_status(
                transcript
            ):
                transcript_path.unlink(missing_ok=True)
                raise RuntimeError("CPU transcription returned an incomplete transcript")
        finally:
            try:
                fcntl.flock(slot, fcntl.LOCK_UN)
            finally:
                slot.close()

    async def _run_gpu_transcription(
        self,
        *,
        audio_file: Path,
        title: str,
        dest_dir: Path,
        correlation_id: str,
        report_progress: Callable[[str], Awaitable[None]],
        outer_timeout: float,
        wait_for_slot: bool,
    ) -> None:
        if not self._transcription_script.is_file():
            raise FileNotFoundError(
                f"transcription script not found: {self._transcription_script}"
            )

        transcript_path = dest_dir / f"{title}.md"
        if transcript_path.exists() or transcript_path.is_symlink():
            transcript_path.unlink()

        slot_path = Path(
            os.environ.get(
                "OBS_TRANSCRIPTION_NORMALIZER_SLOT_LOCK",
                "/workspace/runtime/transcription/run/normalizer-gpu-slot.lock",
            )
        )
        slot_path.parent.mkdir(parents=True, exist_ok=True)
        slot = slot_path.open("a+")
        try:
            # Waiting for the slot consumes the same budget as decoding.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + outer_timeout
            if wait_for_slot:
                await report_progress("Waiting for the GPU transcription queue.")
                await _flock_wait(slot, timeout=outer_timeout)
            else:
                # /ready can race another caller. Never queue a short note here.
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            write_voice_stage(dest_dir, "standard_gpu_submitted", correlation_id=correlation_id)
            if loop.time() >= deadline:
                raise RuntimeError("GPU voice transcription wait expired")
            child_env = {**os.environ, "OBS_TRANSCRIPTION_CORRELATION_ID": correlation_id}
            proc = await asyncio.create_subprocess_exec(
                str(self._transcription_script),
                str(audio_file),
                title,
                str(dest_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                start_new_session=True,
                env=child_env,
            )
            (dest_dir / _RUNNER_MARK).write_text(str(proc.pid))
            communicate_task = asyncio.create_task(proc.communicate())

            async def terminate_group() -> None:
                if proc.returncode is None:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=5.0)
                    except TimeoutError:
                        if proc.returncode is None:
                            try:
                                os.killpg(proc.pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                if not communicate_task.done():
                    communicate_task.cancel()
                    try:
                        await communicate_task
                    except asyncio.CancelledError:
                        pass

            try:
                stdout, _ = await asyncio.wait_for(
                    asyncio.shield(communicate_task),
                    timeout=deadline - loop.time(),
                )
            except TimeoutError as exc:
                await terminate_group()
                transcript_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"GPU voice transcription exceeded its {outer_timeout:.0f}-second bound"
                ) from exc
            except BaseException:
                await terminate_group()
                transcript_path.unlink(missing_ok=True)
                raise

            if proc.returncode != 0:
                transcript_path.unlink(missing_ok=True)
                output = (stdout or b"").decode("utf-8", errors="replace")
                detail = _normalize_whitespace(output) or f"exit code {proc.returncode}"
                raise RuntimeError(detail)
            if transcript_path.is_symlink() or not transcript_path.is_file():
                transcript_path.unlink(missing_ok=True)
                raise RuntimeError("transcription exited successfully without a regular transcript")

            transcript = transcript_path.read_text(encoding="utf-8", errors="strict")
            required = (
                f'correlation_id: "{correlation_id}"',
                'device: "cuda"',
                'compute_type: "float16"',
                "# Transcript",
            )
            if any(value not in transcript for value in required) or not _has_complete_status(
                transcript
            ):
                transcript_path.unlink(missing_ok=True)
                raise RuntimeError("GPU transcription returned an incomplete transcript")
        finally:
            try:
                fcntl.flock(slot, fcntl.LOCK_UN)
            finally:
                slot.close()

    def _attachment_note(self, attachment: DownloadedAttachment) -> str:
        lines: list[str] = []
        if attachment.unsupported_detail:
            lines.extend([
                "<system-note>",
                "Telegram attachment was received but is not downloadable by this runtime.",
                f"Attachment type: {attachment.unsupported_detail}",
                "</system-note>",
            ])
            return "\n".join(lines)

        if attachment.download_error:
            lines.extend([
                "<system-note>",
                "Telegram attachment was received, but the bot could not download it.",
                f"Kind: {attachment.kind}",
                f"Original filename: {attachment.original_filename}",
            ])
            if attachment.mime_type:
                lines.append(f"MIME type: {attachment.mime_type}")
            if attachment.size_bytes is not None:
                lines.append(f"Size bytes: {attachment.size_bytes}")
            lines.append(f"Download error: {attachment.download_error}")
            lines.append("</system-note>")
            return "\n".join(lines)

        if attachment.kind == "voice":
            lines.extend([
                "<system-note>",
                "Telegram voice message received.",
                f"Original filename: {attachment.original_filename}",
            ])
            if attachment.stored_path is not None:
                lines.append(f"Stored path: {attachment.stored_path}")
            if attachment.mime_type:
                lines.append(f"MIME type: {attachment.mime_type}")
            if attachment.size_bytes is not None:
                lines.append(f"Size bytes: {attachment.size_bytes}")
            seconds = attachment.duration_seconds
            if seconds >= 60:
                lines.append(f"Duration: {round(seconds / 60)} min")
            if attachment.transcript_path is not None:
                lines.append(f"Transcript path: {attachment.transcript_path}")
            if attachment.transcription_correlation_id:
                lines.append(
                    "Transcription correlation ID: "
                    f"{attachment.transcription_correlation_id}"
                )
            if attachment.transcription_error:
                terminal_message = next(
                    (
                        terminal
                        for terminal in _SAFE_TRANSCRIPTION_TERMINALS
                        if terminal in attachment.transcription_error
                    ),
                    None,
                )
                lines.append(
                    terminal_message
                    or "Automatic transcription failed retryably. Resend the voice note later if needed; the stored audio remains available."
                )
                lines.append(f"Transcription error: {attachment.transcription_error}")
            else:
                lines.append(
                    "The transcript below was generated automatically from audio and is not user-typed text."
                )
            lines.append("</system-note>")
            return "\n".join(lines)

        lines.extend([
            "<system-note>",
            "Telegram attachment received.",
            f"Kind: {attachment.kind}",
            f"Original filename: {attachment.original_filename}",
        ])
        if attachment.stored_path is not None:
            lines.append(f"Stored path: {attachment.stored_path}")
        if attachment.mime_type:
            lines.append(f"MIME type: {attachment.mime_type}")
        if attachment.size_bytes is not None:
            lines.append(f"Size bytes: {attachment.size_bytes}")
        lines.append("</system-note>")
        return "\n".join(lines)

    def _fallback_filename(
        self,
        *,
        kind: str,
        file_unique_id: str | None,
        mime_type: str | None,
    ) -> str:
        suffix = self._guess_suffix(file_path=None, mime_type=mime_type, fallback_name=None)
        base = f"{kind}_{file_unique_id or uuid.uuid4().hex}"
        return base + suffix

    def _guess_suffix(
        self,
        *,
        file_path: str | None,
        mime_type: str | None,
        fallback_name: str | None,
    ) -> str:
        if fallback_name:
            suffix = Path(fallback_name).suffix
            if suffix:
                return suffix
        if file_path:
            suffix = Path(file_path).suffix
            if suffix:
                return suffix
        if mime_type:
            suffix = mimetypes.guess_extension(mime_type)
            if suffix:
                return suffix
        return ""

    def _sanitize_filename(self, name: str, *, suffix: str = "") -> str:
        cleaned = _SAFE_FILENAME_RE.sub("_", name).strip(" .")
        cleaned = _WHITESPACE_RE.sub(" ", cleaned)
        if not cleaned:
            cleaned = f"attachment_{uuid.uuid4().hex}"
        if suffix and Path(cleaned).suffix != suffix:
            cleaned += suffix
        return cleaned


async def _flock_wait(handle: Any, *, timeout: float) -> None:
    """Take an exclusive flock, queueing (async-polling) up to ``timeout`` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if loop.time() >= deadline:
                raise RuntimeError(
                    f"transcription slot still busy after {timeout:.0f} seconds"
                ) from None
            await asyncio.sleep(0.5)


def _has_complete_status(transcript: str) -> bool:
    # "degraded" is a complete transcript that carries its own warning (vault-g7h): the
    # model produced no speech although the audio has energy. Pass it through rather than
    # retrying the same decode on another device.
    return any(
        f'transcription_status: "{status}"' in transcript for status in ("ok", "degraded")
    )


_SEGMENT_RE = re.compile(r"^- `([\d.]+)-[\d.]+` (.*)$", re.MULTILINE)


def _agent_transcript(markdown: str, duration: float) -> str:
    """The words once, with a time mark about every minute.

    The file holds them twice (whole, and per segment) plus metadata; all of it
    stays on disk, the agent gets one copy. Warnings are kept.
    """
    _, found, body = markdown.partition("# Transcript")
    if not found:
        return markdown.strip()
    body, _, segment_block = body.partition("\n## Segments")
    body = re.sub(r"<!--.*?-->", "", body, flags=re.DOTALL).strip()
    segments = _SEGMENT_RE.findall(segment_block)
    if segments and max(duration, float(segments[-1][0])) > 60:
        minutes: dict[int, list[str]] = {}
        for start, words in segments:
            minutes.setdefault(int(float(start) // 60), []).append(words.strip())
        marked = [f"[{minute}:00] {' '.join(words)}" for minute, words in minutes.items()]
        warnings = [line for line in body.splitlines() if line.startswith(">")]
        body = "\n\n".join(marked) + ("\n\n" + "\n".join(warnings) if warnings else "")
    return f"# Transcript\n\n{body}"


def _normalize_whitespace(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()
