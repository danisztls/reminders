#!/usr/bin/env python

"""
Trigger notifications for reminders.
"""

__author__  = "Daniel Souza <me@posix.dev.br>"

import os
import re
import sys
import json
import hashlib
import urllib.error
import urllib.parse
import urllib.request
import shutil
import argparse
import calendar
import unicodedata
import yaml
import subprocess
import datetime
from pathlib import Path
from dateutil.relativedelta import relativedelta
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, ValidationError
from rich.console import Console
from rich.table import Table
from rich import box

CONFIG_FILE = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"), "reminders/config.yaml")
DATA_DIR = Path(os.getenv("XDG_DATA_HOME", Path.home() / ".local/share"), "reminders")
STATE_FILE = DATA_DIR / "state.json"
TODAY = datetime.date.today()
NOW = datetime.datetime.now()
DAY_START = 0  # hour 0-23 a bare date counts as the start of its day; 0 = midnight
INBOX = None  # {url, token, channel, priority} when notifications go to an inbox, else notify-send
SCHEDULED = {}  # key -> what was scheduled in the inbox (see sync_schedule)

_DAY_NAMES = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
WEEKDAYS = {name: i for i, name in enumerate(_DAY_NAMES)}
WEEKDAYS |= {name[:3]: i for i, name in enumerate(_DAY_NAMES)}

WARNINGS = []
ERROR_TAGS = {'': ['reminders']}  # errors share a channel (`ops`) with other tools

def warn(msg: str) -> None:
    WARNINGS.append(msg)
    print(f"reminders: {msg}", file=sys.stderr)

def is_automated() -> bool:
    """True when we're likely running unattended (systemd timer, cron) rather
    than interactively. systemd sets INVOCATION_ID/JOURNAL_STREAM for its units;
    otherwise a missing tty is a good proxy for "nobody is watching stderr"."""
    if os.getenv('INVOCATION_ID') or os.getenv('JOURNAL_STREAM'):
        return True
    return not sys.stderr.isatty()

def fatal(msg: str) -> None:
    """Print a critical error and exit. On an unattended run also send a
    notification, since stderr just disappears into the journal there: to the
    inbox when one is configured, else (or when it refuses) to the desktop."""
    if is_automated():
        delivered = False
        if INBOX:
            try:
                post_to_inbox(INBOX, "Reminders: error", msg, level='error', key='reminders-error',
                              tags=ERROR_TAGS, channel=INBOX['error_channel'])
                delivered = True
            except Exception:
                pass  # never let a broken notifier mask the original error
        if not delivered and shutil.which('notify-send'):
            try:
                notify_desktop("Reminders: error", msg)
            except Exception:
                pass
    sys.exit(f"reminders: {msg}")

class Reminder(BaseModel):
    """A single reminder entry. Validation lives here so every code path that
    reads a reminder gets the same rules and the same error messages."""
    model_config = ConfigDict(extra='forbid')  # reject typo'd keys like `freqq:`

    name: str
    desc: str | None = None
    early: str | None = None
    next: datetime.datetime | datetime.date | None = None
    last: datetime.datetime | datetime.date | None = None
    freq: str | None = None
    weekly: str | None = None
    monthly: int | None = Field(default=None, ge=1, le=31)
    yearly: str | None = None
    priority: int | None = Field(default=None, ge=1, le=5)
    link: str | None = None
    tags: list[str] | None = None

    @field_validator('next', 'last', mode='before')
    @classmethod
    def _parse_when(cls, v):
        # Unquoted YAML dates arrive as native date/datetime; parse quoted
        # strings to the same types so a dated value never becomes a datetime
        # (which would get the tighter hourly re-notification cadence).
        if isinstance(v, str):
            return datetime.datetime.fromisoformat(v) if 'T' in v else datetime.date.fromisoformat(v)
        return v

    @field_validator('freq', 'early')
    @classmethod
    def _check_freq(cls, v):
        if v is not None:
            parse_freq(v)  # raises on a bad unit/value
        return v

    @field_validator('weekly')
    @classmethod
    def _check_weekly(cls, v):
        if v is None:
            return v
        key = v.strip().lower()
        if key not in WEEKDAYS:
            raise ValueError(f"unknown weekday: {v!r}")
        return key

    @field_validator('yearly')
    @classmethod
    def _check_yearly(cls, v):
        if v is None:
            return v
        try:
            month, day = (int(p) for p in str(v).split('-'))
        except ValueError:
            raise ValueError(f"yearly must be 'MM-DD', got {v!r}")
        if not (1 <= month <= 12 and 1 <= day <= 31):
            raise ValueError(f"yearly out of range: {v!r}")
        return v

    @field_validator('link')
    @classmethod
    def _check_link(cls, v):
        if v is not None and (not re.match(r'^https?://\S+$', v) or len(v) > 2048):
            raise ValueError(f"link must be an http(s) URL of up to 2048 characters, got {v!r}")
        return v

    @field_validator('tags', mode='before')
    @classmethod
    def _check_tags(cls, v):
        if v is None:
            return v
        if isinstance(v, str):
            v = [v]
        if not isinstance(v, list) or len(v) > 8:
            raise ValueError("tags must be a list of up to 8 words")
        tags = []
        for tag in v:
            tag = str(tag).strip()
            if not re.match(r'^\S{1,32}$', tag):
                raise ValueError(f"each tag must be one word of up to 32 characters, got {tag!r}")
            if tag not in tags:
                tags.append(tag)
        return tags

    @model_validator(mode='after')
    def _check_triggers(self):
        triggers = ('next', 'last', 'weekly', 'monthly', 'yearly')
        active = [t for t in triggers if getattr(self, t) is not None]
        if len(active) != 1:
            raise ValueError(
                f"set exactly one trigger ({'/'.join(triggers)}); got {active or 'none'}"
            )
        if self.last is not None and self.freq is None:
            raise ValueError("'last' requires 'freq'")
        if self.freq is not None and self.last is None:
            raise ValueError("'freq' requires 'last'")
        return self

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

# Hour (0-23) a bare date counts as the start of its day; whole-day reminders
# wait until then instead of firing at midnight. Add a time to `next` to bypass.
# day_start: 6

# Send notifications to an inbox instead of notify-send. `url` and `token` may
# come from INBOX_URL and INBOX_TOKEN instead.
# inbox:
#   url: https://inbox.example.org
#   channel: reminders
#   token: inb_...
#   priority: 3
#   error_channel: ops  # file, entry and config errors, tagged `reminders`
#   feedback: true      # offer a `done` answer that completes the reminder
#   schedule: true      # have the inbox deliver upcoming notices on time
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

def calc_cooldown(reminder: 'Reminder') -> relativedelta:
    if reminder.freq:
        days = _freq_to_days(reminder.freq)
        if days < 1:
            return relativedelta(hours=1)
        if days < 7:
            return relativedelta(days=1)
        if days < 30:
            return relativedelta(weeks=1)
        return relativedelta(months=1)
    if isinstance(reminder.next, datetime.datetime):
        return relativedelta(hours=1)
    return relativedelta(days=1)

def _as_datetime(d) -> datetime.datetime:
    if isinstance(d, datetime.datetime):
        return d
    return datetime.datetime(d.year, d.month, d.day, DAY_START)

def _fmt_validation_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = '.'.join(str(p) for p in err['loc'])
        parts.append(f"{loc}: {err['msg']}" if loc else err['msg'])
    return '; '.join(parts)

def read_reminders(file_path: str) -> list:
    """Parse a reminder file into validated Reminders. A malformed entry is
    warned about and skipped; only a malformed file (not a list) is fatal."""
    with open(file_path, 'r') as file:
        raw = yaml.safe_load(file)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise yaml.YAMLError("expected a YAML list of reminders")
    reminders = []
    for entry in raw:
        try:
            reminders.append(Reminder.model_validate(entry))
        except ValidationError as e:
            label = entry.get('name') if isinstance(entry, dict) else entry
            warn(f"skipping {label!r} in {file_path}: {_fmt_validation_error(e)}")
    return reminders

def send_notification(title: str, body: str | None = None, *, due=None, late: bool = False,
                      key: str | None = None, level: str | None = None, priority: int | None = None,
                      link: str | None = None, tags: dict | list | None = None,
                      ask_done: bool = False) -> None:
    """Deliver one notification: to the inbox when configured, else notify-send.
    Errors (level 'error') go to the inbox's error channel, tagged `reminders`
    since other tools may share it. `ask_done` offers
    the inbox's `done` feedback choice, read back by `sync_feedback`."""
    if INBOX:
        post_to_inbox(INBOX, title, body, due=due, late=late, key=key, level=level,
                      priority=priority, link=link,
                      tags=ERROR_TAGS if level == 'error' else tags,
                      feedback=ask_done and INBOX['feedback'],
                      channel=INBOX['error_channel'] if level == 'error' else None)
    else:
        text = _desktop_text(body, due, late)
        if link:
            text = f"{text}\n{link}" if text else link
        notify_desktop(title, text, urgency=_urgency(priority))

def _urgency(priority: int | None) -> str | None:
    """notify-send's urgency for an inbox priority: 1-2 low, 3-4 normal, 5 critical."""
    if priority is None:
        return None
    return 'low' if priority <= 2 else 'critical' if priority == 5 else 'normal'

def _desktop_text(body: str | None, due, late: bool) -> str:
    if due is None:
        text = body or ''
    elif body:
        text = f"{body} [{due}]"
    else:
        text = str(due)
    return f"{text} [LATE]" if late else text

def notify_desktop(summary: str, body: str, urgency: str | None = None) -> None:
    args = ['notify-send'] + (['--urgency', urgency] if urgency else [])
    subprocess.run(args + [summary, body])

# --- inbox (see docs/publishing.md in the inbox repo) ---

INBOX_TIMEOUT = 10  # seconds
_CHANNEL_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')

class InboxError(Exception):
    """A post the inbox didn't take. `transient` failures (network, rate limit,
    server error) are expected to clear on their own by the next run."""
    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient

def load_inbox(config: dict) -> dict | None:
    """The validated `inbox:` config block, or None when there isn't one.
    `url` and `token` fall back to INBOX_URL and INBOX_TOKEN."""
    block = config.get('inbox')
    if block is None:
        return None
    if not isinstance(block, dict):
        raise ValueError("inbox must be a mapping with url, channel and token")
    unknown = set(block) - {'url', 'token', 'channel', 'error_channel', 'priority', 'feedback',
                            'schedule'}
    if unknown:
        raise ValueError(f"inbox: unknown keys {sorted(unknown)}")
    url = str(block.get('url') or os.getenv('INBOX_URL', '')).rstrip('/')
    token = str(block.get('token') or os.getenv('INBOX_TOKEN', ''))
    channel = str(block.get('channel') or 'reminders')
    error_channel = str(block.get('error_channel') or 'ops')
    priority = block.get('priority')
    if url[:7].lower() == 'http://':
        # Over http the token would cross the network in the clear before the inbox could redirect.
        url = 'https://' + url[7:]
        # Not warn(): that marks the run unclean, which would stop state pruning for good.
        print(f"reminders: inbox url is http://, using {url} instead", file=sys.stderr)
    if not url.startswith(('https://', 'http://')):
        raise ValueError("inbox needs a url (or INBOX_URL)")
    if not token:
        raise ValueError("inbox needs a token (or INBOX_TOKEN)")
    for name in (channel, error_channel):
        if not _CHANNEL_RE.match(name):
            raise ValueError(f"inbox: invalid channel name {name!r}")
    if priority is not None and (isinstance(priority, bool) or not isinstance(priority, int)
                                 or not 1 <= priority <= 5):
        raise ValueError(f"inbox: priority must be an integer 1-5, got {priority!r}")
    flags = {}
    for name in ('feedback', 'schedule'):
        flags[name] = block.get(name, True)
        if not isinstance(flags[name], bool):
            raise ValueError(f"inbox: {name} must be true or false, got {flags[name]!r}")
    return {'url': url, 'token': token, 'channel': channel, 'error_channel': error_channel,
            'priority': priority, **flags}

def _cut_bytes(text: str, limit: int) -> str:
    encoded = text.encode()
    if len(encoded) <= limit:
        return text
    return encoded[:limit - 3].decode(errors='ignore') + '…'

# The inbox's level for a late notice: its own word, in the warning tone. An on-time one has none.
LATE_LEVEL = {'name': 'late', 'tone': 'warning', 'icon': 'alarm-clock'}

def inbox_envelope(inbox: dict, title: str, body: str | None = None, *, due=None,
                   late: bool = False, key: str | None = None, level: str | dict | None = None,
                   priority: int | None = None, link: str | None = None,
                   tags: dict | list | None = None, feedback: bool = False) -> dict:
    envelope = {
        'title': title if len(title) <= 250 else title[:249] + '…',
        'body': _cut_bytes(body, 32 * 1024) if body else None,
        'level': LATE_LEVEL if late and level is None else level,
        'priority': priority or inbox.get('priority'),
        'tags': tags or None,
        'links': [{'url': link}] if link else None,
        'key': key,
        'meta': {'due': str(due), **({'late': True} if late else {})} if due is not None else None,
        'feedback': {'choices': [DONE_CHOICE]} if feedback else None,
    }
    return {k: v for k, v in envelope.items() if v is not None}

def post_to_inbox(inbox: dict, title: str, body: str | None = None, *,
                  channel: str | None = None, **kwargs) -> None:
    envelope = inbox_envelope(inbox, title, body, **kwargs)
    inbox_request(inbox, f"/{channel or inbox['channel']}", envelope)

def inbox_request(inbox: dict, path: str, payload: dict | None = None,
                  method: str | None = None) -> dict:
    """POST `payload` (or GET, without one, or `method`) to the inbox; the JSON answer."""
    headers = {'Authorization': f"Bearer {inbox['token']}", 'User-Agent': 'reminders'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    request = urllib.request.Request(
        f"{inbox['url']}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method or ('POST' if payload is not None else 'GET'),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(request, timeout=INBOX_TIMEOUT) as response:
            raw = response.read()
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b'{}')
            reason = '; '.join([data.get('error', ''), *data.get('problems', [])]).strip('; ')
        except (ValueError, AttributeError):
            reason = ''
        transient = e.code == 429 or e.code >= 500
        raise InboxError(f"inbox answered {e.code}" + (f": {reason}" if reason else ''), transient)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise InboxError(f"inbox unreachable: {getattr(e, 'reason', e)}", transient=True)
    try:
        data = json.loads(raw or b'{}')
    except ValueError:
        raise InboxError(f"inbox answered {path} with something other than JSON")
    if not isinstance(data, dict):
        raise InboxError(f"inbox answered {path} with unexpected JSON")
    return data

def message_key(prefix: str, ident: str) -> str:
    """A stable inbox key (at most 64 chars): a re-post replaces the earlier message."""
    return f"{prefix}-{hashlib.sha256(ident.encode()).hexdigest()[:32]}"

def occurrence_key(reminder_id: str, due) -> str:
    """The inbox key of one occurrence of a reminder: re-notifications of it
    replace each other, and a `done` answer names exactly which one it completes."""
    return f"{message_key('reminder', reminder_id)}-{_due_digits(due)}"

def _due_digits(due) -> str:
    """A due date or date-time as digits only: 2026-12-10 → 20261210."""
    return re.sub(r'\D', '', str(due))

# --- feedback: completing reminders from the inbox ---

DONE_CHOICE = 'done'

def _cursor_file() -> Path:
    return DATA_DIR / 'feedback.json'

def load_cursor() -> int:
    try:
        return int(json.loads(_cursor_file().read_text())['after'])
    except (OSError, ValueError, KeyError, TypeError):
        return 0

def save_cursor(after: int) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _cursor_file().write_text(json.dumps({'after': after}))

def fetch_feedback(inbox: dict, after: int) -> tuple[list, int]:
    """Every answer newer than `after`, oldest first, and the new cursor."""
    answers = []
    while True:
        data = inbox_request(inbox, f"/feedback?after={after}&limit=500")
        records = data.get('feedback') or []
        for record in records:
            answers.append(record)
            after = max(after, int(record['seq']))
        if not data.get('more') or not records:
            return answers, after

def _answer_time(record: dict) -> datetime.datetime:
    """When the owner answered, in local time (naive, like NOW)."""
    try:
        return datetime.datetime.fromisoformat(record['at']).astimezone().replace(tzinfo=None)
    except (KeyError, TypeError, ValueError):
        return NOW

def sync_feedback(config: dict, state: dict) -> None:
    """Complete the reminders the owner answered `done` in the inbox, as
    `reminders done` would. An answer counts only for the occurrence its
    message was about: one for an earlier occurrence is ignored."""
    try:
        answers, after = fetch_feedback(INBOX, load_cursor())
    except InboxError as e:
        if not e.transient:
            raise
        warn(f"cannot read feedback: {e}")
        return
    # An answer can change; the latest record per message is its answer.
    latest = {}
    for record in answers:
        latest[record.get('message') or record.get('key')] = record
    done = [r for r in latest.values()
            if r.get('choice') == DONE_CHOICE and str(r.get('key') or '').startswith('reminder-')]
    if done:
        by_key = {}
        for reminder, path in collect_reminders(config):
            by_key.setdefault(message_key('reminder', slugify(reminder.name)), (reminder, path))
        for record in done:
            base, _, due = record['key'].rpartition('-')
            found = by_key.get(base)
            if found is None:
                continue  # the reminder is gone or renamed
            reminder, path = found
            try:
                _, next_date = get_trigger_date(reminder)
                if next_date is None or _due_digits(next_date) != due:
                    continue  # answered an earlier occurrence
                print(f"{apply_done(reminder, path, _answer_time(record), state)} (from the inbox)")
            except (LookupError, OSError) as e:
                warn(f"cannot complete {reminder.name!r} from the inbox: {e}")
        save_state(state)
    save_cursor(after)

# --- scheduling: the inbox delivers upcoming notices even when this computer is off ---

SCHEDULE_HORIZON = datetime.timedelta(days=365)  # the inbox takes up to 400 days
SCHEDULE_PER_RUN = 30  # posts per run; the inbox takes 60 a minute per token

def _scheduled_file() -> Path:
    return DATA_DIR / 'scheduled.json'

def load_scheduled() -> dict:
    """What this computer has scheduled in the inbox: key -> {deliver, hash, path, channel}."""
    try:
        data = json.loads(_scheduled_file().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}

def save_scheduled(scheduled: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    _scheduled_file().write_text(json.dumps(scheduled, sort_keys=True))

def plan_notice(reminder: 'Reminder', reminder_id: str, trigger_date, next_date, source: str) -> dict | None:
    """The first notice of an upcoming occurrence, as the inbox should deliver it
    at its trigger time: the envelope a run then would post, plus `deliver`.
    None when it's further ahead than the inbox schedules."""
    deliver = _as_datetime(trigger_date)
    if deliver - NOW > SCHEDULE_HORIZON:
        return None
    early = deliver < _as_datetime(next_date)
    envelope = inbox_envelope(INBOX, reminder.name, reminder.desc, due=next_date,
                              key=occurrence_key(reminder_id, next_date),
                              priority=notice_priority(reminder, early, False), link=reminder.link,
                              tags=notice_tags(reminder, early, False), feedback=INBOX['feedback'])
    envelope['deliver'] = deliver.astimezone(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    digest = hashlib.sha256(json.dumps([INBOX['channel'], envelope], sort_keys=True).encode())
    return {'envelope': envelope, 'deliver': deliver.isoformat(), 'hash': digest.hexdigest()[:32],
            'path': source, 'channel': INBOX['channel']}

def delivered_by_schedule(key: str) -> datetime.datetime | None:
    """When the inbox delivered (or is delivering) this notice for us, if it did."""
    entry = SCHEDULED.get(key)
    if not entry:
        return None
    deliver = datetime.datetime.fromisoformat(entry['deliver'])
    return deliver if deliver <= NOW else None

def sync_schedule(plan: dict, unsure: set) -> None:
    """Make the inbox's scheduled notices match `plan`: cancel what's no longer
    planned and post what's new or changed, soonest first. Entries from a file in
    `unsure` (unreadable, or with an entry skipped) are never cancelled, as their
    reminders may only look gone. Updates SCHEDULED as it goes."""
    for key, entry in sorted(SCHEDULED.items()):
        if key in plan:
            continue
        if datetime.datetime.fromisoformat(entry['deliver']) <= NOW:
            del SCHEDULED[key]  # delivered; nothing left to cancel
            continue
        if entry.get('path') in unsure:
            continue
        channel = urllib.parse.quote(entry.get('channel') or INBOX['channel'])
        inbox_request(INBOX, f"/{channel}?key={urllib.parse.quote(key)}", method='DELETE')
        del SCHEDULED[key]
    posts = 0
    for key, entry in sorted(plan.items(), key=lambda item: item[1]['deliver']):
        if SCHEDULED.get(key, {}).get('hash') == entry['hash']:
            continue
        if posts == SCHEDULE_PER_RUN:
            break  # the rest go on the next run
        inbox_request(INBOX, f"/{urllib.parse.quote(entry['channel'])}", entry['envelope'])
        SCHEDULED[key] = {k: entry[k] for k in ('deliver', 'hash', 'path', 'channel')}
        posts += 1

def _clamp_date(year: int, month: int, day: int) -> datetime.date:
    return datetime.date(year, month, min(day, calendar.monthrange(year, month)[1]))

def _fixed_target(reminder: 'Reminder'):
    """Target date for fixed-schedule triggers (weekly/monthly/yearly), or None.
    The model has already validated the weekday/yearly format and monthly range."""
    if reminder.weekly:
        delta = (WEEKDAYS[reminder.weekly] - TODAY.weekday()) % 7
        if delta >= 5:  # occurrence was 1-2 days ago, still within the late window
            delta -= 7
        return TODAY + datetime.timedelta(days=delta)

    if reminder.monthly is None and not reminder.yearly:
        return None

    # The earliest eligible occurrence can fall in the previous month or year.
    start = TODAY - datetime.timedelta(days=7)
    if reminder.monthly is not None:
        day = reminder.monthly
        target_date = _clamp_date(start.year, start.month, day)
        if target_date < start:
            following = start + relativedelta(months=1)
            target_date = _clamp_date(following.year, following.month, day)
        return target_date

    month, day = map(int, reminder.yearly.split('-'))
    target_date = _clamp_date(start.year, month, day)
    if target_date < start:
        target_date = _clamp_date(start.year + 1, month, day)
    return target_date

def is_fixed_schedule(reminder: 'Reminder') -> bool:
    return any(getattr(reminder, k) is not None for k in ('weekly', 'monthly', 'yearly'))

def get_trigger_date(reminder: 'Reminder'):
    target_date = _fixed_target(reminder)
    if target_date is not None:
        trigger_date = target_date
        if reminder.early:
            trigger_date = target_date - parse_freq(reminder.early)
        return trigger_date, target_date

    if reminder.next is not None:
        next_date = reminder.next
    elif reminder.last is not None:  # model guarantees freq is present
        next_date = calc_next_date(reminder.last, reminder.freq)
    else:
        return None, None
    trigger_date = next_date
    if reminder.early:
        trigger_date = _as_datetime(next_date) - parse_freq(reminder.early)
    return trigger_date, next_date

def notice_priority(reminder: 'Reminder', early: bool, late: bool) -> int | None:
    """A notice's priority (1-5): the reminder's own, else the inbox default, else
    3. An early notice is quiet (at most 2); a late re-notification is one step
    louder. None when nothing sets or adjusts it, leaving the notifier's default."""
    if reminder.priority is None and not (early or late):
        return None
    base = reminder.priority or (INBOX or {}).get('priority') or 3
    if early:
        return min(base, 2)
    if late:
        return min(base + 1, 5)
    return base

def schedule_kind(reminder: 'Reminder') -> str:
    if reminder.next is not None:
        return 'once'
    if reminder.last is not None:
        return 'recurring'
    return next(k for k in ('weekly', 'monthly', 'yearly') if getattr(reminder, k) is not None)

def notice_tags(reminder: 'Reminder', early: bool, late: bool) -> dict:
    """The inbox's tag groups: `state` and `schedule` to filter the channel by,
    and the reminder's own tags in no group."""
    tags = {
        'state': ['early' if early else 'late' if late else 'due'],
        'schedule': [schedule_kind(reminder)],
    }
    if reminder.tags:
        tags[''] = list(reminder.tags)
    return tags

def check_reminder(reminder: 'Reminder', state: dict, seen: dict,
                   plan: dict | None = None, source: str = '') -> None:
    """Notify a reminder that is due. With a `plan`, an upcoming one's first
    notice goes in it instead, for the inbox to deliver (see sync_schedule)."""
    name = reminder.name
    reminder_id = slugify(name)
    if reminder_id in seen:
        warn(f"{seen[reminder_id]!r} and {name!r} share the id '{reminder_id}' and will share notification state")
    seen[reminder_id] = name

    trigger_date, next_date = get_trigger_date(reminder)
    if trigger_date is None:
        return

    entry = state.get(reminder_id)
    target_date = str(next_date)
    if entry and entry.get('done') and entry['target_date'] == target_date:
        return
    key = occurrence_key(reminder_id, next_date)
    if _as_datetime(trigger_date) > NOW:
        if plan is not None:
            notice = plan_notice(reminder, reminder_id, trigger_date, next_date, source)
            if notice:
                plan[key] = notice
        return

    delivered = delivered_by_schedule(key)
    if delivered and not (entry and entry['target_date'] == target_date):
        # The inbox sent the first notice on time; carry on from there.
        state[reminder_id] = {'last_notified': delivered, 'target_date': target_date}
        return
    if is_fixed_schedule(reminder):
        if entry and entry['target_date'] == target_date:
            return
    elif entry and entry['last_notified'] + calc_cooldown(reminder) > NOW:
        return

    is_early = NOW < _as_datetime(next_date)
    is_late = bool(entry and entry['target_date'] == target_date) and not is_early
    send_notification(name, reminder.desc, due=next_date, late=is_late, key=key,
                      priority=notice_priority(reminder, is_early, is_late),
                      link=reminder.link, tags=notice_tags(reminder, is_early, is_late),
                      ask_done=True)
    state[reminder_id] = {'last_notified': NOW, 'target_date': target_date}

def check_reminders(reminders: list, state: dict, seen: dict, source: str,
                    plan: dict | None = None) -> None:
    for reminder in reminders:
        try:
            check_reminder(reminder, state, seen, plan, source)
        except InboxError:
            raise  # a delivery failure ends the run; main() saves what was sent
        except Exception as e:
            warn(f"skipping {reminder.name!r} in {source}: {e}")

def report_file_error(path: str, error: Exception, state: dict) -> None:
    warn(f"cannot read {path}: {error}")
    key = f"_error:{path}"
    entry = state.get(key)
    if entry and entry['last_notified'] + relativedelta(days=1) > NOW:
        return
    send_notification("Reminders: file error", f"{path}: {error}", level='error',
                      key=message_key('reminders-file', path))
    state[key] = {'last_notified': NOW, 'target_date': ''}

def report_skipped(path: str, problems: list, state: dict, seen: dict) -> None:
    """Notify about a file's invalid entries: again when they change, else at
    most once a day until fixed."""
    key = f"_invalid:{path}"
    digest = hashlib.sha256('\n'.join(problems).encode()).hexdigest()[:16]
    seen[key] = True
    entry = state.get(key)
    if entry and entry['target_date'] == digest and entry['last_notified'] + relativedelta(days=1) > NOW:
        return
    lines = [p.replace(f" in {path}:", ":").removeprefix("skipping ") for p in problems]
    title = "Reminders: invalid entry" if len(problems) == 1 else f"Reminders: {len(problems)} invalid entries"
    send_notification(title, '\n'.join(lines) + f"\n\nSkipped in {path}", level='error',
                      key=message_key('reminders-entries', path))
    state[key] = {'last_notified': NOW, 'target_date': digest}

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
                trigger_date, next_date = get_trigger_date(reminder)
            except Exception as e:
                warn(f"skipping {reminder.name!r} in {full_path}: {e}")
                continue
            if trigger_date is None:
                continue
            entry = {
                'name': reminder.name,
                'desc': reminder.desc or '',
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
    raise LookupError(f"could not locate {name!r} in {file_path}")

def apply_done(reminder: 'Reminder', file_path: str, when: datetime.datetime, state: dict) -> str:
    """Complete a reminder as of `when`: bump a recurring one's `last` in its
    file, or mark the current occurrence of another done in `state`. Returns
    what was done. Raises LookupError when the entry can't be found."""
    name = reminder.name
    if reminder.freq:
        freq = reminder.freq.strip()
        if freq.endswith('h'):
            new_last = when.strftime('%Y-%m-%dT%H:%M:%S')
            next_due = calc_next_date(when, freq)
        else:
            new_last = when.date().isoformat()
            next_due = calc_next_date(when.date(), freq)
        bump_last(file_path, name, new_last)
        return f"{name}: last → {new_last} (next due {next_due})"

    _, next_date = get_trigger_date(reminder)
    if next_date is None:
        raise LookupError(f"{name!r} has no schedule to complete")
    state[slugify(name)] = {'last_notified': NOW, 'target_date': str(next_date), 'done': True}
    if reminder.next is not None:
        return f"{name}: silenced; remove the entry from {file_path} when convenient"
    return f"{name}: done for {next_date}"

def complete_reminder(reminder: 'Reminder', file_path: str) -> None:
    state = load_state()
    try:
        message = apply_done(reminder, file_path, NOW, state)
    except LookupError as e:
        sys.exit(f"reminders: {e}")
    save_state(state)
    print(message)

def collect_reminders(config: dict) -> list:
    """All (reminder, path) pairs that loaded and validated cleanly."""
    found = []
    for path in config['paths']:
        full_path = os.path.expanduser(path)
        try:
            reminders = read_reminders(full_path)
        except (OSError, yaml.YAMLError) as e:
            warn(f"cannot read {full_path}: {e}")
            continue
        for reminder in reminders:
            found.append((reminder, full_path))
    return found

def mark_done(config: dict, query: str) -> None:
    slug = slugify(query)
    for reminder, path in collect_reminders(config):
        if slugify(reminder.name) == slug:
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
            warn(f"skipping {reminder.name!r} in {path}: {e}")
            continue
        candidates.append((reminder, path, trigger_date, next_date))
    if not candidates:
        sys.exit("reminders: no reminders found")

    far_future = datetime.datetime.max
    candidates.sort(key=lambda c: _as_datetime(c[2]) if c[2] is not None else far_future)

    console = Console()
    has_desc = any(reminder.desc for reminder, _, _, _ in candidates)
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
        row = [str(i), date_cell, reminder.name]
        if has_desc:
            row.append(reminder.desc or '')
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

UNITS_DIR = Path(os.getenv("XDG_CONFIG_HOME", Path.home() / ".config"), "systemd/user")
UNIT_MARK = '# Written by `reminders install-units`, which rewrites or removes it.'
UNIT_NAMES = ('reminders.service', 'reminders.timer', 'reminders.path')

def own_command() -> list[str]:
    """How systemd should start this reminders: the script it was run as."""
    script = sys.argv[0]
    if os.sep not in script:
        script = shutil.which(script) or script
    script = Path(script).absolute()
    if script.suffix == '.py':
        return [sys.executable, str(script)]
    return [str(script)]

def _exec_arg(arg: str) -> str:
    arg = arg.replace('%', '%%').replace('$', '$$')
    if re.search(r'[\s"\'\\;]', arg):
        arg = '"' + arg.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return arg

def unit_files(command: list[str], watched: list[Path]) -> dict:
    exec_start = ' '.join(_exec_arg(a) for a in command)
    path_lines = ''.join(f"PathChanged={str(p).replace('%', '%%')}\n" for p in watched)
    return {
        'reminders.service': f'''{UNIT_MARK}
[Unit]
Description=Reminders: send the reminders that are due

[Service]
Type=oneshot
ExecStart={exec_start}
''',
        'reminders.timer': f'''{UNIT_MARK}
[Unit]
Description=Reminders: check hourly

[Timer]
OnCalendar=hourly
Persistent=true
Unit=reminders.service

[Install]
WantedBy=timers.target
''',
        'reminders.path': f'''{UNIT_MARK}
[Unit]
Description=Reminders: run when a reminder file or the config changes

[Path]
{path_lines}Unit=reminders.service

[Install]
WantedBy=paths.target
''',
    }

def systemctl(*args: str) -> bool:
    if shutil.which('systemctl') is None:
        return False
    return subprocess.run(['systemctl', '--user', *args]).returncode == 0

def _ours(path: Path) -> bool:
    return UNIT_MARK in path.read_text()

def install_units(command: list[str], watched: list[Path]) -> None:
    files = unit_files(command, watched)
    for name in files:
        path = UNITS_DIR / name
        if path.exists() and not _ours(path):
            sys.exit(f"reminders: {path} was not written by install-units; move it away first")
    UNITS_DIR.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (UNITS_DIR / name).write_text(text)
        print(f"wrote {UNITS_DIR / name}")
    if not (systemctl('daemon-reload') and systemctl('enable', '--now', 'reminders.timer', 'reminders.path')):
        sys.exit("reminders: could not enable the units; run "
                 "`systemctl --user enable --now reminders.timer reminders.path`")
    print("enabled reminders.timer and reminders.path")

def remove_units() -> None:
    ours = []
    for name in UNIT_NAMES:
        path = UNITS_DIR / name
        if not path.exists():
            continue
        if _ours(path):
            ours.append(path)
        else:
            warn(f"leaving {path}: not written by install-units")
    if not ours:
        print("no units to remove")
        return
    enabled = [p.name for p in ours if p.suffix != '.service']
    if enabled:
        systemctl('disable', '--now', *enabled)
    for path in ours:
        path.unlink()
        print(f"removed {path}")
    systemctl('daemon-reload')

def main():
    global DAY_START, INBOX, SCHEDULED
    parser = argparse.ArgumentParser(description="Trigger notifications for reminders.")
    parser.add_argument('--summary', action='store_true', help="Pretty-print a summary of all reminders.")
    parser.add_argument('--config', metavar='PATH', help="Use an alternate config file.")
    subparsers = parser.add_subparsers(dest='command')
    done_parser = subparsers.add_parser('done', help="Mark a reminder as completed (bumps its `last` to today).")
    done_parser.add_argument('name', nargs='?', help="Reminder name (or its slug); omit to pick from a menu.")
    units_parser = subparsers.add_parser('install-units', help="Install and enable systemd user units: hourly runs, and a run whenever a reminder file changes.")
    units_parser.add_argument('--remove', action='store_true', help="Disable and remove the units instead.")
    args = parser.parse_args()

    if args.command == 'install-units' and args.remove:
        remove_units()
        return

    config_file = Path(args.config).expanduser() if args.config else CONFIG_FILE
    if not config_file.is_file():
        if args.config:
            fatal(f"config not found: {config_file}")
        create_config(config_file)

    try:
        config = load_config(config_file)
    except yaml.YAMLError as e:
        fatal(f"invalid config {config_file}: {e}")
    if not config or not config.get('paths'):
        fatal(f"no paths configured in {config_file}")

    day_start = config.get('day_start', 0) or 0  # treat `day_start:` (null) as 0
    if isinstance(day_start, bool) or not isinstance(day_start, int) or not 0 <= day_start <= 23:
        fatal(f"day_start must be an integer hour 0-23, got {day_start!r}")
    DAY_START = day_start

    if args.command == 'install-units':
        command = own_command()
        if args.config:
            command += ['--config', str(config_file.absolute())]
        watched = [Path(os.path.expanduser(p)).absolute() for p in config['paths']]
        install_units(command, list(dict.fromkeys(watched + [config_file.absolute()])))
        return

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

    try:
        INBOX = load_inbox(config)
    except ValueError as e:
        fatal(str(e))
    if INBOX is None and shutil.which('notify-send') is None:
        fatal("notify-send not found (install libnotify, or configure an inbox)")

    state = load_state()
    seen = {}
    SCHEDULED = load_scheduled() if INBOX else {}
    # With scheduling off, an empty plan cancels whatever is still waiting.
    plan = {} if INBOX and (INBOX['schedule'] or SCHEDULED) else None
    unsure = set()

    try:
        if INBOX and INBOX['feedback']:
            sync_feedback(config, state)
        for path in config['paths']:
            full_path = os.path.expanduser(path)
            try:
                warned = len(WARNINGS)
                reminders = read_reminders(full_path)
            except (OSError, yaml.YAMLError) as e:
                unsure.add(full_path)
                report_file_error(full_path, e, state)
                continue
            if len(WARNINGS) > warned:
                unsure.add(full_path)  # an entry was skipped
                report_skipped(full_path, WARNINGS[warned:], state, seen)
            check_reminders(reminders, state, seen, full_path,
                            plan if INBOX and INBOX['schedule'] else None)
        if plan is not None:
            sync_schedule(plan, unsure)
    except InboxError as e:
        # Keep what was delivered; the rest is retried on the next run.
        save_state(state)
        if INBOX:
            save_scheduled(SCHEDULED)
        if e.transient:
            sys.exit(f"reminders: {e}")
        fatal(str(e))

    prune_state(state, seen)
    save_state(state)
    if INBOX:
        save_scheduled(SCHEDULED)

if __name__ == "__main__":
    main()
