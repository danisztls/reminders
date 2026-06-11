# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```sh
# Install dependencies
uv sync

# Run directly
uv run reminders

# Build and install (for local testing)
uv pip install -e .

# Run tests
uv run pytest
```

## Architecture

Single-file Python CLI (`reminders.py`) that reads YAML reminder files and fires `notify-send` desktop notifications for overdue entries. Tests live in `tests/test_reminders.py` and freeze time by monkeypatching the module-level `TODAY`/`NOW`.

**Flow:** `main()` loads `$XDG_CONFIG_HOME/reminders/config.yaml` (auto-created on first run, overridable with `--config`), iterates over each path listed there, and for each reminder entry calls `check_reminders()`. `read_reminders()` parses each YAML entry into a Pydantic `Reminder` model — the single source of validation (`extra='forbid'` catches typo'd keys, a `model_validator` enforces exactly one trigger and `last`↔`freq` pairing, field validators check the freq/weekday/yearly formats). `get_trigger_date()` resolves a validated entry's trigger: a one-time `next` date, recurring `last + freq` (via `calc_next_date`), or a fixed schedule (`weekly`/`monthly`/`yearly`). A malformed file is fatal for that file only; an invalid entry is warned about and skipped — never fatal. Notification dedup state lives in `$XDG_DATA_HOME/reminders/state.json` and is pruned of stale entries on clean runs.

**Subcommands:** `reminders done [name]` completes a reminder — for recurring entries it rewrites the `last:` line in place (`bump_last` preserves comments/formatting); for other types it marks the current occurrence done in state. Without a name, `select_reminder` shows a numbered menu sorted soonest-first.

**Frequency format:** string like `1d`, `2w`, `3m`, `1y` — parsed in `parse_freq` using `dateutil.relativedelta`. `reminders.template.yaml` is the source of truth for the reminder file format docs.

**Packaging:** `pyproject.toml` with UV/hatchling; the `dist/arch/` submodule is the AUR package (`reminders-git`). The `reminders.service` and `reminders.timer` are systemd user units for running the tool hourly.
