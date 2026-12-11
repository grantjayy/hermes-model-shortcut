"""`!m <alias> <prompt>`: start a NEW gateway thread on a configured model alias.

Flow for a message that just created a new thread (a Discord auto-thread, or a Slack top-level
message that is its own thread root; no session yet):
1. Resolve the alias through Hermes's native model-switch pipeline (``hermes_cli.model_switch.
   switch_model``). Refuse unknown or unavailable aliases, and aliases that carry their own
   ``base_url``/``api_key``/``key_env``: native session persistence rebuilds a route from its
   provider label alone, which cannot recover an alias-specific endpoint or key. Use `/model`.
2. Put the complete route and the alias ``reasoning_effort`` on the session, rewrite the message to
   the bare prompt, and let it run as one ordinary user turn.
3. When the gateway creates the thread's row (``on_session_start``), persist ONLY model and provider
   with native ``set_model_override`` and record the alias in session metadata. No endpoint is
   persisted: native rehydration then takes the endpoint from the same resolution as the credential,
   so a provider whose pool entries carry different endpoints can never pair endpoint A with key B.

After a restart the model returns through native rehydration on every path (ordinary turns,
auto-resume, busy follow-ups). The alias effort is saved with the alias record and put back on the
thread's next ordinary message when this process holds no effort for it. `/reasoning` or `/model` in
the thread (typed, slash, picker-opening, `@bot`-addressed, or through an alias quick command) drops
the saved effort first, so a native choice,
including `/reasoning reset`, is never overwritten. A turn resumed without plugin hooks uses the
configured effort until the next ordinary message.

Gateway internals used by the shortcut and its background notice: ``_is_user_authorized_for_source``, ``_check_slash_access``,
``_normalize_source_for_session_key``, ``_session_key_for_source``, ``_session_state``,
``_delivery_adapter_for``, ``_thread_metadata_for_source``, ``_retain_background_task``,
``_hm_quick_commands``;
``hermes_cli.commands.resolve_command``.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
from typing import Any

logger = logging.getLogger(__name__)

USAGE = "Usage: `!m <alias> <prompt>`"
NEW_THREADS_ONLY = "`!m` only starts new threads. Use `/model {alias}` here, or send `!m` in a channel."
SLASH_PROMPT = "The `!m` prompt can't start with `/`."
OWN_ENDPOINT = "`{alias}` has its own endpoint or key, which `!m` doesn't support. Use `/model {alias}`."
ALIAS_KEY = "model_shortcut_alias"
# Existing threads use the earlier key. Keep reading it so upgrades preserve saved effort.
_EARLIER_ALIAS_KEY = "grant_model_shortcut_alias"

# session_key -> (store, alias, route, reasoning) until the gateway creates that thread's row.
_pending: dict[str, tuple[Any, str, dict, dict | None]] = {}
_TAKEOVER_COMMANDS = frozenset({"model", "reasoning"})
_pending_lock = threading.Lock()
_PENDING_MAX = 256
def parse(text: str) -> tuple[str, str] | None:
    """``(alias, prompt)`` for a `!m` message, ``("", "")`` for malformed `!m`, None otherwise."""
    stripped = (text or "").lstrip()
    if not stripped.startswith("!m") or (len(stripped) > 2 and not stripped[2].isspace()):
        return None
    parts = stripped.split(maxsplit=2)
    if len(parts) < 3:
        return "", ""
    return parts[1].strip().lower(), parts[2].strip()


def _alias_entry(config: dict, alias: str) -> dict | None:
    aliases = config.get("model_aliases") if isinstance(config, dict) else None
    entry = aliases.get(alias) if isinstance(aliases, dict) else None
    return entry if isinstance(entry, dict) and str(entry.get("model") or "").strip() else None


def resolve_route(alias: str) -> tuple[dict | None, dict | None, str]:
    """``(override, reasoning, error)`` through the native switch pipeline; override None on error."""
    from hermes_cli.config import get_compatible_custom_providers, load_config_readonly
    from hermes_cli.model_switch import switch_model
    from hermes_constants import parse_reasoning_effort

    config = load_config_readonly() or {}
    entry = _alias_entry(config, alias)
    if entry is None:
        return None, None, f"Unknown model alias `{alias}`. {USAGE}"
    if any(str(entry.get(k) or "").strip() for k in ("base_url", "api_key", "key_env")):
        return None, None, OWN_ENDPOINT.format(alias=alias)
    model_cfg = config.get("model") if isinstance(config.get("model"), dict) else {}
    result = switch_model(
        raw_input=alias, current_provider=str(model_cfg.get("provider") or ""),
        current_model=str(model_cfg.get("default") or ""),
        current_base_url=str(model_cfg.get("base_url") or ""),
        user_providers=config.get("providers"), custom_providers=get_compatible_custom_providers(config),
    )
    if not result.success or not result.api_key:
        return None, None, f"`{alias}` is unavailable: {result.error_message or 'no credential'}"
    override = {
        "model": result.new_model, "provider": result.target_provider, "api_key": result.api_key,
        "base_url": result.base_url, "api_mode": result.api_mode,
        "request_overrides": dict(result.request_overrides or {}),
        "capabilities": dict(result.runtime_capabilities or {}),
    }
    return override, parse_reasoning_effort(entry.get("reasoning_effort")), ""


def _opens_new_thread(source: Any) -> bool:
    """The message starts its own thread: a Discord auto-thread, or a message that is its own thread
    root (a Slack top-level channel message or a Slack DM top-level message)."""
    if getattr(source, "auto_thread_created", False):
        return True
    thread_id = getattr(source, "thread_id", None)
    return bool(thread_id) and thread_id == getattr(source, "message_id", None)


async def _reply(gateway: Any, source: Any, text: str) -> None:
    adapter = gateway._delivery_adapter_for(source)
    if adapter is not None:
        await adapter.send(source.chat_id, text, metadata=gateway._thread_metadata_for_source(source))


async def _notify(gateway: Any, source: Any, model: str, reasoning: dict | None) -> None:
    try:
        name = re.sub(r"-(\d+)-(\d+)$", r"-\1.\2", model.removeprefix("claude-"))
        effort = (reasoning or {}).get("effort")
        if reasoning and reasoning.get("enabled") is False:
            effort = "none"
        label = f"{name}:{effort}" if effort else name
        await _reply(gateway, source, f"Router: {label} (!m)")
    except Exception:
        logger.warning("model shortcut: could not send notice", exc_info=True)


async def _session_key(gateway: Any, source: Any) -> str:
    normalized = await asyncio.to_thread(gateway._normalize_source_for_session_key, source)
    return gateway._session_key_for_source(normalized)


def _slash_command(event: Any, gateway: Any) -> str | None:
    """Canonical command the gateway will dispatch: native parsing (``@bot`` stripped), then the same
    one-step alias quick-command expansion the gateway applies after this hook. "" = a non-builtin
    slash message, None = not a command."""
    from hermes_cli.commands import resolve_command
    command = event.get_command()
    if not command:
        return None
    cmd = resolve_command(command)
    if cmd is None:
        quick = gateway._hm_quick_commands().get(command)
        target = str(quick.get("target") or "").strip().lstrip("/") if isinstance(quick, dict) and quick.get("type") == "alias" else ""
        cmd = resolve_command(target.split()[0]) if target else None
    return cmd.name if cmd is not None else ""


async def _track_saved_effort(gateway: Any, session_store: Any, event: Any) -> None:
    """Drop the saved alias effort when the user takes over; otherwise restore it after a restart."""
    source = event.source
    if session_store is None or not getattr(source, "thread_id", None):
        return
    key = await _session_key(gateway, source)
    # No await below this line: the check and the write see the same state.
    metadata_key = ALIAS_KEY
    saved = session_store.get_session_metadata(key, metadata_key)
    if saved is None:
        metadata_key = _EARLIER_ALIAS_KEY
        saved = session_store.get_session_metadata(key, metadata_key)
    if not isinstance(saved, dict) or not isinstance(saved.get("reasoning"), dict):
        return
    command = _slash_command(event, gateway)
    if command in _TAKEOVER_COMMANDS:
        if not gateway._check_slash_access(source, command):
            session_store.set_session_metadata(
                key, metadata_key, {k: v for k, v in saved.items() if k != "reasoning"}
            )
        return
    if command is not None:
        return
    persisted = session_store.get_model_override(key) or {}
    if (persisted.get("model"), persisted.get("provider")) != (saved.get("model"), saved.get("provider")):
        return  # the thread's model changed underneath; the alias effort no longer applies
    conversation = gateway._session_state(key).conversation
    if conversation.reasoning_override is None:
        conversation.reasoning_override = dict(saved["reasoning"])
        logger.info("model shortcut: restored effort %s for %s", saved["reasoning"], key)


async def pre_gateway_dispatch(event: Any, gateway: Any, session_store: Any, **_: Any) -> dict | None:
    source = event.source
    if getattr(source, "is_bot", False) or not gateway._is_user_authorized_for_source(source):
        return None  # native authorization handles (and rejects) it
    parsed = parse(event.text or "")
    if parsed is None:
        try:
            await _track_saved_effort(gateway, session_store, event)
        except Exception:
            logger.warning("model shortcut: effort tracking failed", exc_info=True)
        return None

    denied = gateway._check_slash_access(source, "model")
    if denied:
        await _reply(gateway, source, denied)
        return {"action": "skip", "reason": "model-shortcut-denied"}
    alias, prompt = parsed
    if not alias:
        await _reply(gateway, source, USAGE)
        return {"action": "skip", "reason": "model-shortcut-usage"}
    if prompt.startswith("/"):
        await _reply(gateway, source, SLASH_PROMPT)
        return {"action": "skip", "reason": "model-shortcut-slash-prompt"}

    key = await _session_key(gateway, source)
    if not _opens_new_thread(source) or session_store.lookup_by_session_key(key) is not None:
        await _reply(gateway, source, NEW_THREADS_ONLY.format(alias=alias))
        return {"action": "skip", "reason": "model-shortcut-not-new-thread"}

    override, reasoning, error = await asyncio.to_thread(resolve_route, alias)
    if override is None:
        await _reply(gateway, source, error)
        return {"action": "skip", "reason": "model-shortcut-unresolved"}

    # A credential-bearing override takes the turn's override fast path: no channel-override or
    # default-provider fallback can mix into this route. The gateway creates the row itself (keeps
    # its new-session detection intact); on_session_start persists onto it.
    conversation = gateway._session_state(key).conversation
    conversation.model_override = dict(override)
    conversation.reasoning_override = dict(reasoning) if reasoning is not None else None
    with _pending_lock:
        if len(_pending) >= _PENDING_MAX:
            _pending.pop(next(iter(_pending)))
        _pending[key] = (session_store, alias, dict(override), dict(reasoning) if reasoning else None)
    logger.info("model shortcut: session=%s alias=%s model=%s provider=%s reasoning=%s",
                key, alias, override["model"], override["provider"], reasoning)
    gateway._retain_background_task(asyncio.create_task(_notify(gateway, source, override["model"], reasoning)))
    return {"action": "rewrite", "text": prompt}


def on_session_start(session_id: str = "", **_: Any) -> None:
    """Persist the selection on the new thread's row once the gateway has created it."""
    with _pending_lock:
        items = list(_pending.items())
    for key, (store, alias, override, reasoning) in items:
        entry = store.lookup_by_session_key(key)
        if entry is None or entry.session_id != session_id:
            continue
        try:
            store.set_model_override(key, {"model": override["model"], "provider": override["provider"]})
            record = {"alias": alias, "model": override["model"], "provider": override["provider"]}
            if reasoning is not None:
                record["reasoning"] = reasoning
            store.set_session_metadata(key, ALIAS_KEY, record)
        except Exception:
            logger.warning("model shortcut: could not persist alias %s for %s", alias, key, exc_info=True)
            continue
        with _pending_lock:
            if key in _pending and _pending[key][1] == alias:
                _pending.pop(key, None)


def register(ctx: Any) -> None:
    ctx.register_hook("pre_gateway_dispatch", pre_gateway_dispatch)
    ctx.register_hook("on_session_start", on_session_start)
