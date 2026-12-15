# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```sh
# Install dependencies
uv sync

# Run directly
uv run reminders

# Install the command from this checkout (edits take effect without reinstalling)
uv tool install --editable .

# Run tests
uv run pytest
```

## Architecture

Single-file Python CLI (`reminders.py`) that reads YAML reminder files and fires notifications for overdue entries: `notify-send` desktop notifications by default, or posts to an inbox (see Notifiers). Tests live in `tests/test_reminders.py` and freeze time by monkeypatching the module-level `TODAY`/`NOW` (and `DAY_START` when exercising the day-start behavior).

**Flow:** `main()` loads `$XDG_CONFIG_HOME/reminders/config.yaml` (auto-created on first run, overridable with `--config`), iterates over each path listed there, and for each reminder entry calls `check_reminders()`. `read_reminders()` parses each YAML entry into a Pydantic `Reminder` model — the single source of validation (`extra='forbid'` catches typo'd keys, a `model_validator` enforces exactly one trigger and `last`↔`freq` pairing, field validators check the freq/weekday/yearly formats). `get_trigger_date()` resolves a validated entry's trigger: a one-time `next` date, recurring `last + freq` (via `calc_next_date`), or a fixed schedule (`weekly`/`monthly`/`yearly`). A malformed file is fatal for that file only; an invalid entry is warned about and skipped — never fatal; `report_skipped` sends a file's skipped entries as one `level: error` notice, again when they change (by hash) or after a day. Notification dedup state lives in `$XDG_DATA_HOME/reminders/state.json` and is pruned of stale entries on clean runs. `main()` also reads/validates an optional top-level `day_start` config key (an hour 0–23) into the `DAY_START` global; `_as_datetime()` maps a bare date to that hour instead of midnight, so whole-day reminders hold until the day "really begins" (entries with an explicit time bypass it).

**Notifiers:** `send_notification()` posts to an inbox when `main()` has loaded a top-level `inbox` config block (`load_inbox` → the `INBOX` global; `url`/`token` fall back to `INBOX_URL`/`INBOX_TOKEN`; an `http://` url is upgraded to `https://` with a note on stderr, not `warn()`, so the token never goes in the clear and pruning still runs), else runs `notify-send`. `post_to_inbox` uses stdlib `urllib`; each reminder posts under its occurrence's `key` (`occurrence_key`: `message_key` of the slug plus the due date's digits), with no level, or `LATE_LEVEL` (`late`, in the warning tone, with the `clock-alert` icon) when late; `level: error` posts go to `error_channel` (default: `ops`, shared with other tools) tagged `ERROR_TAGS` (`reminders`). `notice_priority` picks a notice's priority from the reminder's `priority`, then the block's: early notices at most 2, late ones one step up; on the desktop it maps to `notify-send --urgency`. A reminder's `link` goes to `links`; `notice_tags` sends tag groups `state`/`schedule` plus the reminder's own `tags` in the `""` group (the desktop shows only the link). With `feedback` (on by default) each reminder message offers a `done` choice, and `main()` calls `sync_feedback()` before checking: it reads `GET /feedback` from the cursor in `$XDG_DATA_HOME/reminders/feedback.json`, takes the latest answer per message, maps `done` keys back to reminders, and applies `apply_done()` (shared with `reminders done`) only when the key's due digits match the current occurrence; state is saved before the cursor. With `schedule` (on by default), `check_reminder` puts an upcoming occurrence's first notice in a `plan` (`plan_notice`: the envelope a run at its trigger time would post, plus `deliver`), and `main()` then calls `sync_schedule()`, which posts what's new or changed (by hash, at most `SCHEDULE_PER_RUN`, soonest first) and cancels with `DELETE /<channel>?key=` what's no longer planned, except from files that didn't read cleanly (`unsure`); the `SCHEDULED` global mirrors `$XDG_DATA_HOME/reminders/scheduled.json`. A due reminder whose notice the inbox already delivered (`delivered_by_schedule`) is recorded as notified at that time instead of being sent again. An `InboxError` escapes `check_reminders` and ends the run with state saved, so undelivered reminders retry next run; transient ones (network, 429, 5xx) exit quietly, others go to `fatal()`, which falls back to `notify-send` when the inbox refuses. Tests capture desktop notifications by patching `notify_desktop` and inbox posts by patching `urllib.request.urlopen`.

**Subcommands:** `reminders done [name]` completes a reminder — for recurring entries it rewrites the `last:` line in place (`bump_last` preserves comments/formatting); for other types it marks the current occurrence done in state. Without a name, `select_reminder` shows a numbered menu sorted soonest-first.

**Frequency format:** string like `1d`, `2w`, `3m`, `1y` — parsed in `parse_freq` using `dateutil.relativedelta`. `reminders.template.yaml` is the source of truth for the reminder file format docs.

**Packaging:** `pyproject.toml` with UV/hatchling, installed with `uv tool install` (no distro package). `reminders install-units` writes and enables the systemd user units (`unit_files`: an hourly timer, a path unit watching each file in `paths` plus the config, and the oneshot service both start) in `UNITS_DIR`, with `ExecStart` from `own_command` (the script it was run as); each file carries `UNIT_MARK`, and units without it are never overwritten or removed. Tests patch `UNITS_DIR`, `systemctl` and `own_command`.
