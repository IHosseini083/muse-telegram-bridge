"""Phase 3A-1 regression tests: group allowances, private-chat fences, and config pinning."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import (
    BridgeConfig,
    validate_api_host,
    validate_update_repo,
)
from telegram_bridge.domain.commands import PRIVATE_ONLY_COMMANDS
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.errors import SecurityError
from telegram_bridge.state.store import STATE_SCHEMA_VERSION, StateStore
from telegram_bridge.transport.client import TelegramClient
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    BridgeEnv,
)


class _DummyCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "123456:FAKE_SURROGATE_VALUE"

    def read_json_response(self, _response: Any) -> dict[str, Any]:
        return {"ok": True}


def test_group_allowance_expiry_refresh_reaction_and_legacy_lists(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    group_id = -100777
    base_ts = 1_700_000_000.0

    # Legacy plain JSON list fails closed WITHOUT quarantine.
    store.ensure_dir()
    store.paths.allowed_chats.write_text(json.dumps([str(group_id)]), encoding="utf-8")
    assert store.is_chat_allowed(group_id, now=base_ts) is False
    assert store.list_quarantined_files() == []

    # Legacy schema-wrapped JSON list also fails closed WITHOUT quarantine.
    store.paths.allowed_chats.write_text(
        json.dumps({"_schema": STATE_SCHEMA_VERSION, "data": [str(group_id)]}),
        encoding="utf-8",
    )
    assert store.is_chat_allowed(group_id, now=base_ts) is False
    assert store.list_quarantined_files() == []

    # Migrates cleanly to dict on allow_chat() and expires after TTL.
    store.allow_chat(group_id, message_id=10, title="Team", ttl_s=600.0, now=base_ts)
    assert store.is_chat_allowed(group_id, now=base_ts + 599.0) is True
    assert store.is_chat_allowed(group_id, now=base_ts + 601.0) is False
    assert store.is_group_reply_allowed(group_id, 10, now=base_ts + 100.0) is True
    assert store.is_group_reply_allowed(group_id, 99, now=base_ts + 100.0) is False

    # Fresh invocation refreshes group expiry and preserves message 10 only for its own TTL.
    store.allow_chat(group_id, message_id=20, ttl_s=600.0, now=base_ts + 300.0)
    assert store.is_chat_allowed(group_id, now=base_ts + 800.0) is True
    assert store.is_group_reply_allowed(group_id, 10, now=base_ts + 500.0) is True
    assert store.is_group_reply_allowed(group_id, 10, now=base_ts + 800.0) is False
    assert store.is_group_reply_allowed(group_id, 20, now=base_ts + 800.0) is True

    # Reactions never refresh expiry (controlled clock so allowance is live during dispatch).
    monkeypatch.setattr("telegram_bridge.state.store.time.time", lambda: base_ts + 800.0)
    before_exp = store.list_allowed_groups(now=base_ts + 800.0)[str(group_id)]["expires_at"]
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 99,
            "message_reaction": {
                "user": {"id": bridge_env.config.owner_id},
                "chat": {"id": group_id, "type": "supergroup"},
                "message_id": 20,
                "new_reaction": [{"type": "emoji", "emoji": "👍"}],
            },
        }
    )
    assert len(bridge_env.store.read_jsonl(bridge_env.store.paths.history)) == 1
    after_exp = store.list_allowed_groups(now=base_ts + 800.0)[str(group_id)]["expires_at"]
    assert after_exp == before_exp

    # Explicit revoke clears immediately.
    assert store.revoke_chat(group_id) is True
    assert store.is_chat_allowed(group_id, now=base_ts + 800.0) is False


def test_transport_group_reply_binding_and_panel_groups_ui(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    group_a = -100555
    group_b = -100666
    store.allow_chat(group_a, message_id=42, title="Alpha")
    store.allow_chat(group_b, message_id=77, title="Beta")

    client = TelegramClient(bridge_env.config, store, credentials=_DummyCreds())
    monkeypatch.setattr(client, "_execute_json_request", lambda *_a, **_k: {"ok": True})

    # Bound group reply passes across sendMessage, upload_file, upload_album.
    assert (
        client.call(
            "sendMessage",
            {"chat_id": group_a, "text": "ok", "reply_parameters": {"message_id": 42}},
        )["ok"]
        is True
    )
    doc = tmp_path / "note.txt"
    doc.write_text("hello", encoding="utf-8")
    assert (
        client.upload_file("sendDocument", group_a, "document", doc, {"reply_to_message_id": 42})[
            "ok"
        ]
        is True
    )
    assert (
        client.upload_album(
            group_a,
            [{"type": "document", "media": "attach://f0"}],
            [doc],
            {"reply_parameters": {"message_id": 42}},
        )["ok"]
        is True
    )

    # Unbound group sends (missing or mismatched reply_to) are blocked before HTTP.
    for method, payload in [
        ("sendMessage", {"chat_id": group_a, "text": "no reply"}),
        (
            "sendMessage",
            {"chat_id": group_a, "text": "wrong mid", "reply_parameters": {"message_id": 999}},
        ),
    ]:
        res = client.call(method, payload)
        assert res["ok"] is False
        assert "active owner invocation" in res["description"]
    assert client.upload_file("sendDocument", group_a, "document", doc)["ok"] is False
    assert (
        client.upload_album(group_a, [{"type": "document", "media": "attach://f0"}], [doc])["ok"]
        is False
    )

    # /panel shows groups button, listing active groups, revoking one, and revoking all.
    owner = bridge_env.config.owner_id
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "text": "/panel",
            },
        }
    )
    panel_kb = bridge_env.transport.calls[-1][1]["reply_markup"]["inline_keyboard"]
    assert any(b.get("callback_data") == "panel:groups" for row in panel_kb for b in row)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 2,
            "callback_query": {
                "id": "cb-grp",
                "from": {"id": owner},
                "data": "panel:groups",
                "message": {"message_id": 10, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    listed = bridge_env.transport.calls[-1][1]["text"]
    assert "Alpha" in listed and "Beta" in listed

    bridge_env.daemon.router.dispatch(
        {
            "update_id": 3,
            "callback_query": {
                "id": "cb-rev1",
                "from": {"id": owner},
                "data": f"grp:rev:{group_a}",
                "message": {"message_id": 10, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert store.is_chat_allowed(group_a) is False
    assert store.is_chat_allowed(group_b) is True

    bridge_env.daemon.router.dispatch(
        {
            "update_id": 4,
            "callback_query": {
                "id": "cb-revall",
                "from": {"id": owner},
                "data": "grp:rev_all",
                "message": {"message_id": 10, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert store.list_allowed_groups() == {}


@pytest.mark.parametrize("cmd", sorted(PRIVATE_ONLY_COMMANDS))
def test_private_only_commands_blocked_in_group(bridge_env: BridgeEnv, cmd: str) -> None:
    owner = bridge_env.config.owner_id
    bot = bridge_env.config.bot_username
    group_id = -100777
    bridge_env.daemon.language.set_mode("en")
    bridge_env.transport.clear()
    cmd_text = f"{cmd}@{bot}"
    out = bridge_env.daemon.router.dispatch(
        {
            "update_id": 10,
            "message": {
                "message_id": 50,
                "from": {"id": owner},
                "chat": {"id": group_id, "type": "supergroup", "title": "Team"},
                "text": cmd_text,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(cmd_text)}],
            },
        }
    )
    assert out == []
    sent = [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sent) == 1
    assert "private chat" in sent[0].lower()


@pytest.mark.parametrize(
    "data",
    [
        "panel:main",
        "set:auto_update",
        "hb:on",
        "upd:apply:v1.6.0",
        "diag:bundle",
        "appr:once:abc",
        "grant:revoke_all",
        "grp:rev_all",
        "file:0",
        "svd:0",
        "sv:0",
        "prd:0",
        "pr:0",
        "rem:done:1",
        "undo:1",
        "lang:en",
        "verb:quiet",
        "cred_done:gh",
        "save:0",
        "priv:ask:history",
        "cmd:settings",
        "cmd:status",
        "bkp:run:vital",
        "bkp:sch:view",
        "bkp:list:0",
        "bkp:rst_ok:abc",
    ],
)
def test_private_only_callbacks_blocked_in_group(bridge_env: BridgeEnv, data: str) -> None:
    owner = bridge_env.config.owner_id
    group_id = -100777
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"auto_update": False})
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(
        {
            "update_id": 11,
            "callback_query": {
                "id": "cb-priv",
                "from": {"id": owner},
                "data": data,
                "message": {
                    "message_id": 51,
                    "chat": {"id": group_id, "type": "supergroup"},
                },
            },
        }
    )
    assert out == []
    assert len(bridge_env.transport.calls) == 1
    method, payload = bridge_env.transport.calls[0]
    assert method == "answerCallbackQuery"
    assert payload.get("show_alert") is True
    assert bridge_env.store.get_settings()["auto_update"] is False


def test_cli_approve_and_secure_link_fenced_to_private_owner(bridge_env: BridgeEnv) -> None:
    parser = build_arg_parser(bridge_env.config.owner_id)
    group_id = "-100777"
    bridge_env.store.allow_chat(group_id, message_id=1)

    appr = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "approve",
                "--chat",
                group_id,
                "--title",
                "Pay",
                "--details",
                "d",
                "--plan",
                "p",
                "--category",
                "payments",
            ]
        ),
    )
    assert appr["ok"] is False
    assert "private owner chat" in appr["description"]
    assert bridge_env.store.read_dict(bridge_env.store.paths.approvals) == {}

    link = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "secure-link",
                "--chat",
                group_id,
                "--service",
                "GitHub",
                "--url",
                "https://example.com/auth",
                "--provider",
                "gh",
            ]
        ),
    )
    assert link["ok"] is False
    assert "private owner chat" in link["description"]


def test_topic_service_ordering_and_chat_type_allowlist(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    topics_path = bridge_env.store.paths.topics

    # Uninvoked group and channel forum_topic_created MUST NOT be recorded.
    for chat in (
        {"id": -100777, "type": "supergroup"},
        {"id": -100999, "type": "channel"},
        {"id": -100888, "type": "weird_type"},
    ):
        assert (
            router.dispatch(
                {
                    "update_id": 20,
                    "message": {
                        "message_id": 1,
                        "from": {"id": owner},
                        "chat": chat,
                        "message_thread_id": 5,
                        "forum_topic_created": {"name": "Hidden"},
                    },
                }
            )
            == []
        )
    assert bridge_env.store.read_jsonl(topics_path) == []

    # Owner private chat topic IS recorded.
    assert (
        router.dispatch(
            {
                "update_id": 21,
                "message": {
                    "message_id": 2,
                    "from": {"id": owner},
                    "chat": {"id": owner, "type": "private"},
                    "message_thread_id": 7,
                    "forum_topic_created": {"name": "Work"},
                },
            }
        )
        == []
    )
    assert len(bridge_env.store.read_jsonl(topics_path)) == 1

    # Channel/unknown edited_message, message_reaction, and stopped_message_generation fail closed.
    assert (
        router.dispatch(
            {
                "update_id": 22,
                "edited_message": {
                    "message_id": 3,
                    "from": {"id": owner},
                    "chat": {"id": -100999, "type": "channel"},
                    "text": "edited",
                },
            }
        )
        == []
    )
    assert (
        router.dispatch(
            {
                "update_id": 23,
                "message_reaction": {
                    "user": {"id": owner},
                    "chat": {"id": -100999, "type": "channel"},
                    "message_id": 3,
                    "new_reaction": [{"type": "emoji", "emoji": "👎"}],
                },
            }
        )
        == []
    )
    assert (
        router.dispatch(
            {
                "update_id": 24,
                "stopped_message_generation": {
                    "chat": {"id": -100999, "type": "channel"},
                    "message_id": 3,
                },
            }
        )
        == []
    )


def test_config_pinning_and_runtime_dir_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700)
    install_dir = tmp_path / "install"
    install_dir.mkdir(mode=0o755)

    def _cfg(**kw: Any) -> BridgeConfig:
        base: dict[str, Any] = {
            "owner_id": FAKE_OWNER_ID,
            "bot_username": FAKE_BOT_USERNAME,
            "bot_id": FAKE_BOT_ID,
            "timezone": "UTC",
            "state_dir": state_dir,
            "install_dir": install_dir,
        }
        base.update(kw)
        return BridgeConfig(**base)

    _cfg().validate_runtime()

    for bad_host in (
        "evil.example.com",
        "https://api.telegram.org",
        "api.telegram.org:443",
        "api.telegram.org/bot",
        "user@api.telegram.org",
        "localhost",
        "127.0.0.1",
        "api.telegram.org ",
    ):
        with pytest.raises(SecurityError):
            validate_api_host(bad_host)

    # TelegramClient._build_url rejects non-allowlisted host even without validate_runtime().
    client = TelegramClient(_cfg(api_host="evil.example.com"), StateStore(_cfg()), _DummyCreds())
    with pytest.raises(SecurityError):
        client._build_url("getMe")

    # Bad credential_id & unpinned update_repo rejected.
    with pytest.raises(SecurityError):
        _cfg(credential_id="bad/cred id").validate_runtime()
    with pytest.raises(SecurityError):
        validate_update_repo("other/repo", allow_custom=False)
    assert validate_update_repo("other/repo", allow_custom=True) == "other/repo"

    # Env var TG_UPDATE_REPO alone does NOT enable custom update_repo.
    local_cfg = tmp_path / "config.local.json"
    local_cfg.write_text(
        json.dumps(
            {
                "owner_id": FAKE_OWNER_ID,
                "bot_username": FAKE_BOT_USERNAME,
                "timezone": "UTC",
                "allowed_api_hosts": ["proxy.example.org"],
                "api_host": "proxy.example.org",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("TG_UPDATE_REPO", "other/repo")
    loaded = BridgeConfig.from_env(state_dir=state_dir, config_file=local_cfg)
    assert loaded.allow_custom_update_repo is False
    assert loaded.allowed_api_hosts == ("proxy.example.org",)
    with pytest.raises(SecurityError):
        loaded.validate_runtime()
    monkeypatch.delenv("TG_UPDATE_REPO")

    # Explicit config.local.json allowlist passes validation.
    loaded_ok = BridgeConfig.from_env(state_dir=state_dir, config_file=local_cfg)
    loaded_ok.validate_runtime()

    # Symlinked, non-private state_dir, and world-writable install_dir rejected.
    sym_state = tmp_path / "sym_state"
    sym_state.symlink_to(state_dir)
    with pytest.raises(SecurityError):
        _cfg(state_dir=sym_state).validate_runtime()

    if os.name == "posix":
        os.chmod(state_dir, 0o755)  # noqa: S103
        with pytest.raises(SecurityError):
            _cfg(state_dir=state_dir).validate_runtime()
        os.chmod(state_dir, 0o700)

        os.chmod(install_dir, 0o775)  # noqa: S103
        with pytest.raises(SecurityError):
            _cfg(install_dir=install_dir).validate_runtime()
        os.chmod(install_dir, 0o777)  # noqa: S103
        with pytest.raises(SecurityError):
            _cfg(install_dir=install_dir).validate_runtime()
        os.chmod(install_dir, 0o755)  # noqa: S103


def test_pr12_sourcery_followups(bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = bridge_env.config.owner_id
    bot = bridge_env.config.bot_username
    store = bridge_env.store
    router = bridge_env.daemon.router
    group_id = -100777
    base_ts = 1_700_000_000.0

    # 1. Missing chat.type fails closed across message, edited_message, reaction, stopped, callback.
    bridge_env.transport.clear()
    assert (
        router.dispatch(
            {
                "update_id": 200,
                "message": {
                    "message_id": 1,
                    "from": {"id": owner},
                    "chat": {"id": owner},
                    "text": "hi",
                },
            }
        )
        == []
    )
    assert (
        router.dispatch(
            {
                "update_id": 201,
                "edited_message": {
                    "message_id": 1,
                    "from": {"id": owner},
                    "chat": {"id": owner},
                    "text": "hi",
                },
            }
        )
        == []
    )
    assert (
        router.dispatch(
            {
                "update_id": 202,
                "message_reaction": {
                    "user": {"id": owner},
                    "chat": {"id": owner},
                    "message_id": 1,
                    "new_reaction": [{"type": "emoji", "emoji": "👎"}],
                },
            }
        )
        == []
    )
    assert (
        router.dispatch(
            {
                "update_id": 203,
                "stopped_message_generation": {"chat": {"id": owner}, "message_id": 1},
            }
        )
        == []
    )
    for data in ("panel:main", "set:auto_update", "save:0"):
        bridge_env.transport.clear()
        assert (
            router.dispatch(
                {
                    "update_id": 204,
                    "callback_query": {
                        "id": "cb-missing-type",
                        "from": {"id": owner},
                        "data": data,
                        "message": {"message_id": 5, "chat": {"id": owner}},
                    },
                }
            )
            == []
        )
        assert bridge_env.transport.calls[0][1].get("show_alert") is True

        # Inline callback without `message` is also fenced.
        bridge_env.transport.clear()
        assert (
            router.dispatch(
                {
                    "update_id": 205,
                    "callback_query": {
                        "id": "cb-inline",
                        "from": {"id": owner},
                        "data": data,
                        "inline_message_id": "inl_1",
                    },
                }
            )
            == []
        )
        assert bridge_env.transport.calls[0][1].get("show_alert") is True

    # 2. allow_chat: edit/replay keep expiry; >50 active IDs kept; revoke_all counts active only.
    first = store.allow_chat(group_id, message_id=1, ttl_s=600.0, now=base_ts)
    exp0 = first["expires_at"]
    replayed = store.allow_chat(group_id, message_id=1, ttl_s=600.0, now=base_ts + 200.0)
    assert replayed["expires_at"] == exp0
    edited = store.allow_chat(
        group_id, message_id=2, ttl_s=600.0, refresh_expiry=False, now=base_ts + 200.0
    )
    assert edited["expires_at"] == exp0
    for mid in range(3, 60):
        store.allow_chat(group_id, message_id=mid, ttl_s=600.0, now=base_ts + 10.0)
    assert store.is_group_reply_allowed(group_id, 1, now=base_ts + 100.0) is True
    assert store.is_group_reply_allowed(group_id, 59, now=base_ts + 100.0) is True

    store.allow_chat(-100888, message_id=1, ttl_s=60.0, now=base_ts - 500.0)  # already expired
    assert store.revoke_all_groups(now=base_ts + 100.0) == 1

    # 3. Group revocation between 429 and retry blocks the retry before HTTP.
    store.allow_chat(group_id, message_id=42, ttl_s=600.0)
    cli_cfg = BridgeConfig(
        owner_id=owner,
        bot_username=bot,
        bot_id=bridge_env.config.bot_id,
        timezone="UTC",
        state_dir=bridge_env.config.state_dir,
        cli_mode=True,
    )
    client = TelegramClient(cli_cfg, store, _DummyCreds(), sleep_fn=lambda _s: None)
    http_calls = 0

    def _exec_429_then_revoke(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal http_calls
        http_calls += 1
        store.revoke_chat(group_id)
        return {"ok": False, "error_code": 429, "parameters": {"retry_after": 0.01}}

    monkeypatch.setattr(client, "_execute_json_request", _exec_429_then_revoke)
    res = client.call(
        "sendMessage", {"chat_id": group_id, "text": "hi", "reply_parameters": {"message_id": 42}}
    )
    assert http_calls == 1 and res["ok"] is False

    # 4. Group /help and /menu bind reply_to.
    bridge_env.transport.clear()
    for mid, cmd in ((301, f"/help@{bot}"), (302, f"/menu@{bot}")):
        router.dispatch(
            {
                "update_id": mid,
                "message": {
                    "message_id": mid,
                    "from": {"id": owner},
                    "chat": {"id": group_id, "type": "supergroup", "title": "گروه"},
                    "text": cmd,
                    "entities": [{"type": "bot_command", "offset": 0, "length": len(cmd)}],
                },
            }
        )
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert [p["reply_parameters"]["message_id"] for p in sent] == [301, 302]

    # 5. Legacy facades preserve allowed_api_hosts and update_repo.
    import listener as listener_facade
    import tg as tg_facade

    monkeypatch.setattr(tg_facade, "ALLOWED_API_HOSTS", ("proxy.example.org",))
    monkeypatch.setattr(tg_facade, "UPDATE_REPO", "custom/repo")
    monkeypatch.setattr(tg_facade, "ALLOW_CUSTOM_UPDATE_REPO", True)
    assert tg_facade.current_config().allowed_api_hosts == ("proxy.example.org",)
    assert tg_facade.current_config().update_repo == "custom/repo"
    assert tg_facade.current_config().allow_custom_update_repo is True
    d_cfg = listener_facade._build_daemon().config
    assert d_cfg.allowed_api_hosts == ("proxy.example.org",)
    assert d_cfg.update_repo == "custom/repo"
    assert d_cfg.allow_custom_update_repo is True

    # 6. Persian groups tab wraps group ID with bidi_ltr isolates.
    bridge_env.daemon.language.set_mode("fa")
    store.allow_chat(group_id, message_id=10, title="گروه تست")
    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 400,
            "callback_query": {
                "id": "cb-fa-grp",
                "from": {"id": owner},
                "data": "panel:groups",
                "message": {"message_id": 10, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    txt = bridge_env.transport.calls[-1][1]["text"]
    assert f"\u2066{group_id}\u2069" in txt
