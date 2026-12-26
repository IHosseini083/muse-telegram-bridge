"""Comprehensive tests for Muse memory backup, schedule, restore, and security invariants."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.config import BridgeConfig, TelegramLimits
from telegram_bridge.domain.backup import (
    BACKUP_MAX_ENTRIES,
    BACKUP_MAX_FILE_BYTES,
    BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES,
    SecretHit,
    compute_next_due_ts,
    export_backup_zip,
    format_backup_timestamps,
    format_secret_hits,
    gregorian_to_jalali,
    import_backup_zip,
    list_stored_backups,
    prune_backups,
    verify_backup_zip,
)
from telegram_bridge.domain.commands_backup import parse_backup_schedule_intent
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FAKE_STRANGER_ID,
    BridgeEnv,
    FakeTransport,
)

# Fixed UTC timestamp: Saturday 2026-12-26 11:00 UTC == 14:30 Asia/Tehran == 1405-10-05.
_FIXED_TS = datetime(2026, 12, 26, 11, 0, 0, tzinfo=ZoneInfo("UTC")).timestamp()


def _write_file(root: Path, rel: str, content: str | bytes) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _populate_fake_home(home: Path, *, include_code: bool = False) -> None:
    # Vital root files
    _write_file(home, "MEMORY.md", "# Long-term memory\nRemember tea.\n")
    _write_file(home, "USER.md", "# User preferences\nLanguage: fa\n")
    _write_file(home, "IDENTITY.md", "# Identity\nMuse Demo\n")
    _write_file(home, "SOUL.md", "# Soul\nHelpful and concise.\n")
    _write_file(home, "AGENTS.md", "# Rules\nStay private.\n")
    _write_file(home, "TOOLS.md", "# Tools\nStandard.\n")
    _write_file(home, "PROACTIVE_PREFERENCES.md", "# Proactive\nQuiet hours.\n")
    # Memory tree
    _write_file(home, "memory/2026-12-26.md", "# Daily note\nBuilt backup.\n")
    _write_file(home, "memory/people/alice.md", "# Alice\nFriend.\n")
    _write_file(home, "memory/groups/team.md", "# Team\nProject.\n")
    _write_file(home, "memory/topics/arch.md", "# Arch\nStdlib only.\n")
    _write_file(home, "memory/ignore.txt", "non-markdown should be excluded\n")
    # Alignment
    _write_file(home, "dreams/alignment/derived/ALIGNMENT_SYNTHESIS.md", "# Synthesis\nAligned.\n")
    # Custom skills & connectors
    _write_file(home, "workspace/custom-skills/demo-skill/SKILL.md", "# Demo Skill\n")
    _write_file(home, "workspace/custom-skills/demo-skill/skill.yaml", "name: demo\n")
    _write_file(home, "workspace/custom-connectors/demo/CONNECTOR.md", "# Demo Conn\n")
    _write_file(home, "workspace/custom-connectors/demo/connector.yaml", "id: demo\n")
    if include_code:
        _write_file(home, "workspace/custom-skills/demo-skill/helper.py", "print('ok')\n")
        _write_file(home, "workspace/custom-connectors/demo/run.sh", "#!/bin/sh\necho ok\n")
        _write_file(home, "workspace/custom-connectors/demo/ui.js", "console.log('ok');\n")
    # Goals (vital GOAL.md vs full files/)
    _write_file(home, "workspace/goals/alpha/GOAL.md", "# Goal Alpha\n")
    _write_file(home, "workspace/goals/alpha/files/spec.md", "# Goal Alpha Spec\n")
    # Notes (full tier only)
    _write_file(home, "workspace/notes/idea.md", "# Idea Note\n")
    # Config allowlist (skills.yaml only, never blanket config/)
    _write_file(home, "config/skills.yaml", "enabled:\n  - demo\n")
    _write_file(home, "config/other.yaml", "private: true\n")
    # Denied items that must NEVER be exported
    _write_file(home, "config.local.json", '{"owner_id": 111111111}\n')
    _write_file(home, "workspace/custom-connectors/demo/state.json", '{"cursor": 9}\n')
    _write_file(home, "workspace/custom-connectors/demo/config.local.json", "{}\n")
    _write_file(home, ".env", "MODE=prod\n")
    _write_file(home, "workspace/custom-skills/demo-skill/.env.local", "X=1\n")
    _write_file(home, "workspace/custom-skills/demo-skill/my_secret.txt", "nope\n")
    _write_file(home, "workspace/custom-connectors/demo/cert.pem", "cert\n")
    _write_file(home, "workspace/custom-connectors/demo/priv.key", "key\n")
    _write_file(home, ".ssh/id_rsa", "not-real\n")
    _write_file(home, "workspace/custom-skills/demo-skill/__pycache__/x.pyc", b"\x00\x01")
    _write_file(home, "workspace/custom-skills/demo-skill/node_modules/a/index.js", "x")
    _write_file(home, "workspace/custom-skills/demo-skill/.git/HEAD", "ref: refs/heads/main\n")
    _write_file(home, "workspace/custom-skills/demo-skill/.venv/bin/python", b"bin")
    _write_file(home, "workspace/goals/alpha/files/photo.png", b"\x89PNG\r\n\x1a\n")
    _write_file(home, "workspace/notes/transcripts/chat.md", "transcript\n")
    _write_file(home, "memory/secrets/hidden.md", "hidden\n")


def _owner_msg(text: str, mid: int = 1, **extra: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": FAKE_OWNER_ID},
        "chat": {"id": FAKE_OWNER_ID, "type": "private"},
        "text": text,
    }
    msg.update(extra)
    return {"update_id": mid, "message": msg}


def _owner_cb(data: str, mid: int = 50, uid: int = 50) -> dict[str, Any]:
    return {
        "update_id": uid,
        "callback_query": {
            "id": f"cb_{uid}",
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": {"message_id": mid, "chat": {"id": FAKE_OWNER_ID, "type": "private"}},
        },
    }


def _extract_callback_data(transport: FakeTransport, prefix: str) -> list[str]:
    found: list[str] = []
    for method, payload in transport.calls:
        if method not in ("sendMessage", "editMessageText"):
            continue
        markup = payload.get("reply_markup")
        if not isinstance(markup, dict):
            continue
        for row in markup.get("inline_keyboard", []):
            for btn in row:
                cdata = str(btn.get("callback_data") or "")
                if cdata.startswith(prefix):
                    found.append(cdata)
    return found


def _build_synthetic_zip(
    path: Path,
    entries: dict[str, bytes],
    *,
    tier: str = "vital",
    tamper_manifest: dict[str, bytes] | None = None,
    skip_manifest_entries: set[str] | None = None,
    extra_unlisted: dict[str, bytes] | None = None,
    symlink_entry: str | None = None,
    duplicate_entry: tuple[str, bytes] | None = None,
    override_export_bytes: bytes | None = None,
) -> Path:
    all_entries = dict(entries)
    if "EXPORT.json" not in all_entries:
        all_entries["EXPORT.json"] = json.dumps(
            {
                "schema_version": 1,
                "tool": "muse-telegram-bridge",
                "tier": tier,
                "data_files_count": len(entries),
            }
        ).encode("utf-8")
    if "README.md" not in all_entries:
        all_entries["README.md"] = b"# Test backup\n"

    manifest_lines: list[str] = []
    for name in sorted(all_entries.keys()):
        if skip_manifest_entries and name in skip_manifest_entries:
            continue
        data = all_entries[name]
        manifest_lines.append(f"{hashlib.sha256(data).hexdigest()}  {len(data)}  {name}")
    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")

    if override_export_bytes is not None:
        all_entries["EXPORT.json"] = override_export_bytes
    if tamper_manifest:
        all_entries.update(tamper_manifest)
    if extra_unlisted:
        all_entries.update(extra_unlisted)

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in sorted(all_entries.items()):
            zf.writestr(name, data)
        zf.writestr("MANIFEST.sha256", manifest_bytes)
        if duplicate_entry is not None:
            zf.writestr(duplicate_entry[0], duplicate_entry[1])
        if symlink_entry is not None:
            sinfo = zipfile.ZipInfo(symlink_entry)
            sinfo.create_system = 3
            sinfo.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(sinfo, "/etc/passwd")
    return path


def _synthetic_secrets() -> dict[str, str]:
    """Build real-shape synthetic test strings dynamically so PII scanners stay clean."""
    jwt_hdr = "eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    jwt_pay = "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0"
    jwt_sig = "TJVA95OrM7E2cBab30RMHrHDcEfxjoYZgeFONFh7HgQ"
    return {
        "telegram_bot_token": "123456" + "789:" + "AAE" + "abcdefghij0123456789abcdefghijkl",
        "sk_api_key": "sk" + "-proj-" + "A1B2C3D4E5F6G7H8I9J0K1L2",
        "github_token": "gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8",
        "aws_access_key": "AK" + "IA" + "IOSFODNN7EXAMPLE",
        "private_key_block": "-----BEGIN " + "RSA PRIVATE KEY-----",
        "google_api_key": "AI" + "za" + "SyDummyKeyForUnitTestsOnly012345678",
        "jwt_token": f"{jwt_hdr}.{jwt_pay}.{jwt_sig}",
        "cloudflare_token": "cf" + "at_" + "abcdefghijklmnopqrstuvwxyz012345",
        "bearer_token": "Bearer " + "abcdef0123456789abcdef0123456789",
        "password_token_assignment": "password" + ": " + "UltraSecretValue123!",
        "proxy_link_vless": "vless" + "://11111111-1111-1111-1111-111111111111@example.com:443",
        "proxy_link_vmess": "vmess" + "://eyJhZGQiOiJleGFtcGxlLmNvbSJ9",
        "proxy_link_trojan": "trojan" + "://pass1234@example.com:443",
        "proxy_link_ss": "ss" + "://YWVzLTI1Ni1nY206cGFzcw@example.com:8388",
        "gitlab_token": "gl" + "pat-" + "A1B2C3D4E5F6G7H8I9J0",
        "slack_token": "xo" + "xb-" + "123456789" + "-" + "987654321" + "-" + "AbCdEfGhIjKlMnOp",
        "huggingface_token": "hf" + "_" + "aB1cD2eF3gH4iJ5kL6mN7oP8qR9sT0uV1w",
    }


def test_jalali_conversion_and_timestamp_formatting() -> None:
    assert gregorian_to_jalali(2024, 3, 20) == (1403, 1, 1)
    assert gregorian_to_jalali(2025, 3, 20) == (1403, 12, 30)  # leap year 1403
    assert gregorian_to_jalali(2026, 3, 21) == (1405, 1, 1)
    assert gregorian_to_jalali(2026, 12, 26) == (1405, 10, 5)
    info = format_backup_timestamps(_FIXED_TS, "Asia/Tehran")
    assert info.filename_stamp == "1405-10-05_2026-12-26-1430"
    assert info.jalali_iso == "1405-10-05"
    assert info.gregorian_iso == "2026-12-26 14:30"
    assert info.tz_name == "Asia/Tehran"
    assert info.utc_offset == "UTC+03:30"
    assert info.tz_label == "Asia/Tehran, UTC+03:30"
    assert "شنبه ۵ دی ۱۴۰۵" in info.jalali_human_fa
    assert "۱۴:۳۰" in info.jalali_human_fa
    assert "Asia/Tehran, UTC+03:30" in info.human_with_tz("fa")

    # Jalali day-boundary check: 2026-12-26 21:00 UTC is 1405-10-06 in Tehran vs 1405-10-05 in UTC.
    boundary_ts = datetime(2026, 12, 26, 21, 0, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    tehran_info = format_backup_timestamps(boundary_ts, "Asia/Tehran")
    utc_info = format_backup_timestamps(boundary_ts, "UTC")
    assert tehran_info.jalali_iso == "1405-10-06"
    assert tehran_info.utc_offset == "UTC+03:30"
    assert utc_info.jalali_iso == "1405-10-05"
    assert utc_info.utc_offset == "UTC+00:00"


def test_vital_vs_full_tiers_and_unconditional_denylist(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _populate_fake_home(home, include_code=False)
    # Also create a symlink inside memory/ pointing outside.
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (home / "memory" / "link.md").symlink_to(outside)

    vital = export_backup_zip(home, tier="vital", tz_name="Asia/Tehran", now_ts=_FIXED_TS)
    assert vital.ok and vital.path is not None
    with zipfile.ZipFile(vital.path, "r") as zf:
        vital_names = set(zf.namelist())
    assert "MEMORY.md" in vital_names
    assert "memory/2026-12-26.md" in vital_names
    assert "dreams/alignment/derived/ALIGNMENT_SYNTHESIS.md" in vital_names
    assert "workspace/custom-skills/demo-skill/SKILL.md" in vital_names
    assert "workspace/custom-connectors/demo/CONNECTOR.md" in vital_names
    assert "workspace/goals/alpha/GOAL.md" in vital_names
    assert "config/skills.yaml" in vital_names
    assert "SCHEDULES.md" in vital_names
    assert "EXPORT.json" in vital_names
    assert "MANIFEST.sha256" in vital_names
    # Full-only excluded from vital
    assert "workspace/goals/alpha/files/spec.md" not in vital_names
    assert "workspace/notes/idea.md" not in vital_names
    # Unconditional denylist excluded from vital
    for bad in (
        "config/other.yaml",
        "config.local.json",
        "workspace/custom-connectors/demo/state.json",
        "workspace/custom-connectors/demo/config.local.json",
        ".env",
        "workspace/custom-skills/demo-skill/.env.local",
        "workspace/custom-skills/demo-skill/my_secret.txt",
        "workspace/custom-connectors/demo/cert.pem",
        "workspace/custom-connectors/demo/priv.key",
        ".ssh/id_rsa",
        "workspace/custom-skills/demo-skill/__pycache__/x.pyc",
        "workspace/custom-skills/demo-skill/node_modules/a/index.js",
        "workspace/custom-skills/demo-skill/.git/HEAD",
        "workspace/custom-skills/demo-skill/.venv/bin/python",
        "memory/ignore.txt",
        "memory/link.md",
        "memory/secrets/hidden.md",
    ):
        assert bad not in vital_names, f"{bad} leaked into vital backup"

    full = export_backup_zip(home, tier="full", tz_name="Asia/Tehran", now_ts=_FIXED_TS + 60)
    assert full.ok and full.path is not None
    with zipfile.ZipFile(full.path, "r") as zf:
        full_names = set(zf.namelist())
    assert "workspace/goals/alpha/files/spec.md" in full_names
    assert "workspace/notes/idea.md" in full_names
    assert "workspace/goals/alpha/files/photo.png" not in full_names
    assert "workspace/notes/transcripts/chat.md" not in full_names
    assert "config.local.json" not in full_names
    assert "workspace/custom-connectors/demo/state.json" not in full_names


def test_full_telegram_round_trip_export_send_confirm_restore_verify(
    bridge_env: BridgeEnv, tmp_path: Path
) -> None:
    """End-to-end: /backup -> upload zip -> owner sends zip -> confirm -> import into fresh home."""
    src_home = bridge_env.config.muse_home
    _populate_fake_home(src_home, include_code=False)
    bridge_env.daemon.scheduler.add(
        _FIXED_TS + 7200,
        "Daily summary",
        created_tz="Asia/Tehran",
        recurrence="daily",
        recur_hour=9,
        recur_minute=0,
    )
    bridge_env.daemon.backup._clock = lambda: _FIXED_TS
    bridge_env.daemon.language.set_mode("fa")

    # 1. Owner runs /backup -> zip exported & uploaded via FakeTransport
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(_owner_msg("/backup", mid=1))
    assert out == []
    assert len(bridge_env.transport.uploads) == 1
    method, cid, field, zip_path, fields = bridge_env.transport.uploads[0]
    assert method == "sendDocument"
    assert cid == FAKE_OWNER_ID
    assert field == "document"
    assert zip_path.name == "muse-backup-1405-10-05_2026-12-26-1430.zip"
    assert "۱۴۰۵" in fields["caption"]
    assert "2026-12-26 14:30" in fields["caption"]
    assert "Asia/Tehran, UTC+03:30" in fields["caption"]
    assert "ضروری" in fields["caption"]
    assert "پاک" in fields["caption"]

    raw_zip = zip_path.read_bytes()
    with zipfile.ZipFile(zip_path, "r") as zf:
        assert "SCHEDULES.md" in zf.namelist()
        assert "Daily summary" in zf.read("SCHEDULES.md").decode("utf-8")

    # 2. Restore into a fresh fake destination home with one pre-existing MEMORY.md
    dst_home = tmp_path / "dst_home"
    _write_file(dst_home, "MEMORY.md", "# Old memory\n")
    dst_cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "dst_state",
        muse_home=dst_home,
        sync_bg=True,
    )
    dst_transport = FakeTransport()
    dst_transport.file_blobs["restore_fid_1"] = raw_zip
    dst_daemon = ListenerDaemon(dst_cfg, store=StateStore(dst_cfg), transport=dst_transport)
    dst_daemon.backup._clock = lambda: _FIXED_TS + 120
    dst_daemon.language.set_mode("fa")

    # Owner sends zip document -> bot verifies & prompts confirm/cancel; nothing written yet!
    doc_msg = _owner_msg(
        "",
        mid=10,
        document={
            "file_id": "restore_fid_1",
            "file_name": zip_path.name,
            "mime_type": "application/zip",
            "file_size": len(raw_zip),
        },
    )
    assert dst_daemon.router.dispatch(doc_msg) == []
    assert (dst_home / "MEMORY.md").read_text(encoding="utf-8") == "# Old memory\n"
    assert not (dst_home / "USER.md").exists()
    confirm_btns = _extract_callback_data(dst_transport, "bkp:rst_ok:")
    assert len(confirm_btns) == 1

    # Owner taps Confirm -> pre-import backup created, all files restored byte-for-byte
    dst_transport.clear()
    assert dst_daemon.router.dispatch(_owner_cb(confirm_btns[0], mid=11, uid=11)) == []
    assert (dst_home / "MEMORY.md").read_text(
        encoding="utf-8"
    ) == "# Long-term memory\nRemember tea.\n"
    assert (dst_home / "USER.md").read_text(
        encoding="utf-8"
    ) == "# User preferences\nLanguage: fa\n"
    assert (dst_home / "config/skills.yaml").read_text(encoding="utf-8") == "enabled:\n  - demo\n"
    # Archive metadata files must NEVER be written into home
    for meta in ("README.md", "EXPORT.json", "MANIFEST.sha256", "SCHEDULES.md"):
        assert not (dst_home / meta).exists()
    # Pre-import backup holds old MEMORY.md
    pre_dirs = list((dst_home / "workspace" / "backup").glob("pre-import-*"))
    assert len(pre_dirs) == 1
    assert (pre_dirs[0] / "MEMORY.md").read_text(encoding="utf-8") == "# Old memory\n"


def test_security_1_non_owner_and_group_isolation(bridge_env: BridgeEnv) -> None:
    """Owner-only firewall: strangers get 0 calls; groups never receive backup data."""
    _populate_fake_home(bridge_env.config.muse_home)
    bridge_env.transport.clear()
    stranger_doc = {
        "update_id": 90,
        "message": {
            "message_id": 90,
            "from": {"id": FAKE_STRANGER_ID},
            "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
            "document": {
                "file_id": "fid_s",
                "file_name": "muse-backup-1405-10-05-1200.zip",
                "mime_type": "application/zip",
            },
        },
    }
    assert bridge_env.daemon.router.dispatch(stranger_doc) == []
    assert bridge_env.transport.calls == []
    assert bridge_env.transport.uploads == []
    assert bridge_env.transport.downloads == []

    # Owner invoking /backup in a group -> blocked, zero uploads to group
    group_cmd = {
        "update_id": 91,
        "message": {
            "message_id": 91,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": -100777, "type": "supergroup", "title": "Team"},
            "text": f"/backup@{FAKE_BOT_USERNAME}",
            "entities": [
                {"type": "bot_command", "offset": 0, "length": len(f"/backup@{FAKE_BOT_USERNAME}")}
            ],
        },
    }
    assert bridge_env.daemon.router.dispatch(group_cmd) == []
    assert bridge_env.transport.uploads == []
    assert any(m == "sendMessage" for m, _ in bridge_env.transport.calls)


def test_security_2_code_files_require_second_explicit_confirmation(
    bridge_env: BridgeEnv, tmp_path: Path
) -> None:
    src = tmp_path / "src_code"
    _populate_fake_home(src, include_code=True)
    exp = export_backup_zip(src, tier="vital", tz_name="Asia/Tehran", now_ts=_FIXED_TS)
    assert exp.ok and exp.path is not None
    raw_zip = exp.path.read_bytes()

    dst = bridge_env.config.muse_home
    bridge_env.transport.file_blobs["code_zip"] = raw_zip
    now_box = [_FIXED_TS]
    bridge_env.daemon.backup._clock = lambda: now_box[0]

    # Case A: decline code files -> only non-code written
    bridge_env.transport.clear()
    doc_msg = _owner_msg(
        "",
        mid=20,
        document={"file_id": "code_zip", "file_name": exp.filename, "mime_type": "application/zip"},
    )
    bridge_env.daemon.router.dispatch(doc_msg)
    rst_ok = _extract_callback_data(bridge_env.transport, "bkp:rst_ok:")[0]
    tok = rst_ok.split(":")[-1]

    # Forged early bkp:rst_code_yes BEFORE first confirm MUST be rejected!
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_cb(f"bkp:rst_code_yes:{tok}", mid=21, uid=21))
    assert not (dst / "MEMORY.md").exists()
    assert not (dst / "workspace/custom-skills/demo-skill/helper.py").exists()

    # Tap first confirm -> prompts second confirm listing ALL code files, writes NOTHING yet!
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_cb(rst_ok, mid=22, uid=22))
    assert not (dst / "MEMORY.md").exists()
    edits = [p["text"] for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert any("helper.py" in txt and "run.sh" in txt and "ui.js" in txt for txt in edits)
    skip_btn = _extract_callback_data(bridge_env.transport, "bkp:rst_code_no:")[0]

    bridge_env.daemon.router.dispatch(_owner_cb(skip_btn, mid=23, uid=23))
    assert (dst / "MEMORY.md").exists()
    assert not (dst / "workspace/custom-skills/demo-skill/helper.py").exists()
    assert not (dst / "workspace/custom-connectors/demo/run.sh").exists()
    assert not (dst / "workspace/custom-connectors/demo/ui.js").exists()

    # Case B: accept second confirmation -> writes code files too
    now_box[0] += 5.0
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _owner_msg("", mid=30, document=doc_msg["message"]["document"])
    )
    rst_ok2 = _extract_callback_data(bridge_env.transport, "bkp:rst_ok:")[0]
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_cb(rst_ok2, mid=31, uid=31))
    inc_btn = _extract_callback_data(bridge_env.transport, "bkp:rst_code_yes:")[0]
    bridge_env.daemon.router.dispatch(_owner_cb(inc_btn, mid=32, uid=32))
    assert (dst / "workspace/custom-skills/demo-skill/helper.py").is_file()
    assert (dst / "workspace/custom-connectors/demo/run.sh").is_file()
    assert (dst / "workspace/custom-connectors/demo/ui.js").is_file()


def test_security_3_destination_symlink_escape_aborts_whole_import(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write_file(src, "MEMORY.md", "# Good\n")
    _write_file(src, "memory/note.md", "# Note\n")
    exp = export_backup_zip(src, now_ts=_FIXED_TS)
    assert exp.ok and exp.path is not None

    # Outside symlink dir
    dst = tmp_path / "dst"
    outside = tmp_path / "outside"
    dst.mkdir()
    outside.mkdir()
    (dst / "memory").symlink_to(outside)

    res = import_backup_zip(exp.path, dst, now_ts=_FIXED_TS)
    assert not res.ok
    assert res.error == "symlink_escape"
    assert not (dst / "MEMORY.md").exists()
    assert not (outside / "note.md").exists()

    # Inside symlink pointing to non-allowlisted target
    dst2 = tmp_path / "dst2"
    dst2.mkdir()
    non_allowed = _write_file(dst2, "config/other.yaml", "keep me\n")
    (dst2 / "MEMORY.md").symlink_to(non_allowed)
    res2 = import_backup_zip(exp.path, dst2, now_ts=_FIXED_TS)
    assert not res2.ok
    assert res2.error == "symlink_escape"
    assert non_allowed.read_text(encoding="utf-8") == "keep me\n"


def test_security_4_zip_limits_duplicates_bomb_and_symlink_entry(tmp_path: Path) -> None:
    # Duplicate entry names
    with pytest.warns(UserWarning, match="Duplicate name"):
        dup_zip = _build_synthetic_zip(
            tmp_path / "dup.zip",
            {"MEMORY.md": b"ok"},
            duplicate_entry=("MEMORY.md", b"evil"),
        )
    assert any("duplicate_entry" in p for p in verify_backup_zip(dup_zip).problems)

    # Symlink entry inside zip
    sym_zip = _build_synthetic_zip(
        tmp_path / "sym.zip",
        {"MEMORY.md": b"ok"},
        symlink_entry="memory/link.md",
    )
    assert any("symlink_entry" in p for p in verify_backup_zip(sym_zip).problems)

    # > 5000 entries
    many_zip = tmp_path / "many.zip"
    with zipfile.ZipFile(many_zip, "w", compression=zipfile.ZIP_STORED) as zf:
        for i in range(BACKUP_MAX_ENTRIES + 1):
            zf.writestr(f"memory/f{i}.md", b"x")
    assert any("entry_limit_exceeded" in p for p in verify_backup_zip(many_zip).problems)

    # > 10 MB single file
    big_zip = _build_synthetic_zip(
        tmp_path / "big.zip",
        {"MEMORY.md": b"a" * (BACKUP_MAX_FILE_BYTES + 1)},
    )
    assert any("file_too_large" in p for p in verify_backup_zip(big_zip).problems)

    # > 200 MB total uncompressed (21 x 10 MB)
    huge_zip = tmp_path / "huge.zip"
    chunk = b"z" * (BACKUP_MAX_FILE_BYTES)
    with zipfile.ZipFile(huge_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range((BACKUP_MAX_TOTAL_UNCOMPRESSED_BYTES // BACKUP_MAX_FILE_BYTES) + 1):
            zf.writestr(f"memory/part{i}.md", chunk)
    ver_huge = verify_backup_zip(huge_zip)
    assert not ver_huge.ok
    assert any(p in ("total_size_exceeded",) or "compression_ratio" in p for p in ver_huge.problems)

    # Compression ratio sanity check (> 100x on >= 64 KB)
    bomb_zip = _build_synthetic_zip(
        tmp_path / "bomb.zip",
        {"MEMORY.md": b"0" * (256 * 1024)},
    )
    assert any("compression_ratio_exceeded" in p for p in verify_backup_zip(bomb_zip).problems)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../MEMORY.md",
        "memory/../../etc/passwd",
        "/etc/passwd",
        "memory\\note.md",
        "MEMORY.md.evil",
        "config/secrets.yaml",
        "config/other.yaml",
        "memory_evil/note.md",
        "workspace/custom-connectors/x/state.json",
        "workspace/custom-connectors/x/config.local.json",
    ],
)
def test_security_5_exact_allowlist_and_unsafe_paths(tmp_path: Path, bad_path: str) -> None:
    zpath = _build_synthetic_zip(tmp_path / "bad_path.zip", {bad_path: b"x"})
    ver = verify_backup_zip(zpath)
    assert not ver.ok
    assert ver.problems


def test_security_6_secret_scan_all_patterns_export_and_import(tmp_path: Path) -> None:
    secrets_map = _synthetic_secrets()
    for pat_label, val in secrets_map.items():
        # Export abort: no partial zip, file+pattern only
        home = tmp_path / f"exp_{pat_label}"
        _write_file(home, "MEMORY.md", f"leak line: {val}\n")
        exp = export_backup_zip(home, now_ts=_FIXED_TS)
        assert not exp.ok, f"export failed to block {pat_label}"
        assert exp.secret_hits, f"missing hit metadata for {pat_label}"
        assert exp.secret_hits[0].file == "MEMORY.md"
        assert val not in str(exp)
        bdir = home / "workspace" / "backup"
        if bdir.exists():
            assert list(bdir.glob("*.zip")) == []

        # Import abort: zero writes, file+pattern only
        zpath = _build_synthetic_zip(
            tmp_path / f"imp_{pat_label}.zip", {"MEMORY.md": f"x {val}".encode()}
        )
        dst = tmp_path / f"dst_{pat_label}"
        imp = import_backup_zip(zpath, dst, now_ts=_FIXED_TS)
        assert not imp.ok, f"import failed to block {pat_label}"
        assert imp.secret_hits
        assert val not in str(imp)
        assert not (dst / "MEMORY.md").exists()


def test_security_7_manifest_covers_export_json_missing_extra_mismatch(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _write_file(src, "MEMORY.md", "# Memory\n")
    exp = export_backup_zip(src, now_ts=_FIXED_TS)
    assert exp.ok and exp.path is not None
    with zipfile.ZipFile(exp.path, "r") as zf:
        manifest = zf.read("MANIFEST.sha256").decode("utf-8")
    assert "  EXPORT.json\n" in manifest
    assert "  README.md\n" in manifest
    assert "  SCHEDULES.md\n" in manifest
    assert "  MEMORY.md\n" in manifest

    # Missing file
    miss_zip = tmp_path / "miss.zip"
    with zipfile.ZipFile(exp.path, "r") as zin, zipfile.ZipFile(miss_zip, "w") as zout:
        for info in zin.infolist():
            if info.filename != "MEMORY.md":
                zout.writestr(info, zin.read(info.filename))
    assert any("missing_file:MEMORY.md" in p for p in verify_backup_zip(miss_zip).problems)

    # Extra unlisted file
    extra_zip = _build_synthetic_zip(
        tmp_path / "extra.zip",
        {"MEMORY.md": b"ok"},
        extra_unlisted={"USER.md": b"sneaky"},
    )
    assert any("extra_file:USER.md" in p for p in verify_backup_zip(extra_zip).problems)

    # Mismatched data file hash
    tamper_data = _build_synthetic_zip(
        tmp_path / "tamper_data.zip",
        {"MEMORY.md": b"orig"},
        tamper_manifest={"MEMORY.md": b"mod!"},
    )
    assert any("hash_mismatch:MEMORY.md" in p for p in verify_backup_zip(tamper_data).problems)

    # Mismatched EXPORT.json hash
    tamper_export = _build_synthetic_zip(
        tmp_path / "tamper_export.zip",
        {"MEMORY.md": b"orig"},
        override_export_bytes=b'{"tier":"full","tampered":true}',
    )
    assert any("hash_mismatch:EXPORT.json" in p for p in verify_backup_zip(tamper_export).problems)


def test_security_8_atomic_export_and_import_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Import rollback on write failure
    src = tmp_path / "src"
    _write_file(src, "AGENTS.md", "# New Agents\n")
    _write_file(src, "MEMORY.md", "# New Memory\n")
    _write_file(src, "USER.md", "# Brand New User\n")
    exp = export_backup_zip(src, now_ts=_FIXED_TS)
    assert exp.ok and exp.path is not None

    dst = tmp_path / "dst"
    _write_file(dst, "AGENTS.md", "# Old Agents\n")
    _write_file(dst, "MEMORY.md", "# Old Memory\n")

    calls = [0]

    def _flaky_write(dest: Path, data: bytes) -> None:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("disk full simulated")
        dest.write_bytes(data)

    imp = import_backup_zip(exp.path, dst, now_ts=_FIXED_TS, write_file_fn=_flaky_write)
    assert not imp.ok
    assert imp.rolled_back is True
    assert (dst / "AGENTS.md").read_text(encoding="utf-8") == "# Old Agents\n"
    assert (dst / "MEMORY.md").read_text(encoding="utf-8") == "# Old Memory\n"
    assert not (dst / "USER.md").exists()
    assert imp.pre_import_dir is not None and (imp.pre_import_dir / "AGENTS.md").is_file()

    # Atomic export failure leaves no partial zip
    out_dir = tmp_path / "atomic_out"
    orig_replace = os.replace

    def _boom_replace(a: Any, b: Any) -> None:
        if str(b).endswith(".zip"):
            raise OSError("rename failed")
        orig_replace(a, b)

    monkeypatch.setattr(os, "replace", _boom_replace)
    failed_exp = export_backup_zip(src, output_dir=out_dir, now_ts=_FIXED_TS)
    assert not failed_exp.ok
    assert not list(out_dir.glob("*.zip"))
    assert not list(out_dir.glob("*.tmp.*"))


def test_security_9_coalescing_and_rate_limiting(bridge_env: BridgeEnv) -> None:
    _populate_fake_home(bridge_env.config.muse_home)
    svc = bridge_env.daemon.backup
    now_box = [_FIXED_TS]
    svc._clock = lambda: now_box[0]

    # Hold run lock -> second concurrent request coalesces with "already running" reply
    assert svc._run_lock.acquire(blocking=False)
    try:
        res_busy = svc.run_backup(FAKE_OWNER_ID, tier="vital", lang="fa")
    finally:
        svc._run_lock.release()
    assert not res_busy.ok
    assert res_busy.coalesced is True
    assert any(
        "در حال اجرا" in p.get("text", "")
        for m, p in bridge_env.transport.calls
        if m == "sendMessage"
    )

    # Coalesced call MUST NOT consume the rate-limit slot: res1 at the SAME timestamp succeeds,
    # and rapid sequential res2 at the same timestamp is rate-limited.
    bridge_env.transport.clear()
    res1 = svc.run_backup(FAKE_OWNER_ID, tier="vital", lang="en")
    assert res1.ok
    res2 = svc.run_backup(FAKE_OWNER_ID, tier="vital", lang="en")
    assert not res2.ok
    assert res2.rate_limited is True

    # Telegram 429 retry_after persisted cooldown
    now_box[0] += 10.0
    orig_upload = bridge_env.transport.upload_file

    def _rl_upload(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "error_code": 429, "parameters": {"retry_after": 30}}

    bridge_env.transport.upload_file = _rl_upload  # type: ignore[method-assign]
    bridge_env.daemon.commands._send_media_fn = None
    svc._send_media = None
    try:
        res_429 = svc.run_backup(FAKE_OWNER_ID, tier="vital", lang="en")
    finally:
        bridge_env.transport.upload_file = orig_upload  # type: ignore[method-assign]
    assert not res_429.ok
    assert svc.run_backup(
        FAKE_OWNER_ID, tier="vital", lang="en", now_ts=now_box[0] + 5.0
    ).rate_limited

    # Restore document path obeys per-chat rate limiting too (second upload at same ts blocked).
    now_box[0] += 40.0
    assert res1.export is not None and res1.export.path is not None
    raw_zip = res1.export.path.read_bytes()
    bridge_env.transport.file_blobs["rl_rst"] = raw_zip
    doc_payload = {
        "file_id": "rl_rst",
        "file_name": res1.export.filename,
        "mime_type": "application/zip",
        "file_size": len(raw_zip),
    }
    bridge_env.transport.clear()
    assert bridge_env.daemon.router.dispatch(_owner_msg("", mid=60, document=doc_payload)) == []
    assert len(bridge_env.transport.downloads) == 1
    bridge_env.transport.clear()
    assert bridge_env.daemon.router.dispatch(_owner_msg("", mid=61, document=doc_payload)) == []
    assert bridge_env.transport.downloads == []
    assert any(
        ("wait" in p.get("text", "").lower() or "صبر" in p.get("text", ""))
        for m, p in bridge_env.transport.calls
        if m == "sendMessage"
    )


def _incompressible_text(seed: str, lines: int = 80) -> str:
    return "\n".join(hashlib.sha256(f"{seed}:{i}".encode()).hexdigest() for i in range(lines))


def test_oversized_backup_offers_vital_and_split_delivery(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _write_file(home, "MEMORY.md", _incompressible_text("mem", 90))
    _write_file(home, "memory/a.md", _incompressible_text("a", 90))
    _write_file(home, "memory/b.md", _incompressible_text("b", 90))
    _write_file(home, "workspace/notes/big.md", _incompressible_text("big", 90))

    small_limits = TelegramLimits(upload_max_bytes=5500)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=home,
        sync_bg=True,
        limits=small_limits,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.backup._clock = lambda: _FIXED_TS
    daemon.backup._sleep = lambda _s: None
    daemon.language.set_mode("fa")

    daemon.router.dispatch(_owner_msg("/backup full", mid=1))
    assert transport.uploads == []
    assert _extract_callback_data(transport, "bkp:run:vital") == ["bkp:run:vital"]
    split_btns = _extract_callback_data(transport, "bkp:split:")
    assert len(split_btns) == 1

    # Tap split button -> sends multiple valid independently-verifiable sub-zips
    # Verify inside upload_file hook before the temporary split_dir is cleaned up.
    seen_verified: list[bool] = []
    orig_upload = transport.upload_file

    def _capture_upload(
        method: str,
        chat_id: int | str,
        field_name: str,
        file_path: Path,
        fields: Any = None,
        **kw: Any,
    ) -> dict[str, Any]:
        seen_verified.append(verify_backup_zip(file_path).ok)
        return orig_upload(method, chat_id, field_name, file_path, fields, **kw)

    transport.upload_file = _capture_upload  # type: ignore[method-assign]
    daemon.commands._send_media_fn = None
    daemon.backup._send_media = None
    daemon.router.dispatch(_owner_cb(split_btns[0], mid=2, uid=2))
    assert len(seen_verified) >= 2
    assert all(seen_verified)


def test_scheduling_restart_missed_runs_prune_notify_only_and_secret_abort_non_loop(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    _populate_fake_home(home)
    state_dir = tmp_path / "state"
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=state_dir,
        muse_home=home,
        sync_bg=True,
    )
    t1 = FakeTransport()
    d1 = ListenerDaemon(cfg, store=StateStore(cfg), transport=t1)
    d1.language.set_mode("fa")

    # Configure interval 12h + keep_n=2 via /backup schedule
    d1.store.update_backup_settings(
        {
            "schedule_mode": "interval",
            "interval_hours": 12,
            "keep_n": 2,
            "schedule_armed_ts": _FIXED_TS,
            "last_success_ts": _FIXED_TS,
        }
    )

    # Restart daemon -> schedule survives from settings.json
    t2 = FakeTransport()
    d2 = ListenerDaemon(cfg, store=StateStore(cfg), transport=t2)
    d2.language.set_mode("fa")
    bcfg = d2.backup.get_config()
    assert bcfg["schedule_mode"] == "interval"
    assert bcfg["interval_hours"] == 12
    assert compute_next_due_ts(bcfg, now_ts=_FIXED_TS + 60) == pytest.approx(_FIXED_TS + 12 * 3600)

    # Not due yet -> 0 runs
    assert d2.backup.tick(_FIXED_TS + 11 * 3600) is False

    # Missed 40h while asleep -> runs ONCE with late notice, does NOT stack
    wake_ts = _FIXED_TS + 40 * 3600
    assert d2.backup.tick(wake_ts) is True
    assert len(t2.uploads) == 1
    assert "تأخیر" in t2.uploads[0][4]["caption"]
    assert d2.backup.tick(wake_ts + 10) is False
    assert len(t2.uploads) == 1

    # Notify-only mode replaces attachment with text notice
    t2.clear()
    d2.store.update_backup_settings({"send_zip": False})
    next_ts = wake_ts + 12 * 3600 + 5
    assert d2.backup.tick(next_ts) is True
    assert t2.uploads == []
    assert any("فقط اعلان" in p.get("text", "") for m, p in t2.calls if m == "sendMessage")

    # Keep-N pruning keeps newest and deletes older
    extra_ts = next_ts + 12 * 3600 + 5
    assert d2.backup.tick(extra_ts) is True
    assert len(list_stored_backups(home)) == 2
    assert prune_backups(home, 0)  # never deletes the newest even if passed 0
    assert len(list_stored_backups(home)) == 1

    # Secret-scan abort during scheduled run notifies owner ONCE and does NOT loop
    t2.clear()
    _write_file(home, "MEMORY.md", f"oops {_synthetic_secrets()['sk_api_key']}\n")
    abort_ts = extra_ts + 12 * 3600 + 5
    assert d2.backup.tick(abort_ts) is True
    assert any("الگوی راز" in p.get("text", "") for m, p in t2.calls if m == "sendMessage")
    assert all(_synthetic_secrets()["sk_api_key"] not in p.get("text", "") for _, p in t2.calls)
    # Next tick 60s later MUST NOT retry in a loop!
    assert d2.backup.tick(abort_ts + 60) is False


def test_backup_schedule_ui_custom_hours_nl_list_and_kill_switch(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    _populate_fake_home(bridge_env.config.muse_home)
    bridge_env.daemon.language.set_mode("fa")

    # NL schedule parser accuracy
    assert parse_backup_schedule_intent("هر ۱۲ ساعت بکاپ بفرست") is not None
    assert parse_backup_schedule_intent("backup every 6 hours") is not None
    assert parse_backup_schedule_intent("هر روز ساعت ۸:۳۰ بکاپ بگیر") is not None
    assert parse_backup_schedule_intent("هر جمعه ساعت ۳ بکاپ بفرست") is not None
    assert parse_backup_schedule_intent("بکاپ خودکار رو خاموش کن") is not None
    assert parse_backup_schedule_intent("دیروز بکاپ گرفتم چطور بود؟") is None
    assert parse_backup_schedule_intent("بکاپ چیست؟") is None

    # NL message proposes schedule + confirm button (does not mutate before confirm)
    bridge_env.transport.clear()
    assert bridge_env.daemon.router.dispatch(_owner_msg("هر ۱۲ ساعت بکاپ بفرست", mid=1)) == []
    assert bridge_env.daemon.backup.get_config()["schedule_mode"] == "off"
    nl_ok = _extract_callback_data(bridge_env.transport, "bkp:nl_ok:")[0]
    bridge_env.daemon.router.dispatch(_owner_cb(nl_ok, mid=2, uid=2))
    assert bridge_env.daemon.backup.get_config()["schedule_mode"] == "interval"
    assert bridge_env.daemon.backup.get_config()["interval_hours"] == 12

    # Custom hours flow via /backup schedule button -> typed Persian digits (no ForceReply)
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg("/backup schedule", mid=3))
    bridge_env.daemon.router.dispatch(_owner_cb("bkp:sch:custom", mid=4, uid=4))
    assert bridge_env.daemon.router.dispatch(_owner_msg("۱۸", mid=5)) == []
    assert bridge_env.daemon.backup.get_config()["interval_hours"] == 18

    # /backup list -> re-send & confirmed delete
    bridge_env.daemon.backup._clock = lambda: _FIXED_TS
    bridge_env.daemon.router.dispatch(_owner_msg("/backup", mid=6))
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg("/backup list", mid=7))
    del_ask = _extract_callback_data(bridge_env.transport, "bkp:del_ask:")[0]
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_cb(del_ask, mid=8, uid=8))
    del_ok = _extract_callback_data(bridge_env.transport, "bkp:del_ok:")[0]
    bridge_env.daemon.router.dispatch(_owner_cb(del_ok, mid=9, uid=9))
    assert list_stored_backups(bridge_env.config.muse_home) == []

    # Arbitrary non-backup zip falls through silently to normal document quick-menu
    arb_zip = bridge_env.config.state_dir.parent / "arbitrary.zip"
    with zipfile.ZipFile(arb_zip, "w") as zf:
        zf.writestr("hello.txt", b"world")
    bridge_env.transport.file_blobs["arb_fid"] = arb_zip.read_bytes()
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _owner_msg("", mid=10, document={"file_id": "arb_fid", "file_name": "arbitrary.zip"})
    )
    assert _extract_callback_data(bridge_env.transport, "qm:")  # normal quick-menu opened

    # Feature flag disabled & TG_NO_BACKUP=1 kill-switch disable cleanly
    bridge_env.store.update_backup_settings({"enabled": False})
    bridge_env.transport.clear()
    assert not bridge_env.daemon.backup.tick(_FIXED_TS + 999999)
    bridge_env.daemon.router.dispatch(_owner_msg("/backup", mid=11))
    assert bridge_env.transport.uploads == []
    bridge_env.store.update_backup_settings({"enabled": True})
    monkeypatch.setenv("TG_NO_BACKUP", "1")
    assert not bridge_env.daemon.backup.is_enabled()
    assert (
        compute_next_due_ts({"enabled": True, "schedule_mode": "interval"}, now_ts=_FIXED_TS)
        is None
    )


def test_daily_and_weekly_schedule_due_missed_and_abort_non_loop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _populate_fake_home(home)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.language.set_mode("fa")
    tz = ZoneInfo("Asia/Tehran")

    # Daily schedule at 03:00 Asia/Tehran armed on 2026-12-26 14:30.
    daemon.store.update_backup_settings(
        {
            "schedule_mode": "daily",
            "daily_time": "03:00",
            "schedule_armed_ts": _FIXED_TS,
            "last_scheduled_ts": 0.0,
            "last_abort_ts": 0.0,
            "last_abort_due_ts": 0.0,
        }
    )
    expected_daily_due = datetime(2026, 12, 27, 3, 0, 0, tzinfo=tz).timestamp()
    bcfg = daemon.backup.get_config()
    assert compute_next_due_ts(bcfg, now_ts=_FIXED_TS + 60) == pytest.approx(expected_daily_due)
    assert daemon.backup.tick(expected_daily_due - 60) is False

    # Wake 3 days late (2026-12-30 10:00) -> runs ONCE with late notice, does NOT stack.
    wake_daily = datetime(2026, 12, 30, 10, 0, 0, tzinfo=tz).timestamp()
    assert daemon.backup.tick(wake_daily) is True
    assert len(transport.uploads) == 1
    assert "تأخیر" in transport.uploads[0][4]["caption"]
    assert daemon.backup.tick(wake_daily + 60) is False
    assert len(transport.uploads) == 1
    next_daily = datetime(2026, 12, 31, 3, 0, 0, tzinfo=tz).timestamp()
    assert compute_next_due_ts(daemon.backup.get_config(), now_ts=wake_daily + 60) == pytest.approx(
        next_daily
    )

    # Overdue daily run that aborts on secret notifies ONCE and advances past wake (no loop).
    transport.clear()
    _write_file(home, "MEMORY.md", f"leak {_synthetic_secrets()['sk_api_key']}\n")
    abort_wake = datetime(2027, 1, 2, 9, 0, 0, tzinfo=tz).timestamp()
    assert daemon.backup.tick(abort_wake) is True
    assert any("الگوی راز" in p.get("text", "") for m, p in transport.calls if m == "sendMessage")
    assert all(
        _synthetic_secrets()["sk_api_key"] not in p.get("text", "") for _, p in transport.calls
    )
    assert daemon.backup.tick(abort_wake + 60) is False
    expected_after_abort = datetime(2027, 1, 3, 3, 0, 0, tzinfo=tz).timestamp()
    assert compute_next_due_ts(daemon.backup.get_config(), now_ts=abort_wake + 60) == pytest.approx(
        expected_after_abort
    )

    # Restore clean file and test weekly schedule (Friday == weekday 4, 03:00 Asia/Tehran).
    _write_file(home, "MEMORY.md", "# Clean memory\n")
    transport.clear()
    armed_weekly = datetime(2026, 12, 26, 14, 30, 0, tzinfo=tz).timestamp()  # Saturday
    daemon.store.update_backup_settings(
        {
            "schedule_mode": "weekly",
            "weekly_day": 4,  # Friday
            "weekly_time": "03:00",
            "schedule_armed_ts": armed_weekly,
            "last_scheduled_ts": 0.0,
            "last_abort_ts": 0.0,
            "last_abort_due_ts": 0.0,
        }
    )
    expected_fri_due = datetime(2027, 1, 1, 3, 0, 0, tzinfo=tz).timestamp()
    assert compute_next_due_ts(
        daemon.backup.get_config(), now_ts=armed_weekly + 60
    ) == pytest.approx(expected_fri_due)
    assert daemon.backup.tick(expected_fri_due - 60) is False

    # Wake 10 days after expected Friday (2027-01-11 10:00 Monday) -> runs ONCE with late notice.
    wake_weekly = datetime(2027, 1, 11, 10, 0, 0, tzinfo=tz).timestamp()
    assert daemon.backup.tick(wake_weekly) is True
    assert len(transport.uploads) == 1
    assert "تأخیر" in transport.uploads[0][4]["caption"]
    assert daemon.backup.tick(wake_weekly + 60) is False
    expected_next_fri = datetime(2027, 1, 15, 3, 0, 0, tzinfo=tz).timestamp()
    assert compute_next_due_ts(
        daemon.backup.get_config(), now_ts=wake_weekly + 60
    ) == pytest.approx(expected_next_fri)


def test_backup_routes_through_secret_guard_and_timezone_rules(tmp_path: Path) -> None:
    # 1. Shared SecretGuard proof: injected custom pattern blocks export & verify without leak.
    src = tmp_path / "src_guard"
    canary = "CUSTOM_CANARY_4829"
    _write_file(src, "MEMORY.md", f"note containing {canary}\n")
    custom_guard = SecretGuard(pattern=re.compile(r"CUSTOM_CANARY_\d{4}"))
    exp_blocked = export_backup_zip(src, now_ts=_FIXED_TS, secret_guard=custom_guard)
    assert not exp_blocked.ok
    assert exp_blocked.secret_hits
    assert exp_blocked.secret_hits[0].pattern == "custom_secret"
    assert canary not in str(exp_blocked)

    # Export clean with default guard, then verify with custom guard rejects it.
    exp_clean = export_backup_zip(src, now_ts=_FIXED_TS)
    assert exp_clean.ok and exp_clean.path is not None
    ver_blocked = verify_backup_zip(exp_clean.path, secret_guard=custom_guard)
    assert not ver_blocked.ok
    assert any("secret_hit:MEMORY.md:custom_secret" in p for p in ver_blocked.problems)
    assert canary not in str(ver_blocked)

    # 2. UTC fallback when owner timezone is unset (no silent hardcoded regional zone).
    utc_home = tmp_path / "utc_home"
    _populate_fake_home(utc_home)
    cfg_unset_tz = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="",
        state_dir=tmp_path / "utc_state",
        muse_home=utc_home,
        sync_bg=True,
    )
    t_utc = FakeTransport()
    d_utc = ListenerDaemon(cfg_unset_tz, store=StateStore(cfg_unset_tz), transport=t_utc)
    d_utc.backup._clock = lambda: _FIXED_TS
    d_utc.language.set_mode("fa")
    assert d_utc.backup.get_config()["timezone"] == "UTC"
    d_utc.router.dispatch(_owner_msg("/backup", mid=1))
    assert len(t_utc.uploads) == 1
    assert "UTC, UTC+00:00" in t_utc.uploads[0][4]["caption"]

    # 3. Interval schedules count elapsed UTC time and stay independent across zone changes.
    tz_home = tmp_path / "tz_home"
    _populate_fake_home(tz_home)
    cfg_tz = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "tz_state",
        muse_home=tz_home,
        sync_bg=True,
    )
    t_tz = FakeTransport()
    d_tz = ListenerDaemon(cfg_tz, store=StateStore(cfg_tz), transport=t_tz)
    d_tz.store.update_backup_settings(
        {
            "schedule_mode": "interval",
            "interval_hours": 12,
            "schedule_armed_ts": _FIXED_TS,
            "last_success_ts": _FIXED_TS,
        }
    )
    due_before = compute_next_due_ts(d_tz.backup.get_config(), now_ts=_FIXED_TS + 60)
    d_tz.store.update_settings({"timezone": "Europe/Berlin"})
    assert d_tz.backup.get_config()["timezone"] == "Europe/Berlin"
    due_after = compute_next_due_ts(d_tz.backup.get_config(), now_ts=_FIXED_TS + 60)
    assert due_before == pytest.approx(_FIXED_TS + 12 * 3600)
    assert due_after == pytest.approx(due_before)

    # 4. Daily schedule across Europe/Berlin DST spring-forward (2026-03-29) & fall-back (10-25).
    berlin = ZoneInfo("Europe/Berlin")
    spring_armed = datetime(2026, 3, 28, 0, 0, 0, tzinfo=berlin).timestamp()
    d_tz.store.update_backup_settings(
        {
            "schedule_mode": "daily",
            "daily_time": "03:30",
            "timezone": "Europe/Berlin",
            "schedule_armed_ts": spring_armed,
            "last_scheduled_ts": 0.0,
            "last_abort_ts": 0.0,
            "last_abort_due_ts": 0.0,
        }
    )
    expected_28 = datetime(2026, 3, 28, 3, 30, 0, tzinfo=berlin).timestamp()
    expected_29 = datetime(2026, 3, 29, 3, 30, 0, tzinfo=berlin).timestamp()
    expected_30 = datetime(2026, 3, 30, 3, 30, 0, tzinfo=berlin).timestamp()
    assert compute_next_due_ts(d_tz.backup.get_config(), now_ts=spring_armed) == pytest.approx(
        expected_28
    )
    assert d_tz.backup.tick(expected_28 + 1) is True
    assert d_tz.backup.tick(expected_28 + 60) is False
    assert compute_next_due_ts(d_tz.backup.get_config(), now_ts=expected_28 + 60) == pytest.approx(
        expected_29
    )
    assert format_backup_timestamps(expected_29, "Europe/Berlin").utc_offset == "UTC+02:00"
    assert d_tz.backup.tick(expected_29 + 1) is True
    assert d_tz.backup.tick(expected_29 + 60) is False
    assert compute_next_due_ts(d_tz.backup.get_config(), now_ts=expected_29 + 60) == pytest.approx(
        expected_30
    )

    fall_armed = datetime(2026, 10, 25, 0, 0, 0, tzinfo=berlin).timestamp()
    d_tz.store.update_backup_settings(
        {
            "schedule_mode": "daily",
            "daily_time": "02:30",
            "timezone": "Europe/Berlin",
            "schedule_armed_ts": fall_armed,
            "last_scheduled_ts": 0.0,
            "last_abort_ts": 0.0,
            "last_abort_due_ts": 0.0,
        }
    )
    expected_oct25 = datetime(2026, 10, 25, 2, 30, 0, tzinfo=berlin).timestamp()
    expected_oct26 = datetime(2026, 10, 26, 2, 30, 0, tzinfo=berlin).timestamp()
    assert compute_next_due_ts(d_tz.backup.get_config(), now_ts=fall_armed) == pytest.approx(
        expected_oct25
    )
    assert d_tz.backup.tick(expected_oct25 + 1) is True
    assert d_tz.backup.tick(expected_oct25 + 1800) is False
    assert d_tz.backup.tick(expected_oct25 + 3700) is False
    assert compute_next_due_ts(
        d_tz.backup.get_config(), now_ts=expected_oct25 + 3700
    ) == pytest.approx(expected_oct26)


def test_secret_scan_code_repro_detector_expressions_vs_real_secrets(tmp_path: Path) -> None:
    """Repro: (a) detector regexes & (b) ordinary code pass; (c) code token & (d) md secret fail."""
    clean_home = tmp_path / "repro_clean"
    conn = "workspace/custom-connectors/demo-bridge"
    # (a) Detector-regex source definitions
    _write_file(
        clean_home,
        f"{conn}/detector.py",
        "\n".join(
            [
                "import re",
                (
                    "BOT_RE = re.compile("
                    'r"(?<![A-Za-z0-9_-])\\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])")'
                ),
                'PROXY_RE = re.compile(r"vless' + '://[a-zA-Z0-9@.:-]+")',
                'PW_RE = re.compile(r"password\\s*[:=]\\s*\\S{8,}")',
                'PEM_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")',
                "",
            ]
        ),
    )
    # (b) Ordinary code variable assignments
    _write_file(
        clean_home,
        f"{conn}/handler.py",
        "\n".join(
            [
                "import os, urllib.parse",
                "def handle(updater, res, chat_id, tail, data, parsed, dyn_val, existing_var):",
                "    token = get_token()",
                "    token = updater.create_confirmation(res, chat_id=chat_id)",
                "    token = tail[2:].strip()",
                "    token = data[4:]",
                '    password = urllib.parse.unquote(parsed.password or "")',
                '    token = os.environ.get("BOT_TOKEN")',
                '    token = os.environ["BOT_TOKEN"]',
                "    token = existing_var",
                "    password = None",
                '    msg = f"token={dyn_val}"',
                '    placeholder = "<YOUR_PASSWORD>"',
                "    return token, password, msg, placeholder",
                "",
            ]
        ),
    )
    exp_clean = export_backup_zip(clean_home, tier="vital", now_ts=_FIXED_TS)
    assert exp_clean.ok, f"Unexpected false-positive secret hits: {exp_clean.secret_hits}"
    assert exp_clean.secret_hits == ()

    # (c) Hardcoded Telegram bot token in code MUST abort
    code_tok_home = tmp_path / "repro_code_tok"
    real_like_tok = _synthetic_secrets()["telegram_bot_token"]
    _write_file(code_tok_home, f"{conn}/leaked.py", f'BOT_TOK = "{real_like_tok}"\n')
    exp_c = export_backup_zip(code_tok_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_c.ok
    assert any(
        h.file == f"{conn}/leaked.py" and h.pattern == "telegram_bot_token"
        for h in exp_c.secret_hits
    )
    assert real_like_tok not in str(exp_c)

    # (d) Real secret assignment in markdown MUST abort
    md_home = tmp_path / "repro_md_secret"
    md_secret = "Ultra" + "Secret" + "Value123!"
    _write_file(md_home, "MEMORY.md", f"notes:\npassword: {md_secret}\n")
    exp_d = export_backup_zip(md_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_d.ok
    assert any(
        h.file == "MEMORY.md" and h.pattern == "password_token_assignment"
        for h in exp_d.secret_hits
    )
    assert md_secret not in str(exp_d)


def test_secret_scan_code_edge_cases_and_detector_file_no_allowlist(
    tmp_path: Path, bridge_env: BridgeEnv
) -> None:
    conn = "workspace/custom-connectors/custom.telegram-bot"

    # Placeholders and env-var assignments pass in code and markdown
    ok_home = tmp_path / "ok_edges"
    _write_file(
        ok_home,
        f"{conn}/cfg.py",
        "\n".join(
            [
                "import os",
                'p1 = "<YOUR_PASSWORD>"',
                'password = "..."',
                "password = None",
                'token = "[REDACTED]"',
                'api_key = "changeme"',
                't1 = os.environ["TOKEN"]',
                't2 = os.environ.get("TOKEN")',
                'k1 = os.getenv("API_KEY")',
                "cf_api_token = get_cloudflare_token_value()",
                "",
            ]
        ),
    )
    _write_file(
        ok_home,
        f"{conn}/env.sh",
        "\n".join(
            [
                "TOKEN=${MY_TOKEN}",
                "SECRET=$MY_SECRET",
                "API_KEY=process.env.API_KEY",
                "",
            ]
        ),
    )
    _write_file(
        ok_home,
        "MEMORY.md",
        "password: <YOUR_PASSWORD>\ntoken: [REDACTED]\nsecret: ...\n",
    )
    exp_ok = export_backup_zip(ok_home, tier="vital", now_ts=_FIXED_TS)
    assert exp_ok.ok, f"Unexpected hits on placeholders/env: {exp_ok.secret_hits}"

    # Quoted literal password in code aborts
    q_home = tmp_path / "quoted_pw"
    q_pw = "Hardcoded" + "Secret" + "123!"
    _write_file(q_home, f"{conn}/auth.py", f'password = "{q_pw}"\n')
    exp_q = export_backup_zip(q_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_q.ok
    assert any(h.pattern == "password_token_assignment" for h in exp_q.secret_hits)
    assert q_pw not in str(exp_q)

    # Single-quoted literal API key in code aborts
    sq_home = tmp_path / "single_quoted_key"
    sq_key = "real_" + "literal_" + "key_99"
    _write_file(sq_home, f"{conn}/auth.py", f"api_key = '{sq_key}'\n")
    exp_sq = export_backup_zip(sq_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_sq.ok
    assert any(h.pattern == "password_token_assignment" for h in exp_sq.secret_hits)
    assert sq_key not in str(exp_sq)

    # Bare high-entropy token in shell/code aborts
    bare_home = tmp_path / "bare_token"
    bare_tok = "Ab9xK2mP" + "qR7vLw4n" + "Z8yC"
    _write_file(bare_home, f"{conn}/run.sh", f"TOKEN={bare_tok}\n")
    exp_bare = export_backup_zip(bare_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_bare.ok
    assert any(h.pattern == "password_token_assignment" for h in exp_bare.secret_hits)
    assert bare_tok not in str(exp_bare)

    # Real token pasted into detector-named files MUST STILL abort (no path allowlisting)
    real_tok = _synthetic_secrets()["telegram_bot_token"]
    for det_rel in ("scripts/check_no_pii.py", "telegram_bridge/logging_utils.py"):
        det_home = tmp_path / f"det_{det_rel.replace('/', '_')}"
        _write_file(
            det_home,
            f"{conn}/{det_rel}",
            (
                "import re\n"
                'PAT = re.compile(r"\\d{6,15}:[A-Za-z0-9_-]{30,}")\n'
                f'LEAK = "{real_tok}"\n'
            ),
        )
        exp_det = export_backup_zip(det_home, tier="vital", now_ts=_FIXED_TS)
        assert not exp_det.ok, f"Detector path {det_rel} bypassed secret scan!"
        assert any(h.pattern == "telegram_bot_token" for h in exp_det.secret_hits)
        assert real_tok not in str(exp_det)

    # All concrete secret patterns remain at full strength inside .py code files
    secrets_map = _synthetic_secrets()
    for pat_label, val in secrets_map.items():
        if pat_label == "password_token_assignment":
            continue
        code_home = tmp_path / f"code_pat_{pat_label}"
        _write_file(code_home, f"{conn}/sample.py", f'VAL = "{val}"\n')
        exp_p = export_backup_zip(code_home, tier="vital", now_ts=_FIXED_TS)
        assert not exp_p.ok, f"Code scan missed {pat_label}"
        assert exp_p.secret_hits
        assert val not in str(exp_p)

    # Real-looking regex with embedded real token MUST NOT be masked (anti-evasion)
    evasion_home = tmp_path / "evasion"
    _write_file(
        evasion_home,
        f"{conn}/evil.py",
        f'import re\nR = re.compile(r"\\d+\\s+{real_tok}")\n',
    )
    exp_ev = export_backup_zip(evasion_home, tier="vital", now_ts=_FIXED_TS)
    assert not exp_ev.ok
    assert any(h.pattern == "telegram_bot_token" for h in exp_ev.secret_hits)

    # Abort report caps listed hits at 8 and shows total count (no values leaked)
    many_hits = [SecretHit(file=f"f{i}.py", pattern="sk_api_key", count=1) for i in range(12)]
    formatted = format_secret_hits(many_hits)
    assert formatted.count("f") == 8
    assert "total: 12" in formatted
    assert "+4" in formatted

    # Also verify total count surfaces in backup.secret_abort.export Telegram message
    many_home = bridge_env.config.muse_home
    for i in range(10):
        _write_file(many_home, f"memory/hit{i}.md", f"x {secrets_map['sk_api_key']}\n")
    bridge_env.daemon.language.set_mode("en")
    bridge_env.transport.clear()
    res = bridge_env.daemon.backup.run_backup(FAKE_OWNER_ID, tier="vital", lang="en")
    assert not res.ok and res.secret_aborted is True
    sent_texts = [
        p.get("text", "")
        for m, p in bridge_env.transport.calls
        if m in ("sendMessage", "editMessageText")
    ]
    assert any("10 hit(s)" in txt and "total: 10" in txt for txt in sent_texts)
    assert all(secrets_map["sk_api_key"] not in txt for txt in sent_texts)


def test_export_backup_clean_on_real_bridge_source_tree(tmp_path: Path) -> None:
    """Copy the bridge repo into a fake custom-connector dir and confirm vital export passes."""
    repo_root = Path(__file__).resolve().parent.parent
    fake_home = tmp_path / "real_repo_home"
    dest_root = fake_home / "workspace" / "custom-connectors" / "custom.telegram-bot"
    ignore = shutil.ignore_patterns(
        "__pycache__", "*.pyc", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".git"
    )
    for subdir in ("bin", "hooks", "scripts", "telegram_bridge", "tests"):
        src_dir = repo_root / subdir
        if src_dir.is_dir():
            shutil.copytree(src_dir, dest_root / subdir, ignore=ignore)
    for fname in ("connector.yaml", "CONNECTOR.md", "README.md", "pyproject.toml"):
        src_file = repo_root / fname
        if src_file.is_file():
            shutil.copy2(src_file, dest_root / fname)

    exp = export_backup_zip(fake_home, tier="vital", now_ts=_FIXED_TS)
    assert exp.ok, f"Real bridge repo backup aborted with: {exp.secret_hits}"
    assert exp.secret_hits == ()


def test_manual_backup_live_progress_ack_before_scan_and_real_stage_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    _populate_fake_home(home)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.language.set_mode("fa")
    now_box = [_FIXED_TS]
    daemon.backup._clock = lambda: now_box[0]

    import telegram_bridge.domain.backup as backup_mod

    orig_collect = backup_mod.collect_backup_files
    orig_write = backup_mod._write_zip_atomic
    events: list[str] = []

    def _spy_collect(muse_home: Path, tier: str = "vital") -> list[tuple[str, Path]]:
        # Ack message MUST already be sent before scanning begins.
        sends = [p.get("text", "") for m, p in transport.calls if m == "sendMessage"]
        assert any("در حال ساخت بکاپ" in txt for txt in sends), "ack not sent before scan"
        events.append("collect")
        now_box[0] += 3.0
        return orig_collect(muse_home, tier=tier)

    def _spy_write(target: Path, entries: Any) -> int:
        events.append("write_zip")
        now_box[0] += 5.0
        return orig_write(target, entries)

    monkeypatch.setattr(backup_mod, "collect_backup_files", _spy_collect)
    monkeypatch.setattr(backup_mod, "_write_zip_atomic", _spy_write)

    orig_upload = transport.upload_file

    def _spy_upload(
        method: str,
        chat_id: int | str,
        field_name: str,
        file_path: Path,
        fields: Any = None,
        **kw: Any,
    ) -> dict[str, Any]:
        events.append("upload")
        now_box[0] += 4.0
        return orig_upload(method, chat_id, field_name, file_path, fields, **kw)

    transport.upload_file = _spy_upload  # type: ignore[method-assign]
    daemon.commands._send_media_fn = None
    daemon.backup._send_media = None

    daemon.router.dispatch(_owner_msg("/backup", mid=10))
    assert events == ["collect", "write_zip", "upload"]

    ack_calls = [
        p
        for m, p in transport.calls
        if m == "sendMessage" and "در حال ساخت بکاپ" in p.get("text", "")
    ]
    assert len(ack_calls) == 1
    assert ack_calls[0].get("disable_notification") is True

    # Find the message_id assigned by FakeTransport (first sendMessage is 9001).
    edits = [p for m, p in transport.calls if m == "editMessageText"]
    assert len(edits) == 4
    msg_ids = {p["message_id"] for p in edits}
    assert len(msg_ids) == 1  # All progress edits hit the same ack message.
    texts = [str(p["text"]) for p in edits]
    assert "بررسی فایل‌ها و اسکن راز" in texts[0] and "0s" in texts[0]
    assert "فشرده‌سازی" in texts[1] and "3s" in texts[1]
    assert "ارسال به تلگرام" in texts[2] and "8s" in texts[2]
    assert "بکاپ ارسال شد" in texts[3] and "12s" in texts[3]
    assert all("%" not in txt for txt in texts)
    assert len(transport.uploads) == 1
    # Ensure uploading edit happened before upload_file and done edit happened after.
    assert daemon.backup.get_active_run() is None


def test_manual_backup_terminal_states_no_invented_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    import telegram_bridge.domain.backup as backup_mod

    # 1. Secret-scan abort: ack -> scanning -> secret abort (NO compressing, NO uploading).
    h1 = tmp_path / "h_secret"
    _write_file(h1, "MEMORY.md", f"leak {_synthetic_secrets()['sk_api_key']}\n")
    cfg1 = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "s_secret",
        muse_home=h1,
        sync_bg=True,
    )
    t1 = FakeTransport()
    d1 = ListenerDaemon(cfg1, store=StateStore(cfg1), transport=t1)
    d1.language.set_mode("fa")
    d1.router.dispatch(_owner_msg("/backup", mid=1))
    edits1 = [str(p["text"]) for m, p in t1.calls if m == "editMessageText"]
    assert any("بررسی فایل‌ها و اسکن راز" in txt for txt in edits1)
    assert any("الگوی راز" in txt for txt in edits1)
    assert all("فشرده‌سازی" not in txt and "ارسال به تلگرام" not in txt for txt in edits1)
    assert t1.uploads == []

    # 2. Export write failure: ack -> scanning -> compressing -> failed with no-partial note.
    h2 = tmp_path / "h_writefail"
    _populate_fake_home(h2)
    cfg2 = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "s_writefail",
        muse_home=h2,
        sync_bg=True,
    )
    t2 = FakeTransport()
    d2 = ListenerDaemon(cfg2, store=StateStore(cfg2), transport=t2)
    d2.language.set_mode("fa")
    orig_replace = os.replace

    def _boom_replace(a: Any, b: Any) -> None:
        if str(b).endswith(".zip"):
            raise OSError("disk full")
        orig_replace(a, b)

    monkeypatch.setattr(os, "replace", _boom_replace)
    d2.router.dispatch(_owner_msg("/backup", mid=2))
    monkeypatch.setattr(os, "replace", orig_replace)
    edits2 = [str(p["text"]) for m, p in t2.calls if m == "editMessageText"]
    assert any("فشرده‌سازی" in txt for txt in edits2)
    assert any("فایل ناقصی روی دیسک باقی نمانده" in txt for txt in edits2)
    assert all("ارسال به تلگرام" not in txt for txt in edits2)
    bdir = h2 / "workspace" / "backup"
    assert not list(bdir.glob("*.zip"))
    assert not list(bdir.glob("*.tmp.*"))

    # 3. Upload failure: ack -> scanning -> compressing -> uploading -> send_failed.
    h3 = tmp_path / "h_upfail"
    _populate_fake_home(h3)
    cfg3 = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "s_upfail",
        muse_home=h3,
        sync_bg=True,
    )
    t3 = FakeTransport()
    d3 = ListenerDaemon(cfg3, store=StateStore(cfg3), transport=t3)
    d3.language.set_mode("fa")
    d3.commands._send_media_fn = None
    d3.backup._send_media = None
    t3.upload_file = lambda *_a, **_k: {"ok": False, "error_class": "network_timeout"}  # type: ignore[method-assign]
    d3.router.dispatch(_owner_msg("/backup", mid=3))
    edits3 = [str(p["text"]) for m, p in t3.calls if m == "editMessageText"]
    assert any("ارسال به تلگرام" in txt for txt in edits3)
    assert any("ذخیره شد" in txt and "ناموفق" in txt for txt in edits3)

    # 4. Coalesced second /backup while first is paused inside scanning shows start time & stage.
    h4 = tmp_path / "h_coalesce"
    _populate_fake_home(h4)
    cfg4 = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "s_coalesce",
        muse_home=h4,
        sync_bg=True,
    )
    t4 = FakeTransport()
    d4 = ListenerDaemon(cfg4, store=StateStore(cfg4), transport=t4)
    d4.language.set_mode("fa")
    d4.backup._clock = lambda: _FIXED_TS

    entered = threading.Event()
    release = threading.Event()
    orig_collect = backup_mod.collect_backup_files

    def _blocking_collect(muse_home: Path, tier: str = "vital") -> list[tuple[str, Path]]:
        entered.set()
        release.wait(timeout=5.0)
        return orig_collect(muse_home, tier=tier)

    monkeypatch.setattr(backup_mod, "collect_backup_files", _blocking_collect)
    worker = threading.Thread(
        target=d4.backup.run_backup,
        args=(FAKE_OWNER_ID,),
        kwargs={"tier": "vital", "lang": "fa"},
    )
    worker.start()
    assert entered.wait(timeout=3.0)
    res_dup = d4.backup.run_backup(FAKE_OWNER_ID, tier="vital", lang="fa")
    release.set()
    worker.join(timeout=5.0)
    assert res_dup.coalesced is True
    dup_texts = [str(p.get("text", "")) for m, p in t4.calls if m == "sendMessage"]
    assert any(
        "بکاپ در حال انجام است" in txt and "بررسی فایل‌ها و اسکن راز" in txt for txt in dup_texts
    )
    assert any("شروع:" in txt and "۱۴:۳۰" in txt for txt in dup_texts)


def test_backup_status_subcommand_idle_running_and_reachability(
    bridge_env: BridgeEnv,
) -> None:
    _populate_fake_home(bridge_env.config.muse_home)
    svc = bridge_env.daemon.backup
    bridge_env.daemon.language.set_mode("fa")
    now_box = [_FIXED_TS]
    svc._clock = lambda: now_box[0]

    # 1. Idle before any backup + stale heartbeat.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg("/backup status", mid=1))
    txt1 = next(p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "آماده" in txt1
    assert "هنوز بکاپ موفقی ثبت نشده" in txt1
    assert "ضربان سرویس کهنه یا نامشخص است" in txt1
    assert _extract_callback_data(bridge_env.transport, "bkp:status") == ["bkp:status"]

    # 2. Running mid-stage (compressing with file count & elapsed 12s).
    svc._set_active_run(
        {
            "running": True,
            "stage": "compressing",
            "tier": "vital",
            "scheduled": False,
            "started_at": _FIXED_TS,
            "file_count": 17,
        }
    )
    now_box[0] = _FIXED_TS + 12.0
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg("/backup status", mid=2))
    txt2 = next(p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "فشرده‌سازی" in txt2 and "۱۷" in txt2 and "12s" in txt2
    svc._set_active_run(None)

    # 3. After backup completion + fresh loop_heartbeat poll ok.
    svc.run_backup(FAKE_OWNER_ID, tier="vital", lang="fa")
    bridge_env.store.touch_heartbeat(bridge_env.store.paths.loop_heartbeat, now=now_box[0] - 5.0)
    bridge_env.store.update_backup_settings({"schedule_mode": "interval", "interval_hours": 12})
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_cb("bkp:status", mid=2, uid=3))
    txt3 = next(p["text"] for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "آماده" in txt3
    assert "هر ۱۲ ساعت" in txt3
    assert "آخرین ارتباط موفق" in txt3
    assert "هنوز بکاپ موفقی ثبت نشده" not in txt3

    # 4. Degraded transport error surfaced honestly via daemon last_error.
    bridge_env.daemon.set_last_error("getUpdates (502): Bad Gateway", error_class="telegram_5xx")
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_owner_msg("/backup status", mid=4))
    txt4 = next(p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "502" in txt4
    bridge_env.daemon.set_last_error("", error_class="")

    # 5. Private-only fence blocks /backup status in groups.
    bridge_env.transport.clear()
    group_upd = {
        "update_id": 5,
        "message": {
            "message_id": 5,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": -100777, "type": "supergroup"},
            "text": f"/backup@{FAKE_BOT_USERNAME} status",
        },
    }
    bridge_env.daemon.router.dispatch(group_upd)
    assert all(
        "وضعیت بکاپ حافظه" not in str(p.get("text", ""))
        for m, p in bridge_env.transport.calls
        if m == "sendMessage"
    )


def test_backup_quiet_hours_manual_and_scheduled(tmp_path: Path) -> None:
    home = tmp_path / "home"
    _populate_fake_home(home)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.language.set_mode("fa")
    daemon.store.update_settings({"quiet": True, "quiet_from": "23:00", "quiet_to": "07:30"})
    tz = ZoneInfo("Asia/Tehran")

    # Inside quiet hours (02:00 Tehran): manual ack + manual upload + scheduled upload are silent.
    quiet_ts = datetime(2026, 12, 26, 2, 0, 0, tzinfo=tz).timestamp()
    daemon.backup._clock = lambda: quiet_ts
    daemon.router.dispatch(_owner_msg("/backup", mid=1))
    ack_q = [
        p
        for m, p in transport.calls
        if m == "sendMessage" and "در حال ساخت بکاپ" in p.get("text", "")
    ]
    assert ack_q and ack_q[0].get("disable_notification") is True
    assert transport.uploads[-1][4].get("disable_notification") is True

    transport.clear()
    daemon.backup.run_backup(FAKE_OWNER_ID, tier="vital", scheduled=True, now_ts=quiet_ts + 10.0)
    assert transport.uploads[-1][4].get("disable_notification") is True

    # Scheduled secret abort is also silent.
    transport.clear()
    _write_file(home, "MEMORY.md", f"leak {_synthetic_secrets()['sk_api_key']}\n")
    daemon.backup.run_backup(FAKE_OWNER_ID, tier="vital", scheduled=True, now_ts=quiet_ts + 20.0)
    abort_q = [
        p for m, p in transport.calls if m == "sendMessage" and "الگوی راز" in p.get("text", "")
    ]
    assert abort_q and abort_q[0].get("disable_notification") is True

    # Outside quiet hours (14:30 Tehran): ack is silent, document upload is NOT forced silent.
    _write_file(home, "MEMORY.md", "# Clean again\n")
    day_ts = datetime(2026, 12, 26, 14, 30, 0, tzinfo=tz).timestamp()
    daemon.backup._clock = lambda: day_ts
    transport.clear()
    daemon.router.dispatch(_owner_msg("/backup", mid=2))
    ack_d = [
        p
        for m, p in transport.calls
        if m == "sendMessage" and "در حال ساخت بکاپ" in p.get("text", "")
    ]
    assert ack_d and ack_d[0].get("disable_notification") is True
    assert transport.uploads[-1][4].get("disable_notification") is not True


def _make_pdf_bytes(raw_body: bytes, *, compressed_stream: bytes | None = None) -> bytes:
    import zlib

    parts = [b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n", raw_body, b"\n"]
    if compressed_stream is not None:
        zdata = zlib.compress(compressed_stream)
        parts.extend(
            [
                b"5 0 obj\n<< /Filter /FlateDecode /Length ",
                str(len(zdata)).encode("ascii"),
                b" >>\nstream\n",
                zdata,
                b"\nendstream\nendobj\n",
            ]
        )
    parts.append(b"xref\n0 2\n0000000000 65535 f \n0000000010 00000 n \n%%EOF\n")
    return b"".join(parts)


def _make_docx_bytes(xml_text: str) -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", xml_text.encode("utf-8"))
    return buf.getvalue()


def test_smart_scan_pdf_exam_refs_vs_ambiguous_exclude_vs_real_abort(tmp_path: Path) -> None:
    """PDF refs scan clean; context-free real shape excludes one PDF; context hit aborts."""
    # 1. Live exam PDF false-positive shape: \d{6}:[A-Za-z0-9_-]{32} scans completely clean.
    pdf_ref = "123456" + ":" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    clean_home = tmp_path / "pdf_clean"
    _write_file(clean_home, "MEMORY.md", "# Clean memory\n")
    _write_file(
        clean_home,
        "workspace/goals/exam/files/kvafaee-sample.pdf",
        _make_pdf_bytes(f"BT (Ref {pdf_ref}) Tj ET\n".encode("ascii")),
    )
    exp_clean = export_backup_zip(clean_home, tier="full", now_ts=_FIXED_TS)
    assert exp_clean.ok, f"PDF internal reference triggered false positive: {exp_clean.secret_hits}"
    assert exp_clean.secret_hits == ()
    assert exp_clean.excluded_files == ()
    assert exp_clean.path is not None
    with zipfile.ZipFile(exp_clean.path, "r") as zf:
        assert "workspace/goals/exam/files/kvafaee-sample.pdf" in zf.namelist()

    # 2. Ambiguous shape-only real-shape bot token inside PDF (no credential context):
    #    exclude ONLY that single PDF, finish backup, and report file + pattern + reason (fa/en).
    real_tok = _synthetic_secrets()["telegram_bot_token"]
    for lang, expected_phrase in (
        ("en", "without credential context"),
        ("fa", "بدون زمینه اعتبارنامه"),
    ):
        ex_home = tmp_path / f"pdf_exclude_{lang}"
        _write_file(ex_home, "MEMORY.md", "# Important memory stays backed up\n")
        _write_file(
            ex_home,
            "workspace/goals/exam/files/ambiguous.pdf",
            _make_pdf_bytes(b"q\n\x00" + real_tok.encode("ascii") + b"\x00\nQ\n"),
        )
        cfg = BridgeConfig(
            owner_id=FAKE_OWNER_ID,
            bot_username=FAKE_BOT_USERNAME,
            bot_id=FAKE_BOT_ID,
            timezone="Asia/Tehran",
            state_dir=tmp_path / f"st_ex_{lang}",
            muse_home=ex_home,
            sync_bg=True,
        )
        tr = FakeTransport()
        daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=tr)
        daemon.language.set_mode(lang)
        res = daemon.backup.run_backup(FAKE_OWNER_ID, tier="full", lang=lang, now_ts=_FIXED_TS)
        assert res.ok and res.export is not None and res.export.path is not None
        assert len(res.export.excluded_files) == 1
        ex_hit = res.export.excluded_files[0]
        assert ex_hit.file == "workspace/goals/exam/files/ambiguous.pdf"
        assert ex_hit.pattern == "telegram_bot_token"
        assert ex_hit.action == "exclude"
        assert ex_hit.reason == "binary_shape_no_context"
        with zipfile.ZipFile(res.export.path, "r") as zf:
            names = set(zf.namelist())
            assert "MEMORY.md" in names
            assert "workspace/goals/exam/files/ambiguous.pdf" not in names
            meta = json.loads(zf.read("EXPORT.json").decode("utf-8"))
            assert meta["excluded_files"][0]["file"] == ex_hit.file
            assert real_tok not in json.dumps(meta)
        caption = tr.uploads[-1][4]["caption"]
        assert "ambiguous.pdf" in caption
        assert "telegram_bot_token" in caption
        assert expected_phrase in caption
        assert real_tok not in caption

    # 3. Embedded real credential WITH context in raw PDF text MUST abort.
    raw_abort_home = tmp_path / "pdf_raw_abort"
    _write_file(
        raw_abort_home,
        "workspace/goals/exam/files/leaked.pdf",
        _make_pdf_bytes(f"BT (BOT_TOKEN={real_tok}) Tj ET\n".encode("ascii")),
    )
    exp_raw_abort = export_backup_zip(raw_abort_home, tier="full", now_ts=_FIXED_TS)
    assert not exp_raw_abort.ok
    assert any(
        h.pattern == "telegram_bot_token" and h.reason == "credential_context_in_binary"
        for h in exp_raw_abort.secret_hits
    )
    assert real_tok not in str(exp_raw_abort)

    # 4. Embedded real credential inside FlateDecode compressed PDF stream MUST abort.
    comp_home = tmp_path / "pdf_comp_abort"
    _write_file(
        comp_home,
        "workspace/goals/exam/files/compressed_leak.pdf",
        _make_pdf_bytes(
            b"BT (clean cover) Tj ET\n",
            compressed_stream=f"BT (token: {real_tok}) Tj ET\n".encode("ascii"),
        ),
    )
    exp_comp_abort = export_backup_zip(comp_home, tier="full", now_ts=_FIXED_TS)
    assert not exp_comp_abort.ok
    assert any(h.pattern == "telegram_bot_token" for h in exp_comp_abort.secret_hits)
    assert real_tok not in str(exp_comp_abort)

    # 5. Fake .pdf with plain UTF-8 text (no PDF magic) stays strictly scanned (no path trick).
    spoof_home = tmp_path / "pdf_spoof"
    _write_file(spoof_home, "workspace/goals/exam/files/fake.pdf", f"{real_tok}\n")
    exp_spoof = export_backup_zip(spoof_home, tier="full", now_ts=_FIXED_TS)
    assert not exp_spoof.ok
    assert any(h.pattern == "telegram_bot_token" for h in exp_spoof.secret_hits)


def test_smart_scan_benign_corpus_and_realistic_full_tree_vs_poisoned_patterns(
    tmp_path: Path,
) -> None:
    """Representative benign classes export clean; every named pattern still aborts."""
    # Benign realistic full tree
    benign = tmp_path / "benign_tree"
    _populate_fake_home(benign, include_code=True)
    # (1) PDF object references + short 6:32 refs
    _write_file(
        benign,
        "workspace/goals/alpha/files/exam.pdf",
        _make_pdf_bytes(
            b"12345 0 obj\n<< /Length 20 >>\nendobj\n"
            + b"123456:"
            + b"abcdef0123456789abcdef0123456789\n"
            + b"99 0 R\n"
        ),
    )
    # (2) OpenXML .docx with clean prose & XML
    _write_file(
        benign,
        "workspace/goals/alpha/files/notes.docx",
        _make_docx_bytes(
            "<w:document><w:body><w:p><w:r><w:t>"
            "Meeting notes: password: &lt;YOUR_PASSWORD&gt; and Bearer your-access-token-here"
            "</w:t></w:r></w:p></w:body></w:document>"
        ),
    )
    # (3) Image-like binary with magic bytes & ASCII noise runs (direct guard check)
    guard = SecretGuard()
    png_noise = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"foo:123456" + b":abcdef0123456789abcdef01234567"
    )
    assert guard.scan_bytes_smart(png_noise, filename="sample.png") == []

    # (4) Code regex literals & ordinary assignments
    _write_file(
        benign,
        "workspace/custom-connectors/demo/scanner.py",
        "\n".join(
            [
                "import re",
                r'BOT_RE = re.compile(r"(?<![A-Za-z0-9_-])\d{8,15}:[A-Za-z0-9_-]{35}")',
                r'GH_RE = re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36}")',
                'cf_api_token = "YOUR_TOKEN_HERE"',
                'token = os.environ.get("API_TOKEN")',
                "",
            ]
        ),
    )
    # (5) Prose mentioning passwords/tokens, invalid JWT-like string, short wrong-shape tokens
    _write_file(
        benign,
        "workspace/notes/security-docs.md",
        "\n".join(
            [
                "# Auth Notes",
                "Use header: Authorization: Bearer your-access-token-here",
                "Set password: <YOUR_PASSWORD>",
                "Rotate token: [REDACTED]",
                "Example config: api_key: process.env.API_KEY",
                "Mask example: password: ****************",
                "Placeholder link: vless" + "://uuid@host:port",
                "Not a slack key: xoxb" + "-example-foo",
                "Not a github key: gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6",
                "Not a google key: AI" + "za" + "ShortRunOnly1234567890",
                "Not an hf key: hf" + "_" + "short0123456789abcde",
                "Not a jwt: eyJ"
                + "notjsonhere000"
                + ".eyJ"
                + "alsonotjson000"
                + ".AbCdEfGhIjKlMnOpQrStUv",
                # (6) UUIDs, SHA-256 hex hashes, timestamps, chat_id:message_id
                "uuid: 11111111-2222-3333-4444-555555555555",
                "sha256: " + "a1b2c3d4" * 8,
                "state_key: 123456789:42",
                "ts: 1798282800",
                "",
            ]
        ),
    )
    exp_benign = export_backup_zip(benign, tier="full", now_ts=_FIXED_TS)
    assert exp_benign.ok, f"Benign corpus hit false positive: {exp_benign.secret_hits}"
    assert exp_benign.secret_hits == ()
    assert exp_benign.excluded_files == ()

    # Office .docx containing real credential in embedded XML MUST abort.
    docx_leak = tmp_path / "docx_leak"
    sk_val = _synthetic_secrets()["sk_api_key"]
    _write_file(
        docx_leak,
        "workspace/goals/alpha/files/leaked.docx",
        _make_docx_bytes(f"<w:document><w:t>api_key = {sk_val}</w:t></w:document>"),
    )
    exp_docx = export_backup_zip(docx_leak, tier="full", now_ts=_FIXED_TS)
    assert not exp_docx.ok
    assert any(h.pattern == "sk_api_key" for h in exp_docx.secret_hits)
    assert sk_val not in str(exp_docx)

    # Poisoned tree per pattern: every single synthetic real-shape secret aborts with zero zip.
    for pat_label, val in _synthetic_secrets().items():
        p_home = tmp_path / f"poison_{pat_label}"
        _write_file(p_home, "MEMORY.md", f"poisoned line: {val}\n")
        exp_p = export_backup_zip(p_home, tier="vital", now_ts=_FIXED_TS)
        assert not exp_p.ok, f"Poisoned tree failed to abort on {pat_label}"
        assert exp_p.secret_hits, f"Missing secret hit metadata for {pat_label}"
        assert exp_p.secret_hits[0].file == "MEMORY.md"
        assert exp_p.secret_hits[0].reason
        assert val not in str(exp_p)
        bdir = p_home / "workspace" / "backup"
        assert not bdir.exists() or list(bdir.glob("*.zip")) == []


def test_backup_panel_all_actions_persistence_and_stale(tmp_path: Path) -> None:
    """Exercise backup panel callbacks, state transitions, restart persistence, and stale input."""
    home = tmp_path / "panel_home"
    _populate_fake_home(home)
    state_dir = tmp_path / "panel_state"
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=state_dir,
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.language.set_mode("fa")
    now_box = [_FIXED_TS]
    daemon.backup._clock = lambda: now_box[0]

    # 1. Create a real backup so last backup timestamp/tier/size are populated accurately.
    r1 = daemon.backup.run_backup(FAKE_OWNER_ID, tier="vital", lang="fa")
    assert r1.ok and r1.export is not None
    expected_size = f"{r1.export.zip_bytes}"
    assert int(expected_size) > 0

    # 2. Schedule panel shows real last backup (with size), timezone + offset, and off checkmark.
    transport.clear()
    daemon.router.dispatch(_owner_msg("/backup schedule", mid=1))
    sch_text = next(p["text"] for m, p in transport.calls if m == "sendMessage")
    assert "Asia/Tehran, UTC+03:30" in sch_text
    assert "B" in sch_text or "KB" in sch_text or "MB" in sch_text
    assert "خاموش" in sch_text

    # 3. Toggle tier -> full, send -> notify-only, keep -> 14, interval -> 12, custom -> 18,
    #    daily_pick -> daily 06:00, wk_day -> wk_d:4 -> wk_t:4:0900.
    daemon.router.dispatch(_owner_cb("bkp:sch:tier", mid=10, uid=10))
    assert daemon.backup.get_config()["tier"] == "full"
    # "Backup now" button must reflect stored full tier (NOT hardcoded vital).
    assert _extract_callback_data(transport, "bkp:run:")[-1] == "bkp:run:full"

    daemon.router.dispatch(_owner_cb("bkp:sch:send", mid=10, uid=11))
    assert daemon.backup.get_config()["send_zip"] is False
    daemon.router.dispatch(_owner_cb("bkp:sch:keep_pick", mid=10, uid=12))
    daemon.router.dispatch(_owner_cb("bkp:sch:keep:14", mid=10, uid=13))
    assert daemon.backup.get_config()["keep_n"] == 14
    daemon.router.dispatch(_owner_cb("bkp:sch:int:12", mid=10, uid=14))
    assert daemon.backup.get_config()["schedule_mode"] == "interval"
    assert daemon.backup.get_config()["interval_hours"] == 12

    # 4. 'message is not modified' on repeat edit MUST NOT emit duplicate sendMessage.
    orig_call = transport.call

    def _not_modified_call(
        method: str, payload: dict[str, Any] | None = None, **kw: Any
    ) -> dict[str, Any]:
        if method == "editMessageText":
            return {
                "ok": False,
                "error_code": 400,
                "description": "Bad Request: message is not modified",
            }
        return orig_call(method, payload, **kw)

    transport.call = _not_modified_call  # type: ignore[method-assign]
    transport.clear()
    daemon.router.dispatch(_owner_cb("bkp:sch:int:12", mid=10, uid=15))
    assert not any(m == "sendMessage" for m, _p in transport.calls)
    transport.call = orig_call  # type: ignore[method-assign]

    # 5. Double-tapping bkp:sch:custom clears keyboard on previous prompt; mode:cancel clears mode.
    transport.clear()
    daemon.router.dispatch(_owner_cb("bkp:sch:custom", mid=10, uid=16))
    first_prompt_id = daemon.store.read_dict(daemon.store.paths.modes)[str(FAKE_OWNER_ID)][
        "prompt_id"
    ]
    daemon.router.dispatch(_owner_cb("bkp:sch:custom", mid=10, uid=17))
    cleared_markups = [
        p
        for m, p in transport.calls
        if m == "editMessageReplyMarkup" and p.get("message_id") == first_prompt_id
    ]
    assert cleared_markups and cleared_markups[0]["reply_markup"]["inline_keyboard"] == []
    daemon.router.dispatch(_owner_cb("mode:cancel", mid=10, uid=18))
    assert str(FAKE_OWNER_ID) not in daemon.store.read_dict(daemon.store.paths.modes)

    # 6. Daily & weekly pickers show Persian digits in FA and persist across restart.
    transport.clear()
    daemon.router.dispatch(_owner_cb("bkp:sch:daily_pick", mid=10, uid=19))
    daily_edit = next(p for m, p in transport.calls if m == "editMessageText")
    daily_btn_texts = [
        btn["text"] for row in daily_edit["reply_markup"]["inline_keyboard"] for btn in row
    ]
    assert any("۰۳:۰۰" in txt for txt in daily_btn_texts)
    daemon.router.dispatch(_owner_cb("bkp:sch:daily:0600", mid=10, uid=20))
    assert daemon.backup.get_config()["schedule_mode"] == "daily"
    assert daemon.backup.get_config()["daily_time"] == "06:00"
    transport.clear()
    daemon.router.dispatch(_owner_cb("bkp:sch:wk_day", mid=10, uid=21))
    daemon.router.dispatch(_owner_cb("bkp:sch:wk_d:4", mid=10, uid=22))
    daemon.router.dispatch(_owner_cb("bkp:sch:wk_t:4:0900", mid=10, uid=23))
    assert daemon.backup.get_config()["schedule_mode"] == "weekly"
    assert daemon.backup.get_config()["weekly_day"] == 4
    assert daemon.backup.get_config()["weekly_time"] == "09:00"

    # Restart simulation: fresh ListenerDaemon reading same state_dir preserves all settings.
    t_restart = FakeTransport()
    d_restart = ListenerDaemon(cfg, store=StateStore(cfg), transport=t_restart)
    d_restart.language.set_mode("fa")
    d_restart.backup._clock = lambda: now_box[0]
    rcfg = d_restart.backup.get_config()
    assert rcfg["tier"] == "full"
    assert rcfg["send_zip"] is False
    assert rcfg["keep_n"] == 14
    assert rcfg["schedule_mode"] == "weekly"
    assert rcfg["weekly_day"] == 4 and rcfg["weekly_time"] == "09:00"

    # Timezone change updates displayed next_run timezone and offset.
    d_restart.store.update_settings({"timezone": "Europe/Berlin"})
    t_restart.clear()
    d_restart.router.dispatch(_owner_cb("bkp:sch:view", mid=10, uid=24))
    berlin_txt = next(p["text"] for m, p in t_restart.calls if m == "editMessageText")
    assert "Europe/Berlin" in berlin_txt
    assert "UTC+01:00" in berlin_txt or "UTC+02:00" in berlin_txt

    # Disabled state surfaces explicitly on schedule panel.
    d_restart.store.update_backup_settings({"enabled": False})
    t_restart.clear()
    d_restart.router.dispatch(_owner_cb("bkp:sch:view", mid=10, uid=25))
    dis_txt = next(p["text"] for m, p in t_restart.calls if m == "editMessageText")
    assert "غیرفعال" in dis_txt
    d_restart.store.update_backup_settings({"enabled": True})

    # 7. Pagination & page-preserving delete/cancel (7 stored backups -> 2 pages).
    for i in range(6):
        bpath = home / "workspace" / "backup" / f"muse-backup-1405-10-0{i + 1}-1000.zip"
        _build_synthetic_zip(bpath, {"MEMORY.md": b"# Mem\n"})
        os.utime(bpath, (_FIXED_TS - (i + 1) * 60, _FIXED_TS - (i + 1) * 60))
    t_restart.clear()
    d_restart.router.dispatch(_owner_msg("/backup list 2", mid=26))
    p2_txt = next(p["text"] for m, p in t_restart.calls if m == "sendMessage")
    assert "2/2" in p2_txt
    del_ask_p2 = _extract_callback_data(t_restart, "bkp:del_ask:")[0]
    assert del_ask_p2.endswith(":1")
    t_restart.clear()
    d_restart.router.dispatch(_owner_cb(del_ask_p2, mid=26, uid=27))
    assert "bkp:list:1" in _extract_callback_data(t_restart, "bkp:list:")
    del_ok_p2 = _extract_callback_data(t_restart, "bkp:del_ok:")[0]
    t_restart.clear()
    d_restart.router.dispatch(_owner_cb(del_ok_p2, mid=26, uid=28))
    assert any(m == "editMessageText" and "2/2" in p["text"] for m, p in t_restart.calls)

    # 8. send_split_backup error path includes partial_note and clears dangling markup.
    bad_zip = tmp_path / "missing_bad.zip"
    _build_synthetic_zip(bad_zip, {"MEMORY.md": b"bad"}, tamper_manifest={"MEMORY.md": b"tampered"})
    tok_split = d_restart.backup._record_oversized(bad_zip, "vital", now_box[0])
    t_restart.clear()
    assert (
        d_restart.backup.send_split_backup(FAKE_OWNER_ID, tok_split, "en", status_msg_id=77)
        is False
    )
    split_msgs = [p["text"] for m, p in t_restart.calls if m == "sendMessage"]
    assert split_msgs and "{partial_note}" not in split_msgs[0]
    assert any(
        m == "editMessageReplyMarkup"
        and p.get("message_id") == 77
        and p["reply_markup"]["inline_keyboard"] == []
        for m, p in t_restart.calls
    )

    # 9. Malformed / stale callbacks answer cleanly without raising or lying about cancellation.
    stale_cases = [
        "bkp:",
        "bkp:unknown",
        "bkp:list:abc",
        "bkp:list:-1",
        "bkp:send:",
        "bkp:del_ask:",
        "bkp:del_ok:",
        "bkp:split:",
        "bkp:nl_ok:",
        "bkp:nl_no:nonexistent",
        "bkp:rst_no:nonexistent",
        "bkp:rst_ok:",
        "bkp:rst_code_yes:",
        "bkp:rst_code_no:",
        "bkp:sch:int:999",
        "bkp:sch:daily:2599",
        "bkp:sch:wk_d:9",
        "bkp:sch:wk_t:0:ab",
        "bkp:sch:keep:0",
    ]
    for idx, bad_cb in enumerate(stale_cases, start=100):
        t_restart.clear()
        assert d_restart.router.dispatch(_owner_cb(bad_cb, mid=99, uid=idx)) == []
        out_texts = [
            str(p.get("text", ""))
            for m, p in t_restart.calls
            if m in ("sendMessage", "editMessageText")
        ]
        assert out_texts, f"stale callback {bad_cb} produced no user feedback"
        assert all("تغییر نکرد" not in txt for txt in out_texts)
        assert all("لغو شد" not in txt for txt in out_texts)


def test_backup_timezone_precedence_and_honest_utc_fallback(tmp_path: Path) -> None:
    """Verify strict precedence: user-set -> detected -> honest UTC fallback."""
    from telegram_bridge.domain.backup import resolve_backup_timezone

    # 1. Neither user-set nor detected -> honest UTC fallback.
    tz, src = resolve_backup_timezone({}, default_tz="")
    assert (tz, src) == ("UTC", "fallback")

    # 2. Detected beats UTC fallback.
    tz, src = resolve_backup_timezone({"detected_timezone": "Europe/Istanbul"}, default_tz="")
    assert (tz, src) == ("Europe/Istanbul", "detected")

    # 3. User-set beats detected.
    tz, src = resolve_backup_timezone(
        {"timezone": "Asia/Tehran", "detected_timezone": "Europe/Istanbul"},
        default_tz="Europe/London",
    )
    assert (tz, src) == ("Asia/Tehran", "user_set")

    # 4. Invalid user-set falls back cleanly to detected, then UTC fallback.
    tz, src = resolve_backup_timezone(
        {"timezone": "Invalid/Zone", "detected_timezone": "Asia/Dubai"}, default_tz=""
    )
    assert (tz, src) == ("Asia/Dubai", "detected")
    tz, src = resolve_backup_timezone({"timezone": "Invalid/Zone"}, default_tz="")
    assert (tz, src) == ("UTC", "fallback")

    # 5. Live daemon with unset timezone shows honest fallback indicator in caption & panel.
    home = tmp_path / "home_fb"
    _populate_fake_home(home, include_code=False)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="",
        state_dir=tmp_path / "state_fb",
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.backup._clock = lambda: _FIXED_TS
    daemon.store.update_settings({"language": "en"})

    transport.clear()
    daemon.router.dispatch(_owner_msg("/backup", mid=1))
    assert len(transport.uploads) == 1
    _m, _cid, _field, zip_path, fields = transport.uploads[0]
    assert zip_path.name == "muse-backup-1405-10-05_2026-12-26-1100.zip"
    assert "UTC, UTC+00:00" in fields["caption"]
    assert "fallback" in fields["caption"]

    # Schedule panel also shows honest fallback indicator.
    transport.clear()
    daemon.router.dispatch(_owner_msg("/backup schedule", mid=2))
    panel_txt = next(p["text"] for m, p in transport.calls if m == "sendMessage")
    assert "UTC, UTC+00:00" in panel_txt and "fallback" in panel_txt

    # 6. Once user explicitly sets UTC, fallback indicator disappears (honest user-set UTC).
    daemon.store.update_settings({"timezone": "UTC"})
    daemon.backup._clock = lambda: _FIXED_TS + 60.0
    transport.clear()
    daemon.router.dispatch(_owner_msg("/backup", mid=3))
    assert len(transport.uploads) == 1
    cap_explicit = transport.uploads[0][4]["caption"]
    assert "UTC, UTC+00:00" in cap_explicit
    assert "fallback" not in cap_explicit


def test_backup_dual_jalali_gregorian_filename_and_full_suffix(tmp_path: Path) -> None:
    """Dated backup filenames include both Jalali and Gregorian dates for vital and full tiers."""
    home = tmp_path / "home_dual"
    _populate_fake_home(home, include_code=False)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_dual",
        muse_home=home,
        sync_bg=True,
    )
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    daemon.backup._clock = lambda: _FIXED_TS

    daemon.router.dispatch(_owner_msg("/backup full", mid=1))
    assert len(transport.uploads) == 1
    zip_path = transport.uploads[0][3]
    assert zip_path.name == "muse-backup-1405-10-05_2026-12-26-1430-full.zip"
    assert "1405-10-05" in zip_path.name
    assert "2026-12-26" in zip_path.name
