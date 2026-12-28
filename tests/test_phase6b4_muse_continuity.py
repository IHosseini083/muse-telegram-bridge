"""Tests for Phase 6B-4 (Item 11): Muse app continuity, /files library, and saved promotion."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import LRI, PDI, t
from tests.conftest import FAKE_BOT_USERNAME, FAKE_OWNER_ID, FAKE_STRANGER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "d" * 32


def _set_lang(env: BridgeEnv, lang: str) -> None:
    env.gateway.language.set_mode(lang)


def _cmd_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    from_id: int = FAKE_OWNER_ID,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": from_id},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": cmd_len}],
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": update_id, "message": msg}


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    from_id: int = FAKE_OWNER_ID,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
    thread_id: int | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
        "text": "card",
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": from_id},
            "data": data,
            "message": msg,
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [
        b["callback_data"]
        for row in markup.get("inline_keyboard", [])
        for b in row
        if "callback_data" in b
    ]


def _btn_urls(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["url"] for row in markup.get("inline_keyboard", []) for b in row if "url" in b]


def test_muse_sync_cli_fences_and_tabs(bridge_env: BridgeEnv, tmp_path: Path) -> None:
    _set_lang(bridge_env, "en")
    parser = build_arg_parser(FAKE_OWNER_ID)

    # Empty state renders honest unsynced view + Allow-card boundary note.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/muse"))
    home = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert t("muse.home.unsynced", "en") in home["text"]
    assert "Muse app" in home["text"]
    assert "muse:tab:spaces:0" in _cb_datas(home)

    # muse-sync refuses sensitive path, http:// URL, and secrets.
    bad_etc = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["muse-sync", "--file", "/etc/passwd"])
    )
    assert bad_etc["ok"] is False

    safe_dir = bridge_env.store.paths.exports_dir
    safe_dir.mkdir(parents=True, exist_ok=True)
    http_file = safe_dir / "bad_url.json"
    http_file.write_text(
        json.dumps({"spaces": [{"id": "s1", "title": "Bad", "url": "http://example.com"}]}),
        encoding="utf-8",
    )
    bad_url = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["muse-sync", "--file", str(http_file)])
    )
    assert bad_url["ok"] is False

    sec_file = safe_dir / "bad_sec.json"
    sec_file.write_text(
        json.dumps({"spaces": [{"id": "s1", "title": _FAKE_SECRET}]}), encoding="utf-8"
    )
    bad_sec = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["muse-sync", "--file", str(sec_file)])
    )
    assert bad_sec["ok"] is False and bad_sec.get("secret_blocked") is True

    # Valid sync + upsert + status.
    good_file = safe_dir / "sync.json"
    good_file.write_text(
        json.dumps(
            {
                "spaces": [
                    {
                        "id": "sp1",
                        "title": "Research",
                        "summary": "Notes",
                        "url": "https://app.example/space/sp1",
                    }
                ],
                "goals": [
                    {
                        "id": "g1",
                        "title": "Ship v2",
                        "status": "active",
                        "progress": "80%",
                        "url": "https://app.example/goal/g1",
                    }
                ],
                "artifacts": [
                    {
                        "id": "a1",
                        "title": "Roadmap PDF",
                        "kind": "document",
                        "space": "Research",
                        "file_id": "FID-ART-1",
                        "url": "https://app.example/art/a1",
                    },
                    {
                        "id": "a2",
                        "title": "Cloud Doc",
                        "kind": "document",
                        "space": "Research",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    ok_sync = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["muse-sync", "--file", str(good_file)])
    )
    assert ok_sync["ok"] is True and ok_sync["spaces"] == 1 and ok_sync["artifacts"] == 2

    ok_up = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["muse-upsert", "--kind", "goal", "--id", "g2", "--title", "Docs"]),
    )
    assert ok_up["ok"] is True
    st = dispatch_cli(bridge_env.gateway, parser.parse_args(["muse-status"]))
    assert st["ok"] is True and st["goals"] == 2

    # Tabs render validated HTTPS URLs and artifact send buttons.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-ms", "muse:tab:spaces:0"))
    sp_msg = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "Research" in sp_msg["text"]
    assert "https://app.example/space/sp1" in _btn_urls(sp_msg)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-ma", "muse:tab:artifacts:0"))
    art_msg = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "muse:send:a1" in _cb_datas(art_msg)
    assert "muse:send:a2" in _cb_datas(art_msg)


def test_muse_artifact_send_paths_and_security(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    mc = bridge_env.daemon.commands.muse_continuity
    local_dir = bridge_env.store.paths.voice_dir
    local_dir.mkdir(parents=True, exist_ok=True)
    local_file = local_dir / "brief.txt"
    local_file.write_text("brief content", encoding="utf-8")

    mc.sync_snapshot(
        {
            "artifacts": [
                {"id": "afid", "title": "By File ID", "kind": "document", "file_id": "FID-123"},
                {"id": "aloc", "title": "Local Brief", "kind": "document", "path": str(local_file)},
                {"id": "abad", "title": "SSH Key", "kind": "document", "path": "~/.ssh/id_rsa"},
                {"id": "acld", "title": "Cloud Only", "kind": "document", "space": "Docs"},
            ]
        }
    )

    # 1) Direct file_id resend.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(1, "cb-a1", "muse:send:afid"))
    assert any(
        m == "sendDocument" and p.get("document") == "FID-123"
        for m, p in bridge_env.transport.calls
    )

    # 2) Path-fenced local upload records provenance.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-a2", "muse:send:aloc"))
    assert bridge_env.transport.uploads
    prov_map = mc.get_file_provenance_map()
    assert prov_map
    art_prov = next(iter(prov_map.values()))
    assert art_prov["source"] == "artifact"
    assert art_prov["workspace_path"] == "brief.txt"

    # 3) Sensitive path refused cleanly with zero uploads.
    bridge_env.transport.clear()
    bridge_env.transport.uploads.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-a3", "muse:send:abad"))
    assert bridge_env.transport.uploads == []
    assert any(
        m == "sendMessage" and t("muse.artifact.path_denied", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # 4) Cloud-only artifact queues worker fetch item.
    bridge_env.transport.clear()
    items = bridge_env.daemon.router.dispatch(_cb_update(4, "cb-a4", "muse:send:acld"))
    bridge_env.daemon.router.queue_items(items)
    inbox = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert inbox[-1]["type"] == "muse_send_artifact"
    assert inbox[-1]["muse_action"]["artifact_id"] == "acld"


def test_thread_continuity_link_and_handoff(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    parser = build_arg_parser(FAKE_OWNER_ID)
    bridge_env.store.record_topic(42, FAKE_OWNER_ID, name="Launch", status="open")

    # Unlinked thread reports honest unlinked status.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/muse thread 42"))
    unlinked = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert t("muse.thread.unlinked", "en") in unlinked["text"]
    assert _btn_urls(unlinked) == []

    # Invalid URL refused by CLI.
    bad = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["muse-link-thread", "--thread", "42", "--url", "http://bad.example"]),
    )
    assert bad["ok"] is False

    # Valid HTTPS link shows Open-in-Muse URL button.
    ok = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["muse-link-thread", "--thread", "42", "--url", "https://app.example/t/42"]
        ),
    )
    assert ok["ok"] is True
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-mt", "muse:thread:42"))
    linked = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "https://app.example/t/42" in _btn_urls(linked)

    # Hand off queues continue_in_app item.
    bridge_env.transport.clear()
    h_items = bridge_env.daemon.router.dispatch(_cb_update(3, "cb-mh", "muse:handoff:42"))
    bridge_env.daemon.router.queue_items(h_items)
    assert (
        bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)[-1]["type"] == "continue_in_app"
    )


def test_files_library_search_filter_provenance_and_detail(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    now_ts = time.time()
    bridge_env.store.record_topic(55, FAKE_OWNER_ID, name="Sprint", status="open")
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.sent_files,
        [
            {"ts": now_ts - 60, "file_id": "F-LEGACY", "kind": "document", "name": "legacy.pdf"},
            {
                "ts": now_ts - 30,
                "file_id": "F-PHOTO",
                "kind": "photo",
                "name": "architecture-diagram.png",
                "size": 2048,
                "caption": "نمودار معماری",
            },
        ],
    )
    parser = build_arg_parser(FAKE_OWNER_ID)
    res_fp = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            [
                "file-provenance",
                "--file-id",
                "F-PHOTO",
                "--source",
                "worker",
                "--workspace-path",
                "docs/arch.png",
                "--thread",
                "55",
                "--space",
                "Eng",
                "--url",
                "https://app.example/files/arch",
            ]
        ),
    )
    assert res_fp["ok"] is True

    # Unfiltered /files shows legacy + provenance row + info button.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/files"))
    all_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "legacy.pdf" in all_msg["text"]
    assert "docs/arch.png" in all_msg["text"]
    assert f"{LRI}Sprint{PDI}" in all_msg["text"]
    assert "file:info:0" in _cb_datas(all_msg)

    # Filtered /files type:photo + Persian query matches provenance photo only.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/files type:photo نمودار"))
    filt_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "architecture-diagram.png" in filt_msg["text"]
    assert "legacy.pdf" not in filt_msg["text"]
    assert "file:0" in _cb_datas(filt_msg)

    # file:info:0 shows detail card with validated HTTPS URL + resend.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-fi", "file:info:0"))
    detail = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "docs/arch.png" in detail["text"]
    assert "https://app.example/files/arch" in _btn_urls(detail)
    assert "file:0" in _cb_datas(detail)


def test_saved_promote_to_muse_and_group_fences_and_bilingual_smoke(
    bridge_env: BridgeEnv,
) -> None:
    _set_lang(bridge_env, "en")
    mc = bridge_env.daemon.commands.muse_continuity
    mc.sync_snapshot({"spaces": [{"id": "sp1", "title": "Notes"}]})
    bridge_env.store.update_list(
        bridge_env.store.paths.saved,
        lambda _c: [
            {"id": "sv1", "text": "Important takeaway", "ts": time.time()},
            {"id": "svsec", "text": _FAKE_SECRET, "ts": time.time()},
        ],
    )

    _body, rows = bridge_env.daemon.commands.history_cmds.render_saved_view("en")
    assert rows is not None
    assert "muse:sv:sv1" in [b["data"] for r in rows for b in r]

    # Promote to note queues saved_to_muse inbox item.
    bridge_env.transport.clear()
    note_items = bridge_env.daemon.router.dispatch(_cb_update(1, "cb-sn", "muse:svnote:sv1"))
    bridge_env.daemon.router.queue_items(note_items)
    last = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)[-1]
    assert last["type"] == "saved_to_muse"
    assert last["muse_action"]["action"] == "promote_note"

    # Promote to space via picker.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-sp", "muse:svspace:sv1"))
    picker = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "muse:svsp:sv1:sp1" in _cb_datas(picker)
    sp_items = bridge_env.daemon.router.dispatch(_cb_update(3, "cb-ss", "muse:svsp:sv1:sp1"))
    bridge_env.daemon.router.queue_items(sp_items)
    assert (
        bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)[-1]["muse_action"]["space_id"]
        == "sp1"
    )

    # Secret blocked cleanly.
    prev_n = len(bridge_env.store.read_jsonl(bridge_env.store.paths.inbox))
    sec_items = bridge_env.daemon.router.dispatch(_cb_update(4, "cb-sec", "muse:svnote:svsec"))
    bridge_env.daemon.router.queue_items(sec_items)
    assert len(bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)) == prev_n

    # Group fences block /muse & muse: callbacks; strangers get zero calls.
    group_id = -100777
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(5, 5, f"/muse@{FAKE_BOT_USERNAME}", chat_id=group_id, chat_type="supergroup")
    )
    bridge_env.daemon.router.dispatch(
        _cb_update(6, "cb-mg", "muse:home", chat_id=group_id, chat_type="supergroup")
    )
    assert not any(
        m == "sendMessage" and "Muse spaces" in str(p.get("text") or "")
        for m, p in bridge_env.transport.calls
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(7, "cb-str", "muse:home", from_id=FAKE_STRANGER_ID)
    )
    assert bridge_env.transport.calls == []

    # FA/EN smoke + malformed callback safety.
    for lang in ("fa", "en"):
        _set_lang(bridge_env, lang)
        h_body, _ = mc.render_home(lang)
        assert h_body
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_cb_update(10, f"cb-bad-{lang}", "muse:bogus:xyz"))
        assert any(
            m == "sendMessage" and t("callback.stale", lang) in p["text"]
            for m, p in bridge_env.transport.calls
        )


def test_muse_sync_partial_preserves_non_empty_sections(
    bridge_env: BridgeEnv, caplog: pytest.LogCaptureFixture
) -> None:
    """Partial sync with empty goals and non-empty spaces preserves goals and logs warning."""
    mc = bridge_env.daemon.commands.muse_continuity
    first = mc.sync_snapshot(
        {
            "spaces": [{"id": "sp1", "title": "Research"}],
            "goals": [
                {"id": "g1", "title": "Ship proxy fix", "status": "active"},
                {"id": "g2", "title": "Write docs", "status": "active"},
            ],
            "artifacts": [{"id": "a1", "title": "Report", "kind": "document"}],
        }
    )
    assert first["ok"] is True
    assert first["spaces"] == 1
    assert first["goals"] == 2
    assert first["artifacts"] == 1

    # Worker omits goals as [] while spaces are populated -> goals must be preserved.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        partial = mc.sync_snapshot(
            {
                "spaces": [
                    {"id": "sp1", "title": "Research"},
                    {"id": "sp2", "title": "Ops"},
                ],
                "goals": [],
                "artifacts": [{"id": "a1", "title": "Report", "kind": "document"}],
            }
        )
    assert partial["ok"] is True
    assert partial["spaces"] == 2
    assert partial["goals"] == 2
    assert partial["artifacts"] == 1
    state = mc.get_state()
    assert [g["id"] for g in state["goals"]] == ["g1", "g2"]
    assert any("muse_sync_partial" in rec.getMessage() for rec in caplog.records)

    # Explicit full clear (all sections empty) is still honored without partial warning.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        cleared = mc.sync_snapshot({"spaces": [], "goals": [], "artifacts": []})
    assert cleared["ok"] is True
    assert cleared["spaces"] == 0
    assert cleared["goals"] == 0
    assert cleared["artifacts"] == 0
    assert not any("muse_sync_partial" in rec.getMessage() for rec in caplog.records)
