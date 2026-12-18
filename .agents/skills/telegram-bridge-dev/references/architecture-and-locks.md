# Architecture, Lock Ownership, and Limits Reference

## Telegram Protocol Limits (`telegram_bridge/config.py`)

| Limit | Value | Enforced In |
| --- | --- | --- |
| Message text | `4096` UTF-16 code units (safe cap `3900`) | `presentation/html_render.py` (`html_split`) |
| Caption | `1024` UTF-16 code units (overflow sent as reply) | `entrypoints/gateway.py` |
| Callback data | `64` UTF-8 bytes (non-empty) | `presentation/keyboards.py` (`build_keyboard`) |
| `copy_text` | `1–256` characters | `presentation/keyboards.py` |
| Quote | `1024` characters | `entrypoints/gateway.py` |
| Album (`sendMediaGroup`) | `10` items max | `transport/client.py`, `entrypoints/gateway.py` |
| Bot upload | `50 MB` max (pre-checked before RAM read) | `transport/client.py` |
| Bot download | `20 MB` max (streaming cap + path validation) | `transport/client.py` |

## State Files & Lock Ownership (`~/hooks/state/telegram/`, `0700`/`0600`)

| File | Lock | Writers |
| --- | --- | --- |
| `inbox.jsonl` | `inbox.lock` | `listener.py` (append), `hooks/telegram-inbox.sh` (move + orphan recovery) |
| `inbox.archive.jsonl` | `inbox.archive.jsonl.lock` | `hooks/telegram-inbox.sh` (append), `listener.py` (rotation + `.old.gz`) |
| `history.jsonl` | `history.jsonl.lock` | `listener.py` (user/markers/reactions), `tg.py` CLI (assistant), `listener.py` (rotation + `.old.gz`) |
| `thinking.json` | `thinking.json.lock` + `bubble_<chat>_<msg>.lock` | `listener.py` (`_thinker`), `tg.py` (`consume`, `phase`) |
| `offset` | `offset.lock` | `listener.py` only |
| `loop.heartbeat`, `listener.heartbeat` | atomic replace | `listener.py`, `bin/ensure-listener.sh` |
| `last_send` | atomic replace | `tg.py` CLI only (never `listener.py`) |
| `pending.json`, `cancel.json`, `approvals.json`, `grants.json`, `reminders.json`, `settings.json`, `language.json`, `saved.json`, `prompts.json`, `modes.json`, `photo_menu.json`, `suggestions.json`, `allowed_chats.json`, `nudged.json`, `heartbeat.json`, `metrics.json`, `processed_updates.json`, `sent_idempotency.json`, `albums_pending.json` | `<file>.lock` | Atomic `StateStore.update_dict` / `update_list` (`_schema_version: 1`) |
| `sent_msgs.jsonl`, `sent_files.jsonl`, `progress.jsonl`, `dropped.log`, `threads.jsonl`, `topics.jsonl` | `<file>.lock` | Locked append + locked rotation |
| `bridge.log` | `RotatingFileHandler` | Structured scrubbed JSON logs (`0600`, bounded rotation) |
| `drain.lock` | `flock -n` | `hooks/telegram-inbox.sh` single-runner mutex |

## Callback-Data Namespaces (Appendix B)

`cmd:<name>` · `panel:<main|status|settings|grants|heartbeat|diag|doctor>` · `hb:<on|off|refresh|reset_routine|reset_routine_confirm>` · `diag:bundle` · `act:<regen|short|long|file|tr|cont>:<src>` · `stop:<key>` · `sug:<id>` · `save:0` · `sv:<id>` / `svd:<id>` · `pr:<idx>` / `prd:<idx>` · `set:<key>` · `lang:<auto|fa|en>` · `mode:cancel` · `file:<i>` · `jump:<mid>` · `undo:<mid|0>` · `img:<desc|ocr|edit|like|no>:<mid>` · `rem:<done|snz|del|close>:<id>` · `appr:<once|session|deny>:<id>` · `cred_done:<slug>` · `cron_cancel:<id>` · `pick:<n>` · `noop`.
