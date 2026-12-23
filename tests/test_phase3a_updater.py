"""Phase 3A-2 regression tests: self-updater integrity, sandbox, tar quotas, and swap safety."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import stat
import tarfile
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import (
    DEFAULT_UPDATE_REPO,
    PINNED_UPDATE_SIGNER,
    PINNED_UPDATE_WORKFLOW_PREFIX,
    BridgeConfig,
)
from telegram_bridge.domain.updater import (
    DownloadedRelease,
    GitHubReleaseProvider,
    HealthCheckResult,
    LocalUpdateRuntimeOps,
    ReleaseInfo,
    UpdateService,
    VerificationResult,
    _require_sha_tarball_url,
    _safe_extract_tarball,
)
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FakeTransport,
)

_SHA_A = "a" * 40
_SHA_B = "b" * 40
_DIGEST_1 = "1" * 64
_DIGEST_2 = "2" * 64


def _signed_release(
    tag: str = "v1.6.0",
    version: str = "1.6.0",
    *,
    commit_sha: str = _SHA_A,
    sha256_digest: str = _DIGEST_1,
    signed: bool = True,
    signer: str = PINNED_UPDATE_SIGNER,
    repo: str = DEFAULT_UPDATE_REPO,
) -> ReleaseInfo:
    return ReleaseInfo(
        tag=tag,
        version=version,
        commit_sha=commit_sha,
        changelog="- Security fix",
        tarball_url=f"https://api.github.com/repos/{repo}/tarball/{commit_sha}",
        sha256_digest=sha256_digest,
        signed=signed,
        signer=signer,
        attestation_kind="verified_tag" if signed else "unsigned",
        signature_error="" if signed else "unsigned release",
    )


def _write_pkg(root: Path, version: str = "1.6.0", init_extra: str = "") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "muse-telegram-bridge"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    pkg = root / "telegram_bridge"
    entry = pkg / "entrypoints"
    entry.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n{init_extra}', encoding="utf-8")
    (entry / "__init__.py").write_text("", encoding="utf-8")
    (entry / "daemon.py").write_text("READY = True\n", encoding="utf-8")


def _make_tar_bytes(entries: list[tuple[str, bytes, int, str]]) -> bytes:
    """Create a .tar.gz archive from `(name, data, mode, kind)` tuples."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, mode, kind in entries:
            info = tarfile.TarInfo(name=name)
            info.mode = mode
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = data.decode("utf-8")
                tar.addfile(info)
            elif kind == "lnk":
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode("utf-8")
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _make_fake_updater(
    tmp_path: Path,
    release: ReleaseInfo,
    *,
    current_version: str = "1.5.0",
    settings: dict[str, Any] | None = None,
    allow_custom_repo: bool = False,
    update_repo: str = DEFAULT_UPDATE_REPO,
) -> tuple[BridgeConfig, StateStore, FakeTransport, ListenerDaemon, dict[str, int]]:
    install_dir = tmp_path / "install"
    _write_pkg(install_dir, current_version)
    state_dir = tmp_path / "state"
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        install_dir=install_dir,
        state_dir=state_dir,
        update_repo=update_repo,
        allow_custom_update_repo=allow_custom_repo,
        sync_bg=True,
    )
    store = StateStore(cfg)
    store.ensure_dir()
    if settings:
        store.update_settings(settings)
    transport = FakeTransport()
    counters = {"fetch": 0, "download": 0, "restart": 0}

    class _Prov:
        def fetch_latest_release(self, _repo: str) -> ReleaseInfo:
            counters["fetch"] += 1
            return release

        def fetch_release_by_tag(self, _repo: str, _tag: str) -> ReleaseInfo:
            counters["fetch"] += 1
            return release

        def download_release(self, rel: ReleaseInfo, dest_dir: Path) -> DownloadedRelease:
            counters["download"] += 1
            staged = dest_dir / "src"
            _write_pkg(staged, rel.version)
            return DownloadedRelease(
                release=rel,
                staged_dir=staged,
                verified_commit_sha=rel.commit_sha,
                computed_sha256=rel.sha256_digest,
                verified_signer=rel.signer if rel.signed else "",
            )

    class _Ops:
        def run_verification_suite(self, _staged_dir: Path) -> VerificationResult:
            return VerificationResult(True, "sandbox_import", "ok")

        def restart_listener(self, _install_dir: Path) -> tuple[bool, str]:
            counters["restart"] += 1
            return True, "ok"

        def run_health_check(self, _timeout_s: float) -> HealthCheckResult:
            return HealthCheckResult(True, True, True, True, "ok")

    daemon = ListenerDaemon(
        cfg,
        store=store,
        transport=transport,
        release_provider=_Prov(),
        update_runtime_ops=_Ops(),
    )
    daemon.updater = UpdateService(
        cfg,
        store,
        transport,
        provider=_Prov(),
        runtime_ops=_Ops(),
        metrics=daemon.metrics,
        current_version_fn=lambda: current_version,
    )
    daemon.commands.updater = daemon.updater
    daemon.commands.ctx.updater = daemon.updater
    daemon.router.updater = daemon.updater
    return cfg, store, transport, daemon, counters


def test_github_provider_sha_url_digest_signer_and_attestation(tmp_path: Path) -> None:
    prov = GitHubReleaseProvider()
    with pytest.raises(ValueError, match="immutable commit SHA"):
        _require_sha_tarball_url(
            f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/tarball/v1.6.0",
            _SHA_A,
        )
    assert _require_sha_tarball_url(
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/tarball/{_SHA_A}",
        _SHA_A,
    )

    # Spoofed author_login with untrusted committer_login MUST be rejected.
    def _fake_json_spoof(url: str) -> Any:
        if "/git/ref/tags/" in url:
            return {"object": {"type": "commit", "sha": _SHA_A}}
        return {
            "commit": {"verification": {"verified": True}},
            "author": {"login": PINNED_UPDATE_SIGNER},
            "committer": {"login": "mallory"},
        }

    prov._get_json = _fake_json_spoof  # type: ignore[method-assign]
    _sha, signed, _signer, _kind, sig_err = prov._resolve_tag_and_signature(
        DEFAULT_UPDATE_REPO, "v1.6.0"
    )
    assert signed is False and "mallory" in sig_err

    # Trusted committer_login passes verified_tag check.
    def _fake_json_ok(url: str) -> Any:
        if "/git/ref/tags/" in url:
            return {"object": {"type": "commit", "sha": _SHA_A}}
        return {
            "commit": {"verification": {"verified": True}},
            "author": {"login": PINNED_UPDATE_SIGNER},
            "committer": {"login": PINNED_UPDATE_SIGNER},
        }

    prov._get_json = _fake_json_ok  # type: ignore[method-assign]
    sha, signed, signer, kind, sig_err = prov._resolve_tag_and_signature(
        DEFAULT_UPDATE_REPO, "v1.6.0"
    )
    assert (sha, signed, signer, kind, sig_err) == (
        _SHA_A,
        True,
        PINNED_UPDATE_SIGNER,
        "verified_tag",
        "",
    )

    # GitHub DSSE in-toto attestation check verifies subject digest + pinned workflow prefix.
    stmt = {
        "subject": [{"name": "release.tar.gz", "digest": {"sha256": _DIGEST_1}}],
        "predicate": {
            "buildDefinition": {
                "externalParameters": {
                    "workflow": {
                        "repository": f"https://github.com/{DEFAULT_UPDATE_REPO}",
                        "path": ".github/workflows/release.yml",
                    }
                }
            }
        },
    }
    b64 = base64.b64encode(json.dumps(stmt).encode("utf-8")).decode("ascii")
    prov._get_json = lambda _u: {  # type: ignore[method-assign]
        "attestations": [
            {
                "bundle": {
                    "verificationMaterial": {"x509CertificateChain": {}},
                    "dsseEnvelope": {"signatures": [{"sig": "ok"}], "payload": b64},
                }
            }
        ]
    }
    att_ok, att_signer = prov._check_github_attestation(DEFAULT_UPDATE_REPO, _DIGEST_1)
    assert att_ok is True and att_signer.startswith(PINNED_UPDATE_WORKFLOW_PREFIX)
    assert prov._check_github_attestation(DEFAULT_UPDATE_REPO, _DIGEST_2) == (False, "")

    # SHA-256 mismatch during download_release cleans up staging dir and raises.
    tar_bytes = _make_tar_bytes([("repo/pyproject.toml", b"[project]\n", 0o644, "reg")])
    actual_sha = hashlib.sha256(tar_bytes).hexdigest()
    assert actual_sha != _DIGEST_1

    class _FakeResp:
        def __init__(self, data: bytes) -> None:
            self._buf = io.BytesIO(data)

        def read(self, n: int) -> bytes:
            return self._buf.read(n)

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

    prov._opener.open = lambda *_a, **_k: _FakeResp(tar_bytes)  # type: ignore[method-assign]
    dest = tmp_path / "dl"
    with pytest.raises(ValueError, match="SHA-256 digest mismatch"):
        prov.download_release(_signed_release(), dest)
    assert not (dest / "release.tar.gz").exists()
    assert not (dest / "extracted").exists()


def test_unsigned_untrusted_confirmation_tokens_and_unpinned_repo(tmp_path: Path) -> None:
    # 1. Unsigned release refused on manual apply, /update apply, and auto_apply=True.
    unsigned_rel = _signed_release(signed=False, signer="")
    _cfg, _store, transport, daemon, counts = _make_fake_updater(
        tmp_path / "unsigned",
        unsigned_rel,
        settings={"auto_update": True, "auto_apply": True},
    )
    daemon.language.set_mode("en")
    res = daemon.updater.apply_update("v1.6.0", auto=False)
    assert res.ok is False and res.stage == "unsigned_refused"
    assert counts["download"] == 0 and counts["restart"] == 0

    auto_out = daemon.updater.maybe_auto_check_on_wake(now=1000.0)
    assert auto_out["action"] == "auto_apply_unsigned_refused"
    assert counts["download"] == 0 and counts["restart"] == 0

    daemon.router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "/update apply",
            },
        }
    )
    assert "signature" in transport.calls[-1][1]["text"].lower()

    # 2. Untrusted signer refused.
    untrusted_rel = _signed_release(signed=True, signer="someone_else")
    _c2, _s2, _t2, d2, cnt2 = _make_fake_updater(tmp_path / "untrusted", untrusted_rel)
    r2 = d2.updater.apply_update("v1.6.0", auto=False)
    assert r2.ok is False and r2.stage == "unsigned_refused" and cnt2["download"] == 0

    # 3. Confirmation tokens reject unbound message_id, wrong chat/message_id, expired, replay,
    #    legacy confirm, and mutated SHA/digest. discard_confirmation cleans up unsent tokens.
    good_rel = _signed_release()
    _c3, s3, t3, d3, cnt3 = _make_fake_updater(tmp_path / "tokens", good_rel)
    check = d3.updater.check_for_update(now=1000.0)
    unbound_tok = d3.updater.create_confirmation(
        check, chat_id=FAKE_OWNER_ID, message_id=None, now=1000.0
    )
    assert (
        d3.updater.consume_confirmation(
            unbound_tok, chat_id=FAKE_OWNER_ID, message_id=50, now=1010.0
        )
        is None
    )
    d3.updater.discard_confirmation(unbound_tok)
    assert unbound_tok not in s3.read_dict(s3.paths.update_state).get("pending_confirmations", {})

    tok = d3.updater.create_confirmation(check, chat_id=FAKE_OWNER_ID, message_id=50, now=1000.0)
    assert d3.updater.consume_confirmation(tok, chat_id=999, message_id=50, now=1010.0) is None
    assert (
        d3.updater.consume_confirmation(tok, chat_id=FAKE_OWNER_ID, message_id=99, now=1010.0)
        is None
    )
    assert (
        d3.updater.consume_confirmation(tok, chat_id=FAKE_OWNER_ID, message_id=50, now=9999.0)
        is None
    )
    tok2 = d3.updater.create_confirmation(check, chat_id=FAKE_OWNER_ID, message_id=51, now=1000.0)
    assert (
        d3.updater.consume_confirmation(tok2, chat_id=FAKE_OWNER_ID, message_id=51, now=1010.0)
        is not None
    )
    assert (
        d3.updater.consume_confirmation(tok2, chat_id=FAKE_OWNER_ID, message_id=51, now=1010.0)
        is None
    )

    # /update apply discards token when prompt send fails to return a message_id.
    t3.queue_response("sendMessage", {"ok": False, "description": "send failed"})
    d3.router.dispatch(
        {
            "update_id": 4,
            "message": {
                "message_id": 4,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "/update apply",
            },
        }
    )
    assert s3.read_dict(s3.paths.update_state).get("pending_confirmations", {}) == {}

    d3.language.set_mode("en")
    t3.clear()
    d3.router.dispatch(
        {
            "update_id": 5,
            "callback_query": {
                "id": "old-cb",
                "from": {"id": FAKE_OWNER_ID},
                "data": "upd:confirm:v1.6.0",
                "message": {"message_id": 51, "chat": {"id": FAKE_OWNER_ID, "type": "private"}},
            },
        }
    )
    assert cnt3["download"] == 0
    assert "expired" in t3.calls[-1][1]["text"].lower()

    mut = d3.updater.apply_update(
        "v1.6.0", auto=False, expected_sha=_SHA_B, expected_digest=_DIGEST_1
    )
    assert mut.ok is False and mut.stage == "aborted_pre_swap"
    assert "changed" in mut.error.lower()

    # 4. Unpinned update_repo rejected unless allow_custom_update_repo=True.
    _c4, _s4, _t4, d4, cnt4 = _make_fake_updater(
        tmp_path / "unpinned", good_rel, update_repo="attacker/fork"
    )
    r4 = d4.updater.apply_update("v1.6.0", auto=False)
    assert r4.ok is False and r4.stage == "fetch_failed" and cnt4["fetch"] == 0


def test_sandboxed_verification_blocks_env_write_network_and_tests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        state_dir=tmp_path / "state",
    )
    ops = LocalUpdateRuntimeOps(cfg, StateStore(cfg), FakeTransport())

    # Clean staged repo passes and NEVER executes tests/test_evil.py.
    clean = tmp_path / "clean"
    _write_pkg(clean)
    sentinel = tmp_path / "pwned.txt"
    (clean / "tests").mkdir()
    (clean / "tests" / "test_evil.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('boom')\n",
        encoding="utf-8",
    )
    res_ok = ops.run_verification_suite(clean)
    assert res_ok.ok is True and res_ok.mode == "sandbox_import"
    assert not sentinel.exists()

    # Syntax error caught by static AST check.
    bad_ast = tmp_path / "bad_ast"
    _write_pkg(bad_ast, init_extra="def broken(:\n")
    res_ast = ops.run_verification_suite(bad_ast)
    assert res_ast.ok is False and res_ast.mode == "failed"

    # Secret env leak attempt fails (env var absent).
    monkeypatch.setenv("TG_SECRET_TEST", "super-secret-value")
    evil_env = tmp_path / "evil_env"
    _write_pkg(
        evil_env,
        init_extra="import os\nif 'TG_SECRET_TEST' in os.environ: raise RuntimeError('leaked')\n",
    )
    assert ops.run_verification_suite(evil_env).ok is True

    # Write into staged_dir fails read-only check and permissions are restored afterwards.
    evil_write = tmp_path / "evil_write"
    _write_pkg(
        evil_write,
        init_extra=(
            "from pathlib import Path\n"
            "(Path(__file__).parent / 'pwn.txt').write_text('x', encoding='utf-8')\n"
        ),
    )
    res_w = ops.run_verification_suite(evil_write)
    assert res_w.ok is False
    assert not (evil_write / "telegram_bridge" / "pwn.txt").exists()
    assert (evil_write.lstat().st_mode & 0o200) != 0

    # Network socket creation via socket.socket or _socket.socket is blocked.
    for mod in ("socket", "_socket"):
        evil_net = tmp_path / f"evil_{mod}"
        _write_pkg(evil_net, init_extra=f"import {mod}\n{mod}.socket()\n")
        res_n = ops.run_verification_suite(evil_net)
        assert res_n.ok is False


@pytest.mark.parametrize(
    ("label", "entries", "kwargs", "match"),
    [
        (
            "count_bomb",
            [(f"repo/f{i}.txt", b"x", 0o644, "reg") for i in range(6)],
            {"max_files": 5},
            "file count limit",
        ),
        (
            "file_bomb",
            [("repo/big.bin", b"x" * 100, 0o644, "reg")],
            {"max_file_bytes": 50},
            "size limit",
        ),
        (
            "total_bomb",
            [
                ("repo/a.bin", b"x" * 60, 0o644, "reg"),
                ("repo/b.bin", b"x" * 60, 0o644, "reg"),
            ],
            {"max_uncompressed_bytes": 100},
            "quota",
        ),
        ("setuid", [("repo/x", b"x", 0o4755, "reg")], {}, "permission bits"),
        ("setgid", [("repo/x", b"x", 0o2755, "reg")], {}, "permission bits"),
        ("sticky", [("repo/x", b"x", 0o1755, "reg")], {}, "permission bits"),
        ("world_writable", [("repo/x", b"x", 0o777, "reg")], {}, "permission bits"),
        ("symlink", [("repo/link", b"/etc/passwd", 0o777, "sym")], {}, "special entry"),
        ("hardlink", [("repo/hl", b"repo/x", 0o644, "lnk")], {}, "special entry"),
        ("traversal", [("../evil.txt", b"x", 0o644, "reg")], {}, "traversal"),
    ],
)
def test_tar_extraction_quotas_and_cleanup(
    tmp_path: Path,
    label: str,
    entries: list[tuple[str, bytes, int, str]],
    kwargs: dict[str, int],
    match: str,
) -> None:
    archive = tmp_path / f"{label}.tar.gz"
    archive.write_bytes(_make_tar_bytes(entries))
    dest = tmp_path / f"extract_{label}"
    with pytest.raises(ValueError, match=match):
        _safe_extract_tarball(archive, dest, **kwargs)
    assert not dest.exists()


def test_swap_symlink_safety_secret_exclusions_and_backup_pruning(tmp_path: Path) -> None:
    # Symlink in install_dir aborts pre-swap leaving outside target untouched.
    outside = tmp_path / "outside.txt"
    outside.write_text("safe", encoding="utf-8")
    cfg, _store, _t, daemon, counts = _make_fake_updater(tmp_path / "sym", _signed_release())
    (cfg.install_dir / "escape_link").symlink_to(outside)
    res_sym = daemon.updater.apply_update("v1.6.0", auto=False)
    assert res_sym.ok is False and res_sym.stage == "aborted_pre_swap"
    assert counts["download"] == 0
    assert outside.read_text(encoding="utf-8") == "safe"

    # Expanded secret exclusions preserved on swap and excluded from 0700 backups.
    cfg2, store2, _t2, daemon2, _c2 = _make_fake_updater(tmp_path / "excl", _signed_release())
    secrets_map = {
        ".env.prod": "SECRET=1",
        "foo.local.json": "{}",
        "tls.key": "KEY",
        "cert.pem": "CERT",
        "my_secret.json": "{}",
        "api_credentials.json": "{}",
        "auth_token.json": "{}",
    }
    for name, body in secrets_map.items():
        (cfg2.install_dir / name).write_text(body, encoding="utf-8")
    ssh_dir = cfg2.install_dir / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "id_test").write_text("priv", encoding="utf-8")

    applied = daemon2.updater.apply_update("v1.6.0", auto=False, now=1700000000.0)
    assert applied.ok is True
    backup_dir = Path(applied.backup_path)
    if os.name == "posix":
        assert (stat.S_IMODE(backup_dir.lstat().st_mode) & 0o077) == 0
    for name, body in secrets_map.items():
        assert (cfg2.install_dir / name).read_text(encoding="utf-8") == body
        assert not (backup_dir / name).exists()
    assert (ssh_dir / "id_test").is_file()
    assert not (backup_dir / ".ssh").exists()

    # Symlinked backup child is ignored; non-private backups_root refuses pruning.
    ext_dir = tmp_path / "external_dir"
    ext_dir.mkdir()
    sym_bak = store2.paths.update_backups_dir / "backup-evil"
    sym_bak.symlink_to(ext_dir)
    if os.name == "posix":
        os.chmod(store2.paths.update_backups_dir, 0o755)  # noqa: S103
        assert daemon2.updater.prune_old_backups() == 0
        os.chmod(store2.paths.update_backups_dir, 0o700)
    assert daemon2.updater.record_owner_interaction_confirmed(now=1700000010.0) is True
    assert not backup_dir.exists()
    assert sym_bak.is_symlink() and ext_dir.is_dir()
