#!/usr/bin/env python3
"""Pre-commit/CI guardrail: fail if real Telegram IDs, bot tokens, secrets, or user paths appear.

Only explicitly allowlisted fake test fixtures and placeholder patterns are permitted.
Run `python3 scripts/check_no_pii.py` (all tracked files) or `--staged` (git pre-commit).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

# Explicitly allowlisted obviously fake IDs used in docs/tests.
ALLOWED_FAKE_IDS: frozenset[str] = frozenset(
    {
        "111111111",
        "222222222",
        "333333333",
        "123456789",
        "987654321",
        "999999999",
    }
)

# Public Telegram Bot API message_effect_id constants (not personal IDs).
ALLOWED_PUBLIC_EFFECT_IDS: frozenset[str] = frozenset(
    {
        "5046509860389126442",
        "5104841245755180586",
        "5107584321108051014",
        "5159385139981059251",
    }
)

# Synthetic test tokens strictly confined to tests/.
ALLOWED_TEST_TOKENS: frozenset[str] = frozenset(
    {
        "123456789:AAEabcdefghijklmnopqrstuvwxyz0123",
        "123456789:AAEabcdefghijklmnopqrstuvwxyz012-",
        "99999:SURROGATE_TOKEN_VALUE",
    }
)

ALLOWED_TEST_SECRET_FILES: frozenset[str] = frozenset(
    {
        "tests/test_firewall_security.py",
        "tests/test_listener.py",
        "scripts/check_no_pii.py",
    }
)

_BOT_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])")
_SECRET_RE = re.compile(
    r"(\bsk-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{20,}"
    r"|\bsk_live_[A-Za-z0-9]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{30,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bAIza[A-Za-z0-9_-]{30,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)"
)
# Numeric Telegram user/bot IDs are ASCII 8-12 digits (not floats/timestamps or Unicode digits).
_NUMERIC_ID_RE = re.compile(r"(?<![A-Za-z0-9_.-])[0-9]{8,12}(?![A-Za-z0-9_.-])")
_TME_LINK_RE = re.compile(r"https?://t\.me/[A-Za-z0-9_]{3,}", re.I)
_LOCAL_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\\s\"']+|/Users/[^/\s\"']+|/home/[a-zA-Z0-9._-]+/)",
)


@dataclass(frozen=True, slots=True)
class Finding:
    """Single PII or secret violation."""

    path: str
    line_no: int
    rule: str
    detail: str


def scan_text(rel_path: str, content: str) -> list[Finding]:
    """Scan a single file's UTF-8 text and return any PII/secret findings."""
    norm_path = rel_path.replace("\\", "/")
    findings: list[Finding] = []
    in_allowed_secret_test = norm_path in ALLOWED_TEST_SECRET_FILES

    for idx, line in enumerate(content.splitlines(), start=1):
        for match in _BOT_TOKEN_RE.finditer(line):
            tok = match.group(0)
            if in_allowed_secret_test and tok in ALLOWED_TEST_TOKENS:
                continue
            findings.append(Finding(norm_path, idx, "bot_token", "Telegram bot token pattern"))

        if not in_allowed_secret_test:
            for _match in _SECRET_RE.finditer(line):
                findings.append(Finding(norm_path, idx, "secret_key", "API/private key pattern"))

        for match in _NUMERIC_ID_RE.finditer(line):
            num = match.group(0)
            if num in ALLOWED_FAKE_IDS or num in ALLOWED_PUBLIC_EFFECT_IDS:
                continue
            # Ignore obvious synthetic digit strings in test regex vectors.
            if in_allowed_secret_test and (num == "12345678" or num.startswith("123456789")):
                continue
            # Ignore fixed epoch timestamp literals in tests (17xxxxxxxx)
            if norm_path.startswith("tests/") and num.startswith(("17", "16")) and len(num) == 10:
                continue
            findings.append(
                Finding(
                    norm_path, idx, "numeric_id", f"Real-looking numeric ID ({len(num)} digits)"
                )
            )

        for match in _TME_LINK_RE.finditer(line):
            url = match.group(0)
            if "<" in url or "test_demo_bot" in url.lower():
                continue
            findings.append(Finding(norm_path, idx, "tme_link", "Personal t.me link"))

        for _match in _LOCAL_USER_PATH_RE.finditer(line):
            if norm_path == "scripts/check_no_pii.py":
                continue
            findings.append(Finding(norm_path, idx, "local_path", "Local absolute user path"))

    return findings


def _git_files(staged_only: bool) -> list[str]:
    cmd = ["git", "diff", "--cached", "--name-only", "--diff-filter=ACM"]
    if not staged_only:
        cmd = ["git", "ls-files"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)  # noqa: S603
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan repository files for personal IDs and secrets."
    )
    parser.add_argument("--staged", action="store_true", help="Scan only git staged files.")
    parser.add_argument("paths", nargs="*", help="Optional explicit file paths to scan.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    targets = list(args.paths) if args.paths else _git_files(staged_only=args.staged)
    all_findings: list[Finding] = []
    for rel in targets:
        fpath = Path(rel)
        if not fpath.is_file():
            continue
        try:
            text = fpath.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        all_findings.extend(scan_text(rel, text))

    if all_findings:
        for finding in all_findings:
            print(
                f"FAIL [{finding.rule}] {finding.path}:{finding.line_no}: {finding.detail}",
                file=sys.stderr,
            )
        print(f"\nFound {len(all_findings)} PII/secret violation(s).", file=sys.stderr)
        return 1

    print(f"OK: scanned {len(targets)} file(s), 0 PII/secret violations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
