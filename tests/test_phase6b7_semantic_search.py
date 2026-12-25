"""Tests for Phase 6B-7 (Item 14): stdlib-only local semantic search index."""

from __future__ import annotations

from typing import Any

from telegram_bridge.domain.semantic_search import LocalSemanticIndex
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from tests.conftest import FAKE_OWNER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "x" * 32


def _msg_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": chat_id, "type": chat_type},
            "text": text,
        },
    }


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 800,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": {
                "message_id": message_id,
                "chat": {"id": chat_id, "type": chat_type},
                "text": "find",
            },
        },
    }


def test_semantic_index_bilingual_synonyms_scopes_and_secret_exclusion(
    bridge_env: BridgeEnv,
) -> None:
    store = bridge_env.store
    store.append_jsonl_locked(
        store.paths.history,
        [
            {
                "ts": 100.0,
                "role": "user",
                "text": "Our rollout crashed after update",
                "message_id": 11,
            },
            {"ts": 110.0, "role": "assistant", "text": f"leak {_FAKE_SECRET}", "message_id": 12},
            {
                "ts": 120.0,
                "role": "assistant",
                "text": "Reminder: check morning alarm",
                "message_id": 13,
            },
        ],
    )
    store.update_list(
        store.paths.saved,
        lambda _c: [{"id": "s1", "text": "Python script to fix memory budget", "ts": 130.0}],
    )
    store.append_jsonl_locked(
        store.paths.sent_files,
        [
            {
                "ts": 140.0,
                "kind": "document",
                "name": "release-notes.pdf",
                "caption": "deployment guide",
                "file_id": "F1",
            }
        ],
    )

    idx = LocalSemanticIndex(store)
    built = idx.rebuild(force=True)
    # Secret doc MUST be excluded from index.
    assert built["doc_count"] == 4
    assert _FAKE_SECRET not in str(built)

    # Cross-language / synonym query matches even with zero overlapping substrings.
    fa_hits = idx.search("خطای انتشار", scope="all", limit=5)
    assert fa_hits
    assert fa_hits[0].source == "history"
    assert fa_hits[0].meta["message_id"] == 11

    # Scope filters isolate saved and files cleanly.
    saved_hits = idx.search("کد بودجه", scope="saved", limit=5)
    assert saved_hits and saved_hits[0].source == "saved" and saved_hits[0].ref_id == "s1"

    file_hits = idx.search("publish document", scope="files", limit=5)
    assert file_hits and file_hits[0].source == "files" and file_hits[0].ref_id == "0"

    # Rebuilding with unchanged fingerprint reuses cached index.
    cached = idx.rebuild(force=False)
    assert cached["built_at"] == built["built_at"]


def test_find_semantic_fallback_toggle_scope_callback_and_cli(bridge_env: BridgeEnv) -> None:
    bridge_env.daemon.language.set_mode("en")
    store = bridge_env.store
    store.append_jsonl_locked(
        store.paths.history,
        [
            {
                "ts": 200.0,
                "role": "assistant",
                "text": "Rollout guide for release day",
                "message_id": 21,
            },
            {"ts": 210.0, "role": "user", "text": "Exact needle phrase", "message_id": 22},
        ],
    )
    store.update_list(
        store.paths.saved,
        lambda _c: [{"id": "sv9", "text": "Deployment checklist notes", "ts": 220.0}],
    )

    # No exact substring match -> auto semantic fallback fires.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(1, 1, "/find publish"))
    msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "semantic" in msg["text"].lower()
    assert "Rollout guide" in msg["text"] or "Deployment checklist" in msg["text"]

    # Explicit ~ shorthand and scope cycling callback.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(2, 2, "/find ~deployment"))
    sem_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    scope_cb = next(
        b["callback_data"]
        for row in sem_msg["reply_markup"]["inline_keyboard"]
        for b in row
        if str(b.get("callback_data", "")).startswith("find:sem:")
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-sem-scope", scope_cb))
    edited = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "history" in str(edited["reply_markup"]).lower() or "semantic" in edited["text"].lower()

    # Exact hit view exposes 🧠 semantic toggle button.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(4, 4, "/find Exact needle"))
    exact_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    datas = [
        b["callback_data"]
        for row in exact_msg["reply_markup"]["inline_keyboard"]
        for b in row
        if "callback_data" in b
    ]
    assert any(d.startswith("find:sem:") for d in datas)

    # Private-only fence blocks find:sem: in groups.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(5, "cb-grp-sem", scope_cb, chat_id=-100777, chat_type="supergroup")
    )
    assert any(
        m == "answerCallbackQuery" and "private chat" in str(p.get("text") or "").lower()
        for m, p in bridge_env.transport.calls
    )

    # CLI semantic-search round-trip.
    parser = build_arg_parser(bridge_env.config.owner_id)
    res = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["semantic-search", "--query", "انتشار", "--scope", "saved", "--rebuild"]
        ),
    )
    assert res["ok"] is True
    assert any(h["source"] == "saved" for h in res["hits"])
