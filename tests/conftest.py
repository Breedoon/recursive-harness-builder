"""Shared test fixtures for OBS Agent."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest


# ---------------------------------------------------------------------------
# Unit tests may not use or write the live system (ops-1193.1, 2026-12-25).
#
# Agent shells inherit the production OBS_* settings. A test run staged a
# shutdown through the inherited OBS_SHUTDOWN_SENTINEL, wrote the live latch,
# and every outside watcher treated OBS as stopped on purpose for nine hours.
# So: drop the whole inherited OBS / cache-proxy / team environment, point the
# live defaults at a scratch directory, and refuse writes under the live trees
# in this process. The isolated live-test lane sets its own environment and
# proves it (attestation file), so it is left alone.
# ---------------------------------------------------------------------------
_LANE = any(os.environ.get(k) for k in ("OBS_TEST_ATTESTATION", "OBS_LIVE_TEST_ATTESTATION_FILE",
                                       "OBS_E2E_RUN_ID"))  # an obs-e2e runner container
_REAL_HOME = os.path.expanduser("~")
_SCRATCH = tempfile.mkdtemp(prefix="obs-tests-")


def _isolate_environment() -> None:
    keep = ("OBS_TEST_", "OBS_RUN_", "OBS_BROKEN_", "OBS_LIVE_")
    for key in list(os.environ):
        if key.startswith(("OBS_", "CACHE_PROXY_", "CACHE_REGRESSION_", "CLAUDE_CODE_", "TELEGRAM_MEDIA_")) \
                and not key.startswith(keep):
            del os.environ[key]
    state = f"{_SCRATCH}/state"
    home = f"{_SCRATCH}/home"
    os.makedirs(state, exist_ok=True)
    os.makedirs(f"{home}/.claude", exist_ok=True)
    os.environ.update({
        "HOME": home,
        "OBS_STATE_DIR": state,
        "OBS_SHUTDOWN_SENTINEL": f"{state}/obs-telegram-prod.shutdown",
        "OBS_KILLSWITCH_SENTINEL": f"{state}/obs-telegram-prod.killswitch",
        "OBS_TELEGRAM_PROD_SHUTDOWN_FILE": f"{state}/obs-telegram-prod.shutdown",
        "OBS_TELEGRAM_PROD_RECOVERY_DISABLE_FILE": f"{state}/obs-telegram-prod.recovery-disabled",
        "OBS_CONTROL_DIR": f"{state}/obs-control",
        "OBS_TURN_PRIORITY_DIR": f"{state}/obs-turn-priority",
        "OBS_SESSION_REPLAY_PROVENANCE_DIR": f"{state}/session-replay",
        "OBS_JSONL_TORN_BACKUP_DIR": f"{state}/jsonl-torn-repair",
        "OBS_START_STEP_LOG": f"{state}/start-step-warnings.jsonl",
        "CACHE_PROXY_LOG_DIR": f"{_SCRATCH}/cache-proxy",
    })


_LIVE_TREES = tuple(os.path.realpath(p) + os.sep for p in (
    "/workspace/runtime/state", "/workspace/runtime/logs", "/workspace/runtime/git",
    f"{_REAL_HOME}/.claude",
))
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = {"os.remove": (0,), "os.rmdir": (0,), "os.mkdir": (0,), "os.truncate": (0,),
                "os.rename": (0, 1), "os.link": (1,), "os.symlink": (1,), "shutil.rmtree": (0,),
                "sqlite3.connect": (0,)}


def _refuse_live_writes(event: str, args: tuple) -> None:
    if event == "open":
        if not (isinstance(args[2], int) and args[2] & _WRITE_FLAGS):
            return
        paths = (args[0],)
    elif event in _PATH_EVENTS:
        paths = tuple(args[i] for i in _PATH_EVENTS[event])
    else:
        return
    for path in paths:
        if isinstance(path, bytes):
            path = os.fsdecode(path)
        if not isinstance(path, (str, os.PathLike)) or str(path).startswith(("file:", ":memory:")):
            continue
        if (os.path.realpath(path) + os.sep).startswith(_LIVE_TREES):
            raise PermissionError(f"test isolation: refused {event} on live path {path}")


if not _LANE:
    _isolate_environment()
    sys.addaudithook(_refuse_live_writes)


@pytest.fixture
def commit_hook():
    """Create reviewed hook code in an isolated Git-backed test vault."""
    def commit(root: Path, relative: str, source: str) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
        def git(*args):
            subprocess.run(
                ["git", "-c", "user.name=OBS tests", "-c", "user.email=tests@example.invalid",
                 "-C", str(root), *args], check=True, capture_output=True,
            )
        if not (root / ".git").exists():
            git("init", "-q")
        git("add", "--", relative)
        git("commit", "-qm", "Reviewed test hook")
        return path
    return commit


# ---------------------------------------------------------------------------
# Unit tests may only signal processes they started (obs-3, 2026-10-16).
#
# Tests run inside obs-test next to the live fleet. A test that let a MagicMock
# pid reach kill_process_tree (int(MagicMock()) == 1) SIGKILLed every process
# under supervisord three times in nine minutes. Signals to anything that is
# not this pytest process or one of its descendants are refused with
# PermissionError (an OSError, so code that tolerates a vanished pid moves on).
# ---------------------------------------------------------------------------
_REAL_KILL, _REAL_KILLPG = os.kill, os.killpg
_PYTEST_PID = os.getpid()


def _parent_pid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return int(stat.rsplit(")", 1)[1].split()[1])


def _is_own_process(pid: int) -> bool:
    seen = 0
    while pid > 1 and seen < 64:
        if pid == _PYTEST_PID:
            return True
        pid = _parent_pid(pid) or 0
        seen += 1
    return False


def _guarded_kill(pid, sig):
    if sig != 0:
        target = -pid if isinstance(pid, int) and pid < -1 else pid
        if type(target) is not int or target <= 1 or not _is_own_process(target):
            raise PermissionError(f"test isolation: refused os.kill({pid!r}, {sig!r}) outside the test process tree")
    return _REAL_KILL(pid, sig)


def _guarded_killpg(pgid, sig):
    if sig != 0 and (type(pgid) is not int or pgid <= 1 or not _is_own_process(pgid)):
        raise PermissionError(f"test isolation: refused os.killpg({pgid!r}, {sig!r}) outside the test process tree")
    return _REAL_KILLPG(pgid, sig)


os.kill = _guarded_kill
os.killpg = _guarded_killpg


# ---------------------------------------------------------------------------
# Prevent real Claude Code CLI subprocess spawning in unit tests.
#
# Tests that mock ConversationRunner still hit SessionManager.get_client()
# which calls ClaudeSDKClient.connect() → launches a real CLI subprocess.
# These subprocesses fail (nested session detection) but their
# ThreadedChildWatcher threads accumulate across tests and eventually
# hang the test suite.  Patching get_client for affected tests prevents
# subprocess spawning entirely.
# Tests that explicitly test get_client behavior (e.g., TestClientLifecycle)
# should mark themselves with @pytest.mark.real_get_client to opt out.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _mock_session_get_client(request):
    """Prevent SessionManager.get_client from spawning real CLI processes.

    Skipped for tests marked with ``@pytest.mark.real_get_client``.
    """
    if request.node.get_closest_marker("real_get_client"):
        yield
    else:
        with patch("obs_agent.session.SessionManager.get_client", new_callable=AsyncMock):
            yield

# ---------------------------------------------------------------------------
# Unit tests must not mint real agent teams (obs-15 re-check 2, R-3/M6-2).
#
# OBS writes team state under ``Path.home() / ".claude" / "teams"``. Unit tests
# that exercise topic routes, restore and inline forks ran against the real
# home and created production root-team dirs: 15 per full non-live run, 2223
# historical, each with ``config.json`` ``cwd`` under ``/tmp/pytest-of-...``.
# Every non-live test now gets its own home for Path.home(); live, integration
# and Telegram-smoke tests keep the real one. The env HOME is left alone so
# subprocesses (git, CLI fakes) behave as before. A session guard fails the run
# if a test still creates a pytest-made team dir under the real home.
# ---------------------------------------------------------------------------
_REAL_HOME = Path(os.path.expanduser("~"))
_REAL_TEAMS = _REAL_HOME / ".claude" / "teams"
_LIVE_MARKERS = ("live", "integration", "eval", "serial")


def _uses_real_home(request) -> bool:
    node = request.node
    for mark in node.iter_markers():
        if mark.name in _LIVE_MARKERS or mark.name.startswith("telegram_"):
            return True
    return "live" in Path(str(node.fspath)).name


def _pytest_made_team_dirs(root: Path) -> set[str]:
    """Team dirs whose config.json cwd is a pytest tmp dir (the only test-made signature)."""
    found: set[str] = set()
    try:
        entries = list(root.iterdir())
    except OSError:
        return found
    for entry in entries:
        cfg = entry / "config.json"
        try:
            text = cfg.read_text(encoding="utf-8")
        except OSError:
            continue
        if '"/tmp/pytest-of-' in text or "/pytest-of-" in text:
            found.add(entry.name)
    return found


@pytest.fixture(scope="session")
def _teams_isolated_home(tmp_path_factory) -> Path:
    """A home that mirrors the real one except ``.claude/teams``, which is private and empty.

    Every other top-level entry of the real home, and of the real ``~/.claude``, is a
    symlink, so tests that read real config or the CLI's ``.claude/projects`` transcripts
    (real-subprocess tests) see exactly what they saw before. Only team state is isolated.
    """
    home = tmp_path_factory.mktemp("teams-isolated-home")
    try:
        real_entries = list(_REAL_HOME.iterdir())
    except OSError:
        real_entries = []
    for entry in real_entries:
        if entry.name == ".claude":
            continue
        try:
            (home / entry.name).symlink_to(entry)
        except OSError:
            pass
    claude = home / ".claude"
    claude.mkdir()
    real_claude = _REAL_HOME / ".claude"
    try:
        claude_entries = list(real_claude.iterdir())
    except OSError:
        claude_entries = []
    for entry in claude_entries:
        if entry.name == "teams":
            continue
        try:
            (claude / entry.name).symlink_to(entry)
        except OSError:
            pass
    (claude / "teams").mkdir()
    return home


@pytest.fixture(autouse=True)
def _no_production_fleet_health_file(monkeypatch):
    """obs-89: a TelegramBot built by a test must not write the production fleet-health file."""
    monkeypatch.setenv("OBS_FLEET_HEALTH_FILE", "")
    monkeypatch.setenv("OBS_FLEET_DOWN_CHAT_ID", "")


@pytest.fixture(autouse=True)
def _isolate_teams_home(request, _teams_isolated_home, monkeypatch):
    """Point Path.home() at the teams-isolated home so team dirs never land in the real one.

    A test that sets its own HOME (``monkeypatch.setenv("HOME", ...)``) keeps it: Path.home()
    follows the env whenever it differs from the real home.
    """
    if _uses_real_home(request):
        yield
        return
    real = str(_REAL_HOME)
    isolated = _teams_isolated_home

    def _home(cls):
        env_home = os.environ.get("HOME")
        if env_home and env_home != real:
            return Path(env_home)
        return isolated

    monkeypatch.setattr(Path, "home", classmethod(_home))
    yield


@pytest.fixture(autouse=True, scope="session")
def _guard_no_real_test_teams():
    """Fail the session if any test minted a pytest-made team dir in the real home."""
    before = _pytest_made_team_dirs(_REAL_TEAMS)
    yield
    leaked = sorted(_pytest_made_team_dirs(_REAL_TEAMS) - before)
    assert not leaked, (
        f"tests created {len(leaked)} real team dir(s) under {_REAL_TEAMS}: {leaked[:10]} "
        "-- isolate Path.home() (see _isolate_teams_home)"
    )


@pytest.fixture(autouse=True)
def _isolate_control_channel(tmp_path_factory, monkeypatch):
    """Never let a test bot replace the live bot's external control socket (vault-h667)."""
    monkeypatch.setenv("OBS_CONTROL_DIR", str(tmp_path_factory.mktemp("obs-control")))
    monkeypatch.setenv("OBS_CONTROL_DISABLE", "1")
    yield


@pytest.fixture(autouse=True)
def _isolate_external_agents(tmp_path_factory, monkeypatch):
    """Never let a test bot start the live external-agent worker, which drives the real Dot UI (ops-826.5)."""
    monkeypatch.setenv("OBS_EXTERNAL_AGENTS_JOURNAL", str(tmp_path_factory.mktemp("external-agents") / "absent" / "journal.sqlite"))
    yield


@pytest.fixture(autouse=True)
def _isolate_session_replay_state(tmp_path_factory, monkeypatch):
    """Keep fork/replay provenance and terminal-completion receipts off production.

    ``fork_session_jsonl``/``prepare_session_replay`` write, and
    ``has_terminal_completion`` reads, under ``OBS_SESSION_REPLAY_PROVENANCE_DIR``
    (default ``/workspace/runtime/state/session-replay``). Unit tests had written
    148 fork receipts (``sid-fork.json``, ``child.json`` ...) into the live
    directory before this fixture (obs-6). Tests that inspect receipts still set
    their own path.
    """
    monkeypatch.setenv(
        "OBS_SESSION_REPLAY_PROVENANCE_DIR", str(tmp_path_factory.mktemp("session-replay"))
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_session_effort(monkeypatch):
    """Tests run from agent shells, which export the agent's own CLI effort.

    ``resolve_effort`` reads ``CLAUDE_CODE_EFFORT_LEVEL`` from the process
    environment, so an inherited value (e.g. ``high``) silently replaced the
    model default under test (obs-5). Tests that need it set it explicitly.
    """
    monkeypatch.delenv("CLAUDE_CODE_EFFORT_LEVEL", raising=False)
    yield


@pytest.fixture(autouse=True)
def _isolate_cache_gate(request, tmp_path_factory, monkeypatch):
    """Keep the cache-prefix gate (vault-3px5) off production state in unit tests.

    Restart-command tests see a passing gate; tests of the gate itself are marked
    ``@pytest.mark.real_cache_gate`` and get isolated state/report paths instead.
    """
    base = tmp_path_factory.mktemp("cache-gate")
    monkeypatch.setenv("OBS_RUNNING_CODE_FILE", str(base / "running.json"))
    monkeypatch.setenv("OBS_CACHE_GATE_LOG", str(base / "bypass.jsonl"))
    if request.node.get_closest_marker("real_cache_gate"):
        yield
        return
    from obs_agent import cache_gate

    monkeypatch.setattr(
        cache_gate,
        "check",
        lambda repo, **_: cache_gate.GateResult(True, [], None, "cache gate: test stub pass", {}),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_freeze_state(tmp_path_factory, monkeypatch):
    """Keep the shared-service freeze guard (ops-47.6) off the production freeze state.

    Restart tests must not pass or fail because a real freeze happens to be declared.
    """
    monkeypatch.setenv("OPS_FREEZE_STATE", str(tmp_path_factory.mktemp("freeze") / "freezes.json"))
    monkeypatch.delenv("OPS_FREEZE_ACK", raising=False)
    yield


# ---------------------------------------------------------------------------
# Load .env file for credentials (Telegram API keys, session, etc.)
# Only sets variables not already in the environment.
# ---------------------------------------------------------------------------
_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _key, _, _val = _line.partition("=")
            _key, _val = _key.strip(), _val.strip()
            if _key and _val and _key not in os.environ:
                os.environ[_key] = _val

from obs_agent.config import OBSConfig

# Persistent fixture project at project root.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_FIXTURE_VAULT = _PROJECT_ROOT / "fixture_vault"
_CLONE_SCRIPT = _PROJECT_ROOT / "scripts" / "clone_vault.sh"
_DEFAULT_REAL_VAULT = _PROJECT_ROOT / "examples" / "recursive-workflow"


class AsyncIterFromList:
    """Helper to create async iterables from lists for mocking SDK query()."""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


@pytest.fixture
def fixture_vault(tmp_path: Path) -> Path:
    """Path to a fixture vault for testing.

    Uses OBS_TEST_VAULT env var if set (e.g., from setup_fixture_vault.sh),
    otherwise creates a minimal temp vault structure.
    """
    env_path = os.environ.get("OBS_TEST_VAULT")
    if env_path:
        return Path(env_path)

    # Create minimal vault structure for unit tests
    vault = tmp_path / "vault"
    claude = vault / ".claude"
    (claude / "system").mkdir(parents=True)
    (claude / "skills").mkdir(parents=True)
    (claude / "memory").mkdir(parents=True)

    (vault / "CLAUDE.md").write_text("# OBS Agent\n\nTest context.\n")
    (claude / "memory.md").write_text("# Memory\n\nParent note for memory entries.\n")
    (claude / "skills.md").write_text("# Skills\n\nParent note for skills.\n")
    (claude / "system.md").write_text("# System\n\nParent note for system docs.\n")

    return vault


@pytest.fixture
def config(fixture_vault: Path, monkeypatch) -> OBSConfig:
    """OBSConfig pointing at the fixture vault; unit bots never call the live Beads backend."""
    import hashlib
    import json
    from obs_agent import schedule_scope

    def orphan_check(vault, owners, *, team, agent, session_id):
        scope = f"{team}/{agent}"
        bid = "ops-" + hashlib.sha256(scope.encode()).hexdigest()[:8]
        path = Path(os.environ.get("OBS_BEADS_ISSUES_FILE") or (vault / ".beads" / "issues.jsonl"))
        rows = {r["id"]: r for r in (json.loads(line) for line in path.read_text().splitlines())} if path.exists() else {}
        rows[bid] = {"id": bid, "status": "open", "labels": ["check", "orphan-check"],
                     "metadata": {"owner_team": team, "schedule_owner_scope": scope}}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(row) for row in rows.values()) + "\n")
        return bid

    monkeypatch.setattr(schedule_scope, "_ensure_orphan_check", orphan_check)
    return OBSConfig(
        vault_path=fixture_vault,
        telegram_allowed_user_ids=[12345],
        telegram_state_db_path=fixture_vault / ".claude" / "telegram-state.sqlite3",
        # Unit tests assert pre-existing effort semantics; the new-session
        # default is covered explicitly in test_sender_team_and_effort.py.
        new_session_effort_level=None,
    )


@pytest.fixture
def e2e_vault(tmp_path: Path) -> Path:
    """Create a rich fixture vault for E2E tests.

    More complete than the minimal unit test vault - includes
    skills, meeting notes (immutable), and realistic content.
    """
    env_path = os.environ.get("OBS_TEST_VAULT")
    if env_path:
        return Path(env_path)

    vault = tmp_path / "vault"
    claude = vault / ".claude"

    # Core directories
    (claude / "system" / "sessions").mkdir(parents=True)
    (claude / "skills").mkdir(parents=True)
    (claude / "memory").mkdir(parents=True)
    (claude / "topics").mkdir(parents=True)
    (claude / "drafts").mkdir(parents=True)

    # Misc/Meeting Notes (immutable test data)
    meeting_notes = vault / "Misc" / "Meeting Notes"
    meeting_notes.mkdir(parents=True)
    (vault / "Misc" / "Meeting Notes.md").write_text(
        "# Meeting Notes\n\nParent note for transcripts.\n"
    )
    (meeting_notes / "2025-01-15 standup.md").write_text(
        "# 2025-01-15 Standup\n\nDiscussed project timeline.\n"
    )
    (meeting_notes / "2025-02-04 planning.md").write_text(
        "# 2025-02-04 Planning\n\nQuarterly goals review.\n"
    )

    # Vault knowledge dirs
    (vault / "Vault" / "CS").mkdir(parents=True)
    (vault / "Vault" / "CS" / "algorithms.md").write_text(
        "# Algorithms\n\nNotes on algorithms.\n"
    )

    # CLAUDE.md at vault root
    (vault / "CLAUDE.md").write_text(
        "# OBS Agent\n\n"
        "## Context\n\n"
        "### Current Focus\n"
        "Setting up the OBS Agent system.\n\n"
        "### Active Threads\n"
        "- Building the agent MVP\n"
        "- Testing vault operations\n\n"
        "### Recent Decisions\n"
        "- Using fork-based architecture (D018)\n"
    )

    # Parent notes
    (claude / "memory.md").write_text("# Memory\n\nParent note for daily memory logs.\n")
    (claude / "skills.md").write_text(
        "# Skills\n\n"
        "## Core Skills\n"
        "- file-conventions\n"
        "- update-context\n"
        "- manage-summaries\n"
        "- create-reference\n\n"
        "## Operational Skills\n"
        "- session-offboard\n"
        "- vault-search\n"
        "- git-commit\n"
    )
    (claude / "system.md").write_text("# System\n\nParent note for system docs.\n")

    # Core skill files
    for skill_name, desc in [
        ("file-conventions", "Master reference for vault file operations"),
        ("update-context", "Persist learnings to CLAUDE.md and topics"),
        ("manage-summaries", "Lazy-append one-line summaries to parent notes"),
        ("create-reference", "Create reference cards for external content"),
    ]:
        skill_dir = claude / "skills" / skill_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\n"
            f"description: {desc}\n"
            f"metadata:\n  priority: core\n  triggers: always\n"
            f"---\n# {skill_name}\n\n{desc}.\n"
        )

    # Operational skill files
    for skill_name, desc in [
        ("session-offboard", "End-of-session context persistence"),
        ("vault-search", "Search strategies for finding vault content"),
        ("git-commit", "When and how to make meaningful vault commits"),
        ("daily-planning", "Planning with journal hierarchy"),
        ("process-meeting", "Meeting transcript handling"),
        ("ingest-content", "Process external content"),
        ("split-document", "Split growing files into directories"),
        ("proactive-behavior", "Connect dots and anticipate needs"),
    ]:
        skill_dir = claude / "skills" / skill_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\n"
            f"description: {desc}\n"
            f"metadata:\n  priority: operational\n  triggers: on demand\n"
            f"---\n# {skill_name}\n\n{desc}.\n"
        )

    return vault


@pytest.fixture
def e2e_config(e2e_vault: Path) -> OBSConfig:
    """Config pointing at the E2E fixture vault."""
    return OBSConfig(
        vault_path=e2e_vault,
        telegram_state_db_path=e2e_vault / ".claude" / "telegram-state.sqlite3",
    )


def _ensure_fixture_vault() -> Path:
    """Ensure fixture_vault/ exists by running clone_vault.sh if needed."""
    if _FIXTURE_VAULT.is_dir():
        return _FIXTURE_VAULT
    if not _CLONE_SCRIPT.exists():
        raise FileNotFoundError(f"Clone script not found: {_CLONE_SCRIPT}")
    result = subprocess.run(
        [str(_CLONE_SCRIPT)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"clone_vault.sh failed: {result.stderr}")
    if not _FIXTURE_VAULT.is_dir():
        raise RuntimeError("clone_vault.sh ran but fixture_vault/ still missing")
    return _FIXTURE_VAULT


def _resolve_real_vault_path() -> Path:
    """Resolve real vault path for safety checks."""
    raw = os.environ.get("OBS_REAL_VAULT_PATH", "").strip()
    return Path(raw) if raw else _DEFAULT_REAL_VAULT


def _same_path(a: Path, b: Path) -> bool:
    """Best-effort same-path comparison without requiring existence."""
    return a.expanduser().resolve(strict=False) == b.expanduser().resolve(strict=False)


def _ensure_template_clean_if_requested(template: Path) -> None:
    """Optional guard: fail if template fixture has uncommitted git changes."""
    required = os.environ.get("OBS_EVAL_REQUIRE_CLEAN_TEMPLATE", "").strip().lower()
    if required not in {"1", "true", "yes"}:
        return
    if not (template / ".git").is_dir():
        return
    result = subprocess.run(
        ["git", "-C", str(template), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to check template vault git status ({template}): {result.stderr}"
        )
    if result.stdout.strip():
        raise RuntimeError(
            "Template fixture vault has uncommitted changes. "
            "Refresh/clean it before running evals."
        )


def _materialize_eval_vault(template: Path) -> tuple[Path, Path]:
    """Copy template fixture into a per-run ephemeral vault."""
    run_root = Path(tempfile.mkdtemp(prefix="obs_eval_vault_run_"))
    eval_vault = run_root / "vault"
    shutil.copytree(template, eval_vault, symlinks=True)
    return run_root, eval_vault


def _assert_eval_vault_guardrails(eval_vault: Path, template: Path) -> None:
    """Prevent accidental use of the real vault path for eval runs."""
    real_vault = _resolve_real_vault_path()
    if _same_path(eval_vault, real_vault):
        raise RuntimeError(f"Unsafe eval vault path (real vault): {eval_vault}")
    if _same_path(template, real_vault):
        raise RuntimeError(
            "Unsafe fixture template path points to real vault. "
            "Set OBS_EVAL_TEMPLATE_VAULT to a safe template copy."
        )
    if _same_path(eval_vault, template):
        raise RuntimeError("Eval vault must be an ephemeral copy, not the template path")


@pytest.fixture(scope="session")
def eval_vault() -> Path:
    """Session-local ephemeral vault copy used by eval tests.

    Source template:
    - OBS_EVAL_TEMPLATE_VAULT (if set), else project fixture_vault/

    Safety:
    - Fail fast if real vault path is selected as template/target.
    - Optional clean-template guard via OBS_EVAL_REQUIRE_CLEAN_TEMPLATE=1.
    """
    template_raw = os.environ.get("OBS_EVAL_TEMPLATE_VAULT", "").strip()
    if template_raw:
        template = Path(template_raw)
        if not template.is_dir():
            raise FileNotFoundError(
                f"OBS_EVAL_TEMPLATE_VAULT does not exist or is not a directory: {template}"
            )
    else:
        template = _ensure_fixture_vault()

    _ensure_template_clean_if_requested(template)
    run_root, vault = _materialize_eval_vault(template)
    _assert_eval_vault_guardrails(vault, template)
    try:
        yield vault
    finally:
        shutil.rmtree(run_root, ignore_errors=True)


@pytest.fixture(scope="session")
def eval_config(eval_vault: Path) -> OBSConfig:
    """OBSConfig for eval tests: real vault clone, daemon port 7833."""
    return OBSConfig(vault_path=eval_vault, daemon_port=7833)


# ---------------------------------------------------------------------------
# Register cache proxy fixtures as a pytest plugin so fixtures are discovered.
# conftest_cache_proxy.py defines proxy, proxy_port, test_project, etc.
# Must add tests/ to sys.path first since pytest doesn't auto-add it.
# ---------------------------------------------------------------------------
import sys as _sys
_tests_dir = str(Path(__file__).resolve().parent)
if _tests_dir not in _sys.path:
    _sys.path.insert(0, _tests_dir)

try:
    import conftest_cache_proxy  # noqa: F401
    pytest_plugins = ["conftest_cache_proxy"]
except ImportError:
    # conftest_cache_proxy is only present in the cache-proxy worktree
    pass
