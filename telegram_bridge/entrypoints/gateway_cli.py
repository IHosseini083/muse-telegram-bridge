"""CLI argument parsing and subcommand dispatch for `bin/tg.py`."""

from __future__ import annotations

import argparse
import html
import json
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.bot_settings import BotFullInfo, sync_bot_settings
from telegram_bridge.domain.diag_bundle import (
    build_redacted_diag_bundle,
    export_redacted_diag_bundle,
)
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.probe105 import run_probe_105
from telegram_bridge.domain.prompt_library import parse_source_spec, render_search_source_cards
from telegram_bridge.domain.reminders import parse_when_with_recurrence
from telegram_bridge.domain.security import (
    SecretGuard,
    sanitize_code_lang,
    validate_cli_path,
    validate_https_url,
)
from telegram_bridge.domain.voice import is_voice_locked, resolve_voice_reply_mode
from telegram_bridge.errors import ErrorClass, SecurityError, StateError, ValidationError
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport
from telegram_bridge.tz import format_local_time, resolve_owner_timezone, validate_timezone

if TYPE_CHECKING:
    from telegram_bridge.entrypoints.gateway import TelegramGateway


def _read_text_arg(value: str | None) -> str:
    return sys.stdin.read() if value == "-" else (value or "")


def build_arg_parser(default_owner_id: int) -> argparse.ArgumentParser:
    """Build the backward-compatible tg.py CLI argument parser."""
    parser = argparse.ArgumentParser(prog="tg.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send")
    s.add_argument("--chat", required=True)
    s.add_argument("--text", default="-")
    s.add_argument("--html", action="store_true")
    s.add_argument("--reply-to")
    s.add_argument("--quote")
    s.add_argument("--buttons")
    s.add_argument("--silent", action="store_true")
    s.add_argument("--no-preview", action="store_true")
    s.add_argument("--preview-url")
    s.add_argument("--preview-small", action="store_true")
    s.add_argument("--preview-large", action="store_true")
    s.add_argument("--preview-above", action="store_true")
    s.add_argument("--effect")
    s.add_argument("--long", default="auto", choices=["auto", "split", "file"])
    s.add_argument("--title")
    s.add_argument("--file-name")
    s.add_argument("--summary")
    s.add_argument("--actions", action="store_true")
    s.add_argument("--suggest", nargs="*")
    s.add_argument("--rich", action="store_true")
    s.add_argument("--task")
    s.add_argument("--thread")
    s.add_argument("--idempotency-key")
    s.add_argument("--no-thinking", action="store_true")
    s.add_argument("--no-timer", action="store_true")
    s.add_argument("--keep-typing", action="store_true")
    s.add_argument("--failed", action="store_true")
    s.add_argument("--fail-reason")
    s.add_argument("--no-log", action="store_true")

    e = sub.add_parser("edit")
    e.add_argument("--chat")
    e.add_argument("--message-id")
    e.add_argument("--inline-message-id")
    e.add_argument("--text", default="-")
    e.add_argument("--html", action="store_true")
    e.add_argument("--buttons")
    e.add_argument("--rich", action="store_true")
    e.add_argument("--no-log", action="store_true")
    e.add_argument("--task")

    ph = sub.add_parser("phase")
    ph.add_argument("--text", default="")
    ph.add_argument("--tool")
    ph.add_argument("--progress", type=int)
    ph.add_argument("--task")
    ph.add_argument("--chat", default=str(default_owner_id))
    ph.add_argument("--waiting-approval", action="store_true")
    ph.add_argument("--site")
    ph.add_argument("--reason")
    ph.add_argument("--ttl", type=int)

    mp = sub.add_parser("muse-ping")
    mp.add_argument("--source", default="worker")

    r = sub.add_parser("react")
    r.add_argument("--chat", required=True)
    r.add_argument("--message-id", required=True)
    r.add_argument("--emoji", required=True)

    for kind in ("photo", "video", "animation", "document"):
        m = sub.add_parser(kind)
        m.add_argument("--chat", required=True)
        m.add_argument("--path", required=True)
        m.add_argument("--caption")
        m.add_argument("--spoiler", action="store_true")
        m.add_argument("--above", action="store_true")
        m.add_argument("--with-original", action="store_true")
        m.add_argument("--reply-to")
        m.add_argument("--thread")
        m.add_argument("--task")
        m.add_argument("--allow-outside-workspace", action="store_true")

    al = sub.add_parser("album")
    al.add_argument("--chat", required=True)
    al.add_argument("--paths", nargs="+", required=True)
    al.add_argument("--caption")
    al.add_argument("--reply-to")
    al.add_argument("--thread")
    al.add_argument("--allow-outside-workspace", action="store_true")

    vc = sub.add_parser("voice")
    vc.add_argument("--chat", required=True)
    vc.add_argument("--path", required=True)
    vc.add_argument("--caption")
    vc.add_argument("--duration", type=int)
    vc.add_argument("--reply-to")
    vc.add_argument("--thread")
    vc.add_argument("--task")
    vc.add_argument("--allow-outside-workspace", action="store_true")

    au = sub.add_parser("audio")
    au.add_argument("--chat", required=True)
    au.add_argument("--path", required=True)
    au.add_argument("--caption")
    au.add_argument("--duration", type=int)
    au.add_argument("--performer")
    au.add_argument("--title")
    au.add_argument("--reply-to")
    au.add_argument("--thread")
    au.add_argument("--task")
    au.add_argument("--allow-outside-workspace", action="store_true")

    vn = sub.add_parser("video-note")
    vn.add_argument("--chat", required=True)
    vn.add_argument("--path", required=True)
    vn.add_argument("--duration", type=int)
    vn.add_argument("--length", type=int)
    vn.add_argument("--reply-to")
    vn.add_argument("--thread")
    vn.add_argument("--task")
    vn.add_argument("--allow-outside-workspace", action="store_true")

    st = sub.add_parser("sticker")
    st.add_argument("--chat", required=True)
    st.add_argument("--path")
    st.add_argument("--file-id")
    st.add_argument("--emoji")
    st.add_argument("--reply-to")
    st.add_argument("--thread")
    st.add_argument("--task")
    st.add_argument("--allow-outside-workspace", action="store_true")

    loc = sub.add_parser("location")
    loc.add_argument("--chat", required=True)
    loc.add_argument("--lat", type=float, required=True)
    loc.add_argument("--lon", type=float, required=True)
    loc.add_argument("--accuracy", type=float)
    loc.add_argument("--live-period", type=int)
    loc.add_argument("--heading", type=int)
    loc.add_argument("--proximity-radius", type=int)
    loc.add_argument("--reply-to")
    loc.add_argument("--thread")
    loc.add_argument("--task")

    vm = sub.add_parser("voice-mode")
    vm.add_argument("--chat", default=str(default_owner_id))
    vm.add_argument("--mode", choices=("off", "auto", "always", "clear"))

    co = sub.add_parser("code")
    co.add_argument("--chat", required=True)
    co.add_argument("--path", required=True)
    co.add_argument("--lang")
    co.add_argument("--title")
    co.add_argument("--reply-to")
    co.add_argument("--thread")
    co.add_argument("--allow-outside-workspace", action="store_true")
    co.add_argument("--pin", action="store_true")

    sr = sub.add_parser("search-result")
    sr.add_argument("--chat", required=True)
    sr.add_argument("--text", required=True)
    sr.add_argument("--source", action="append", default=[])
    sr.add_argument("--reply-to")
    sr.add_argument("--thread")

    po = sub.add_parser("poll")
    po.add_argument("--chat", required=True)
    po.add_argument("--question", required=True)
    po.add_argument("--option", action="append", required=True)
    po.add_argument("--quiz", type=int)
    po.add_argument("--explanation")
    po.add_argument("--multiple", action="store_true")

    ap = sub.add_parser("approve")
    ap.add_argument("--chat", required=True)
    ap.add_argument("--reply-to")
    ap.add_argument("--task")
    ap.add_argument("--title", required=True)
    ap.add_argument("--details", required=True)
    ap.add_argument("--plan", required=True)
    ap.add_argument("--category", required=True)
    ap.add_argument("--target")
    ap.add_argument("--amount", type=float)
    ap.add_argument("--risk", default="medium")
    ap.add_argument("--ttl", type=int, default=300)

    cg = sub.add_parser("check-grant")
    cg.add_argument("--category", required=True)
    cg.add_argument("--target", default="")
    cg.add_argument("--amount", type=float)
    cg.add_argument("--chat", default=str(default_owner_id))
    cg.add_argument("--task")
    cg.add_argument("--risk", default="medium")

    sl = sub.add_parser("secure-link")
    sl.add_argument("--chat", required=True)
    sl.add_argument("--url", required=True)
    sl.add_argument("--service", required=True)
    sl.add_argument("--provider", required=True)

    cc = sub.add_parser("check-cancel")
    cc.add_argument("--chat", required=True)
    cc.add_argument("--message-id", required=True)

    hi = sub.add_parser("history")
    hi.add_argument("--thread")
    hi.add_argument("--last", type=int, default=30)

    tc = sub.add_parser("topic-create")
    tc.add_argument("--name", required=True)
    tc.add_argument("--emoji")

    tr = sub.add_parser("topic-rename")
    tr.add_argument("--thread", required=True)
    tr.add_argument("--name", required=True)
    tr.add_argument("--emoji")

    sub.add_parser("topics")

    tclose = sub.add_parser("topic-close")
    tclose.add_argument("--thread", required=True)

    treopen = sub.add_parser("topic-reopen")
    treopen.add_argument("--thread", required=True)

    tctx = sub.add_parser("topic-context")
    tctx.add_argument("--thread", required=True)
    tctx_g = tctx.add_mutually_exclusive_group(required=True)
    tctx_g.add_argument("--text")
    tctx_g.add_argument("--clear", action="store_true")
    tctx.add_argument("--no-pin", action="store_true")

    tsum = sub.add_parser("topic-summary")
    tsum.add_argument("--thread", required=True)
    tsum_g = tsum.add_mutually_exclusive_group(required=True)
    tsum_g.add_argument("--text")
    tsum_g.add_argument("--clear", action="store_true")
    tsum.add_argument("--no-pin", action="store_true")

    tinfo = sub.add_parser("topic-info")
    tinfo.add_argument("--thread", required=True)

    tcsum = sub.add_parser("topic-close-summary")
    tcsum.add_argument("--thread", required=True)
    tcsum.add_argument("--summary", default="")
    tcsum.add_argument("--no-handoff", action="store_true")

    msync = sub.add_parser("muse-sync")
    msync.add_argument("--file", required=True)
    msync.add_argument("--allow-outside-workspace", action="store_true")

    mup = sub.add_parser("muse-upsert")
    mup.add_argument("--kind", required=True, choices=["space", "goal", "artifact"])
    mup.add_argument("--id", required=True)
    mup.add_argument("--title", required=True)
    mup.add_argument("--summary", default="")
    mup.add_argument("--status", default="")
    mup.add_argument("--space", default="")
    mup.add_argument("--path", default="")
    mup.add_argument("--file-id", default="")
    mup.add_argument("--url", default="")
    mup.add_argument("--item-kind", default="")
    mup.add_argument("--progress", default="")
    mup.add_argument("--due", default="")

    mlt = sub.add_parser("muse-link-thread")
    mlt.add_argument("--thread", required=True)
    mlt.add_argument("--url", required=True)
    mlt.add_argument("--space", default="")
    mlt.add_argument("--label", default="")

    sub.add_parser("muse-status")

    fp = sub.add_parser("file-provenance")
    fp.add_argument("--file-id", required=True)
    fp.add_argument("--source", default="cli")
    fp.add_argument("--workspace-path", default="")
    fp.add_argument("--thread")
    fp.add_argument("--space", default="")
    fp.add_argument("--url", default="")
    fp.add_argument("--name", default="")

    rm = sub.add_parser("remind")
    rm.add_argument("--when", required=True)
    rm.add_argument("--text", required=True)
    rm.add_argument("--reply-to")

    sub.add_parser("reminders")

    bgn = sub.add_parser("bg-notify")
    bgn.add_argument("--chat", default=str(default_owner_id))
    bgn.add_argument("--title", required=True)
    bgn.add_argument("--status", choices=("ok", "failed", "cancelled"), default="ok")
    bgn.add_argument("--summary", default="")
    bgn.add_argument("--duration", type=float)
    bgn.add_argument("--task-id")
    bgn.add_argument("--thread")
    bgn.add_argument("--force-ring", action="store_true")

    dga = sub.add_parser("digest-add")
    dga.add_argument("--kind", choices=("class", "review", "deadline", "note"), default="note")
    dga.add_argument("--title", required=True)
    dga.add_argument("--date")
    dga.add_argument("--detail", default="")

    dgc = sub.add_parser("digest-clear")
    dgc.add_argument("--date")
    dgc.add_argument("--all", action="store_true")

    sub.add_parser("digest-status")

    sub.add_parser("settings")
    tzp = sub.add_parser("set-timezone")
    tzp.add_argument("--timezone", required=True)

    sub.add_parser("set-profile")
    gc = sub.add_parser("get-commands")
    gc.add_argument("--lang")
    sub.add_parser("thinking-status")

    ty = sub.add_parser("typing")
    ty.add_argument("--chat", required=True)
    ty.add_argument("--action", default="typing")

    dl = sub.add_parser("download")
    dl.add_argument("--file-id", required=True)
    dl.add_argument("--out", required=True)
    dl.add_argument("--allow-outside-workspace", action="store_true")
    dl.add_argument("--overwrite", action="store_true")

    sub.add_parser("get-me")
    sub.add_parser("delete-webhook")
    sub.add_parser("get-updates")

    es = sub.add_parser("ephemeral-send")
    es.add_argument("--chat", required=True)
    es.add_argument("--text", default="-")
    es.add_argument("--callback-query-id")
    es.add_argument("--replace-callback", action="store_true")
    es.add_argument("--buttons")

    ee = sub.add_parser("ephemeral-edit")
    ee.add_argument("--chat", required=True)
    ee.add_argument("--ephemeral-message-id", type=int, required=True)
    ee.add_argument("--text", default="-")
    ee.add_argument("--buttons")

    ed = sub.add_parser("ephemeral-delete")
    ed.add_argument("--chat", required=True)
    ed.add_argument("--ephemeral-message-id", type=int, required=True)

    bs = sub.add_parser("bot-settings")
    bs.add_argument("--inline", choices=["true", "false"])
    bs.add_argument("--inline-placeholder")
    bs.add_argument("--join-groups", choices=["true", "false"])
    bs.add_argument("--group-privacy", choices=["on", "off"])
    bs.add_argument("--topics", choices=["true", "false"])
    bs.add_argument("--topic-sidebar", choices=["true", "false"])
    bs.add_argument("--user-topics", choices=["true", "false"])
    bs.add_argument("--apply", action="store_true")

    pr = sub.add_parser("probe-105")
    pr.add_argument("--keep", action="store_true")
    sub.add_parser("export-diag")
    hp = sub.add_parser("heartbeat-probe")
    hp.add_argument("--check-only", action="store_true")
    hp.add_argument("--drain", action="store_true")
    sub.add_parser("heartbeat-status")
    pp = sub.add_parser("probe-provisioned")
    pp.add_argument("--probe-id", required=True)
    pp.add_argument("--schedule", required=True)
    prem = sub.add_parser("probe-removed")
    prem.add_argument("--probe-id", default="")
    sub.add_parser("probe-status")
    dll = sub.add_parser("dead-letter-list")
    dll.add_argument("--include-replayed", action="store_true")
    dlr = sub.add_parser("dead-letter-replay")
    dlr.add_argument("--update-id", type=int, required=True)
    di = sub.add_parser("drain-inbox")
    di.add_argument("--non-blocking", action="store_true")
    di.add_argument("--drain-lock-held", action="store_true")
    di.add_argument("--touch-muse-heartbeat", action="store_true")
    tr_cmd = sub.add_parser("transcript")
    tr_cmd.add_argument("--chat", required=True)
    tr_cmd.add_argument("--text", required=True)
    tr_cmd.add_argument("--reply-to")
    tr_cmd.add_argument("--thread")
    tr_cmd.add_argument("--duration", type=int)
    tr_cmd.add_argument("--ring", action="store_true")

    s_add = sub.add_parser("schedule-add")
    s_add.add_argument("--when", required=True)
    s_add.add_argument("--prompt", required=True)
    s_add.add_argument("--thread", type=int)
    sub.add_parser("schedule-list")
    s_can = sub.add_parser("schedule-cancel")
    s_can.add_argument("--id", required=True)
    s_snz = sub.add_parser("schedule-snooze")
    s_snz.add_argument("--id", required=True)
    s_snz.add_argument("--preset", choices=("15", "60", "tom"), default="15")

    sem = sub.add_parser("semantic-search")
    sem.add_argument("--query", default="")
    sem.add_argument("--scope", choices=("all", "history", "saved", "files"), default="all")
    sem.add_argument("--limit", type=int, default=8)
    sem.add_argument("--rebuild", action="store_true")

    sub.add_parser("miniapp-state")
    ma_exp = sub.add_parser("miniapp-export")
    ma_exp.add_argument("--out", required=True)
    ma_exp.add_argument("--lang", choices=("fa", "en"), default="fa")
    ma_act = sub.add_parser("miniapp-action")
    ma_act.add_argument("--json", required=True)
    ma_ver = sub.add_parser("miniapp-verify-init")
    ma_ver.add_argument("--init-data", required=True)
    ma_ver.add_argument("--max-age", type=int, default=300)
    ma_ver.add_argument("--token-env", default="TG_MINIAPP_BOT_TOKEN")
    return parser


def dispatch_cli(gateway: TelegramGateway, args: argparse.Namespace) -> ApiResponse:
    """Execute a parsed CLI subcommand through the gateway."""
    cmd = str(args.cmd)

    # Record verified Muse-side activity ONLY for real worker actions (never probes/status reads).
    if cmd in (
        "send",
        "edit",
        "phase",
        "react",
        "photo",
        "video",
        "animation",
        "document",
        "album",
        "code",
        "poll",
        "approve",
        "download",
        "typing",
        "ephemeral-send",
        "ephemeral-edit",
        "transcript",
    ):
        gateway.store.record_muse_activity(source=f"cli:{cmd}")

    if cmd == "muse-ping":
        rec = gateway.store.record_muse_activity(source=str(args.source or "worker"))
        return {"ok": True, "presence": rec}

    if cmd == "send":
        preview: dict[str, Any] | None = None
        if args.no_preview:
            preview = {"is_disabled": True}
        elif args.preview_url or args.preview_small or args.preview_large or args.preview_above:
            raw_preview = {
                "url": args.preview_url,
                "prefer_small_media": args.preview_small,
                "prefer_large_media": args.preview_large,
                "show_above_text": args.preview_above,
            }
            preview = {k: v for k, v in raw_preview.items() if v}
        buttons = json.loads(args.buttons) if args.buttons else None
        return gateway.send_text(
            args.chat,
            _read_text_arg(args.text),
            reply_to=args.reply_to,
            quote=args.quote,
            buttons=buttons,
            silent=args.silent,
            preview=preview,
            effect=args.effect,
            thread=args.thread,
            task=args.task,
            no_thinking=args.no_thinking,
            no_timer=args.no_timer,
            keep_typing=args.keep_typing,
            no_log=args.no_log,
            long_mode=args.long,
            title=args.title,
            file_name=args.file_name,
            summary=args.summary,
            actions=args.actions,
            suggest=args.suggest,
            rich=args.rich,
            idempotency_key=getattr(args, "idempotency_key", None),
            failed=getattr(args, "failed", False),
            fail_reason=getattr(args, "fail_reason", None),
        )

    if cmd == "edit":
        buttons = json.loads(args.buttons) if args.buttons is not None else None
        return gateway.edit_text(
            _read_text_arg(args.text),
            chat_id=args.chat,
            message_id=args.message_id,
            inline_message_id=args.inline_message_id,
            buttons=buttons,
            no_log=args.no_log,
            task=args.task,
            rich=args.rich,
        )

    if cmd == "phase":
        waiting_appr = bool(getattr(args, "waiting_approval", False))
        if not args.text and not getattr(args, "tool", None) and not waiting_appr:
            return {
                "ok": False,
                "description": "phase requires --text, --tool, or --waiting-approval",
            }
        sg = SecretGuard()
        if (
            sg.contains_secret(args.text)
            or sg.contains_secret(getattr(args, "site", None))
            or sg.contains_secret(getattr(args, "reason", None))
        ):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        gateway.thinking.update_phase(
            args.chat,
            args.task,
            args.text,
            progress=args.progress,
            tool=getattr(args, "tool", None),
            waiting_approval=waiting_appr,
            approval_site=getattr(args, "site", None),
            approval_reason=getattr(args, "reason", None),
            approval_ttl=getattr(args, "ttl", None),
        )
        return {"ok": True}

    if cmd == "react":
        return gateway.transport.call(
            "setMessageReaction",
            {
                "chat_id": args.chat,
                "message_id": int(args.message_id),
                "reaction": [{"type": "emoji", "emoji": args.emoji}],
            },
        )

    if cmd in ("photo", "video", "animation", "document"):
        try:
            safe_path = validate_cli_path(
                args.path,
                gateway.config,
                for_write=False,
                allow_outside_workspace=bool(getattr(args, "allow_outside_workspace", False)),
            )
        except SecurityError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": str(exc),
            }
        res = gateway.send_media(
            args.chat,
            cmd,
            safe_path,
            caption=args.caption,
            reply_to=args.reply_to,
            thread=args.thread,
            spoiler=args.spoiler,
            above=args.above,
            task=args.task,
        )
        if args.with_original and res.get("ok") and cmd != "document":
            gateway.send_media(
                args.chat,
                "document",
                safe_path,
                reply_to=args.reply_to,
                thread=args.thread,
                no_thinking=True,
            )
        return res

    if cmd == "album":
        safe_paths: list[Path] = []
        allow_out = bool(getattr(args, "allow_outside_workspace", False))
        for raw_p in args.paths:
            try:
                safe_paths.append(
                    validate_cli_path(
                        raw_p,
                        gateway.config,
                        for_write=False,
                        allow_outside_workspace=allow_out,
                    )
                )
            except SecurityError as exc:
                return {
                    "ok": False,
                    "error_class": ErrorClass.FORBIDDEN.value,
                    "description": str(exc),
                }
        return gateway.send_album(
            args.chat,
            safe_paths,
            caption=args.caption,
            reply_to=args.reply_to,
            thread=args.thread,
        )

    if cmd in ("voice", "audio", "video-note"):
        try:
            safe_path = validate_cli_path(
                args.path,
                gateway.config,
                for_write=False,
                allow_outside_workspace=bool(getattr(args, "allow_outside_workspace", False)),
            )
        except SecurityError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": str(exc),
            }
        if cmd == "voice":
            return gateway.send_voice(
                args.chat,
                safe_path,
                caption=args.caption,
                duration=args.duration,
                reply_to=args.reply_to,
                thread=args.thread,
                task=args.task,
            )
        if cmd == "audio":
            return gateway.send_audio(
                args.chat,
                safe_path,
                caption=args.caption,
                duration=args.duration,
                performer=args.performer,
                title=args.title,
                reply_to=args.reply_to,
                thread=args.thread,
                task=args.task,
            )
        return gateway.send_video_note(
            args.chat,
            safe_path,
            duration=args.duration,
            length=args.length,
            reply_to=args.reply_to,
            thread=args.thread,
            task=args.task,
        )

    if cmd == "sticker":
        safe_sticker_path: Path | None = None
        if args.path is not None and str(args.path).strip() != "":
            try:
                safe_sticker_path = validate_cli_path(
                    args.path,
                    gateway.config,
                    for_write=False,
                    allow_outside_workspace=bool(getattr(args, "allow_outside_workspace", False)),
                )
            except SecurityError as exc:
                return {
                    "ok": False,
                    "error_class": ErrorClass.FORBIDDEN.value,
                    "description": str(exc),
                }
        return gateway.send_sticker(
            args.chat,
            path=safe_sticker_path,
            file_id=args.file_id,
            emoji=args.emoji,
            reply_to=args.reply_to,
            thread=args.thread,
            task=args.task,
        )

    if cmd == "location":
        return gateway.send_location(
            args.chat,
            args.lat,
            args.lon,
            horizontal_accuracy=args.accuracy,
            live_period=args.live_period,
            heading=args.heading,
            proximity_alert_radius=args.proximity_radius,
            reply_to=args.reply_to,
            thread=args.thread,
            task=args.task,
        )

    if cmd == "voice-mode":
        target_chat = str(args.chat).strip()
        if not gateway.store.is_chat_allowed(target_chat):
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "chat is not allowed",
            }
        settings = gateway.store.get_settings()
        locked = is_voice_locked(settings)
        if args.mode is None:
            raw_chats = settings.get("voice_reply_chats")
            is_owner_chat = target_chat == str(gateway.config.owner_id)
            if is_owner_chat:
                stored_mode: str | None = str(settings.get("voice_reply_mode") or "off")
            elif isinstance(raw_chats, dict) and target_chat in raw_chats:
                stored_mode = str(raw_chats[target_chat])
            else:
                stored_mode = None
            return {
                "ok": True,
                "chat_id": target_chat,
                "voice_lock": locked,
                "effective_mode": resolve_voice_reply_mode(
                    settings, target_chat, owner_id=gateway.config.owner_id
                ),
                "stored_mode": stored_mode,
            }
        if args.mode in ("auto", "always") and locked:
            return {
                "ok": False,
                "voice_locked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "voice replies cannot be enabled while voice_lock is enabled",
            }
        updated = gateway.store.set_voice_reply_mode(
            None if args.mode == "clear" else args.mode,
            chat_id=target_chat,
        )
        return {
            "ok": True,
            "chat_id": target_chat,
            "voice_lock": is_voice_locked(updated),
            "effective_mode": resolve_voice_reply_mode(
                updated, target_chat, owner_id=gateway.config.owner_id
            ),
            "mode": args.mode,
        }

    if cmd == "code":
        try:
            fpath = validate_cli_path(
                args.path,
                gateway.config,
                for_write=False,
                allow_outside_workspace=bool(getattr(args, "allow_outside_workspace", False)),
            )
        except SecurityError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": str(exc),
            }
        try:
            code = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "description": f"cannot read file: {exc}"}
        sg = SecretGuard()
        if (
            sg.contains_secret(code)
            or sg.contains_secret(args.title)
            or sg.contains_secret(fpath.name)
        ):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        lang = sanitize_code_lang(args.lang or fpath.suffix.lstrip("."))
        if len(code) <= gateway.config.limits.code_inline_limit:
            heading = html.escape(args.title or fpath.name)
            escaped_code = html.escape(code)
            rendered = (
                f'<b>{heading}</b>\n<pre><code class="language-{lang}">{escaped_code}</code></pre>'
            )
            res = gateway.send_text(
                args.chat,
                rendered,
                reply_to=args.reply_to,
                thread=args.thread,
            )
        else:
            ui_lang = gateway.language.resolve()
            res = gateway.send_media(
                args.chat,
                "document",
                fpath,
                caption=f"<b>{html.escape(args.title or t('code.default_title', ui_lang))}</b>",
                reply_to=args.reply_to,
                thread=args.thread,
            )
        if bool(getattr(args, "pin", False)) and res.get("ok"):
            if str(args.chat) == str(gateway.config.owner_id):
                result_obj = res.get("result")
                mid = result_obj.get("message_id") if isinstance(result_obj, dict) else None
                if isinstance(mid, int) and not isinstance(mid, bool):
                    pin_res = gateway.transport.call(
                        "pinChatMessage",
                        {"chat_id": args.chat, "message_id": mid, "disable_notification": True},
                        no_log=True,
                    )
                    res["pinned"] = bool(pin_res.get("ok"))
                    if not pin_res.get("ok"):
                        res["pin_error"] = str(pin_res.get("description") or "pin failed")
                else:
                    res["pinned"] = False
            else:
                res["pinned"] = False
        return res

    if cmd == "search-result":
        sg = SecretGuard()
        body_text = _read_text_arg(args.text)
        if sg.contains_secret(body_text):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        parsed_sources: list[tuple[str, str]] = []
        for raw_src in args.source or []:
            if sg.contains_secret(raw_src):
                return {
                    "ok": False,
                    "secret_blocked": True,
                    "error_class": ErrorClass.FORBIDDEN.value,
                    "description": "outbound content blocked by secret policy",
                }
            spec = parse_source_spec(str(raw_src))
            if spec is None:
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": f"invalid https source url: {raw_src}",
                }
            parsed_sources.append(spec)
        ui_lang = gateway.language.resolve()
        rendered, url_rows = render_search_source_cards(body_text, parsed_sources, ui_lang)
        res = gateway.send_text(
            args.chat,
            rendered,
            buttons=url_rows or None,
            reply_to=args.reply_to,
            thread=args.thread,
        )
        return res

    if cmd == "poll":
        sg = SecretGuard()
        if (
            sg.contains_secret(args.question)
            or sg.contains_secret_in_value(args.option)
            or sg.contains_secret(args.explanation)
        ):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        payload: dict[str, Any] = {
            "chat_id": args.chat,
            "question": args.question,
            "options": [{"text": opt} for opt in args.option],
            "is_anonymous": False,
            "allows_multiple_answers": args.multiple,
        }
        if args.quiz is not None:
            payload["type"] = "quiz"
            payload["correct_option_id"] = args.quiz
            payload["explanation"] = args.explanation or ""
        return gateway.transport.call("sendPoll", payload)

    if cmd == "approve":
        if str(args.chat) != str(gateway.config.owner_id):
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "approval cards are only allowed in the private owner chat",
            }
        target = (getattr(args, "target", None) or args.title).strip()
        amount = getattr(args, "amount", None)
        task_id = getattr(args, "task", None)
        eff_task = task_id if task_id is not None else args.reply_to
        sg = SecretGuard()
        if (
            sg.contains_secret(args.title)
            or sg.contains_secret(args.details)
            or sg.contains_secret(args.plan)
            or sg.contains_secret(target)
            or sg.contains_secret(args.category)
        ):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        if gateway.approvals.is_granted(
            args.category,
            target=target,
            amount=amount,
            chat_id=args.chat,
            task_id=eff_task,
            risk=args.risk,
        ):
            return {"ok": True, "auto": True}
        now = time.time()
        appr_rec = gateway.approvals.create(
            chat_id=args.chat,
            reply_to=args.reply_to,
            task_id=eff_task,
            title=args.title,
            details=args.details,
            plan=args.plan,
            category=args.category,
            target=target,
            amount=amount,
            risk=args.risk,
            ttl=args.ttl,
            now=now,
        )
        aid = appr_rec["id"]
        ui_lang = gateway.language.resolve()
        risk_label = (
            t(f"approval.risk.{args.risk}", ui_lang)
            if args.risk in ("low", "medium", "high")
            else str(args.risk)
        )
        zone, _tz_name, _ = resolve_owner_timezone(
            gateway.store.get_settings(), gateway.config.timezone
        )
        expires_hhmm = bidi_ltr(format_local_time(float(appr_rec["expires"]), zone, "%H:%M"))
        until_hhmm = bidi_ltr(
            format_local_time(now + gateway.config.timing.session_grant_ttl_s, zone, "%H:%M")
        )
        scope_safe = html.escape(str(appr_rec.get("scope_label") or args.category))
        allow_session = bool(appr_rec.get("allow_session", False))
        session_note = (
            t("approval.session_scope", ui_lang, scope=bidi_ltr(scope_safe), until=until_hhmm)
            if allow_session
            else t("approval.high_risk_note", ui_lang)
        )
        body = t(
            "approval.card_scoped",
            ui_lang,
            title=html.escape(args.title),
            details=html.escape(args.details),
            scope=bidi_ltr(scope_safe),
            session_note=session_note,
            risk=html.escape(risk_label),
            expires=expires_hhmm,
        )
        appr_settings = gateway.store.get_settings()
        notify_appr = bool(appr_settings.get("notify_approvals", True))
        short_scope = " ".join(str(appr_rec.get("scope_label") or args.category).split())
        if len(short_scope) > 22:
            short_scope = short_scope[:21].rstrip() + "…"
        buttons = (
            [
                [
                    {"text": t("approval.btn.once", ui_lang), "data": f"appr:once:{aid}"},
                    {
                        "text": t("approval.btn.session_scoped", ui_lang, scope=short_scope),
                        "data": f"appr:session:{aid}",
                    },
                ],
                [{"text": t("approval.btn.deny", ui_lang), "data": f"appr:deny:{aid}"}],
            ]
            if allow_session
            else [
                [
                    {"text": t("approval.btn.once", ui_lang), "data": f"appr:once:{aid}"},
                    {"text": t("approval.btn.deny", ui_lang), "data": f"appr:deny:{aid}"},
                ]
            ]
        )
        res = gateway.send_text(
            args.chat,
            body,
            reply_to=args.reply_to,
            no_thinking=True,
            silent=not notify_appr,
            force_ring=notify_appr,
            buttons=buttons,
        )
        result = res.get("result")
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            gateway.approvals.set_card_message_id(aid, int(result["message_id"]))
        gateway.thinking.refresh_task_status(args.chat, args.reply_to)
        return res

    if cmd == "check-grant":
        return {
            "ok": True,
            "granted": gateway.approvals.is_granted(
                args.category,
                target=getattr(args, "target", ""),
                amount=getattr(args, "amount", None),
                chat_id=getattr(args, "chat", None),
                task_id=getattr(args, "task", None),
                risk=getattr(args, "risk", "medium"),
            ),
        }

    if cmd == "secure-link":
        if str(args.chat) != str(gateway.config.owner_id):
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "secure links are only allowed in the private owner chat",
            }
        sg = SecretGuard()
        if sg.contains_secret(args.service) or sg.contains_secret(args.url):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        try:
            safe_url = validate_https_url(args.url)
        except SecurityError as exc:
            return {"ok": False, "description": str(exc)}
        ui_lang = gateway.language.resolve()
        return gateway.send_text(
            args.chat,
            t("secure_link.body", ui_lang, service=html.escape(args.service)),
            no_thinking=True,
            buttons=[
                [{"text": t("secure_link.btn.open", ui_lang), "url": safe_url}],
                [
                    {
                        "text": t("secure_link.btn.done", ui_lang),
                        "data": f"cred_done:{args.provider}",
                    }
                ],
            ],
        )

    if cmd == "check-cancel":
        return {
            "ok": True,
            "cancelled": gateway.store.is_cancelled(args.chat, args.message_id),
        }

    if cmd == "history":
        rows = gateway.store.read_jsonl(gateway.store.paths.history)
        if args.thread is not None:
            rows = [r for r in rows if str(r.get("thread")) == str(args.thread)]
        limit = max(1, int(args.last))
        return {"ok": True, "history": rows[-limit:]}

    if cmd == "topic-create":
        return gateway.transport.call(
            "createForumTopic", {"chat_id": gateway.config.owner_id, "name": args.name}
        )

    if cmd == "topic-rename":
        return gateway.transport.call(
            "editForumTopic",
            {
                "chat_id": gateway.config.owner_id,
                "message_thread_id": int(args.thread),
                "name": args.name,
            },
        )

    if cmd == "topics":
        return {
            "ok": True,
            "topics": gateway.store.list_topics(chat_id=gateway.config.owner_id),
        }

    if cmd in ("topic-close", "topic-reopen"):
        raw_tid = str(args.thread).strip()
        if not raw_tid.isdigit() or int(raw_tid) <= 0:
            return {"ok": False, "description": "invalid --thread"}
        tid = int(raw_tid)
        is_close = cmd == "topic-close"
        method = "closeForumTopic" if is_close else "reopenForumTopic"
        res = gateway.transport.call(
            method,
            {"chat_id": gateway.config.owner_id, "message_thread_id": tid},
        )
        desc_low = str(res.get("description") or "").lower()
        if res.get("ok") or "topic_not_modified" in desc_low:
            gateway.store.record_topic(
                tid,
                gateway.config.owner_id,
                source="cli",
                status="closed" if is_close else "open",
            )
        return res

    if cmd in ("topic-context", "topic-summary", "topic-info", "topic-close-summary"):
        raw_tid = str(args.thread).strip()
        if not raw_tid.isdigit() or int(raw_tid) <= 0:
            return {"ok": False, "description": "invalid --thread"}
        tid = int(raw_tid)
        ui_lang = gateway.language.resolve()
        if cmd == "topic-info":
            return {
                "ok": True,
                "thread_id": tid,
                "name": gateway.topic_projects.topic_name(gateway.config.owner_id, tid),
                "project": gateway.topic_projects.get_project(gateway.config.owner_id, tid),
                "stats": gateway.topic_projects.topic_history_stats(tid),
            }
        if cmd == "topic-context":
            return gateway.topic_projects.set_context(
                gateway.config.owner_id,
                tid,
                None if args.clear else str(args.text or ""),
                lang=ui_lang,
                pin=not bool(args.no_pin),
            )
        if cmd == "topic-summary":
            return gateway.topic_projects.set_summary(
                gateway.config.owner_id,
                tid,
                None if args.clear else str(args.text or ""),
                lang=ui_lang,
                pin=not bool(args.no_pin),
            )
        return gateway.topic_projects.close_with_summary(
            gateway.config.owner_id,
            tid,
            lang=ui_lang,
            custom_summary=str(args.summary or ""),
            post_handoff=not bool(args.no_handoff),
        )

    if cmd == "muse-status":
        return {"ok": True, **gateway.muse_continuity.status_snapshot()}

    if cmd == "muse-sync":
        try:
            safe_sync_path = validate_cli_path(
                args.file,
                gateway.config,
                allow_outside_workspace=bool(args.allow_outside_workspace),
            )
        except SecurityError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": str(exc),
            }
        try:
            raw_json = json.loads(safe_sync_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return {"ok": False, "description": f"cannot read sync file: {exc}"}
        if not isinstance(raw_json, dict):
            return {"ok": False, "description": "sync file must contain a JSON object"}
        return gateway.muse_continuity.sync_snapshot(raw_json)

    if cmd == "muse-upsert":
        return gateway.muse_continuity.upsert_item(
            str(args.kind),
            str(args.id),
            str(args.title),
            summary=str(args.summary or ""),
            status=str(args.status or ""),
            space=str(args.space or ""),
            path=str(args.path or ""),
            file_id=str(args.file_id or ""),
            url=str(args.url or ""),
            item_kind=str(args.item_kind or ""),
            progress=str(args.progress or ""),
            due=str(args.due or ""),
        )

    if cmd == "muse-link-thread":
        raw_tid = str(args.thread).strip()
        if not raw_tid.isdigit() or int(raw_tid) <= 0:
            return {"ok": False, "description": "invalid --thread"}
        return gateway.muse_continuity.link_thread(
            int(raw_tid),
            str(args.url or ""),
            space=str(args.space or ""),
            label=str(args.label or ""),
        )

    if cmd == "file-provenance":
        tid_opt: int | None = None
        if args.thread is not None:
            raw_tid = str(args.thread).strip()
            if not raw_tid.isdigit() or int(raw_tid) <= 0:
                return {"ok": False, "description": "invalid --thread"}
            tid_opt = int(raw_tid)
        return gateway.muse_continuity.record_file_provenance(
            str(args.file_id or ""),
            source=str(args.source or "cli"),
            workspace_path=str(args.workspace_path or ""),
            thread_id=tid_opt,
            space=str(args.space or ""),
            app_url=str(args.url or ""),
            name=str(args.name or ""),
        )

    if cmd == "remind":
        if SecretGuard().contains_secret(args.text):
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        _, tz_name, _ = resolve_owner_timezone(
            gateway.store.get_settings(), gateway.config.timezone
        )
        parsed = parse_when_with_recurrence(args.when, tz=tz_name)
        if parsed.ts is None:
            return {"ok": False, "description": "could not parse --when"}
        reply_id = int(args.reply_to) if args.reply_to and str(args.reply_to).isdigit() else None
        rem_rec = gateway.reminders.add(
            parsed.ts,
            args.text,
            reply_id,
            created_tz=tz_name,
            recurrence=parsed.recurrence,
            recur_hour=parsed.hour,
            recur_minute=parsed.minute,
            recur_weekday=parsed.weekday,
        )
        out_rem: ApiResponse = {"ok": True, "id": rem_rec["id"], "at": parsed.ts}
        if parsed.recurrence:
            out_rem["recurrence"] = parsed.recurrence
        return out_rem

    if cmd == "reminders":
        return {"ok": True, "reminders": gateway.store.read_dict(gateway.store.paths.reminders)}

    if cmd == "bg-notify":
        return gateway.send_bg_task_notification(
            args.chat,
            args.title,
            status=args.status,
            summary=args.summary,
            duration_s=args.duration,
            task_id=args.task_id,
            thread=args.thread,
            force_ring=bool(args.force_ring),
        )

    if cmd == "digest-add":
        return gateway.digest.add_brief_item(
            args.kind,
            args.title,
            date_str=args.date,
            detail=args.detail,
        )

    if cmd == "digest-clear":
        removed = gateway.digest.clear_brief_items(date_str=None if args.all else args.date)
        return {"ok": True, "removed": removed}

    if cmd == "digest-status":
        return {"ok": True, **gateway.digest.status_snapshot()}

    if cmd == "settings":
        return {
            "ok": True,
            "settings": gateway.store.get_settings(),
            "detected_language": gateway.language.detected(),
            "resolved_language": gateway.language.resolve(),
        }

    if cmd == "set-timezone":
        validate_timezone(args.timezone)
        updated = gateway.store.update_settings({"timezone": args.timezone.strip()})
        return {"ok": True, "timezone": updated["timezone"]}

    if cmd == "set-profile":
        return gateway.set_profile(verify=True)

    if cmd == "get-commands":
        return gateway.get_commands(language_code=args.lang)

    if cmd == "thinking-status":
        return {"ok": True, "thinking": gateway.store.read_dict(gateway.store.paths.thinking)}

    if cmd == "typing":
        return gateway.transport.call(
            "sendChatAction", {"chat_id": args.chat, "action": args.action}
        )

    if cmd == "download":
        try:
            safe_out = validate_cli_path(
                args.out,
                gateway.config,
                for_write=True,
                allow_outside_workspace=bool(getattr(args, "allow_outside_workspace", False)),
                overwrite=bool(getattr(args, "overwrite", False)),
            )
        except SecurityError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": str(exc),
            }
        return gateway.transport.download_file(args.file_id, safe_out)

    if cmd == "get-me":
        res = gateway.transport.call("getMe", {})
        if res.get("ok"):
            with suppress(ValidationError):
                res = {**res, "bot_full_info": BotFullInfo.from_get_me(res).to_dict()}
        return res

    if cmd == "delete-webhook":
        return gateway.transport.call("deleteWebhook", {"drop_pending_updates": False})

    if cmd == "get-updates":
        return {
            "ok": False,
            "description": "FORBIDDEN while listener runs (single getUpdates consumer)",
        }

    if cmd == "ephemeral-send":
        buttons = json.loads(args.buttons) if args.buttons else None
        text = _read_text_arg(args.text)
        if args.callback_query_id:
            return gateway.ephemeral.send_callback_ephemeral(
                args.chat,
                args.callback_query_id,
                text,
                replace_callback_query_message=args.replace_callback,
                buttons=buttons,
            )
        return gateway.ephemeral.send_group_ephemeral(args.chat, text, buttons=buttons)

    if cmd == "ephemeral-edit":
        buttons = json.loads(args.buttons) if args.buttons is not None else None
        return gateway.ephemeral.edit_ephemeral(
            args.chat,
            args.ephemeral_message_id,
            _read_text_arg(args.text),
            buttons=buttons,
        )

    if cmd == "ephemeral-delete":
        return gateway.ephemeral.delete_ephemeral(args.chat, args.ephemeral_message_id)

    if cmd == "bot-settings":
        desired: dict[str, Any] = {}
        if args.inline is not None:
            desired["supports_inline_queries"] = args.inline == "true"
        if args.inline_placeholder is not None:
            desired["inline_query_placeholder"] = args.inline_placeholder
        if args.join_groups is not None:
            desired["can_join_groups"] = args.join_groups == "true"
        if args.group_privacy is not None:
            desired["can_read_all_group_messages"] = args.group_privacy == "off"
        if args.topics is not None:
            desired["has_topics_enabled"] = args.topics == "true"
        if args.topic_sidebar is not None:
            desired["has_topic_sidebar"] = args.topic_sidebar == "true"
        if args.user_topics is not None:
            desired["allows_users_to_create_topics"] = args.user_topics == "true"
        return sync_bot_settings(gateway.transport, desired, apply=bool(args.apply))

    if cmd == "probe-105":
        return run_probe_105(
            gateway.config,
            gateway.transport,
            keep_messages=bool(args.keep),
            store=gateway.store,
        )

    if cmd == "export-diag":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        out_path = export_redacted_diag_bundle(
            gateway.config,
            gateway.store,
            gateway.metrics,
            hb,
        )
        bundle = build_redacted_diag_bundle(
            gateway.config,
            gateway.store,
            gateway.metrics,
            hb,
        )
        return {"ok": True, "path": str(out_path), "bundle": bundle}

    if cmd == "heartbeat-probe":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        return dict(
            hb.run_probe(
                check_only=bool(getattr(args, "check_only", False)),
                drain=bool(getattr(args, "drain", False)),
            )
        )

    if cmd == "heartbeat-status":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        return {"ok": True, "heartbeat": hb.status_snapshot()}

    if cmd == "probe-provisioned":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        state = hb.record_probe_provisioned(str(args.probe_id), str(args.schedule))
        return {
            "ok": True,
            "probe_provisioning_state": state.get("probe_provisioning_state"),
            "probe_id": state.get("probe_id"),
            "probe_schedule": state.get("probe_schedule"),
            "probe_last_verified_ts": state.get("probe_last_verified_ts"),
        }

    if cmd == "probe-removed":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        state = hb.record_probe_removed(str(getattr(args, "probe_id", "") or ""))
        return {
            "ok": True,
            "probe_provisioning_state": state.get("probe_provisioning_state"),
            "probe_id": state.get("probe_id"),
        }

    if cmd == "probe-status":
        hb = HeartbeatService(
            gateway.config,
            gateway.store,
            reminders=gateway.reminders,
            approvals=gateway.approvals,
            metrics=gateway.metrics,
        )
        snap = hb.status_snapshot()
        return {
            "ok": True,
            "heartbeat_enabled": bool(snap["enabled"]),
            "probe_schedule_state": snap["probe_schedule_state"],
            "probe_cron_alive": bool(snap["probe_cron_alive"]),
            "last_probe_cron_ts": snap["last_probe_cron_ts"],
            "last_probe_ts": snap["last_probe_ts"],
            "probe_skip_reason": snap["probe_skip_reason"],
            "probes_today": snap["probes_today"],
            "max_probes_per_day": snap["max_probes_per_day"],
            "probe_provisioning_state": snap["probe_provisioning_state"],
            "probe_id": snap["probe_id"],
            "probe_schedule": snap["probe_schedule"],
            "probe_last_verified_ts": snap["probe_last_verified_ts"],
            "pending_probe_action": snap["pending_probe_action"],
        }

    if cmd == "dead-letter-list":
        entries = gateway.store.list_dead_letters(
            include_replayed=bool(getattr(args, "include_replayed", False))
        )
        return {"ok": True, "count": len(entries), "items": entries}

    if cmd == "dead-letter-replay":
        from telegram_bridge.entrypoints.daemon import ListenerDaemon

        daemon = ListenerDaemon(
            gateway.config,
            store=gateway.store,
            transport=gateway.transport,
        )
        return daemon.replay_dead_letter(int(args.update_id))

    if cmd == "transcript":
        return gateway.send_transcript_echo(
            args.chat,
            _read_text_arg(args.text),
            reply_to=args.reply_to,
            thread=args.thread,
            duration=args.duration,
            ring=bool(args.ring),
        )

    if cmd == "drain-inbox":
        return _run_drain_inbox(
            gateway.store,
            non_blocking=bool(getattr(args, "non_blocking", False)),
            lock_already_held=bool(getattr(args, "drain_lock_held", False)),
            touch_muse_heartbeat=bool(getattr(args, "touch_muse_heartbeat", False)),
        )

    if cmd in ("schedule-add", "schedule-list", "schedule-cancel", "schedule-snooze"):
        from telegram_bridge.domain.scheduler import ScheduleService

        sched = ScheduleService(gateway.config, gateway.store)
        if cmd == "schedule-list":
            return {"ok": True, "schedules": sched.list_active()}
        if cmd == "schedule-cancel":
            jid = sched.resolve_ref(str(args.id))
            ok = bool(jid is not None and sched.cancel(jid))
            return {"ok": ok, "cancelled": ok, "id": jid or str(args.id)}
        if cmd == "schedule-snooze":
            jid = sched.resolve_ref(str(args.id))
            snz_job = sched.snooze(jid, str(args.preset)) if jid is not None else None
            return {"ok": snz_job is not None, "schedule": dict(snz_job) if snz_job else None}
        settings = gateway.store.get_settings()
        _zone, tz_name, tz_err = resolve_owner_timezone(settings, gateway.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            return {"ok": False, "description": tz_err}
        raw_when = str(args.when).strip()
        parsed = parse_when_with_recurrence(f"{raw_when} {args.prompt}", tz=tz_name)
        if parsed.ts is None:
            return {"ok": False, "description": f"could not parse schedule time: {raw_when}"}
        created, err = sched.add(
            parsed.ts,
            str(args.prompt),
            created_tz=tz_name,
            recurrence=parsed.recurrence,
            recur_hour=parsed.hour,
            recur_minute=parsed.minute,
            recur_weekday=parsed.weekday,
            thread_id=args.thread,
        )
        if created is None:
            return {"ok": False, "description": err or "failed to create schedule"}
        return {"ok": True, "schedule": dict(created)}

    if cmd == "semantic-search":
        from telegram_bridge.domain.semantic_search import LocalSemanticIndex

        sem_idx = LocalSemanticIndex(gateway.store)
        if bool(args.rebuild):
            idx = sem_idx.rebuild(force=True)
            if not str(args.query).strip():
                return {"ok": True, "rebuilt": True, "doc_count": int(idx.get("doc_count") or 0)}
        hits = sem_idx.search(
            str(args.query),
            scope=str(args.scope),
            limit=max(1, min(50, int(args.limit))),
        )
        return {
            "ok": True,
            "scope": str(args.scope),
            "hits": [
                {
                    "source": h.source,
                    "ref_id": h.ref_id,
                    "score": h.score,
                    "ts": h.ts,
                    "text": h.text,
                    "meta": h.meta,
                }
                for h in hits
            ],
        }

    if cmd in ("miniapp-state", "miniapp-export", "miniapp-action", "miniapp-verify-init"):
        from telegram_bridge.domain.miniapp import MiniAppService, verify_telegram_init_data
        from telegram_bridge.domain.scheduler import ScheduleService
        from telegram_bridge.state.locking import set_private_mode

        sched = ScheduleService(gateway.config, gateway.store)
        ma = MiniAppService(
            gateway.config,
            gateway.store,
            gateway.transport,
            reminders=gateway.reminders,
            scheduler=sched,
        )
        if cmd == "miniapp-state":
            return {"ok": True, "snapshot": ma.build_panel_snapshot(gateway.language.resolve())}
        if cmd == "miniapp-export":
            safe_out = validate_cli_path(args.out, gateway.config, for_write=True)
            html_doc = ma.render_miniapp_html(str(args.lang))
            gateway.store.atomic_write_text(safe_out, html_doc)
            set_private_mode(safe_out, 0o600)
            return {"ok": True, "path": str(safe_out), "bytes": len(html_doc.encode("utf-8"))}
        if cmd == "miniapp-action":
            parsed_payload = json.loads(str(args.json))
            if not isinstance(parsed_payload, dict):
                return {"ok": False, "description": "action JSON must be an object"}
            return ma.apply_action(parsed_payload)
        import os

        token_env = str(getattr(args, "token_env", "TG_MINIAPP_BOT_TOKEN") or "").strip()
        token = os.environ.get(token_env, "").strip() if token_env else ""
        if not token:
            return {
                "ok": False,
                "description": (
                    f"env var {token_env or 'TG_MINIAPP_BOT_TOKEN'} is not set "
                    "(Muse's egress surrogate cannot compute Telegram WebAppData HMAC locally; "
                    "supply the bot token via env var on the hosted Mini App backend)"
                ),
            }
        verified = verify_telegram_init_data(
            str(args.init_data),
            token,
            gateway.config.owner_id,
            max_age_s=max(10, int(args.max_age)),
        )
        return {"ok": True, "verified": verified}

    return {"ok": False, "description": "unknown command"}


def _run_drain_inbox(
    store: StateStore,
    *,
    non_blocking: bool,
    lock_already_held: bool,
    touch_muse_heartbeat: bool,
) -> ApiResponse:
    """Single shared inbox drain handler recording wake batches before touching heartbeat."""
    from telegram_bridge.domain.presence import PresenceService

    now = time.time()
    pres_before = PresenceService(store.config, store).snapshot(now)
    status, msgs = store.drain_inbox_locked(
        non_blocking=non_blocking,
        lock_already_held=lock_already_held,
    )
    wake_batch_count = 0
    if status == "drained" and msgs:
        user_msgs = [
            m for m in msgs if isinstance(m, dict) and m.get("type") not in ("resume", "probe")
        ]
        asleep_count = sum(1 for m in user_msgs if m.get("queued_while_asleep"))
        if touch_muse_heartbeat:
            store.touch_heartbeat(store.paths.muse_heartbeat)
            store.clear_asleep_ack()
        if len(user_msgs) >= 2 and (not pres_before.muse_verified_online or asleep_count >= 1):
            store.record_wake_batch(len(user_msgs), asleep_count=asleep_count, now=now)
            wake_batch_count = len(user_msgs)
    out: ApiResponse = {
        "ok": True,
        "status": status,
        "count": len(msgs),
        "messages": msgs,
    }
    if wake_batch_count:
        out["wake_batch_count"] = wake_batch_count
    return out


def cli_main(
    argv: Sequence[str] | None = None,
    *,
    config: BridgeConfig | None = None,
    transport: TelegramTransport | None = None,
) -> int:
    """Entrypoint for `bin/tg.py` CLI."""
    from telegram_bridge.entrypoints.gateway import TelegramGateway

    cfg = config or BridgeConfig.from_env(cli_mode=True)
    parser = build_arg_parser(cfg.owner_id)
    parsed = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if str(parsed.cmd) == "drain-inbox":
            # Pure local state op invoked by hooks/telegram-inbox.sh in minimal envs
            # (zero Telegram API calls; never requires TG_OWNER_ID/TG_BOT_USERNAME/TG_TIMEZONE).
            store = StateStore(cfg)
            store.validate_state_schemas()
            out = _run_drain_inbox(
                store,
                non_blocking=bool(getattr(parsed, "non_blocking", False)),
                lock_already_held=bool(getattr(parsed, "drain_lock_held", False)),
                touch_muse_heartbeat=bool(getattr(parsed, "touch_muse_heartbeat", False)),
            )
        else:
            cfg.validate_runtime()
            store = StateStore(cfg)
            store.validate_state_schemas()
            client = transport or TelegramClient(cfg, store)
            gateway = TelegramGateway(cfg, store, client)
            out = dispatch_cli(gateway, parsed)
    except (ValidationError, SecurityError, StateError, json.JSONDecodeError, ValueError) as exc:
        out = {"ok": False, "description": str(exc)}
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1
