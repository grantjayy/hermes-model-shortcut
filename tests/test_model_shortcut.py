# FORK-FILE model-shortcut
"""`!m <alias> <prompt>` through native plugin discovery, the real inbound hook, the native alias
switch pipeline, the real session store, native restart rehydration and the turn's real runtime
resolution. No network: the alias provider is a named custom endpoint resolved by real code; only
the default and channel (openrouter) providers are faked."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import ChannelOverride, GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource, SessionStore

PLUGIN = "hermes-model-shortcut"
CONFIG = {
    "plugins": {"enabled": [PLUGIN]},
    "model": {"default": "default-model", "provider": "custom", "base_url": "https://default.invalid/v1",
              "api_key": "k-default"},
    "custom_providers": [{"name": "pool", "base_url": "https://pool.invalid/v1", "api_key": "k-pool"}],
    "model_aliases": {
        "alpha": {"model": "alpha-model", "provider": "custom:pool", "reasoning_effort": "high"},
        "ownkey": {"model": "own-model", "provider": "custom", "base_url": "https://own.invalid/v1",
                   "api_key": "k-own"},
    },
}
ALPHA = ("alpha-model", "https://pool.invalid/v1", "k-pool", {"enabled": True, "effort": "high"})
AUTHORIZED, CHAT_ONLY = "1001", "1002"
CHANNEL = "chan-with-provider-override"


def _source(thread: str, user: str = AUTHORIZED, *, new_thread: bool = True) -> SessionSource:
    """A message in a Discord thread; ``new_thread`` = the message itself just created the thread."""
    return SessionSource(
        platform=Platform.DISCORD, chat_id=thread, thread_id=thread, parent_chat_id=CHANNEL,
        chat_type="thread", user_id=user, user_name="alice", auto_thread_created=new_thread,
    )


@pytest.fixture
def gateway(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from gateway.run import GatewayRunner
    from hermes_cli import config as config_mod
    from hermes_cli import plugins as plugins_mod
    import hermes_state

    root = Path(__file__).resolve().parent.parent
    home = tmp_path / "hermes"
    target = home / "plugins" / PLUGIN
    target.mkdir(parents=True)
    for name in ("__init__.py", "plugin.yaml", "requirements.txt", "README.md"):
        shutil.copyfile(root / name, target / name)
    (home / "config.yaml").write_text(json.dumps(CONFIG))  # JSON is valid YAML; PyYAML is gone
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", f"{AUTHORIZED},{CHAT_ONLY}")
    monkeypatch.setenv("SLACK_ALLOWED_USERS", AUTHORIZED)
    monkeypatch.setattr(config_mod, "_LOAD_CONFIG_CACHE", {})
    monkeypatch.setattr(config_mod, "_RAW_CONFIG_CACHE", {})
    monkeypatch.setattr(hermes_state, "SessionDB", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db")))
    plugins_mod._reset_plugin_managers_for_tests()
    plugins_mod.discover_plugins(force=True)

    def make_runner(store: SessionStore, extra: dict | None = None):
        runner = object.__new__(GatewayRunner)
        platform = PlatformConfig(enabled=True, extra=extra or {},
                                  channel_overrides={CHANNEL: ChannelOverride(provider="openrouter")})
        runner.config = GatewayConfig(platforms={Platform.DISCORD: platform})
        runner.session_store = store
        runner.pairing_store = SimpleNamespace(is_approved=lambda *a, **k: False)
        adapter = SimpleNamespace(send=AsyncMock())
        runner.adapters = {Platform.DISCORD: adapter}
        runner._delivery_adapter_for = lambda source: adapter
        runner._session_model_overrides = {}
        return runner, adapter

    def make_store() -> SessionStore:
        return SessionStore(sessions_dir=home / "sessions", config=GatewayConfig())

    yield SimpleNamespace(make_runner=make_runner, make_store=make_store, home=home)
    plugins_mod._reset_plugin_managers_for_tests()


def _runtime(provider: str, target_model: str | None = None, **kwargs: object) -> dict:
    """Real resolution for the alias's named custom provider; fakes for default/channel providers."""
    if provider.startswith("custom:"):
        return _REAL_RESOLVER(provider, target_model=target_model, **kwargs)
    return {"provider": provider, "api_key": f"k-{provider}", "base_url": f"https://{provider}.invalid/v1",
            "api_mode": "chat_completions"}


def _real_resolver():
    from gateway.run import _resolve_runtime_agent_kwargs_for_provider
    return _resolve_runtime_agent_kwargs_for_provider


_REAL_RESOLVER = _real_resolver()


async def _dispatch(runner, text: str, source: SessionSource):
    event = MessageEvent(text=text, message_id="m1", source=source)
    result = await runner._hm_pre_gateway_dispatch_hook(event, source)
    await asyncio.gather(*getattr(runner, "_background_tasks", ()))
    return result


def _effective(runner, source: SessionSource) -> tuple:
    """What the turn would run: the gateway's own session runtime + reasoning resolution."""
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", side_effect=_runtime), \
         patch("gateway.run._resolve_runtime_agent_kwargs", side_effect=lambda: _runtime("custom")):
        model, runtime = runner._resolve_session_agent_runtime(source=source, user_config=CONFIG)
    reasoning = runner._resolve_session_reasoning_config(source=source, model=model)
    return model, runtime.get("base_url"), runtime.get("api_key"), reasoning


def _untouched(runner, source: SessionSource) -> bool:
    return runner._peek_session_state(runner._session_key_for_source(source)) is None


def _open_turn_session(store: SessionStore, source: SessionSource):
    """What the gateway does when the turn starts: create the row, then fire on_session_start."""
    from hermes_cli.lifecycle import invoke_hook

    entry = store.get_or_create_session(source)
    invoke_hook("on_session_start", session_id=entry.session_id, model="x", platform="discord")
    return entry


@pytest.mark.asyncio
async def test_new_thread_runs_prompt_on_alias_route_and_survives_restart(gateway):
    store = gateway.make_store()
    runner, adapter = gateway.make_runner(store)
    thread, other = _source("t-new"), _source("t-other")

    rewritten = await _dispatch(runner, "!m alpha what's your name?", thread)

    assert rewritten is not None and rewritten.text == "what's your name?"
    adapter.send.assert_awaited_once_with(
        thread.chat_id, "Router: alpha-model:high (!m)", metadata=runner._thread_metadata_for_source(thread))
    # The whole route is the alias's own (model, endpoint, key): the channel's provider override
    # and the default route never mix in.
    assert _effective(runner, thread) == ALPHA
    assert _effective(runner, other)[0] != "alpha-model"

    _open_turn_session(store, thread)
    assert "k-pool" not in "".join(p.read_text() for p in (gateway.home / "sessions").glob("*.json"))

    # Restart, then a turn that never passes plugin hooks (auto-resume, busy follow-up): native
    # rehydration alone rebuilds the whole alias route, credential included, from one resolution.
    resumed, _ = gateway.make_runner(gateway.make_store())
    follow_up = _source("t-new", new_thread=False)
    assert _effective(resumed, follow_up)[:3] == ALPHA[:3]

    # Restart, then an ordinary message: the plugin passes it through untouched; the route is native.
    restarted, after_restart = gateway.make_runner(gateway.make_store())
    assert (await _dispatch(restarted, "and now?", follow_up)).text == "and now?"
    after_restart.send.assert_not_awaited()
    assert _effective(restarted, follow_up)[:3] == ALPHA[:3]


@pytest.mark.asyncio
async def test_failed_notice_does_not_change_the_turn(gateway, caplog):
    runner, adapter = gateway.make_runner(gateway.make_store())
    adapter.send.side_effect = OSError("offline")
    thread = _source("t-offline")
    assert (await _dispatch(runner, "!m alpha hi", thread)).text == "hi"
    assert _effective(runner, thread) == ALPHA
    adapter.send.assert_awaited_once()
    assert "could not send notice" in caplog.text


@pytest.mark.asyncio
async def test_restart_pairs_endpoint_and_credential_from_one_resolution(gateway):
    """A provider whose endpoint changes between !m and a restart (e.g. a pool entry went away)
    must get the new endpoint WITH the new credential, never the old endpoint with the new key."""
    store = gateway.make_store()
    runner, _ = gateway.make_runner(store)
    thread = _source("t-pool")
    await _dispatch(runner, "!m alpha hi", thread)
    entry = _open_turn_session(store, thread)
    assert "base_url" not in store.get_model_override(entry.session_key)

    moved = {"provider": "custom", "base_url": "https://pool-b.invalid/v1", "api_key": "k-pool-b",
             "api_mode": "chat_completions"}
    restarted, _ = gateway.make_runner(gateway.make_store())
    follow_up = _source("t-pool", new_thread=False)
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=moved):
        restarted._rehydrate_session_model_override(entry.session_key)
    assert _effective(restarted, follow_up)[:3] == ("alpha-model", "https://pool-b.invalid/v1", "k-pool-b")


async def _restarted_thread(gateway, thread_id: str, before_restart: tuple[str, ...] = ()):
    """`!m alpha` in a new thread, optional messages in that thread, then a gateway restart."""
    store = gateway.make_store()
    runner, _ = gateway.make_runner(store)
    await _dispatch(runner, "!m alpha hi", _source(thread_id))
    entry = _open_turn_session(store, _source(thread_id))
    follow_up = _source(thread_id, new_thread=False)
    for text in before_restart:
        await _dispatch(runner, text, follow_up)
    restarted, _ = gateway.make_runner(gateway.make_store())
    return restarted, follow_up, entry.session_key


@pytest.mark.asyncio
async def test_alias_effort_returns_on_next_message_after_restart(gateway):
    restarted, follow_up, _ = await _restarted_thread(gateway, "t-effort")
    assert _effective(restarted, follow_up)[3] is None  # a hook-less resumed turn: configured effort
    assert (await _dispatch(restarted, "next", follow_up)).text == "next"
    assert _effective(restarted, follow_up) == ALPHA


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/reasoning reset", "/reasoning low", "/reasoning", "/model sol6",
                                     "/reasoning@hermes reset", "/quick-reset", "/quick-low"])
async def test_native_command_in_the_thread_is_never_undone(gateway, command):
    """Typed after the restart: the native handler then sets (or clears) the effort itself. Covers the
    gateway's own normalization after this hook: ``@bot`` addressing and alias quick commands."""
    restarted, follow_up, key = await _restarted_thread(gateway, "t-takeover")
    restarted.config.quick_commands = {"quick-reset": {"type": "alias", "target": "/reasoning reset"},
                                       "quick-low": {"type": "alias", "target": "reasoning low"}}
    assert (await _dispatch(restarted, command, follow_up)).text == command
    native = {"enabled": True, "effort": "low"} if command.endswith("low") else None
    restarted._session_state(key).conversation.reasoning_override = native
    await _dispatch(restarted, "next", follow_up)
    assert _effective(restarted, follow_up)[3] == native


@pytest.mark.asyncio
async def test_choice_made_before_the_restart_is_not_replaced_by_the_alias_effort(gateway):
    restarted, follow_up, _ = await _restarted_thread(gateway, "t-before", ("/reasoning low",))
    await _dispatch(restarted, "next", follow_up)
    assert _effective(restarted, follow_up)[3] != {"enabled": True, "effort": "high"}


@pytest.mark.asyncio
async def test_live_effort_is_never_overwritten(gateway):
    restarted, follow_up, key = await _restarted_thread(gateway, "t-live")
    restarted._session_state(key).conversation.reasoning_override = {"enabled": True, "effort": "low"}
    await _dispatch(restarted, "next", follow_up)
    assert _effective(restarted, follow_up)[3] == {"enabled": True, "effort": "low"}


@pytest.mark.asyncio
async def test_native_model_switch_in_the_thread_wins_after_restart(gateway):
    store = gateway.make_store()
    runner, _ = gateway.make_runner(store)
    thread = _source("t-switched")
    await _dispatch(runner, "!m alpha hi", thread)
    entry = _open_turn_session(store, thread)
    store.set_model_override(entry.session_key, {"model": "picked-model", "provider": "custom",
                                                 "base_url": "https://default.invalid/v1"})
    restarted, _ = gateway.make_runner(gateway.make_store())
    follow_up = _source("t-switched", new_thread=False)
    await _dispatch(restarted, "and now?", follow_up)
    assert _effective(restarted, follow_up)[0] == "picked-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["existing-session", "not-a-new-thread"])
async def test_only_brand_new_threads_are_accepted(gateway, case):
    store = gateway.make_store()
    runner, adapter = gateway.make_runner(store)
    if case == "existing-session":
        thread = _source("t-existing")
        store.get_or_create_session(thread)  # any existing session, even one freshly reset by /new
    else:
        thread = _source("t-old-thread", new_thread=False)  # e.g. an old thread with no routing row

    assert await _dispatch(runner, "!m alpha switch please", thread) is None
    assert "only starts new threads" in adapter.send.await_args.args[1]
    assert _effective(runner, thread)[0] != "alpha-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("message_id,accepted", [("1790.1", True), ("1790.2", False)])
async def test_slack_top_level_message_starts_an_alias_thread(gateway, message_id, accepted):
    """Slack has no auto-thread flag: a top-level message is its own thread root (thread_id equals
    its own ts). A reply inside that thread carries the root ts and a different message ts."""
    runner, adapter = gateway.make_runner(gateway.make_store())
    thread = SessionSource(platform=Platform.SLACK, chat_id="C1", chat_type="group", user_id=AUTHORIZED,
                           user_name="alice", thread_id="1790.1", message_id=message_id)

    rewritten = await _dispatch(runner, "!m alpha hi", thread)

    if accepted:
        assert rewritten is not None and rewritten.text == "hi"
        adapter.send.assert_awaited_once_with(
            "C1", "Router: alpha-model:high (!m)", metadata=runner._thread_metadata_for_source(thread))
        assert _effective(runner, thread)[:3] == ALPHA[:3]
    else:
        assert rewritten is None
        assert "only starts new threads" in adapter.send.await_args.args[1]
        assert _untouched(runner, thread)


@pytest.mark.asyncio
@pytest.mark.parametrize("text,reply", [
    ("!m nope hello", "Unknown model alias `nope`"),
    ("!m alpha", "Usage: `!m <alias> <prompt>`"),
    ("!m alpha /new", "can't start with `/`"),
    ("!m ownkey hi", "has its own endpoint or key"),
])
async def test_bad_input_replies_and_runs_nothing(gateway, text, reply):
    runner, adapter = gateway.make_runner(gateway.make_store())
    thread = _source("t-bad")
    assert await _dispatch(runner, text, thread) is None
    assert reply in adapter.send.await_args.args[1]
    assert _untouched(runner, thread)


@pytest.mark.asyncio
async def test_model_command_gating_applies(gateway):
    extra = {"group_allow_admin_from": [AUTHORIZED], "group_user_allowed_commands": ["help"]}
    runner, adapter = gateway.make_runner(gateway.make_store(), extra)
    chat_only = _source("t-chat-only", user=CHAT_ONLY)  # may chat, may not run /model
    assert await _dispatch(runner, "!m alpha hi", chat_only) is None
    adapter.send.assert_awaited()
    assert _untouched(runner, chat_only)
    assert (await _dispatch(runner, "!m alpha hi", _source("t-admin"))).text == "hi"


@pytest.mark.asyncio
async def test_unauthorized_sender_and_plain_text_pass_through_untouched(gateway):
    runner, adapter = gateway.make_runner(gateway.make_store())
    stranger = _source("t-stranger", user="1")
    passed = await _dispatch(runner, "!m alpha hi", stranger)
    assert passed is not None and passed.text == "!m alpha hi"  # native auth rejects it later
    assert _untouched(runner, stranger)
    for text in ("hello", "!mx alpha hi", "/model alpha"):
        thread = _source("t-plain")
        passed = await _dispatch(runner, text, thread)
        assert passed is not None and passed.text == text
        assert _untouched(runner, thread)
    adapter.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_alias_is_recorded_only_on_its_own_session(gateway):
    from hermes_cli.lifecycle import invoke_hook

    store = gateway.make_store()
    runner, _ = gateway.make_runner(store)
    mine, other = _source("t-mine"), _source("t-unrelated", new_thread=False)
    await _dispatch(runner, "!m alpha hi", mine)
    other_entry = store.get_or_create_session(other)
    invoke_hook("on_session_start", session_id=other_entry.session_id, model="x", platform="discord")
    assert store.get_model_override(other_entry.session_key) is None
    assert "model_shortcut_alias" not in store.lookup_by_session_key(other_entry.session_key).metadata
    entry = _open_turn_session(store, mine)
    assert store.get_model_override(entry.session_key)["model"] == "alpha-model"
    assert store.lookup_by_session_key(entry.session_key).metadata["model_shortcut_alias"]["alias"] == "alpha"


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover", [False, True])
async def test_existing_thread_keeps_saved_effort_until_native_takeover(
    gateway, takeover: bool
) -> None:
    store = gateway.make_store()
    thread = _source("t-existing-install", new_thread=False)
    entry = store.get_or_create_session(thread)
    store.set_model_override(
        entry.session_key, {"model": "alpha-model", "provider": "custom:pool"}
    )
    store.set_session_metadata(
        entry.session_key,
        "grant_model_shortcut_alias",
        {
            "alias": "alpha",
            "model": "alpha-model",
            "provider": "custom:pool",
            "reasoning": {"enabled": True, "effort": "high"},
        },
    )

    if takeover:
        runner, _ = gateway.make_runner(gateway.make_store())
        reset = await _dispatch(runner, "/reasoning reset", thread)
        assert reset is not None and reset.text == "/reasoning reset"

    restarted, _ = gateway.make_runner(gateway.make_store())
    assert (await _dispatch(restarted, "next", thread)).text == "next"
    assert _effective(restarted, thread) == (*ALPHA[:3], None if takeover else ALPHA[3])
