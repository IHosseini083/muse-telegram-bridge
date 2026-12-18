"""Telegram Bot API 10.5 Rich Message (InputRichMessage) rendering, validation, and chunking.

Representation choice (verified against Bot API 10.5 docs):
`InputRichMessage` requires *exactly one* of `html`, `markdown`, or `blocks`, plus optional
`is_rtl`, `media`, and `skip_entity_detection`. This module uses Telegram Rich HTML (`html`)
as the primary stdlib-only format because the bridge and Muse worker prompts already emit
HTML, while also providing a strict validator for native `blocks` payloads (enforcing Bot API
10.5 expandable quotation `blocks` instead of deprecated `text`, table `align`/`valign`,
inline-only cells, and raw unescaped LaTeX formulas).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any

from telegram_bridge.config import TelegramLimits
from telegram_bridge.errors import ErrorClass, ValidationError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.presentation.html_render import build_typewriter_frames, strip_html

_LOGGER = get_logger("telegram_bridge.rich")

_RICH_CONSTRUCT_RE = re.compile(
    r"<\s*(?:table|details|h[1-6]|ul|ol|hr|math)\b"
    r"|<\s*input\b[^>]*type\s*=\s*['\"]?checkbox['\"]?"
    r"|<\s*li\b[^>]*>\s*\[[ xX]\]"
    r"|\$\$[^$]+\$\$",
    re.IGNORECASE | re.DOTALL,
)
_STRUCTURAL_LONG_RE = re.compile(
    r"<\s*(?:blockquote|pre|h[1-6]|ul|ol|table|details)\b",
    re.IGNORECASE,
)
_BR_TAG_RE = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_TG_MEDIA_URI_RE = re.compile(
    r"tg://(?:photo|video|document|animation|audio|sticker|media)\b",
    re.IGNORECASE,
)
_BLOCK_FORMULA_RE = re.compile(r"\$\$(.+?)\$\$", re.DOTALL)
_ARABIC_CHAR_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")

_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "p",
        "div",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "ul",
        "ol",
        "li",
        "table",
        "tr",
        "blockquote",
        "details",
        "pre",
        "hr",
        "math",
    }
)
_VOID_TAGS: frozenset[str] = frozenset({"hr", "img", "br", "input"})
_TABLE_CELL_TAGS: frozenset[str] = frozenset({"td", "th"})
_DISALLOWED_IN_CELL_TAGS: frozenset[str] = frozenset(
    {
        "table",
        "tr",
        "ul",
        "ol",
        "li",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "details",
        "blockquote",
        "pre",
        "hr",
        "div",
        "p",
    }
)
_VALID_ALIGN: frozenset[str] = frozenset({"left", "center", "right"})
_VALID_VALIGN: frozenset[str] = frozenset({"top", "middle", "bottom"})


@dataclass(frozen=True, slots=True)
class RichValidationResult:
    """Result of local Bot API 10.5 Rich Message limit validation."""

    ok: bool
    reason: str = ""
    char_count: int = 0
    block_count: int = 0
    max_depth: int = 0
    media_count: int = 0
    max_table_cols: int = 0


class _RichHtmlInspector(HTMLParser):
    """Stdlib HTMLParser measuring Bot API 10.5 rich structural limits."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.block_count = 0
        self.current_depth = 0
        self.max_depth = 0
        self.media_count = 0
        self.max_table_cols = 0
        self._row_cols_stack: list[int] = []
        self._cell_depth = 0
        self._alt_chars = 0
        self._text_parts: list[str] = []
        self._stack: list[str] = []
        self.error: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}

        if self._cell_depth > 0 and lower in _DISALLOWED_IN_CELL_TAGS:
            self.error = f"table cells allow inline formatting only (disallowed <{lower}>)"
            return

        if lower in _TABLE_CELL_TAGS:
            self._cell_depth += 1
            if self._row_cols_stack:
                self._row_cols_stack[-1] += 1
                if self._row_cols_stack[-1] > self.max_table_cols:
                    self.max_table_cols = self._row_cols_stack[-1]

        if lower == "tr":
            self._row_cols_stack.append(0)

        if lower == "img":
            self.media_count += 1
            alt_val = attr_map.get("alt", "")
            if alt_val:
                self._alt_chars += len(alt_val)
        else:
            for attr_val in attr_map.values():
                if _TG_MEDIA_URI_RE.search(attr_val):
                    self.media_count += 1

        if lower in _BLOCK_TAGS:
            self.block_count += 1
            if lower not in _VOID_TAGS:
                self.current_depth += 1
                if self.current_depth > self.max_depth:
                    self.max_depth = self.current_depth
                self._stack.append(lower)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if self._cell_depth > 0 and lower in _DISALLOWED_IN_CELL_TAGS:
            self.error = f"table cells allow inline formatting only (disallowed <{lower}>)"
            return
        if lower == "img":
            self.media_count += 1
            alt_val = attr_map.get("alt", "")
            if alt_val:
                self._alt_chars += len(alt_val)
        if lower in _BLOCK_TAGS:
            self.block_count += 1
            if self.current_depth + 1 > self.max_depth:
                self.max_depth = self.current_depth + 1

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _TABLE_CELL_TAGS and self._cell_depth > 0:
            self._cell_depth -= 1
        if lower == "tr" and self._row_cols_stack:
            self._row_cols_stack.pop()
        if lower in _BLOCK_TAGS and lower not in _VOID_TAGS and lower in self._stack:
            # Pop down to matching tag if present so depth tracks accurately.
            while self._stack:
                popped = self._stack.pop()
                self.current_depth = max(0, self.current_depth - 1)
                if popped == lower:
                    break

    def handle_data(self, data: str) -> None:
        self._text_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._text_parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._text_parts.append(f"&#{name};")

    @property
    def text_and_alt_chars(self) -> int:
        raw_text = "".join(self._text_parts)
        return len(raw_text) + self._alt_chars


def normalize_rich_html(html_text: str) -> str:
    """Normalize minor HTML quirks (`<br>` -> newline) without touching LaTeX formulas."""
    return _BR_TAG_RE.sub("\n", html_text).strip()


def should_use_rich(
    html_text: str,
    *,
    explicit: bool = False,
    limits: TelegramLimits | None = None,
) -> bool:
    """Selectively enable Rich Messages only when content genuinely benefits.

    Short/simple replies stay on plain HTML `sendMessage`. Structured answers with
    tables, collapsible `<details>`, headings, lists, task lists, LaTeX math, or long
    structured outputs (> plain text cap with blocks) qualify for `sendRichMessage`.
    """
    if not html_text or not html_text.strip():
        return False
    if explicit:
        return True
    if _RICH_CONSTRUCT_RE.search(html_text):
        return True
    lim = limits or TelegramLimits()
    plain = strip_html(html_text)
    return len(plain) > lim.text_limit and bool(_STRUCTURAL_LONG_RE.search(html_text))


def detect_rich_rtl(html_text: str, ui_lang: str = "fa") -> bool:
    """Determine `InputRichMessage.is_rtl` from visible prose script (excluding code/LaTeX)."""
    cleaned = re.sub(r"<pre\b[^>]*>.*?</pre>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<code\b[^>]*>.*?</code>", " ", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = _BLOCK_FORMULA_RE.sub(" ", cleaned)
    plain = strip_html(cleaned)
    arabic = len(_ARABIC_CHAR_RE.findall(plain))
    latin = len(_LATIN_CHAR_RE.findall(plain))
    total = arabic + latin
    if total == 0:
        return ui_lang == "fa"
    return (arabic / total) >= 0.35


def validate_rich_html(
    html_text: str,
    *,
    limits: TelegramLimits | None = None,
) -> RichValidationResult:
    """Validate Telegram Rich HTML against Bot API 10.5 limits before sending."""
    lim = limits or TelegramLimits()
    normalized = normalize_rich_html(html_text)
    if not normalized:
        return RichValidationResult(ok=False, reason="empty rich message")

    inspector = _RichHtmlInspector()
    try:
        inspector.feed(normalized)
        inspector.close()
    except Exception as exc:
        log_event(
            _LOGGER,
            logging.WARNING,
            "api_error",
            method="validate_rich_html",
            error_class=ErrorClass.USER_INPUT.value,
            error=str(exc),
            exc_info=True,
        )
        return RichValidationResult(ok=False, reason=f"malformed rich HTML: {exc}")

    if inspector.error:
        return RichValidationResult(
            ok=False,
            reason=inspector.error,
            char_count=inspector.text_and_alt_chars,
            block_count=inspector.block_count,
            max_depth=inspector.max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )

    # Count paragraph blocks separated by blank lines when no explicit block wrappers exist,
    # plus block-level `$$...$$` formulas.
    formula_blocks = len(_BLOCK_FORMULA_RE.findall(normalized))
    implicit_paragraphs = (
        len([p for p in re.split(r"\n{2,}", normalized) if p.strip()])
        if inspector.block_count == 0
        else 0
    )
    total_blocks = max(1, inspector.block_count + implicit_paragraphs + formula_blocks)
    # Count raw UTF-8 characters (including formula source and alt text).
    char_count = max(len(normalized), inspector.text_and_alt_chars)
    max_depth = max(1, inspector.max_depth)

    if char_count > lim.rich_max_chars:
        return RichValidationResult(
            ok=False,
            reason=f"rich message exceeds {lim.rich_max_chars} char limit ({char_count})",
            char_count=char_count,
            block_count=total_blocks,
            max_depth=max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )
    if total_blocks > lim.rich_max_blocks:
        return RichValidationResult(
            ok=False,
            reason=f"rich message exceeds {lim.rich_max_blocks} block limit ({total_blocks})",
            char_count=char_count,
            block_count=total_blocks,
            max_depth=max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )
    if max_depth > lim.rich_max_nesting:
        return RichValidationResult(
            ok=False,
            reason=f"rich message exceeds {lim.rich_max_nesting} nesting levels ({max_depth})",
            char_count=char_count,
            block_count=total_blocks,
            max_depth=max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )
    if inspector.media_count > lim.rich_max_media:
        return RichValidationResult(
            ok=False,
            reason=(
                f"rich message exceeds {lim.rich_max_media} media limit ({inspector.media_count})"
            ),
            char_count=char_count,
            block_count=total_blocks,
            max_depth=max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )
    if inspector.max_table_cols > lim.rich_max_table_cols:
        return RichValidationResult(
            ok=False,
            reason=(
                f"rich table exceeds {lim.rich_max_table_cols} column limit "
                f"({inspector.max_table_cols})"
            ),
            char_count=char_count,
            block_count=total_blocks,
            max_depth=max_depth,
            media_count=inspector.media_count,
            max_table_cols=inspector.max_table_cols,
        )

    return RichValidationResult(
        ok=True,
        char_count=char_count,
        block_count=total_blocks,
        max_depth=max_depth,
        media_count=inspector.media_count,
        max_table_cols=inspector.max_table_cols,
    )


def validate_rich_blocks(
    blocks: Sequence[Mapping[str, Any]],
    *,
    limits: TelegramLimits | None = None,
) -> RichValidationResult:
    """Validate native Bot API 10.5 `InputRichBlock[]` arrays against all limits & rules.

    Enforces:
    - Bot API 10.5 expandable quotation rule (`blocks` required, deprecated `text` rejected)
    - Table `align`/`valign` validity, column cap (<= 20), inline-only cell content
    - Raw unescaped LaTeX inside formula nodes (no HTML entity escaping like `&lt;`/`&amp;`)
    - Total chars <= 32,768, total blocks <= 500, nesting <= 16, media <= 50
    """
    lim = limits or TelegramLimits()
    if not blocks:
        return RichValidationResult(ok=False, reason="empty blocks array")

    stats = {"chars": 0, "blocks": 0, "max_depth": 0, "media": 0, "max_cols": 0}

    def _walk(node: Mapping[str, Any], depth: int) -> str | None:
        stats["blocks"] += 1
        if depth > stats["max_depth"]:
            stats["max_depth"] = depth
        if depth > lim.rich_max_nesting:
            return f"rich blocks exceed {lim.rich_max_nesting} nesting levels"
        if stats["blocks"] > lim.rich_max_blocks:
            return f"rich blocks exceed {lim.rich_max_blocks} block limit"

        btype = str(node.get("type") or "")
        if not btype:
            return "block missing required 'type'"

        # Bot API 10.5 breaking change: expandable quotations use `blocks`, NOT deprecated `text`.
        if btype == "expandable_block_quotation":
            if "text" in node:
                return "expandable_block_quotation must use 'blocks' (not deprecated 'text')"
            sub = node.get("blocks")
            if not isinstance(sub, list) or not sub:
                return "expandable_block_quotation requires non-empty 'blocks'"

        # Formula nodes must hold raw unescaped LaTeX (counted toward 32,768 chars).
        if btype in ("mathematical_expression", "formula"):
            formula = node.get("expression") or node.get("formula") or node.get("text")
            if not isinstance(formula, str) or not formula.strip():
                return f"{btype} requires non-empty LaTeX expression"
            if any(ent in formula for ent in ("&lt;", "&gt;", "&amp;")):
                return f"{btype} must contain raw unescaped LaTeX (found HTML entity)"
            stats["chars"] += len(formula)

        if btype in ("photo", "video", "document", "animation", "audio", "media"):
            stats["media"] += 1
            alt = node.get("alt") or node.get("caption")
            if isinstance(alt, str):
                stats["chars"] += len(alt)

        for text_key in ("text", "title", "summary", "alt"):
            val = node.get(text_key)
            if isinstance(val, str) and btype not in ("mathematical_expression", "formula"):
                stats["chars"] += len(val)

        if btype == "table":
            if "align" in node and node["align"] not in _VALID_ALIGN:
                return f"invalid table align: {node['align']}"
            if "valign" in node and node["valign"] not in _VALID_VALIGN:
                return f"invalid table valign: {node['valign']}"
            rows = node.get("rows")
            if not isinstance(rows, list) or not rows:
                return "table requires non-empty 'rows'"
            for row in rows:
                stats["blocks"] += 1
                if not isinstance(row, list):
                    return "table row must be a list of cells"
                if len(row) > stats["max_cols"]:
                    stats["max_cols"] = len(row)
                if len(row) > lim.rich_max_table_cols:
                    return f"table row exceeds {lim.rich_max_table_cols} column limit"
                for cell in row:
                    if not isinstance(cell, Mapping):
                        return "table cell must be an object"
                    if "align" in cell and cell["align"] not in _VALID_ALIGN:
                        return f"invalid cell align: {cell['align']}"
                    if "valign" in cell and cell["valign"] not in _VALID_VALIGN:
                        return f"invalid cell valign: {cell['valign']}"
                    if "blocks" in cell:
                        # Table cells allow inline formatting only (no nested structural blocks).
                        return "table cells allow inline formatting only (no nested blocks)"
                    ctext = cell.get("text")
                    if isinstance(ctext, str):
                        stats["chars"] += len(ctext)

        for list_key in ("blocks", "items"):
            children = node.get(list_key)
            if isinstance(children, list):
                for child in children:
                    if isinstance(child, Mapping):
                        err = _walk(child, depth + 1)
                        if err:
                            return err
                    elif isinstance(child, str):
                        stats["blocks"] += 1
                        stats["chars"] += len(child)
        return None

    for item in blocks:
        if not isinstance(item, Mapping):
            return RichValidationResult(ok=False, reason="block entry must be a mapping")
        err = _walk(item, 1)
        if err:
            return RichValidationResult(
                ok=False,
                reason=err,
                char_count=stats["chars"],
                block_count=stats["blocks"],
                max_depth=stats["max_depth"],
                media_count=stats["media"],
                max_table_cols=stats["max_cols"],
            )

    if stats["chars"] > lim.rich_max_chars:
        return RichValidationResult(
            ok=False,
            reason=f"rich blocks exceed {lim.rich_max_chars} char limit ({stats['chars']})",
            char_count=stats["chars"],
            block_count=stats["blocks"],
            max_depth=stats["max_depth"],
            media_count=stats["media"],
            max_table_cols=stats["max_cols"],
        )
    if stats["media"] > lim.rich_max_media:
        return RichValidationResult(
            ok=False,
            reason=f"rich blocks exceed {lim.rich_max_media} media limit ({stats['media']})",
            char_count=stats["chars"],
            block_count=stats["blocks"],
            max_depth=stats["max_depth"],
            media_count=stats["media"],
            max_table_cols=stats["max_cols"],
        )

    return RichValidationResult(
        ok=True,
        char_count=stats["chars"],
        block_count=stats["blocks"],
        max_depth=stats["max_depth"],
        media_count=stats["media"],
        max_table_cols=stats["max_cols"],
    )


def build_input_rich_message(
    html_text: str,
    *,
    is_rtl: bool | None = None,
    ui_lang: str = "fa",
    limits: TelegramLimits | None = None,
) -> dict[str, Any]:
    """Build and locally validate an `InputRichMessage` dict using Rich HTML.

    Raises `ValidationError` when any Bot API 10.5 structural or size limit is exceeded.
    """
    normalized = normalize_rich_html(html_text)
    check = validate_rich_html(normalized, limits=limits)
    if not check.ok:
        raise ValidationError(check.reason)
    resolved_rtl = detect_rich_rtl(normalized, ui_lang) if is_rtl is None else bool(is_rtl)
    payload: dict[str, Any] = {"html": normalized}
    if resolved_rtl:
        payload["is_rtl"] = True
    return payload


def _extract_top_level_segments(html_text: str) -> list[str]:
    """Split rich HTML into top-level structural units so chunking never breaks tags."""
    segments: list[str] = []
    pos = 0
    depth = 0
    buf: list[str] = []
    token_re = re.compile(r"<(/?)([a-zA-Z0-9_-]+)(?:\s[^>]*)?(/?)>|(\n\n+)")
    for match in token_re.finditer(html_text):
        start, end = match.span()
        if start > pos:
            buf.append(html_text[pos:start])
        pos = end
        raw = match.group(0)
        is_close, tag_name, self_close, blank_sep = match.groups()
        if blank_sep is not None:
            if depth == 0:
                piece = "".join(buf).strip()
                if piece:
                    segments.append(piece)
                buf.clear()
            else:
                buf.append(raw)
            continue

        lower = tag_name.lower()
        buf.append(raw)
        if lower in _BLOCK_TAGS and lower not in _VOID_TAGS and not self_close:
            if is_close:
                depth = max(0, depth - 1)
                if depth == 0:
                    piece = "".join(buf).strip()
                    if piece:
                        segments.append(piece)
                    buf.clear()
            else:
                if depth == 0 and len(buf) > 1:
                    leading = "".join(buf[:-1]).strip()
                    if leading:
                        segments.append(leading)
                    buf = [raw]
                depth += 1

    if pos < len(html_text):
        buf.append(html_text[pos:])
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def split_rich_html(
    html_text: str,
    *,
    limits: TelegramLimits | None = None,
) -> list[str]:
    """Split oversized Rich HTML into valid Bot API 10.5 chunks on block boundaries.

    Returns an empty list if any individual segment violates structural limits (e.g. >16
    nesting, >20 table columns, block tag inside `<td>`, or single block > 32,768 chars),
    signaling the caller to fall back cleanly to plain HTML splitting.
    """
    lim = limits or TelegramLimits()
    normalized = normalize_rich_html(html_text)
    if not normalized:
        return []
    direct = validate_rich_html(normalized, limits=lim)
    if direct.ok:
        return [normalized]

    segments = _extract_top_level_segments(normalized)
    if not segments:
        return []

    chunks: list[str] = []
    current: list[str] = []
    for seg in segments:
        seg_check = validate_rich_html(seg, limits=lim)
        if not seg_check.ok:
            return []
        candidate = "\n\n".join([*current, seg]) if current else seg
        cand_check = validate_rich_html(candidate, limits=lim)
        if cand_check.ok:
            current.append(seg)
        else:
            if current:
                chunks.append("\n\n".join(current))
            current = [seg]
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def rich_to_plain_text(rich_message: Mapping[str, Any]) -> str:
    """Extract plain text from any `InputRichMessage` (`html`, `markdown`, or `blocks`)."""
    html_val = rich_message.get("html")
    if isinstance(html_val, str):
        # Insert whitespace on tag boundaries so adjacent blocks don't glue tokens together
        # (critical for SecretGuard word/token boundary matching and clean history logs).
        spaced = re.sub(
            r"</?(?:p|div|h[1-6]|ul|ol|li|table|tr|td|th|blockquote|details|summary|pre|hr|math)\b[^>]*>",
            " ",
            html_val,
            flags=re.IGNORECASE,
        )
        return re.sub(r"[ \t]+", " ", strip_html(spaced)).strip()
    md = rich_message.get("markdown")
    if isinstance(md, str):
        return md.strip()
    blocks = rich_message.get("blocks")
    if not isinstance(blocks, list):
        return ""
    parts: list[str] = []

    def _collect(node: Any) -> None:
        if isinstance(node, str):
            if node.strip():
                parts.append(node.strip())
        elif isinstance(node, Mapping):
            for k in ("title", "summary", "text", "expression", "formula", "alt", "caption"):
                v = node.get(k)
                if isinstance(v, str) and v.strip():
                    parts.append(v.strip())
            for k in ("blocks", "items", "rows"):
                child = node.get(k)
                if isinstance(child, list):
                    for item in child:
                        _collect(item)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    _collect(blocks)
    return "\n".join(parts)


def build_rich_typewriter_frames(
    html_text: str,
    *,
    fractions: Sequence[float] = (0.30, 0.65, 0.90),
    cursor: str = "▍",
    ui_lang: str = "fa",
    is_rtl: bool | None = None,
    limits: TelegramLimits | None = None,
) -> list[dict[str, Any]]:
    """Build up to 3 structurally valid `InputRichMessage` frames for `sendRichMessageDraft`.

    Reveals top-level blocks progressively so tables, `<details>`, and LaTeX formulas are
    never sliced mid-structure. Every emitted frame is locally validated against Bot API
    10.5 limits and carries a consistent `is_rtl` flag.
    """
    lim = limits or TelegramLimits()
    normalized = normalize_rich_html(html_text)
    if not normalized or not validate_rich_html(normalized, limits=lim).ok:
        return []

    resolved_rtl = detect_rich_rtl(normalized, ui_lang) if is_rtl is None else bool(is_rtl)
    segments = _extract_top_level_segments(normalized)
    raw_frames: list[str] = []

    if len(segments) >= 2:
        cum_lengths: list[int] = []
        running = 0
        for seg in segments:
            running += max(1, len(strip_html(seg)))
            cum_lengths.append(running)
        total = cum_lengths[-1]
        seen_counts: set[int] = set()
        for frac in fractions:
            target = max(1, int(total * frac))
            count = 1
            for idx, cum in enumerate(cum_lengths, start=1):
                count = idx
                if cum >= target:
                    break
            if count >= len(segments) and len(seen_counts) > 0:
                continue
            if count in seen_counts:
                continue
            seen_counts.add(count)
            joined = "\n\n".join(segments[:count])
            raw_frames.append(f"{joined}\n{cursor}")
    else:
        # Single block: only slice safely if it contains no atomic table/formula/details.
        if re.search(r"<\s*(?:table|details|math)\b|\$\$", normalized, re.IGNORECASE):
            raw_frames.append(f"{normalized}\n{cursor}")
        else:
            raw_frames.extend(
                build_typewriter_frames(normalized, fractions=fractions, cursor=cursor)
            )

    validated: list[dict[str, Any]] = []
    for frame_html in raw_frames:
        try:
            validated.append(
                build_input_rich_message(
                    frame_html,
                    is_rtl=resolved_rtl,
                    ui_lang=ui_lang,
                    limits=lim,
                )
            )
        except ValidationError:
            continue
    return validated
