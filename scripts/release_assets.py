"""Release archive verifier, SHA256SUMS.txt generator, and CHANGELOG extractor.

Matches the exact verification contract enforced by `telegram_bridge/domain/updater.py`:
- Archive passes `_safe_extract_tarball()` (quotas, no symlinks, safe permissions, unique root
  containing `pyproject.toml`) and contains zero excluded local/cache/VCS files.
- `SHA256SUMS.txt` uses standard two-space `<64-hex-sha256>  <tag>.tar.gz` lines verified by
  `_parse_checksum_manifest()`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tarfile
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from telegram_bridge.domain.updater import (  # noqa: E402
    _is_sha256_hex,
    _parse_checksum_manifest,
    _read_staged_versions,
    _safe_extract_tarball,
)

REQUIRED_ARCHIVE_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "telegram_bridge/__init__.py",
    "bin/tg.py",
    "bin/listener.py",
    "bin/ensure-listener.sh",
    "hooks/telegram-inbox.sh",
)

_H2_RE = re.compile(r"^##\s+(.+?)\s*$")


def extract_changelog_section(changelog_text: str, tag: str) -> str:
    """Extract the matching Keep-a-Changelog `## [x.y.z]` section for `tag`."""
    clean_tag = tag.strip()
    version = clean_tag.lstrip("vV")
    target_re = re.compile(
        rf"^\[?v?{re.escape(version)}\]?(?:\s+-\s+.*)?$",
        re.IGNORECASE,
    )

    lines = changelog_text.splitlines()
    collecting = False
    collected: list[str] = []
    for line in lines:
        match = _H2_RE.match(line)
        if match:
            if collecting:
                break
            if target_re.match(match.group(1)):
                collecting = True
                continue
        elif collecting:
            collected.append(line)

    body = "\n".join(collected).strip()
    if body:
        return body + "\n"
    return f"Release {clean_tag}\n"


ALWAYS_FORBIDDEN_ARCHIVE_SEGMENTS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "config.local.json",
        ".env",
        ".env.local",
        ".ssh",
        ".gnupg",
        ".aws",
    }
)


def _is_forbidden_archive_path(rel_parts: list[str]) -> bool:
    if not rel_parts:
        return False
    # Top-level `state/` and `logs/` are runtime-only directories at repo root; nested Python
    # packages like `telegram_bridge/state/` are valid source code.
    if rel_parts[0] in ("state", "logs"):
        return True
    for part in rel_parts:
        low = part.lower()
        if part in ALWAYS_FORBIDDEN_ARCHIVE_SEGMENTS or low.startswith(".env."):
            return True
        if low.endswith((".local.json", ".pem", ".key")):
            return True
    return False


def verify_release_archive(
    archive_path: Path,
    *,
    expected_tag: str | None = None,
    check_version_match: bool = False,
) -> str:
    """Verify release tarball safety/contents and return its lowercase SHA-256 hex digest."""
    if not archive_path.is_file() or archive_path.is_symlink():
        raise ValueError(f"release archive must be a regular file: {archive_path}")

    hasher = hashlib.sha256()
    with archive_path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
    digest = hasher.hexdigest().lower()

    # Verify archive contains zero excluded VCS/cache/secret/local-config paths.
    with tarfile.open(archive_path, mode="r:gz") as tar:
        for member in tar.getmembers():
            parts = [p for p in member.name.replace("\\", "/").split("/") if p]
            # Strip top-level archive root directory before checking segment names.
            rel_parts = parts[1:] if len(parts) > 1 else parts
            if _is_forbidden_archive_path(rel_parts):
                raise ValueError(f"excluded path found in release archive: {member.name}")

    # Run the exact updater extraction/quota/symlink/permission checks.
    with tempfile.TemporaryDirectory(prefix="tg_release_verify_") as td:
        staged_root = _safe_extract_tarball(archive_path, Path(td) / "extracted")
        missing = [rel for rel in REQUIRED_ARCHIVE_FILES if not (staged_root / rel).is_file()]
        if missing:
            raise ValueError(f"release archive missing required file(s): {', '.join(missing)}")
        if check_version_match and expected_tag:
            want_ver = expected_tag.strip().lstrip("vV")
            pyproj_ver, init_ver, read_err = _read_staged_versions(staged_root)
            if read_err or pyproj_ver != want_ver or init_ver != want_ver:
                raise ValueError(
                    read_err
                    or f"version mismatch: tag={want_ver}, "
                    f"pyproject={pyproj_ver}, __init__={init_ver}"
                )

    return digest


def build_checksum_manifest(archive_name: str, sha256_hex: str) -> str:
    """Build and self-verify a `SHA256SUMS.txt` manifest accepted by the in-bot updater."""
    clean_name = Path(archive_name).name.strip()
    clean_digest = sha256_hex.strip().lower()
    if not clean_name or any(ch.isspace() for ch in clean_name):
        raise ValueError(f"invalid archive filename for manifest: {archive_name!r}")
    if not _is_sha256_hex(clean_digest):
        raise ValueError(f"invalid SHA-256 digest: {sha256_hex!r}")

    manifest = f"{clean_digest}  {clean_name}\n"
    parsed = _parse_checksum_manifest(
        manifest,
        (clean_name, "release.tar.gz", "source.tar.gz"),
    )
    if parsed != clean_digest:
        raise ValueError("generated checksum manifest failed updater parser verification")
    return manifest


def prepare_release_assets(
    *,
    tag: str,
    archive_path: Path,
    changelog_path: Path,
    manifest_out: Path,
    notes_out: Path,
    check_version_match: bool = False,
) -> dict[str, object]:
    """Verify `archive_path` and write `SHA256SUMS.txt` + release notes."""
    digest = verify_release_archive(
        archive_path,
        expected_tag=tag,
        check_version_match=check_version_match,
    )
    manifest = build_checksum_manifest(archive_path.name, digest)
    changelog_text = changelog_path.read_text(encoding="utf-8") if changelog_path.is_file() else ""
    notes = extract_changelog_section(changelog_text, tag)

    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(manifest, encoding="utf-8", newline="\n")
    notes_out.parent.mkdir(parents=True, exist_ok=True)
    notes_out.write_text(notes, encoding="utf-8", newline="\n")

    return {
        "tag": tag,
        "archive": archive_path.name,
        "archive_bytes": archive_path.stat().st_size,
        "sha256": digest,
        "manifest": str(manifest_out),
        "notes_bytes": len(notes.encode("utf-8")),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify release archive and generate updater-compatible SHA256SUMS.txt + notes."
    )
    parser.add_argument("--tag", required=True, help="Release tag (e.g. v2.1.0)")
    parser.add_argument("--archive", required=True, type=Path, help="Path to <tag>.tar.gz archive")
    parser.add_argument(
        "--changelog",
        default=Path("CHANGELOG.md"),
        type=Path,
        help="Path to CHANGELOG.md",
    )
    parser.add_argument(
        "--out-manifest",
        required=True,
        type=Path,
        help="Output path for SHA256SUMS.txt",
    )
    parser.add_argument(
        "--out-notes",
        required=True,
        type=Path,
        help="Output path for extracted release notes markdown",
    )
    parser.add_argument(
        "--check-version-match",
        action="store_true",
        help="Fail if pyproject.toml or telegram_bridge/__init__.py version differs from --tag",
    )
    args = parser.parse_args(argv)
    summary = prepare_release_assets(
        tag=str(args.tag),
        archive_path=Path(args.archive),
        changelog_path=Path(args.changelog),
        manifest_out=Path(args.out_manifest),
        notes_out=Path(args.out_notes),
        check_version_match=bool(args.check_version_match),
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
