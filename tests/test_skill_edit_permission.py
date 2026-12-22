import asyncio
import os

from claude_agent_sdk import PermissionResultAllow, PermissionResultDeny

from obs_agent.skill_edit_permission import is_skill_edit, make_can_use_tool


def _vault(tmp_path):
    skills = tmp_path / "vault" / ".claude" / "skills" / "demo"
    skills.mkdir(parents=True)
    (tmp_path / "vault" / ".claude" / "settings.json").write_text("{}")
    return tmp_path / "vault"


def test_allows_edit_tools_under_skills(tmp_path):
    vault = _vault(tmp_path)
    for tool, key in (("Edit", "file_path"), ("Write", "file_path"), ("MultiEdit", "file_path"),
                      ("NotebookEdit", "notebook_path")):
        assert is_skill_edit(tool, {key: str(vault / ".claude/skills/demo/SKILL.md")}, vault)
    assert is_skill_edit("Write", {"file_path": str(vault / ".claude/skills/new/scripts/x.py")}, vault)
    assert is_skill_edit("Write", {"file_path": ".claude/skills/demo/SKILL.md"}, vault)


def test_denies_protected_paths_and_other_tools(tmp_path):
    vault = _vault(tmp_path)
    assert not is_skill_edit("Edit", {"file_path": str(vault / ".claude/settings.json")}, vault)
    assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/hooks/x.py")}, vault)
    assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/skills")}, vault)
    assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/skills/../settings.json")}, vault)
    assert not is_skill_edit("Write", {"file_path": str(vault / ".git/config")}, vault)
    assert not is_skill_edit("Bash", {"command": "touch .claude/skills/x"}, vault)
    assert not is_skill_edit("Write", {}, vault)


def test_symlink_out_of_skills_is_denied(tmp_path):
    vault = _vault(tmp_path)
    os.symlink(vault / ".claude", vault / ".claude/skills/escape")
    assert not is_skill_edit("Edit", {"file_path": str(vault / ".claude/skills/escape/settings.json")}, vault)


def test_callback_results(tmp_path):
    vault = _vault(tmp_path)
    cb = make_can_use_tool(vault)
    allow = asyncio.run(cb("Edit", {"file_path": str(vault / ".claude/skills/demo/SKILL.md")}, None))
    deny = asyncio.run(cb("Edit", {"file_path": str(vault / ".claude/settings.json")}, None))
    assert isinstance(allow, PermissionResultAllow)
    assert isinstance(deny, PermissionResultDeny) and ".claude/skills" in deny.message
