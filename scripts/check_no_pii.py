#!/usr/bin/env python3
"""Pre-commit/CI guardrail: fail if real Telegram IDs, secrets, PII, or user paths appear.

Modes:
  python3 scripts/check_no_pii.py             # scan tracked working-tree files
  python3 scripts/check_no_pii.py --staged    # scan staged git index blobs (never worktree)
  python3 scripts/check_no_pii.py --history   # scan unique blobs reachable from --rev-range
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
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

# RFC 2606 reserved example domains permitted in documentation and test fixtures.
ALLOWED_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "example.invalid",
        "test.invalid",
    }
)

# Existing negative URL-validation fixture (`user@api.telegram.org`) scoped to its test file.
ALLOWED_LITERAL_EMAILS_BY_FILE: dict[str, frozenset[str]] = {
    "tests/test_phase3a_boundaries.py": frozenset({"user@api.telegram.org"}),
    "scripts/check_no_pii.py": frozenset({"user@api.telegram.org"}),
}

# Synthetic test tokens strictly confined to tests/.
ALLOWED_TEST_TOKENS: frozenset[str] = frozenset(
    {
        "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123",
        "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz012-",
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

_DIGIT_TRANS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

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
# Negative Telegram supergroup/channel IDs (-100xxxxxxxxxx) and legacy group IDs (-xxxxxxxx).
_NEGATIVE_GROUP_ID_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?:-100[0-9]{7,12}|-[1-9][0-9]{7,11})(?![A-Za-z0-9-])"
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])"
)
_PHONE_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])(?:\+[1-9][0-9]{0,2}[\s.-]?(?:\(?[0-9]{2,4}\)?[\s.-]?){2,4}[0-9]{2,4}"
    r"|09[0-9]{9})(?![A-Za-z0-9_.-])"
)
_TME_LINK_RE = re.compile(r"https?://t\.me/[A-Za-z0-9_]{3,}", re.I)
_LOCAL_USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\Users\\[^\\\s\"']+|/Users/[^/\s\"']+|/home/[a-zA-Z0-9._-]+/)",
)
_ASCII_RUN_RE = re.compile(rb"[\x20-\x7e]{6,}")
_UNICODE_CTRL_SPLIT_RE = re.compile(r"[\x00-\x1f\x7f]+")


@dataclass(frozen=True, slots=True)
class Finding:
    """Single PII or secret violation."""

    path: str
    line_no: int
    rule: str
    detail: str


def normalize_digits(text: str) -> str:
    """Translate Persian and Arabic-Indic digits to ASCII digits for identifier detection."""
    return text.translate(_DIGIT_TRANS)


def load_denylist(extra_path: Path | None = None, *, repo_root: Path | None = None) -> list[str]:
    """Load private identifier terms from out-of-repo denylist files (never committed)."""
    candidates: list[Path] = []
    if extra_path is not None:
        candidates.append(extra_path)
    env_path = os.environ.get("TG_PII_DENYLIST", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    root = repo_root if repo_root is not None else Path.cwd()
    candidates.append(root / ".pii-denylist.local")

    terms: list[str] = []
    seen: set[str] = set()
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for line in raw.splitlines():
            item = line.strip()
            if not item or item.startswith("#"):
                continue
            key = item.lower()
            if key not in seen:
                seen.add(key)
                terms.append(item)
    return terms


def _is_email_allowed(norm_path: str, email: str) -> bool:
    lower = email.lower()
    domain = lower.rsplit("@", 1)[-1]
    if domain in ALLOWED_EMAIL_DOMAINS:
        return True
    # Strip optional history blob prefix `<sha10>:<path>`.
    base_path = norm_path
    if ":" in norm_path:
        prefix, rest = norm_path.split(":", 1)
        if len(prefix) == 10 and all(ch in "0123456789abcdef" for ch in prefix):
            base_path = rest
    allowed_literals = ALLOWED_LITERAL_EMAILS_BY_FILE.get(base_path)
    return bool(allowed_literals and lower in allowed_literals)


def _strip_history_prefix(norm_path: str) -> str:
    if ":" in norm_path:
        prefix, rest = norm_path.split(":", 1)
        if len(prefix) == 10 and all(ch in "0123456789abcdef" for ch in prefix):
            return rest
    return norm_path


def _check_phone_matches(
    candidate_line: str,
    norm_path: str,
    line_no: int,
    *,
    rule: str,
    detail: str,
    raw_line: str | None = None,
) -> list[Finding]:
    found: list[Finding] = []
    for match in _PHONE_RE.finditer(candidate_line):
        if raw_line is not None and raw_line[match.start() : match.end()] == match.group(0):
            continue
        digits = "".join(ch for ch in match.group(0) if ch.isdigit())
        if 10 <= len(digits) <= 15:
            found.append(Finding(norm_path, line_no, rule, detail))
    return found


def _scan_line(
    norm_path: str,
    idx: int,
    line: str,
    *,
    denylist: Sequence[str],
    check_normalized_only_rules: bool = True,
) -> list[Finding]:
    base_path = _strip_history_prefix(norm_path)
    in_allowed_secret_test = base_path in ALLOWED_TEST_SECRET_FILES
    findings: list[Finding] = []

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
        # Ignore fixed epoch timestamp literals in tests (16xxxxxxxx / 17xxxxxxxx)
        if base_path.startswith("tests/") and num.startswith(("17", "16")) and len(num) == 10:
            continue
        findings.append(
            Finding(norm_path, idx, "numeric_id", f"Real-looking numeric ID ({len(num)} digits)")
        )

    for _match in _NEGATIVE_GROUP_ID_RE.finditer(line):
        findings.append(Finding(norm_path, idx, "negative_group_id", "Telegram group/channel ID"))

    for match in _EMAIL_RE.finditer(line):
        if _is_email_allowed(norm_path, match.group(0)):
            continue
        findings.append(Finding(norm_path, idx, "email", "Email address pattern"))

    findings.extend(
        _check_phone_matches(line, norm_path, idx, rule="phone", detail="Phone number pattern")
    )

    for match in _TME_LINK_RE.finditer(line):
        url = match.group(0)
        if "<" in url or "test_demo_bot" in url.lower():
            continue
        findings.append(Finding(norm_path, idx, "tme_link", "Personal t.me link"))

    for _match in _LOCAL_USER_PATH_RE.finditer(line):
        if base_path == "scripts/check_no_pii.py":
            continue
        findings.append(Finding(norm_path, idx, "local_path", "Local absolute user path"))

    norm_line = normalize_digits(line)
    if check_normalized_only_rules and norm_line != line:
        for match in _NUMERIC_ID_RE.finditer(norm_line):
            num = match.group(0)
            if line[match.start() : match.end()] == num:
                continue
            if num in ALLOWED_FAKE_IDS or num in ALLOWED_PUBLIC_EFFECT_IDS:
                continue
            findings.append(
                Finding(
                    norm_path,
                    idx,
                    "persian_numeric_id",
                    f"Localized-digit numeric ID ({len(num)} digits)",
                )
            )
        for match in _NEGATIVE_GROUP_ID_RE.finditer(norm_line):
            if line[match.start() : match.end()] == match.group(0):
                continue
            findings.append(
                Finding(norm_path, idx, "persian_group_id", "Localized-digit group/channel ID")
            )
        findings.extend(
            _check_phone_matches(
                norm_line,
                norm_path,
                idx,
                rule="persian_phone",
                detail="Localized-digit phone number pattern",
                raw_line=line,
            )
        )

    if denylist:
        low_raw = line.lower()
        low_norm = norm_line.lower()
        for term in denylist:
            t_low = term.lower()
            t_norm = normalize_digits(t_low)
            if t_low in low_raw or t_norm in low_norm:
                findings.append(Finding(norm_path, idx, "denylist", "Matches private denylist"))
                break

    return findings


def scan_text(
    rel_path: str,
    content: str,
    *,
    denylist: Sequence[str] = (),
) -> list[Finding]:
    """Scan a single file's UTF-8 text and return any PII/secret findings."""
    norm_path = rel_path.replace("\\", "/")
    findings: list[Finding] = []
    for idx, line in enumerate(content.splitlines(), start=1):
        findings.extend(_scan_line(norm_path, idx, line, denylist=denylist))
    return findings


def scan_filename(rel_path: str, *, denylist: Sequence[str] = ()) -> list[Finding]:
    """Scan a file path itself for embedded IDs, tokens, emails, phones, or denylist terms."""
    norm_path = rel_path.replace("\\", "/")
    base_name = _strip_history_prefix(norm_path)
    raw = _scan_line(base_name, 0, base_name, denylist=denylist)
    return [Finding(norm_path, 0, f"filename:{f.rule}", f.detail) for f in raw]


def _extract_binary_strings(data: bytes) -> list[str]:
    runs: list[str] = []
    seen: set[str] = set()
    for match in _ASCII_RUN_RE.finditer(data):
        text = match.group(0).decode("ascii", errors="ignore").strip()
        if len(text) >= 6 and text not in seen:
            seen.add(text)
            runs.append(text)
    decoded = data.decode("utf-8", errors="ignore")
    for part in _UNICODE_CTRL_SPLIT_RE.split(decoded):
        text = part.strip()
        if len(text) >= 6 and text not in seen:
            seen.add(text)
            runs.append(text)
    return runs


def scan_bytes(
    rel_path: str,
    data: bytes,
    *,
    denylist: Sequence[str] = (),
) -> list[Finding]:
    """Scan filename and content (UTF-8 text or printable strings inside binary blobs)."""
    norm_path = rel_path.replace("\\", "/")
    findings = scan_filename(norm_path, denylist=denylist)
    if b"\x00" not in data:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            pass
        else:
            findings.extend(scan_text(norm_path, text, denylist=denylist))
            return findings

    for run in _extract_binary_strings(data):
        for finding in _scan_line(norm_path, 0, run, denylist=denylist):
            findings.append(Finding(norm_path, 0, f"binary:{finding.rule}", finding.detail))
    return findings


def _git_bin() -> str:
    return shutil.which("git") or "git"


def _git_files(staged_only: bool) -> list[str]:
    git = _git_bin()
    cmd = [git, "diff", "--cached", "--name-only", "--diff-filter=ACMR"]
    if not staged_only:
        cmd = [git, "ls-files"]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=True)  # noqa: S603
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _git_staged_blob(rel_path: str) -> bytes:
    """Read raw staged blob bytes directly from the git index (never the working tree)."""
    proc = subprocess.run(  # noqa: S603
        [_git_bin(), "show", f":{rel_path}"],
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _scan_history(rev_range: str, *, denylist: Sequence[str]) -> tuple[int, list[Finding]]:
    git = _git_bin()
    proc = subprocess.run(  # noqa: S603
        [git, "rev-list", "--objects", rev_range],
        capture_output=True,
        text=True,
        check=True,
    )
    objects: list[tuple[str, str]] = []
    seen_shas: set[str] = set()
    for line in proc.stdout.splitlines():
        parts = line.strip().split(" ", 1)
        if len(parts) != 2:
            continue
        sha, rel = parts
        if sha in seen_shas or not rel:
            continue
        seen_shas.add(sha)
        objects.append((sha, rel))

    if not objects:
        return 0, []

    batch_input = "\n".join(sha for sha, _ in objects).encode("ascii") + b"\n"
    batch_proc = subprocess.run(  # noqa: S603
        [git, "cat-file", "--batch"],
        input=batch_input,
        capture_output=True,
        check=True,
    )
    raw = batch_proc.stdout
    path_by_sha = dict(objects)
    findings: list[Finding] = []
    pos = 0
    scanned = 0
    total = len(raw)
    while pos < total:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            break
        header = raw[pos:nl].decode("ascii", errors="replace").strip()
        pos = nl + 1
        hparts = header.split()
        if len(hparts) < 3:
            continue
        sha, obj_type, size_str = hparts[0], hparts[1], hparts[2]
        size = int(size_str)
        blob = raw[pos : pos + size]
        pos += size + 1  # skip trailing LF
        if obj_type != "blob":
            continue
        rel = path_by_sha.get(sha, sha)
        scanned += 1
        findings.extend(scan_bytes(f"{sha[:10]}:{rel}", blob, denylist=denylist))
    return scanned, findings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan repository files, staged blobs, or git history for PII and secrets."
    )
    parser.add_argument(
        "--staged",
        action="store_true",
        help="Scan staged git index blobs (`git show :path`) instead of working-tree files.",
    )
    parser.add_argument(
        "--history",
        action="store_true",
        help="Scan unique blobs reachable from --rev-range across git commit history.",
    )
    parser.add_argument(
        "--rev-range",
        default="HEAD",
        help="Git revision range used with --history (default: HEAD).",
    )
    parser.add_argument(
        "--denylist",
        type=Path,
        default=None,
        help="Optional out-of-repo file listing private identifiers (one per line).",
    )
    parser.add_argument("paths", nargs="*", help="Optional explicit file paths to scan.")
    args = parser.parse_args(list(argv) if argv is not None else None)

    denylist = load_denylist(args.denylist)
    all_findings: list[Finding] = []
    scanned_count = 0

    if args.history:
        scanned_count, all_findings = _scan_history(args.rev_range, denylist=denylist)
    elif args.staged:
        targets = list(args.paths) if args.paths else _git_files(staged_only=True)
        for rel in targets:
            try:
                data = _git_staged_blob(rel)
            except subprocess.CalledProcessError:
                all_findings.append(
                    Finding(rel, 0, "staged_read_error", "Failed to read staged blob")
                )
                continue
            scanned_count += 1
            all_findings.extend(scan_bytes(rel, data, denylist=denylist))
    else:
        targets = list(args.paths) if args.paths else _git_files(staged_only=False)
        for rel in targets:
            fpath = Path(rel)
            if not fpath.is_file():
                continue
            try:
                data = fpath.read_bytes()
            except OSError:
                continue
            scanned_count += 1
            all_findings.extend(scan_bytes(rel, data, denylist=denylist))

    if all_findings:
        for finding in all_findings:
            print(
                f"FAIL [{finding.rule}] {finding.path}:{finding.line_no}: {finding.detail}",
                file=sys.stderr,
            )
        print(f"\nFound {len(all_findings)} PII/secret violation(s).", file=sys.stderr)
        return 1

    print(f"OK: scanned {scanned_count} file(s), 0 PII/secret violations.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
