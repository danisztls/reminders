#!/usr/bin/env python

"""
Trigger notifications for reminders.
"""

__author__  = "Daniel Souza <me@posix.dev.br>"

import os
import re
import sys
import json
import shutil
import argparse
import calendar
import unicodedata
import yaml
import subprocess
import datetime
from pathlib import Path
from dateutil.relativedelta import relativedelta
from rich.console import Console
from rich.table import Table
from rich import box

CONFIG_FILE = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"), "reminders/config.yaml")
DATA_DIR = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share"), "reminders")
STATE_FILE = DATA_DIR / "state.json"
TODAY = datetime.date.today()
NOW = datetime.datetime.now()

_DAY_NAMES = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
WEEKDAYS = {name: i for i, name in enumerate(_DAY_NAMES)}
WEEKDAYS |= {name[:3]: i for i, name in enumerate(_DAY_NAMES)}

WARNINGS = []

def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"reminders: {msg}", file=sys.stderr)

def load_config(config_file: Path) -> dict:
    with open(config_file, 'r') as config:
        return yaml.safe_load(config)

def create_config(config_file: Path) -> None:
    config_dir = os.path.dirname(config_file)
    if not os.path.exists(config_dir):
        os.makedirs(config_dir)

    reminders_file = Path(config_dir, "reminders.yaml")

    default_config = f'''
paths:
  - \"{reminders_file}"
    '''

    with open(config_file, 'w') as f:
        f.write(default_config)

    default_reminders = f'''
- name: "Example Reminder"\n
  desc: "This is an example. Edit configuration at {config_dir}."
  next: {TODAY.strftime("%Y-%m-%d")}
  last:
  freq:
    '''

    with open(reminders_file, 'w') as f:
        f.write(default_reminders)

def slugify(name: str) -> str:
    slug = unicodedata.normalize('NFD', name.lower()).encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^\w\s-]', '', slug)
    slug = re.sub(r'[\s_]+', '-', slug)
    slug = re.sub(r'-+', '-', slug)
    return slug.strip('-')

def load_state() -> dict:
    if not STATE_FILE.exists():
        return {}
    with open(STATE_FILE, 'r') as f:
        raw = json.load(f)
    state = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            state[k] = {
                'last_notified': datetime.datetime.fromisoformat(v['last_notified']),
                'target_date': v['target_date'],
                'done': v.get('done', False),
            }
    return state

def save_state(state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(STATE_FILE, 'w') as f:
        json.dump(
            {k: {'last_notified': v['last_notified'].isoformat(),
                 'target_date': v['target_date'],
                 'done': bool(v.get('done', False))}
             for k, v in state.items()},
            f,
        )

def prune_state(state: dict, seen: dict) -> None:
    # Skip pruning if anything failed to load: a reminder we couldn't read
    # would otherwise lose its state and re-notify once fixed.
    if WARNINGS:
        return
    for key in list(state):
        if key not in seen:
            del state[key]

def _freq_to_days(freq: str) -> float:
    unit, value = freq[-1], int(freq[:-1])
    return {'h': value / 24, 'd': value, 'w': value * 7, 'm': value * 30, 'y': value * 365}[unit]

def calc_cooldown(reminder: dict) -> relativedelta:
    if reminder.get('freq'):
        days = _freq_to_days(reminder['freq'])
        if days < 1:
            return relativedelta(hours=1)
        if days < 7:
            return relativedelta(days=1)
        if days < 30:
            return relativedelta(weeks=1)
        return relativedelta(months=1)
    next_val = reminder.get('next')
    if isinstance(next_val, datetime.datetime):
        return relativedelta(hours=1)
    if isinstance(next_val, str):
        if 'T' in next_val:
            return relativedelta(hours=1)
        parts = next_val.split('-')
        if len(parts) == 1:
            return relativedelta(months=1)
        if len(parts) == 2:
            return relativedelta(weeks=1)
    return relativedelta(days=1)

def _as_datetime(d) -> datetime.datetime:
    if isinstance(d, datetime.datetime):
        return d
    return datetime.datetime(d.year, d.month, d.day)

def read_reminders(file_path: str) -> list:
    with open(file_path, 'r') as file:
        reminders = yaml.safe_load(file)
    if reminders is None:
        return []
    if not isinstance(reminders, list):
        raise yaml.YAMLError("expected a YAML list of reminders")
    return reminders

def send_notification(summary: str, body: str) -> None:
    subprocess.run(['notify-send', summary, body])

def _clamp_date(year: int, month: int, day: int) -> datetime.date:
    return datetime.date(year, month, min(day, calendar.monthrange(year, month)[1]))

def _fixed_target(reminder: dict):
    """Target date for fixed-schedule triggers (weekly/monthly/yearly), or None."""
    if reminder.get('weekly'):
        key = str(reminder['weekly']).strip().lower()
        if key not in WEEKDAYS:
            raise ValueError(f"unknown weekday: {reminder['weekly']!r}")
        delta = (WEEKDAYS[key] - TODAY.weekday()) % 7
        if delta >= 5:  # occurrence was 1-2 days ago, still within the late window
            delta -= 7
        return TODAY + datetime.timedelta(days=delta)

    if reminder.get('monthly'):
        day = int(reminder['monthly'])
        target_date = _clamp_date(TODAY.year, TODAY.month, day)
        if TODAY > target_date + datetime.timedelta(days=7):
            next_m = TODAY.month % 12 + 1
            next_y = TODAY.year + (1 if TODAY.month == 12 else 0)
            target_date = _clamp_date(next_y, next_m, day)
        return target_date

    if reminder.get('yearly'):
        month, day = map(int, str(reminder['yearly']).split('-'))
        target_date = _clamp_date(TODAY.year, month, day)
        if TODAY > target_date + datetime.timedelta(days=7):
            target_date = _clamp_date(TODAY.year + 1, month, day)
        return target_date

    return None

def is_fixed_schedule(reminder: dict) -> bool:
    return any(reminder.get(k) for k in ('weekly', 'monthly', 'yearly'))

def get_trigger_date(reminder: dict):
    target_date = _fixed_target(reminder)
    if target_date is not None:
        trigger_date = target_date
        if reminder.get('early'):
            trigger_date = target_date - parse_freq(reminder['early'])
        return trigger_date, target_date

    if reminder.get('next'):
        next_date = reminder['next']
    elif reminder.get('last'):
        if not reminder.get('freq'):
            raise ValueError("'last' requires 'freq'")
        next_date = calc_next_date(reminder['last'], reminder['freq'])
    else:
        return None, None
    trigger_date = next_date
    if reminder.get('early'):
        trigger_date = _as_datetime(next_date) - parse_freq(reminder['early'])
    return trigger_date, next_date

def check_reminder(reminder: dict, state: dict, seen: dict) -> None:
    if not isinstance(reminder, dict) or not reminder.get('name'):
        raise ValueError("entry has no 'name'")
    name = reminder['name']
    reminder_id = slugify(str(name))
    if reminder_id in seen:
        warn(f"{seen[reminder_id]!r} and {name!r} share the id '{reminder_id}' and will share notification state")
    seen[reminder_id] = name

    trigger_date, next_date = get_trigger_date(reminder)
    if trigger_date is None:
        return
    if _as_datetime(trigger_date) > NOW:
        return

    entry = state.get(reminder_id)
    target_date = str(next_date)
    if entry and entry.get('done') and entry['target_date'] == target_date:
        return
    if is_fixed_schedule(reminder):
        if entry and entry['target_date'] == target_date:
            return
    elif entry and entry['last_notified'] + calc_cooldown(reminder) > NOW:
        return

    is_late = entry and entry['target_date'] == target_date
    late_tag = ' [LATE]' if is_late else ''

    summary = name
    if reminder.get('desc'):
        body = f"{reminder['desc']} [{next_date}]{late_tag}"
    else:
        body = f"{next_date}{late_tag}"
    send_notification(summary, body)
    state[reminder_id] = {'last_notified': NOW, 'target_date': target_date}

def check_reminders(reminders: list, state: dict, seen: dict, source: str) -> None:
    for reminder in reminders:
        try:
            check_reminder(reminder, state, seen)
        except Exception as e:
            label = reminder.get('name') if isinstance(reminder, dict) else reminder
            warn(f"skipping {label!r} in {source}: {e}")

def report_file_error(path: str, error: Exception, state: dict) -> None:
    warn(f"cannot read {path}: {error}")
    key = f"_error:{path}"
    entry = state.get(key)
    if entry and entry['last_notified'] + relativedelta(days=1) > NOW:
        return
    send_notification("Reminders: file error", f"{path}: {error}")
    state[key] = {'last_notified': NOW, 'target_date': ''}

def parse_freq(freq: str) -> relativedelta:
    freq_unit = freq[-1]
    freq_value = int(freq[0:-1])

    if freq_unit == "h":
        return relativedelta(hours=+freq_value)
    elif freq_unit == "d":
        return relativedelta(days=+freq_value)
    elif freq_unit == "w":
        return relativedelta(weeks=+freq_value)
    elif freq_unit == "m":
        return relativedelta(months=+freq_value)
    elif freq_unit == "y":
        return relativedelta(years=+freq_value)
    else:
        raise ValueError(f"Unknown frequency unit: {freq_unit!r} in {freq!r}")

def calc_next_date(last_date: datetime, freq: str) -> datetime:
    return last_date + parse_freq(freq)

def print_summary(config: dict) -> None:
    console = Console()
    SOON_HORIZON = datetime.timedelta(days=7)

    late, soon, future = [], [], []

    for path in config['paths']:
        full_path = os.path.expanduser(path)
        try:
            reminders = read_reminders(full_path)
        except (OSError, yaml.YAMLError) as e:
            warn(f"cannot read {full_path}: {e}")
            continue
        for reminder in reminders:
            try:
                if not isinstance(reminder, dict) or not reminder.get('name'):
                    raise ValueError("entry has no 'name'")
                trigger_date, next_date = get_trigger_date(reminder)
            except Exception as e:
                label = reminder.get('name') if isinstance(reminder, dict) else reminder
                warn(f"skipping {label!r} in {full_path}: {e}")
                continue
            if trigger_date is None:
                continue
            entry = {
                'name': reminder['name'],
                'desc': reminder.get('desc', ''),
                'trigger_date': _as_datetime(trigger_date),
                'next_date': next_date,
            }
            if entry['trigger_date'] <= NOW:
                late.append(entry)
            elif entry['trigger_date'] <= NOW + SOON_HORIZON:
                soon.append(entry)
            else:
                future.append(entry)

    for group in (late, soon, future):
        group.sort(key=lambda e: e['trigger_date'])

    def make_table(entries: list, color: str, label: str) -> None:
        if not entries:
            return
        has_desc = any(e['desc'] for e in entries)
        table = Table(
            box=box.SIMPLE,
            show_header=False,
            pad_edge=False,
            title=f"[bold {color}]{label} ({len(entries)})[/]",
            title_justify="left",
        )
        table.add_column("date", style=color, no_wrap=True)
        table.add_column("name", style="bold")
        if has_desc:
            table.add_column("desc", style="dim")
        for e in entries:
            date_str = str(e['next_date'])
            row = [date_str, e['name']]
            if has_desc:
                row.append(e['desc'])
            table.add_row(*row)
        console.print(table)

    make_table(late, "red", "Late")
    make_table(soon, "yellow", "Soon")
    make_table(future, "white", "Future")

def bump_last(file_path: str, name: str, new_last: str) -> None:
    """Rewrite the `last:` line of the named entry in place, preserving the
    rest of the file (comments, ordering, formatting) byte for byte."""
    slug = slugify(str(name))
    with open(file_path, 'r') as f:
        lines = f.readlines()

    starts = [i for i, line in enumerate(lines) if re.match(r'^-(\s|$)', line)]
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        try:
            parsed = yaml.safe_load(''.join(lines[start:end]))
        except yaml.YAMLError:
            continue
        if not (isinstance(parsed, list) and parsed and isinstance(parsed[0], dict)):
            continue
        if slugify(str(parsed[0].get('name', ''))) != slug:
            continue

        for i in range(start, end):
            m = re.match(r'^(\s*(?:-\s+)?last:)', lines[i])
            if m:
                lines[i] = f"{m.group(1)} {new_last}\n"
                break
        else:
            for i in range(start, end):
                m = re.match(r'^(\s*)(?:-\s+)?name:', lines[i])
                if m:
                    indent = '  ' if re.match(r'^-\s', lines[i]) else m.group(1)
                    lines[i + 1:i + 1] = [f"{indent}last: {new_last}\n"]
                    break
        with open(file_path, 'w') as f:
            f.writelines(lines)
        return
    sys.exit(f"reminders: could not locate {name!r} in {file_path}")

def complete_reminder(reminder: dict, file_path: str) -> None:
    name = reminder['name']
    if reminder.get('freq'):
        freq = str(reminder['freq']).strip()
        if freq.endswith('h'):
            new_last = NOW.strftime('%Y-%m-%dT%H:%M:%S')
            next_due = calc_next_date(NOW, freq)
        else:
            new_last = TODAY.isoformat()
            next_due = calc_next_date(TODAY, freq)
        bump_last(file_path, name, new_last)
        print(f"{name}: last → {new_last} (next due {next_due})")
        return

    trigger_date, next_date = get_trigger_date(reminder)
    if next_date is None:
        sys.exit(f"reminders: {name!r} has no schedule to complete")
    state = load_state()
    state[slugify(str(name))] = {'last_notified': NOW, 'target_date': str(next_date), 'done': True}
    save_state(state)
    if reminder.get('next'):
        print(f"{name}: silenced; remove the entry from {file_path} when convenient")
    else:
        print(f"{name}: done for {next_date}")

def collect_reminders(config: dict) -> list:
    """All (reminder, path) pairs that loaded cleanly."""
    found = []
    for path in config['paths']:
        full_path = os.path.expanduser(path)
        try:
            reminders = read_reminders(full_path)
        except (OSError, yaml.YAMLError) as e:
            warn(f"cannot read {full_path}: {e}")
            continue
        for reminder in reminders:
            if isinstance(reminder, dict) and reminder.get('name'):
                found.append((reminder, full_path))
    return found

def mark_done(config: dict, query: str) -> None:
    slug = slugify(query)
    for reminder, path in collect_reminders(config):
        if slugify(str(reminder['name'])) == slug:
            complete_reminder(reminder, path)
            return
    sys.exit(f"reminders: no reminder matching {query!r}")

def select_reminder(config: dict) -> tuple:
    """Pick a reminder interactively from a numbered menu, soonest first."""
    candidates = []
    for reminder, path in collect_reminders(config):
        try:
            trigger_date, next_date = get_trigger_date(reminder)
        except Exception as e:
            warn(f"skipping {reminder['name']!r} in {path}: {e}")
            continue
        candidates.append((reminder, path, trigger_date, next_date))
    if not candidates:
        sys.exit("reminders: no reminders found")

    far_future = datetime.datetime.max
    candidates.sort(key=lambda c: _as_datetime(c[2]) if c[2] is not None else far_future)

    console = Console()
    has_desc = any(reminder.get('desc') for reminder, _, _, _ in candidates)
    table = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    table.add_column("idx", justify="right", style="dim")
    table.add_column("date", no_wrap=True)
    table.add_column("name", style="bold")
    if has_desc:
        table.add_column("desc", style="dim")
    for i, (reminder, _, trigger_date, next_date) in enumerate(candidates, 1):
        if trigger_date is None:
            date_cell = ""
        else:
            color = 'red' if _as_datetime(trigger_date) <= NOW else 'white'
            date_cell = f"[{color}]{next_date}[/]"
        row = [str(i), date_cell, str(reminder['name'])]
        if has_desc:
            row.append(reminder.get('desc', ''))
        table.add_row(*row)
    console.print(table)

    try:
        choice = input(f"mark done [1-{len(candidates)}]: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(1)
    if not choice:
        sys.exit(1)
    if not choice.isdigit() or not 1 <= int(choice) <= len(candidates):
        sys.exit(f"reminders: invalid selection: {choice!r}")
    reminder, path, _, _ = candidates[int(choice) - 1]
    return reminder, path

def main():
    parser = argparse.ArgumentParser(description="Trigger notifications for reminders.")
    parser.add_argument('--summary', action='store_true', help="Pretty-print a summary of all reminders.")
    parser.add_argument('--config', metavar='PATH', help="Use an alternate config file.")
    subparsers = parser.add_subparsers(dest='command')
    done_parser = subparsers.add_parser('done', help="Mark a reminder as completed (bumps its `last` to today).")
    done_parser.add_argument('name', nargs='?', help="Reminder name (or its slug); omit to pick from a menu.")
    args = parser.parse_args()

    config_file = Path(args.config).expanduser() if args.config else CONFIG_FILE
    if not config_file.is_file():
        if args.config:
            sys.exit(f"reminders: config not found: {config_file}")
        create_config(config_file)

    try:
        config = load_config(config_file)
    except yaml.YAMLError as e:
        sys.exit(f"reminders: invalid config {config_file}: {e}")
    if not config or not config.get('paths'):
        sys.exit(f"reminders: no paths configured in {config_file}")

    if args.command == 'done':
        if args.name:
            mark_done(config, args.name)
        else:
            reminder, path = select_reminder(config)
            complete_reminder(reminder, path)
        return

    if args.summary:
        print_summary(config)
        return

    if shutil.which('notify-send') is None:
        sys.exit("reminders: notify-send not found (install libnotify)")

    state = load_state()
    seen = {}

    for path in config['paths']:
        full_path = os.path.expanduser(path)
        try:
            reminders = read_reminders(full_path)
        except (OSError, yaml.YAMLError) as e:
            report_file_error(full_path, e, state)
            continue
        check_reminders(reminders, state, seen, full_path)

    prune_state(state, seen)
    save_state(state)

if __name__ == "__main__":
    main()
