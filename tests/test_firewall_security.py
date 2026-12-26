"""Security audit tests: owner-only firewall, secret guard, transport guards, and sanitization."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.security import (
    OwnerFirewall,
    SecretGuard,
    sanitize_code_lang,
    sanitize_temp_filename,
    validate_https_url,
)
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import cli_main
from telegram_bridge.errors import SecurityError
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import (
    TelegramClient,
    sanitize_upload_filename,
    validate_telegram_file_path,
)
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FAKE_STRANGER_ID,
    BridgeEnv,
)

STRANGER = FAKE_STRANGER_ID


def _msg_update(
    uid: Any,
    text: str = "hello",
    *,
    chat: dict[str, Any] | None = None,
    mid: int = 10,
    **extra: Any,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": uid},
        "chat": chat or {"id": uid, "type": "private"},
        "text": text,
    }
    message.update(extra)
    return {"update_id": mid, "message": message}


def test_stranger_firewall_zero_calls_all_update_types(bridge_env: BridgeEnv) -> None:
    """Every non-owner and unsupported update must trigger ZERO calls and ZERO queued items."""
    router = bridge_env.daemon.router
    transport = bridge_env.transport

    callback_prefixes = [
        "cmd:menu",
        "cmd:diag",
        "set:quiet",
        "set:status_verbosity",
        "set:voice_lock",
        "set:auto_update",
        "set:auto_apply",
        "set:update_check_interval_hours",
        "verb:quiet",
        "verb:verbose",
        "upd:apply:v1.5.0",
        "upd:confirm:v1.5.0",
        "upd:cancel",
        f"stop:{FAKE_OWNER_ID}:1",
        "act:regen:1",
        "sug:abc",
        "save:0",
        "sv:0",
        "svd:0",
        "pr:0",
        "prd:0",
        "file:0",
        "jump:1",
        "undo:1",
        "img:desc:1",
        "rem:done:1",
        "appr:once:1",
        "cred_done:gh",
        "cron_cancel:1",
        "pick:1",
        "bkp:run:vital",
        "bkp:sch:view",
        "bkp:rst_ok:abc",
        "bkp:rst_code_yes:abc",
        "noop",
        "unknown:data",
    ]

    stranger_updates: list[dict[str, Any]] = [
        _msg_update(STRANGER, "hi"),
        _msg_update(STRANGER, "/menu"),
        _msg_update(STRANGER, "/diag"),
        _msg_update(STRANGER, "/export"),
        _msg_update(STRANGER, "/backup"),
        _msg_update(STRANGER, "/backup schedule"),
        _msg_update(STRANGER, "/backup list"),
        _msg_update(
            STRANGER,
            "",
            document={
                "file_id": "stranger_bkp",
                "file_name": "muse-backup-1405-10-05-1200.zip",
                "mime_type": "application/zip",
            },
        ),
        _msg_update(STRANGER, "/update"),
        _msg_update(STRANGER, "/update apply"),
        _msg_update(STRANGER, "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"),
        _msg_update(STRANGER, "", voice={"file_id": "v1"}),
        _msg_update(STRANGER, "", audio={"file_id": "a1", "duration": 5}),
        _msg_update(STRANGER, "", video_note={"file_id": "vn1", "duration": 3}),
        _msg_update(
            STRANGER,
            "",
            voice={"file_id": "fv1", "duration": 4},
            forward_origin={"type": "user", "date": 1700000000},
        ),
        _msg_update(STRANGER, "/verbose verbose"),
        _msg_update(STRANGER, "/voice on"),
        _msg_update(STRANGER, "", photo=[{"file_id": "p1"}]),
        _msg_update(True, "bool spoof"),
        _msg_update(str(bridge_env.config.owner_id), "string spoof"),
        _msg_update(
            STRANGER,
            f"@{bridge_env.config.bot_username} hi",
            chat={"id": -1001, "type": "supergroup", "title": "grp"},
        ),
        _msg_update(
            STRANGER,
            "replying to bot",
            chat={"id": -1001, "type": "supergroup", "title": "grp"},
            reply_to_message={"message_id": 2, "from": {"id": bridge_env.config.bot_id}},
        ),
        {
            "update_id": 101,
            "edited_message": {
                "message_id": 5,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "edited secret",
            },
        },
        {
            "update_id": 102,
            "inline_query": {"id": "iq1", "from": {"id": STRANGER}, "query": "test"},
        },
        {
            "update_id": 112,
            "message": {
                "message_id": 12,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/heartbeat",
            },
        },
        {
            "update_id": 113,
            "message": {
                "message_id": 13,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/awake 2h",
            },
        },
        {
            "update_id": 114,
            "message": {
                "message_id": 14,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/timezone Asia/Tehran",
            },
        },
        {
            "update_id": 115,
            "message": {
                "message_id": 15,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/doctor",
            },
        },
        {
            "update_id": 119,
            "message": {
                "message_id": 19,
                "from": {"id": STRANGER},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "/save foo | bar",
            },
        },
        {
            "update_id": 116,
            "callback_query": {
                "id": "cb_p",
                "from": {"id": STRANGER},
                "data": "panel:grants",
                "message": {"message_id": 16, "chat": {"id": STRANGER, "type": "private"}},
            },
        },
        {
            "update_id": 117,
            "callback_query": {
                "id": "cb_h",
                "from": {"id": STRANGER},
                "data": "hb:off",
                "message": {"message_id": 17, "chat": {"id": STRANGER, "type": "private"}},
            },
        },
        {
            "update_id": 118,
            "callback_query": {
                "id": "cb_d",
                "from": {"id": STRANGER},
                "data": "diag:bundle",
                "message": {"message_id": 18, "chat": {"id": STRANGER, "type": "private"}},
            },
        },
        {
            "update_id": 103,
            "chosen_inline_result": {
                "result_id": "ask",
                "from": {"id": STRANGER},
                "query": "test",
                "inline_message_id": "im1",
            },
        },
        {
            "update_id": 104,
            "message_reaction": {
                "chat": {"id": STRANGER, "type": "private"},
                "message_id": 5,
                "user": {"id": STRANGER},
                "new_reaction": [{"type": "emoji", "emoji": "👎"}],
            },
        },
        {
            "update_id": 105,
            "stopped_message_generation": {
                "chat": {"id": STRANGER, "type": "private"},
            },
        },
        {
            "update_id": 106,
            "stopped_message_generation": {
                "chat": {"id": -1001, "type": "supergroup"},
            },
        },
        {
            "update_id": 107,
            "channel_post": {
                "message_id": 5,
                "chat": {"id": -100999, "type": "channel"},
                "text": "channel broadcast",
            },
        },
        {
            "update_id": 108,
            "edited_channel_post": {
                "message_id": 5,
                "chat": {"id": -100999, "type": "channel"},
                "text": "edited channel",
            },
        },
        {
            "update_id": 109,
            "business_message": {
                "message_id": 5,
                "from": {"id": bridge_env.config.owner_id},
                "chat": {"id": STRANGER, "type": "private"},
                "text": "unsupported business",
            },
        },
        {
            "update_id": 110,
            "my_chat_member": {"chat": {"id": -10055, "type": "group"}},
        },
        {"update_id": 111},
    ]

    for idx, cb_data in enumerate(callback_prefixes):
        stranger_updates.append(
            {
                "update_id": 200 + idx,
                "callback_query": {
                    "id": f"cb_{idx}",
                    "from": {"id": STRANGER},
                    "data": cb_data,
                    "message": {"message_id": 5, "chat": {"id": STRANGER, "type": "private"}},
                },
            }
        )

    for upd in stranger_updates:
        transport.clear()
        items = router.dispatch(upd)
        assert items == [], f"stranger update queued items: {upd}"
        assert transport.calls == [], f"stranger update made API calls: {transport.calls}"

    router.flush_drop_summaries(force=True)
    dropped = bridge_env.store.read_jsonl(bridge_env.store.paths.dropped)
    total_accounted = sum(
        int(entry["suppressed_count"]) if "suppressed_count" in entry else 1 for entry in dropped
    )
    assert total_accounted == len(stranger_updates)
    allowed_keys = {"ts", "update_id", "reason", "from_id", "chat_id"}
    for entry in dropped:
        if "suppressed_count" in entry:
            assert set(entry.keys()) == allowed_keys | {"suppressed_count"}
        else:
            assert set(entry.keys()) == allowed_keys
    raw_log = bridge_env.store.paths.dropped.read_text(encoding="utf-8")
    assert "AAEabcdefghijklmnopqrstuvwxyz" not in raw_log
    assert "channel broadcast" not in raw_log
    assert "edited secret" not in raw_log


def test_group_invocation_mention_reply_and_spoof_protection(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bot_user = bridge_env.config.bot_username
    group = {"id": -100777, "type": "supergroup", "title": "Team"}
    router = bridge_env.daemon.router

    # Plain unmentioned message -> ignored
    assert router.dispatch(_msg_update(owner, "hello everyone", chat=group, mid=1)) == []
    # Prefix spoof (@test_demo_bot_fake) -> ignored!
    assert router.dispatch(_msg_update(owner, f"@{bot_user}_fake hi", chat=group, mid=2)) == []
    assert not bridge_env.store.is_chat_allowed(-100777)

    # Case-insensitive mention -> accepted
    items = router.dispatch(_msg_update(owner, f"@{bot_user.upper()} summarize", chat=group, mid=3))
    assert len(items) == 1
    assert items[0]["type"] == "group"
    assert bridge_env.store.is_chat_allowed(-100777)

    # Reply to bot message -> accepted even without @mention
    reply_items = router.dispatch(
        _msg_update(
            owner,
            "continue",
            chat={"id": -100888, "type": "group", "title": "Dev"},
            mid=4,
            reply_to_message={"message_id": 1, "from": {"id": bridge_env.config.bot_id}},
        )
    )
    assert len(reply_items) == 1
    assert bridge_env.store.is_chat_allowed(-100888)


@pytest.mark.parametrize(
    "sample",
    [
        "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123",
        "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz012-",  # trailing hyphen regression!
        "sk" + "-proj-" + "abcdefghijklmnopqrstuvwxyz123456",
        "sk" + "_live_" + "abcdefghijklmnopqrst",
        "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz012345",
        "github" + "_pat_" + "abcdefghijklmnopqrstuvwxyz012345",
        "AK" + "IA" + "IOSFODNN7EXAMPLE",
        "AS" + "IA" + "IOSFODNN7EXAMPLE",
        "AI" + "za" + "SyDaGmWKa4JsXZ-HjGw7ISLn_3namBGewQe",
        "-----BEGIN " + "OPENSSH PRIVATE KEY-----",
        "password: mysecretvalue",
        "رمز عبور: 12345678",
        "رمز\u200cعبور: abcd1234",
        "پسورد" + "=secret99",
        "کلمه عبور: pass1234",
    ],
)
def test_secret_guard_patterns(sample: str) -> None:
    guard = SecretGuard()
    assert guard.contains_secret(sample), f"failed to detect secret: {sample}"


def test_secret_guard_scans_caption_and_edited_messages(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    secret = ":".join(("123456789", "AAEabcdefghijklmnopqrstuvwxyz012-"))

    # Secret in photo caption (regression)
    caption_update = {
        "update_id": 1,
        "message": {
            "message_id": 50,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "photo": [{"file_id": "p1"}],
            "caption": f"my key {secret}",
        },
    }
    bridge_env.transport.clear()
    items = router.dispatch(caption_update)
    assert len(items) == 1
    assert items[0]["text"] == "[REDACTED-SECRET]"
    assert any(m == "deleteMessage" for m, _ in bridge_env.transport.calls)

    # Secret in edited_message (regression)
    edited_update = {
        "update_id": 2,
        "edited_message": {
            "message_id": 51,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": f"edited {secret}",
        },
    }
    bridge_env.transport.clear()
    items2 = router.dispatch(edited_update)
    assert len(items2) == 1
    assert items2[0]["text"] == "[REDACTED-SECRET]"
    assert any(m == "deleteMessage" for m, _ in bridge_env.transport.calls)

    router.queue_items(items + items2)
    inbox_text = bridge_env.store.paths.inbox.read_text(encoding="utf-8")
    hist_text = bridge_env.store.paths.history.read_text(encoding="utf-8")
    assert secret not in inbox_text
    assert secret not in hist_text


def test_transport_chat_guard_blocks_all_methods_including_get_chat(tmp_path: Path) -> None:
    class _FakeCreds:
        def get_surrogate(self, credential_id: str) -> str:
            return "99999:SURROGATE_TOKEN_VALUE"

        def read_json_response(self, response: Any) -> dict[str, Any]:
            return {"ok": True}

    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        state_dir=tmp_path / "state",
    )
    store = StateStore(cfg)
    client = TelegramClient(cfg, store, credentials=_FakeCreds())

    # Surrogate must be interpolated UNESCAPED (preserving ':')
    url = client._build_url("getMe")
    assert url == "https://api.telegram.org/bot99999:SURROGATE_TOKEN_VALUE/getMe"
    assert "%3A" not in url

    # Hard guard blocks stranger chat_id, from_chat_id, AND getChat (no exemption)
    for method, payload in [
        ("sendMessage", {"chat_id": STRANGER, "text": "x"}),
        ("copyMessage", {"chat_id": cfg.owner_id, "from_chat_id": STRANGER, "message_id": 1}),
        ("getChat", {"chat_id": STRANGER}),
    ]:
        res = client.call(method, payload)
        assert res["ok"] is False
        assert "not allowed" in res["description"]

    # Upload guard also rejects stranger chat and >50MB files
    sample_file = tmp_path / "doc.txt"
    sample_file.write_text("hi", encoding="utf-8")
    up_res = client.upload_file("sendDocument", STRANGER, "document", sample_file)
    assert up_res["ok"] is False
    assert "not allowed" in up_res["description"]


def test_secret_scrubbing_and_input_validators() -> None:
    leaked = "HTTPError https://api.telegram.org/bot123456:SURROGATE_ABC/sendMessage failed"
    scrubbed = scrub_secrets(leaked)
    assert "SURROGATE_ABC" not in scrubbed
    assert "/bot[REDACTED]/" in scrubbed

    assert validate_https_url("https://example.com/form?x=1") == "https://example.com/form?x=1"
    for bad_url in [
        "http://example.com",
        "javascript:alert(1)",
        "https://user:pass@example.com/a",
        "https://example.com/bad path",
        "https://",
    ]:
        with pytest.raises(SecurityError):
            validate_https_url(bad_url)

    assert validate_telegram_file_path("photos/file_12.jpg") == "photos/file_12.jpg"
    for bad_path in ["../etc/passwd", "/etc/passwd", "photos/../../secret", "https://evil/a"]:
        with pytest.raises(SecurityError):
            validate_telegram_file_path(bad_path)

    assert sanitize_upload_filename('../../evil"\r\nname.pdf') == "evil___name.pdf"
    assert sanitize_temp_filename("../../etc/cron.d/pwn") == "pwn.md"
    assert sanitize_code_lang('python" onclick="x') == "pythononclickx"


def test_fail_closed_when_owner_or_bot_placeholder_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bridge MUST fail closed when owner_id / bot_username are still placeholders."""
    default_cfg = BridgeConfig(state_dir=tmp_path / "state")
    assert default_cfg.owner_id == 0
    assert default_cfg.bot_username == "<YOUR_BOT>"
    assert not default_cfg.is_owner_configured
    assert not default_cfg.is_bot_username_configured

    with pytest.raises(SecurityError):
        default_cfg.validate_runtime()

    # Firewall and chat_ok MUST refuse 0 when owner_id == 0
    fw = OwnerFirewall(default_cfg)
    assert fw.is_owner(0) is False
    assert fw.is_owner(FAKE_OWNER_ID) is False
    store = StateStore(default_cfg)
    assert store.is_chat_allowed(0) is False

    # Daemon refuses to start
    daemon = ListenerDaemon(default_cfg, store=store)
    with pytest.raises(SecurityError):
        daemon.run_forever()

    # CLI refuses to execute with placeholder owner_id
    rc = cli_main(["get-me"], config=default_cfg)
    assert rc == 1
    out = capsys.readouterr().out
    assert "not configured" in out

    # Local config file (config.local.json) loads cleanly and env vars take precedence
    local_cfg_path = tmp_path / "config.local.json"
    local_cfg_path.write_text(
        '{"owner_id": 111111111, "bot_username": "test_demo_bot", '
        '"bot_id": 999999999, "timezone": "UTC"}',
        encoding="utf-8",
    )
    monkeypatch.delenv("TG_OWNER_ID", raising=False)
    monkeypatch.delenv("TG_BOT_USERNAME", raising=False)
    loaded = BridgeConfig.from_env(state_dir=tmp_path / "s2", config_file=local_cfg_path)
    loaded.validate_runtime()
    assert loaded.owner_id == FAKE_OWNER_ID
    assert loaded.bot_username == FAKE_BOT_USERNAME
    assert loaded.bot_id == FAKE_BOT_ID

    monkeypatch.setenv("TG_OWNER_ID", "333333333")
    overridden = BridgeConfig.from_env(state_dir=tmp_path / "s2", config_file=local_cfg_path)
    assert overridden.owner_id == 333333333


def test_pii_scanner_catches_real_ids_tokens_and_paths() -> None:
    from scripts.check_no_pii import scan_text

    # Fake fixtures and placeholders pass cleanly
    assert scan_text("README.md", "owner_id: <OWNER_ID>, fake: 111111111, bot: <YOUR_BOT>") == []

    # Real-looking numeric ID flagged
    synthetic_id = "4829" + "10374"
    id_hits = scan_text("README.md", f"chat_id = {synthetic_id}")
    assert any(f.rule == "numeric_id" for f in id_hits)

    # Bot token flagged outside allowlisted security tests
    tok_hits = scan_text("README.md", f"{synthetic_id}:AAEabcdefghijklmnopqrstuvwxyz0123")
    assert any(f.rule == "bot_token" for f in tok_hits)

    # Personal t.me link flagged
    tme_hits = scan_text("README.md", "https://t." + "me/my_real_bot")
    assert any(f.rule == "tme_link" for f in tme_hits)

    # Local user path flagged
    path_hits = scan_text("README.md", "C:\\User" + "s\\alice\\repo")
    assert any(f.rule == "local_path" for f in path_hits)
