"""Which model a fork child runs on (Daniel 2026-10-15, session_source fix).

CACHE-PREFIX WARNING: a fork only reuses the source's prompt cache when it runs on the source's
own model and provider. Running it on any other model silently re-bills the whole copied context.

Rules (general, not a reflection special case):

* The *source* of a fork is the session whose history is copied: the explicit ``session_source``
  when given, otherwise the launcher's own head.
* No ``model`` (or ``inherit`` / ``source``) -> the child runs on the source session's own model
  and effort. Before this fix an explicit ``session_source`` silently ran on the *launcher's*
  model (a GLM watcher forking an Opus transcript ran on GLM: total cache miss).
* An explicit ``model`` is honoured when it is in the source's model family. Shorthand aliases
  (``sol``, ``terra``, ``ds``...) are resolved before the family check and the same-model
  comparison (obs-114 S1-01/S1-02: the raw alias used to slip past both).
* An explicit model from another family (Claude / GPT / local) is refused loudly: the copied
  transcript is in the source provider's format and its cache lives with that provider.
* A source whose model cannot be determined is refused loudly; never a silent fallback.

Source model lookup: the live route that owns the source session (keeps context suffix and
effort), else the source JSONL's last real assistant ``message.model`` with the model's
configured default effort.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from obs_agent.cache_readiness import model_family
from obs_agent.config import resolve_model, split_context_suffix

_TAIL = 2 * 1024 * 1024
INHERIT_WORDS = {"", "inherit", "source"}


class ForkModelError(ValueError):
    pass


@dataclass(frozen=True)
class SourceModel:
    model: str
    effort: str | None
    origin: str  # "route" | "jsonl" | "launcher"


def jsonl_model(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        size = Path(path).stat().st_size
        with open(path, "rb") as fh:
            from obs_agent.context_jsonl import session_tail
            lines = session_tail(fh, size, _TAIL).decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if '"assistant"' not in line or '"model"' not in line:
            continue
        try:
            record = json.loads(line)
        except Exception:
            continue
        if not isinstance(record, dict) or record.get("type") != "assistant":
            continue
        message = record.get("message")
        model = message.get("model") if isinstance(message, dict) else None
        if isinstance(model, str) and model and not model.startswith("<"):
            return model
    return None


def _family(model: str) -> str | None:
    family = model_family(model)
    if family is None and "gemini" in model.lower():
        return "gemini"
    if family is None and "deepseek" in model.lower():
        return "local"
    return family


def _resolve(model: str) -> str:
    try:
        return resolve_model(model)
    except ValueError as exc:
        raise ForkModelError(f"invalid model {model!r}: {exc}") from None


def _split(model: str) -> tuple[str, int | None]:
    try:
        clean, ctx = split_context_suffix(model)
    except ValueError:
        return model.strip(), None
    return clean.strip(), ctx


def choose(requested: str | None, source: SourceModel, *, source_label: str) -> tuple[str, bool]:
    """(model to run, whether it is the source's own model). Raises ForkModelError."""
    raw = (requested or "").strip()
    if raw.lower() in INHERIT_WORDS:
        return source.model, True
    resolved = _resolve(raw)
    try:
        source_resolved = resolve_model(source.model)
    except ValueError:
        source_resolved = source.model
    req_clean, req_ctx = _split(resolved)
    src_clean, src_ctx = _split(source_resolved)
    if req_clean.lower() == src_clean.lower() and (req_ctx is None or req_ctx == src_ctx):
        return source.model, True
    shown = raw if raw == resolved else f"{raw} ({resolved})"
    source_family = _family(source_resolved)
    requested_family = _family(resolved)
    if source_family is None or requested_family is None:
        # Fail closed: a model whose family is unknown could be another provider's (obs-116 review).
        raise ForkModelError(
            f"cannot fork {source_label} (model {source.model}, family {source_family or 'unknown'}) onto "
            f"model {shown} (family {requested_family or 'unknown'}): OBS cannot tell whether they share a "
            "provider, so the copied history and its prompt cache may not carry over. Omit model (the fork "
            "then runs on the source's model), or use fork=false for a fresh session on another model."
        )
    if source_family != requested_family:
        raise ForkModelError(
            f"cannot fork {source_label} (model {source.model}, family {source_family}) onto "
            f"model {shown} (family {requested_family}): the copied history and its prompt cache "
            "belong to the source provider. Omit model (the fork then runs on the source's model), "
            "or use fork=false for a fresh session on another model."
        )
    return resolved, False
