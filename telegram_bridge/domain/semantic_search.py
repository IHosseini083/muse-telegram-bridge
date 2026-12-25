"""Stdlib-only local semantic search index over history, saved answers, and files."""

from __future__ import annotations

import logging
import math
import re
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.state.store import StateStore

_LOGGER = get_logger("telegram_bridge.semantic")

SEMANTIC_SCOPES: tuple[str, ...] = ("all", "history", "saved", "files")
MIN_SEMANTIC_SCORE: float = 0.08
_MAX_HISTORY_DOCS = 500
_MAX_FILES_DOCS = 200
_TOP_FEATURES_PER_DOC = 48

_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_CHAR_MAP = str.maketrans(
    {
        "ي": "ی",
        "ك": "ک",
        "ة": "ه",
        "أ": "ا",
        "إ": "ا",
        "آ": "ا",
        "ؤ": "و",
        "ئ": "ی",
        "\u200c": " ",
        "\u200f": "",
        "\u200e": "",
    }
)
_DIACRITICS_RE = re.compile(r"[\u064b-\u065f\u0670]")
_TOKEN_RE = re.compile(r"[a-z0-9\u0600-\u06ff]+")

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "are",
        "was",
        "were",
        "have",
        "has",
        "had",
        "not",
        "but",
        "you",
        "your",
        "can",
        "about",
        "در",
        "به",
        "از",
        "با",
        "که",
        "این",
        "آن",
        "است",
        "را",
        "برای",
        "یک",
        "هم",
        "یا",
        "تا",
        "بر",
    }
)

# Small curated bilingual concept clusters so cross-language / synonym queries match locally.
_CONCEPT_GROUPS: tuple[frozenset[str], ...] = tuple(
    frozenset(g)
    for g in (
        ("deploy", "deployment", "release", "publish", "rollout", "انتشار", "دیپلوی", "اپدیت"),
        ("error", "crash", "bug", "fail", "failure", "broken", "خطا", "خرابی", "باگ", "ارور"),
        ("reminder", "remind", "alarm", "notify", "یادآور", "یادآوری", "آلارم", "هشدار"),
        ("voice", "audio", "speech", "transcript", "صدا", "ویس", "صوتی", "رونویسی"),
        ("file", "doc", "document", "pdf", "report", "فایل", "سند", "گزارش", "مدرک"),
        ("schedule", "scheduled", "cron", "timer", "زمانبندی", "زمان", "کرون", "برنامه"),
        ("meeting", "class", "lecture", "call", "جلسه", "کلاس", "درس", "تماس"),
        ("code", "script", "python", "patch", "fix", "کد", "اسکریپت", "پایتون", "اصلاح"),
        ("budget", "cost", "price", "money", "payment", "هزینه", "قیمت", "بودجه", "پرداخت"),
        ("backup", "restore", "rollback", "archive", "بکاپ", "پشتیبان", "بازگردانی", "آرشیو"),
        ("memory", "ram", "cpu", "disk", "perf", "حافظه", "رم", "پردازنده", "سرعت"),
    )
)
_TERM_TO_CONCEPTS: dict[str, tuple[str, ...]] = {}
for _idx, _grp in enumerate(_CONCEPT_GROUPS):
    _cid = f"#c:{_idx}"
    for _term in _grp:
        _TERM_TO_CONCEPTS.setdefault(_term, ())
        _TERM_TO_CONCEPTS[_term] = (*_TERM_TO_CONCEPTS[_term], _cid)


def _normalize(text: str) -> str:
    clean = (text or "").translate(_DIGIT_MAP).translate(_CHAR_MAP).lower()
    return _DIACRITICS_RE.sub("", clean)


def _stem(tok: str) -> str:
    if len(tok) > 5 and tok.isascii():
        for suf in ("ation", "ment", "ing", "ers", "ion", "ed", "es"):
            if tok.endswith(suf) and len(tok) - len(suf) >= 3:
                return tok[: -len(suf)]
    if len(tok) > 4 and tok.isascii() and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    if len(tok) > 4 and not tok.isascii():
        for suf in ("های", "ترین", "ها", "تر", "ان"):
            if tok.endswith(suf) and len(tok) - len(suf) >= 2:
                return tok[: -len(suf)]
    if len(tok) >= 4 and not tok.isascii() and tok.endswith("ای"):
        return tok[:-1]
    return tok


def extract_features(text: str) -> dict[str, float]:
    """Extract weighted normalized tokens, stems, concept IDs, and char 3-grams."""
    norm = _normalize(text)
    feats: dict[str, float] = {}
    for raw_tok in _TOKEN_RE.findall(norm):
        if len(raw_tok) < 2 or raw_tok in _STOP_WORDS:
            continue
        w_key = f"w:{raw_tok}"
        feats[w_key] = feats.get(w_key, 0.0) + 2.0
        st = _stem(raw_tok)
        if st != raw_tok:
            s_key = f"s:{st}"
            feats[s_key] = feats.get(s_key, 0.0) + 1.6
        for cid in _TERM_TO_CONCEPTS.get(raw_tok, ()):
            feats[cid] = feats.get(cid, 0.0) + 2.5
        for cid in _TERM_TO_CONCEPTS.get(st, ()):
            feats[cid] = feats.get(cid, 0.0) + 2.5
        if len(raw_tok) >= 3:
            for i in range(len(raw_tok) - 2):
                g_key = f"g:{raw_tok[i : i + 3]}"
                feats[g_key] = feats.get(g_key, 0.0) + 0.6
    return feats


def _file_sig(path: Path) -> str:
    try:
        st = path.stat()
    except OSError:
        return "0:0"
    return f"{st.st_mtime_ns}:{st.st_size}"


@dataclass(frozen=True, slots=True)
class SemanticHit:
    """Single ranked hit from the local semantic index."""

    source: str
    ref_id: str
    text: str
    score: float
    ts: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)


class LocalSemanticIndex:
    """Zero-dependency local TF-IDF + bilingual concept index persisted in state dir."""

    def __init__(self, store: StateStore, *, secret_guard: SecretGuard | None = None) -> None:
        self.store = store
        self.secret_guard = secret_guard or SecretGuard()

    def _source_fingerprint(self) -> str:
        p = self.store.paths
        return "|".join(
            (
                _file_sig(p.history),
                _file_sig(p.saved),
                _file_sig(p.sent_files),
                _file_sig(p.file_provenance),
            )
        )

    def _collect_docs(self) -> list[dict[str, Any]]:
        docs: list[dict[str, Any]] = []
        p = self.store.paths

        # History (newest tail capped)
        for row in self.store.read_jsonl(p.history, limit=_MAX_HISTORY_DOCS):
            if row.get("role") not in ("user", "assistant"):
                continue
            txt = str(row.get("text") or "").strip()
            if not txt or self.secret_guard.contains_secret(txt):
                continue
            mid = row.get("message_id")
            raw_ts = row.get("ts")
            docs.append(
                {
                    "source": "history",
                    "ref_id": str(mid)
                    if isinstance(mid, int) and not isinstance(mid, bool)
                    else "",
                    "text": txt[:500],
                    "ts": float(raw_ts)
                    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
                    else 0.0,
                    "meta": {
                        "role": str(row.get("role") or ""),
                        "thread": row.get("thread"),
                        "message_id": mid
                        if isinstance(mid, int) and not isinstance(mid, bool)
                        else None,
                    },
                }
            )

        # Saved answers
        saved = self.store.read_list(p.saved)
        for idx, entry in enumerate(saved):
            if not isinstance(entry, Mapping):
                continue
            txt = str(entry.get("text") or "").strip()
            if not txt or self.secret_guard.contains_secret(txt):
                continue
            token = str(entry.get("id") or idx)
            raw_ts = entry.get("ts")
            docs.append(
                {
                    "source": "saved",
                    "ref_id": token,
                    "text": txt[:500],
                    "ts": float(raw_ts)
                    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
                    else 0.0,
                    "meta": {"token": token},
                }
            )

        # Sent files joined with provenance
        prov_raw = self.store.read_dict(p.file_provenance)
        prov_map = prov_raw if isinstance(prov_raw, Mapping) else {}
        files = self.store.read_jsonl(p.sent_files, limit=_MAX_FILES_DOCS)
        for rev_idx, rec in enumerate(reversed(files)):
            fid = str(rec.get("file_id") or "")
            prov = prov_map.get(fid, {})
            prov_d = prov if isinstance(prov, Mapping) else {}
            parts = [
                str(rec.get("name") or "").strip(),
                str(rec.get("caption") or "").strip(),
                str(prov_d.get("source") or "").strip(),
                str(prov_d.get("space") or "").strip(),
                str(prov_d.get("workspace_path") or "").strip(),
            ]
            combined = " ".join(x for x in parts if x).strip()
            if not combined or self.secret_guard.contains_secret(combined):
                continue
            raw_ts = rec.get("ts")
            docs.append(
                {
                    "source": "files",
                    "ref_id": str(rev_idx),
                    "text": (str(rec.get("name") or "") or combined)[:240],
                    "index_text": combined[:500],
                    "ts": float(raw_ts)
                    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool)
                    else 0.0,
                    "meta": {
                        "rev_idx": rev_idx,
                        "kind": str(rec.get("kind") or "document"),
                        "file_id": fid,
                    },
                }
            )
        return docs

    def rebuild(self, *, force: bool = False) -> dict[str, Any]:
        """Rebuild and atomically persist the local semantic index if sources changed."""
        fp = self._source_fingerprint()
        if not force:
            cur = self.store.read_dict(self.store.paths.semantic_index)
            if (
                isinstance(cur, Mapping)
                and cur.get("fingerprint") == fp
                and isinstance(cur.get("docs"), list)
            ):
                return dict(cur)

        raw_docs = self._collect_docs()
        doc_feats: list[dict[str, float]] = [
            extract_features(str(d.get("index_text") or d.get("text") or "")) for d in raw_docs
        ]
        df: Counter[str] = Counter()
        for fvec in doc_feats:
            for key in fvec:
                df[key] += 1
        n_docs = max(1, len(raw_docs))
        idf: dict[str, float] = {
            k: math.log((n_docs + 1.0) / (c + 1.0)) + 1.0 for k, c in df.items()
        }

        stored_docs: list[dict[str, Any]] = []
        for d, fvec in zip(raw_docs, doc_feats, strict=True):
            weighted = {k: v * idf.get(k, 1.0) for k, v in fvec.items()}
            norm = math.sqrt(sum(v * v for v in weighted.values()))
            if norm <= 0.0:
                continue
            top_items = sorted(weighted.items(), key=lambda kv: kv[1], reverse=True)[
                :_TOP_FEATURES_PER_DOC
            ]
            stored_docs.append(
                {
                    "source": d["source"],
                    "ref_id": d["ref_id"],
                    "text": d["text"],
                    "ts": d["ts"],
                    "meta": d["meta"],
                    "vec": {k: round(v / norm, 4) for k, v in top_items},
                }
            )

        payload: dict[str, Any] = {
            "fingerprint": fp,
            "built_at": time.time(),
            "doc_count": len(stored_docs),
            "idf": {k: round(v, 4) for k, v in idf.items()},
            "docs": stored_docs,
        }
        self.store.update_dict(self.store.paths.semantic_index, lambda _c: payload)
        log_event(
            _LOGGER,
            logging.INFO,
            "semantic_index_rebuilt",
            docs=len(stored_docs),
        )
        return payload

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        limit: int = 8,
        thread_id: int | str | None = None,
        role: str = "all",
        cutoff: float | None = None,
        rebuild_if_stale: bool = True,
    ) -> list[SemanticHit]:
        """Rank local documents by TF-IDF + concept cosine similarity."""
        clean_q = (query or "").strip()
        if not clean_q:
            return []
        eff_scope = scope if scope in SEMANTIC_SCOPES else "all"
        idx = (
            self.rebuild(force=False)
            if rebuild_if_stale
            else self.store.read_dict(self.store.paths.semantic_index)
        )
        if not isinstance(idx, Mapping):
            return []
        raw_idf = idx.get("idf")
        idf: Mapping[str, Any] = raw_idf if isinstance(raw_idf, Mapping) else {}
        raw_docs = idx.get("docs")
        docs: list[Any] = raw_docs if isinstance(raw_docs, list) else []
        q_raw = extract_features(clean_q)
        if not q_raw:
            return []
        q_w = {k: v * float(idf.get(k, 1.5)) for k, v in q_raw.items()}
        q_norm = math.sqrt(sum(v * v for v in q_w.values()))
        if q_norm <= 0.0:
            return []
        q_vec = {k: v / q_norm for k, v in q_w.items()}

        max_ts = max(
            (float(d.get("ts") or 0.0) for d in docs if isinstance(d, Mapping)), default=0.0
        )
        scored: list[SemanticHit] = []
        for d in docs:
            if not isinstance(d, Mapping):
                continue
            src = str(d.get("source") or "")
            if eff_scope != "all" and src != eff_scope:
                continue
            raw_meta = d.get("meta")
            meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
            if src == "history":
                if role != "all" and str(meta.get("role") or "") != role:
                    continue
                if thread_id is not None and str(meta.get("thread")) != str(thread_id):
                    continue
            elif thread_id is not None:
                continue
            dts = float(d.get("ts") or 0.0)
            if cutoff is not None and dts < cutoff:
                continue
            dvec = d.get("vec")
            if not isinstance(dvec, Mapping):
                continue
            dot = sum(qv * float(dvec[k]) for k, qv in q_vec.items() if k in dvec)
            if dot < MIN_SEMANTIC_SCORE:
                continue
            recency = (0.02 * (dts / max_ts)) if max_ts > 0 and dts > 0 else 0.0
            scored.append(
                SemanticHit(
                    source=src,
                    ref_id=str(d.get("ref_id") or ""),
                    text=str(d.get("text") or ""),
                    score=min(1.0, round(dot + recency, 4)),
                    ts=dts,
                    meta=dict(meta),
                )
            )
        scored.sort(key=lambda h: (h.score, h.ts), reverse=True)
        return scored[: max(1, limit)]
