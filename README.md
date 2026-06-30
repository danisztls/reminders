# Reminders

A minimal CLI that fires desktop notifications for YAML-defined reminders. No app, no UI — just files and `notify-send`.

## Installation

**pipx / pip** (from source):

```sh
pipx install git+https://github.com/danisztls/reminders
# or
pip install git+https://github.com/danisztls/reminders
```

**Arch Linux (AUR):**

```sh
yay -S reminders-git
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

## Reminder format

Each reminder file is a YAML list of entries. The annotated **[`reminders.template.yaml`](reminders.template.yaml)** is the complete reference for every field, format, and option — copy it as a starting point. A minimal entry:

```yaml
- name: "Dentist appointment"
  desc: "Call to confirm beforehand."
  next: 2026-06-15
```

Every entry needs a `name` and exactly one trigger — `next` (one-time), `last` + `freq` (recurring), `yearly`, `monthly`, or `weekly` — plus optional `desc` and `early`. See the template for the full field reference and worked examples of each.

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

The hourly check never modifies your reminder files — only `reminders done` edits them, and only the matched `last:` line.

Malformed files or entries don't abort the run: they are skipped with a warning on stderr (visible in `journalctl`), and unreadable files additionally trigger a desktop notification at most once a day.

## Automation

Install the included systemd user units to run reminders hourly in the background:

```sh
cp reminders.service reminders.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now reminders.timer
```

Check status:

```sh
systemctl --user status reminders.timer
journalctl --user -u reminders.service
```

## Requirements

- `notify-send` (provided by `libnotify` on most distros)
- Python 3.11+
