"""Phase 3B-2 regression tests: PII guard, CLI path fencing, HTTPS buttons, transport, CI, mode."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import SEND_METHODS
from telegram_bridge.domain.security import validate_cli_path
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.entrypoints.gateway_media import probe_video_metadata
from telegram_bridge.errors import ErrorClass, SecurityError
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.transport.client import (
    ALLOWED_API_METHODS,
    TelegramClient,
    validate_api_method_payload,
)
from tests.conftest import BridgeEnv

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PII_SCRIPT = _REPO_ROOT / "scripts" / "check_no_pii.py"
_CI_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "ci.yml"


class _DummyCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "99999:FAKE_SURROGATE_VALUE"

    def read_json_response(self, _response: Any) -> dict[str, Any]:
        return {"ok": True}


def _git_bin() -> str:
    return shutil.which("git") or "git"


def _run_git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        [_git_bin(), *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init")
    _run_git(repo_dir, "config", "user.name", "Test Bot")
    _run_git(repo_dir, "config", "user.email", "bot@example.invalid")


def _run_pii(
    cwd: Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    merged_env.pop("TG_PII_DENYLIST", None)
    if env:
        merged_env.update(env)
    return subprocess.run(  # noqa: S603
        [sys.executable, str(_PII_SCRIPT), *args],
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_bot_token() -> str:
    return "555" + "444" + "333" + ":" + "ABC" + "x" * 30


def _fake_neg_supergroup() -> str:
    return "-100" + "9" * 9


def _fake_neg_legacy_group() -> str:
    return "-9" + "8" * 8


def _fake_email() -> str:
    return "alice" + "@" + "corp-domain" + ".test"


def _fake_phone_intl() -> str:
    return "+98" + " " + "912" + " " + "345" + " " + "6789"


def _fake_phone_local() -> str:
    return "09" + "12" + "345" + "6789"


def _to_persian_digits(text: str) -> str:
    ascii_digits = "".join(str(i) for i in range(10))
    persian_digits = "".join(chr(0x06F0 + i) for i in range(10))
    return text.translate(str.maketrans(ascii_digits, persian_digits))


# ---------------------------------------------------------------------------
# Item 9: PII guard hardening
# ---------------------------------------------------------------------------


def test_pii_staged_scans_index_blob_not_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_temp_repo(repo)
    target = repo / "sample.txt"
    target.write_text(f"token={_fake_bot_token()}\n", encoding="utf-8")
    _run_git(repo, "add", "sample.txt")
    # Clean the working tree AFTER staging the secret.
    target.write_text("clean content\n", encoding="utf-8")

    wt_proc = _run_pii(repo)
    assert wt_proc.returncode == 0

    staged_proc = _run_pii(repo, "--staged")
    assert staged_proc.returncode == 1
    assert "bot_token" in staged_proc.stderr


def test_pii_history_mode_detects_removed_secret(tmp_path: Path) -> None:
    repo = tmp_path / "hist_repo"
    _init_temp_repo(repo)
    target = repo / "notes.txt"
    target.write_text(f"leaked={_fake_bot_token()}\n", encoding="utf-8")
    _run_git(repo, "add", "notes.txt")
    _run_git(repo, "commit", "-m", "add secret")

    target.write_text("clean now\n", encoding="utf-8")
    _run_git(repo, "add", "notes.txt")
    _run_git(repo, "commit", "-m", "remove secret")

    assert _run_pii(repo).returncode == 0
    hist_proc = _run_pii(repo, "--history")
    assert hist_proc.returncode == 1
    assert "bot_token" in hist_proc.stderr


def test_pii_filename_binary_patterns_and_denylist(tmp_path: Path) -> None:
    repo = tmp_path / "scan_repo"
    _init_temp_repo(repo)

    # Filename hits (group ID, email, denylist term)
    bad_name = repo / f"dump_{_fake_neg_supergroup()}.txt"
    bad_name.write_text("benign\n", encoding="utf-8")
    _run_git(repo, "add", bad_name.name)
    proc_fn = _run_pii(repo, "--staged")
    assert proc_fn.returncode == 1
    assert "filename:negative_group_id" in proc_fn.stderr
    _run_git(repo, "reset", "HEAD", "--", bad_name.name)
    bad_name.unlink()

    # Binary printable string hit
    bin_file = repo / "blob.bin"
    payload = b"\x00\x01\x02" + _fake_email().encode("utf-8") + b"\x00\xff"
    bin_file.write_bytes(payload)
    _run_git(repo, "add", bin_file.name)
    proc_bin = _run_pii(repo, "--staged")
    assert proc_bin.returncode == 1
    assert "binary:email" in proc_bin.stderr
    _run_git(repo, "reset", "HEAD", "--", bin_file.name)
    bin_file.unlink()

    # Patterns: group IDs, non-example email vs RFC 2606 allowed, phones, Persian digits
    cases = {
        "neg_super.txt": (_fake_neg_supergroup(), "negative_group_id"),
        "neg_legacy.txt": (_fake_neg_legacy_group(), "negative_group_id"),
        "email.txt": (_fake_email(), "email"),
        "phone_intl.txt": (_fake_phone_intl(), "phone"),
        "phone_local.txt": (_fake_phone_local(), "phone"),
        "fa_id.txt": (_to_persian_digits("44" + "55" + "66" + "778"), "persian_numeric_id"),
        "fa_grp.txt": (_to_persian_digits(_fake_neg_supergroup()), "persian_group_id"),
        "fa_phone.txt": (_to_persian_digits(_fake_phone_local()), "persian_phone"),
    }
    for fname, (content, rule) in cases.items():
        fp = repo / fname
        fp.write_text(content + "\n", encoding="utf-8")
        res = _run_pii(repo, fname)
        assert res.returncode == 1, f"expected {rule} hit for {fname}: {res.stderr}"
        assert rule in res.stderr

    # RFC 2606 example email is allowed
    ok_file = repo / "example_ok.txt"
    ok_file.write_text("contact user@example.com for docs\n", encoding="utf-8")
    assert _run_pii(repo, "example_ok.txt").returncode == 0

    # Mixed ASCII + Persian line does NOT double-report ASCII segment as persian_numeric_id
    ascii_ts = "17" + "60" + "000" + "001"
    (repo / "tests").mkdir(exist_ok=True)
    mixed_test = repo / "tests" / "mixed.txt"
    mixed_test.write_text(f"ts={ascii_ts} count=۵\n", encoding="utf-8")
    res_mixed = _run_pii(repo, "tests/mixed.txt")
    assert res_mixed.returncode == 0, res_mixed.stderr
    assert "persian_numeric_id" not in res_mixed.stderr

    # Private out-of-repo denylist via --denylist and TG_PII_DENYLIST (never echoes term)
    secret_term = "UltraPrivateHandleZ9"
    denylist_file = tmp_path / "private_denylist.txt"
    denylist_file.write_text(f"# comment\n{secret_term}\n", encoding="utf-8")
    deny_target = repo / "deny.txt"
    deny_target.write_text(f"mention {secret_term.lower()}\n", encoding="utf-8")

    res_flag = _run_pii(repo, "--denylist", str(denylist_file), "deny.txt")
    assert res_flag.returncode == 1
    assert "denylist" in res_flag.stderr
    assert secret_term.lower() not in res_flag.stderr.lower()

    res_env = _run_pii(repo, "deny.txt", env={"TG_PII_DENYLIST": str(denylist_file)})
    assert res_env.returncode == 1
    assert "denylist" in res_env.stderr
    assert secret_term.lower() not in res_env.stderr.lower()


# ---------------------------------------------------------------------------
# Item 10: CLI path fencing & strict HTTPS button URLs
# ---------------------------------------------------------------------------


def test_cli_path_fencing_blocks_traversal_symlinks_and_sensitive_paths(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    fake_home = tmp_path / "fake_home"
    workspace.mkdir()
    outside.mkdir()
    (fake_home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    cfg = replace(bridge_env.config, allowed_cli_roots=(workspace,))

    # Legitimate path inside workspace and exports_dir
    good = workspace / "report.txt"
    good.write_text("ok", encoding="utf-8")
    assert validate_cli_path(good, cfg, for_write=False, cwd=workspace) == good.resolve()

    export_good = bridge_env.store.paths.exports_dir / "out.txt"
    export_good.parent.mkdir(parents=True, exist_ok=True)
    assert validate_cli_path(export_good, cfg, for_write=True, cwd=workspace) == export_good

    # ../ traversal outside workspace
    with pytest.raises(SecurityError):
        validate_cli_path("../outside/secret.txt", cfg, for_write=False, cwd=workspace)

    # Symlink escape (file symlink & parent-dir symlink)
    outside_file = outside / "data.txt"
    outside_file.write_text("outside", encoding="utf-8")
    sym_file = workspace / "link.txt"
    sym_file.symlink_to(outside_file)
    with pytest.raises(SecurityError):
        validate_cli_path(sym_file, cfg, for_write=False, cwd=workspace)

    sym_dir = workspace / "link_dir"
    sym_dir.symlink_to(outside)
    with pytest.raises(SecurityError):
        validate_cli_path(sym_dir / "data.txt", cfg, for_write=False, cwd=workspace)

    # Unconditional denylist (even with allow_outside_workspace=True)
    env_file = workspace / ".env"
    env_file.write_text("KEY=1\n", encoding="utf-8")
    cfg_file = workspace / "config.local.json"
    cfg_file.write_text("{}\n", encoding="utf-8")
    rsa_file = workspace / "id_rsa"
    rsa_file.write_text("fake\n", encoding="utf-8")
    ssh_key = fake_home / ".ssh" / "id_ed25519"
    ssh_key.write_text("fake\n", encoding="utf-8")
    grants_file = bridge_env.store.paths.grants
    grants_file.write_text("{}\n", encoding="utf-8")

    sym_env = workspace / "innocent.txt"
    sym_env.symlink_to(env_file)

    for target in (
        env_file,
        cfg_file,
        rsa_file,
        sym_env,
        ssh_key,
        grants_file,
        Path("/etc/passwd"),
    ):
        with pytest.raises(SecurityError):
            validate_cli_path(
                target, cfg, for_write=False, allow_outside_workspace=True, cwd=workspace
            )


def test_cli_download_out_and_media_fencing(bridge_env: BridgeEnv, tmp_path: Path) -> None:
    exports = bridge_env.store.paths.exports_dir
    exports.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside_dir"
    outside.mkdir()

    downloaded: list[Path] = []

    def _fake_download(_file_id: str, out_path: Path) -> dict[str, Any]:
        downloaded.append(out_path)
        out_path.write_bytes(b"ok")
        return {"ok": True, "path": str(out_path), "bytes": 2}

    bridge_env.transport.download_file = _fake_download  # type: ignore[method-assign]
    gw = TelegramGateway(bridge_env.config, bridge_env.store, bridge_env.transport)
    parser = build_arg_parser(bridge_env.config.owner_id)

    # Outside allowed root -> rejected
    bad_out = outside / "dl.bin"
    res_out = dispatch_cli(
        gw, parser.parse_args(["download", "--file-id", "f1", "--out", str(bad_out)])
    )
    assert res_out["ok"] is False and res_out["error_class"] == ErrorClass.FORBIDDEN.value

    # Symlink target -> rejected
    sym_out = exports / "sym_dl.bin"
    sym_out.symlink_to(outside / "target.bin")
    res_sym = dispatch_cli(
        gw, parser.parse_args(["download", "--file-id", "f1", "--out", str(sym_out)])
    )
    assert res_sym["ok"] is False and res_sym["error_class"] == ErrorClass.FORBIDDEN.value

    # Denylisted target -> rejected even with --allow-outside-workspace
    deny_out = outside / "config.local.json"
    res_deny = dispatch_cli(
        gw,
        parser.parse_args(
            ["download", "--file-id", "f1", "--out", str(deny_out), "--allow-outside-workspace"]
        ),
    )
    assert res_deny["ok"] is False and res_deny["error_class"] == ErrorClass.FORBIDDEN.value

    # Fresh legitimate download inside exports_dir succeeds
    fresh = exports / "fresh.bin"
    res_ok = dispatch_cli(
        gw, parser.parse_args(["download", "--file-id", "f1", "--out", str(fresh)])
    )
    assert res_ok["ok"] is True
    assert fresh.exists()

    # Overwriting existing file without --overwrite refused; with --overwrite allowed
    res_no_ow = dispatch_cli(
        gw, parser.parse_args(["download", "--file-id", "f1", "--out", str(fresh)])
    )
    assert res_no_ow["ok"] is False and res_no_ow["error_class"] == ErrorClass.FORBIDDEN.value

    res_ow = dispatch_cli(
        gw, parser.parse_args(["download", "--file-id", "f1", "--out", str(fresh), "--overwrite"])
    )
    assert res_ow["ok"] is True

    # Legitimate code, document, and album inside exports_dir succeed
    code_file = exports / "hello.py"
    code_file.write_text("print('hi')\n", encoding="utf-8")
    doc_file = exports / "note.txt"
    doc_file.write_text("note", encoding="utf-8")
    owner = str(bridge_env.config.owner_id)
    assert dispatch_cli(gw, parser.parse_args(["code", "--chat", owner, "--path", str(code_file)]))[
        "ok"
    ]
    assert dispatch_cli(
        gw, parser.parse_args(["document", "--chat", owner, "--path", str(doc_file)])
    )["ok"]
    assert dispatch_cli(
        gw, parser.parse_args(["album", "--chat", owner, "--paths", str(doc_file)])
    )["ok"]


def test_build_keyboard_enforces_strict_https_urls() -> None:
    kb = build_keyboard([[{"text": "Docs", "url": "https://example.com/path?x=1"}]])
    assert kb["inline_keyboard"][0][0]["url"] == "https://example.com/path?x=1"

    for bad_url in (
        "http://example.com",
        "javascript:alert(1)",
        "https://user:pass@example.com",
        "https://@example.com",
        "https://example.com/a b",
        "https://example.com/\nfoo",
        "https://example.com/\x7f",
        "https:///nohost",
        "https://example.com:99999",
    ):
        with pytest.raises(SecurityError):
            build_keyboard([[{"text": "Bad", "url": bad_url}]])


# ---------------------------------------------------------------------------
# Item 11 remainder: ffprobe --, transport schemas, CI pins, archive 0600
# ---------------------------------------------------------------------------


def test_ffprobe_uses_double_dash_for_dash_prefixed_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dash_file = tmp_path / "-evil-option.mp4"
    dash_file.write_bytes(b"fake")
    captured: list[str] = []

    def _fake_which(name: str) -> str | None:
        return "/usr/bin/ffprobe" if name == "ffprobe" else None

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.extend(cmd)
        out = json.dumps(
            {
                "streams": [{"codec_type": "video", "width": 640, "height": 480}],
                "format": {"duration": "12.4"},
            }
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr("telegram_bridge.entrypoints.gateway_media.shutil.which", _fake_which)
    monkeypatch.setattr("telegram_bridge.entrypoints.gateway_media.subprocess.run", _fake_run)

    meta = probe_video_metadata(dash_file)
    assert meta == {"width": 640, "height": 480, "duration": 12}
    assert "--" in captured
    dd_idx = captured.index("--")
    assert captured[dd_idx + 1] == str(dash_file.resolve())


def test_transport_method_allowlist_covers_codebase_usage() -> None:
    valid_types = {"chat_id", "int", "number", "str", "bool", "mapping", "seq"}
    for method, schema in ALLOWED_API_METHODS.items():
        for field_name, field_type in schema.fields.items():
            assert field_type in valid_types, f"{method}.{field_name} has invalid type {field_type}"
        for req in schema.required:
            assert req in schema.fields, f"{method} missing required field {req} in fields"

    assert SEND_METHODS.issubset(ALLOWED_API_METHODS.keys())

    discovered: set[str] = set()
    for py_file in sorted((_REPO_ROOT / "telegram_bridge").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), str(py_file))
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr in ("call", "upload_file"):
                if (
                    node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    discovered.add(node.args[0].value)
            elif node.func.attr == "upload_album":
                discovered.add("sendMediaGroup")

    assert discovered, "AST walker should discover transport method calls"
    missing = sorted(discovered - ALLOWED_API_METHODS.keys())
    assert not missing, f"Transport methods missing from ALLOWED_API_METHODS: {missing}"


def test_transport_rejects_unknown_methods_and_bad_schemas_before_http(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = bridge_env.config.owner_id
    client = TelegramClient(bridge_env.config, bridge_env.store, _DummyCreds())
    monkeypatch.setattr(
        client, "_execute_json_request", lambda *_a, **_k: pytest.fail("HTTP must not run")
    )

    for method in ("setWebhook", "banChatMember"):
        res = client.call(method, {"chat_id": owner})
        assert res["ok"] is False and res["error_class"] == ErrorClass.FORBIDDEN.value
        assert "not allowed" in res["description"]

    # Unexpected key, missing required, wrong types (incl. bool for int)
    bad_calls: list[tuple[str, dict[str, Any]]] = [
        ("sendMessage", {"chat_id": owner, "text": "hi", "unknown_field": 1}),
        ("sendMessage", {"chat_id": owner}),
        ("sendMessage", {"chat_id": owner, "text": 123}),
        ("sendMessage", {"chat_id": owner, "text": "hi", "disable_notification": "yes"}),
        ("deleteMessage", {"chat_id": owner, "message_id": True}),
    ]
    for method, payload in bad_calls:
        res = client.call(method, payload)
        assert res["ok"] is False and res["error_class"] == ErrorClass.USER_INPUT.value

    doc = tmp_path / "ok.txt"
    doc.write_text("hello", encoding="utf-8")
    assert client.upload_file("unknownUpload", owner, "document", doc)["ok"] is False
    assert (
        client.upload_file("sendDocument", owner, "bad_field", doc)["error_class"]
        == ErrorClass.USER_INPUT.value
    )
    assert (
        client.upload_album(
            owner,
            [{"type": "document", "media": "attach://f0"}],
            [doc],
            {"unexpected_extra": 1},
        )["error_class"]
        == ErrorClass.USER_INPUT.value
    )

    # Valid calls pass schema validation and reach _execute_json_request.
    assert validate_api_method_payload("getMe", {}) is None
    assert validate_api_method_payload("sendMessage", {"chat_id": owner, "text": "hi"}) is None
    monkeypatch.setattr(client, "_execute_json_request", lambda *_a, **_k: {"ok": True})
    assert client.call("getMe", {})["ok"] is True
    assert client.call("sendMessage", {"chat_id": owner, "text": "hi"})["ok"] is True
    assert client.upload_file("sendDocument", owner, "document", doc)["ok"] is True
    assert (
        client.upload_album(owner, [{"type": "document", "media": "attach://f0"}], [doc])["ok"]
        is True
    )


def test_ci_workflow_actions_and_tools_are_pinned() -> None:
    text = _CI_WORKFLOW.read_text(encoding="utf-8")
    uses_lines = re.findall(r"^\s*uses:\s*([^\s#]+)", text, flags=re.MULTILINE)
    assert uses_lines, "expected uses: lines in ci.yml"
    for ref in uses_lines:
        assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref), f"unpinned action: {ref}"

    for tool in ("ruff", "mypy", "pytest"):
        assert re.search(rf"\b{tool}==[0-9]+\.[0-9]+\.[0-9]+\b", text), (
            f"tool {tool} is not exact-version pinned in ci.yml"
        )


def test_inbox_archive_created_with_mode_0600(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    state_dir = store.paths.state_dir
    archive = store.paths.inbox_archive
    state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(state_dir, 0o700)
    archive.unlink(missing_ok=True)

    old_umask = os.umask(0o002)
    try:
        store.append_inbox_detailed(
            [{"update_id": 1, "message_id": 1, "chat_id": bridge_env.config.owner_id, "text": "hi"}]
        )
        status, msgs = store.drain_inbox_locked(non_blocking=False)
        assert status == "drained" and len(msgs) == 1
        assert archive.is_file()
        assert stat.S_IMODE(archive.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)
