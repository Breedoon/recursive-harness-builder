"""Fork children run on their SOURCE's model (Daniel 2026-10-15 session_source fix)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from obs_agent import fork_model as fm
from obs_agent.telegram import TelegramBot

from tests.test_telegram import _TEST_GAP, _state


def _jsonl(path: Path, model: str):
    rows = [
        {"type": "user", "message": {"content": "hi"}},
        {"type": "assistant", "message": {"model": model, "usage": {}}},
        {"type": "assistant", "message": {"model": "<synthetic>"}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_jsonl_model_skips_synthetic(tmp_path):
    assert fm.jsonl_model(_jsonl(tmp_path / "a.jsonl", "claude-opus-5-6")) == "claude-opus-5-6"
    assert fm.jsonl_model(tmp_path / "missing.jsonl") is None


def test_choose_rules():
    src = fm.SourceModel("claude-opus-5-6", "high", "route")
    assert fm.choose(None, src, source_label="s") == ("claude-opus-5-6", True)
    assert fm.choose("source", src, source_label="s") == ("claude-opus-5-6", True)
    assert fm.choose("claude-sonnet-5", src, source_label="s") == ("claude-sonnet-5", False)
    terra = fm.SourceModel("gpt-6.1-terra", "medium", "route")
    assert fm.choose("gpt-6.1-sol", terra, source_label="s") == ("gpt-6.1-sol", False)
    with pytest.raises(fm.ForkModelError, match="family claude.*family gpt"):
        fm.choose("gpt-6.1-sol", src, source_label="s")
    with pytest.raises(fm.ForkModelError):
        fm.choose("glm", fm.SourceModel("gpt-6.1-sol", None, "jsonl"), source_label="s")


def _bot(config):
    bot = TelegramBot(config, fragment_gap=_TEST_GAP, enable_background_poller=False)
    launcher = _state(bot, thread_id=10)
    launcher.session_manager.set_session_id("sid-glm")
    launcher.session_manager.model_override = "local-sparks-glm-5.3-flash-uncensored"
    launcher.last_bot = MagicMock()
    return bot, launcher


def test_source_model_from_live_route_then_jsonl(config, tmp_path):
    bot, launcher = _bot(config)
    owner = _state(bot, thread_id=20)
    owner.session_manager.set_session_id("sid-opus")
    owner.session_manager.model_override = "claude-opus-5-6[1m]"
    owner.session_manager.effort_override = "high"
    bot._route_by_session_id["sid-opus"] = owner.route
    got = bot._fork_source_model(state=launcher, source_session_id="sid-opus", source_jsonl_path=None, explicit=True)
    assert (got.model, got.effort, got.origin) == ("claude-opus-5-6[1m]", "high", "route")
    sol = _jsonl(tmp_path / "sol.jsonl", "gpt-6.1-sol")
    got = bot._fork_source_model(state=launcher, source_session_id="sid-sol", source_jsonl_path=sol, explicit=True)
    assert (got.model, got.origin) == ("gpt-6.1-sol", "jsonl")
    got = bot._fork_source_model(state=launcher, source_session_id="sid-glm", source_jsonl_path=None, explicit=False)
    assert got.origin == "launcher" and got.model.startswith("local-sparks-glm")
    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    with pytest.raises(fm.ForkModelError, match="cannot determine"):
        bot._fork_source_model(state=launcher, source_session_id="sid-x", source_jsonl_path=empty, explicit=True)


async def _launch(bot, launcher, src_path, **extra):
    descriptor = MagicMock(source_session_id="sid-src", source_jsonl_path=src_path)
    with patch("obs_agent.telegram.resolve_session_source", return_value=descriptor), patch.object(
        bot, "_await_persisted_session_uuid", AsyncMock(return_value="u1")
    ), patch.object(bot, "_await_jsonl_stability", AsyncMock(return_value="u1")), patch.object(
        bot, "_create_child_fork_topic", AsyncMock(side_effect=RuntimeError("stop-after-capture"))
    ) as create:
        with pytest.raises(RuntimeError, match="stop-after-capture"):
            await bot._launch_fork_task(
                route=launcher.route,
                args={"prompt": "reflect", "fork": True, "session_source": str(src_path), "allow_cold_wake": True, **extra},
            )
    return create.await_args.kwargs


async def test_glm_launcher_fork_of_opus_and_sol_runs_on_source_model(config, tmp_path):
    bot, launcher = _bot(config)
    kw = await _launch(bot, launcher, _jsonl(tmp_path / "opus.jsonl", "claude-opus-5-6"))
    assert kw["model"] == "claude-opus-5-6" and kw["effort"] == "auto" and kw["launcher_lineage"] is True
    kw = await _launch(bot, launcher, _jsonl(tmp_path / "sol.jsonl", "gpt-6.1-sol"))
    assert kw["model"] == "gpt-6.1-sol" and kw["launcher_lineage"] is True
    kw = await _launch(bot, launcher, _jsonl(tmp_path / "o2.jsonl", "claude-opus-5-6"), model="claude-sonnet-5", effort="low")
    assert kw["model"] == "claude-sonnet-5" and kw["effort"] == "low"


async def test_cross_family_fork_fails_loudly(config, tmp_path):
    bot, launcher = _bot(config)
    with patch("obs_agent.telegram.resolve_session_source",
               return_value=MagicMock(source_session_id="sid-src", source_jsonl_path=_jsonl(tmp_path / "o.jsonl", "claude-opus-5-6"))), \
         patch.object(bot, "_await_persisted_session_uuid", AsyncMock(return_value="u1")), \
         patch.object(bot, "_await_jsonl_stability", AsyncMock(return_value="u1")):
        with pytest.raises(fm.ForkModelError, match="cannot fork session sid-src"):
            await bot._launch_fork_task(
                route=launcher.route,
                args={"prompt": "x", "fork": True, "session_source": "s", "model": "glm", "allow_cold_wake": True},
            )


# obs-114 S1-01/S1-02: aliases are resolved before the family check and the same-model compare.
from obs_agent.cache_readiness import model_family  # noqa: E402
from obs_agent.config import MODEL_RESOLUTION, resolve_model  # noqa: E402

_SOURCES = {
    "claude": fm.SourceModel("claude-opus-5-6[1m]", "high", "route"),
    "gpt": fm.SourceModel("gpt-6.1-terra", "medium", "route"),
    "local": fm.SourceModel("local-sparks-glm-5.3-flash-uncensored", None, "jsonl"),
    "gemini": fm.SourceModel("gemini-4-hydrogen", None, "jsonl"),
}


def _alias_family(alias: str) -> str:
    target = resolve_model(alias)
    return model_family(target) or ("gemini" if "gemini" in target else "?")


def test_every_alias_has_a_known_family():
    assert {a: _alias_family(a) for a in MODEL_RESOLUTION if _alias_family(a) == "?"} == {}


@pytest.mark.parametrize("source_family", sorted(_SOURCES))
@pytest.mark.parametrize("alias", sorted(MODEL_RESOLUTION))
def test_every_alias_is_classified_after_resolution(alias, source_family):
    src = _SOURCES[source_family]
    for requested in (alias, alias.upper(), f"{alias}[200k]"):
        if _alias_family(alias) != source_family:
            with pytest.raises(fm.ForkModelError, match=f"family {source_family}.*family {_alias_family(alias)}"):
                fm.choose(requested, src, source_label="s")
            continue
        model, same = fm.choose(requested, src, source_label="s")
        resolved = resolve_model(requested)
        if same:
            assert model == src.model
        else:
            assert model == resolved


def test_alias_of_source_model_counts_as_same_and_keeps_source_suffix():
    src = _SOURCES["claude"]
    assert fm.choose("opus", src, source_label="s") == ("claude-opus-5-6[1m]", True)
    assert fm.choose("claude", src, source_label="s") == ("claude-opus-5-6[1m]", True)
    assert fm.choose("opus[1m]", src, source_label="s") == ("claude-opus-5-6[1m]", True)
    assert fm.choose("opus[200k]", src, source_label="s") == ("claude-opus-5-6[200k]", False)
    assert fm.choose("sonnet", src, source_label="s") == ("claude-sonnet-5-6", False)
    assert fm.choose("terra", _SOURCES["gpt"], source_label="s") == ("gpt-6.1-terra", True)
    assert fm.choose("glm", _SOURCES["local"], source_label="s") == ("local-sparks-glm-5.3-flash-uncensored", True)
    assert fm.choose("ds", _SOURCES["local"], source_label="s") == ("local-sparks-deepseek-v4.1-flash-1017", False)


def test_review_repro_sol_from_opus_is_refused():
    with pytest.raises(fm.ForkModelError, match=r"model sol \(gpt-6.2-sol\) \(family gpt\)"):
        fm.choose("sol", fm.SourceModel("claude-opus-5-6[1m]", "high", "route"), source_label="s")


async def test_alias_fork_on_own_head_inherits_effort(config, tmp_path):
    bot, launcher = _bot(config)
    kw = await _launch(bot, launcher, _jsonl(tmp_path / "opus.jsonl", "claude-opus-5-6"), model="opus")
    assert kw["model"] == "claude-opus-5-6" and kw["effort"] == "auto"
    with pytest.raises(fm.ForkModelError, match="family claude.*family gpt"):
        await _launch(bot, launcher, _jsonl(tmp_path / "o2.jsonl", "claude-opus-5-6"), model="sol")


def test_unclassifiable_model_fails_closed():
    claude = _SOURCES["claude"]
    for name in ("local", "some-new-model", "deepseek-v4.1-flash-1017"):
        with pytest.raises(fm.ForkModelError, match="family"):
            fm.choose(name, claude, source_label="s")
    odd = fm.SourceModel("mystery-model-1", None, "jsonl")
    assert fm.choose("mystery-model-1", odd, source_label="s") == ("mystery-model-1", True)
    assert fm.choose(None, odd, source_label="s") == ("mystery-model-1", True)
    with pytest.raises(fm.ForkModelError, match="family unknown"):
        fm.choose("sol", odd, source_label="s")
    with pytest.raises(fm.ForkModelError, match="family unknown"):
        fm.choose("opus", odd, source_label="s")


# Hand-written family of every alias: an independent oracle, not computed by the code under test.
# A new alias fails test_oracle_covers_every_alias until its family is written here.
_ORACLE = {
    "claude": ("claude", "claude-fable", "claude-haiku", "claude-opus", "claude-sonnet", "fable", "haiku",
               "mythos", "opus", "sonnet"),
    "gpt": ("astra", "chatgpt", "gpt", "gpt-mini", "gpt-pro", "gpt-sol", "luna", "openai", "sol", "terra"),
    "gemini": ("gemini", "gemini-4", "gemini-flash", "gemini-pro", "helium", "hydrogen"),
    "local": ("deepseek", "ds", "glm", "glm-5.3-flash", "glm-5.3-flash-uncensored", "glm-flash", "local-qwen",
              "qwen", "qwen-27b", "qwen-flash-next", "qwen-fn", "qwen3.8-27b", "qwen3.8-flash-next",
              "qwen3.8-flash-next-abliterated"),
}
_ORACLE_OF = {alias: family for family, aliases in _ORACLE.items() for alias in aliases}


def test_oracle_covers_every_alias():
    assert sorted(_ORACLE_OF) == sorted(MODEL_RESOLUTION)


@pytest.mark.parametrize("source_family", sorted(_SOURCES))
@pytest.mark.parametrize("alias", sorted(_ORACLE_OF))
def test_alias_against_independent_oracle(alias, source_family):
    src = _SOURCES[source_family]
    for requested in (alias, alias.upper(), f"{alias}[200k]", f"{alias.upper()}[1M]"):
        if _ORACLE_OF[alias] != source_family:
            with pytest.raises(fm.ForkModelError, match=f"family {source_family}"):
                fm.choose(requested, src, source_label="s")
        else:
            fm.choose(requested, src, source_label="s")
