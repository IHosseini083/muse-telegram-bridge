"""Regression tests for the GitHub Release workflow, SHA256SUMS.txt manifest, and updater E2E."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest
from scripts.release_assets import (
    build_checksum_manifest,
    extract_changelog_section,
    prepare_release_assets,
    verify_release_archive,
)
from telegram_bridge.config import (
    DEFAULT_UPDATE_REPO,
    PINNED_UPDATE_WORKFLOW_PREFIX,
    BridgeConfig,
)
from telegram_bridge.domain.updater import (
    GitHubReleaseProvider,
    UpdateService,
    _parse_checksum_manifest,
)
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport

REPO_ROOT = Path(__file__).resolve().parents[1]
_V210_SHA = "72c58bc0b246c13abbf3457ba9ea92a754748e37"
_V210_TAG_OBJ_SHA = "61d0bd40d8bf4ddbdffe454a0a39d82cc7cfd202"


def _build_tarball_bytes(
    files: dict[str, bytes],
    *,
    root_dir: str = "IHosseini083-muse-telegram-bridge-72c58bc",
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel_path, content in files.items():
            info = tarfile.TarInfo(name=f"{root_dir}/{rel_path}")
            info.size = len(content)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _minimal_valid_tree() -> dict[str, bytes]:
    return {
        "pyproject.toml": b'[project]\nname = "muse-telegram-bridge"\nversion = "2.1.0"\n',
        "telegram_bridge/__init__.py": b'__version__ = "2.1.0"\n',
        "telegram_bridge/state/__init__.py": b"",
        "telegram_bridge/state/store.py": b"# state store module\n",
        "bin/tg.py": b"#!/usr/bin/env python3\n",
        "bin/listener.py": b"#!/usr/bin/env python3\n",
        "bin/ensure-listener.sh": b"#!/usr/bin/env bash\n",
        "hooks/telegram-inbox.sh": b"#!/usr/bin/env bash\n",
    }


def _slsa_attestation_payload(digest: str, workflow_path: str) -> dict[str, Any]:
    statement = {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": "v2.1.0.tar.gz", "digest": {"sha256": digest}}],
        "predicateType": "https://slsa.dev/provenance/v1",
        "predicate": {
            "buildDefinition": {
                "externalParameters": {
                    "workflow": {
                        "repository": f"https://github.com/{DEFAULT_UPDATE_REPO}",
                        "path": workflow_path,
                    }
                }
            }
        },
    }
    b64 = base64.b64encode(json.dumps(statement).encode("utf-8")).decode("ascii")
    return {
        "attestations": [
            {
                "bundle": {
                    "verificationMaterial": {"certificate": {"rawBytes": "ZmFrZQ=="}},
                    "dsseEnvelope": {"payload": b64, "signatures": [{"sig": "ZmFrZQ=="}]},
                }
            }
        ]
    }


class _FakeUrlResp:
    def __init__(self, data: bytes) -> None:
        self._buf = io.BytesIO(data)

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def __enter__(self) -> _FakeUrlResp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


def test_release_workflow_yaml_matches_updater_contract() -> None:
    """release.yml pins attestation action, hashes commit tarball, and uses --verify-tag."""
    wf_path = REPO_ROOT / ".github" / "workflows" / "release.yml"
    assert wf_path.is_file()
    text = wf_path.read_text(encoding="utf-8")

    # Triggers: v* tags + manual backfill via workflow_dispatch
    assert '"v*"' in text or "'v*'" in text
    assert "workflow_dispatch:" in text
    assert "tag:" in text

    # Permissions required for release upload + SLSA build provenance attestation
    assert "contents: write" in text
    assert "id-token: write" in text
    assert "attestations: write" in text

    # SHA-pinned attestation action + exact tarball/manifest assets + non-destructive tag guard
    assert "actions/attest-build-provenance@" in text
    assert "tarball/${COMMIT_SHA}" in text
    assert "SHA256SUMS.txt" in text
    assert "scripts/release_assets.py" in text
    assert "--verify-tag" in text


def test_checksum_manifest_format_and_updater_parser_regression() -> None:
    """build_checksum_manifest emits exact format parsed by updater._parse_checksum_manifest."""
    digest = "d337897801d05b0e14a60969d4ad45b164b8652df5732d18a928a9c1c875ef7f"
    manifest = build_checksum_manifest("v2.1.0.tar.gz", digest)
    assert manifest == f"{digest}  v2.1.0.tar.gz\n"

    # Preferred names match exactly what GitHubReleaseProvider._extract_release_digest passes.
    parsed = _parse_checksum_manifest(
        manifest,
        ("v2.1.0.tar.gz", "release.tar.gz", "source.tar.gz"),
    )
    assert parsed == digest

    # Multi-entry manifest with optional '*' binary prefix selects the matching tag archive.
    other = "0" * 64
    multi = f"{other}  other-file.zip\n{digest} *dist/v2.1.0.tar.gz\n"
    assert (
        _parse_checksum_manifest(multi, ("v2.1.0.tar.gz", "release.tar.gz", "source.tar.gz"))
        == digest
    )

    with pytest.raises(ValueError, match="invalid SHA-256"):
        build_checksum_manifest("v2.1.0.tar.gz", "not-a-sha256")
    with pytest.raises(ValueError, match="invalid archive filename"):
        build_checksum_manifest("bad name.tar.gz", digest)


def test_extract_changelog_section_matches_real_changelog_and_fallback() -> None:
    """extract_changelog_section pulls the exact version section from CHANGELOG.md."""
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")

    notes_210 = extract_changelog_section(changelog, "v2.1.0")
    assert "Mature memory backup on the v2.0.1 baseline" in notes_210
    assert "Profiled performance optimizations" in notes_210
    assert "## [2.0.1]" not in notes_210
    assert "## [Unreleased]" not in notes_210

    notes_201 = extract_changelog_section(changelog, "v2.0.1")
    assert "Mini App panel removed entirely" in notes_201
    assert "## [2.0.0]" not in notes_201

    assert extract_changelog_section(changelog, "v9.9.9") == "Release v9.9.9\n"


def test_verify_release_archive_allows_nested_state_pkg_and_rejects_excluded(
    tmp_path: Path,
) -> None:
    """verify_release_archive allows telegram_bridge/state/ while blocking .git/caches/secrets."""
    clean_bytes = _build_tarball_bytes(_minimal_valid_tree())
    clean_tar = tmp_path / "v2.1.0.tar.gz"
    clean_tar.write_bytes(clean_bytes)
    assert (
        verify_release_archive(clean_tar, expected_tag="v2.1.0", check_version_match=True)
        == hashlib.sha256(clean_bytes).hexdigest().lower()
    )

    mismatched_tree = dict(_minimal_valid_tree())
    mismatched_tree["telegram_bridge/__init__.py"] = b'__version__ = "2.0.1"\n'
    mismatched_tar = tmp_path / "mismatched.tar.gz"
    mismatched_tar.write_bytes(_build_tarball_bytes(mismatched_tree))
    with pytest.raises(ValueError, match="version mismatch"):
        verify_release_archive(mismatched_tar, expected_tag="v2.1.0", check_version_match=True)

    for bad_rel in (
        ".git/HEAD",
        "config.local.json",
        ".env",
        "telegram_bridge/__pycache__/mod.pyc",
        "state/settings.json",
        "certs/private.key",
    ):
        poisoned = dict(_minimal_valid_tree())
        poisoned[bad_rel] = b"bad"
        bad_tar = tmp_path / f"bad_{bad_rel.replace('/', '_')}.tar.gz"
        bad_tar.write_bytes(_build_tarball_bytes(poisoned))
        with pytest.raises(ValueError, match="excluded path"):
            verify_release_archive(bad_tar)


def test_updater_end_to_end_with_recorded_v210_release_and_attestation_fixture(
    tmp_path: Path,
) -> None:
    """Recorded v2.1.0 release fixture passes digest extraction, attestation, and download."""
    tar_bytes = _build_tarball_bytes(_minimal_valid_tree())
    archive_path = tmp_path / "v2.1.0.tar.gz"
    archive_path.write_bytes(tar_bytes)
    manifest_path = tmp_path / "SHA256SUMS.txt"
    notes_path = tmp_path / "NOTES.md"

    summary = prepare_release_assets(
        tag="v2.1.0",
        archive_path=archive_path,
        changelog_path=REPO_ROOT / "CHANGELOG.md",
        manifest_out=manifest_path,
        notes_out=notes_path,
    )
    want_digest = str(summary["sha256"])
    manifest_text = manifest_path.read_text(encoding="utf-8")
    notes_text = notes_path.read_text(encoding="utf-8")

    # Recorded GitHub API responses matching the real unsigned v2.1.0 tag + release.yml attestation.
    release_api_payload = {
        "tag_name": "v2.1.0",
        "name": "v2.1.0",
        "body": notes_text,
        "published_at": "2026-12-26T19:50:00Z",
        "assets": [
            {
                "name": "v2.1.0.tar.gz",
                "browser_download_url": (
                    f"https://github.com/{DEFAULT_UPDATE_REPO}/releases/download/v2.1.0/v2.1.0.tar.gz"
                ),
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": (
                    f"https://github.com/{DEFAULT_UPDATE_REPO}/releases/download/v2.1.0/SHA256SUMS.txt"
                ),
            },
        ],
    }
    json_routes: dict[str, Any] = {
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/releases/latest": release_api_payload,
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/git/ref/tags/v2.1.0": {
            "object": {"type": "tag", "sha": _V210_TAG_OBJ_SHA}
        },
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/git/tags/{_V210_TAG_OBJ_SHA}": {
            "tag": "v2.1.0",
            "object": {"type": "commit", "sha": _V210_SHA},
            "verification": {"verified": False, "reason": "unsigned"},
        },
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/commits/{_V210_SHA}": {
            "sha": _V210_SHA,
            "author": {"login": "IHosseini083"},
            "committer": {"login": "IHosseini083"},
            "commit": {"verification": {"verified": False, "reason": "unsigned"}},
        },
        f"https://api.github.com/repos/{DEFAULT_UPDATE_REPO}/attestations/sha256:{want_digest}": (
            _slsa_attestation_payload(want_digest, ".github/workflows/release.yml")
        ),
    }

    prov = GitHubReleaseProvider()
    prov._get_json = lambda url: json_routes[url]  # type: ignore[method-assign]
    prov._get_text_bounded = (  # type: ignore[method-assign]
        lambda url, max_bytes=128 * 1024: (
            manifest_text
            if url.endswith("/SHA256SUMS.txt")
            else (_ for _ in ()).throw(AssertionError(f"unexpected text url: {url}"))
        )
    )
    prov._opener.open = lambda req, timeout=60.0: _FakeUrlResp(tar_bytes)  # type: ignore[method-assign]

    info = prov.fetch_latest_release(DEFAULT_UPDATE_REPO)
    assert info.tag == "v2.1.0"
    assert info.version == "2.1.0"
    assert info.commit_sha == _V210_SHA
    assert info.sha256_digest == want_digest
    assert info.signed is True
    assert info.attestation_kind == "github_attestation"
    assert info.signer == f"{PINNED_UPDATE_WORKFLOW_PREFIX}release.yml"
    assert info.signature_error == ""

    downloaded = prov.download_release(info, tmp_path / "dl")
    assert downloaded.computed_sha256 == want_digest
    assert downloaded.verified_commit_sha == _V210_SHA
    assert (downloaded.staged_dir / "pyproject.toml").is_file()

    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        muse_home=tmp_path / "home",
    )
    updater = UpdateService(cfg, StateStore(cfg), FakeTransport(), provider=prov)
    ok, reason = updater._verify_release_trust(info, downloaded)
    assert (ok, reason) == (True, "")
