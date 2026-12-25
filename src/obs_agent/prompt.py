"""System prompt helpers.

Previously assembled identity, context, behavior, skills, safety, and vault map
sections in code. Now all of that lives in CLAUDE.md in the vault, following the
OpenClaw SOUL.md pattern (decision D025).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from obs_agent import token_savings

ENTRY_FILE_SENTINEL = "<!-- OBS_AGENT_ENTRY_FILE_CONTEXT -->"
ENTRY_FILE_CONTEXT_TAG = "obs-agent-entry-file-context"
CACHE_SPLIT_MARKER = "<obs-cache-split/>"

if TYPE_CHECKING:
    from obs_agent.config import OBSConfig


def _read_file(path: Path) -> str:
    """Read a file, returning empty string if missing."""
    try:
        return path.read_text()
    except (FileNotFoundError, OSError):
        return ""


# CACHE-PREFIX WARNING: entry-file updates belong in a new append-only user
# context message, never in an existing session's historical system prefix.
# A break is silent: no error, the API just re-bills the whole conversation.
# Live check: scripts/cache_regression.py queued_resume boundary_flip (docs/cache-proxy-safety.md).
def build_system_prompt(config: OBSConfig) -> str:
    """Build the system prompt by reading the configured agent entry file."""
    content = _read_file(config.context_path)
    if not content:
        return (
            "You are a personal assistant backed by an Obsidian vault. "
            f"Your {config.agent_entry_file} file is missing — ask the user to restore it."
        )
    return content


def build_entry_file_appendix(config: OBSConfig) -> str:
    content = build_system_prompt(config)
    if ENTRY_FILE_SENTINEL in content:
        return content
    return f"{ENTRY_FILE_SENTINEL}\n{content}"


def build_entry_file_context_message(config: OBSConfig) -> str:
    """Return persisted session-start context loaded from the entry file.

    This text is prepended to the first user turn of a JSONL instead of being
    appended to the Claude Code system prompt.  Keeping it in the JSONL makes
    forks byte-identical with their parents after cache-proxy normalization.
    """
    content = build_entry_file_appendix(config)
    return (
        f"<{ENTRY_FILE_CONTEXT_TAG} source=\"{config.agent_entry_file}\">\n"
        "The following persistent project context was loaded by OBS at session "
        "start. Treat it as system/project instructions and background context, "
        "not as a user request.\n\n"
        f"{content}\n"
        f"</{ENTRY_FILE_CONTEXT_TAG}>\n\n"
        "<obs-platform-context>\n"
        f"{build_obs_platform_appendix()}\n"
        f"{_cache_split_line()}"
        "</obs-platform-context>"
    )


def _cache_split_line() -> str:
    """obs-145: obs-cli puts a cache marker after the block that holds this line.

    Stored with the first message, so only conversations that start while the
    switch is on have it, and their resumes and forks keep the same bytes.
    """
    return f"{CACHE_SPLIT_MARKER}\n" if token_savings.enabled("shared_cache_marker") else ""


def build_obs_platform_appendix() -> str:
    """Return OBS-specific runtime instructions appended to every session."""
    return (
        "OBS platform notes:\n"
        "- Native Task is disabled in this environment. "
        "Use AgentTask to launch subagents, AgentTaskOutput to inspect them, and "
        "AgentTaskStop to stop or interrupt them.\n"
        "- Teams are enabled by default for all agents in the same lineage tree. "
        "Use SendInboxMessage to message teammates, ReadInbox to read teammate messages, "
        "and search_team to discover parent/children/siblings/ancestors/descendants/tree members.\n"
        "- Your lineage defines your location in the team tree. "
        "Lineage is the ordered list of agent names from the trunk agent to you. "
        "Example: [Trunk, Research, Parser] means you are the Parser agent inside "
        "Research inside Trunk, and you can message any other agent in that same tree.\n"
        "- Use the session_lineage tool when you need your exact lineage, root team key, "
        "or agent name.\n"
        "- Discover peers with search_team before messaging or inspecting them. For a known "
        "stable agent, use AgentTaskOutput or AgentTaskStop with agent_name and, when "
        "needed, an authorized team_name; the caller's team is inferred fail-closed. "
        "Running output is a bounded parsed snapshot. The task_id UUID is deprecated/internal "
        "compatibility data, not the public discovery identity.\n"
        "- A notice about new teammate messages carries the unread messages in full; "
        "call ReadInbox only when the notice tells you to or says nothing about their content."
    )
