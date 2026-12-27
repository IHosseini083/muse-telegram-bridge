"""Zero-token `/update` command group delegating to UpdateService."""

from __future__ import annotations

import html
from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.domain.updater import UpdateApplyResult, UpdateCheckResult
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.presentation.keyboards import build_update_buttons


def format_update_outcome(
    res: UpdateApplyResult,
    lang: str,
    *,
    auto: bool = False,
) -> str:
    """Format an UpdateApplyResult into localized HTML without leaking secrets."""
    from_ver = bidi_ltr(html.escape(res.from_version))
    to_ver = bidi_ltr(html.escape(res.to_version))
    err = bidi_ltr(html.escape(res.error or "unknown error"))
    v_mode = bidi_ltr(html.escape(res.verification_mode or "unknown"))
    v_detail = bidi_ltr(html.escape((res.verification_detail or "")[:160]))
    if res.ok:
        if res.stage == "applied_restart_pending":
            return t(
                "update.applied_restart_pending",
                lang,
                from_ver=from_ver,
                to_ver=to_ver,
                verify_mode=v_mode,
                verify_detail=v_detail,
            )
        if auto:
            return t(
                "update.auto_applied",
                lang,
                from_ver=from_ver,
                to_ver=to_ver,
                verify_mode=v_mode,
            )
        return t(
            "update.applied",
            lang,
            from_ver=from_ver,
            to_ver=to_ver,
            verify_mode=v_mode,
            verify_detail=v_detail,
        )
    if res.stage == "aborted_pre_swap":
        return t("update.aborted", lang, from_ver=from_ver, error=err)
    if res.stage == "rolled_back":
        key = "update.auto_rolled_back" if auto else "update.rolled_back"
        return t(key, lang, from_ver=from_ver, to_ver=to_ver, error=err)
    if res.stage == "rollback_failed":
        return t("update.rollback_failed", lang, from_ver=from_ver, to_ver=to_ver, error=err)
    if res.stage == "downgrade_refused":
        return t("update.downgrade_refused", lang, current=from_ver, target=to_ver)
    if res.stage == "unsigned_refused":
        if auto:
            return t("update.auto_unsigned_refused", lang, tag=to_ver, reason=err)
        return t("update.unsigned_refused", lang, reason=err)
    return t("update.aborted", lang, from_ver=from_ver, error=err)


def format_update_available_text(
    res: UpdateCheckResult,
    lang: str,
    *,
    confirm_step: bool = False,
    auto_notify: bool = False,
) -> str:
    """Format an UpdateCheckResult with changelog, digest/signer metadata, and major warning."""
    cur_v = bidi_ltr(html.escape(res.current_version))
    lat_v = bidi_ltr(html.escape(res.latest_version))
    tag = bidi_ltr(html.escape(res.latest_tag))
    raw_log = (res.changelog or "—").strip()[:600]
    changelog = html.escape(raw_log)
    warning = t("update.major_warning", lang) if res.major_gate else ""
    if confirm_step:
        sha = bidi_ltr(html.escape(res.commit_sha or "—"))
        digest = bidi_ltr(html.escape(res.sha256_digest or "—"))
        signer = bidi_ltr(html.escape(res.signer or "—"))
        return t(
            "update.confirm_prompt",
            lang,
            current=cur_v,
            latest=lat_v,
            tag=tag,
            sha=sha,
            digest=digest,
            signer=signer,
            changelog=changelog,
            warning=warning,
        )
    if auto_notify:
        return t(
            "update.auto_notify",
            lang,
            current=cur_v,
            latest=lat_v,
            tag=tag,
            changelog=changelog,
            warning=warning,
        )
    return (
        t(
            "update.available",
            lang,
            current=cur_v,
            latest=lat_v,
            tag=tag,
            changelog=changelog,
        )
        + warning
    )


class UpdateCommands:
    """Handles `/update` and `/update apply` via the injected UpdateService."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(["/update"], group="diagnostics", handler=self._cmd_update)

    def _cmd_update(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        updater = self.ctx.updater
        if updater is None:
            self.ctx.send_local(
                chat_id,
                t("update.check_failed", lang, error=bidi_ltr("updater unavailable")),
            )
            return []
        res: UpdateCheckResult = updater.check_for_update(source="manual")
        if not res.ok:
            self.ctx.send_local(
                chat_id,
                t("update.check_failed", lang, error=bidi_ltr(html.escape(res.error or "error"))),
            )
            return []
        if res.change_kind == "downgrade":
            self.ctx.send_local(
                chat_id,
                t(
                    "update.downgrade_refused",
                    lang,
                    current=bidi_ltr(html.escape(res.current_version)),
                    target=bidi_ltr(html.escape(res.latest_version)),
                ),
            )
            return []
        if not res.update_available:
            self.ctx.send_local(
                chat_id,
                t(
                    "update.up_to_date",
                    lang,
                    current=bidi_ltr(html.escape(res.current_version)),
                    latest=bidi_ltr(html.escape(res.latest_version or res.current_version)),
                ),
            )
            return []
        want_apply = args.strip().lower() == "apply"
        if want_apply and not res.signed:
            reason = bidi_ltr(html.escape(res.signature_error or "unsigned release"))
            self.ctx.send_local(chat_id, t("update.unsigned_refused", lang, reason=reason))
            return []
        token = ""
        if want_apply:
            token = updater.create_confirmation(res, chat_id=chat_id)
        text = format_update_available_text(res, lang, confirm_step=want_apply)
        btns = build_update_buttons(
            res.latest_tag, lang, confirm_step=want_apply, confirm_token=token
        )
        sent = self.ctx.send_local(chat_id, text, buttons=btns)
        if token:
            result = sent.get("result") if isinstance(sent, Mapping) else None
            if isinstance(result, Mapping) and isinstance(result.get("message_id"), int):
                updater.bind_confirmation_message(token, int(result["message_id"]))
            else:
                updater.discard_confirmation(token)
        return []
