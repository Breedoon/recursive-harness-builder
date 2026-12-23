import asyncio
import json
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
    assert is_skill_edit("Write", {"file_path": str(vault / ".claude/skills/demo/./scripts/../x.py")}, vault)


def test_relative_whitespace_and_nested_protected_names_are_denied(tmp_path):
    vault = _vault(tmp_path)
    # Relative paths resolve against the CLI's cwd, which may not be the vault.
    assert not is_skill_edit("Write", {"file_path": ".claude/skills/demo/SKILL.md"}, vault)
    assert not is_skill_edit("Write", {"file_path": " " + str(vault / ".claude/skills/demo/SKILL.md")}, vault)
    assert not is_skill_edit("Write", {"file_path": "~agent/.claude/skills/demo/SKILL.md"}, vault)
    for nested in ("demo/.git/config", "demo/.claude/settings.json", "demo/settings.json", "demo/.mcp.json"):
        assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/skills" / nested)}, vault)


def test_symlink_then_dotdot_cannot_reach_settings(tmp_path):
    # The CLI folds L/.. lexically and writes <vault>/.claude/settings.json.
    vault = _vault(tmp_path)
    (vault / ".claude/skills/a/b").mkdir(parents=True)
    os.symlink(vault / ".claude/skills/a/b", vault / ".claude/L")
    assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/L/../settings.json")}, vault)
    assert not is_skill_edit("Write", {"file_path": str(vault / ".claude/L/../x.md")}, vault)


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
    deny = asyncio.run(cb("Edit", {"file_path": str(vault / ".claude/hooks/x.py")}, None))
    assert isinstance(allow, PermissionResultAllow)
    assert isinstance(deny, PermissionResultDeny) and ".claude/skills" in deny.message


SETTINGS = {"env": {"A": "1"}, "hooks": {"PreToolUse": [
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 guard.py"}]}]}}


def _settings_vault(tmp_path):
    vault = _vault(tmp_path)
    (vault / ".claude/settings.json").write_text(json.dumps(SETTINGS, indent=2))
    return vault, str(vault / ".claude/settings.json"), make_can_use_tool(vault)


def test_settings_edit_that_adds_a_hook_is_allowed(tmp_path):
    vault, path, cb = _settings_vault(tmp_path)
    after = json.loads(json.dumps(SETTINGS))
    after["hooks"]["PreToolUse"].append({"matcher": "Grep", "hooks": [{"type": "command", "command": "recall.py"}]})
    assert isinstance(asyncio.run(cb("Write", {"file_path": path, "content": json.dumps(after)}, None)),
                      PermissionResultAllow)
    text = (vault / ".claude/settings.json").read_text()
    added = '"command": "python3 guard.py"\n          },\n          {"type": "command", "command": "recall.py"}'
    edit = {"file_path": path, "old_string": '"command": "python3 guard.py"\n          }', "new_string": added}
    assert isinstance(asyncio.run(cb("Edit", edit, None)), PermissionResultAllow)
    multi = {"file_path": path, "edits": [edit]}
    assert isinstance(asyncio.run(cb("MultiEdit", multi, None)), PermissionResultAllow)
    assert text == (vault / ".claude/settings.json").read_text()  # the check never writes


def test_settings_edit_that_breaks_json_or_drops_a_hook_is_refused(tmp_path):
    vault, path, cb = _settings_vault(tmp_path)
    broken = asyncio.run(cb("Edit", {"file_path": path, "old_string": '"A": "1"', "new_string": '"A": '}, None))
    assert isinstance(broken, PermissionResultDeny) and "valid JSON" in broken.message
    dropped = asyncio.run(cb("Write", {"file_path": path, "content": json.dumps({**SETTINGS, "hooks": {}})}, None))
    assert isinstance(dropped, PermissionResultDeny) and "PreToolUse Bash" in dropped.message
    changed = asyncio.run(cb("Edit", {"file_path": path, "old_string": "guard.py", "new_string": "other.py"}, None))
    assert isinstance(changed, PermissionResultDeny)
    missing = asyncio.run(cb("Edit", {"file_path": path, "old_string": "nope", "new_string": "x"}, None))
    assert isinstance(missing, PermissionResultDeny)


def test_only_the_vault_settings_file_gets_the_settings_path(tmp_path):
    vault, path, cb = _settings_vault(tmp_path)
    local = asyncio.run(cb("Write", {"file_path": str(vault / ".claude/settings.local.json"), "content": "{}"}, None))
    assert isinstance(local, PermissionResultDeny)
    relative = asyncio.run(cb("Write", {"file_path": ".claude/settings.json", "content": json.dumps(SETTINGS)}, None))
    assert isinstance(relative, PermissionResultDeny)
    os.symlink(vault / ".claude/skills/demo", vault / ".claude/L")
    sneaky = asyncio.run(cb("Write", {"file_path": str(vault / ".claude/L/../settings.json"),
                                      "content": json.dumps(SETTINGS)}, None))
    assert isinstance(sneaky, PermissionResultDeny)


def test_settings_edits_that_switch_hooks_off_or_change_other_settings_are_refused(tmp_path):
    vault, path, cb = _settings_vault(tmp_path)
    for change in ({"disableAllHooks": True}, {"model": 5}, {"permissions": "x"}, {"env": {}}):
        after = {**json.loads(json.dumps(SETTINGS)), **change}
        res = asyncio.run(cb("Write", {"file_path": path, "content": json.dumps(after)}, None))
        assert isinstance(res, PermissionResultDeny), change
    for bad in ({"type": "prompt", "command": "x"}, {"type": "command", "command": ""},
                {"type": "command", "command": "x", "timeout": 0}, {"type": "command", "command": "x", "extra": 1},
                {"type": "command", "command": "x", "timeout": 10 ** 400}, {"type": "command", "command": "x", "timeout": 1e300}):
        after = json.loads(json.dumps(SETTINGS))
        after["hooks"]["PreToolUse"].append({"matcher": "Grep", "hooks": [bad]})
        res = asyncio.run(cb("Write", {"file_path": path, "content": json.dumps(after)}, None))
        assert isinstance(res, PermissionResultDeny), bad
    after = json.loads(json.dumps(SETTINGS))
    after["hooks"]["NotAnEvent"] = [{"hooks": [{"type": "command", "command": "x"}]}]
    assert isinstance(asyncio.run(cb("Write", {"file_path": path, "content": json.dumps(after)}, None)),
                      PermissionResultDeny)
    nan = json.dumps(SETTINGS).replace('"python3 guard.py"}', '"python3 guard.py", "timeout": NaN}')
    assert isinstance(asyncio.run(cb("Write", {"file_path": path, "content": nan}, None)), PermissionResultDeny)
    empty = asyncio.run(cb("Edit", {"file_path": path, "old_string": '"A": "1"', "new_string": ""}, None))
    assert isinstance(empty, PermissionResultDeny)
