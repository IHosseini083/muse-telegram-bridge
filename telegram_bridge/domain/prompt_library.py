"""Helpers for mode experiences (`/image`, `/search`) and the saved prompt library."""

from __future__ import annotations

import html
import re
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

from telegram_bridge.domain.security import validate_https_url
from telegram_bridge.errors import SecurityError
from telegram_bridge.models import ButtonRows, InlineButton, PromptRecord
from telegram_bridge.presentation.i18n import COMMAND_CATALOG, bidi_ltr, format_digits, t

IMAGE_STYLES: tuple[str, ...] = ("photo", "art", "minimal")
IMAGE_SIZES: tuple[str, ...] = ("1:1", "16:9", "9:16")

_SHORTCUT_RE = re.compile(r"^[a-z0-9_]{2,24}$")
_FOLDER_BRACKET_RE = re.compile(r"^\s*\[([^\[\]]{1,24})\]\s*")
_MAX_PROMPT_TAGS = 5
_MAX_SEARCH_BUTTONS = 4


def _normalize_persian(text: str | None) -> str:
    return (text or "").replace("ي", "ی").replace("ك", "ک").lower()


def reserved_command_names() -> frozenset[str]:
    """Return all canonical slash-command names and aliases from COMMAND_CATALOG."""
    names: set[str] = set()
    for meta in COMMAND_CATALOG:
        names.add(meta.name.lower())
        for alias in meta.aliases:
            names.add(alias.lower())
    return frozenset(names)


def parse_image_inline_options(raw: str) -> tuple[str, dict[str, str]]:
    """Extract optional `style:<v>` and `size:<v>` tokens from an `/image` prompt."""
    opts: dict[str, str] = {}
    kept: list[str] = []
    for tok in raw.split():
        low = tok.lower()
        if low.startswith("style:"):
            val = low.split(":", 1)[1].strip()
            if val in IMAGE_STYLES:
                opts["style"] = val
                continue
        elif low.startswith("size:"):
            val = low.split(":", 1)[1].strip()
            if val in IMAGE_SIZES:
                opts["size"] = val
                continue
        kept.append(tok)
    return " ".join(kept), opts


def build_image_mode_keyboard(
    lang: str,
    *,
    style: str = "",
    size: str = "",
) -> ButtonRows:
    """Build style, aspect-ratio, and cancel inline buttons for `/image`."""
    style_row: list[InlineButton] = []
    for st in IMAGE_STYLES:
        lbl = t(f"mode.image.style.{st}", lang)
        if st == style:
            lbl = f"✓ {lbl}"
        style_row.append({"text": lbl, "data": f"mode:img:style:{st}"})

    size_row: list[InlineButton] = []
    for sz in IMAGE_SIZES:
        lbl = f"✓ {sz}" if sz == size else sz
        size_row.append({"text": lbl, "data": f"mode:img:size:{sz}"})

    cancel_row: list[InlineButton] = [{"text": t("mode.btn.cancel", lang), "data": "mode:cancel"}]
    return [style_row, size_row, cancel_row]


def parse_source_spec(raw: str) -> tuple[str, str] | None:
    """Parse `'Title|https://...'` or bare `'https://...'`, rejecting invalid URLs."""
    text = raw.strip()
    if not text:
        return None
    if "|" in text:
        title_part, url_part = (p.strip() for p in text.rsplit("|", 1))
    else:
        title_part, url_part = "", text
    try:
        safe_url = validate_https_url(url_part)
    except SecurityError:
        return None
    domain = (urlparse(safe_url).hostname or "").strip()
    label = title_part[:80] if title_part else (domain or safe_url[:60])
    return label, safe_url


def render_search_source_cards(
    answer_html: str,
    sources: Sequence[tuple[str, str]],
    lang: str,
) -> tuple[str, ButtonRows]:
    """Append a structured HTML source-card block and validated HTTPS URL buttons."""
    if not sources:
        return answer_html, []
    lines: list[str] = [t("search.sources_heading", lang)]
    buttons: list[InlineButton] = []
    for idx, (title, url) in enumerate(sources, start=1):
        domain = (urlparse(url).hostname or "").strip()
        num_s = format_digits(idx, lang)
        title_esc = html.escape(title[:80])
        url_esc = html.escape(url, quote=True)
        dom_part = f" · <i>{bidi_ltr(html.escape(domain))}</i>" if domain else ""
        lines.append(f'{num_s}. <a href="{url_esc}">{title_esc}</a>{dom_part}')
        if idx <= _MAX_SEARCH_BUTTONS:
            short = title[:18].rstrip() + ("…" if len(title) > 18 else "")
            buttons.append({"text": f"🔗 {num_s}. {short}", "url": url})
    rows: ButtonRows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    combined = (
        f"{answer_html.rstrip()}\n\n" + "\n".join(lines)
        if answer_html.strip()
        else "\n".join(lines)
    )
    return combined, rows


def normalize_shortcut(raw: str) -> str:
    """Validate and normalize a private prompt shortcut name (without leading `/` or `@`)."""
    cleaned = raw.strip().lstrip("@/").lower()
    if not _SHORTCUT_RE.match(cleaned):
        return ""
    return cleaned


def is_shortcut_reserved(shortcut: str) -> bool:
    """Return True if a shortcut name collides with a built-in slash command or alias."""
    return shortcut.strip().lower() in reserved_command_names()


def parse_prompt_header(header: str) -> tuple[str, str, list[str], str]:
    """Parse `[Folder] Name #tag @shortcut` from the left side of `/save ... | ...`."""
    working = header.strip()
    folder = ""
    match = _FOLDER_BRACKET_RE.match(working)
    if match:
        folder = match.group(1).strip()
        working = working[match.end() :].strip()

    tags: list[str] = []
    shortcut = ""
    name_parts: list[str] = []
    for tok in working.split():
        if tok.startswith("#") and len(tok) > 1:
            clean_tag = tok[1:].strip().lower()[:24]
            if clean_tag and clean_tag not in tags and len(tags) < _MAX_PROMPT_TAGS:
                tags.append(clean_tag)
        elif tok.startswith("@") and len(tok) > 1 and not shortcut:
            norm_sc = normalize_shortcut(tok[1:])
            if norm_sc:
                shortcut = norm_sc
            else:
                name_parts.append(tok)
        else:
            name_parts.append(tok)
    name = " ".join(name_parts).strip()
    return name, folder, tags, shortcut


def normalize_prompt_record(raw: Mapping[str, Any]) -> PromptRecord:
    """Normalize a legacy `{'name', 'text'}` or enriched prompt entry tolerantly."""
    rec: PromptRecord = {
        "name": str(raw.get("name") or "").strip(),
        "text": str(raw.get("text") or "").strip(),
    }
    folder = str(raw.get("folder") or "").strip()
    if folder:
        rec["folder"] = folder[:24]
    raw_tags = raw.get("tags")
    if isinstance(raw_tags, list):
        clean_tags = [str(x).strip().lower()[:24] for x in raw_tags if str(x).strip()]
        if clean_tags:
            rec["tags"] = clean_tags[:_MAX_PROMPT_TAGS]
    shortcut = normalize_shortcut(str(raw.get("shortcut") or ""))
    if shortcut:
        rec["shortcut"] = shortcut
    upd = raw.get("updated_at")
    if isinstance(upd, (int, float)) and not isinstance(upd, bool):
        rec["updated_at"] = float(upd)
    return rec


def list_prompt_folders(prompts: Sequence[Any]) -> list[str]:
    """Return sorted unique non-empty folder names across saved prompts."""
    folders: set[str] = set()
    for raw in prompts:
        if isinstance(raw, Mapping):
            f = str(raw.get("folder") or "").strip()
            if f:
                folders.add(f)
    return sorted(folders)


def filter_prompts(
    prompts: Sequence[Any],
    *,
    folder: str = "",
    tag: str = "",
    query: str = "",
) -> list[tuple[int, PromptRecord]]:
    """Return matching `(original_index, PromptRecord)` entries for `/prompts`."""
    f_needle = _normalize_persian(folder.strip())
    t_needle = _normalize_persian(tag.strip().lstrip("#"))
    q_needle = _normalize_persian(query.strip())
    out: list[tuple[int, PromptRecord]] = []
    for idx, raw in enumerate(prompts):
        if not isinstance(raw, Mapping):
            continue
        rec = normalize_prompt_record(raw)
        if f_needle and _normalize_persian(rec.get("folder")) != f_needle:
            continue
        rec_tags = rec.get("tags") or []
        if t_needle and not any(_normalize_persian(tg) == t_needle for tg in rec_tags):
            continue
        if q_needle:
            hay = " ".join(
                [
                    rec.get("name", ""),
                    rec.get("text", ""),
                    rec.get("folder", ""),
                    rec.get("shortcut", ""),
                    " ".join(rec_tags),
                ]
            )
            if q_needle not in _normalize_persian(hay):
                continue
        out.append((idx, rec))
    return out


def find_prompt_by_shortcut(prompts: Sequence[Any], shortcut: str) -> PromptRecord | None:
    """Return the saved prompt matching a normalized private shortcut, if any."""
    needle = normalize_shortcut(shortcut)
    if not needle:
        return None
    for raw in prompts:
        if not isinstance(raw, Mapping):
            continue
        rec = normalize_prompt_record(raw)
        if rec.get("shortcut") == needle and rec.get("text"):
            return rec
    return None


def resolve_prompt_index(prompts: Sequence[Any], ref: str) -> int | None:
    """Resolve a prompt index from numeric ref or normalized name/shortcut."""
    cleaned = ref.strip()
    if not cleaned:
        return None
    if cleaned.startswith("#") and cleaned[1:].isdigit():
        idx_1 = int(cleaned[1:]) - 1
        return idx_1 if 0 <= idx_1 < len(prompts) else None
    if cleaned.isdigit():
        val = int(cleaned)
        if 0 <= val < len(prompts):
            return val
        if 1 <= val <= len(prompts):
            return val - 1
        return None
    needle = _normalize_persian(cleaned)
    sc_needle = normalize_shortcut(cleaned)
    for idx, raw in enumerate(prompts):
        if not isinstance(raw, Mapping):
            continue
        rec = normalize_prompt_record(raw)
        if _normalize_persian(rec.get("name")) == needle:
            return idx
        if sc_needle and rec.get("shortcut") == sc_needle:
            return idx
    return None
