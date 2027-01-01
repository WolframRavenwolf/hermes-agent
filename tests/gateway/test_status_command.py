from persistence_assembly import open_persistence, profile_scope
"""Tests for gateway /status behavior and token persistence."""

import asyncio
from datetime import datetime
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.platforms.event import MessageEvent
from gateway.session import (
    AsyncSessionStore,
    SessionEntry,
    SessionSource,
    SessionStore,
    build_session_key,
)
from persistence.conversation.usage import BillingRoute, TokenCounts, UsageDelta
from terminal_backends.process_registry import ProcessSession, process_registry
from tests.fixtures.storage_seed import seed_session, seed_usage


def _make_source(platform: Platform = Platform.TELEGRAM) -> SessionSource:
    return SessionSource(
        platform=platform,
        user_id="u1",
        chat_id="c1",
        user_name="tester",
        chat_type="dm",
    )


def _make_event(text: str, *, platform: Platform = Platform.TELEGRAM) -> MessageEvent:
    return MessageEvent(
        text=text,
        source=_make_source(platform),
        message_id="m1",
    )


def _row(**fields):
    """A session record as the storage interface returns it; fields /status reads and the test omits are None."""
    columns = ("model", "billing_provider", "billing_base_url", "title", "input_tokens", "output_tokens",
               "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")
    return SimpleNamespace(**{**dict.fromkeys(columns), **fields})


def _route(model, billing_provider, billing_base_url=None):
    """A recent-route usage row as the storage interface returns it."""
    return SimpleNamespace(route=SimpleNamespace(model=model, billing_provider=billing_provider,
                                                 billing_base_url=billing_base_url, billing_mode=None),
                           api_call_count=0)


def _make_runner(session_entry: SessionEntry, *, platform: Platform = Platform.TELEGRAM):
    from gateway.run import GatewayRunner

    class _Runner(GatewayRunner):
        persistence: Any = None  # the storage interface handle the test gives the runner

    runner = object.__new__(_Runner)
    runner.config = GatewayConfig(
        platforms={platform: PlatformConfig(enabled=True, token="***")}
    )
    adapter = MagicMock()
    adapter.send = AsyncMock()
    runner.adapters = {platform: adapter}
    runner._voice_mode = {}
    runner.hooks = SimpleNamespace(emit=AsyncMock(), loaded_hooks=False)
    runner.session_store = MagicMock()
    runner.session_store.get_or_create_session.return_value = session_entry
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = True
    runner.session_store.append_to_transcript = MagicMock()
    runner.session_store.rewrite_transcript = MagicMock()
    runner.session_store.update_session = MagicMock()
    runner._running_agents = {}
    runner._pending_messages = {}
    runner._session_db = MagicMock()
    runner.persistence = MagicMock()
    runner.persistence.aio.sessions.get_title = AsyncMock(return_value=None)
    runner.persistence.aio.usage.recent_route = AsyncMock(return_value=None)
    # Default: no DB row → /status reports 0 tokens.  Tests that exercise
    # the populated path override this.
    runner.persistence.aio.sessions.get = AsyncMock(return_value=None)
    runner._reasoning_config = None
    runner._provider_routing = {}
    runner._fallback_model = None
    runner._agent_cache = {}
    runner._agent_cache_lock = MagicMock()
    runner._show_reasoning = False
    runner._is_user_authorized = lambda _source: True
    runner._set_session_env = lambda _context: None
    runner._should_send_voice_reply = lambda *_args, **_kwargs: False
    runner._send_voice_reply = AsyncMock()
    runner._emit_gateway_run_progress = AsyncMock()
    return runner


@pytest.mark.asyncio
async def test_status_command_reads_token_totals_from_session_db():
    """Regression test for #17158: /status must source token totals from the
    SQLite store (where run_agent.py persists them) and sum all component
    counts, not from SessionEntry (which the agent never writes)."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,  # SessionEntry never gets written to — always 0.
    )
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        input_tokens=1000,
        output_tokens=250,
        cache_read_tokens=500,
        cache_write_tokens=100,
        reasoning_tokens=50,
    )

    result = await runner._handle_message(_make_event("/status"))

    # 1000 + 250 + 500 + 100 + 50 = 1,900
    assert "**Lifetime tokens billed:** 1,900" in result


@pytest.mark.asyncio
async def test_status_command_includes_live_agent_model_and_context():
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,
    )
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        input_tokens=1000,
        output_tokens=250,
        cache_read_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        model="openai/gpt-test",
    )
    running_agent = SimpleNamespace(
        model="openai/gpt-test",
        provider="openai",
        context_compressor=_engine(12_345, 100_000),
        interrupt=MagicMock(),
    )
    runner._running_agents[build_session_key(_make_source())] = running_agent

    result = await runner._handle_message(_make_event("/status"))

    assert "**Model:** `openai/gpt-test` (openai)" in result
    assert "**Context:** 12,345 / 100,000 (12%)" in result
    assert "**Lifetime tokens billed:** 1,250" in result


@pytest.mark.asyncio
async def test_status_command_uses_most_recent_persisted_model_route(tmp_path):
    """Persisted status uses the latest coherent route, not the lifetime-dominant route."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.persistence = db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, "sess-1", "telegram", model="z-ai/glm-5.2")
        db.usage.queue_usage("sess-1", UsageDelta(
            tokens=TokenCounts(input_tokens=480),
            api_call_count=48,
            route=BillingRoute(model="z-ai/glm-5.2", billing_provider="nvidia",
                               billing_base_url="https://integrate.api.nvidia.com/v1/"),
        ))
        db.usage.queue_usage("sess-1", UsageDelta(
            tokens=TokenCounts(input_tokens=60),
            api_call_count=6,
            route=BillingRoute(model="upstage/solar-pro4:free", billing_provider="nous",
                               billing_base_url="https://inference-api.nousresearch.com/v1/"),
        ))
        db.usage.flush_usage()
        # Reproduce the inconsistent legacy summary observed in #87227.
        db.sessions.update_model("sess-1", "z-ai/glm-5.2")
        db.usage.set_billing_route(
            "sess-1",
            provider="nous",
            base_url="https://inference-api.nousresearch.com/v1/",
        )

        result = await runner._handle_message(_make_event("/status"))

        assert "**Model:** `upstage/solar-pro4:free` (nous)" in result
        assert "**Model:** `z-ai/glm-5.2` (nvidia)" not in result
    finally:
        db.close()


@pytest.mark.asyncio
async def test_status_command_prefers_rehydrated_session_model_override(tmp_path):
    """A committed /model switch is current before the selected model records usage."""
    source = _make_source()
    store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    session_entry = store.get_or_create_session(source)
    runner = _make_runner(session_entry)
    runner.session_store = store
    runner._async_session_store = AsyncSessionStore(store)
    runner.persistence = db = open_persistence(profile_scope(home=tmp_path))
    try:
        seed_session(db, session_entry.session_id, "telegram", model="model-a")
        db.usage.queue_usage(session_entry.session_id, UsageDelta(
            tokens=TokenCounts(input_tokens=480),
            api_call_count=48,
            route=BillingRoute(model="model-a", billing_provider="provider-a"),
        ))
        db.usage.flush_usage()
        result = SimpleNamespace(
            new_model="model-b",
            target_provider="provider-b",
            provider_label="Provider B",
            api_key="secret",
            base_url="https://b.example/v1",
            api_mode=None,
            request_overrides={},
            runtime_capabilities={},
            alias_endpoint_applied=False,
        )
        switch_ctx = SimpleNamespace(
            session_key=session_entry.session_key,
            current_model="model-a",
            persist_global=False,
            restore_snapshot=None,
        )
        await runner._record_model_switch(
            result, switch_ctx, source=source, one_turn=False, picker=False
        )
        # Simulate a restart: /status must lazily recover the durable override.
        runner._session_state(session_entry.session_key).conversation.model_override = None

        status = await runner._handle_message(_make_event("/status"))

        assert "**Model:** `model-b` (provider-b)" in status
        assert "**Model:** `model-a` (provider-a)" not in status
    finally:
        db.close()


def _runner_with_session_override(override: dict, *, last_prompt_tokens: int):
    """Runner whose session has a committed /model override but no resident agent (no compressor)."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    session_entry.last_prompt_tokens = last_prompt_tokens
    runner = _make_runner(session_entry)
    runner._session_state(session_entry.session_key).conversation.model_override = override
    return runner


@pytest.mark.asyncio
async def test_status_reads_policy_usage_under_the_source_profile_off_the_loop(monkeypatch, tmp_path):
    """A provider whose ``account_usage_policy()`` sets ``show_in_status`` is read inside the worker
    thread under the source's profile (its plugin + login), never on the event loop."""
    from threading import get_ident
    from hermes_constants import get_hermes_home

    runner = _runner_with_session_override(
        {"model": "pooled-test", "provider": "acme-pooled"}, last_prompt_tokens=0,
    )
    runner.config.multiplex_profiles = True
    runner._resolve_route_context = AsyncMock(return_value=None)
    runner._status_egress_lines = lambda source: []
    event = _make_event("/status")
    loop_thread = get_ident()

    def resolve(source):
        assert source is event.source and get_ident() != loop_thread
        return tmp_path

    def section(provider):
        assert get_ident() != loop_thread and get_hermes_home() == tmp_path
        return ["", f"{provider} pooled allowance"]

    runner._resolve_profile_home_for_source = resolve
    monkeypatch.setattr("hermes_cli.status_report.account_usage_status_lines", section)
    assert "acme-pooled pooled allowance" in await runner._handle_status_command(event)

    def broken(provider):
        raise RuntimeError("provider down")

    monkeypatch.setattr("hermes_cli.status_report.account_usage_status_lines", broken)
    assert "pooled allowance" not in await runner._handle_status_command(event)


@pytest.mark.asyncio
async def test_status_command_resolves_window_of_session_only_model_switch():
    """After a session-only /model switch with no turn yet, /status must show used / window for the
    switched-to route (looked up against THAT route's endpoint, and never the default route's
    ``model.context_length`` pin) instead of the occupancy-only line (#111436)."""
    override = {"model": "kimi-k3", "provider": "kimi-coding",
                "base_url": "https://api.kimi.com/coding", "api_key": "sk-override"}
    runner = _runner_with_session_override(override, last_prompt_tokens=79_455)
    config = {"model": {"default": "default-model", "provider": "openrouter", "context_length": 80_000}}

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs"
    ) as default_runtime, patch(
        "agent.model_metadata.get_model_context_length", return_value=1_048_576
    ) as lookup:
        result = await runner._handle_message(_make_event("/status"))

    assert "**Model:** `kimi-k3` (kimi-coding)" in result
    assert "**Context:** 79,455 / 1,048,576 (8%)" in result
    assert "80,000" not in result
    default_runtime.assert_not_called()
    kwargs = lookup.call_args.kwargs
    from agent.model_metadata_auth import probe_headers
    assert (kwargs["base_url"], kwargs["provider"]) == (override["base_url"], "kimi-coding")
    assert probe_headers(kwargs["api_key"], kwargs["base_url"]) == {"Authorization": "Bearer sk-override"}
    assert kwargs["config_context_length"] is None


@pytest.mark.asyncio
async def test_status_command_keeps_occupancy_only_for_unknown_model_window():
    """A model the resolver cannot size falls to DEFAULT_FALLBACK_CONTEXT; /status must not present
    that invented number as the window (a catalog-listed model of the same size still counts)."""
    from agent.context_default_record import mark_context_defaulted, records_context_defaults
    from agent.model_metadata import DEFAULT_FALLBACK_CONTEXT

    @records_context_defaults  # the resolver records that it defaulted; a catalog 256K below does not
    def _unsized(model, base_url="", **_kwargs):
        mark_context_defaulted()
        return DEFAULT_FALLBACK_CONTEXT

    runner = _runner_with_session_override(
        {"model": "proxy-mystery-model", "provider": "custom:proxy", "base_url": "http://127.0.0.1:1/v1"},
        last_prompt_tokens=4_321,
    )
    with patch("gateway.run._load_gateway_config", return_value={}), patch(
        "agent.model_metadata.get_model_context_length", _unsized
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Context:** ~4,321 tokens" in result
    assert f"{DEFAULT_FALLBACK_CONTEXT:,}" not in result

    runner = _runner_with_session_override(
        {"model": "grok-4", "provider": "xai", "base_url": ""}, last_prompt_tokens=4_321)
    with patch("gateway.run._load_gateway_config", return_value={}), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value={}
    ), patch(
        "agent.model_metadata.get_model_context_length", return_value=DEFAULT_FALLBACK_CONTEXT
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert f"**Context:** 4,321 / {DEFAULT_FALLBACK_CONTEXT:,} (2%)" in result


@pytest.mark.asyncio
async def test_status_command_default_route_keeps_runtime_endpoint_and_context_pin():
    """No /model switch and no resident agent (first /status after a restart): when the winning
    persisted route or session row carries no endpoint of its own, the window must
    be resolved against the default runtime route (custom base_url + key, ``model.context_length``
    pin intact) exactly as /context does, not against an empty endpoint that drops the pin."""
    config = {"model": {"default": "my-local-model", "provider": "custom",
                        "base_url": "http://127.0.0.1:1/v1", "context_length": 32_768}}
    runtime = {"model": "my-local-model", "provider": "custom",
               "base_url": "http://127.0.0.1:1/v1", "api_key": "local-key"}
    route = {"model": "my-local-model", "billing_provider": "custom"}
    for persisted_route, session_row in ((route, None), ({}, dict(route))):
        session_entry = SessionEntry(
            session_key=build_session_key(_make_source()),
            session_id="sess-1",
            created_at=datetime.now(),
            updated_at=datetime.now(),
            platform=Platform.TELEGRAM,
            chat_type="dm",
        )
        session_entry.last_prompt_tokens = 9_000
        runner = _make_runner(session_entry)
        runner.session_store.get_model_override.return_value = None
        runner._resolve_session_agent_runtime = MagicMock(side_effect=RuntimeError("unavailable"))
        runner.persistence.aio.sessions.get.return_value = _row(**session_row) if session_row else None
        runner.persistence.aio.usage.recent_route.return_value = _route(**persisted_route) if persisted_route else None

        with patch("gateway.run._load_gateway_config", return_value=config), patch(
            "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
        ) as default_runtime, patch(
            "agent.model_metadata.get_model_context_length",
            side_effect=lambda _model, **kw: kw["config_context_length"] or 8_192,
        ) as lookup:
            result = await runner._handle_message(_make_event("/status"))

        assert "**Model:** `my-local-model` (custom)" in result
        assert "**Context:** 9,000 / 32,768 (27%)" in result
        default_runtime.assert_called_once()
        kwargs = lookup.call_args.kwargs
        from agent.model_metadata_auth import probe_headers
        assert (kwargs["base_url"], kwargs["config_context_length"]) == (runtime["base_url"], 32_768)
        assert probe_headers(kwargs["api_key"], kwargs["base_url"]) == {"Authorization": "Bearer local-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", [False, True], ids=["profile", "channel"])
async def test_status_uses_next_turn_mirror_after_endpoint_change(channel):
    from gateway.config import ChannelOverride

    runner = _make_runner(_context_entry("sess-mirror", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override = MagicMock(return_value=None)
    old = ("shared-model", "openrouter", "https://old.example/v1")
    runner.persistence.aio.usage.recent_route.return_value = _route(*old)
    runner.persistence.aio.sessions.get.return_value = _row(
        model=old[0], billing_provider=old[1], billing_base_url=old[2])
    profile = {"provider": "openrouter", "base_url": "https://profile.example/v1", "api_key": "profile-key"}
    mirror = {"provider": "openrouter", "base_url": "https://channel.example/v1", "api_key": "channel-key"}
    config = {"model": {"default": old[0], "provider": profile["provider"],
                        "base_url": profile["base_url"], "context_length": 96_000}}
    if channel:
        runner.config.platforms[Platform.TELEGRAM].channel_overrides = {"c1": ChannelOverride(provider="openrouter")}
    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", side_effect=profile.copy
    ), patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=mirror.copy()), patch(
        "agent.model_metadata.get_model_context_length", side_effect=lambda _model, **kw: kw["config_context_length"] or 64_000
    ) as lookup:
        result = await runner._handle_status_command(_make_event("/status"))

    expected = mirror if channel else profile
    kwargs = lookup.call_args.kwargs
    from agent.model_metadata_auth import probe_headers
    assert kwargs["base_url"] == expected["base_url"]
    assert probe_headers(kwargs["api_key"], kwargs["base_url"]) == {"Authorization": "Bearer " + expected["api_key"]}
    assert kwargs["config_context_length"] == (None if channel else 96_000)
    assert ("9,000 / 64,000" if channel else "9,000 / 96,000") in result


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
@pytest.mark.parametrize("provider, endpoint, expected_key", [
    ("openai-codex", "https://ACCOUNT.example:443/v1/", "account-key"),
    ("openai-codex", "https://account.example/other", ""),
    ("openrouter", "https://account.example/v1", ""),
    ("", "https://account.example/v1", ""),
])
async def test_saved_route_requires_matching_provider_and_endpoint_for_key(command, provider, endpoint, expected_key):
    runner = _make_runner(_context_entry("sess-account", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override = MagicMock(return_value=None)
    # No next-turn route: both commands must honor the saved endpoint.
    runner._resolve_session_agent_runtime = MagicMock(side_effect=RuntimeError("unavailable"))
    runner.persistence.aio.sessions.get.return_value = _row(
        model="account-model", billing_provider=provider, billing_base_url=endpoint)
    runtime = {"provider": "openai-codex", "base_url": "https://account.example/v1", "api_key": "account-key"}
    config = {"model": {"default": "account-model", "provider": runtime["provider"]}}
    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        result = await runner._handle_message(_make_event(command))

    assert result and "9,000 / 96,000" in result
    kwargs = lookup.call_args.kwargs
    from agent.model_metadata_auth import probe_headers

    assert (kwargs["provider"], kwargs["base_url"]) == (provider or runtime["provider"], endpoint)
    with patch("agent.model_metadata_auth._resolve", return_value=("unrelated-key", {})):
        sent = probe_headers(kwargs["api_key"], endpoint)
    assert sent == ({"Authorization": f"Bearer {expected_key}"} if expected_key else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("route_source", ["recent_usage", "session_row", "context_row", "context_recent_usage"])
async def test_persisted_endpoint_uses_its_own_window_in_source_profile(tmp_path, monkeypatch, route_source):
    """A recorded endpoint keeps its own pin and never receives the runtime key for another host."""
    from agent.model_metadata import get_model_context_length
    from hermes_constants import get_hermes_home

    root = tmp_path / ".hermes"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(root))
    monkeypatch.setattr("gateway.run._hermes_home", root)
    endpoint_a, endpoint_b = "https://a.example/v1", "https://b.example/v1"
    runtime = {"provider": "custom:proxy", "base_url": endpoint_a, "api_key": "key-only-for-a"}
    monkeypatch.setattr("gateway.run._resolve_runtime_agent_kwargs", runtime.copy)
    lookup = MagicMock(wraps=get_model_context_length)
    monkeypatch.setattr("agent.model_metadata.get_model_context_length", lookup)

    # Switch back to the first profile with the same route recorded under its bare billing class.
    for i, (profile, capacity, provider) in enumerate((
        ("current", 65_536, "custom:proxy"), ("legacy", 98_304, "custom:proxy"), ("current", 65_536, "custom"),
    )):
        home = root / "profiles" / profile
        home.mkdir(parents=True, exist_ok=True)
        config: dict = {"model": {"default": "proxy-model", "provider": "custom:proxy",
                                  "base_url": endpoint_a, "context_length": 32_768}}
        if profile == "current":
            config["providers"] = {"proxy": {"api": endpoint_b, "context_length": capacity}}
        else:
            config["custom_providers"] = [{"name": "proxy", "base_url": endpoint_b, "context_length": capacity}]
        (home / "config.yaml").write_text(json.dumps(config), encoding="utf-8")
        event = _make_event("/context" if route_source.startswith("context_") else "/status")
        event.source.profile = profile
        sid = f"sess-{profile}-{i}"
        entry = _context_entry(sid, stored_prompt_tokens=9_000)
        entry.session_key = build_session_key(event.source)
        runner = _make_runner(entry)
        runner.config.multiplex_profiles = True
        runner.session_store.get_model_override.return_value = None
        if provider == "custom":  # No next turn to replace the bare billing route.
            runner._resolve_session_agent_runtime = MagicMock(side_effect=RuntimeError("unavailable"))
        db = open_persistence(profile_scope(home=home))
        monkeypatch.setattr(runner, "persistence", db)
        try:
            seed_session(db, sid, "telegram", model="proxy-model")
            if route_source.endswith("recent_usage"):
                seed_usage(db, sid, model="proxy-model", billing_provider=provider, billing_base_url=endpoint_b,
                           input_tokens=1_000, api_call_count=1)
                db.usage.set_billing_route(sid, provider=provider, base_url=endpoint_a)
                if route_source == "context_recent_usage" and profile == "legacy":
                    db.sessions.update_model(sid, "old-model")
                    db.usage.set_billing_route(sid, provider="old-provider", base_url=endpoint_a)
                assert db.usage.recent_route(sid).route.billing_base_url == endpoint_b
            else:
                db.usage.set_billing_route(sid, provider=provider, base_url=endpoint_b)
                assert db.usage.recent_route(sid) is None
                assert db.sessions.get(sid).billing_base_url == endpoint_b

            lookup.reset_mock()
            if route_source.startswith("context_"):
                result = await runner._handle_context_command(event)
                assert f"Window: {capacity:,} tokens (pinned)" in result
            else:
                result = await runner._handle_status_command(event)
                assert "**Model:** `proxy-model` (custom:proxy)" in result
            assert f"9,000 / {capacity:,} (" in result
            assert "32,768" not in result
            lookup.assert_called_once()
            assert lookup.call_args.args[0] == "proxy-model"
            kwargs = lookup.call_args.kwargs
            from agent.model_metadata_auth import probe_headers
            assert (kwargs["base_url"], kwargs["provider"]) == (endpoint_b, provider)
            assert probe_headers(kwargs["api_key"], endpoint_b) == {}
            assert kwargs["config_context_length"] == capacity
            assert get_hermes_home() == root
        finally:
            db.close()


@pytest.mark.asyncio
async def test_status_default_replacement_keeps_identity_but_uses_runtime_credentials():
    """The replacement URL names the custom entry, but it isn't a recorded endpoint for lookup."""
    runner = _make_runner(_context_entry("sess-replaced", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = None

    stale = {"model": "old-model", "billing_provider": "old-provider", "billing_base_url": "https://old.example/v1"}
    runner.persistence.aio.sessions.get.return_value = _row(**stale)
    runner.persistence.aio.usage.recent_route.return_value = _route(**stale)
    config = {"model": {"default": "my-local-model", "provider": "custom",
                        "base_url": _CUSTOM_RELAY, "context_length": 32_768}}
    runtime = {"provider": "custom", "base_url": _CUSTOM_RELAY, "api_key": "local-key"}
    runner._resolve_session_agent_runtime = MagicMock(return_value=("my-local-model", runtime))
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value=config
    ), patch("gateway.run._resolve_runtime_agent_kwargs", return_value=runtime), patch(
        "agent.model_metadata.get_model_context_length", side_effect=lambda _model, **kw: kw["config_context_length"]
    ) as lookup:
        result = await runner._handle_status_command(_make_event("/status"))
    assert "**Model:** `my-local-model` (custom:wolverine)" in result
    assert "**Context:** 9,000 / 32,768 (27%)" in result
    kwargs = lookup.call_args.kwargs
    from agent.model_metadata_auth import probe_headers
    assert (kwargs["base_url"], kwargs["config_context_length"]) == (runtime["base_url"], 32_768)
    assert probe_headers(kwargs["api_key"], kwargs["base_url"]) == {"Authorization": "Bearer local-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("capacity", [True, "65536", 65_536.5, -1, 0, None, 65_536])
async def test_status_only_accepts_positive_integer_capacity(capacity):
    runner = _runner_with_session_override(
        {"model": "proxy-model", "provider": "custom:proxy", "base_url": "https://b.example/v1"},
        last_prompt_tokens=4_321,
    )
    with patch("gateway.run._load_gateway_config", return_value={}), patch(
        "agent.model_metadata.get_model_context_length", return_value=capacity
    ):
        result = await runner._handle_status_command(_make_event("/status"))
    if capacity == 65_536:
        assert "4,321 / 65,536" in result
    else:
        assert "**Context:** ~4,321 tokens" in result
        assert "4,321 /" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["timeout", "cancellation"])
async def test_status_optional_metadata_wait_is_bounded_and_cancellable(monkeypatch, cancel):
    runner = _runner_with_session_override(
        {"model": "proxy-model", "provider": "custom:proxy", "base_url": "https://b.example/v1"},
        last_prompt_tokens=4_321,
    )
    runner.persistence.aio.sessions.get.return_value = _row(input_tokens=1_000, output_tokens=250)
    monkeypatch.setattr("gateway.run._load_gateway_config", dict)
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()

    def metadata_lookup(*_args, **_kwargs):
        loop.call_soon_threadsafe(started.set)
        try:
            release.wait(10)
            return 65_536
        finally:
            finished.set()

    monkeypatch.setattr("agent.model_metadata.get_model_context_length", metadata_lookup)
    # Observe the command's deadline without replacing the real worker or event loop timer.
    wait_for = AsyncMock(wraps=asyncio.wait_for)
    monkeypatch.setattr("gateway.slash_commands_status.asyncio", SimpleNamespace(
        to_thread=asyncio.to_thread, wait_for=wait_for,
    ))
    task = asyncio.create_task(runner._handle_status_command(_make_event("/status")))
    try:
        await asyncio.wait_for(started.wait(), timeout=6)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await asyncio.wait_for(task, timeout=6)
            wait_for.assert_awaited_once_with(ANY, timeout=3.0)
            assert "**Lifetime tokens billed:** 1,250" in result
            assert "**Context:** ~4,321 tokens" in result
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 6)


@pytest.mark.asyncio
async def test_agents_command_reports_active_agents_and_processes(monkeypatch):
    session_key = build_session_key(_make_source())
    session_entry = SessionEntry(
        session_key=session_key,
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
        total_tokens=0,
    )
    runner = _make_runner(session_entry)
    running_agent = SimpleNamespace(
        session_id="sess-running",
        model="openrouter/test-model",
        interrupt=MagicMock(),
        get_activity_summary=lambda: {"seconds_since_activity": 0},
    )
    runner._running_agents[session_key] = running_agent
    runner._session_state(session_key).turn.started_ts = time.time() - 8
    runner._background_tasks = set()

    process = ProcessSession(id="proc-1", command="sleep 30", session_key=session_key, started_at=time.time() - 17)
    monkeypatch.setattr(process_registry, "_running", {"proc-1": process})
    monkeypatch.setattr(process_registry, "_refresh_detached_session", lambda session: session)
    monkeypatch.setattr(process_registry, "_reconcile_local_exit", lambda session: None)

    result = await runner._handle_message(_make_event("/agents"))

    assert "**Active agents:** 1" in result
    assert "**Running background processes:** 1" in result
    assert "proc-1" in result
    running_agent.interrupt.assert_not_called()


@pytest.mark.asyncio
async def test_first_run_slack_home_channel_onboarding_uses_parent_command(monkeypatch):
    import gateway.run as gateway_run

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source(Platform.SLACK)),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.SLACK,
        chat_type="dm",
    )
    runner = _make_runner(session_entry, platform=Platform.SLACK)
    runner.session_store.load_transcript.return_value = []
    runner.session_store.has_any_sessions.return_value = False
    runner._run_agent = AsyncMock(
        return_value={
            "final_response": "ok",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "last_prompt_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "model": "openai/test-model",
        }
    )

    monkeypatch.delenv("SLACK_HOME_CHANNEL", raising=False)
    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100000,
    )

    result = await runner._handle_message(_make_event("hello", platform=Platform.SLACK))

    assert result == "ok"
    runner.adapters[Platform.SLACK].send.assert_awaited_once()
    onboarding = runner.adapters[Platform.SLACK].send.await_args.args[1]
    assert "/hermes sethome" in onboarding
    assert "Type /sethome" not in onboarding


@pytest.mark.asyncio
async def test_handle_message_stale_result_keeps_newer_generation_callback(monkeypatch):
    import gateway.run as gateway_run

    class _Adapter:
        def __init__(self):
            self._post_delivery_callbacks = {}

        async def send(self, *args, **kwargs):
            return None

        def pop_post_delivery_callback(self, session_key, *, generation=None):
            entry = self._post_delivery_callbacks.get(session_key)
            if entry is None:
                return None
            if isinstance(entry, tuple):
                entry_generation, callback = entry
                if generation is not None and entry_generation != generation:
                    return None
                self._post_delivery_callbacks.pop(session_key, None)
                return callback
            if generation is not None:
                return None
            return self._post_delivery_callbacks.pop(session_key, None)

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.session_store.load_transcript.return_value = [{"role": "user", "content": "earlier"}]
    session_key = session_entry.session_key
    adapter = _Adapter()
    runner.adapters[Platform.TELEGRAM] = adapter

    async def _stale_result(**kwargs):
        # Simulate a newer run claiming the callback slot before the stale run unwinds.
        runner._session_state(session_key).persistent.run_generation = 2
        adapter._post_delivery_callbacks[session_key] = (2, lambda: None)
        return {
            "final_response": "late reply",
            "messages": [],
            "tools": [],
            "history_offset": 0,
            "last_prompt_tokens": 80,
            "input_tokens": 120,
            "output_tokens": 45,
            "model": "openai/test-model",
        }

    runner._run_agent = AsyncMock(side_effect=_stale_result)

    monkeypatch.setattr(gateway_run, "_resolve_runtime_agent_kwargs", lambda: {"api_key": "***"})
    monkeypatch.setattr(
        "agent.model_metadata.get_model_context_length",
        lambda *_args, **_kwargs: 100000,
    )

    result = await runner._handle_message(_make_event("hello"))

    assert result is None
    assert session_key in adapter._post_delivery_callbacks
    assert adapter._post_delivery_callbacks[session_key][0] == 2


@pytest.mark.asyncio
async def test_profile_command_reports_source_stamped_profile(monkeypatch, tmp_path):
    """On a multiplexed gateway, /profile reports the profile SERVING the
    source (source.profile — URL prefix / per-credential adapter / room map),
    not the multiplexer's active profile, which is always the default and
    made /profile answer "default" in every persona chat."""
    hermes_home = tmp_path / ".hermes"
    profile_home = hermes_home / "profiles" / "milo"
    profile_home.mkdir(parents=True)
    (profile_home / "config.yaml").write_text("{}\n")  # identity marker: a bare dir is not a profile

    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-1",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))

    event = _make_event("/profile")
    event.source.profile = "milo"

    result = await runner._handle_profile_command(event)

    assert "**Profile:** `milo`" in result
    # The reply renders display_hermes_home() for the routed profile, which abbreviates a home
    # under $HOME to ``~/…``; compare against the same rendering rather than the raw path.
    from gateway.run import _profile_runtime_scope
    from hermes_constants import display_hermes_home

    with _profile_runtime_scope(profile_home):
        expected_home = display_hermes_home()
    assert f"**Home:** `{expected_home}`" in result


_CUSTOM_RELAY = "http://127.0.0.1:9/v1"
_CUSTOM_CONFIG = {"providers": {"wolverine": {"api": _CUSTOM_RELAY, "key_env": "WOLVERINE_KEY"}}}


def _custom_session_entry() -> SessionEntry:
    return SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-custom",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )


@pytest.mark.asyncio
async def test_status_names_the_named_custom_provider_a_live_agent_runs():
    """#179686: ``custom`` is the billing class every named entry reports; /status names the
    ``custom:<name>`` entry the live agent actually runs on, as /model does."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="wolverine-30b", provider="custom", requested_provider="custom:wolverine",
        base_url=_CUSTOM_RELAY, context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config",
        return_value={"model": {"default": "wolverine-30b", "provider": "custom:wolverine"}},
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `wolverine-30b` (custom:wolverine)" in result


@pytest.mark.asyncio
async def test_status_names_the_named_custom_entry_a_cold_row_records():
    """No resident agent and no resolvable next turn: the SessionDB row's billing endpoint names
    the entry its bare ``custom`` billing provider came from."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="wolverine-30b", billing_provider="custom", billing_base_url=_CUSTOM_RELAY,
    )
    runner._resolve_session_agent_runtime = MagicMock(side_effect=RuntimeError("unavailable"))
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `wolverine-30b` (custom:wolverine)" in result


@pytest.mark.asyncio
async def test_status_names_the_named_custom_entry_beyond_the_recorded_route():
    """A recorded route from an older default is replaced by the route the next turn resolves — and
    that route names its own entry, not the shared ``custom`` class."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="old-model", billing_provider="openrouter", billing_base_url="https://old.example/v1",
    )
    runner._session_model_override = MagicMock(return_value=None)
    runtime = {"provider": "custom", "requested_provider": "custom:wolverine", "base_url": _CUSTOM_RELAY}
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config",
        return_value={"model": {"default": "wolverine-30b", "provider": "custom", "base_url": _CUSTOM_RELAY}},
    ), patch("gateway.run._resolve_runtime_agent_kwargs", return_value=runtime):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `wolverine-30b` (custom:wolverine)" in result


@pytest.mark.asyncio
async def test_status_does_not_inherit_the_endpoint_of_an_entry_the_next_turn_left():
    """Two unnamed custom endpoints share the bare provider string: switching from the named entry to
    another bare ``custom`` endpoint must drop the recorded route, not relabel the old endpoint."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(
        model="wolverine-30b", billing_provider="custom", billing_base_url=_CUSTOM_RELAY,
    )
    other_relay = "http://127.0.0.1:9/other/v1"
    runner._session_model_override = MagicMock(return_value=None)
    runner._resolve_session_agent_runtime = MagicMock(return_value=(
        "wolverine-30b", {"provider": "custom", "base_url": other_relay}))
    with patch("hermes_cli.runtime_provider.load_config", return_value=_CUSTOM_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `wolverine-30b` (custom)" in result


@pytest.mark.asyncio
async def test_status_falls_back_to_the_bare_provider_when_config_is_unavailable():
    """``ConfigBackendUnavailable`` is a ``SystemExit``: it must not abort /status."""
    from hermes_cli.config_backend import ConfigBackendUnavailable
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="wolverine-30b", provider="custom", base_url=_CUSTOM_RELAY,
        context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider_custom.session_provider_identity",
               side_effect=ConfigBackendUnavailable("config backend down")), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `wolverine-30b` (custom)" in result


@pytest.mark.asyncio
async def test_status_names_a_secondary_profiles_own_custom_entry(tmp_path, monkeypatch):
    """A multiplexed secondary profile's ``custom:<name>`` comes from ITS config, not the default
    profile's entry on the same relay URL."""
    from gateway import run
    home = tmp_path / ".hermes"
    secondary = home / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({"providers": {"other": {"api": _CUSTOM_RELAY}}}))
    (secondary / "config.yaml").write_text(json.dumps({
        "model": {"default": "wolverine-30b", "provider": "custom", "base_url": _CUSTOM_RELAY},
        **_CUSTOM_CONFIG,
    }))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    runner._resolve_route_context = AsyncMock(return_value=None)
    runner._session_model_override = MagicMock(return_value=None)
    runner._profile_scope_for_source = lambda _source: run._profile_runtime_scope(secondary)
    runner._status_session_db_facts = AsyncMock(return_value=(None, {}, 0, {}))
    runtime = {"provider": "custom", "requested_provider": "custom:wolverine", "base_url": _CUSTOM_RELAY}
    event = _make_event("/status")
    event.source.profile = "secondary"
    with patch("gateway.run._resolve_runtime_agent_kwargs", return_value=runtime):
        result = await runner._handle_status_command(event)
    assert "**Model:** `wolverine-30b` (custom:wolverine)" in result


@pytest.mark.asyncio
async def test_status_route_lookup_uses_the_source_profiles_custom_entries(tmp_path, monkeypatch):
    """``_status_model_route_scoped`` names the entry from the SOURCE profile's config, while the
    route it returns keeps the raw ``custom`` the context-window lookup compares against config."""
    from gateway import run
    home = tmp_path / ".hermes"
    secondary = home / "profiles" / "secondary"
    secondary.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({"providers": {"other": {"api": _CUSTOM_RELAY}}}))
    (secondary / "config.yaml").write_text(json.dumps(_CUSTOM_CONFIG))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(run, "_hermes_home", home)
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner.config.multiplex_profiles = True
    runner._profile_scope_for_source = lambda _source: run._profile_runtime_scope(secondary)
    agent = SimpleNamespace(model="wolverine-30b", provider="custom", base_url=_CUSTOM_RELAY)
    model, provider, _used, _total, route = runner._status_model_route_scoped(
        _make_source(), agent, {}, {}, {}, session_entry, None)
    assert (model, provider) == ("wolverine-30b", "custom:wolverine")
    assert route["provider"] == "custom"


_SHARED_RELAY = "http://127.0.0.1:9/shared/v1"
_SHARED_CONFIG = {"providers": {
    "glm": {"api": _SHARED_RELAY, "default_model": "glm-5.3"},
    "deepseek": {"api": _SHARED_RELAY, "default_model": "deepseek-v4.1-flash"},
}}


@pytest.mark.asyncio
async def test_status_names_the_entry_serving_the_model_on_a_shared_relay_url():
    """Two named entries can share one relay URL: the model names the one that serves it."""
    session_entry = _custom_session_entry()
    runner = _make_runner(session_entry)
    runner._running_agents[session_entry.session_key] = SimpleNamespace(
        model="deepseek-v4.1-flash", provider="custom", base_url=_SHARED_RELAY,
        context_compressor=_engine(1_000, 32_768), interrupt=MagicMock(),
    )
    with patch("hermes_cli.runtime_provider.load_config", return_value=_SHARED_CONFIG), patch(
        "gateway.run._load_gateway_config", return_value={},
    ):
        result = await runner._handle_message(_make_event("/status"))
    assert "**Model:** `deepseek-v4.1-flash` (custom:deepseek)" in result


# ── /context command tests ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", ["custom", "custom:second"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_context_relay_uses_only_the_resolved_account(requested, recorded):
    from agent.model_metadata_auth import probe_headers

    url = "https://relay.example/v1"
    config = {"model": {"default": "model-b", "provider": requested, "base_url": url, "api_key": "second-key"},
              "providers": {name: {"base_url": url, "api_key": name + "-key", "extra_headers": {"X-Account": name}}
                            for name in ("first", "second")}}
    runner = _make_runner(_context_entry("sess-recorded", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = None
    runner.persistence.aio.usage.recent_route.return_value = _route("model-b", "custom", url if recorded else "")
    runtime = {"provider": "custom", "requested_provider": requested, "base_url": url, "api_key": "second-key"}
    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup, patch(
        "agent.model_metadata_auth._resolve", return_value=("first-key", {"X-Account": "first"})
    ):
        await runner._handle_message(_make_event("/context"))
        sent = probe_headers(lookup.call_args.kwargs["api_key"], url)
    assert sent == {"Authorization": "Bearer second-key", "X-Account": "second"}


@pytest.mark.asyncio
async def test_status_uses_configured_bare_custom_before_fallback():
    from hermes_cli.runtime_provider import frozen_runtime_config

    url = "https://primary.example/v1"
    config = {"model": {"default": "primary-model", "provider": "custom", "base_url": url, "api_key": "primary-key"},
              "fallback_providers": [{"provider": "custom:backup", "model": "backup-model"}],
              "providers": {"backup": {"base_url": "https://backup.example/v1", "api_key": "backup-key"}}}
    runner = _make_runner(_context_entry("sess-primary", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = None
    with frozen_runtime_config(config), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup:
        result = await runner._handle_message(_make_event("/status"))
    assert result and "primary-model" in result
    assert lookup.call_args.kwargs["base_url"] == url


def test_preview_with_codex_base_url_never_renews_a_login():
    from hermes_cli.runtime_provider import AuthError, resolve_runtime_provider, stored_logins_only

    with stored_logins_only(), patch("hermes_cli.runtime_provider.resolve_codex_runtime_credentials",
                                     return_value={"api_key": "renewed-key"}) as refresh:
        try:
            resolve_runtime_provider(requested="openai-codex", explicit_base_url="https://chatgpt.com/backend-api/codex")
        except AuthError:
            pass  # No usable stored account is also a valid preview outcome.
    refresh.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("pooled", [False, True])
async def test_context_named_opencode_uses_the_serving_endpoint(pooled):
    from contextlib import nullcontext

    from agent.model_metadata_auth import probe_headers
    from hermes_cli.runtime_provider import frozen_runtime_config

    url = "https://opencode.ai/zen/go"
    config = {"providers": {"opencode-go-bridge": {"base_url": url + "/v1", "api_key": "bridge-key"}}}
    runner = _make_runner(_context_entry("sess-bridge", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {
        "provider": "opencode-go-bridge", "model": "minimax-m2.7", "base_url": url + "/v1"}
    # The pooled runtime keeps /v1. The non-pooled runtime uses the model's messages endpoint.
    pool = nullcontext() if pooled else patch("hermes_cli.runtime_provider.stored_pool", return_value=None)
    with pool, frozen_runtime_config(config), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup:
        await runner._handle_message(_make_event("/context"))
    kwargs = lookup.call_args.kwargs
    assert kwargs["base_url"] == (url + "/v1" if pooled else url)
    assert probe_headers(kwargs["api_key"], kwargs["base_url"]) == {"Authorization": "Bearer bridge-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider, requested", [("custom", "custom:pool"), ("novita", "novita")])
async def test_context_resident_probe_keeps_selected_bearer(provider, requested):
    from agent.model_metadata_auth import probe_headers

    url = "https://relay.example/v1"
    config = {"providers": {"pool": {"api_key": "next-key", "base_url": url, "extra_headers": {"X-Route": "pool"}}}}
    runner = _make_runner(_context_entry("sess-current", stored_prompt_tokens=9_000))
    agent = _stub_agent(context_compressor=None, provider=provider, requested_provider=requested,
                        base_url=url, api_key="active-key")
    with patch.object(type(runner), "_resident_agent_for", return_value=agent), patch.object(
        type(runner), "_context_breakdown_block", return_value=[]
    ), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup, patch("agent.model_metadata_auth._resolve", return_value=("", {"Authorization": "Bearer sibling"})):
        await runner._handle_context_command(_make_event("/context"))
        sent = probe_headers(lookup.call_args.kwargs["api_key"], url)
    expected = {"Authorization": "Bearer active-key"}
    if provider == "custom":
        expected["X-Route"] = "pool"
    assert sent == expected


def test_preview_explicit_anthropic_url_does_not_refresh():
    from hermes_cli.runtime_provider import AuthError, resolve_runtime_provider, stored_logins_only

    with stored_logins_only(), patch("hermes_cli.runtime_provider._anthropic_token_or_raise",
                                     return_value="renewed-key") as refresh:
        try:
            resolve_runtime_provider(requested="anthropic", explicit_base_url="https://api.anthropic.com")
        except AuthError:
            pass
    refresh.assert_not_called()


@pytest.mark.asyncio
async def test_context_saved_vertex_pin_does_not_exchange_tokens():
    url = "https://region-aiplatform.googleapis.com/v1/projects/project"
    runner = _make_runner(_context_entry("sess-vertex", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {"model": "model-b", "provider": "vertex"}
    with patch("agent.vertex_adapter.get_vertex_config", return_value=("minted", url)) as mint, patch(
        "agent.vertex_adapter.get_vertex_base_url", return_value=url
    ), patch("agent.vertex_adapter.vertex_access_token") as token, patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup:
        await runner._handle_message(_make_event("/context"))
    mint.assert_not_called()
    token.assert_not_called()
    assert lookup.call_args.kwargs["base_url"] == url


@pytest.mark.asyncio
async def test_status_uses_openrouter_mirror_without_pool():
    from hermes_cli.runtime_provider import frozen_runtime_config

    url = "https://mirror.example/v1"
    config = {"model": {"default": "mirror-model", "provider": "openrouter", "base_url": url},
              "fallback_providers": [{"provider": "custom:backup", "model": "backup-model"}],
              "providers": {"backup": {"base_url": "https://backup.example/v1", "api_key": "backup-key"}}}
    runner = _make_runner(_context_entry("sess-mirror", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = None
    with frozen_runtime_config(config), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "hermes_cli.runtime_provider_backends._openrouter_env_key", return_value="mirror-key"
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        result = await runner._handle_message(_make_event("/status"))
    assert result and "mirror-model" in result
    assert lookup.call_args.kwargs["base_url"] == url


@pytest.mark.asyncio
async def test_context_resident_without_snapshot_keeps_its_endpoint():
    runner = _make_runner(_context_entry("sess-live", stored_prompt_tokens=9_000))
    agent = _stub_agent(context_compressor=None, provider="openrouter", base_url="https://live.example/v1",
                        api_key="live-key")
    with patch.object(type(runner), "_resident_agent_for", return_value=agent), patch.object(
        type(runner), "_context_breakdown_block", return_value=[]
    ), patch("gateway.run._resolve_runtime_agent_kwargs", return_value={"base_url": "https://profile.example/v1"}), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup:
        await runner._handle_context_command(_make_event("/context"))
    assert lookup.call_args.kwargs["base_url"] == agent.base_url


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
async def test_saved_custom_alias_uses_its_own_endpoint_credential(command):
    from agent.model_metadata_auth import probe_headers
    from hermes_cli.runtime_provider import frozen_runtime_config

    endpoint = "https://alias.example/v1"
    config = {"model": {"default": "profile", "provider": "custom", "base_url": "https://profile.example/v1",
                        "api_key": "profile-key"},
              "custom_providers": [{"name": "alias", "base_url": endpoint, "api_key": "alias-key"}]}
    runner = _make_runner(_context_entry("sess-alias", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {
        "model": "model-b", "provider": "custom", "base_url": endpoint}
    with frozen_runtime_config(config), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup, patch("agent.model_metadata_auth._resolve", return_value=("", {})):
        await runner._handle_message(_make_event(command))
        kwargs = lookup.call_args.kwargs
        assert kwargs["base_url"] == endpoint
        assert probe_headers(kwargs["api_key"], endpoint) == {"Authorization": "Bearer alias-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
@pytest.mark.parametrize("provider, saved, live", [
    ("llamacpp", "http://127.0.0.1:1234/v1", "http://127.0.0.1:4321/v1"),
    ("opencode-go", "https://opencode.ai/zen", "https://opencode.ai/zen/go/v1"),
])
async def test_restored_window_uses_turn_endpoint(command, provider, saved, live):
    from agent.model_metadata_auth import probe_headers

    runner = _make_runner(_context_entry("sess-port", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {"model": "model-b", "provider": provider, "base_url": saved}
    runtime = {"provider": "custom" if provider == "llamacpp" else provider, "requested_provider": provider,
               "base_url": live, "api_mode": "chat_completions", "api_key": "selected-key"}
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=runtime), patch(
        "gateway.run._load_gateway_config", return_value={}
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        await runner._handle_message(_make_event(command))
    kwargs = lookup.call_args.kwargs
    assert kwargs["base_url"] == live
    assert probe_headers(kwargs["api_key"], live) == {"Authorization": "Bearer selected-key"}


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
async def test_cold_commands_show_selected_bedrock_without_contacting_aws(command):
    from hermes_cli.runtime_provider import frozen_runtime_config

    config = {"model": {"default": "amazon.nova-pro-v1:0", "provider": "bedrock"},
              "bedrock": {"region": "eu-west-1"},
              "fallback_providers": [{"provider": "custom:backup", "model": "other"}],
              "providers": {"backup": {"base_url": "https://backup.example/v1", "api_key": "backup-key"}}}
    from agent.model_metadata import get_model_context_length

    runner = _make_runner(_context_entry("sess-bedrock", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = None
    with frozen_runtime_config(config), patch("gateway.run._load_gateway_config", return_value=config), patch(
        "agent.bedrock_adapter._boto3_chain_has_credentials"
    ) as aws, patch("agent.model_metadata.get_cached_context_length", return_value=None), patch(
        "agent.bedrock_adapter.probe_bedrock_context_length", return_value=None
    ) as converse, patch("agent.model_metadata.get_model_context_length", wraps=get_model_context_length) as lookup:
        result = await runner._handle_message(_make_event(command))
    aws.assert_not_called()
    converse.assert_not_called()
    assert "amazon.nova-pro-v1:0" in result
    assert lookup.call_args.kwargs["base_url"] == "https://bedrock-runtime.eu-west-1.amazonaws.com"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
async def test_saved_switch_without_url_uses_its_provider(command):
    runner = _make_runner(_context_entry("sess-no-url", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {"model": "model-b", "provider": "provider-b"}
    target = {"provider": "provider-b", "base_url": "https://b.example/v1", "api_key": "own-key"}
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=target), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value={"provider": "profile", "base_url": "https://a.example"}
    ) as default, patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        await runner._handle_message(_make_event(command))
    assert lookup.call_args.kwargs["base_url"] == target["base_url"]
    default.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
@pytest.mark.parametrize("same_route", [False, True])
async def test_pending_reset_reads_one_channel_account_without_rotation(command, same_route):
    from agent.model_metadata_auth import probe_headers
    from gateway.config import ChannelOverride
    from gateway.model_switch_mark import mark_switch
    from hermes_cli.runtime_provider import _STORED_LOGINS_ONLY

    entry = _context_entry("sess-read-only", stored_prompt_tokens=9_000)
    runner = _make_runner(entry)
    runner.config.platforms[Platform.TELEGRAM].channel_overrides = {
        "c1": ChannelOverride(provider="custom:selected", model="model-b")}
    store = runner.session_store
    store.get_model_override.return_value = None
    old = (_route("model-b", "custom", "https://relay.example/v1") if same_route
           else _route("model-a", "provider-a", "https://a.example/v1"))
    runner.persistence.aio.usage.recent_route.return_value = old
    store.lookup_by_session_key.return_value = entry
    store._persistence_for_session_id.return_value.usage.recent_route.return_value = old
    mark_switch(runner, entry.session_key, _make_source())
    store.get_session_metadata.return_value = store.set_session_metadata.call_args.args[2]
    url = "https://relay.example/v1"
    selected = {"base_url": url, "api_key": "channel-key", "extra_headers": {"X-Account": "selected"}}
    config = {"providers": {"sibling": {"base_url": url, "api_key": "sibling-key"}, "selected": selected}}
    read_modes = []

    def channel(provider, **kwargs):
        read_modes.append(_STORED_LOGINS_ONLY.get())
        return {"provider": "custom", "requested_provider": provider, "base_url": url, "api_key": "channel-key"}

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value={"provider": "profile"}
    ), patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", side_effect=channel), patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ) as lookup, patch("agent.model_metadata_auth._resolve", return_value=("sibling-key", {"X-Account": "sibling"})):
        await runner._handle_message(_make_event(command))
        sent = probe_headers(lookup.call_args.kwargs["api_key"], url)
    assert (read_modes, sent) == ([True], {"Authorization": "Bearer channel-key", "X-Account": "selected"})


def test_codex_catalog_requires_a_real_bearer():
    from agent.model_metadata import _codex_catalog_probe_allowed
    from agent.model_metadata_auth import ProbeAuth

    assert not _codex_catalog_probe_allowed(ProbeAuth("", {}), "https://proxy.example/v1")
    assert _codex_catalog_probe_allowed("proxy-key", "https://proxy.example/v1")


def test_stored_custom_pool_preview_does_not_bind_manual_login_on_disk():
    from agent.credential_pool import CredentialPool, PooledCredential
    from hermes_cli import runtime_provider as rp
    from hermes_cli import runtime_provider_custom as custom

    name, url = "custom:selected", "https://relay.example/v1"
    row = PooledCredential(name, "old", "old", "api_key", 0, "manual", "pool-key")
    pool = CredentialPool(name, [row])
    with patch.object(rp, "custom_provider_pool_key_candidates", return_value=[name]), patch.object(
        custom, "_owning_entry", return_value={"name": "selected", "base_url": url}
    ), patch.object(rp, "stored_pool", return_value=pool), patch(
        "agent.credential_pool._profile_owns_pool_provider", return_value=True
    ), patch.object(CredentialPool, "_persist") as persist, rp.stored_logins_only():
        picked = custom._custom_pool_pick(rp, url, "selected")
        assert picked and picked[2] == "pool-key"
    persist.assert_not_called()


def test_selected_codex_proxy_catalog_cap_is_account_scoped():
    from agent import model_metadata as mm
    from agent.model_metadata_auth import ProbeAuth

    url = "https://relay.example/v1"

    def catalog(endpoint, **kwargs):
        assert endpoint.startswith(url + "/")
        headers = kwargs["headers"]
        assert headers["Authorization"] == "Bearer " + "proxy-key"
        maximum = {"one": 600_000, "two": 700_000}[headers["X-Account"]]
        response = MagicMock(status_code=200)
        response.json.return_value = {"models": [{"slug": "gpt-6-sol", "context_window": 1_050_000,
                                                  "max_context_window": maximum}]}
        return response

    with patch.object(mm, "_codex_oauth_context_cache", {}), patch.object(mm, "_codex_oauth_max_context_cache", {}), patch(
        "agent.model_metadata.model_metadata_http.get", side_effect=catalog
    ) as get, patch.object(mm, "get_cached_context_length", return_value=None), patch.object(mm, "save_context_length"):
        for account, limit in (("one", 600_000), ("two", 700_000)):
            auth = ProbeAuth("proxy-key", {"X-Account": account})
            assert mm.get_model_context_length("gpt-6-sol-900k", base_url=url, api_key=auth, provider="custom:proxy",
                                               custom_providers=[{"name": "proxy", "base_url": url,
                                                                  "api_mode": "codex_responses"}]) == limit
        assert get.call_count == 2


def test_stored_custom_pool_preview_does_not_count_a_turn():
    from hermes_cli import runtime_provider as rp
    from hermes_cli import runtime_provider_custom as custom

    pool = MagicMock()
    with patch.object(rp, "custom_provider_pool_key_candidates", return_value=["custom:selected"]), patch.object(
        custom, "_owning_entry", return_value=None
    ), patch.object(custom, "entry_scoped_pool", return_value=pool), patch.object(
        rp, "stored_pool", return_value=pool
    ) as stored, patch.object(rp, "load_pool", return_value=pool) as live, patch.object(
        rp, "_pool_entry_api_key", return_value="pool-key"
    ), rp.stored_logins_only():
        assert custom._custom_pool_pick(rp, "https://relay.example/v1", "selected")
    pool.select.assert_not_called()
    pool.choose.assert_called_once()
    live.assert_not_called()
    stored.assert_called_once_with("custom:selected")


@pytest.mark.asyncio
async def test_context_after_answer_does_not_restore_turn_credentials():
    entry = _context_entry("sess-answered", stored_prompt_tokens=9_000)
    runner = _make_runner(entry)
    runner.session_store.get_model_override.return_value = {
        "model": "model-b", "provider": "openai-codex", "base_url": "https://account.example/v1",
    }
    runner.session_store.get_session_metadata.return_value = None
    runner.persistence.aio.usage.recent_route.return_value = _route(
        "model-b", "openai-codex", "https://account.example/v1")
    with patch("gateway.run_turn_prepare.resolve_override_runtime_kwargs") as select, patch(
        "agent.model_metadata.get_model_context_length", return_value=96_000
    ):
        result = await runner._handle_context_command(_make_event("/context"))
    assert "model-b" in result
    select.assert_not_called()
    assert runner._session_model_override(entry.session_key) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
@pytest.mark.parametrize("moved", [False, True])
async def test_restored_override_binds_probe_headers_to_selected_account(command, moved):
    from agent.model_metadata_auth import probe_headers

    url = "https://relay.example/old"
    selected = {"base_url": "https://relay.example/new" if moved else url,
                "api_key": "selected-key", "extra_headers": {"X-Account": "selected"}}
    sibling = {"base_url": url, "api_key": "sibling-key", "extra_headers": {"X-Account": "sibling"}}
    config = {"providers": {"sibling": sibling, "selected": selected}}
    runner = _make_runner(_context_entry("sess-relay", stored_prompt_tokens=9_000))
    runner.session_store.get_model_override.return_value = {
        "model": "model-b", "provider": "custom:selected", "base_url": url,
    }
    sent = []

    def lookup(model, **kwargs):
        sent.append((kwargs["base_url"], probe_headers(kwargs["api_key"], kwargs["base_url"])))
        return 96_000

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "hermes_cli.runtime_provider.load_config", return_value=config
    ), patch("agent.model_metadata_auth._resolve", return_value=("sibling-key", {"X-Account": "sibling"})), patch(
        "agent.model_metadata.get_model_context_length", side_effect=lookup
    ):
        result = await runner._handle_message(_make_event(command))
    assert "model-b" in result
    headers = {} if moved else {"Authorization": "Bearer selected-key", "X-Account": "selected"}
    assert sent == [(url, headers)]


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["session", "restored", "global", "answered"])
async def test_context_after_model_switch(selection):
    from gateway.model_switch_mark import mark_switch

    entry = _context_entry("sess-switched", stored_prompt_tokens=9_000)
    runner = _make_runner(entry)
    store = runner.session_store
    store.get_model_override.return_value = None
    old = _route("model-a", "provider-a", "https://a.example/v1")
    selected = {"model": "model-b", "provider": "provider-b", "base_url": "https://b.example/v1"}
    runner.persistence.aio.usage.recent_route.return_value = old
    runner.persistence.aio.sessions.get.return_value = _row(
        model="model-b", billing_provider="provider-b", billing_base_url=selected["base_url"])
    store.lookup_by_session_key.return_value = entry
    store._persistence_for_session_id.return_value.usage.recent_route.return_value = old
    mark_switch(runner, entry.session_key, _make_source())
    store.get_session_metadata.return_value = store.set_session_metadata.call_args.args[2]
    if selection == "session":
        runner._session_state(entry.session_key).conversation.model_override = selected
    elif selection == "restored":
        store.get_model_override.return_value = selected
    elif selection == "answered":
        # A fallback answered. The pin survives for the next turn, but usage is for the fallback.
        store.get_model_override.return_value = selected
        old.api_call_count += 1
    runner._resolve_session_agent_runtime = MagicMock(return_value=("model-b", selected))
    with patch("gateway.run_turn_prepare.resolve_override_runtime_kwargs", return_value=selected), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value=selected
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        result = await runner._handle_context_command(_make_event("/context"))

    if selection == "answered":
        runner._resolve_session_agent_runtime.assert_not_called()
    expected = "a" if selection == "answered" else "b"
    assert f"model-{expected}" in result
    assert lookup.call_args.args[0] == f"model-{expected}"
    assert lookup.call_args.kwargs["base_url"] == f"https://{expected}.example/v1"
    assert lookup.call_args.kwargs["provider"] == f"provider-{expected}"


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["/status", "/context"])
@pytest.mark.parametrize("path, requested, expected_key", [
    ("/a/", "custom:proxy", "route-key"),
    ("/b", "custom:proxy", ""),
    ("/a", "custom:other", ""),
])
async def test_restored_override_checks_endpoint_path(command, path, requested, expected_key):
    runner = _make_runner(_context_entry("sess-override", stored_prompt_tokens=9_000))
    override = {"model": "model-b", "provider": "custom:proxy", "base_url": "https://proxy.example/a"}
    runner.session_store.get_model_override = MagicMock(return_value=override)
    runtime = {"provider": "custom", "requested_provider": requested,
               "base_url": "https://proxy.example" + path, "api_key": "route-key"}
    with patch("gateway.run._resolve_runtime_agent_kwargs_for_provider", return_value=runtime), patch(
        "gateway.run._load_gateway_config", return_value={}
    ), patch("agent.model_metadata.get_model_context_length", return_value=96_000) as lookup:
        result = await runner._handle_message(_make_event(command))

    assert result and "model-b" in result
    assert lookup.call_args.kwargs["base_url"] == override["base_url"]
    from agent.model_metadata_auth import probe_headers
    with patch("agent.model_metadata_auth._resolve", return_value=("unrelated-key", {})):
        sent = probe_headers(lookup.call_args.kwargs["api_key"], override["base_url"])
    assert sent == ({"Authorization": f"Bearer {expected_key}"} if expected_key else {})


@pytest.mark.asyncio
async def test_context_command_keeps_configured_window_without_resident_agent():
    """The no-agent fallback must not replace a custom-provider context pin."""
    model = "unsloth/Qwen3.8-27B-GGUF:Q8_0"
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-context-pin",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    session_entry.last_prompt_tokens = 66_570
    runner = _make_runner(session_entry)
    runner.persistence.aio.sessions.get.return_value = _row(model=model)

    config = {
        "model": {
            "default": model,
            "provider": "custom-local-qwen",
            "context_length": 262_144,
        },
        "custom_providers": [
            {
                "name": "custom-local-qwen",
                "base_url": "http://127.0.0.1:8080/v1",
                "models": {},
            }
        ],
    }
    runtime = {
        "provider": "custom-local-qwen",
        "base_url": "http://127.0.0.1:8080/v1",
        "api_key": "",
    }

    with patch("gateway.run._load_gateway_config", return_value=config), patch(
        "gateway.run._resolve_runtime_agent_kwargs", return_value=runtime
    ), patch(
        "hermes_cli.config.get_compatible_custom_providers",
        return_value=config["custom_providers"],
    ), patch(
        "agent.model_metadata.get_model_context_length",
        side_effect=lambda *args, **kwargs: kwargs.get("config_context_length") or 131_072,
    ) as context_lookup:
        result = await runner._handle_context_command(_make_event("/context"))

    assert "Window: 262,144 tokens" in result
    assert "In use: 66,570 / 262,144 (25%)" in result
    assert "131,072" not in result
    assert context_lookup.call_count == 1
    assert context_lookup.call_args.kwargs["config_context_length"] == 262_144


def _engine(prompt_tokens: int, window: int, *, compressions: int = 0, savings: float = 0.0):
    """A real built-in engine with one provider reading: what /status, /usage and /context read through
    the typed ``ContextSnapshot``."""
    from agent.compaction.context_compressor import ContextCompressor
    engine = ContextCompressor(model="openai/gpt-test", config_context_length=window, quiet_mode=True)
    engine.update_from_response({"prompt_tokens": prompt_tokens, "completion_tokens": 0})
    engine.compression_count = compressions
    if savings:
        engine._last_compression_savings_pct = savings
    return engine


def _stub_agent(**overrides) -> SimpleNamespace:
    """Build a stub agent with the attributes _handle_context_command reads."""
    props = dict(
        model="openai/gpt-test",
        context_compressor=_engine(47_231, 200_000, compressions=2, savings=63.0),
        session_api_calls=47,
        session_input_tokens=410_000,
        session_output_tokens=38_000,
        session_reasoning_tokens=12_000,
        session_total_tokens=3_158_641,
        session_cache_read_tokens=2_900_000,
        session_cache_write_tokens=48_000,
    )
    props.update(overrides)
    return SimpleNamespace(**props)


@pytest.mark.asyncio
async def test_context_all_appends_expanded_listings():
    """/context all appends per-toolset and per-skill cost listings."""
    session_entry = SessionEntry(
        session_key=build_session_key(_make_source()),
        session_id="sess-6",
        created_at=datetime.now(),
        updated_at=datetime.now(),
        platform=Platform.TELEGRAM,
        chat_type="dm",
    )
    runner = _make_runner(session_entry)
    agent = _stub_agent()
    runner._running_agents[session_entry.session_key] = agent

    fake_payload = {
        "categories": [
            {"id": "skills", "label": "Skills", "tokens": 2_000},
        ],
        "context_max": 200_000,
        "context_percent": 24,
        "context_used": 47_231,
        "estimated_total": 2_000,
        "model": "openai/gpt-test",
    }
    fake_details = {
        "skills": [
            {"name": "hermes-agent", "index_tokens": 30, "skill_md_tokens": 2_500},
        ],
        "toolsets": [
            {"toolset": "terminal", "tool_count": 4, "schema_tokens": 5_100},
        ],
    }
    from unittest.mock import patch as _patch
    with _patch(
        "agent.compaction.ui.display.compute_session_context_breakdown",
        return_value=fake_payload,
    ), _patch(
        "agent.compaction.ui.display.compute_context_details",
        return_value=fake_details,
    ):
        result = await runner._handle_context_command(_make_event("/context all"))

    assert "Toolsets by schema cost" in result
    assert "terminal" in result and "5,100 tokens" in result
    assert "Skills by cost" in result
    assert "hermes-agent" in result
    # Expanded view drops the hint
    assert "Use /context all" not in result


def _context_entry(session_id: str, *, stored_prompt_tokens: int = 0) -> SessionEntry:
    entry = SessionEntry(session_key=build_session_key(_make_source()), session_id=session_id,
                         created_at=datetime.now(), updated_at=datetime.now(), platform=Platform.TELEGRAM,
                         chat_type="dm")
    entry.last_prompt_tokens = stored_prompt_tokens
    return entry


@pytest.mark.asyncio
async def test_context_full_view_reads_every_compaction_figure_off_the_snapshot():
    """The full view's trigger, its percent, the headroom to it, the count and the last savings are the
    engine's ``ContextSnapshot`` (the route plan the runtime compacts by), not raw ledger fields."""
    from agent.compaction.ui.display import context_snapshot
    runner = _make_runner(_context_entry("sess-snap"))
    agent = _stub_agent()
    snapshot = context_snapshot(agent)
    assert snapshot is not None and snapshot.threshold_tokens > snapshot.used_tokens == 47_231
    with patch.object(type(runner), "_resident_agent_for", lambda self, key: agent, create=True), \
            patch.object(type(runner), "_context_breakdown_block", lambda self, *a: [], create=True):
        result = await runner._handle_context_command(_make_event("/context"))

    assert f"In use: 47,231 / 200,000 ({snapshot.percent}%)" in result
    assert (f"Auto-compresses at: {snapshot.threshold_tokens:,} ({snapshot.threshold_percent * 100:.0f}%) "
            f"— {snapshot.headroom_tokens:,} to go") in result
    assert "Compressions this session: 2" in result
    assert "Last compression freed: 63% of context" in result


@pytest.mark.asyncio
async def test_surfaces_show_no_pre_compaction_figure_while_awaiting_the_first_reading():
    """Right after a compaction the engine's last reading priced the old prompt, and so did the figure the
    SessionStore kept. /status, /usage and /context must not show either as the current occupancy."""
    from gateway.slash_commands_status import _usage_agent_stats_lines
    stale = 181_234
    agent = _stub_agent(provider="openai", interrupt=MagicMock(), get_rate_limit_state=lambda: None)
    agent.context_compressor.update_from_response({"prompt_tokens": stale, "completion_tokens": 0})
    agent.context_compressor.awaiting_real_usage_after_compression = True  # what a committed compaction leaves
    runner = _make_runner(_context_entry("sess-await", stored_prompt_tokens=stale))
    runner._running_agents[build_session_key(_make_source())] = agent

    status = await runner._handle_message(_make_event("/status"))
    usage = "\n".join(_usage_agent_stats_lines(agent, include_rate_limits=False))
    with patch.object(type(runner), "_resident_agent_for", lambda self, key: agent, create=True), \
            patch.object(type(runner), "_context_breakdown_block", lambda self, *a: [], create=True):
        context = await runner._handle_context_command(_make_event("/context"))

    for text in (status, usage, context):
        assert f"{stale:,}" not in text
    assert "**Context:** 0 / 200,000 (0%)" in status
    assert "Context:" not in usage and "Compressions: 2" in usage
    assert "In use:" not in context
    # The live agent's details survive the compaction; only the gauge and the trigger headroom wait.
    assert "Compressions this session: 2" in context and "200,000" in context
    assert "Auto-compresses at" not in context and "Estimated context" not in context

    # The first real reading after the compaction is shown again everywhere.
    agent.context_compressor.update_from_response({"prompt_tokens": 61_000, "completion_tokens": 0})
    status = await runner._handle_message(_make_event("/status"))
    assert "**Context:** 61,000 / 200,000 (30%)" in status
    assert any("61,000 / 200,000 (30%)" in line for line in _usage_agent_stats_lines(agent, include_rate_limits=False))
