"""Tests for single-source COMMAND_CATALOG, generated /help, startup set_profile, and /doctor."""

from __future__ import annotations

import html
import re
from typing import Any

from telegram_bridge.presentation.html_render import html_split, strip_html, visible_len
from telegram_bridge.presentation.i18n import (
    COMMAND_CATALOG,
    COMMAND_GROUPS,
    COMMANDS_BY_LOCALE,
    EN_CATALOG,
    FA_CATALOG,
    LRI,
    PDI,
    SUPPORTED_LOCALES,
    render_help,
    t,
)
from tests.conftest import BridgeEnv

_CMD_LINE_RE = re.compile(r"^/([a-z0-9_]+)\b")
_CMD_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")


def _owner_msg(env: BridgeEnv, text: str, mid: int = 10) -> dict[str, Any]:
    owner = env.config.owner_id
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": text,
        },
    }


def _extract_help_commands(rendered_html: str) -> list[str]:
    plain = strip_html(rendered_html).replace(LRI, "").replace(PDI, "")
    found: list[str] = []
    for line in plain.splitlines():
        match = _CMD_LINE_RE.match(line.strip())
        if match:
            found.append(match.group(1))
    return found


def test_help_contains_every_registered_command_and_arg_hints(bridge_env: BridgeEnv) -> None:
    """Every command in COMMAND_CATALOG / COMMANDS_BY_LOCALE must appear in /help with hints."""
    for locale in SUPPORTED_LOCALES:
        bridge_env.daemon.language.set_mode(locale)
        rendered = render_help(locale)

        # Also verify live /help router output matches render_help(locale)
        bridge_env.transport.clear()
        assert bridge_env.daemon.router.dispatch(_owner_msg(bridge_env, "/help", mid=1)) == []
        sent = [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"]
        assert sent == [rendered]

        # Must fit comfortably in a single Telegram message
        assert visible_len(rendered) < 4096
        assert len(html_split(rendered)) == 1

        # No stray braces (keeps catalog formatter parsing safe)
        assert "{" not in rendered and "}" not in rendered

        plain = strip_html(rendered).replace(LRI, "").replace(PDI, "")
        help_cmds = set(_extract_help_commands(rendered))
        for meta in COMMAND_CATALOG:
            assert meta.name in help_cmds, f"/{meta.name} missing from {locale} /help"
            desc = meta.description(locale)
            assert html.escape(desc) in rendered, (
                f"description for /{meta.name} missing in {locale} /help"
            )
            args = meta.args_hint(locale)
            if args:
                assert args in plain, f"arg hint {args!r} for /{meta.name} missing in {locale}"
            # Keep /<name> outside <code> so Telegram links slash commands as clickable
            assert f"<code>/{meta.name}" not in rendered
            assert f"<code>{LRI}/{meta.name}" not in rendered

        for name, _ in COMMANDS_BY_LOCALE[locale]:
            assert name in help_cmds, f"/{name} missing from {locale} /help"


def test_menu_commands_and_help_commands_are_identical_sets(bridge_env: BridgeEnv) -> None:
    """Telegram menu commands and rendered /help commands must be identical sets."""
    sets_by_locale: dict[str, set[str]] = {}
    for locale in SUPPORTED_LOCALES:
        menu_cmds = [name for name, _ in COMMANDS_BY_LOCALE[locale]]
        help_cmds = _extract_help_commands(render_help(locale))
        assert len(menu_cmds) == len(set(menu_cmds)), f"duplicate menu cmd in {locale}"
        assert len(help_cmds) == len(set(help_cmds)), f"duplicate help cmd in {locale}"
        assert set(menu_cmds) == set(help_cmds), (
            f"Mismatch in {locale}: "
            f"only_in_menu={sorted(set(menu_cmds) - set(help_cmds))}, "
            f"only_in_help={sorted(set(help_cmds) - set(menu_cmds))}"
        )
        sets_by_locale[locale] = set(menu_cmds)

    assert sets_by_locale["fa"] == sets_by_locale["en"]

    # Align CommandRegistry routes with COMMAND_CATALOG (canonical names + aliases)
    registered = {name.lstrip("/") for name in bridge_env.daemon.commands.registry.names()}
    canonical = {meta.name for meta in COMMAND_CATALOG}
    aliases = {alias for meta in COMMAND_CATALOG for alias in meta.aliases}
    assert canonical.issubset(registered), (
        f"Unregistered canonical commands: {sorted(canonical - registered)}"
    )
    assert registered == canonical | aliases, (
        f"Registry drift: unregistered={sorted((canonical | aliases) - registered)}, "
        f"undocumented={sorted(registered - (canonical | aliases))}"
    )


def test_command_catalog_telegram_menu_limits_and_parity() -> None:
    """Respect Telegram command-menu limits and enforce fa/en parity across catalog."""
    assert len(COMMAND_CATALOG) <= 100
    seen_names: set[str] = set()
    used_groups: set[str] = set()
    for meta in COMMAND_CATALOG:
        assert _CMD_NAME_RE.match(meta.name), f"Invalid Telegram command name: {meta.name!r}"
        assert meta.name not in seen_names, f"Duplicate command: {meta.name!r}"
        seen_names.add(meta.name)
        used_groups.add(meta.group)
        assert 3 <= len(meta.desc_fa) <= 64, f"fa description length out of bounds for {meta.name}"
        assert 3 <= len(meta.desc_en) <= 64, f"en description length out of bounds for {meta.name}"
        assert bool(meta.args_fa) == bool(meta.args_en), (
            f"args hint parity mismatch for {meta.name}: fa={meta.args_fa!r}, en={meta.args_en!r}"
        )

    assert used_groups == set(COMMAND_GROUPS)
    for group in COMMAND_GROUPS:
        for locale in SUPPORTED_LOCALES:
            heading = t(f"help.group.{group}", locale)
            assert heading != f"help.group.{group}" and heading.strip()

    assert FA_CATALOG["help.body"] == render_help("fa")
    assert EN_CATALOG["help.body"] == render_help("en")


def test_daemon_startup_runs_set_profile_and_survives_api_failure(bridge_env: BridgeEnv) -> None:
    """Daemon startup refreshes Telegram commands via set_profile and tolerates API failures."""
    daemon = bridge_env.daemon
    transport = bridge_env.transport

    def _stop_on_poll() -> tuple[float, float | None]:
        daemon.request_stop()
        return 0.0, 0.0

    # Patch poll_once and background threads so run_forever executes full startup cleanly
    daemon.poll_once = lambda **_kw: _stop_on_poll()  # type: ignore[method-assign]
    daemon._health_loop = lambda: None  # type: ignore[method-assign]
    daemon._thinker_loop = lambda: None  # type: ignore[method-assign]

    transport.clear()
    daemon.run_forever()

    set_cmd_calls = [p for m, p in transport.calls if m == "setMyCommands"]
    assert {p.get("language_code") for p in set_cmd_calls} == {"fa", "en", None}
    assert any(m == "setChatMenuButton" for m, _ in transport.calls)
    get_cmd_calls = [p for m, p in transport.calls if m == "getMyCommands"]
    assert get_cmd_calls == []

    expected_n = len(COMMAND_CATALOG)
    assert len(transport.bot_commands["fa"]) == expected_n
    assert len(transport.bot_commands["en"]) == expected_n
    assert len(transport.bot_commands["default"]) == expected_n

    # API failure response returns False without raising (force=True bypasses hash gate)
    transport.queue_response(
        "setMyCommands", {"ok": False, "error_code": 500, "description": "err"}
    )
    assert daemon.sync_profile_on_startup(force=True) is False

    # Exception in gateway.set_profile returns False without raising
    orig_set_profile = daemon.gateway.set_profile

    def _boom(*, verify: bool = False) -> dict[str, Any]:
        _ = verify
        raise RuntimeError("network down")

    daemon.gateway.set_profile = _boom  # type: ignore[method-assign]
    try:
        assert daemon.sync_profile_on_startup(force=True) is False
    finally:
        daemon.gateway.set_profile = orig_set_profile  # type: ignore[method-assign]


def test_doctor_verifies_get_my_commands_per_locale(bridge_env: BridgeEnv) -> None:
    """/doctor reports live getMyCommands counts per locale and fails on drift or errors."""
    expected_n = len(COMMAND_CATALOG)
    transport = bridge_env.transport

    # 1. Unsynced FakeTransport -> check fails with 0/N per locale in both en and fa
    for locale in ("en", "fa"):
        bridge_env.daemon.language.set_mode(locale)
        doc_text = bridge_env.daemon.commands.doctor_text()
        assert "❌" in doc_text
        assert f"fa=0/{expected_n}" in doc_text
        assert f"en=0/{expected_n}" in doc_text
        assert f"default=0/{expected_n}" in doc_text

    # 2. After set_profile() -> check passes with N/N per locale in both en and fa
    bridge_env.gateway.set_profile()
    for locale in ("en", "fa"):
        bridge_env.daemon.language.set_mode(locale)
        checks = bridge_env.daemon.commands.status_cmds.doctor_checks()
        cmd_check = checks[-1]
        assert cmd_check[0] is True
        assert f"fa={expected_n}/{expected_n}" in cmd_check[1]
        assert f"en={expected_n}/{expected_n}" in cmd_check[1]
        assert f"default={expected_n}/{expected_n}" in cmd_check[1]

    # 3. Stale locale (17 commands in en) -> fails and reports en=17/N
    transport.bot_commands["en"] = transport.bot_commands["en"][:17]
    bridge_env.daemon.language.set_mode("en")
    cmd_check_stale = bridge_env.daemon.commands.status_cmds.doctor_checks()[-1]
    assert cmd_check_stale[0] is False
    assert f"en=17/{expected_n}" in cmd_check_stale[1]

    # 4. getMyCommands API error -> fails gracefully with "err" and never raises
    transport.queue_response(
        "getMyCommands", {"ok": False, "error_code": 502, "description": "Bad Gateway"}
    )
    cmd_check_err = bridge_env.daemon.commands.status_cmds.doctor_checks()[-1]
    assert cmd_check_err[0] is False
    assert "fa=err" in cmd_check_err[1]
