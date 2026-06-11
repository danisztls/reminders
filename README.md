# Reminders

A minimal CLI that fires desktop notifications for YAML-defined reminders. No app, no UI — just files and `notify-send`.

## Installation

**pip / pipx** (recommended):

```sh
pipx install reminders
# or
pip install reminders
```

**From source:**

```sh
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

## Reminder format

Each reminder file is a YAML list of entries. The annotated **[`reminders.template.yaml`](reminders.template.yaml)** is the complete reference for every field, format, and option — copy it as a starting point. A minimal entry:

```yaml
- name: "Dentist appointment"
  desc: "Call to confirm beforehand."
  next: 2026-06-15
```

Every entry needs a `name` and exactly one trigger — `next` (one-time), `last` + `freq` (recurring), `yearly`, or `monthly` — plus optional `desc` and `early`. See the template for the full field reference and worked examples of each.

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

Reminders does not modify your files — after completing a task, update `last` or remove the entry manually.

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
