"""Atomic non-blocking approval workflow and session grant tracking."""

from __future__ import annotations

import time
import uuid
from typing import Any, cast

from telegram_bridge.config import BridgeConfig
from telegram_bridge.models import ApprovalRecord
from telegram_bridge.state.store import StateStore


class ApprovalService:
    """Manages approval requests with TTL expiry and single-use atomic consumption."""

    def __init__(self, config: BridgeConfig, store: StateStore) -> None:
        self.config = config
        self.store = store

    def is_granted(self, category: str, now: float | None = None) -> bool:
        """Return True if an active session grant exists for `category`."""
        current_ts = now if now is not None else time.time()
        grants = self.store.read_dict(self.store.paths.grants)
        expires = grants.get(category)
        return isinstance(expires, (int, float)) and float(expires) > current_ts

    def list_grants(self, now: float | None = None) -> dict[str, float]:
        """Return active (unexpired) session grants as `{category: expires_ts}`."""
        current_ts = now if now is not None else time.time()
        grants = self.store.read_dict(self.store.paths.grants)
        return {
            str(k): float(v)
            for k, v in grants.items()
            if isinstance(v, (int, float)) and float(v) > current_ts
        }

    def revoke_grant(self, category: str | None = None) -> int:
        """Revoke one category grant, or all when category is None. Returns count removed."""
        removed = [0]

        def _revoke(cur: dict[str, Any]) -> dict[str, Any]:
            if category is None:
                removed[0] = len(cur)
                return {}
            if category in cur:
                removed[0] = 1
                return {k: v for k, v in cur.items() if k != category}
            return cur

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

    def set_card_message_id(self, aid: str, message_id: int) -> None:
        """Attach the Telegram message_id of the rendered approval card for expiry cleanup."""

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
        ttl: int | None = None,
        now: float | None = None,
    ) -> ApprovalRecord:
        """Store a new pending approval record atomically."""
        current_ts = now if now is not None else time.time()
        effective_ttl = max(
            1, ttl if ttl is not None else self.config.timing.approval_default_ttl_s
        )
        aid = uuid.uuid4().hex[:10]
        rec: ApprovalRecord = {
            "id": aid,
            "title": title,
            "details": details,
            "plan": plan,
            "category": category,
            "risk": risk,
            "expires": current_ts + effective_ttl,
            "reply_to": reply_to,
            "chat_id": chat_id,
        }
        self.store.update_dict(self.store.paths.approvals, lambda cur: {**cur, aid: dict(rec)})
        return rec

    def consume(
        self,
        aid: str,
        decision: str,
        now: float | None = None,
    ) -> ApprovalRecord | None:
        """Atomically pop a pending approval (preventing double-approval races).

        Returns the record if valid and unexpired, or None otherwise.
        When `decision == "session"`, records a short session grant (config TTL, default 2h)
        for its category. Grants are listed and revocable via /panel.
        """
        current_ts = now if now is not None else time.time()
        popped: list[ApprovalRecord | None] = [None]

        def _pop(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(aid)
            if not isinstance(rec, dict):
                return cur
            out = {k: v for k, v in cur.items() if k != aid}
            expires = rec.get("expires")
            if isinstance(expires, (int, float)) and float(expires) >= current_ts:
                popped[0] = cast(ApprovalRecord, rec)
            return out

        self.store.update_dict(self.store.paths.approvals, _pop)
        rec = popped[0]
        if rec is None:
            return None
        if decision == "session":
            category = str(rec.get("category") or "")
            if category:
                grant_until = current_ts + self.config.timing.session_grant_ttl_s
                self.store.update_dict(
                    self.store.paths.grants,
                    lambda cur: {**cur, category: grant_until},
                )
        return rec

    def expire_and_list(self, now: float | None = None) -> list[ApprovalRecord]:
        """Atomically prune expired approval records and return the removed entries."""
        current_ts = now if now is not None else time.time()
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
