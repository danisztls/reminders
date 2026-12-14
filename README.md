# Reminders

A minimal CLI that fires desktop notifications for YAML-defined reminders. No app, no UI — just files and `notify-send` (or, optionally, a notification inbox).

Your reminders are plain YAML files you own: keep them in a dotfiles repo, edit them in your editor, diff them in git. A systemd timer runs the check hourly and `notify-send` does the rest.

- **One-time, recurring and fixed-schedule triggers** — a date, a `last` + `freq` interval, or a fixed `weekly`/`monthly`/`yearly` slot.
- **Early notifications** — get pinged a configurable while before the due date.
- **No nagging** — an overdue reminder re-fires at most once per its own precision, and `reminders done` bumps or silences it.
- **`--summary`** — a colored overview of everything late, soon and upcoming.
- **Desktop or inbox** — `notify-send` by default, or post to a notification inbox's publish API to get reminders on every device.
- **Fails soft** — a bad entry is skipped with a warning, never taking the run down with it.

## Installation

```sh
uv tool install git+https://github.com/danisztls/reminders
# or
pipx install git+https://github.com/danisztls/reminders
```

## Setup

On first run, `reminders` auto-creates `$XDG_CONFIG_HOME/reminders/config.yaml` with a default reminders file:

```yaml
# $XDG_CONFIG_HOME/reminders/config.yaml
paths:
  - "~/.config/reminders/reminders.yaml"
```

Add more paths to load reminders from multiple files:

```yaml
paths:
  - "~/.config/reminders/personal.yaml"
  - "~/.config/reminders/work.yaml"
  - "~/notes/reminders.yaml"
```

### `day_start`

By default a whole-day reminder (a bare date like `next: 2026-07-01`, with no time) becomes due at midnight, so you get pinged about "tomorrow's" tasks the moment the clock rolls over — often while you're still up and heading to bed. Set `day_start` to the hour (0–23) at which a new day should really begin, and whole-day reminders wait until then:

```yaml
paths:
  - "~/.config/reminders/reminders.yaml"
day_start: 6 # whole-day reminders hold until 06:00
```

This only affects bare dates. A reminder with an explicit time (`next: 2026-07-01T01:30`) or an hourly `freq` still fires exactly when scheduled, so add a time to `next` if you want a specific whole-day item to ignore `day_start`. The default is `0` (midnight), which preserves the old behavior.

### `inbox`

To send notifications to an inbox (a publish API taking `POST <url>/<channel>` with a bearer token and a JSON envelope) instead of `notify-send`, add an `inbox` block:

```yaml
paths:
  - "~/.config/reminders/reminders.yaml"
inbox:
  url: https://inbox.example.org
  channel: reminders # the default
  error_channel: ops # optional (default: ops): file, entry and config errors, tagged `reminders`
  feedback: true # the default: messages offer a `done` answer (see below)
  schedule: true # the default: the inbox delivers upcoming notices on time (see below)
  token: inb_... # or set INBOX_TOKEN
  priority: 3 # optional, 1-5
```

`url` and `token` fall back to the `INBOX_URL` and `INBOX_TOKEN` environment variables. With an inbox configured, `notify-send` isn't used or needed. Each reminder posts its name as the title, its `desc` as the body and its due date in `meta`, under a `key` for that occurrence, so a late re-notification replaces the earlier message and comes in as a warning, while the next occurrence is a new message. File, entry and config errors are posted as errors to `error_channel` (default `ops`, a channel other tools can share), tagged `reminders`. A reminder's own `priority`, `link` and `tags` go into its message; without a `priority` it uses the block's, and an `early` notice is sent quietly (at most 2) while a late re-notification goes one step louder.

Messages carry tags in groups the inbox can filter a channel by: `state` (`early`, `due` or `late`) and `schedule` (`once`, `recurring`, `weekly`, `monthly` or `yearly`), with the reminder's own `tags` in no group.

**Done from the inbox:** each message offers a `done` answer. On every run, `reminders` first reads the answers back (`GET /feedback`) and completes each reminder answered `done`, exactly as `reminders done` would, as of when you answered: a recurring reminder's `last:` is bumped in its file, any other has its occurrence marked done. An answer only counts for the occurrence its message was about, so a stale one never completes a later occurrence; changing or clearing an answer afterwards doesn't undo it. The position read up to is kept in `$XDG_DATA_HOME/reminders/feedback.json`. Set `feedback: false` to send messages without the answer and skip reading them.

**Delivered on time, even when this computer is off:** each run also posts every reminder's next notice ahead of time, for the inbox to deliver when it's due (its `deliver` field), so a reminder arrives on time when the hourly check isn't running. That's the first notice of the next occurrence (the `early` one, if set) up to a year ahead; the later notices, like a late re-notification, still come from the hourly check. A run posts only what's new or changed since the last one, so editing a reminder updates its scheduled notice, moving its date replaces it, and deleting it (or `reminders done`, or removing its file from `paths`) cancels it. A file that doesn't read cleanly (missing, broken YAML, an entry that no longer validates) cancels nothing, so a half-saved edit can't wipe out its reminders. Changes take effect on the next run, so an edit made shortly before a notice is due may arrive too late to change it; see [Syncing on save](#syncing-on-save). What's scheduled is kept in `$XDG_DATA_HOME/reminders/scheduled.json`. Set `schedule: false` to stop, which cancels whatever is still waiting.

A reminder the inbox didn't take isn't recorded as notified, so the next run tries again. A network failure, rate limit or server error just ends the run with a message on stderr; any other refusal (a bad token, an unknown channel) is a critical error, reported to the desktop when the inbox won't take it either.

## Reminder format

Each reminder file is a YAML list of entries. The annotated **[`reminders.template.yaml`](reminders.template.yaml)** is the complete reference for every field, format, and option — copy it as a starting point. A minimal entry:

```yaml
- name: "Dentist appointment"
  desc: "Call to confirm beforehand."
  next: 2026-06-15
```

Every entry needs a `name` and exactly one trigger — `next` (one-time), `last` + `freq` (recurring), `yearly`, `monthly`, or `weekly` — plus optional `desc`, `early`, `priority` (1–5), `link` and `tags`. See the template for the full field reference and worked examples of each.

## Usage

```sh
reminders
```

Fires desktop notifications for any overdue reminders.

```sh
reminders --summary
```

Pretty-prints all reminders grouped by status:

- **Late** (red) — trigger date is past
- **Soon** (yellow) — due within the next 7 days
- **Future** (white) — everything else

Each group shows the due date, name, and description (if set), sorted by date.

```sh
reminders done "water the plants"
```

Marks a reminder as completed. For recurring reminders this rewrites the entry's `last:` line to today (preserving the rest of the file untouched); for one-time and fixed-schedule reminders it silences the current occurrence. Matching is case- and punctuation-insensitive. Run `reminders done` without a name to pick from a numbered menu of all reminders, sorted soonest-first.

```sh
reminders --config /path/to/config.yaml
```

Uses an alternate config file (works with all commands).

The hourly check never modifies your reminder files, except to apply a `done` answered in the inbox — only that and `reminders done` edit them, and only the matched `last:` line.

Notification state (which occurrences have already been announced) lives in `$XDG_DATA_HOME/reminders/state.json` and is pruned of stale entries automatically. Deleting it is harmless — it only means already-notified reminders may notify once more.

Malformed files or entries don't abort the run: they are skipped with a warning on stderr (visible in `journalctl`) and a notification (to the inbox's `error_channel`) that repeats once a day until the file is fixed, or sooner when its problems change.

## Automation

Install and enable the systemd user units that run reminders in the background:

```sh
reminders install-units
```

This writes three units to `~/.config/systemd/user/`, all pointing at the `reminders` you ran it with (and at `--config`, if you pass one):

- `reminders.timer` runs the check hourly, catching up on a missed hour after boot.
- `reminders.path` runs it as soon as a file in `paths`, or the config itself, is saved, so an edit reaches the inbox's scheduled notices right away.
- `reminders.service` is the run both of them start.

Run `reminders install-units` again after changing `paths`, so the path unit watches the new files. It refuses to overwrite a unit it didn't write. `reminders install-units --remove` disables and deletes them.

Check status:

```sh
systemctl --user status reminders.timer reminders.path
journalctl --user -u reminders.service
```

## Requirements

- Linux or BSD with a running notification daemon (Dunst, Mako, GNOME/KDE's built-in, …) and `notify-send` (provided by `libnotify` on most distros), unless you use an inbox
- Python 3.11+

## Development

```sh
uv sync          # install dependencies
uv run reminders # run from the checkout
uv run pytest    # run the test suite
```

The whole tool is a single file, `reminders.py`.

## License

GPLv3 — see [LICENSE](LICENSE).
