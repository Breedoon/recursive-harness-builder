"""Configuration and paths for OBS Agent."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


_DEFAULT_CODEBASE_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_VAULT = Path.home() / "Documents" / "obs-vault"
_DEFAULT_TELEGRAM_TEMP_ROOT = Path("/tmp") / "obs-agent"
_DEFAULT_TELEGRAM_STATE_DB_PATH = (
    _DEFAULT_CODEBASE_ROOT / ".obs-agent" / "state" / "telegram-state.sqlite3"
)
_DEFAULT_TELEGRAM_TRANSCRIPTION_SCRIPT = _DEFAULT_CODEBASE_ROOT / "examples" / "transcription" / "transcribe"
_DEFAULT_CACHE_WINDOW_SECONDS = 1000 * 60 * 60  # 1000 hours; effectively no expiry for now

# ---------------------------------------------------------------------------
# Model resolution
# ---------------------------------------------------------------------------

# Served model names (what each provider routes on literally).
#   local-qwen3.8-27b  : Qwen3.8-27B on the RTX 3090 host (authenticated local gate)
#   local-sparks-*     : DGX Sparks pair, one model at a time (see obs_agent.spark)
LOCAL_QWEN_27B_MODEL = "local-qwen3.8-27b"
SPARK_QWEN_MODEL = "local-sparks-qwen3.8-flash-next-abliterated"
SPARK_GLM_MODEL = "local-sparks-glm-5.3-flash-uncensored"
SPARK_DEEPSEEK_MODEL = "local-sparks-deepseek-v4.1-flash-1017"

# What plain "qwen" means. This is the single switch for the default Qwen:
# SPARK_QWEN_MODEL (Daniel, 2026-09-29) or LOCAL_QWEN_27B_MODEL to move it back
# to the 3090. qwen-27b / qwen-fn always name their own target.
DEFAULT_QWEN_MODEL = SPARK_QWEN_MODEL

# Shorthand → full model name. When the user passes a shorthand like "claude"
# or "gpt", we resolve it to the latest/best model in that tier.  More specific
# strings (e.g. "gpt-5.4") pass through unchanged.  Maintained as a flat dict;
# update when new models are released.
# CACHE-PREFIX WARNING: alias/provider/context changes can invalidate the
# tools/system/history cache key. Resolve once per session and record route/model
# in live receipts; never infer provider from the agent's conversational identity.
# A break is silent: no error, the API just re-bills the whole conversation.
# Live check: scripts/cache_regression.py resume_new_proc utility_route (docs/cache-proxy-safety.md).
MODEL_RESOLUTION: dict[str, str] = {
    # Anthropic tiers
    "claude": "claude-opus-5-6",
    "opus": "claude-opus-5-6",
    "claude-opus": "claude-opus-5-6",
    "sonnet": "claude-sonnet-5-6",
    "claude-sonnet": "claude-sonnet-5-6",
    "fable": "claude-fable-5-2",
    "claude-fable": "claude-fable-5-2",
    "mythos": "claude-mythos-5-2",
    "haiku": "claude-haiku-5-5",
    "claude-haiku": "claude-haiku-5-5",
    # OpenAI tiers – "gpt" resolves to the ordinary-work default; explicit
    # pro/Sol handles select GPT-6.2 Sol for more complex work. Astra/Sol moved
    # to 6.2 on 2026-11-17 (Daniel: "6.2 astra and sol dropped update obs please");
    # IDs from the native Codex catalog on his Pro account.
    "gpt": "gpt-6.1-terra",
    "gpt-pro": "gpt-6.2-sol",
    "astra": "gpt-6.3-astra",
    "sol": "gpt-6.2-sol",
    "gpt-sol": "gpt-6.2-sol",
    "terra": "gpt-6.1-terra",
    "luna": "gpt-6-luna",
    "gpt-mini": "gpt-5.4-mini",
    "openai": "gpt-6.1-terra",
    "chatgpt": "gpt-6.1-terra",
    # Google tiers
    # Gemini 4 models run with Antigravity's own tools over ACP (ops-826.4; Daniel
    # 2026-12-01 916de1e9:926c3632: "not just reasoning only"). "gemini" is the newest,
    # Helium (vault-2334.2); Hydrogen and Flash stay reachable by their own aliases.
    "gemini": "gemini-helium",
    "helium": "gemini-helium",
    "neon": "gemini-4-neon",
    "carbon": "gemini-4-carbon",
    "hydrogen": "gemini-4-hydrogen",
    "gemini-4": "gemini-4-hydrogen",
    "gemini-pro": "gemini-3.1-pro-preview",
    "gemini-flash": "gemini-3.8-flash-high",
    # Local durable aliases. The 3090 names (local-qwen, qwen-27b) and the Spark
    # names are separate backends; the Spark ones are configured by model name in
    # obs_agent.spark. Full served names pass through unchanged.
    "qwen": DEFAULT_QWEN_MODEL,
    "local-qwen": LOCAL_QWEN_27B_MODEL,
    "qwen-27b": LOCAL_QWEN_27B_MODEL,
    "qwen3.8-27b": LOCAL_QWEN_27B_MODEL,
    "qwen-fn": SPARK_QWEN_MODEL,
    "qwen-flash-next": SPARK_QWEN_MODEL,
    "qwen3.8-flash-next": SPARK_QWEN_MODEL,
    "qwen3.8-flash-next-abliterated": SPARK_QWEN_MODEL,
    "glm": SPARK_GLM_MODEL,
    "glm-flash": SPARK_GLM_MODEL,
    "glm-5.3-flash": SPARK_GLM_MODEL,
    "glm-5.3-flash-uncensored": SPARK_GLM_MODEL,
    "ds": SPARK_DEEPSEEK_MODEL,
    "deepseek": SPARK_DEEPSEEK_MODEL,
}

# Regex for context-window suffix: [1m], [200k], [128k], etc.
_CONTEXT_SUFFIX_RE = re.compile(r"\[(\d+)([mk])\]$", re.IGNORECASE)

# A model's own window when the table below does not list it (provider capability).
_DEFAULT_CONTEXT_TOKENS = 1_000_000
_DEFAULT_AUTO_COMPACT_WINDOW_TOKENS = 0
# OBS's default per-session context *budget* (obs-115, Daniel 2026-12-10: "cap
# everyone in like half ... a million tokens ... and then optionally enlarge it").
# A session with no explicit budget gets min(this, the model's own window); an
# explicit suffix such as [1m] opts one agent in to more. This is a budget, not a
# model capability: keep it apart from MODEL_CONTEXT_WINDOWS. Overridable with
# OBS_DEFAULT_CONTEXT_TOKENS; 0 restores the old "model's own window" default.
DEFAULT_SESSION_CONTEXT_TOKENS = 500_000
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    "claude-haiku-4-5": 200_000,
    "claude-haiku-5-5": 1_000_000,
    "local-qwen": 262_000,
    "local-qwen3.8-27b": 262_000,
    # Spark Qwen's default profile serves 262,144 native; qwen-1m serves
    # ~1M, selected explicitly with a [1m] suffix (obs_agent.spark checks it).
    SPARK_QWEN_MODEL: 262_000,
    # TensorFold GLM and DeepSeek serve their native 1,048,576-token windows by default.
    SPARK_GLM_MODEL: 1_048_576,
    SPARK_DEEPSEEK_MODEL: 1_048_576,
    "local-sparks-glm-5.3-flash-exl3-abliterated": 1_048_576,
    "local-sparks-glm-5.3-flash-exl3-4bpw": 1_048_576,
    "local-gemma4-31b": 48_000,
    # 6.3 Astra and 6.2 Astra/Sol: native Codex catalog max_context_window 872K.
    "gpt-6.3-astra": 872_000,
    "gpt-6.2-astra": 872_000,
    "gpt-6.2-sol": 872_000,
    "gpt-6-astra": 900_000,
    "gpt-6.1-sol": 900_000,
    # The API model has a 1.05M total window and 922K maximum input; the paid
    # Codex route used by OBS advertises an 872K maximum context budget.
    "gpt-6.1-terra": 872_000,
    "gpt-6-sol": 900_000,
    "gpt-6-luna": 900_000,
    "gpt-5.6-sol": 900_000,
    "gpt-5.6-luna": 900_000,
    "gpt-5.6-terra": 900_000,
    "gpt-5.5": 900_000,
    "gpt-5.4": 900_000,
    "gpt-5.4-mini": 900_000,
}


# OBS defaults, not a provider capability allowlist. Unknown/local/older models
# retain provider defaults (auto); explicit efforts are validated by the provider.
# Keep these beside MODEL_CONTEXT_WINDOWS when adding/changing model aliases.
MODEL_EFFORT_LEVELS: dict[str, str] = {
    "gemini-4-carbon": "high",
    "claude-opus-5-6": "high",
    "claude-opus-5-5": "high",
    "claude-opus-5": "high",
    "claude-sonnet-5-6": "high",
    "claude-sonnet-5-5": "high",
    "claude-sonnet-5": "high",
    "claude-fable-5": "high",
    "claude-fable-5-2": "high",
    "claude-fable-5-1": "high",
    "claude-mythos-5-2": "high",
    "claude-opus-4-8": "high",
    "claude-opus-4-7": "xhigh",
    "claude-opus-4-6": "high",
    "claude-sonnet-4-6": "high",
    "claude-haiku-5-5": "max",
    "local-qwen3.8-27b": "medium",
    SPARK_QWEN_MODEL: "max",
    "gpt-6.3-astra": "medium",
    "gpt-6.2-astra": "medium",
    "gpt-6.2-sol": "medium",
    "gpt-6-astra": "medium",
    "gpt-6.1-sol": "medium",
    "gpt-6.1-terra": "medium",
    "gpt-6-sol": "medium",
    "gpt-6-luna": "medium",
    "gpt-5.6-sol": "medium",
    "gpt-5.6-luna": "medium",
    "gpt-5.6-terra": "medium",
    "gpt-5.5": "medium",
    "gpt-5.4": "medium",
    "gpt-5.4-mini": "medium",
}


@dataclass(frozen=True)
class ModelContext:
    """Resolved model identity plus OBS context-window metadata."""

    model: str
    context_tokens: int
    explicit_context: bool

    @property
    def model_with_context(self) -> str:
        if self.model.lower().startswith("local-") and self.context_tokens % 1_000:
            return self.model
        return self.model + _context_suffix_for_tokens(self.context_tokens)

    @property
    def model_for_claude_code(self) -> str:
        # Local Anthropic-compatible providers route on the canonical model ID;
        # their context limit is passed separately through the SDK environment.
        if self.model.lower().startswith("local-"):
            return self.model
        return self.model_with_context


def _context_suffix_for_tokens(context_tokens: int) -> str:
    if isinstance(context_tokens, bool) or not isinstance(context_tokens, int):
        raise ValueError("Context window must be an integer token count")
    if context_tokens <= 0 or context_tokens % 1_000:
        raise ValueError("Context suffixes require a positive whole number of thousands of tokens")
    if context_tokens % 1_000_000 == 0:
        return f"[{context_tokens // 1_000_000}m]"
    if context_tokens % 1_000 == 0:
        return f"[{context_tokens // 1_000}k]"
    raise ValueError("Context window cannot be represented as a k/m suffix")


def split_context_suffix(model_str: str) -> tuple[str, int | None]:
    """Split a model string into (clean_model, explicit_context_tokens)."""
    model_str = model_str.strip()
    m = _CONTEXT_SUFFIX_RE.search(model_str)
    if not m:
        if not model_str or "[" in model_str or "]" in model_str:
            raise ValueError("Model must be nonempty with at most one valid [Nk] or [Nm] suffix")
        return model_str, None
    value = int(m.group(1))
    unit = m.group(2).lower()
    tokens = value * 1_000_000 if unit == "m" else value * 1_000
    clean = model_str[: m.start()].strip()
    if not clean or "[" in clean or "]" in clean or tokens <= 0:
        raise ValueError("Context suffix requires a nonempty model and a positive token count")
    return clean, tokens


def resolve_model(shorthand: str) -> str:
    """Resolve a shorthand model name to its full identifier.

    Model identity and context window are intentionally separate.  Shorthands
    resolve on the clean model name, then any explicit context suffix is
    reattached.  Default context is added later at the Claude Code boundary.
    """
    clean, ctx_tokens = split_context_suffix(shorthand)
    resolved = MODEL_RESOLUTION.get(clean.lower().strip(), clean.strip())
    if ctx_tokens is not None:
        return resolved + _context_suffix_for_tokens(ctx_tokens)
    return resolved


def is_floating_alias(model_str: str) -> bool:
    """Whether a stored model choice is an alias that follows the newest version of its family."""
    try:
        clean, _ctx = split_context_suffix(model_str)
    except ValueError:
        return False
    return clean.lower().strip() in MODEL_RESOLUTION


def model_request(shorthand: str) -> str:
    """The form OBS stores for a model choice (Daniel 2026-12-12: "I want default to always be latest model").

    An alias stays an alias, lower-cased, and is resolved when a session starts, so a
    chat moves to the newest version at its next new session. Any other name is kept as
    given: a full version id is a deliberate pin. The context suffix is kept.
    """
    clean, ctx_tokens = split_context_suffix(shorthand)
    key = clean.lower().strip()
    base = key if key in MODEL_RESOLUTION else clean.strip()
    return base + (_context_suffix_for_tokens(ctx_tokens) if ctx_tokens is not None else "")


_LINE_RES = (
    re.compile(r"^(claude-[a-z]+)-\d[\w.-]*$"),  # claude-opus-5-6 -> claude-opus
    re.compile(r"^gpt-[\d.]+-([a-z]+)$"),  # gpt-6.1-terra -> terra
    # One line, so a running "gemini" session keeps its model when the alias moves (vault-077ki).
    re.compile(r"^(gemini)-(?:\d+-)?(?:hydrogen|helium)$"),
)


def model_line(model_id: str) -> str:
    """The family and tier a versioned id belongs to; an unversioned name is its own family."""
    name = model_id.lower().strip()
    for pattern in _LINE_RES:
        match = pattern.match(name)
        if match:
            return match.group(1)
    return name


_LINE_ALIASES = ("opus", "sonnet", "haiku", "fable", "mythos", "terra", "sol", "luna", "astra", "gemini", "glm")


def alias_for_line(model_id: str) -> str:
    """The alias that follows a versioned id's line (claude-opus-5-5[1m] -> opus[1m]); else the id."""
    try:
        clean, ctx = split_context_suffix(model_id)
    except ValueError:
        return model_id
    line = model_line(clean)
    for alias in _LINE_ALIASES:
        if model_line(MODEL_RESOLUTION[alias]) == line:
            return alias + (_context_suffix_for_tokens(ctx) if ctx is not None else "")
    return model_id


def default_session_budget_tokens(environ: Mapping[str, str] | None = None) -> int:
    """OBS's default context budget for a session that chose none (0 = model window)."""
    raw = ((environ if environ is not None else os.environ).get("OBS_DEFAULT_CONTEXT_TOKENS") or "").strip()
    if not raw:
        return DEFAULT_SESSION_CONTEXT_TOKENS
    try:
        value = int(raw)
    except ValueError:
        logger.warning("ignoring non-integer OBS_DEFAULT_CONTEXT_TOKENS=%r", raw)
        return DEFAULT_SESSION_CONTEXT_TOKENS
    return max(0, value)


def model_window_tokens(
    model_str: str,
    *,
    default_context_tokens: int = _DEFAULT_CONTEXT_TOKENS,
) -> int:
    """The model's own context window (provider capability), ignoring any budget suffix."""
    clean, _ctx = split_context_suffix(resolve_model(model_str))
    return MODEL_CONTEXT_WINDOWS.get(clean.strip().lower(), default_context_tokens)


def resolve_model_context(
    model_str: str,
    *,
    default_context_tokens: int = _DEFAULT_CONTEXT_TOKENS,
    budget_tokens: int | None = None,
) -> ModelContext:
    """Resolve model identity and OBS context budget as separate fields.

    An explicit suffix is the session's budget. Otherwise the budget is the OBS
    default (``budget_tokens`` or OBS_DEFAULT_CONTEXT_TOKENS, 500K) capped by
    the model's own window; ``default_context_tokens`` is that window for a
    model the table does not list.
    """
    resolved = resolve_model(model_str)
    clean, ctx_tokens = split_context_suffix(resolved)
    clean = clean.strip()
    if ctx_tokens is not None:
        return ModelContext(clean, ctx_tokens, True)
    window = MODEL_CONTEXT_WINDOWS.get(clean.lower(), default_context_tokens)
    budget = default_session_budget_tokens() if budget_tokens is None else budget_tokens
    return ModelContext(clean, min(window, budget) if budget > 0 else window, False)


def context_window_for_model(
    model_str: str,
    *,
    default_context_tokens: int = _DEFAULT_CONTEXT_TOKENS,
) -> tuple[str, int, bool]:
    """Return (resolved_clean_model, context_tokens, explicit_suffix)."""
    resolved = resolve_model_context(
        model_str,
        default_context_tokens=default_context_tokens,
    )
    return resolved.model, resolved.context_tokens, resolved.explicit_context


def normalize_model_for_claude_code(
    model_str: str,
    *,
    default_context_tokens: int = _DEFAULT_CONTEXT_TOKENS,
) -> str:
    """Resolve OBS's model metadata representation.

    Hosted models retain arbitrary context suffixes so child inheritance keeps
    the requested budget. Local Anthropic-compatible providers retain their
    canonical unsuffixed model ID because their upstream router matches it
    literally. SessionManager translates hosted budgets at the CLI boundary.
    """
    resolved = resolve_model_context(
        model_str,
        default_context_tokens=default_context_tokens,
    )
    return resolved.model_for_claude_code


def parse_context_suffix(model_str: str) -> tuple[str, int]:
    """Split a model string into (clean_model, context_tokens).

    Examples
    --------
    >>> parse_context_suffix("claude-opus-4-7[1m]")
    ('claude-opus-4-7', 1000000)
    >>> parse_context_suffix("gpt-5.4-mini[200k]")
    ('gpt-5.4-mini', 200000)
    >>> parse_context_suffix("gemini-3.1-flash-lite-preview")  # OBS default budget
    ('gemini-3.1-flash-lite-preview', 500000)
    """
    resolved = resolve_model_context(model_str)
    return resolved.model, resolved.context_tokens


def compaction_threshold(context_tokens: int) -> int:
    """Return OBS's linear compaction target, not a percentage interpolation.

    Reference defaults: 200K -> 167K and 1M -> 967K, hence T(C) = C - 33K.
    See docs/context-compaction.md for the CLI-version and output-reserve caveats.
    """
    from obs_agent.claude_context import default_compaction_threshold

    return default_compaction_threshold(context_tokens)


def auto_compact_window_for_context(
    context_tokens: int,
    *,
    auto_compact_window_tokens: int = _DEFAULT_AUTO_COMPACT_WINDOW_TOKENS,
) -> int:
    """Return the Claude Code auto-compact window to pass for a model context.

    The window should match the resolved model context so Claude Code's own
    compaction trigger retains the same reserved token headroom as native
    sessions. Operators can set ``OBS_AUTO_COMPACT_WINDOW_TOKENS`` as an
    emergency cap for a provider with a smaller observed prompt limit.
    """
    if context_tokens <= 0:
        return 0
    if auto_compact_window_tokens <= 0:
        return context_tokens
    return min(context_tokens, auto_compact_window_tokens)


def default_auto_compact_window_for_model(
    model_str: str,
    context_tokens: int,
) -> int:
    """Return OBS's built-in auto-compact window for a resolved model.

    By default, OBS passes the resolved context window through to Claude Code.
    SessionManager also selects a sufficient CLI context tier and supplies the
    percentage guard. The reference targets are 167K for a 200K window, 367K
    for 400K, and 967K for 1M; the suffix alone does not enforce this policy.
    """
    if context_tokens <= 0:
        return 0
    return context_tokens


def auto_compact_window_for_model(
    model_str: str,
    context_tokens: int,
    *,
    auto_compact_window_tokens: int = _DEFAULT_AUTO_COMPACT_WINDOW_TOKENS,
) -> int:
    """Return the Claude Code auto-compact window for a model/context pair.

    ``auto_compact_window_tokens`` is an explicit operator override. A value of
    0 means "use the resolved OBS context window". A positive override can
    lower that window but cannot enlarge it.
    """
    if context_tokens <= 0:
        return 0
    if auto_compact_window_tokens > 0:
        return min(context_tokens, auto_compact_window_tokens)
    return default_auto_compact_window_for_model(model_str, context_tokens)


def is_claude_model(model: str) -> bool:
    """Return True if *model* is an Anthropic Claude model."""
    clean = model.split("[")[0].strip().lower()
    return clean.startswith("claude") or resolve_model(clean).startswith("claude")


IMMUTABLE_PATTERNS: list[str] = [
    "Misc/Meeting Notes",
]


def _resolved(path: Path) -> Path:
    return path.expanduser().resolve(strict=False)


def _is_within(path: Path, parent: Path) -> bool:
    normalized_path = _resolved(path)
    normalized_parent = _resolved(parent)
    return normalized_path == normalized_parent or normalized_parent in normalized_path.parents


@dataclass
class OBSConfig:
    """Central configuration for OBS Agent."""

    vault_path: Path = field(default_factory=lambda: _DEFAULT_VAULT)
    model: str = "gpt-6.1-terra"
    # Shorthand default model used when OBS_AGENT_MODEL is not set.
    # Resolved via MODEL_RESOLUTION (e.g. "terra" → "gpt-6.1-terra");
    # full model names pass through unchanged.
    # Change this to e.g. "claude" to make root sessions default to Claude.
    default_model: str = "terra"
    effort_level: str | None = None
    # Effort stamped onto sessions OBS creates from now on (new topics and
    # fork=false children) when none is chosen. It is saved as that session's
    # selection, so sessions that already exist keep their current effort and
    # their prompt cache (effort is part of the cache key). Daniel 2026-11-04:
    # "default effort for all models to high and only keep max for high stakes
    # things" (obs-74; production had it as OBS_PROD_NEW_SESSION_EFFORT_LEVEL=high
    # since 2026-11-04). OBS_NEW_SESSION_EFFORT_LEVEL=auto (or empty) turns it off.
    new_session_effort_level: str | None = "high"
    user_timezone: str = "Europe/Warsaw"
    model_effort_levels: dict[str, str] = field(default_factory=dict)
    claude_dir: str = ".claude"
    agent_entry_file: str = "CLAUDE.md"
    daemon_host: str = "127.0.0.1"
    daemon_port: int = 7832
    cache_window_seconds: int = _DEFAULT_CACHE_WINDOW_SECONDS
    max_queue_continuations: int = 3
    bg_fork_timeout: float = 600.0  # seconds to wait for background forks
    max_buffer_size: int = 10 * 1024 * 1024  # 10 MB SDK JSON buffer limit
    context_window_estimate_tokens: int = 872_000
    auto_compact_window_tokens: int = _DEFAULT_AUTO_COMPACT_WINDOW_TOKENS
    context_probe_claude_cli: bool = False
    claude_idle_process_cap: int | None = None
    claude_kill_on_idle: bool = False
    # vault-u3b.78: evict idle AgentTask child CLIs after this many seconds
    # (they reconnect lazily with --resume on the next wake); 0 disables.
    claude_idle_evict_seconds: float = 1800.0
    # vault-s40i5: at most this many agents working at once; a new start waits when
    # full (Daniel 2026-12-02 13:00Z/13:12Z: "20 agents ... at once", "for active
    # agents"). Idle CLIs are closed by claude_kill_on_idle, not counted. 0 disables.
    claude_live_process_cap: int = 20
    # The cap is a ceiling (ops-1028.3): only Daniel's/Pati's messages and a child
    # whose parent is blocked on it in AgentTaskOutput go over it, and that child
    # only while host and container memory meet this floor.
    # The valve wait also lets an aged local start take the next free slot.
    claude_cap_overflow_min_available_gib: float = 16.0
    claude_cap_overflow_after_seconds: float = 600.0
    # Telegram users whose own messages run foreground and never wait on the cap
    # (Daniel, Pati). P0 2026-12-03; the E2E lane sets its test user here.
    direct_human_user_ids: tuple[int, ...] = (227177188, 1350518665)
    fork_cache_warmup_delay_seconds: float = 1.0

    # Cache proxy
    cache_proxy_port: int = 18923
    cache_proxy_enabled: bool = True

    # CLI proxy (CLIProxyAPI — routes non-Anthropic models)
    cli_proxy_base_url: str = "http://127.0.0.1:8317"
    cli_proxy_api_key: str = "sk-anything"  # Must match api-keys in cliproxyapi.conf

    # Telegram
    telegram_bot_token: str | None = None
    telegram_bot_tokens: list[str] = field(default_factory=list)
    telegram_userbot_api_id: int | None = None
    telegram_userbot_api_hash: str | None = None
    telegram_userbot_session: str | None = None
    telegram_group_folder_title: str | None = None
    telegram_group_addlist_url: str | None = None
    telegram_allowed_user_ids: list[int] = field(default_factory=list)
    # The principal (Daniel). Only his own /restart overrides a shared-service freeze (ops-47.6, G1).
    telegram_principal_user_id: int | None = 227177188
    telegram_notify_username: str | None = None
    telegram_temp_root: Path = field(default_factory=lambda: _DEFAULT_TELEGRAM_TEMP_ROOT)
    telegram_state_db_path: Path = field(default_factory=lambda: _DEFAULT_TELEGRAM_STATE_DB_PATH)
    telegram_state_retention_days: int = 30
    telegram_transcription_script: Path = field(
        default_factory=lambda: _DEFAULT_TELEGRAM_TRANSCRIPTION_SCRIPT
    )
    telegram_transport_base_chat_interval_seconds: float = 0.35
    telegram_transport_max_chat_interval_seconds: float = 5.0
    telegram_typing_action_interval_seconds: float = 4.0
    telegram_typing_actions_enabled: bool = True

    # --- Class Methods ---

    @classmethod
    def from_env(cls) -> OBSConfig:
        """Build config from environment variables, falling back to defaults."""
        kwargs: dict = {}

        if vault := os.environ.get("OBS_VAULT_PATH"):
            kwargs["vault_path"] = Path(vault)
        if default_model := os.environ.get("OBS_DEFAULT_MODEL"):
            kwargs["default_model"] = default_model.strip()
        if entry_file := os.environ.get("OBS_AGENT_ENTRY_FILE"):
            kwargs["agent_entry_file"] = entry_file.strip() or "CLAUDE.md"
        if model := os.environ.get("OBS_AGENT_MODEL") or os.environ.get("OBS_MODEL"):
            kwargs["model"] = resolve_model(model.strip())
        else:
            dm = kwargs.get("default_model", "terra")
            kwargs["model"] = resolve_model(dm)
        from obs_agent.effort import normalize_effort

        if effort := os.environ.get("OBS_EFFORT_LEVEL"):
            kwargs["effort_level"] = normalize_effort(effort)
        if "OBS_NEW_SESSION_EFFORT_LEVEL" in os.environ:
            raw_new = os.environ["OBS_NEW_SESSION_EFFORT_LEVEL"].strip()
            new_effort = normalize_effort(raw_new) if raw_new else "auto"
            kwargs["new_session_effort_level"] = None if new_effort == "auto" else new_effort
        if user_timezone := os.environ.get("OBS_USER_TIMEZONE"):
            kwargs["user_timezone"] = user_timezone.strip() or "Europe/Warsaw"
        if raw_defaults := os.environ.get("OBS_MODEL_EFFORT_LEVELS"):
            import json

            defaults = json.loads(raw_defaults)
            if not isinstance(defaults, dict):
                raise ValueError("OBS_MODEL_EFFORT_LEVELS must be a JSON object")
            kwargs["model_effort_levels"] = {
                resolve_model_context(model).model.lower(): normalize_effort(effort)
                for model, effort in defaults.items()
            }
        if host := os.environ.get("OBS_DAEMON_HOST"):
            kwargs["daemon_host"] = host
        if port := os.environ.get("OBS_DAEMON_PORT"):
            kwargs["daemon_port"] = int(port)
        if window := os.environ.get("OBS_CACHE_WINDOW"):
            kwargs["cache_window_seconds"] = int(window)
        if max_cont := os.environ.get("OBS_MAX_QUEUE_CONTINUATIONS"):
            kwargs["max_queue_continuations"] = int(max_cont)
        if bg_timeout := os.environ.get("OBS_BG_FORK_TIMEOUT"):
            kwargs["bg_fork_timeout"] = float(bg_timeout)
        if buf_size := os.environ.get("OBS_MAX_BUFFER_SIZE"):
            kwargs["max_buffer_size"] = int(buf_size)
        if context_est := os.environ.get("OBS_CONTEXT_WINDOW_ESTIMATE_TOKENS"):
            kwargs["context_window_estimate_tokens"] = int(context_est)
        if compact_window := os.environ.get("OBS_AUTO_COMPACT_WINDOW_TOKENS"):
            kwargs["auto_compact_window_tokens"] = int(compact_window)
        if probe_cli := os.environ.get("OBS_CONTEXT_PROBE_CLAUDE_CLI"):
            kwargs["context_probe_claude_cli"] = probe_cli.strip().lower() in {"1", "true", "yes", "on"}
        if idle_cap := os.environ.get("OBS_CLAUDE_IDLE_PROCESS_CAP"):
            kwargs["claude_idle_process_cap"] = int(idle_cap)
        if idle_evict := os.environ.get("OBS_CLAUDE_IDLE_EVICT_SECONDS"):
            kwargs["claude_idle_evict_seconds"] = float(idle_evict)
        if live_cap := os.environ.get("OBS_CLAUDE_LIVE_PROCESS_CAP"):
            kwargs["claude_live_process_cap"] = int(live_cap)
        if overflow_floor := os.environ.get("OBS_CLAUDE_CAP_OVERFLOW_MIN_AVAILABLE_GIB"):
            kwargs["claude_cap_overflow_min_available_gib"] = float(overflow_floor)
        if human_ids := os.environ.get("OBS_DIRECT_HUMAN_USER_IDS"):
            kwargs["direct_human_user_ids"] = tuple(
                int(uid.strip()) for uid in human_ids.split(",") if uid.strip()
            )
        if overflow_after := os.environ.get("OBS_CLAUDE_CAP_OVERFLOW_AFTER_SECONDS"):
            kwargs["claude_cap_overflow_after_seconds"] = float(overflow_after)
        if kill_on_idle := os.environ.get("OBS_CLAUDE_KILL_ON_IDLE"):
            kwargs["claude_kill_on_idle"] = kill_on_idle.strip().lower() in {"1", "true", "yes", "on"}
        if fork_cache_delay := os.environ.get("OBS_FORK_CACHE_WARMUP_DELAY_SECONDS"):
            kwargs["fork_cache_warmup_delay_seconds"] = float(fork_cache_delay)
        if proxy_port := os.environ.get("OBS_CACHE_PROXY_PORT"):
            kwargs["cache_proxy_port"] = int(proxy_port)
        if proxy_enabled := os.environ.get("OBS_CACHE_PROXY_ENABLED"):
            kwargs["cache_proxy_enabled"] = proxy_enabled.strip().lower() in {"1", "true", "yes", "on"}
        if cli_proxy_url := os.environ.get("OBS_CLI_PROXY_BASE_URL"):
            kwargs["cli_proxy_base_url"] = cli_proxy_url.strip()
        if cli_proxy_key := os.environ.get("OBS_CLI_PROXY_API_KEY"):
            kwargs["cli_proxy_api_key"] = cli_proxy_key.strip()
        raw_tokens = (os.environ.get("OBS_TELEGRAM_BOT_TOKENS") or "").strip()
        if raw_tokens:
            kwargs["telegram_bot_tokens"] = [
                token.strip() for token in raw_tokens.split(",") if token.strip()
            ]
        if tg_token := os.environ.get("OBS_TELEGRAM_BOT_TOKEN"):
            kwargs["telegram_bot_token"] = tg_token.strip()
        if userbot_api_id := os.environ.get("OBS_TELEGRAM_USERBOT_API_ID"):
            kwargs["telegram_userbot_api_id"] = int(userbot_api_id)
        if userbot_api_hash := os.environ.get("OBS_TELEGRAM_USERBOT_API_HASH"):
            kwargs["telegram_userbot_api_hash"] = userbot_api_hash.strip()
        if userbot_session := os.environ.get("OBS_TELEGRAM_USERBOT_SESSION"):
            kwargs["telegram_userbot_session"] = userbot_session.strip()
        if tg_folder_title := os.environ.get("OBS_TELEGRAM_GROUP_FOLDER_TITLE"):
            kwargs["telegram_group_folder_title"] = tg_folder_title.strip() or None
        if tg_addlist_url := os.environ.get("OBS_TELEGRAM_GROUP_ADDLIST_URL"):
            kwargs["telegram_group_addlist_url"] = tg_addlist_url.strip() or None
        if tg_users := os.environ.get("OBS_TELEGRAM_ALLOWED_USERS"):
            kwargs["telegram_allowed_user_ids"] = [
                int(uid.strip()) for uid in tg_users.split(",") if uid.strip()
            ]
        if tg_principal := os.environ.get("OBS_TELEGRAM_PRINCIPAL_USER_ID"):
            kwargs["telegram_principal_user_id"] = int(tg_principal.strip()) if tg_principal.strip() else None
        if tg_username := os.environ.get("OBS_TELEGRAM_NOTIFY_USERNAME"):
            kwargs["telegram_notify_username"] = tg_username.lstrip("@").strip() or None
        if tg_temp_root := os.environ.get("OBS_TELEGRAM_TEMP_ROOT"):
            kwargs["telegram_temp_root"] = Path(tg_temp_root)
        if tg_state_db := os.environ.get("OBS_TELEGRAM_STATE_DB_PATH"):
            kwargs["telegram_state_db_path"] = Path(tg_state_db)
        if tg_state_retention := os.environ.get("OBS_TELEGRAM_STATE_RETENTION_DAYS"):
            kwargs["telegram_state_retention_days"] = int(tg_state_retention)
        if tg_transcribe := os.environ.get("OBS_TELEGRAM_TRANSCRIPTION_SCRIPT"):
            kwargs["telegram_transcription_script"] = Path(tg_transcribe)
        if tg_transport_base := os.environ.get("OBS_TELEGRAM_TRANSPORT_BASE_CHAT_INTERVAL_SECONDS"):
            kwargs["telegram_transport_base_chat_interval_seconds"] = float(tg_transport_base)
        if tg_transport_max := os.environ.get("OBS_TELEGRAM_TRANSPORT_MAX_CHAT_INTERVAL_SECONDS"):
            kwargs["telegram_transport_max_chat_interval_seconds"] = float(tg_transport_max)
        if tg_typing_interval := os.environ.get("OBS_TELEGRAM_TYPING_ACTION_INTERVAL_SECONDS"):
            kwargs["telegram_typing_action_interval_seconds"] = float(tg_typing_interval)
        if tg_typing_enabled := os.environ.get("OBS_TELEGRAM_TYPING_ACTIONS_ENABLED"):
            kwargs["telegram_typing_actions_enabled"] = tg_typing_enabled.strip().lower() in {
                "1",
                "true",
                "yes",
                "on",
            }

        return cls(**kwargs)

    # --- Claude Paths ---

    @property
    def claude_path(self) -> Path:
        return self.vault_path / self.claude_dir

    @property
    def context_path(self) -> Path:
        return self.vault_path / self.agent_entry_file

    @property
    def skills_dir(self) -> Path:
        return self.claude_path / "skills"

    @property
    def memory_dir(self) -> Path:
        return self.claude_path / "memory"

    @property
    def system_dir(self) -> Path:
        return self.claude_path / "system"

    @property
    def topics_dir(self) -> Path:
        return self.claude_path / "topics"

    @property
    def drafts_dir(self) -> Path:
        return self.claude_path / "drafts"

    @property
    def memory_parent_note(self) -> Path:
        return self.claude_path / "memory.md"

    # --- Daemon ---

    @property
    def base_url(self) -> str:
        return f"http://{self.daemon_host}:{self.daemon_port}"

    # --- Immutable Paths ---

    @property
    def immutable_patterns(self) -> list[str]:
        return list(IMMUTABLE_PATTERNS)

    def is_immutable(self, path: Path) -> bool:
        """Check if a path matches any immutable pattern."""
        path_str = str(path)
        return any(pattern in path_str for pattern in IMMUTABLE_PATTERNS)

    # --- Validation ---

    @property
    def telegram_primary_bot_token(self) -> str | None:
        """Primary Telegram bot token used for polling updates."""
        if self.telegram_bot_token:
            return self.telegram_bot_token
        if self.telegram_bot_tokens:
            return self.telegram_bot_tokens[0]
        return None

    @property
    def telegram_sender_bot_tokens(self) -> list[str]:
        """Ordered deduplicated sender token list (primary first)."""
        ordered: list[str] = []
        primary = self.telegram_primary_bot_token
        if primary:
            ordered.append(primary)
        for token in self.telegram_bot_tokens:
            if token and token not in ordered:
                ordered.append(token)
        return ordered

    def validate(self) -> None:
        """Validate that expected vault structure exists. Raises FileNotFoundError."""
        if not self.vault_path.exists():
            raise FileNotFoundError(f"Vault not found: {self.vault_path}")
        if not self.claude_path.is_dir():
            raise FileNotFoundError(f".claude directory not found: {self.claude_path}")
        if not _is_within(self.context_path, self.vault_path):
            raise ValueError(f"Agent entry file must be inside vault: {self.context_path}")
        if not self.context_path.is_file():
            raise FileNotFoundError(f"Agent entry file not found: {self.context_path}")
        if _is_within(self.telegram_state_db_path, self.telegram_temp_root):
            raise ValueError(
                "Invalid Telegram state DB path: OBS_TELEGRAM_STATE_DB_PATH must be outside "
                "OBS_TELEGRAM_TEMP_ROOT to avoid startup cleanup deleting persistence data."
            )
