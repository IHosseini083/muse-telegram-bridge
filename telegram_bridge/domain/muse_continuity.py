"""Muse app continuity read surface, file provenance tracking, and saved-answer promotion."""

from __future__ import annotations

import html
import logging
import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.security import SecretGuard, validate_cli_path, validate_https_url
from telegram_bridge.errors import ErrorClass, SecurityError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import (
    ButtonRows,
    FileProvenanceRecord,
    InboxItem,
    InlineButton,
    MuseArtifactRecord,
    MuseContinuityState,
    MuseGoalRecord,
    MuseSpaceRecord,
    MuseThreadLinkRecord,
)
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.muse_continuity")

MAX_SPACES = 50
MAX_GOALS = 50
MAX_ARTIFACTS = 100
MAX_THREAD_LINKS = 100
MAX_FILE_PROVENANCE = 500
_VALID_PROVENANCE_SOURCES = frozenset({"worker", "auto_file", "export", "artifact", "cli"})


def _safe_https_url(raw: str | None) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        return validate_https_url(text)
    except SecurityError:
        return ""


def _short_label(text: str, limit: int = 16) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _format_rel_age(ts: Any, now: float, lang: str) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or float(ts) <= 0.0:
        return ""
    delta = max(0.0, now - float(ts))
    if delta < 60.0:
        return t("rel.just_now", lang)
    if delta < 3600.0:
        return t("rel.min_ago", lang, n=format_digits(int(delta // 60), lang))
    if delta < 86400.0:
        return t("rel.hr_ago", lang, n=format_digits(int(delta // 3600), lang))
    return t("rel.day_ago", lang, n=format_digits(int(delta // 86400), lang))


def _secret_blocked_response(surface: str) -> ApiResponse:
    log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=surface)
    return {
        "ok": False,
        "secret_blocked": True,
        "error_class": ErrorClass.FORBIDDEN.value,
        "description": "outbound content blocked by secret policy",
    }


def _clean_id(raw: Any, limit: int = 24) -> str:
    text = "".join(ch for ch in str(raw or "").strip() if ch.isalnum() or ch in ("-", "_"))
    return text[:limit]


def _clean_str(raw: Any, limit: int = 200) -> str:
    return str(raw or "").strip()[:limit]


def _safe_float(raw: Any) -> float:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    return 0.0


def extract_file_id(res: Mapping[str, Any]) -> str:
    """Extract Telegram `file_id` from a media send response if present."""
    result = res.get("result")
    if not isinstance(result, Mapping):
        return ""
    for key in ("document", "video", "animation", "audio", "voice", "video_note", "sticker"):
        obj = result.get(key)
        if isinstance(obj, Mapping) and obj.get("file_id"):
            return str(obj["file_id"])
    photos = result.get("photo")
    if isinstance(photos, list) and photos and isinstance(photos[-1], Mapping):
        pid = photos[-1].get("file_id")
        if pid:
            return str(pid)
    return ""


def _pager_row(page: int, total_pages: int, lang: str, tab: str) -> list[InlineButton]:
    if total_pages <= 1:
        return []
    row: list[InlineButton] = []
    if page + 1 < total_pages:
        row.append({"text": t("pager.older", lang), "data": f"muse:tab:{tab}:{page + 1}"})
    if page > 0:
        row.append({"text": t("pager.newer", lang), "data": f"muse:tab:{tab}:{page - 1}"})
    return row


class MuseContinuityService:
    """Manages Muse app read surfaces (spaces/goals/artifacts/thread links) and file provenance."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.secret_guard = secret_guard or SecretGuard()

    def _normalize_space(self, raw: Mapping[str, Any], now_ts: float) -> MuseSpaceRecord | None:
        sid = _clean_id(raw.get("id"))
        title = _clean_str(raw.get("title"), 80)
        if not sid or not title:
            return None
        out: MuseSpaceRecord = {"id": sid, "title": title, "updated_at": now_ts}
        summary = _clean_str(raw.get("summary"), 240)
        if summary:
            out["summary"] = summary
        url = _safe_https_url(str(raw.get("url") or ""))
        if url:
            out["url"] = url
        raw_ts = _safe_float(raw.get("updated_at"))
        if raw_ts > 0:
            out["updated_at"] = raw_ts
        return out

    def _normalize_goal(self, raw: Mapping[str, Any], now_ts: float) -> MuseGoalRecord | None:
        gid = _clean_id(raw.get("id"))
        title = _clean_str(raw.get("title"), 100)
        if not gid or not title:
            return None
        out: MuseGoalRecord = {"id": gid, "title": title, "updated_at": now_ts}
        for key, lim in (("status", 32), ("progress", 32), ("due", 40), ("space", 48)):
            val = _clean_str(raw.get(key), lim)
            if val:
                if key == "status":
                    out["status"] = val
                elif key == "progress":
                    out["progress"] = val
                elif key == "due":
                    out["due"] = val
                elif key == "space":
                    out["space"] = val
        url = _safe_https_url(str(raw.get("url") or ""))
        if url:
            out["url"] = url
        raw_ts = _safe_float(raw.get("updated_at"))
        if raw_ts > 0:
            out["updated_at"] = raw_ts
        return out

    def _normalize_artifact(
        self, raw: Mapping[str, Any], now_ts: float
    ) -> MuseArtifactRecord | None:
        aid = _clean_id(raw.get("id"))
        title = _clean_str(raw.get("title"), 100)
        if not aid or not title:
            return None
        out: MuseArtifactRecord = {"id": aid, "title": title, "updated_at": now_ts}
        kind = _clean_str(raw.get("kind"), 24).lower()
        if kind:
            out["kind"] = kind
        space = _clean_str(raw.get("space"), 48)
        if space:
            out["space"] = space
        path = _clean_str(raw.get("path"), 260)
        if path:
            out["path"] = path
        file_id = _clean_str(raw.get("file_id"), 200)
        if file_id:
            out["file_id"] = file_id
        summary = _clean_str(raw.get("summary"), 200)
        if summary:
            out["summary"] = summary
        url = _safe_https_url(str(raw.get("url") or ""))
        if url:
            out["url"] = url
        raw_ts = _safe_float(raw.get("updated_at"))
        if raw_ts > 0:
            out["updated_at"] = raw_ts
        return out

    def get_state(self) -> MuseContinuityState:
        """Read `muse_continuity.json` tolerantly for empty/legacy/partial schemas."""
        raw = self.store.read_dict(self.store.paths.muse_continuity)
        now_ts = 0.0
        spaces: list[MuseSpaceRecord] = []
        raw_spaces = raw.get("spaces")
        if isinstance(raw_spaces, list):
            for item in raw_spaces[:MAX_SPACES]:
                if isinstance(item, Mapping):
                    norm = self._normalize_space(item, now_ts)
                    if norm is not None:
                        spaces.append(norm)
        goals: list[MuseGoalRecord] = []
        raw_goals = raw.get("goals")
        if isinstance(raw_goals, list):
            for item in raw_goals[:MAX_GOALS]:
                if isinstance(item, Mapping):
                    norm_g = self._normalize_goal(item, now_ts)
                    if norm_g is not None:
                        goals.append(norm_g)
        artifacts: list[MuseArtifactRecord] = []
        raw_arts = raw.get("artifacts")
        if isinstance(raw_arts, list):
            for item in raw_arts[:MAX_ARTIFACTS]:
                if isinstance(item, Mapping):
                    norm_a = self._normalize_artifact(item, now_ts)
                    if norm_a is not None:
                        artifacts.append(norm_a)
        thread_links: dict[str, MuseThreadLinkRecord] = {}
        raw_links = raw.get("thread_links")
        if isinstance(raw_links, Mapping):
            for k, v in list(raw_links.items())[:MAX_THREAD_LINKS]:
                if not isinstance(v, Mapping):
                    continue
                url = _safe_https_url(str(v.get("url") or ""))
                if not url:
                    continue
                rec: MuseThreadLinkRecord = {"url": url}
                sp = _clean_str(v.get("space"), 48)
                if sp:
                    rec["space"] = sp
                lbl = _clean_str(v.get("label"), 80)
                if lbl:
                    rec["label"] = lbl
                ts_val = _safe_float(v.get("updated_at"))
                if ts_val > 0:
                    rec["updated_at"] = ts_val
                thread_links[str(k)] = rec
        return {
            "spaces": spaces,
            "goals": goals,
            "artifacts": artifacts,
            "thread_links": thread_links,
            "last_synced_at": _safe_float(raw.get("last_synced_at")),
        }

    def status_snapshot(self) -> dict[str, Any]:
        """Return compact counts and sync state for CLI/diagnostics."""
        st = self.get_state()
        return {
            "spaces": len(st.get("spaces") or []),
            "goals": len(st.get("goals") or []),
            "artifacts": len(st.get("artifacts") or []),
            "thread_links": len(st.get("thread_links") or {}),
            "last_synced_at": float(st.get("last_synced_at") or 0.0),
            "has_app_url": bool(_safe_https_url(self.config.muse_app_url)),
        }

    def _validate_urls_in_list(self, items: list[Any]) -> bool:
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_url = str(item.get("url") or "").strip()
            if raw_url:
                try:
                    validate_https_url(raw_url)
                except SecurityError:
                    return False
        return True

    def sync_snapshot(self, payload: Mapping[str, Any], *, now: float | None = None) -> ApiResponse:
        """Atomically persist a worker-supplied Muse app continuity snapshot."""
        if self.secret_guard.contains_secret_in_value(payload):
            return _secret_blocked_response("muse_sync")
        for section in ("spaces", "goals", "artifacts"):
            raw_sec = payload.get(section)
            if raw_sec is not None:
                if not isinstance(raw_sec, list):
                    return {
                        "ok": False,
                        "error_class": ErrorClass.USER_INPUT.value,
                        "description": f"{section} must be a list",
                    }
                if not self._validate_urls_in_list(raw_sec):
                    return {
                        "ok": False,
                        "error_class": ErrorClass.USER_INPUT.value,
                        "description": f"invalid https url in {section}",
                    }
        raw_links = payload.get("thread_links")
        if raw_links is not None:
            if not isinstance(raw_links, Mapping):
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": "thread_links must be a mapping",
                }
            for v in raw_links.values():
                if not isinstance(v, Mapping):
                    continue
                raw_url = str(v.get("url") or "").strip()
                if raw_url:
                    try:
                        validate_https_url(raw_url)
                    except SecurityError:
                        return {
                            "ok": False,
                            "error_class": ErrorClass.USER_INPUT.value,
                            "description": "invalid https url in thread_links",
                        }

        current_ts = now if now is not None else time.time()
        preserved_sections: list[str] = []

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            preserved_sections.clear()
            out = dict(cur)
            incoming: dict[str, list[dict[str, Any]]] = {}
            if isinstance(payload.get("spaces"), list):
                sp_list: list[dict[str, Any]] = []
                for row in payload["spaces"][:MAX_SPACES]:
                    if isinstance(row, Mapping):
                        norm = self._normalize_space(row, current_ts)
                        if norm is not None:
                            sp_list.append(dict(norm))
                incoming["spaces"] = sp_list
            if isinstance(payload.get("goals"), list):
                g_list: list[dict[str, Any]] = []
                for row in payload["goals"][:MAX_GOALS]:
                    if isinstance(row, Mapping):
                        norm_g = self._normalize_goal(row, current_ts)
                        if norm_g is not None:
                            g_list.append(dict(norm_g))
                incoming["goals"] = g_list
            if isinstance(payload.get("artifacts"), list):
                a_list: list[dict[str, Any]] = []
                for row in payload["artifacts"][:MAX_ARTIFACTS]:
                    if isinstance(row, Mapping):
                        norm_a = self._normalize_artifact(row, current_ts)
                        if norm_a is not None:
                            a_list.append(dict(norm_a))
                incoming["artifacts"] = a_list

            links_added = False
            if isinstance(payload.get("thread_links"), Mapping):
                links = (
                    dict(out["thread_links"])
                    if isinstance(out.get("thread_links"), Mapping)
                    else {}
                )
                for k, v in payload["thread_links"].items():
                    if not isinstance(v, Mapping):
                        continue
                    url = _safe_https_url(str(v.get("url") or ""))
                    if not url:
                        continue
                    links[str(k)] = {
                        "url": url,
                        "space": _clean_str(v.get("space"), 48),
                        "label": _clean_str(v.get("label"), 80),
                        "updated_at": current_ts,
                    }
                    links_added = True
                out["thread_links"] = dict(list(links.items())[-MAX_THREAD_LINKS:])

            # Guard against partial worker sync payloads that omit a section as []
            # while other sections are populated: preserve previous non-empty items.
            for section, items in incoming.items():
                prev_items = cur.get(section)
                prev_non_empty = isinstance(prev_items, list) and len(prev_items) > 0
                other_non_empty = links_added or any(
                    len(other_items) > 0
                    for other_sec, other_items in incoming.items()
                    if other_sec != section
                )
                if not items and prev_non_empty and other_non_empty:
                    preserved_sections.append(section)
                    continue
                out[section] = items

            out["last_synced_at"] = current_ts
            return out

        self.store.update_dict(self.store.paths.muse_continuity, _apply)
        snap = self.status_snapshot()
        if preserved_sections:
            log_event(
                _LOGGER,
                logging.WARNING,
                "muse_sync_partial",
                preserved_sections=list(preserved_sections),
                spaces=snap["spaces"],
                goals=snap["goals"],
                artifacts=snap["artifacts"],
            )
        log_event(
            _LOGGER,
            logging.INFO,
            "muse_continuity_synced",
            spaces=snap["spaces"],
            goals=snap["goals"],
            artifacts=snap["artifacts"],
            thread_links=snap["thread_links"],
        )
        return {"ok": True, **snap}

    def upsert_item(
        self,
        kind: str,
        item_id: str,
        title: str,
        *,
        summary: str = "",
        status: str = "",
        space: str = "",
        path: str = "",
        file_id: str = "",
        url: str = "",
        item_kind: str = "",
        progress: str = "",
        due: str = "",
        now: float | None = None,
    ) -> ApiResponse:
        """Insert or update a single space, goal, or artifact entry atomically."""
        clean_kind = kind.strip().lower()
        if clean_kind not in ("space", "goal", "artifact"):
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "kind must be space, goal, or artifact",
            }
        cid = _clean_id(item_id)
        ctitle = _clean_str(title, 100)
        if not cid or not ctitle:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "valid --id and --title required",
            }
        raw_entry: dict[str, Any] = {
            "id": cid,
            "title": ctitle,
            "summary": summary,
            "status": status,
            "space": space,
            "path": path,
            "file_id": file_id,
            "url": url,
            "kind": item_kind,
            "progress": progress,
            "due": due,
        }
        if self.secret_guard.contains_secret_in_value(raw_entry):
            return _secret_blocked_response(f"muse_upsert:{clean_kind}")
        if url.strip():
            try:
                validate_https_url(url.strip())
            except SecurityError:
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": "invalid https url",
                }
        current_ts = now if now is not None else time.time()
        raw_entry["updated_at"] = current_ts
        section_map = {"space": "spaces", "goal": "goals", "artifact": "artifacts"}
        cap_map = {"space": MAX_SPACES, "goal": MAX_GOALS, "artifact": MAX_ARTIFACTS}
        sec_key = section_map[clean_kind]
        cap = cap_map[clean_kind]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            raw_list = out.get(sec_key)
            existing = (
                [dict(r) for r in raw_list if isinstance(r, Mapping)]
                if isinstance(raw_list, list)
                else []
            )
            filtered = [r for r in existing if _clean_id(r.get("id")) != cid]
            norm: Mapping[str, Any] | None
            if clean_kind == "space":
                norm = self._normalize_space(raw_entry, current_ts)
            elif clean_kind == "goal":
                norm = self._normalize_goal(raw_entry, current_ts)
            else:
                norm = self._normalize_artifact(raw_entry, current_ts)
            if norm is not None:
                filtered.append(dict(norm))
            out[sec_key] = filtered[-cap:]
            out["last_synced_at"] = current_ts
            return out

        self.store.update_dict(self.store.paths.muse_continuity, _apply)
        return {"ok": True, "kind": clean_kind, "id": cid, "title": ctitle}

    def link_thread(
        self,
        thread_id: int,
        url: str,
        *,
        space: str = "",
        label: str = "",
        now: float | None = None,
    ) -> ApiResponse:
        """Link a Telegram private topic thread to a validated HTTPS Muse app URL."""
        if thread_id <= 0:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "invalid thread_id",
            }
        try:
            safe_url = validate_https_url(url.strip())
        except SecurityError:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "invalid https url",
            }
        if self.secret_guard.contains_secret(space) or self.secret_guard.contains_secret(label):
            return _secret_blocked_response("muse_link_thread")
        current_ts = now if now is not None else time.time()
        key = str(int(thread_id))

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            raw_links = out.get("thread_links")
            links = dict(raw_links) if isinstance(raw_links, Mapping) else {}
            links[key] = {
                "url": safe_url,
                "space": _clean_str(space, 48),
                "label": _clean_str(label, 80),
                "updated_at": current_ts,
            }
            out["thread_links"] = dict(list(links.items())[-MAX_THREAD_LINKS:])
            return out

        self.store.update_dict(self.store.paths.muse_continuity, _apply)
        log_event(
            _LOGGER,
            logging.INFO,
            "thread_app_link_updated",
            thread_id=int(thread_id),
        )
        return {"ok": True, "thread_id": int(thread_id), "url": safe_url}

    def record_file_provenance(
        self,
        file_id: str,
        *,
        source: str,
        workspace_path: str = "",
        thread_id: int | None = None,
        space: str = "",
        app_url: str = "",
        name: str = "",
        now: float | None = None,
    ) -> ApiResponse:
        """Persist provenance metadata for a sent Telegram `file_id` atomically."""
        fid = str(file_id or "").strip()
        if not fid:
            return {"ok": False, "description": "empty file_id"}
        src = source.strip().lower()
        if src not in _VALID_PROVENANCE_SOURCES:
            src = "worker"
        clean_path = _clean_str(workspace_path, 160)
        clean_space = _clean_str(space, 48)
        clean_name = _clean_str(name, 120)
        if self.secret_guard.contains_secret_in_value((clean_path, clean_space, clean_name)):
            return _secret_blocked_response("file_provenance")
        safe_url = ""
        if app_url.strip():
            try:
                safe_url = validate_https_url(app_url.strip())
            except SecurityError:
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": "invalid https url",
                }
        current_ts = now if now is not None else time.time()
        entry: FileProvenanceRecord = {
            "file_id": fid,
            "source": src,
            "ts": current_ts,
        }
        if clean_path:
            entry["workspace_path"] = clean_path
        if isinstance(thread_id, int) and not isinstance(thread_id, bool) and thread_id > 0:
            entry["thread_id"] = thread_id
        if clean_space:
            entry["space"] = clean_space
        if safe_url:
            entry["app_url"] = safe_url
        if clean_name:
            entry["name"] = clean_name

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out[fid] = dict(entry)
            if len(out) > MAX_FILE_PROVENANCE:
                ranked = sorted(
                    out.items(),
                    key=lambda kv: (
                        _safe_float(kv[1].get("ts")) if isinstance(kv[1], Mapping) else 0.0
                    ),
                )
                out = dict(ranked[-MAX_FILE_PROVENANCE:])
            return out

        self.store.update_dict(self.store.paths.file_provenance, _apply)
        return {"ok": True, "file_id": fid, "source": src}

    def get_file_provenance_map(self) -> dict[str, FileProvenanceRecord]:
        """Read `file_provenance.json` tolerantly."""
        raw = self.store.read_dict(self.store.paths.file_provenance)
        out: dict[str, FileProvenanceRecord] = {}
        for fid, val in raw.items():
            if not isinstance(val, Mapping):
                continue
            rec: FileProvenanceRecord = {
                "file_id": str(fid),
                "source": str(val.get("source") or "worker"),
                "ts": _safe_float(val.get("ts")),
            }
            if isinstance(val.get("workspace_path"), str) and val["workspace_path"].strip():
                rec["workspace_path"] = val["workspace_path"].strip()
            raw_tid = val.get("thread_id")
            if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0:
                rec["thread_id"] = raw_tid
            if isinstance(val.get("space"), str) and val["space"].strip():
                rec["space"] = val["space"].strip()
            url = _safe_https_url(str(val.get("app_url") or ""))
            if url:
                rec["app_url"] = url
            if isinstance(val.get("name"), str) and val["name"].strip():
                rec["name"] = val["name"].strip()
            out[str(fid)] = rec
        return out

    def render_home(self, lang: str, *, now: float | None = None) -> tuple[str, ButtonRows]:
        """Render the `/muse` continuity hub view."""
        current_ts = now if now is not None else time.time()
        st = self.get_state()
        last_sync = float(st.get("last_synced_at") or 0.0)
        sync_line = (
            t("muse.home.synced", lang, age=_format_rel_age(last_sync, current_ts, lang))
            if last_sync > 0
            else t("muse.home.unsynced", lang)
        )
        body = "\n".join(
            [
                t("muse.home.title", lang),
                t(
                    "muse.home.counts",
                    lang,
                    spaces=format_digits(len(st.get("spaces") or []), lang),
                    goals=format_digits(len(st.get("goals") or []), lang),
                    artifacts=format_digits(len(st.get("artifacts") or []), lang),
                ),
                sync_line,
                t("muse.home.note", lang),
            ]
        )
        rows: ButtonRows = [
            [
                {"text": t("muse.btn.spaces", lang), "data": "muse:tab:spaces:0"},
                {"text": t("muse.btn.goals", lang), "data": "muse:tab:goals:0"},
            ],
            [
                {"text": t("muse.btn.artifacts", lang), "data": "muse:tab:artifacts:0"},
                {"text": t("muse.btn.thread", lang), "data": "muse:thread:0"},
            ],
            [{"text": t("muse.btn.sync", lang), "data": "muse:sync"}],
        ]
        return body, rows

    def render_tab(
        self,
        tab: str,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 6,
        now: float | None = None,
    ) -> tuple[str, ButtonRows]:
        """Render paginated Muse spaces, goals, or artifacts list."""
        _ = now
        if tab not in ("spaces", "goals", "artifacts"):
            return self.render_home(lang)
        st = self.get_state()
        raw_items: list[Mapping[str, Any]]
        if tab == "spaces":
            raw_items = list(st.get("spaces") or [])
        elif tab == "goals":
            raw_items = list(st.get("goals") or [])
        else:
            raw_items = list(st.get("artifacts") or [])
        back_row: list[InlineButton] = [{"text": t("muse.btn.back", lang), "data": "muse:home"}]
        if not raw_items:
            return t("muse.tab.empty", lang), [
                [{"text": t("muse.btn.sync", lang), "data": "muse:sync"}],
                back_row,
            ]
        total_pages = max(1, math.ceil(len(raw_items) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        chunk = raw_items[cur_page * page_size : (cur_page + 1) * page_size]

        lines: list[str] = []
        rows: ButtonRows = []
        for idx, item in enumerate(chunk, start=cur_page * page_size + 1):
            title_raw = str(item.get("title") or "")
            title_esc = html.escape(title_raw[:100])
            num_s = format_digits(idx, lang)
            meta_parts: list[str] = []
            if tab == "spaces" and item.get("summary"):
                meta_parts.append(html.escape(str(item["summary"])[:100]))
            elif tab == "goals":
                if item.get("status"):
                    meta_parts.append(html.escape(str(item["status"])))
                if item.get("progress"):
                    meta_parts.append(bidi_ltr(html.escape(str(item["progress"]))))
                if item.get("due"):
                    meta_parts.append(bidi_ltr(html.escape(str(item["due"]))))
            elif tab == "artifacts":
                if item.get("kind"):
                    meta_parts.append(bidi_ltr(html.escape(str(item["kind"]))))
                if item.get("space"):
                    meta_parts.append(html.escape(str(item["space"])))
            suffix = f" — {' · '.join(meta_parts)}" if meta_parts else ""
            lines.append(f"{num_s}. <b>{title_esc}</b>{suffix}")

            btn_row: list[InlineButton] = []
            item_id = _clean_id(item.get("id"))
            short = _short_label(title_raw, 14)
            if tab == "artifacts" and item_id:
                btn_row.append(
                    {"text": t("muse.btn.send", lang, label=short), "data": f"muse:send:{item_id}"}
                )
            safe_url = _safe_https_url(str(item.get("url") or ""))
            if safe_url:
                btn_row.append({"text": t("muse.btn.open_url", lang, label=short), "url": safe_url})
            if btn_row:
                rows.append(btn_row)

        pager = _pager_row(cur_page, total_pages, lang, tab)
        if pager:
            rows.append(pager)
        rows.append(back_row)
        body = t(
            f"muse.tab.{tab}.title",
            lang,
            count=format_digits(len(raw_items), lang),
            lines="\n".join(lines),
        )
        return body, rows

    def send_artifact_to_telegram(
        self,
        chat_id: int | str,
        artifact_id: str,
        lang: str,
        *,
        send_media_fn: Callable[..., ApiResponse] | None = None,
    ) -> tuple[str, list[InboxItem]]:
        """Send a synced artifact to Telegram or queue a worker fetch when cloud-only."""
        clean_aid = _clean_id(artifact_id)
        artifact = next(
            (a for a in (self.get_state().get("artifacts") or []) if a.get("id") == clean_aid),
            None,
        )
        if artifact is None:
            return t("muse.artifact.missing", lang), []
        title = str(artifact.get("title") or clean_aid)
        if self.secret_guard.contains_secret_in_value(artifact):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="muse_artifact")
            return t("secret.manual_delete", lang), []

        fid = str(artifact.get("file_id") or "").strip()
        if fid:
            kind = str(artifact.get("kind") or "document").lower()
            method_map = {
                "photo": ("sendPhoto", "photo"),
                "video": ("sendVideo", "video"),
                "audio": ("sendAudio", "audio"),
            }
            method, field = method_map.get(kind, ("sendDocument", "document"))
            res = self.transport.call(
                method,
                {
                    "chat_id": chat_id,
                    field: fid,
                    "caption": html.escape(title[:200]),
                    "parse_mode": "HTML",
                },
            )
            log_event(
                _LOGGER,
                logging.INFO if res.get("ok") else logging.WARNING,
                "muse_artifact_sent",
                artifact_id=clean_aid,
                mode="file_id",
                ok=bool(res.get("ok")),
            )
            if not res.get("ok"):
                return t("muse.artifact.send_failed", lang, title=html.escape(title)), []
            return "", []

        raw_path = str(artifact.get("path") or "").strip()
        if raw_path:
            try:
                safe_path = validate_cli_path(raw_path, self.config)
            except SecurityError:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "muse_artifact_sent",
                    artifact_id=clean_aid,
                    mode="denied",
                    ok=False,
                )
                return t("muse.artifact.path_denied", lang), []
            if safe_path.is_file():
                if send_media_fn is not None:
                    res = send_media_fn(
                        chat_id, "document", str(safe_path), caption=html.escape(title[:200])
                    )
                else:
                    res = self.transport.upload_file(
                        "sendDocument",
                        chat_id,
                        "document",
                        safe_path,
                        {"caption": html.escape(title[:200]), "parse_mode": "HTML"},
                    )
                new_fid = extract_file_id(res)
                if res.get("ok") and new_fid:
                    self.record_file_provenance(
                        new_fid,
                        source="artifact",
                        workspace_path=safe_path.name,
                        space=str(artifact.get("space") or ""),
                        app_url=str(artifact.get("url") or ""),
                        name=title,
                    )
                log_event(
                    _LOGGER,
                    logging.INFO if res.get("ok") else logging.WARNING,
                    "muse_artifact_sent",
                    artifact_id=clean_aid,
                    mode="path",
                    ok=bool(res.get("ok")),
                )
                if not res.get("ok"):
                    return t("muse.artifact.send_failed", lang, title=html.escape(title)), []
                return "", []

        item: InboxItem = {
            "type": "muse_send_artifact",
            "chat_id": self.config.owner_id,
            "message_id": None,
            "text": f"Send Muse artifact '{title}' ({clean_aid}) to Telegram",
            "muse_action": {
                "action": "send_artifact",
                "artifact_id": clean_aid,
                "title": title,
                "space": str(artifact.get("space") or ""),
            },
            "thinking": "bubble",
        }
        return t("muse.artifact.queued", lang, title=html.escape(title)), [item]

    def render_thread_continuity(
        self,
        thread_id: int | None,
        lang: str,
        *,
        topic_name: str = "",
    ) -> tuple[str, ButtonRows]:
        """Render honest Telegram-to-Muse-app thread continuity view."""
        st = self.get_state()
        links = st.get("thread_links") or {}
        tid = int(thread_id) if isinstance(thread_id, int) and thread_id > 0 else 0
        link_rec = links.get(str(tid)) if tid > 0 else None
        safe_url = ""
        if link_rec is not None:
            safe_url = _safe_https_url(str(link_rec.get("url") or ""))
        if not safe_url:
            safe_url = _safe_https_url(self.config.muse_app_url)
        label = (
            bidi_ltr(html.escape(topic_name))
            if topic_name
            else (bidi_ltr(f"#{tid}") if tid > 0 else t("muse.home.title", lang))
        )
        link_line = (
            t("muse.thread.linked", lang, url=bidi_ltr(html.escape(safe_url)))
            if safe_url
            else t("muse.thread.unlinked", lang)
        )
        body = "\n".join(
            [t("muse.thread.title", lang, label=label), link_line, t("muse.home.note", lang)]
        )
        rows: ButtonRows = []
        if safe_url:
            rows.append([{"text": t("approval.notify.btn_open_app", lang), "url": safe_url}])
        rows.append([{"text": t("muse.btn.handoff", lang), "data": f"muse:handoff:{tid}"}])
        rows.append([{"text": t("muse.btn.back", lang), "data": "muse:home"}])
        return body, rows

    def build_saved_promote_prompt(
        self, saved_id: str, preview: str, lang: str
    ) -> tuple[str, ButtonRows]:
        """Render target picker to promote a saved answer to a Muse note or space."""
        body = t("muse.saved.prompt", lang, preview=html.escape(preview[:120] or "—"))
        rows: ButtonRows = [
            [
                {"text": t("muse.btn.to_note", lang), "data": f"muse:svnote:{saved_id}"},
                {"text": t("muse.btn.to_space", lang), "data": f"muse:svspace:{saved_id}"},
            ],
            [{"text": t("muse.btn.back", lang), "data": "cmd:saved"}],
        ]
        return body, rows

    def build_saved_space_picker(self, saved_id: str, lang: str) -> tuple[str, ButtonRows]:
        """Render synced Muse spaces so a saved answer can be promoted into one."""
        spaces = (self.get_state().get("spaces") or [])[:8]
        rows: ButtonRows = []
        pair: list[InlineButton] = []
        for sp in spaces:
            sp_id = _clean_id(sp.get("id"))
            sp_title = str(sp.get("title") or sp_id)
            if not sp_id:
                continue
            pair.append(
                {
                    "text": f"🗂 {_short_label(sp_title, 14)}",
                    "data": f"muse:svsp:{saved_id}:{sp_id}",
                }
            )
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        rows.append([{"text": t("muse.btn.new_space", lang), "data": f"muse:svsp:{saved_id}:new"}])
        rows.append([{"text": t("muse.btn.back", lang), "data": f"muse:sv:{saved_id}"}])
        return t("muse.saved.pick_space", lang), rows

    def promote_saved_to_muse(
        self,
        saved_rec: Mapping[str, Any],
        saved_id: str,
        *,
        target_kind: str,
        space_id: str = "",
        lang: str,
    ) -> tuple[str, list[InboxItem]]:
        """Queue a worker action promoting a saved answer to a Muse note or space."""
        raw_text = str(saved_rec.get("text") or "").strip()
        if raw_text and self.secret_guard.contains_secret(raw_text):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="saved_to_muse")
            return t("secret.manual_delete", lang), []
        space_name = ""
        if space_id and space_id != "new":
            for sp in self.get_state().get("spaces") or []:
                if sp.get("id") == space_id:
                    space_name = str(sp.get("title") or space_id)
                    break
        action = "promote_note" if target_kind == "note" else "promote_space"
        log_event(
            _LOGGER,
            logging.INFO,
            "saved_promoted_to_muse",
            saved_id=saved_id,
            action=action,
            space_id=space_id or None,
        )
        item: InboxItem = {
            "type": "saved_to_muse",
            "chat_id": self.config.owner_id,
            "message_id": None,
            "text": f"Promote saved answer '{saved_id}' to Muse {target_kind}",
            "muse_action": {
                "action": action,
                "saved_id": saved_id,
                "space_id": space_id,
                "space_name": space_name,
                "text": raw_text[:2000],
                "message_id": saved_rec.get("message_id"),
            },
            "thinking": "bubble",
        }
        if target_kind == "note":
            return t("muse.saved.queued_note", lang), [item]
        target_lbl = space_name or ("new" if space_id == "new" else space_id)
        return t("muse.saved.queued_space", lang, space=html.escape(target_lbl)), [item]
