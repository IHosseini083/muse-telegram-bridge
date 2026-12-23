"""Phase 3B-1 regression tests for action-bound grants, TTL bounds, and callback binding."""

from __future__ import annotations

import json

from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from tests.conftest import BridgeEnv


def test_action_bound_grant_scope_and_amount_ceiling(bridge_env: BridgeEnv) -> None:
    svc = bridge_env.daemon.approvals
    owner = bridge_env.config.owner_id
    now = 1_700_000_000.0

    rec = svc.create(
        chat_id=owner,
        reply_to=10,
        title="Refund",
        target="order-42",
        amount=50.0,
        details="partial refund",
        plan="refund 50",
        category="billing_note",
        risk="medium",
        now=now,
    )
    assert svc.consume(rec["id"], "session", now=now + 1) is not None

    # Exact match within ceiling allowed
    assert (
        svc.is_granted(
            "billing_note",
            target="ORDER-42",
            amount=30.0,
            chat_id=owner,
            task_id=10,
            now=now + 10,
        )
        is True
    )
    assert (
        svc.is_granted(
            "billing_note",
            target="order-42",
            amount=50.0,
            chat_id=owner,
            task_id=10,
            now=now + 10,
        )
        is True
    )
    # Above ceiling, missing amount, different target/category/task/chat all denied
    for kw in (
        {
            "category": "billing_note",
            "target": "order-42",
            "amount": 50.01,
            "chat_id": owner,
            "task_id": 10,
        },
        {
            "category": "billing_note",
            "target": "order-42",
            "amount": None,
            "chat_id": owner,
            "task_id": 10,
        },
        {
            "category": "billing_note",
            "target": "order-99",
            "amount": 10.0,
            "chat_id": owner,
            "task_id": 10,
        },
        {
            "category": "email_send",
            "target": "order-42",
            "amount": 10.0,
            "chat_id": owner,
            "task_id": 10,
        },
        {
            "category": "billing_note",
            "target": "order-42",
            "amount": 10.0,
            "chat_id": owner,
            "task_id": 11,
        },
        {
            "category": "billing_note",
            "target": "order-42",
            "amount": 10.0,
            "chat_id": -1001,
            "task_id": 10,
        },
    ):
        cat = str(kw.pop("category"))
        assert svc.is_granted(cat, now=now + 10, **kw) is False  # type: ignore[arg-type]

    # Unbudgeted grant (amount=None) must NOT authorize an amount-bearing action
    nobud = svc.create(
        chat_id=owner,
        reply_to=20,
        title="Mail",
        target="alice@example.com",
        details="d",
        plan="p",
        category="email_send",
        risk="low",
        now=now,
    )
    assert svc.consume(nobud["id"], "session", now=now + 1) is not None
    assert (
        svc.is_granted(
            "email_send",
            target="alice@example.com",
            amount=None,
            chat_id=owner,
            task_id=20,
            now=now + 5,
        )
        is True
    )
    assert (
        svc.is_granted(
            "email_send",
            target="alice@example.com",
            amount=10.0,
            chat_id=owner,
            task_id=20,
            now=now + 5,
        )
        is False
    )


def test_ttl_bounds_high_risk_card_and_callback_binding(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    gw = bridge_env.gateway
    parser = build_arg_parser(owner)
    bridge_env.daemon.language.set_mode("en")

    # TTL clamped to [30, 900]
    hi_ttl = bridge_env.daemon.approvals.create(
        chat_id=owner,
        reply_to=1,
        title="T1",
        details="d",
        plan="p",
        category="email_send",
        risk="low",
        ttl=99999,
        now=1_700_000_000.0,
    )
    lo_ttl = bridge_env.daemon.approvals.create(
        chat_id=owner,
        reply_to=2,
        title="T2",
        details="d",
        plan="p",
        category="email_send",
        risk="low",
        ttl=5,
        now=1_700_000_000.0,
    )
    assert hi_ttl["ttl_s"] == 900
    assert lo_ttl["ttl_s"] == 30

    # High-risk CLI approval omits session button and rejects crafted appr:session callback
    bridge_env.transport.clear()
    res = dispatch_cli(
        gw,
        parser.parse_args(
            [
                "approve",
                "--chat",
                str(owner),
                "--reply-to",
                "30",
                "--title",
                "Charge card",
                "--target",
                "vendor-x",
                "--amount",
                "25",
                "--details",
                "monthly fee",
                "--plan",
                "pay 25",
                "--category",
                "payments",
                "--risk",
                "medium",
                "--ttl",
                "99999",
            ]
        ),
    )
    assert res["ok"] is True
    card_mid = res["result"]["message_id"]
    sent_card = [p for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    kb_data = [
        btn["callback_data"] for row in sent_card["reply_markup"]["inline_keyboard"] for btn in row
    ]
    assert not any(d.startswith("appr:session:") for d in kb_data)
    assert "payments → vendor-x" in sent_card["text"]
    aid = kb_data[0].split(":")[2]

    # Crafted session callback leaves record pending
    bridge_env.transport.clear()
    assert (
        bridge_env.daemon.router.dispatch(
            {
                "update_id": 100,
                "callback_query": {
                    "id": "cb-hi",
                    "from": {"id": owner},
                    "data": f"appr:session:{aid}",
                    "message": {"message_id": card_mid, "chat": {"id": owner, "type": "private"}},
                },
            }
        )
        == []
    )
    assert bridge_env.daemon.approvals.get_pending_by_id(aid) is not None

    # Mismatched card_message_id rejects without consuming genuine card
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 101,
            "callback_query": {
                "id": "cb-wrong-mid",
                "from": {"id": owner},
                "data": f"appr:once:{aid}",
                "message": {"message_id": card_mid + 99, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert bridge_env.daemon.approvals.get_pending_by_id(aid) is not None
    assert (
        "does not match"
        in [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"][-1]
    )

    # Mismatched chat_id in direct consume() leaves record pending
    assert (
        bridge_env.daemon.approvals.consume(aid, "once", chat_id=-100999, card_message_id=card_mid)
        is None
    )
    assert bridge_env.daemon.approvals.get_pending_by_id(aid) is not None

    # Genuine callback consumes once and edits card in place; replay returns expired
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(
        {
            "update_id": 102,
            "callback_query": {
                "id": "cb-ok",
                "from": {"id": owner},
                "data": f"appr:once:{aid}",
                "message": {"message_id": card_mid, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert len(out) == 1 and out[0]["decision"] == "once" and out[0]["target"] == "vendor-x"
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert edits and "Approved once" in edits[-1]["text"]

    bridge_env.transport.clear()
    assert (
        bridge_env.daemon.router.dispatch(
            {
                "update_id": 103,
                "callback_query": {
                    "id": "cb-replay",
                    "from": {"id": owner},
                    "data": f"appr:once:{aid}",
                    "message": {"message_id": card_mid, "chat": {"id": owner, "type": "private"}},
                },
            }
        )
        == []
    )
    assert (
        "expired"
        in [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"][-1].lower()
    )


def test_legacy_unscoped_grants_fail_closed_without_quarantine(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    store.ensure_dir()
    store.paths.grants.write_text(json.dumps({"email_send": 9_999_999_999.0}), encoding="utf-8")
    assert (
        bridge_env.daemon.approvals.is_granted(
            "email_send", target="alice@example.com", chat_id=bridge_env.config.owner_id, task_id=1
        )
        is False
    )
    assert bridge_env.daemon.approvals.list_grants() == {}
    assert store.list_quarantined_files() == []
