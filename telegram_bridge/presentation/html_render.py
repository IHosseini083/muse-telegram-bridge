"""Telegram HTML rendering, UTF-16 measurement, and tag-balanced chunk splitting."""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from typing import Any

from telegram_bridge.config import TelegramLimits
from telegram_bridge.presentation.i18n import DEFAULT_LOCALE, normalize_locale, t

_TAG_RE = re.compile(r"(<[^>]+>)")
_CLOSE_TAG_RE = re.compile(r"^</\s*([a-zA-Z0-9-]+)")
_OPEN_TAG_RE = re.compile(r"^<\s*([a-zA-Z0-9-]+)")
_ENTITY_OR_CHAR_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);|.", re.S)
_CODE_LANG_RE = re.compile(r'<pre>\s*<code\s+class="language-([a-zA-Z0-9_+-]+)"', re.I)
_VOID_TAGS: frozenset[str] = frozenset({"br", "hr", "img"})

_DEFAULT_LIMITS = TelegramLimits()

_LANG_EXTENSIONS: dict[str, str] = {
    "python": ".py",
    "py": ".py",
    "javascript": ".js",
    "js": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "bash": ".sh",
    "sh": ".sh",
    "shell": ".sh",
    "json": ".json",
    "yaml": ".yaml",
    "yml": ".yml",
    "html": ".html",
    "css": ".css",
    "sql": ".sql",
    "go": ".go",
    "rust": ".rs",
    "rs": ".rs",
    "c": ".c",
    "cpp": ".cpp",
    "java": ".java",
    "diff": ".diff",
    "toml": ".toml",
    "xml": ".xml",
}


def utf16_len(plain_text: str) -> int:
    """Measure string length in UTF-16 code units (Telegram's entity/limit unit)."""
    return len(plain_text.encode("utf-16-le")) // 2


def strip_html(html_text: str) -> str:
    """Convert Telegram HTML to plain text with entities unescaped."""
    text = re.sub(r"<br\s*/?>", "\n", html_text or "", flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def visible_len(html_text: str) -> int:
    """Return exact visible length in UTF-16 code units after entity parsing."""
    if not html_text:
        return 0
    text = re.sub(r"<br\s*/?>", "\n", html_text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return utf16_len(html.unescape(text))


def _token_visible_len(token: str) -> int:
    if token.startswith("<"):
        if re.fullmatch(r"<br\s*/?>", token, flags=re.I):
            return 1
        return 0
    return utf16_len(html.unescape(token))


def _stack_apply(stack: list[tuple[str, str]], token: str) -> None:
    if not token.startswith("<"):
        return
    close_match = _CLOSE_TAG_RE.match(token)
    if close_match:
        name = close_match.group(1).lower()
        for idx in range(len(stack) - 1, -1, -1):
            if stack[idx][0] == name:
                del stack[idx:]
                break
        return
    open_match = _OPEN_TAG_RE.match(token)
    if open_match:
        name = open_match.group(1).lower()
        if name not in _VOID_TAGS and not token.endswith("/>"):
            stack.append((name, token))


def _split_oversized_token(token: str, max_units: int) -> list[str]:
    """Split an oversized token safely without breaking HTML entities or UTF-16 pairs."""
    if max_units <= 0:
        return [token]
    atoms = _ENTITY_OR_CHAR_RE.findall(token)
    parts: list[str] = []
    buf: list[str] = []
    buf_len = 0
    for atom in atoms:
        atom_len = utf16_len(html.unescape(atom))
        if buf and buf_len + atom_len > max_units:
            parts.append("".join(buf))
            buf = [atom]
            buf_len = atom_len
        else:
            buf.append(atom)
            buf_len += atom_len
    if buf:
        parts.append("".join(buf))
    return parts


def _compute_breakpoints(tokens: Sequence[str]) -> list[tuple[int, int, str]]:
    """Compute candidate (index, visible_len_before_token, kind) breakpoints in tokens."""
    points: list[tuple[int, int, str]] = []
    acc = 0
    for idx, tok in enumerate(tokens):
        if tok == "\n\n":
            points.append((idx, acc, "para"))
        elif tok == "\n":
            points.append((idx, acc, "line"))
        elif not tok.startswith("<") and tok.isspace():
            points.append((idx, acc, "ws"))
        acc += _token_visible_len(tok)
    return points


def html_split(text: str, limit: int = _DEFAULT_LIMITS.text_limit) -> list[str]:
    """Split Telegram HTML into UTF-16-bounded chunks while keeping all HTML tags balanced.

    Prefers splitting at paragraph boundaries (>=45% of limit), then line breaks (>=30%),
    then whitespace. Only splits inside a single word if that word alone exceeds `limit`,
    never breaking HTML entities or UTF-16 surrogate pairs.
    """
    if not text:
        return [""]
    if limit <= 0:
        return [text]
    if visible_len(text) <= limit:
        return [text]

    raw_tokens: list[str] = []
    for part in _TAG_RE.split(text):
        if not part:
            continue
        if part.startswith("<"):
            raw_tokens.append(part)
        else:
            for sub in re.split(r"(\n\n|\n|[ \t\r\f\v]+)", part):
                if not sub:
                    continue
                if _token_visible_len(sub) > limit:
                    raw_tokens.extend(_split_oversized_token(sub, limit))
                else:
                    raw_tokens.append(sub)

    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0

    def _emit_piece(piece: list[str]) -> list[str]:
        st: list[tuple[str, str]] = []
        for tok in piece:
            _stack_apply(st, tok)
        closing = "".join(f"</{name}>" for name, _ in reversed(st))
        chunk = "".join(piece) + closing
        if strip_html(chunk) or "<pre" in chunk:
            chunks.append(chunk)
        return [raw for _, raw in st]

    def _flush(split_idx: int | None = None) -> None:
        nonlocal cur, cur_len
        if split_idx is None:
            reopen = _emit_piece(cur)
            cur = reopen
            cur_len = 0
            return
        piece = cur[:split_idx]
        # Drop the boundary whitespace/newline token cleanly at the split point.
        drop_boundary = (
            split_idx < len(cur) and not cur[split_idx].startswith("<") and cur[split_idx].isspace()
        )
        rest_start = split_idx + 1 if drop_boundary else split_idx
        rest = cur[rest_start:]
        reopen = _emit_piece(piece)
        cur = reopen + rest
        cur_len = sum(_token_visible_len(t) for t in cur)

    for tok in raw_tokens:
        tl = _token_visible_len(tok)
        while cur_len + tl > limit and cur:
            break_points = _compute_breakpoints(cur)
            chosen: int | None = None
            for kind, frac in (("para", 0.45), ("line", 0.30), ("ws", 0.0)):
                cands = [
                    i
                    for i, pos_len, k in break_points
                    if k == kind and pos_len >= limit * frac and i > 0
                ]
                if cands:
                    chosen = cands[-1]
                    break
            if chosen is not None:
                _flush(chosen)
                # Guard against non-progress if rest itself still overflows on next check.
                if cur_len + tl > limit and cur:
                    _flush(None)
            else:
                _flush(None)
        cur.append(tok)
        cur_len += tl

    if cur:
        _emit_piece(cur)

    return chunks if chunks else [text[:limit]]


def _slice_html_prefix(text: str, target_units: int, *, cursor: str = "▍") -> str:
    """Return a tag-balanced HTML prefix of up to `target_units` UTF-16 code units + cursor.

    Never splits inside an HTML tag, HTML entity (`&amp;`), or UTF-16 surrogate pair/emoji.
    """
    if target_units <= 0 or not text:
        return cursor
    out: list[str] = []
    stack: list[tuple[str, str]] = []
    acc = 0

    for part in _TAG_RE.split(text):
        if not part:
            continue
        if part.startswith("<"):
            part_len = _token_visible_len(part)
            if acc + part_len > target_units and acc > 0:
                break
            out.append(part)
            _stack_apply(stack, part)
            acc += part_len
            continue

        # Walk atomic entities/characters (never splitting &entity; or surrogate pairs).
        for atom in _ENTITY_OR_CHAR_RE.findall(part):
            atom_len = utf16_len(html.unescape(atom))
            if acc + atom_len > target_units:
                closing = "".join(f"</{name}>" for name, _ in reversed(stack))
                return "".join(out) + closing + cursor
            out.append(atom)
            acc += atom_len
        if acc >= target_units:
            break

    closing = "".join(f"</{name}>" for name, _ in reversed(stack))
    return "".join(out) + closing + cursor


def build_typewriter_frames(
    html_text: str,
    *,
    fractions: Sequence[float] = (0.30, 0.65, 0.90),
    cursor: str = "▍",
) -> list[str]:
    """Build tag-balanced progressive HTML reveal frames for typewriter draft streaming."""
    total = visible_len(html_text)
    if total <= 0:
        return []
    frames: list[str] = []
    for frac in fractions:
        clamped = max(0.05, min(0.95, float(frac)))
        target = max(1, int(total * clamped))
        if target >= total:
            target = max(1, total - 1)
        frame = _slice_html_prefix(html_text, target, cursor=cursor)
        if not frames or frame != frames[-1]:
            frames.append(frame)
    return frames


def is_primarily_code_block(text: str, min_chars: int = 1200) -> bool:
    """Return True if text is long and mostly composed of <pre> code blocks."""
    plain_total = visible_len(text)
    if plain_total < min_chars:
        return False
    code_blocks = re.findall(r"<pre[^>]*>.*?</pre>", text, flags=re.S | re.I)
    if not code_blocks:
        return False
    code_len = sum(visible_len(block) for block in code_blocks)
    return code_len >= int(plain_total * 0.65)


def detect_code_extension(text: str) -> str:
    """Infer file extension from `<pre><code class="language-...">`, defaulting to `.md`."""
    match = _CODE_LANG_RE.search(text)
    if not match:
        return ".md"
    return _LANG_EXTENSIONS.get(match.group(1).lower(), ".txt")


def rich_to_basic(text: str) -> str:
    """Convert rich markup (<details>, tables, checklists) into standard Telegram HTML."""
    out = re.sub(
        r"<details[^>]*>(.*?)</details>",
        r"<blockquote expandable>\1</blockquote>",
        text,
        flags=re.S | re.I,
    )

    # Convert simple HTML tables into preformatted rows before stripping table tags.
    def _table_to_pre(match: re.Match[str]) -> str:
        body = match.group(0)
        rows = re.findall(r"<tr[^>]*>(.*?)</tr>", body, flags=re.S | re.I)
        if not rows:
            return re.sub(r"</?(?:table|thead|tbody|tr|td|th)[^>]*>", "\n", body, flags=re.I)
        rendered_rows: list[str] = []
        for row in rows:
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.S | re.I)
            cleaned = [strip_html(c) for c in cells]
            if cleaned:
                rendered_rows.append(" | ".join(cleaned))
        if not rendered_rows:
            return ""
        return "<pre>" + html.escape("\n".join(rendered_rows)) + "</pre>"

    out = re.sub(r"<table[^>]*>.*?</table>", _table_to_pre, out, flags=re.S | re.I)
    out = re.sub(r"</?(?:table|thead|tbody|tr|td|th)[^>]*>", "\n", out, flags=re.I)
    out = out.replace("☐", "⬜️").replace("[ ]", "⬜️").replace("[x]", "☑️").replace("[X]", "☑️")
    return out


def render_export_html(rows: Sequence[dict[str, Any]], lang: str = DEFAULT_LOCALE) -> str:
    """Render conversation history rows as a standalone RTL/LTR-aware light/dark HTML document."""
    locale = normalize_locale(lang)
    direction = "rtl" if locale == "fa" else "ltr"
    user_label = t("export.speaker.user", locale)
    asst_label = t("export.speaker.assistant", locale)
    doc_title = html.escape(t("export.title", locale))
    blocks: list[str] = []
    for row in rows:
        role = row.get("role")
        if role not in ("user", "assistant"):
            continue
        css_cls = "u" if role == "user" else "a"
        speaker = user_label if role == "user" else asst_label
        body = html.escape(str(row.get("text") or ""))
        blocks.append(f"<div class='{css_cls}' dir='auto'><b>{speaker}</b><p>{body}</p></div>")
    joined = "\n".join(blocks)
    return (
        f"<!doctype html><html lang='{locale}' dir='{direction}'><meta charset='utf-8'>"
        f"<title>{doc_title}</title><style>"
        "body{font-family:sans-serif;max-width:720px;margin:auto;padding:16px;"
        "background:#fff;color:#111}"
        "@media(prefers-color-scheme:dark){body{background:#111;color:#eee}}"
        ".u{background:#e8f0fe}.a{background:#f1f1f1}"
        "@media(prefers-color-scheme:dark){.u{background:#1c2b45}.a{background:#222}}"
        "div{border-radius:12px;padding:10px;margin:8px 0}"
        "p{white-space:pre-wrap;overflow-wrap:anywhere;unicode-bidi:plaintext}"
        "</style>" + joined + "</html>"
    )
