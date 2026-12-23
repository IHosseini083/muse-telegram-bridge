"""Tests for Phase 2 UX (/panel, verdicts, error contract, /doctor) and Phase 3 observability."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from telegram_bridge.domain.diag_bundle import build_redacted_diag_bundle
from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
from telegram_bridge.errors import ErrorClass
from telegram_bridge.logging_utils import correlation_scope, get_logger, log_event
from telegram_bridge.presentation.error_ui import format_user_error
from tests.conftest import BridgeEnv


def _owner_msg(env: BridgeEnv, text: str, mid: int = 10) -> dict[str, Any]:
    owner = env.config.owner_id
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": text,
        },
    }


def test_panel_hub_navigation_and_grant_revocation_flow(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Create an active 2h session grant
    rec = bridge_env.daemon.approvals.create(
        chat_id=owner,
        reply_to=10,
        title="Deploy",
        details="push",
        plan="plan",
        category="deploy",
        risk="medium",
    )
    bridge_env.daemon.approvals.consume(rec["id"], "session")

    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/panel", mid=1)) == []
    panel_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Unified Bridge Panel" in panel_msg["text"]
    assert "Session grants: 1" in panel_msg["text"]

    # Navigate to grants -> asks explicit confirmation -> confirms revoke
    for uid, data in enumerate(
        ("panel:grants", "panel:grants_revoke", "panel:grants_revoke_confirm"), start=2
    ):
        bridge_env.transport.clear()
        router.dispatch(
            {
                "update_id": uid,
                "callback_query": {
                    "id": f"cb_{uid}",
                    "from": {"id": owner},
                    "data": data,
                    "message": {"message_id": 50, "chat": {"id": owner, "type": "private"}},
                },
            }
        )
    assert (
        bridge_env.daemon.approvals.is_granted("deploy", target="Deploy", chat_id=owner, task_id=10)
        is False
    )
    last_edit = [p for m, p in bridge_env.transport.calls if m == "editMessageText"][-1]
    assert "revoked" in last_edit["text"].lower()


def test_diag_fault_distinction_and_doctor_no_test_spam(bridge_env: BridgeEnv) -> None:
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Simulate stale loop heartbeat > wake_sleep_gap_s -> VM sleep fault distinction
    hb_path = bridge_env.store.paths.loop_heartbeat
    bridge_env.store.touch_heartbeat(hb_path)
    old = time.time() - 900
    os.utime(hb_path, (old, old))

    bridge_env.transport.clear()
    router.dispatch(_owner_msg(bridge_env, "/diag", mid=20))
    diag_msg = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    assert "Waiting for Muse to wake" in diag_msg["text"]
    assert "Muse VM sleep" in diag_msg["text"]

    # Simulate 409 conflict -> distinguishes Telegram outage/conflict
    bridge_env.store.touch_heartbeat(hb_path)
    bridge_env.daemon.set_last_error("getUpdates (409): Conflict", error_class="conflict")
    assert "409" in bridge_env.daemon.commands.diag_text()

    # /doctor runs locally with zero test spam and zero queued items
    bridge_env.gateway.set_profile()
    bridge_env.daemon.set_last_error("")
    bridge_env.transport.clear()
    out = router.dispatch(_owner_msg(bridge_env, "/doctor", mid=21))
    assert out == []
    send_calls = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(send_calls) == 1
    get_cmd_langs = {
        p.get("language_code") for m, p in bridge_env.transport.calls if m == "getMyCommands"
    }
    assert get_cmd_langs == {"fa", "en", None}
    doc_text = send_calls[0]["text"]
    assert "Bridge Doctor" in doc_text
    assert "✅" in doc_text
    assert "fa=" in doc_text
    assert "en=" in doc_text
    assert "default=" in doc_text


def test_error_response_contract_all_classes_bilingual() -> None:
    for err_cls in ErrorClass:
        if err_cls == ErrorClass.CANCELLED:
            continue
        for lang in ("fa", "en"):
            body, btns = format_user_error(
                err_cls, lang, message_safe=True, retry_data="cmd:status"
            )
            assert body.strip()
            assert "Exception" not in body and "Traceback" not in body
            assert btns is not None and btns[0][0]["data"] == "cmd:status"


def test_structured_logging_scrubs_exceptions_and_diag_bundle_excludes_content(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    # Queue an owner message with identifiable content that MUST NEVER appear in diag bundle
    secret_tok = "123456789" + ":" + "AAE" + "z" * 30 + "-"
    items = bridge_env.daemon.router.dispatch(
        _owner_msg(bridge_env, "SUPER_PRIVATE_OWNER_CHAT_CONTENT_XYZ", mid=30)
    )
    bridge_env.daemon.router.queue_items(items)

    # Emit a structured error log with a token-shaped secret inside an exception traceback
    records: list[str] = []

    class _MemHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(self.format(record))

    logger = get_logger("telegram_bridge.test_scrub")
    from telegram_bridge.logging_utils import _SecretScrubbingFormatter

    handler = _MemHandler()
    handler.setFormatter(_SecretScrubbingFormatter())
    logger.addHandler(handler)
    try:
        with correlation_scope(owner, 30):
            try:
                raise ValueError(f"leaked {secret_tok}")
            except ValueError:
                log_event(logger, logging.ERROR, "api_error", exc_info=True, error_class="auth")
    finally:
        logger.removeHandler(handler)

    assert len(records) == 1
    parsed = json.loads(records[0])
    assert parsed["cid"] == f"{owner}:30"
    assert secret_tok not in records[0]
    assert "[REDACTED_TOKEN]" in records[0]

    # Write a fake bridge.log line containing a secret surrogate, ensure bundle scrubs it
    bridge_env.store.paths.bridge_log.write_text(
        f'{{"msg": "fail /bot{secret_tok}/getMe"}}\n', encoding="utf-8"
    )
    bundle = build_redacted_diag_bundle(
        bridge_env.config,
        bridge_env.store,
        bridge_env.daemon.metrics,
        bridge_env.daemon.heartbeat,
        last_error=f"bad https://api.telegram.org/bot{secret_tok}/sendMessage",
    )
    serialized = json.dumps(bundle, ensure_ascii=False)
    assert secret_tok not in serialized
    assert "SUPER_PRIVATE_OWNER_CHAT_CONTENT_XYZ" not in serialized
    assert bundle["metrics"]["counters"]["queued_items"] >= 1

    # CLI export-diag also returns redacted bundle
    parser = build_arg_parser(owner)
    res = dispatch_cli(bridge_env.gateway, parser.parse_args(["export-diag"]))
    assert res["ok"] is True
    assert Path(res["path"]).is_file()


def test_production_error_contract_and_taxonomy_and_thread_cid(bridge_env: BridgeEnv) -> None:
    """Verify format_user_error in production paths, strict taxonomy, & cid propagation."""
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")

    # 1. Production error contract via /export upload failure
    bridge_env.gateway.send_media = lambda *a, **kw: {  # type: ignore[method-assign]
        "ok": False,
        "error_code": 502,
        "description": "Bad Gateway",
    }
    bridge_env.daemon.commands.ctx.send_media_fn = bridge_env.gateway.send_media
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg(bridge_env, "/export", mid=401))
    err_msgs = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert err_msgs
    assert "temporary server error" in err_msgs[-1]["text"]
    assert "502" not in err_msgs[-1]["text"]
    assert "cmd:export" in str(err_msgs[-1].get("reply_markup"))

    # 2. Production error contract via diag:bundle failure
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 402,
            "callback_query": {
                "id": "cb_diag_fail",
                "from": {"id": owner},
                "data": "diag:bundle",
                "message": {"message_id": 55, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    cb_err_msgs = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert cb_err_msgs
    assert "safe and were not lost" in cb_err_msgs[-1]["text"]
    assert "diag:bundle" in str(cb_err_msgs[-1].get("reply_markup"))

    # 3. Unknown structured log event raises ValueError loudly
    import pytest

    test_logger = get_logger("telegram_bridge.test_tax")
    with pytest.raises(ValueError, match="EVENT_TAXONOMY"):
        log_event(test_logger, logging.INFO, "nonexistent_unregistered_event")

    # 4. Async feedback thread (sync_bg=False) preserves outer correlation_scope cid!
    from dataclasses import replace

    async_cfg = replace(bridge_env.config, sync_bg=False)
    async_store = type(bridge_env.store)(async_cfg)
    async_daemon = type(bridge_env.daemon)(
        async_cfg, store=async_store, transport=bridge_env.transport
    )
    cids: list[str | None] = []
    from telegram_bridge.logging_utils import current_correlation_id

    orig_start = async_daemon.thinking.start

    def _capture_start(*args: Any, **kwargs: Any) -> Any:
        cids.append(current_correlation_id())
        return orig_start(*args, **kwargs)

    async_daemon.thinking.start = _capture_start  # type: ignore[method-assign]
    with correlation_scope(owner, 999):
        async_daemon.router.queue_items(
            [{"type": None, "chat_id": owner, "message_id": 999, "text": "async cid"}]
        )
    deadline = time.time() + 2.0
    while not cids and time.time() < deadline:
        time.sleep(0.02)
    assert cids == [f"{owner}:999"]
