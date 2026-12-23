"""Phase 3B-1 regression tests for the central secret policy across ingress, egress, and logs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.transport.client import TelegramClient
from tests.conftest import BridgeEnv

_SYNTH_TOKEN = "123456789:" + "AAE" + "z" * 30 + "-"
_SYNTH_KEY = "sk-proj-" + "a" * 32


class _DummyCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "99999:FAKE_SURROGATE_VALUE"

    def read_json_response(self, _response: Any) -> dict[str, Any]:
        return {"ok": True}


@pytest.mark.parametrize(
    ("label", "extra_fields"),
    [
        ("reply_to_text", {"reply_to_message": {"message_id": 5, "text": f"tok {_SYNTH_TOKEN}"}}),
        ("quote_text", {"quote": {"text": f"quoted {_SYNTH_KEY}"}}),
        ("forward_sender_name", {"forward_sender_name": f"password: {_SYNTH_KEY}"}),
        (
            "forward_origin",
            {"forward_origin": {"type": "hidden_user", "sender_user_name": f"tok {_SYNTH_TOKEN}"}},
        ),
        ("document_file_name", {"document": {"file_id": "d1", "file_name": f"{_SYNTH_KEY}.txt"}}),
        (
            "audio_title",
            {"audio": {"file_id": "a1", "title": f"token={_SYNTH_KEY}", "mime_type": "audio/mpeg"}},
        ),
        ("contact_vcard", {"contact": {"phone_number": "000", "vcard": f"KEY:{_SYNTH_TOKEN}"}}),
        ("venue_address", {"venue": {"title": "Office", "address": f"pass: {_SYNTH_KEY}"}}),
        ("poll_question", {"poll": {"question": f"secret: {_SYNTH_KEY}", "options": []}}),
    ],
)
def test_ingress_secret_policy_blocks_all_nested_fields(
    bridge_env: BridgeEnv, label: str, extra_fields: dict[str, Any]
) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.store.update_settings({"voice_lock": False})
    bridge_env.transport.clear()

    msg: dict[str, Any] = {
        "message_id": 70,
        "from": {"id": owner},
        "chat": {"id": owner, "type": "private"},
        "text": f"benign wrapper for {label}",
        **extra_fields,
    }
    items = router.dispatch({"update_id": 70, "message": msg})
    assert len(items) == 1
    assert items[0]["text"] == "[REDACTED-SECRET]"
    assert any(m == "deleteMessage" for m, _ in bridge_env.transport.calls)

    router.queue_items(items)
    inbox_text = bridge_env.store.paths.inbox.read_text(encoding="utf-8")
    hist_text = bridge_env.store.paths.history.read_text(encoding="utf-8")
    for raw in (_SYNTH_TOKEN, _SYNTH_KEY):
        assert raw not in inbox_text
        assert raw not in hist_text


def test_inline_query_no_echo_chosen_inline_blocked_and_queue_sanitized(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router

    # inline_query with secret returns empty results (never echoes query)
    bridge_env.transport.clear()
    router.dispatch(
        {
            "update_id": 80,
            "inline_query": {
                "id": "iq1",
                "from": {"id": owner},
                "query": f"help with {_SYNTH_TOKEN}",
            },
        }
    )
    iq_calls = [p for m, p in bridge_env.transport.calls if m == "answerInlineQuery"]
    assert len(iq_calls) == 1
    assert iq_calls[0]["results"] == []

    # chosen_inline_result with secret is NOT queued and warns owner
    bridge_env.transport.clear()
    out = router.dispatch(
        {
            "update_id": 81,
            "chosen_inline_result": {
                "result_id": "ask",
                "inline_message_id": "im1",
                "from": {"id": owner},
                "query": f"password: {_SYNTH_KEY}",
            },
        }
    )
    assert out == []
    assert any(m == "sendMessage" for m, _ in bridge_env.transport.calls)

    # Defense-in-depth queue_items() scrubs callback-derived content fields
    router.queue_items(
        [
            {
                "type": "action",
                "action": "regen",
                "chat_id": owner,
                "message_id": 82,
                "text": "",
                "answer_text": f"leaked رمز عبور: {_SYNTH_KEY}",
            }
        ]
    )
    inbox_text = bridge_env.store.paths.inbox.read_text(encoding="utf-8")
    assert _SYNTH_KEY not in inbox_text
    assert "[REDACTED_KEY]" in inbox_text


def test_outbound_secret_policy_blocks_all_gateway_cli_and_transport_surfaces(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = bridge_env.config.owner_id
    gw = bridge_env.gateway
    parser = build_arg_parser(owner)

    # Active thinking bubble must be cleanly finalized when send_text is blocked
    bid = bridge_env.daemon.thinking.start(owner, 90, bridge_env.daemon.commands.send_local)
    assert bid is not None
    bridge_env.transport.clear()
    res = gw.send_text(owner, f"Normal text {_SYNTH_TOKEN}", reply_to=90)
    assert res["ok"] is False and res.get("secret_blocked") is True
    assert not any(m == "sendMessage" for m, _ in bridge_env.transport.calls)
    assert (
        bridge_env.store.read_dict(bridge_env.store.paths.thinking)[f"{owner}:90"]["done"] is True
    )

    # File fallback (body, title, file_name, summary) and edit_text
    for kw in (
        {"text": f"body {_SYNTH_KEY}", "long_mode": "file"},
        {"text": "safe", "long_mode": "file", "title": f"title {_SYNTH_KEY}"},
        {"text": "safe", "long_mode": "file", "file_name": f"{_SYNTH_KEY}.md"},
        {"text": "safe", "long_mode": "file", "summary": f"sum {_SYNTH_KEY}"},
    ):
        txt = str(kw.pop("text"))
        assert gw.send_text(owner, txt, no_thinking=True, **kw).get("secret_blocked") is True
    assert (
        gw.edit_text(f"<b>{_SYNTH_TOKEN}</b>", chat_id=owner, message_id=5).get("secret_blocked")
        is True
    )

    # Media & album (caption and filename)
    clean_file = tmp_path / "clean.txt"
    clean_file.write_text("hi", encoding="utf-8")
    dirty_file = tmp_path / f"{_SYNTH_KEY}.txt"
    dirty_file.write_text("hi", encoding="utf-8")
    assert (
        gw.send_media(owner, "document", clean_file, caption=f"c {_SYNTH_TOKEN}").get(
            "secret_blocked"
        )
        is True
    )
    assert gw.send_media(owner, "document", dirty_file).get("secret_blocked") is True
    assert (
        gw.send_album(owner, [clean_file], caption=f"c {_SYNTH_KEY}").get("secret_blocked") is True
    )
    assert gw.send_album(owner, [dirty_file]).get("secret_blocked") is True

    # CLI paths: code, poll, approve, secure-link, phase, remind
    exports_dir = bridge_env.store.paths.exports_dir
    exports_dir.mkdir(parents=True, exist_ok=True)
    code_dirty = exports_dir / "secret.py"
    code_dirty.write_text(f"TOKEN = '{_SYNTH_TOKEN}'\n", encoding="utf-8")
    for argv in (
        ["code", "--chat", str(owner), "--path", str(code_dirty)],
        ["poll", "--chat", str(owner), "--question", f"q {_SYNTH_KEY}", "--option", "a"],
        [
            "approve",
            "--chat",
            str(owner),
            "--title",
            "t",
            "--details",
            f"d {_SYNTH_TOKEN}",
            "--plan",
            "p",
            "--category",
            "other",
        ],
        [
            "secure-link",
            "--chat",
            str(owner),
            "--service",
            f"s {_SYNTH_KEY}",
            "--url",
            "https://example.com",
            "--provider",
            "p",
        ],
        ["phase", "--chat", str(owner), "--task", "1", "--text", f"p {_SYNTH_TOKEN}"],
        ["remind", "--when", "10m", "--text", f"password: {_SYNTH_KEY}"],
    ):
        assert dispatch_cli(gw, parser.parse_args(argv)).get("secret_blocked") is True

    # Direct TelegramClient call / upload_file / upload_album
    client = TelegramClient(bridge_env.config, bridge_env.store, _DummyCreds())
    monkeypatch.setattr(
        client, "_execute_json_request", lambda *_a, **_k: pytest.fail("HTTP must not run")
    )
    assert (
        client.call("sendMessage", {"chat_id": owner, "text": _SYNTH_TOKEN}).get("secret_blocked")
        is True
    )
    assert (
        client.upload_file("sendDocument", owner, "document", dirty_file).get("secret_blocked")
        is True
    )
    assert (
        client.upload_album(
            owner, [{"type": "document", "media": "attach://f0"}], [dirty_file]
        ).get("secret_blocked")
        is True
    )


def test_scrub_secrets_alignment_idempotency_and_dead_letter(bridge_env: BridgeEnv) -> None:
    guard = SecretGuard()
    samples = (
        f"password: {_SYNTH_KEY}",
        "رمز عبور: mysecret99",
        "رمز\u200cعبور: abcd1234",
        "پسورد=secret99",
        "توکن=tokvalue123",
        f"bot {_SYNTH_TOKEN}",
    )
    for sample in samples:
        scrubbed = scrub_secrets(sample)
        assert scrubbed != sample
        assert guard.contains_secret(scrubbed) is False

    # Benign word ending with "pass" must NOT false-positive.
    assert guard.contains_secret("bypass: true") is False
    assert scrub_secrets("bypass: true") == "bypass: true"

    # Dead-letter storage scrubs English/Persian password/token assignments too.
    bridge_env.store.record_dead_letter(
        401,
        {
            "update_id": 401,
            "message": {"text": "رمز عبور: supersecret42", "caption": f"password: {_SYNTH_KEY}"},
        },
        attempts=3,
        error_class="unknown",
        error=f"failed with token={_SYNTH_TOKEN}",
    )
    raw_dlq = bridge_env.store.paths.dead_letter.read_text(encoding="utf-8")
    assert "supersecret42" not in raw_dlq
    assert _SYNTH_KEY not in raw_dlq
    assert _SYNTH_TOKEN not in raw_dlq
