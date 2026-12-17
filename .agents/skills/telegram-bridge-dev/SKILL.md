---
name: telegram-bridge-dev
description: >-
  Use this skill when developing, refactoring, extending, or testing the
  muse-telegram-bridge codebase — including adding zero-token commands,
  callback namespaces, languages/i18n keys, state files, or bug fixes.
---

# Telegram Bridge Development Runbook

Follow this procedure when modifying `telegram_bridge/`, `bin/`, `hooks/`, or `tests/`.

## 1. Place Code in the Correct Layer

Keep imports strictly inward (no circular imports):

- `config.py` / `errors.py` / `logging_utils.py`: constants, frozen dataclasses, exceptions, secret-scrubbing logger.
- `state/`: `locking.py` (POSIX `flock` + `RLock`, Windows `msvcrt` + `RLock`) and `store.py` (atomic JSON/JSONL I/O, rotation).
- `presentation/`: `i18n.py` (catalogs + `bidi_ltr`/`bidi_rtl`), `html_render.py` (`html_split`, UTF-16 `visible_len`, exports), `keyboards.py` (64-byte UTF-8 callback validation).
- `transport/`: `protocol.py` (`TelegramTransport`, `CredentialProvider`) and `client.py` (unescaped surrogate URL, no-redirect, hard `chat_ok` guard, 429 retry, 50 MB upload / 20 MB download caps).
- `domain/`: `security.py`, `language.py`, `reminders.py`, `approvals.py`, `thinking.py`, `commands.py`, `callbacks.py`, `router.py`.
- `entrypoints/`: `gateway.py` (CLI + `TelegramGateway`) and `daemon.py` (`ListenerDaemon`).
- `bin/tg.py` and `bin/listener.py`: thin backward-compatible facades only.

For state lock ownership, callback namespaces, and Telegram limits, read [architecture-and-locks.md](./references/architecture-and-locks.md).

## 2. Adding a New Zero-Token Command or Callback

1. Add all user-facing strings to **both** `FA_CATALOG` and `EN_CATALOG` in `telegram_bridge/presentation/i18n.py` with identical `{placeholders}`. Wrap embedded LTR tokens inside Persian strings with `bidi_ltr(...)`.
2. Add the command entry to both `COMMANDS_FA` and `COMMANDS_EN` in `telegram_bridge/presentation/i18n.py`.
3. Implement command handling in `telegram_bridge/domain/commands.py` (returning `[]` so no Muse worker is woken) and callback handling in `telegram_bridge/domain/callbacks.py`.
4. Ensure callback payloads stay `<= 64` UTF-8 bytes and guard every parsed parameter against malformed, negative, missing, or stale values (must answer cleanly, never raise).
5. If introducing a new callback prefix that edits its message in place, add it to `_PERSISTENT_PREFIXES` in `callbacks.py`.
6. Update `MUSE_TELEGRAM_BRIDGE_PROMPT.md` Appendix B (and §4.7 if a command was added).

## 3. Adding a New Language

1. Add the locale to `Locale`, `SUPPORTED_LOCALES`, `normalize_locale()`, and `normalize_language_mode()` in `telegram_bridge/presentation/i18n.py`.
2. Add `<LOCALE>_CATALOG` matching every key and `{placeholder}` in `FA_CATALOG`, plus `COMMANDS_<LOCALE>` and `BOT_PROFILE_BY_LOCALE[<locale>]`.
3. Add its picker button in `build_language_buttons()` (`presentation/keyboards.py`) and extend `detect_language()` (`domain/language.py`) if script-distinguishable.
4. Run `pytest tests/test_i18n_language.py` to verify 100% key and placeholder parity.

## 4. State Concurrency & Security Checklist

- Mutate JSON state strictly inside `store.update_dict()` / `store.update_list()` (never read-modify-write outside the lock).
- Key per-message state with `task_key(chat_id, message_id)`.
- Never weaken `OwnerFirewall` or `TelegramClient._check_chat_guard()`.
- Keep `SecretGuard` covering `message.text`, `message.caption`, and `edited_message`.
- Delete or clear leftover thinking bubbles on every terminal delivery path (clean finish).

## 5. Mandatory Verification Sequence

Run every gate before committing:

```bash
ruff check telegram_bridge bin tests
ruff format --check telegram_bridge bin tests
mypy --strict telegram_bridge bin
python3 -m compileall -q telegram_bridge bin tests
bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh
pytest -v
python3 tests/test_listener.py
```

Add a regression test for every bug fixed and add any new command/callback prefix to the stranger zero-call suite in `tests/test_firewall_security.py`.
