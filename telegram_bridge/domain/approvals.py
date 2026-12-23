"""Atomic non-blocking approval workflow and action-bound session grant tracking."""

from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from collections.abc import Mapping
from typing import Any, cast

from telegram_bridge.config import HIGH_RISK_APPROVAL_CATEGORIES, BridgeConfig, BridgeTiming
from telegram_bridge.errors import ValidationError
from telegram_bridge.models import ApprovalRecord
from telegram_bridge.state.store import StateStore


def is_high_risk_approval(category: str, risk: str) -> bool:
    """Return True when an action must always require fresh one-time owner approval."""
    return (
        risk.strip().lower() == "high" or category.strip().lower() in HIGH_RISK_APPROVAL_CATEGORIES
    )


def normalize_approval_target(target: str | None) -> str:
    """Normalize an approval target (site, recipient, path, resource) for digest binding."""
    return " ".join((target or "").strip().lower().split())[:240]


def clamp_approval_ttl(ttl: int | None, timing: BridgeTiming) -> int:
    """Bound approval card TTL to `[approval_min_ttl_s, approval_max_ttl_s]` (30s..900s)."""
    raw = timing.approval_default_ttl_s if ttl is None else int(ttl)
    return max(timing.approval_min_ttl_s, min(timing.approval_max_ttl_s, raw))


def _normalize_amount(amount: float | None) -> float | None:
    if amount is None:
        return None
    val = float(amount)
    if not math.isfinite(val) or val < 0.0:
        raise ValidationError("approval amount must be a finite non-negative number")
    return val


def compute_action_digest(
    *,
    category: str,
    target: str = "",
    chat_id: int | str | None = None,
    task_id: int | str | None = None,
) -> str:
    """Compute a deterministic digest binding category, target, chat_id, and task_id."""
    canonical = {
        "category": category.strip().lower(),
        "chat_id": "" if chat_id is None else str(chat_id).strip(),
        "target": normalize_approval_target(target),
        "task_id": "" if task_id is None else str(task_id).strip(),
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def format_scope_label(category: str, target: str, amount: float | None = None) -> str:
    """Build a concise human-readable scope string for approval cards and `/panel`."""
    cat = category.strip() or "action"
    tgt = " ".join((target or "").strip().split())[:80]
    base = f"{cat} → {tgt}" if tgt else cat
    if amount is not None:
        return f"{base} (≤ {amount:g})"
    return base


class ApprovalService:
    """Manages approval requests with TTL bounds, single-use pops, and action-bound grants."""

    def __init__(self, config: BridgeConfig, store: StateStore) -> None:
        self.config = config
        self.store = store

    def _effective_chat(self, chat_id: int | str | None) -> str:
        if chat_id is None:
            return str(self.config.owner_id) if self.config.is_owner_configured else ""
        return str(chat_id).strip()

    def is_granted(
        self,
        category: str,
        *,
        target: str = "",
        amount: float | None = None,
        chat_id: int | str | None = None,
        task_id: int | str | None = None,
        risk: str = "medium",
        now: float | None = None,
    ) -> bool:
        """Return True ONLY if an active, action-bound session grant matches this exact action."""
        if is_high_risk_approval(category, risk):
            return False
        eff_amount = _normalize_amount(amount)
        eff_chat = self._effective_chat(chat_id)
        eff_cat = category.strip().lower()
        eff_target = normalize_approval_target(target)
        eff_task = "" if task_id is None else str(task_id).strip()
        digest = compute_action_digest(
            category=eff_cat,
            target=eff_target,
            chat_id=eff_chat,
            task_id=eff_task,
        )
        current_ts = now if now is not None else time.time()
        grants = self.store.read_dict(self.store.paths.grants)
        rec = grants.get(digest)
        # Legacy v1.5.0 float-only category entries are ignored (fail closed).
        if not isinstance(rec, Mapping):
            return False
        expires_at = rec.get("expires_at")
        if (
            not isinstance(expires_at, (int, float))
            or isinstance(expires_at, bool)
            or float(expires_at) <= current_ts
        ):
            return False
        if (
            str(rec.get("category") or "").strip().lower() != eff_cat
            or normalize_approval_target(str(rec.get("target") or "")) != eff_target
            or str(rec.get("chat_id") or "").strip() != eff_chat
            or str(rec.get("task_id") or "").strip() != eff_task
        ):
            return False
        ceiling = rec.get("amount_ceiling")
        if ceiling is None:
            return eff_amount is None
        if not isinstance(ceiling, (int, float)) or isinstance(ceiling, bool):
            return False
        if eff_amount is None:
            return False
        return eff_amount <= float(ceiling)

    def list_grants(self, now: float | None = None) -> dict[str, dict[str, Any]]:
        """Return active (unexpired) action-bound session grants as `{digest: grant_dict}`."""
        current_ts = now if now is not None else time.time()
        grants = self.store.read_dict(self.store.paths.grants)
        out: dict[str, dict[str, Any]] = {}
        for k, v in grants.items():
            if not isinstance(v, Mapping):
                continue
            exp = v.get("expires_at")
            if (
                isinstance(exp, (int, float))
                and not isinstance(exp, bool)
                and float(exp) > current_ts
            ):
                out[str(k)] = dict(v)
        return out

    def revoke_grant(self, key_or_category: str | None = None) -> int:
        """Revoke matching digest/category grant(s), or all when None. Returns count removed."""
        removed = [0]

        def _revoke(cur: dict[str, Any]) -> dict[str, Any]:
            if key_or_category is None:
                removed[0] = len(cur)
                return {}
            target = key_or_category.strip().lower()
            kept: dict[str, Any] = {}
            dropped = 0
            for k, v in cur.items():
                if (
                    k == key_or_category
                    or k.lower() == target
                    or (
                        isinstance(v, Mapping)
                        and str(v.get("category") or "").strip().lower() == target
                    )
                ):
                    dropped += 1
                else:
                    kept[k] = v
            removed[0] = dropped
            return kept if dropped else cur

        self.store.update_dict(self.store.paths.grants, _revoke)
        return removed[0]

    def clear_grants(self) -> None:
        """Revoke all session grants (invoked on /new)."""
        self.store.update_dict(self.store.paths.grants, lambda _cur: {})

    def has_pending_unexpired(self, now: float | None = None) -> bool:
        """Return True if any approval card is currently unexpired and awaiting decision."""
        current_ts = now if now is not None else time.time()
        approvals = self.store.read_dict(self.store.paths.approvals)
        return any(
            isinstance(rec, dict)
            and isinstance(rec.get("expires"), (int, float))
            and float(rec["expires"]) > current_ts
            for rec in approvals.values()
        )

    def get_pending_for(
        self,
        chat_id: int | str,
        task_id: int | str | None = None,
        now: float | None = None,
    ) -> ApprovalRecord | None:
        """Return the soonest-expiring unexpired approval for `chat_id` (optionally `task_id`)."""
        current_ts = now if now is not None else time.time()
        approvals = self.store.read_dict(self.store.paths.approvals)
        target_chat = str(chat_id)
        target_task = str(task_id) if task_id is not None and str(task_id) != "" else None
        matches: list[ApprovalRecord] = []
        for rec in approvals.values():
            if not isinstance(rec, dict):
                continue
            expires = rec.get("expires")
            if not isinstance(expires, (int, float)) or float(expires) <= current_ts:
                continue
            if str(rec.get("chat_id", "")) != target_chat:
                continue
            rec_reply = rec.get("reply_to")
            if target_task is not None and rec_reply is not None and str(rec_reply) != target_task:
                continue
            matches.append(cast(ApprovalRecord, dict(rec)))
        if not matches:
            return None
        return min(matches, key=lambda r: float(r.get("expires") or 0.0))

    def get_pending_by_id(self, aid: str, now: float | None = None) -> ApprovalRecord | None:
        """Return an unexpired approval record by ID without consuming it."""
        current_ts = now if now is not None else time.time()
        rec = self.store.read_dict(self.store.paths.approvals).get(aid)
        if not isinstance(rec, dict):
            return None
        expires = rec.get("expires")
        if not isinstance(expires, (int, float)) or float(expires) < current_ts:
            return None
        return cast(ApprovalRecord, dict(rec))

    def set_card_message_id(self, aid: str, message_id: int) -> None:
        """Attach the Telegram message_id of the rendered approval card for binding and expiry."""

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(aid)
            if not isinstance(rec, dict):
                return cur
            return {**cur, aid: {**rec, "card_message_id": int(message_id)}}

        self.store.update_dict(self.store.paths.approvals, _apply)

    def mark_notified(self, aid: str, now: float | None = None) -> bool:
        """Atomically mark an approval as notified once.

        Returns True strictly on the first call for an unexpired approval that has no
        Telegram card (`card_message_id`) already sent.
        """
        current_ts = now if now is not None else time.time()
        marked = [False]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(aid)
            if not isinstance(rec, dict):
                return cur
            if float(rec.get("expires") or 0.0) <= current_ts:
                return cur
            if rec.get("notified") or isinstance(rec.get("card_message_id"), int):
                return cur
            marked[0] = True
            return {**cur, aid: {**rec, "notified": True, "notified_at": current_ts}}

        self.store.update_dict(self.store.paths.approvals, _apply)
        return marked[0]

    def create(
        self,
        *,
        chat_id: int | str,
        reply_to: int | str | None,
        title: str,
        details: str,
        plan: str,
        category: str,
        risk: str,
        target: str | None = None,
        amount: float | None = None,
        task_id: int | str | None = None,
        ttl: int | None = None,
        now: float | None = None,
    ) -> ApprovalRecord:
        """Store a new bounded, action-bound pending approval record atomically."""
        current_ts = now if now is not None else time.time()
        effective_ttl = clamp_approval_ttl(ttl, self.config.timing)
        eff_target = (target if target is not None and target.strip() else title).strip()[:240]
        eff_amount = _normalize_amount(amount)
        eff_task = task_id if task_id is not None else reply_to
        digest = compute_action_digest(
            category=category,
            target=eff_target,
            chat_id=chat_id,
            task_id=eff_task,
        )
        allow_session = not is_high_risk_approval(category, risk)
        scope_label = format_scope_label(category, eff_target, eff_amount)
        aid = uuid.uuid4().hex[:10]
        rec: ApprovalRecord = {
            "id": aid,
            "title": title,
            "details": details,
            "plan": plan,
            "category": category,
            "target": eff_target,
            "amount": eff_amount,
            "action_digest": digest,
            "scope_label": scope_label,
            "risk": risk,
            "expires": current_ts + effective_ttl,
            "ttl_s": effective_ttl,
            "allow_session": allow_session,
            "reply_to": eff_task,
            "chat_id": chat_id,
        }
        self.store.update_dict(self.store.paths.approvals, lambda cur: {**cur, aid: dict(rec)})
        return rec

    def consume(
        self,
        aid: str,
        decision: str,
        now: float | None = None,
        *,
        chat_id: int | str | None = None,
        card_message_id: int | None = None,
    ) -> ApprovalRecord | None:
        """Atomically validate and pop a pending approval (binding chat_id and card_message_id).

        Returns the record if valid, matching, and unexpired, or None otherwise.
        On mismatch or forbidden high-risk `session` decision, the pending record is NOT popped.
        When `decision == "session"` for a non-high-risk action, stores a structured grant bound
        to `action_digest` (category + target + amount ceiling + chat_id + task_id).
        """
        current_ts = now if now is not None else time.time()
        popped: list[ApprovalRecord | None] = [None]

        def _pop(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(aid)
            if not isinstance(rec, dict):
                return cur
            expires = rec.get("expires")
            if not isinstance(expires, (int, float)) or float(expires) < current_ts:
                return {k: v for k, v in cur.items() if k != aid}
            if chat_id is not None and str(rec.get("chat_id", "")) != str(chat_id):
                return cur
            stored_mid = rec.get("card_message_id")
            if stored_mid is not None and (
                card_message_id is None
                or isinstance(card_message_id, bool)
                or int(card_message_id) != int(stored_mid)
            ):
                return cur
            if decision == "session" and (
                not rec.get("allow_session", True)
                or is_high_risk_approval(str(rec.get("category") or ""), str(rec.get("risk") or ""))
            ):
                return cur
            popped[0] = cast(ApprovalRecord, dict(rec))
            return {k: v for k, v in cur.items() if k != aid}

        self.store.update_dict(self.store.paths.approvals, _pop)
        rec = popped[0]
        if rec is None:
            return None
        if decision == "session":
            category = str(rec.get("category") or "").strip().lower()
            target = str(rec.get("target") or rec.get("title") or "")
            eff_chat = str(rec.get("chat_id") or "").strip()
            eff_task = "" if rec.get("reply_to") is None else str(rec.get("reply_to")).strip()
            digest = str(
                rec.get("action_digest")
                or compute_action_digest(
                    category=category,
                    target=target,
                    chat_id=eff_chat,
                    task_id=eff_task,
                )
            )
            if category and digest:
                grant_until = current_ts + self.config.timing.session_grant_ttl_s
                grant_entry: dict[str, Any] = {
                    "digest": digest,
                    "category": category,
                    "target": normalize_approval_target(target),
                    "amount_ceiling": rec.get("amount"),
                    "chat_id": eff_chat,
                    "task_id": eff_task,
                    "scope_label": str(
                        rec.get("scope_label")
                        or format_scope_label(category, target, rec.get("amount"))
                    ),
                    "granted_at": current_ts,
                    "expires_at": grant_until,
                }
                self.store.update_dict(
                    self.store.paths.grants,
                    lambda cur: {**cur, digest: grant_entry},
                )
        return rec

    def expire_and_list(self, now: float | None = None) -> list[ApprovalRecord]:
        """Atomically prune expired approval records and return the removed entries."""
        current_ts = now if now is not None else time.time()
        snapshot = self.store.read_dict(self.store.paths.approvals)
        if not snapshot or all(
            isinstance(v, dict) and float(v.get("expires", 0)) > current_ts
            for v in snapshot.values()
        ):
            return []
        expired: list[ApprovalRecord] = []

        def _prune(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, Any] = {}
            for k, v in cur.items():
                if isinstance(v, dict) and float(v.get("expires", 0)) > current_ts:
                    live[k] = v
                elif isinstance(v, dict):
                    expired.append(cast(ApprovalRecord, dict(v)))
            return live

        self.store.update_dict(self.store.paths.approvals, _prune)
        return expired

    def expire(self, now: float | None = None) -> int:
        """Atomically prune expired approval records without clobbering live ones."""
        return len(self.expire_and_list(now))
