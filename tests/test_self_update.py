"""Tests for safe self-update: semver, verification, rollback, auto-check, and firewall."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    DEFAULT_UPDATE_REPO,
    PINNED_UPDATE_SIGNER,
    BridgeConfig,
    normalize_bool_setting,
    normalize_update_check_interval_hours,
)
from telegram_bridge.domain.updater import (
    DownloadedRelease,
    HealthCheckResult,
    ReleaseInfo,
    UpdateService,
    VerificationResult,
    _validate_github_https_url,
    classify_version_change,
    parse_semver,
)
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FAKE_STRANGER_ID,
    FakeTransport,
)

_FAKE_SHA_A = "a" * 40
_FAKE_SHA_B = "b" * 40
_FAKE_SHA_C = "c" * 40
_FAKE_SHA_D = "d" * 40
_FAKE_SHA_E = "e" * 40
_FAKE_DIGEST_1 = "1" * 64
_FAKE_DIGEST_2 = "2" * 64
_FAKE_DIGEST_3 = "3" * 64
_FAKE_DIGEST_4 = "4" * 64


def _signed_release(
    tag: str,
    version: str,
    *,
    commit_sha: str = _FAKE_SHA_A,
    sha256_digest: str = _FAKE_DIGEST_1,
    changelog: str = "- Fix something important",
    signed: bool = True,
    signer: str = PINNED_UPDATE_SIGNER,
) -> ReleaseInfo:
    return ReleaseInfo(
        tag=tag,
        version=version,
        commit_sha=commit_sha,
        changelog=changelog,
        tarball_url=f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/tarball/{commit_sha}",
        sha256_digest=sha256_digest,
        signed=signed,
        signer=signer,
        attestation_kind="verified_tag" if signed else "unsigned",
    )


def _write_fake_repo(
    root: Path,
    version: str,
    *,
    pyproject_ver: str | None = None,
    init_ver: str | None = None,
    marker: str = "code-v",
) -> None:
    root.mkdir(parents=True, exist_ok=True)
    pv = pyproject_ver if pyproject_ver is not None else version
    iv = init_ver if init_ver is not None else version
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "muse-telegram-bridge"\nversion = "{pv}"\n',
        encoding="utf-8",
    )
    pkg = root / "telegram_bridge"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(f'__version__ = "{iv}"\n', encoding="utf-8")
    (pkg / "app.py").write_text(f'MARKER = "{marker}{version}"\n', encoding="utf-8")


class _FakeReleaseProvider:
    def __init__(
        self,
        release: ReleaseInfo | None = None,
        *,
        error: Exception | None = None,
        override_sha: str | None = None,
        override_digest: str | None = None,
        pyproject_ver: str | None = None,
        init_ver: str | None = None,
    ) -> None:
        self.release = release
        self.error = error
        self.override_sha = override_sha
        self.override_digest = override_digest
        self.pyproject_ver = pyproject_ver
        self.init_ver = init_ver
        self.fetch_calls = 0
        self.download_calls = 0

    def fetch_latest_release(self, _repo: str) -> ReleaseInfo:
        self.fetch_calls += 1
        if self.error is not None:
            raise self.error
        assert self.release is not None
        return self.release

    def fetch_release_by_tag(self, _repo: str, tag: str) -> ReleaseInfo:
        self.fetch_calls += 1
        if self.error is not None:
            raise self.error
        assert self.release is not None
        assert self.release.tag == tag
        return self.release

    def download_release(self, release: ReleaseInfo, dest_dir: Path) -> DownloadedRelease:
        self.download_calls += 1
        staged = dest_dir / "src"
        _write_fake_repo(
            staged,
            release.version,
            pyproject_ver=self.pyproject_ver,
            init_ver=self.init_ver,
        )
        return DownloadedRelease(
            release=release,
            staged_dir=staged,
            verified_commit_sha=(
                self.override_sha if self.override_sha is not None else release.commit_sha
            ),
            computed_sha256=(
                self.override_digest if self.override_digest is not None else release.sha256_digest
            ),
            verified_signer=release.signer if release.signed else "",
        )


class _FakeRuntimeOps:
    def __init__(
        self,
        *,
        verify: VerificationResult | None = None,
        restart_ok: bool = True,
        restart_detail: str = "ok",
        health: HealthCheckResult | None = None,
    ) -> None:
        self.verify = verify or VerificationResult(True, "pytest", "10 passed")
        self.restart_ok = restart_ok
        self.restart_detail = restart_detail
        self.health = health or HealthCheckResult(True, True, True, True, "healthy")
        self.verify_calls = 0
        self.restart_calls = 0
        self.health_calls = 0

    def run_verification_suite(self, _staged_dir: Path) -> VerificationResult:
        self.verify_calls += 1
        return self.verify

    def restart_listener(self, _install_dir: Path) -> tuple[bool, str]:
        self.restart_calls += 1
        return self.restart_ok, self.restart_detail

    def run_health_check(self, _timeout_s: float) -> HealthCheckResult:
        self.health_calls += 1
        return self.health


def _make_update_env(
    tmp_path: Path,
    *,
    current_version: str = "1.4.0",
    provider: _FakeReleaseProvider | None = None,
    ops: _FakeRuntimeOps | None = None,
    settings: dict[str, Any] | None = None,
) -> tuple[
    BridgeConfig,
    StateStore,
    FakeTransport,
    ListenerDaemon,
    _FakeReleaseProvider,
    _FakeRuntimeOps,
]:
    install_dir = tmp_path / "install"
    _write_fake_repo(install_dir, current_version)
    # Local config and secrets that MUST NEVER be overwritten or deleted during swap/rollback.
    (install_dir / "config.local.json").write_text('{"owner_id": 111111111}', encoding="utf-8")
    (install_dir / ".env").write_text("CUSTOM_FLAG=keep\n", encoding="utf-8")

    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        install_dir=install_dir,
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store = StateStore(cfg)
    store.ensure_dir()
    if settings:
        store.update_settings(settings)
    transport = FakeTransport()
    prov = provider or _FakeReleaseProvider(_signed_release("v1.4.1", "1.4.1"))
    rt_ops = ops or _FakeRuntimeOps()
    daemon = ListenerDaemon(
        cfg,
        store=store,
        transport=transport,
        release_provider=prov,
        update_runtime_ops=rt_ops,
    )
    daemon.updater = UpdateService(
        cfg,
        store,
        transport,
        provider=prov,
        runtime_ops=rt_ops,
        metrics=daemon.metrics,
        current_version_fn=lambda: current_version,
    )
    daemon.commands.updater = daemon.updater
    daemon.commands.ctx.updater = daemon.updater
    daemon.router.updater = daemon.updater
    return cfg, store, transport, daemon, prov, rt_ops


def _owner_msg(text: str, mid: int = 1) -> dict[str, Any]:
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": FAKE_OWNER_ID, "type": "private"},
            "text": text,
        },
    }


def _owner_cb(cid: str, data: str, mid: int = 2) -> dict[str, Any]:
    return {
        "update_id": mid,
        "callback_query": {
            "id": cid,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": {
                "message_id": mid,
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "update",
            },
        },
    }


def test_semver_comparison_major_gate_and_downgrade_refusal() -> None:
    assert parse_semver("v1.4.0") is not None
    assert parse_semver("not-a-version") is None
    assert classify_version_change("1.4.0", "1.4.0") == "none"
    assert classify_version_change("1.4.0", "1.4.1") == "patch"
    assert classify_version_change("1.4.0", "1.5.0") == "minor"
    assert classify_version_change("1.4.0", "2.0.0") == "major"
    assert classify_version_change("1.4.0", "1.3.9") == "downgrade"
    assert classify_version_change("1.4.0", "1.4.0-rc1") == "downgrade"
    assert classify_version_change("1.4.0-rc1", "1.4.0") == "patch"
    assert classify_version_change("1.4.0", "bad") == "invalid"

    # Host allowlist validation rejects non-GitHub hosts and http://.
    assert _validate_github_https_url("https://api.github.com/repos/a/b/tarball/v1.0.0")
    try:
        _validate_github_https_url("https://evil.example.com/tar.gz")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    try:
        _validate_github_https_url("http://github.com/a/b")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


def test_settings_defaults_fail_safe_and_callbacks(tmp_path: Path) -> None:
    cfg, store, _transport, daemon, _prov, _ops = _make_update_env(tmp_path)
    defaults = cfg.default_user_settings()
    assert defaults["auto_update"] is False
    assert defaults["auto_apply"] is False
    assert defaults["update_check_interval_hours"] == 24

    # Unrecognized values fail closed to safe defaults.
    assert normalize_bool_setting("yes", False) is False
    assert normalize_bool_setting(1, False) is False
    assert normalize_bool_setting(True, False) is True
    assert normalize_update_check_interval_hours("bad") == 24
    assert normalize_update_check_interval_hours(True) == 24
    assert normalize_update_check_interval_hours(0) == 1
    assert normalize_update_check_interval_hours(999) == 168

    # Toggle via /settings callbacks.
    daemon.router.dispatch(_owner_cb("c1", "set:auto_update", mid=10))
    assert store.get_settings()["auto_update"] is True
    daemon.router.dispatch(_owner_cb("c2", "set:auto_apply", mid=10))
    assert store.get_settings()["auto_apply"] is True
    daemon.router.dispatch(_owner_cb("c3", "set:update_check_interval_hours", mid=10))
    assert store.get_settings()["update_check_interval_hours"] == 72


def test_update_command_available_up_to_date_and_confirmation_flow(tmp_path: Path) -> None:
    prov = _FakeReleaseProvider(
        _signed_release(
            "v1.5.0",
            "1.5.0",
            commit_sha=_FAKE_SHA_B,
            sha256_digest=_FAKE_DIGEST_2,
            changelog="- Added feature X",
        )
    )
    cfg, _store, transport, daemon, _p, _ops = _make_update_env(tmp_path, provider=prov)

    for lang in ("en", "fa"):
        daemon.language.set_mode(lang)
        transport.clear()
        daemon.router.dispatch(_owner_msg("/update", mid=1))
        sent = [p for m, p in transport.calls if m == "sendMessage"]
        assert len(sent) == 1
        assert "1.4.0" in sent[0]["text"]
        assert "1.5.0" in sent[0]["text"]
        assert "Added feature X" in sent[0]["text"]
        assert sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == (
            "upd:apply:v1.5.0"
        )

    # /update apply shows SHA, digest, signer, and token-bound confirmation; NEVER applies yet.
    transport.clear()
    daemon.router.dispatch(_owner_msg("/update apply", mid=2))
    assert prov.download_calls == 0
    sent_apply = [p for m, p in transport.calls if m == "sendMessage"][-1]
    assert _FAKE_SHA_B in sent_apply["text"]
    assert _FAKE_DIGEST_2 in sent_apply["text"]
    assert PINNED_UPDATE_SIGNER in sent_apply["text"]
    cb_data = sent_apply["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert cb_data.startswith("upd:c:")
    assert len(cb_data) == len("upd:c:") + 16
    assert "code-v1.4.0" in (cfg.install_dir / "telegram_bridge" / "app.py").read_text("utf-8")

    # Up-to-date case.
    prov.release = _signed_release(
        "v1.4.0",
        "1.4.0",
        commit_sha=_FAKE_SHA_C,
        sha256_digest=_FAKE_DIGEST_3,
        changelog="",
    )
    daemon.language.set_mode("en")
    transport.clear()
    daemon.router.dispatch(_owner_msg("/update", mid=3))
    up_to_date_msg = [p["text"] for m, p in transport.calls if m == "sendMessage"][-1]
    assert "up to date" in up_to_date_msg.lower()


def test_verification_failures_abort_before_swap_leaving_live_code_untouched(
    tmp_path: Path,
) -> None:
    rel = _signed_release(
        "v1.4.1",
        "1.4.1",
        commit_sha=_FAKE_SHA_A,
        sha256_digest=_FAKE_DIGEST_1,
        changelog="- Fix",
    )
    cases = [
        ("sha_mismatch", _FakeReleaseProvider(rel, override_sha="9" * 40), _FakeRuntimeOps()),
        ("digest_mismatch", _FakeReleaseProvider(rel, override_digest="8" * 64), _FakeRuntimeOps()),
        ("pyproject_mismatch", _FakeReleaseProvider(rel, pyproject_ver="9.9.9"), _FakeRuntimeOps()),
        ("init_mismatch", _FakeReleaseProvider(rel, init_ver="9.9.9"), _FakeRuntimeOps()),
        (
            "tests_failed",
            _FakeReleaseProvider(rel),
            _FakeRuntimeOps(verify=VerificationResult(False, "pytest", "1 failed")),
        ),
    ]
    for name, prov, ops in cases:
        case_dir = tmp_path / name
        cfg, _store, _transport, daemon, _p, rt = _make_update_env(case_dir, provider=prov, ops=ops)
        res = daemon.updater.apply_update("v1.4.1", auto=False)
        assert res.ok is False, name
        assert res.stage == "aborted_pre_swap", name
        assert rt.restart_calls == 0, name
        assert "1.4.0" in (cfg.install_dir / "telegram_bridge" / "__init__.py").read_text("utf-8")


def test_successful_apply_preserves_local_config_and_retains_backup_until_owner_confirms(
    tmp_path: Path,
) -> None:
    cfg, store, _transport, daemon, _p, rt = _make_update_env(
        tmp_path,
        ops=_FakeRuntimeOps(
            verify=VerificationResult(True, "sandbox_import", "static AST + import ok")
        ),
    )
    res = daemon.updater.apply_update("v1.4.1", auto=False, now=1700000000.0)
    assert res.ok is True
    assert res.stage == "applied"
    assert res.verification_mode == "sandbox_import"
    assert rt.restart_calls == 1
    assert rt.health_calls == 1

    # Code swapped, local config & .env preserved.
    assert "1.4.1" in (cfg.install_dir / "telegram_bridge" / "__init__.py").read_text("utf-8")
    assert (cfg.install_dir / "config.local.json").read_text("utf-8") == '{"owner_id": 111111111}'
    assert (cfg.install_dir / ".env").read_text("utf-8") == "CUSTOM_FLAG=keep\n"

    # Backup MUST NOT be pruned before one owner interaction confirms stability.
    backup_dir = Path(res.backup_path)
    assert backup_dir.is_dir()
    assert daemon.updater.prune_old_backups() == 0
    assert backup_dir.is_dir()

    # One owner interaction confirms the update and automatically prunes the obsolete backup.
    daemon.router.dispatch(_owner_msg("thanks", mid=5))
    assert store.read_dict(store.paths.update_state)["backup_owner_confirmed"] is True
    assert not backup_dir.exists()
    assert daemon.updater.prune_old_backups() == 0


def test_health_check_failure_triggers_automatic_rollback_and_doctor_reports_state(
    tmp_path: Path,
) -> None:
    cfg, store, transport, daemon, _p, rt = _make_update_env(
        tmp_path,
        ops=_FakeRuntimeOps(
            health=HealthCheckResult(False, False, True, True, "heartbeat stale after restart")
        ),
    )
    daemon.language.set_mode("en")
    transport.clear()
    daemon.router.dispatch(_owner_msg("/update apply", mid=41))
    confirm_send = [p for m, p in transport.calls if m == "sendMessage"][-1]
    confirm_data = confirm_send["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert confirm_data.startswith("upd:c:")
    pending_map = store.read_dict(store.paths.update_state)["pending_confirmations"]
    tok = confirm_data[6:]
    bound_mid = pending_map[tok]["message_id"]
    assert isinstance(bound_mid, int) and bound_mid >= 9000

    daemon.router.dispatch(_owner_cb("c-conf", confirm_data, mid=bound_mid))

    # Code MUST be rolled back to 1.4.0 with local config preserved!
    assert "1.4.0" in (cfg.install_dir / "telegram_bridge" / "__init__.py").read_text("utf-8")
    assert "code-v1.4.0" in (cfg.install_dir / "telegram_bridge" / "app.py").read_text("utf-8")
    assert (cfg.install_dir / "config.local.json").read_text("utf-8") == '{"owner_id": 111111111}'
    assert rt.restart_calls == 2  # once for new code, once after rollback restore

    sent_texts = [p["text"] for m, p in transport.calls if m == "sendMessage"]
    assert any("rolled back" in txt.lower() and "heartbeat stale" in txt for txt in sent_texts)

    # /doctor reports last_rollback purely from local state (zero extra provider calls!).
    prov_before = daemon.updater.provider.fetch_calls  # type: ignore[attr-defined]
    doc = daemon.commands.doctor_text()
    assert daemon.updater.provider.fetch_calls == prov_before  # type: ignore[attr-defined]
    assert "Self-Update Status" in doc
    assert "heartbeat stale" in doc
    assert store.read_dict(store.paths.update_state)["last_rollback"]["to_version"] == "1.4.0"


def test_major_gate_downgrade_refusal_interval_and_quiet_network_errors(tmp_path: Path) -> None:
    # 1. Opt-in defaults off -> auto-check makes ZERO provider calls.
    major_rel = _signed_release(
        "v2.0.0",
        "2.0.0",
        commit_sha=_FAKE_SHA_D,
        sha256_digest=_FAKE_DIGEST_4,
        changelog="- Breaking redesign",
    )
    _cfg, store, _transport, daemon, prov, ops = _make_update_env(
        tmp_path,
        provider=_FakeReleaseProvider(major_rel),
    )
    notified: list[tuple[Any, Any]] = []
    assert (
        daemon.updater.maybe_auto_check_on_wake(
            now=1000.0, notify_fn=lambda c, a: notified.append((c, a))
        )["reason"]
        == "disabled"
    )
    assert prov.fetch_calls == 0

    # 2. Enable auto_update + auto_apply -> major version STILL requires explicit confirmation!
    store.update_settings(
        {"auto_update": True, "auto_apply": True, "update_check_interval_hours": 12}
    )
    out = daemon.updater.maybe_auto_check_on_wake(
        now=1000.0, notify_fn=lambda c, a: notified.append((c, a))
    )
    assert out["action"] == "notified"
    assert len(notified) == 1
    assert notified[0][0].major_gate is True
    assert notified[0][1] is None  # NOT auto-applied!
    assert prov.download_calls == 0
    assert ops.restart_calls == 0

    # 3. Interval respected: calling 1h later skips network call.
    out_early = daemon.updater.maybe_auto_check_on_wake(
        now=1000.0 + 3600.0, notify_fn=lambda c, a: notified.append((c, a))
    )
    assert out_early["reason"] == "interval_not_elapsed"
    assert prov.fetch_calls == 1

    # 4. Same tag after interval does NOT spam repeated notifications.
    out_repeat = daemon.updater.maybe_auto_check_on_wake(
        now=1000.0 + 13 * 3600.0, notify_fn=lambda c, a: notified.append((c, a))
    )
    assert out_repeat["action"] == "already_notified"
    assert len(notified) == 1

    # 5. Network failure during auto-check is quiet (logged, metric incremented, zero owner spam).
    prov.error = OSError("network unreachable")
    out_err = daemon.updater.maybe_auto_check_on_wake(
        now=1000.0 + 26 * 3600.0, notify_fn=lambda c, a: notified.append((c, a))
    )
    assert out_err["action"] == "error_quiet"
    assert len(notified) == 1
    assert daemon.metrics.snapshot()["counters"]["update_check_errors"] == 1

    # 6. Downgrade is refused even on direct apply_update.
    prov.error = None
    prov.release = _signed_release(
        "v1.3.0",
        "1.3.0",
        commit_sha=_FAKE_SHA_E,
        sha256_digest=_FAKE_DIGEST_1,
        changelog="- Old",
    )
    dg = daemon.updater.apply_update("v1.3.0", auto=False)
    assert dg.ok is False and dg.stage == "downgrade_refused"


def test_auto_apply_runs_for_minor_upgrade_when_explicitly_enabled(tmp_path: Path) -> None:
    rel = _signed_release(
        "v1.4.2",
        "1.4.2",
        commit_sha=_FAKE_SHA_E,
        sha256_digest=_FAKE_DIGEST_2,
        changelog="- Patch fix",
    )
    _cfg, _store, _transport, daemon, prov, ops = _make_update_env(
        tmp_path,
        provider=_FakeReleaseProvider(rel),
        settings={"auto_update": True, "auto_apply": True},
    )
    notified: list[tuple[Any, Any]] = []
    out = daemon.updater.maybe_auto_check_on_wake(
        now=2000.0, notify_fn=lambda c, a: notified.append((c, a))
    )
    assert out["action"] == "auto_applied"
    assert len(notified) == 1
    assert notified[0][1] is not None and notified[0][1].ok is True
    assert prov.download_calls == 1
    assert ops.restart_calls == 1


def test_stranger_update_commands_and_callbacks_dropped_zero_calls(tmp_path: Path) -> None:
    _cfg, store, transport, daemon, prov, ops = _make_update_env(tmp_path)
    updates = [
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": FAKE_STRANGER_ID},
                "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
                "text": "/update",
            },
        },
        {
            "update_id": 2,
            "message": {
                "message_id": 2,
                "from": {"id": FAKE_STRANGER_ID},
                "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
                "text": "/update apply",
            },
        },
        {
            "update_id": 3,
            "callback_query": {
                "id": "stranger-cb",
                "from": {"id": FAKE_STRANGER_ID},
                "data": "upd:confirm:v1.4.1",
                "message": {
                    "message_id": 3,
                    "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
                    "text": "update",
                },
            },
        },
    ]
    for upd in updates:
        assert daemon.router.dispatch(upd) == []
    assert transport.calls == []
    assert prov.fetch_calls == 0
    assert prov.download_calls == 0
    assert ops.restart_calls == 0
    assert store.read_jsonl(store.paths.inbox) == []
