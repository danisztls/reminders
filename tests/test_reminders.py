import datetime
import io
import json
import time
import types

import pytest
import yaml
from dateutil.relativedelta import relativedelta

import reminders as r


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.setattr(r, 'WARNINGS', [])
    monkeypatch.setattr(r, 'DATA_DIR', tmp_path / 'data')
    monkeypatch.setattr(r, 'STATE_FILE', tmp_path / 'data' / 'state.json')
    monkeypatch.setattr(r, 'INBOX', None)
    monkeypatch.setattr(r, 'SCHEDULED', {})


def freeze(monkeypatch, today: datetime.date, hour: int = 12):
    monkeypatch.setattr(r, 'TODAY', today)
    monkeypatch.setattr(r, 'NOW', datetime.datetime(today.year, today.month, today.day, hour, 0))


class Sent(list):
    """Desktop notifications as (summary, body), with their urgencies alongside."""
    def __init__(self):
        super().__init__()
        self.urgencies = []


@pytest.fixture
def notifications(monkeypatch):
    sent = Sent()

    def notify(summary, body, urgency=None):
        sent.append((summary, body))
        sent.urgencies.append(urgency)

    monkeypatch.setattr(r, 'notify_desktop', notify)
    return sent


# --- parse_freq / _freq_to_days / calc_cooldown ---

@pytest.mark.parametrize('freq,expected', [
    ('4h', relativedelta(hours=4)),
    ('3d', relativedelta(days=3)),
    ('2w', relativedelta(weeks=2)),
    ('6m', relativedelta(months=6)),
    ('1y', relativedelta(years=1)),
])
def test_parse_freq(freq, expected):
    assert r.parse_freq(freq) == expected


def test_parse_freq_unknown_unit():
    with pytest.raises(ValueError):
        r.parse_freq('3x')


def test_parse_freq_missing_value():
    with pytest.raises(ValueError):
        r.parse_freq('h')


@pytest.mark.parametrize('freq,days', [
    ('12h', 0.5), ('3d', 3), ('2w', 14), ('6m', 180), ('1y', 365),
])
def test_freq_to_days(freq, days):
    assert r._freq_to_days(freq) == days


@pytest.mark.parametrize('reminder,cooldown', [
    (r.Reminder(name='x', last=datetime.date(2026, 1, 1), freq='4h'), relativedelta(hours=1)),
    (r.Reminder(name='x', last=datetime.date(2026, 1, 1), freq='3d'), relativedelta(days=1)),
    (r.Reminder(name='x', last=datetime.date(2026, 1, 1), freq='2w'), relativedelta(weeks=1)),
    (r.Reminder(name='x', last=datetime.date(2026, 1, 1), freq='6m'), relativedelta(months=1)),
    (r.Reminder(name='x', next=datetime.datetime(2026, 6, 15, 9, 0)), relativedelta(hours=1)),
    (r.Reminder(name='x', next=datetime.date(2026, 6, 15)), relativedelta(days=1)),
])
def test_calc_cooldown(reminder, cooldown):
    assert r.calc_cooldown(reminder) == cooldown


# --- date clamping (leap day, short months) ---

@pytest.mark.parametrize('ymd,expected', [
    ((2026, 2, 29), datetime.date(2026, 2, 28)),
    ((2024, 2, 29), datetime.date(2024, 2, 29)),
    ((2026, 6, 31), datetime.date(2026, 6, 30)),
    ((2026, 6, 15), datetime.date(2026, 6, 15)),
])
def test_clamp_date(ymd, expected):
    assert r._clamp_date(*ymd) == expected


def test_yearly_leap_day_on_common_year(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 3, 1))
    _, target = r.get_trigger_date(r.Reminder(name='x', yearly='02-29'))
    assert target == datetime.date(2026, 2, 28)


def test_yearly_advances_after_late_window(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    _, target = r.get_trigger_date(r.Reminder(name='x', yearly='02-29'))
    assert target == datetime.date(2027, 2, 28)


def test_monthly_clamps_to_short_month(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 2, 15))
    _, target = r.get_trigger_date(r.Reminder(name='x', monthly='31'))
    assert target == datetime.date(2026, 2, 28)


def test_monthly_advances_after_late_window(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    _, target = r.get_trigger_date(r.Reminder(name='x', monthly='1'))
    assert target == datetime.date(2026, 7, 1)


def test_monthly_december_advances_to_january(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 12, 20))
    _, target = r.get_trigger_date(r.Reminder(name='x', monthly='5'))
    assert target == datetime.date(2027, 1, 5)


@pytest.mark.parametrize('schedule,previous,upcoming', [
    ({'monthly': 31}, datetime.date(2026, 2, 28), datetime.date(2026, 3, 31)),
    ({'monthly': 31}, datetime.date(2028, 2, 29), datetime.date(2028, 3, 31)),
    ({'monthly': 30}, datetime.date(2026, 12, 30), datetime.date(2027, 1, 30)),
    ({'yearly': '12-31'}, datetime.date(2026, 12, 31), datetime.date(2027, 12, 31)),
])
def test_late_window_crosses_calendar_boundaries(monkeypatch, schedule, previous, upcoming):
    reminder = r.Reminder(name='x', **schedule)
    freeze(monkeypatch, previous + datetime.timedelta(days=7))
    assert r.get_trigger_date(reminder) == (previous, previous)
    freeze(monkeypatch, previous + datetime.timedelta(days=8))
    assert r.get_trigger_date(reminder) == (upcoming, upcoming)


def test_done_in_january_only_silences_last_december(monkeypatch, notifications):
    reminder = r.Reminder(name='Renew', yearly='12-31')
    state = {}
    freeze(monkeypatch, datetime.date(2027, 1, 1))
    r.apply_done(reminder, 'test', r.NOW, state)
    assert state['renew']['target_date'] == '2026-12-31'
    r.check_reminders([reminder], state, {}, 'test')
    assert not notifications

    freeze(monkeypatch, datetime.date(2027, 12, 31))
    r.check_reminders([reminder], state, {}, 'test')
    assert len(notifications) == 1


# --- weekly trigger ---

def weekday_name(date: datetime.date) -> str:
    return r._DAY_NAMES[date.weekday()]


def test_weekly_fires_today(monkeypatch):
    today = datetime.date(2026, 6, 11)
    freeze(monkeypatch, today)
    trigger, target = r.get_trigger_date(r.Reminder(name='x', weekly=weekday_name(today)))
    assert target == today
    assert trigger == today


def test_weekly_late_window(monkeypatch):
    today = datetime.date(2026, 6, 11)
    freeze(monkeypatch, today)
    yesterday = today - datetime.timedelta(days=1)
    _, target = r.get_trigger_date(r.Reminder(name='x', weekly=weekday_name(yesterday)))
    assert target == yesterday


def test_weekly_upcoming(monkeypatch):
    today = datetime.date(2026, 6, 11)
    freeze(monkeypatch, today)
    past = today - datetime.timedelta(days=3)
    _, target = r.get_trigger_date(r.Reminder(name='x', weekly=weekday_name(past)))
    assert target == today + datetime.timedelta(days=4)


def test_weekly_accepts_short_names(monkeypatch):
    today = datetime.date(2026, 6, 11)
    freeze(monkeypatch, today)
    _, target = r.get_trigger_date(r.Reminder(name='x', weekly=weekday_name(today)[:3].upper()))
    assert target == today


def test_weekly_unknown_day_raises():
    with pytest.raises(r.ValidationError):
        r.Reminder(name='x', weekly='someday')


# --- get_trigger_date ---

def test_next_only(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    next_date = datetime.date(2026, 6, 15)
    trigger, target = r.get_trigger_date(r.Reminder(name='x', next=next_date))
    assert (trigger, target) == (next_date, next_date)


def test_next_with_early(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    trigger, target = r.get_trigger_date(r.Reminder(name='x', next=datetime.date(2026, 6, 15), early='3d'))
    assert trigger == datetime.datetime(2026, 6, 12)
    assert target == datetime.date(2026, 6, 15)


def test_last_plus_freq(monkeypatch):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    _, target = r.get_trigger_date(r.Reminder(name='x', last=datetime.date(2026, 6, 1), freq='1w'))
    assert target == datetime.date(2026, 6, 8)


def test_last_without_freq_raises():
    with pytest.raises(r.ValidationError):
        r.Reminder(name='x', last=datetime.date(2026, 6, 1))


def test_no_trigger_raises():
    with pytest.raises(r.ValidationError):
        r.Reminder(name='x')


# --- day_start ---

def test_as_datetime_uses_day_start(monkeypatch):
    monkeypatch.setattr(r, 'DAY_START', 6)
    assert r._as_datetime(datetime.date(2026, 7, 1)) == datetime.datetime(2026, 7, 1, 6)
    # an explicit datetime passes through untouched, ignoring DAY_START
    dt = datetime.datetime(2026, 7, 1, 0, 0)
    assert r._as_datetime(dt) == dt


def test_date_only_waits_for_day_start(monkeypatch, notifications):
    monkeypatch.setattr(r, 'DAY_START', 6)
    freeze(monkeypatch, datetime.date(2026, 7, 1), hour=1)  # past midnight, before 06:00
    r.check_reminders([r.Reminder(name='X', next=datetime.date(2026, 7, 1))], {}, {}, 'test')
    assert notifications == []


def test_date_only_fires_after_day_start(monkeypatch, notifications):
    monkeypatch.setattr(r, 'DAY_START', 6)
    freeze(monkeypatch, datetime.date(2026, 7, 1), hour=7)  # day has really begun
    r.check_reminders([r.Reminder(name='X', next=datetime.date(2026, 7, 1))], {}, {}, 'test')
    assert notifications == [('X', '2026-07-01')]


def test_timed_next_bypasses_day_start(monkeypatch, notifications):
    monkeypatch.setattr(r, 'DAY_START', 6)
    freeze(monkeypatch, datetime.date(2026, 7, 1), hour=1)
    r.check_reminders([r.Reminder(name='X', next=datetime.datetime(2026, 7, 1, 0, 0))], {}, {}, 'test')
    assert notifications == [('X', '2026-07-01 00:00:00')]


def test_early_composes_with_day_start(monkeypatch):
    monkeypatch.setattr(r, 'DAY_START', 6)
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    trigger, target = r.get_trigger_date(r.Reminder(name='X', next=datetime.date(2026, 7, 1), early='3d'))
    assert trigger == datetime.datetime(2026, 6, 28, 6)
    assert target == datetime.date(2026, 7, 1)


# --- check_reminders ---

def test_overdue_fires_and_sets_state(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state, seen = {}, {}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, seen, 'test')
    assert notifications == [('Dentist', '2026-06-10')]
    assert state['dentist']['target_date'] == '2026-06-10'


def test_future_does_not_fire(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 20))], {}, {}, 'test')
    assert notifications == []


def test_cooldown_suppresses_refire(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(hours=2),
                         'target_date': '2026-06-10', 'done': False}}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    assert notifications == []


def test_refire_after_cooldown_is_tagged_late(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(days=2),
                         'target_date': '2026-06-10', 'done': False}}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    assert notifications == [('Dentist', '2026-06-10 [LATE]')]


def test_fixed_schedule_fires_once_per_occurrence(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'rent': {'last_notified': r.NOW - datetime.timedelta(days=5),
                      'target_date': '2026-06-11', 'done': False}}
    r.check_reminders([r.Reminder(name='Rent', monthly='11')], state, {}, 'test')
    assert notifications == []


def test_done_flag_suppresses(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(days=2),
                         'target_date': '2026-06-10', 'done': True}}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    assert notifications == []


def test_bad_entry_does_not_block_others(monkeypatch, notifications, tmp_path):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(
        '- desc: "no name"\n'
        '- name: "Broken"\n'
        '  last: 2026-06-01\n'
        '- name: "Works"\n'
        '  next: 2026-06-10\n'
    )
    reminders = r.read_reminders(str(path))
    r.check_reminders(reminders, {}, {}, str(path))
    assert [s for s, _ in notifications] == ['Works']
    assert len(r.WARNINGS) == 2


def test_duplicate_names_warn(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    reminders = [r.Reminder(name='Same', next=datetime.date(2027, 1, 1)),
                 r.Reminder(name='Same', next=datetime.date(2027, 1, 1))]
    r.check_reminders(reminders, {}, {}, 'test')
    assert len(r.WARNINGS) == 1


# --- fatal / automated-run notification ---

def test_fatal_notifies_when_automated(monkeypatch, notifications):
    monkeypatch.setenv('INVOCATION_ID', 'abc')  # masquerade as a systemd unit
    monkeypatch.setattr(r.shutil, 'which', lambda _: '/usr/bin/notify-send')
    with pytest.raises(SystemExit):
        r.fatal('invalid config')
    assert notifications == [('Reminders: error', 'invalid config')]


def test_fatal_silent_when_interactive(monkeypatch, notifications):
    monkeypatch.delenv('INVOCATION_ID', raising=False)
    monkeypatch.delenv('JOURNAL_STREAM', raising=False)
    monkeypatch.setattr(r.sys.stderr, 'isatty', lambda: True)
    monkeypatch.setattr(r.shutil, 'which', lambda _: '/usr/bin/notify-send')
    with pytest.raises(SystemExit):
        r.fatal('invalid config')
    assert notifications == []


def test_fatal_no_notifier_just_exits(monkeypatch, notifications):
    monkeypatch.setenv('INVOCATION_ID', 'abc')
    monkeypatch.setattr(r.shutil, 'which', lambda _: None)
    with pytest.raises(SystemExit):
        r.fatal('notify-send not found')
    assert notifications == []


# --- file reading ---

def test_read_reminders_empty_file(tmp_path):
    path = tmp_path / 'empty.yaml'
    path.write_text('')
    assert r.read_reminders(str(path)) == []


def test_read_reminders_non_list(tmp_path):
    path = tmp_path / 'bad.yaml'
    path.write_text('key: value')
    with pytest.raises(yaml.YAMLError):
        r.read_reminders(str(path))


def test_read_reminders_missing_file(tmp_path):
    with pytest.raises(OSError):
        r.read_reminders(str(tmp_path / 'nope.yaml'))


# --- state ---

def test_state_roundtrip(monkeypatch):
    now = datetime.datetime(2026, 6, 11, 12, 0)
    state = {'a': {'last_notified': now, 'target_date': '2026-06-10', 'done': True}}
    r.save_state(state)
    assert r.load_state() == state


def test_prune_removes_stale_entries():
    now = datetime.datetime(2026, 6, 11, 12, 0)
    state = {
        'kept': {'last_notified': now, 'target_date': '', 'done': False},
        'stale': {'last_notified': now, 'target_date': '', 'done': False},
        '_error:/old/path.yaml': {'last_notified': now, 'target_date': '', 'done': False},
    }
    r.prune_state(state, {'kept': 'Kept'})
    assert list(state) == ['kept']


def test_prune_skipped_after_warnings():
    r.warn('something failed')
    now = datetime.datetime(2026, 6, 11, 12, 0)
    state = {'stale': {'last_notified': now, 'target_date': '', 'done': False}}
    r.prune_state(state, {})
    assert 'stale' in state


# --- done / bump_last ---

SAMPLE = '''\
# my reminders

# water often
- name: "Water the plants"
  last: 2026-04-28
  freq: 1w

- name: "Other task"
  last: 2026-01-01
  freq: 1m
'''


def test_bump_last_rewrites_only_target_entry(tmp_path):
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    r.bump_last(str(path), 'Water the plants', '2026-06-11')
    content = path.read_text()
    assert '  last: 2026-06-11\n' in content
    assert 'last: 2026-01-01' in content
    assert '# my reminders' in content
    assert '# water often' in content


def test_bump_last_inserts_when_missing(tmp_path):
    path = tmp_path / 'reminders.yaml'
    path.write_text('- name: "New habit"\n  freq: 1w\n')
    r.bump_last(str(path), 'New habit', '2026-06-11')
    parsed = yaml.safe_load(path.read_text())
    assert parsed[0]['last'] == datetime.date(2026, 6, 11)


def test_mark_done_bumps_recurring(monkeypatch, tmp_path, capsys):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    r.mark_done({'paths': [str(path)]}, 'water the plants')
    parsed = yaml.safe_load(path.read_text())
    assert parsed[0]['last'] == datetime.date(2026, 6, 11)
    assert 'next due 2026-06-18' in capsys.readouterr().out


def test_mark_done_silences_one_time(monkeypatch, tmp_path, capsys):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text('- name: "Dentist"\n  next: 2026-06-10\n')
    r.mark_done({'paths': [str(path)]}, 'Dentist')
    state = r.load_state()
    assert state['dentist']['done'] is True
    assert state['dentist']['target_date'] == '2026-06-10'


def test_mark_done_unknown_exits(monkeypatch, tmp_path):
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    with pytest.raises(SystemExit):
        r.mark_done({'paths': [str(path)]}, 'nope')


# --- selection menu ---

MENU_SAMPLE = '''\
- name: "Far future"
  next: 2026-12-25

- name: "Overdue"
  next: 2026-06-01

- desc: "nameless, skipped"

- name: "Soonish"
  next: 2026-06-14
'''


def test_collect_reminders_skips_bad(tmp_path):
    good = tmp_path / 'good.yaml'
    good.write_text(MENU_SAMPLE)
    bad = tmp_path / 'bad.yaml'
    bad.write_text('key: not a list')
    found = r.collect_reminders({'paths': [str(good), str(bad), str(tmp_path / 'missing.yaml')]})
    assert [rem.name for rem, _ in found] == ['Far future', 'Overdue', 'Soonish']
    # nameless entry in good.yaml + unreadable bad.yaml + missing.yaml
    assert len(r.WARNINGS) == 3


def test_select_reminder_sorts_soonest_first(monkeypatch, tmp_path, capsys):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(MENU_SAMPLE)
    monkeypatch.setattr('builtins.input', lambda prompt='': '1')
    reminder, source = r.select_reminder({'paths': [str(path)]})
    assert reminder.name == 'Overdue'
    assert source == str(path)
    out = capsys.readouterr().out
    assert out.index('Overdue') < out.index('Soonish') < out.index('Far future')


def test_select_reminder_picks_by_number(monkeypatch, tmp_path):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(MENU_SAMPLE)
    monkeypatch.setattr('builtins.input', lambda prompt='': '3')
    reminder, _ = r.select_reminder({'paths': [str(path)]})
    assert reminder.name == 'Far future'


@pytest.mark.parametrize('choice', ['0', '4', 'x'])
def test_select_reminder_rejects_invalid(monkeypatch, tmp_path, choice):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(MENU_SAMPLE)
    monkeypatch.setattr('builtins.input', lambda prompt='': choice)
    with pytest.raises(SystemExit):
        r.select_reminder({'paths': [str(path)]})


def test_select_reminder_empty_input_aborts(monkeypatch, tmp_path):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text(MENU_SAMPLE)
    monkeypatch.setattr('builtins.input', lambda prompt='': '')
    with pytest.raises(SystemExit):
        r.select_reminder({'paths': [str(path)]})


def test_select_reminder_no_reminders_exits(monkeypatch, tmp_path):
    path = tmp_path / 'empty.yaml'
    path.write_text('')
    with pytest.raises(SystemExit):
        r.select_reminder({'paths': [str(path)]})


# --- inbox ---

INBOX = {'url': 'https://inbox.example', 'token': 'inb_test', 'channel': 'reminders',
         'error_channel': 'ops', 'priority': None, 'feedback': True, 'schedule': True}


class FakeResponse:
    def __init__(self, body: dict):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


class Posts(list):
    """POSTs to the fake inbox; `pages` are its answers to GET /feedback, in turn,
    `reads` the URLs those GETs asked for, and `deletes` the URLs of DELETEs."""
    def __init__(self):
        super().__init__()
        self.pages = []
        self.reads = []
        self.deletes = []


@pytest.fixture
def posts(monkeypatch):
    """Route notifications to a fake inbox and capture each request."""
    sent = Posts()

    def urlopen(request, timeout):
        if request.get_method() == 'GET':
            sent.reads.append(request.full_url)
            return FakeResponse(sent.pages.pop(0) if sent.pages else {'feedback': [], 'more': False})
        if request.get_method() == 'DELETE':
            sent.deletes.append(request.full_url)
            return FakeResponse({'cancelled': 1})
        sent.append({'url': request.full_url, 'auth': request.get_header('Authorization'),
                     'envelope': json.loads(request.data)})
        return FakeResponse({'id': '01x', 'channel': 'reminders'})

    monkeypatch.setattr(r, 'INBOX', dict(INBOX))
    monkeypatch.setattr(r.urllib.request, 'urlopen', urlopen)
    return sent


def failing_urlopen(error):
    def urlopen(request, timeout):
        raise error
    return urlopen


def http_error(code, body=b''):
    return r.urllib.error.HTTPError('https://inbox.example/reminders', code, 'x', {}, io.BytesIO(body))


def test_load_inbox_absent_means_desktop():
    assert r.load_inbox({'paths': []}) is None


def test_load_inbox_defaults_and_env(monkeypatch):
    monkeypatch.setenv('INBOX_URL', 'https://inbox.example/')
    monkeypatch.setenv('INBOX_TOKEN', 'inb_env')
    assert r.load_inbox({'inbox': {}}) == {
        'url': 'https://inbox.example', 'token': 'inb_env', 'channel': 'reminders',
        'error_channel': 'ops', 'priority': None, 'feedback': True, 'schedule': True}


def test_load_inbox_config_beats_env(monkeypatch):
    monkeypatch.setenv('INBOX_TOKEN', 'inb_env')
    inbox = r.load_inbox({'inbox': {'url': 'https://a.example', 'token': 'inb_cfg', 'channel': 'todo'}})
    assert inbox['token'] == 'inb_cfg' and inbox['channel'] == 'todo'


def test_load_inbox_upgrades_http_to_https(monkeypatch, capsys):
    monkeypatch.setenv('INBOX_TOKEN', 'inb_env')
    inbox = r.load_inbox({'inbox': {'url': 'HTTP://inbox.example/'}})
    assert inbox['url'] == 'https://inbox.example'
    assert 'https://inbox.example' in capsys.readouterr().err
    assert not r.WARNINGS


@pytest.mark.parametrize('block', [
    {'token': 'inb_x'},  # no url
    {'url': 'https://a.example'},  # no token
    {'url': 'https://a.example', 'token': 'inb_x', 'channel': 'Bad Name'},
    {'url': 'https://a.example', 'token': 'inb_x', 'priority': 9},
    {'url': 'https://a.example', 'token': 'inb_x', 'error_channel': 'Ops!'},
    {'url': 'https://a.example', 'token': 'inb_x', 'feedback': 'yes'},
    {'url': 'https://a.example', 'token': 'inb_x', 'chanel': 'typo'},
    'https://a.example',
])
def test_load_inbox_rejects_bad_blocks(monkeypatch, block):
    monkeypatch.delenv('INBOX_URL', raising=False)
    monkeypatch.delenv('INBOX_TOKEN', raising=False)
    with pytest.raises(ValueError):
        r.load_inbox({'inbox': block})


def test_reminder_posts_to_inbox(monkeypatch, posts, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    r.check_reminders([r.Reminder(name='Dentist', desc='Call first', next=datetime.date(2026, 6, 10))],
                      {}, {}, 'test')
    assert notifications == []  # no desktop notification
    [post] = posts
    assert post['url'] == 'https://inbox.example/reminders'
    assert post['auth'] == 'Bearer inb_test'
    assert post['envelope'] == {
        'title': 'Dentist', 'body': 'Call first',
        'tags': {'state': ['due'], 'schedule': ['once']},
        'key': r.occurrence_key('dentist', datetime.date(2026, 6, 10)),
        'meta': {'due': '2026-06-10'},
        'feedback': {'choices': ['done']},
    }


def test_late_refire_is_a_warning_with_the_same_key(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(days=2),
                         'target_date': '2026-06-10', 'done': False}}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    envelope = posts[0]['envelope']
    assert envelope['level'] == {'name': 'late', 'tone': 'warning', 'icon': 'alarm-clock'}
    assert envelope['meta'] == {'due': '2026-06-10', 'late': True}
    assert envelope['key'] == r.occurrence_key('dentist', datetime.date(2026, 6, 10))
    assert envelope['tags']['state'] == ['late']
    assert 'body' not in envelope


def test_inbox_priority_is_sent(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    r.INBOX['priority'] = 4
    r.check_reminders([r.Reminder(name='X', next=datetime.date(2026, 6, 10))], {}, {}, 'test')
    assert posts[0]['envelope']['priority'] == 4


def test_reminder_priority_link_and_tags_are_sent(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    r.INBOX['priority'] = 2
    reminder = r.Reminder(name='Pay rent', next=datetime.date(2026, 6, 10), priority=5,
                          link='https://bank.example/pay', tags=['money', 'home'])
    r.check_reminders([reminder], {}, {}, 'test')
    envelope = posts[0]['envelope']
    assert envelope['priority'] == 5  # the reminder's own beats the inbox default
    assert envelope['links'] == [{'url': 'https://bank.example/pay'}]
    assert envelope['tags'] == {'state': ['due'], 'schedule': ['once'], '': ['money', 'home']}


def test_early_notice_is_quiet(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    reminder = r.Reminder(name='Dentist', next=datetime.date(2026, 6, 13), early='3d', priority=4)
    r.check_reminders([reminder], {}, {}, 'test')
    assert posts[0]['envelope']['priority'] == 2


def test_late_refire_is_one_step_louder(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(days=2),
                         'target_date': '2026-06-10', 'done': False}}
    r.check_reminders([r.Reminder(name='Dentist', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    assert posts[0]['envelope']['priority'] == 4


@pytest.mark.parametrize('priority,early,late,expected', [
    (None, False, False, None),  # nothing set: the notifier's default
    (None, True, False, 2),
    (None, False, True, 4),
    (1, True, False, 1),  # early never makes it louder
    (5, False, True, 5),  # capped
    (3, False, False, 3),
])
def test_notice_priority(priority, early, late, expected):
    reminder = r.Reminder(name='X', next=datetime.date(2026, 6, 10), priority=priority)
    assert r.notice_priority(reminder, early, late) == expected


def test_desktop_gets_urgency_and_link(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    reminder = r.Reminder(name='Pay rent', next=datetime.date(2026, 6, 10), priority=5,
                          link='https://bank.example/pay')
    r.check_reminders([reminder], {}, {}, 'test')
    assert notifications == [('Pay rent', '2026-06-10\nhttps://bank.example/pay')]
    assert notifications.urgencies == ['critical']


@pytest.mark.parametrize('fields', [
    {'priority': 0}, {'priority': 6}, {'link': 'ftp://x.example'}, {'link': 'not a url'},
    {'tags': ['two words']}, {'tags': ['x' * 33]}, {'tags': [str(i) for i in range(9)]},
])
def test_bad_new_fields_are_rejected(fields):
    with pytest.raises(r.ValidationError):
        r.Reminder(name='X', next=datetime.date(2026, 6, 10), **fields)


def test_tags_accept_a_single_word_and_drop_repeats():
    assert r.Reminder(name='X', next=datetime.date(2026, 6, 10), tags='home').tags == ['home']
    assert r.Reminder(name='X', next=datetime.date(2026, 6, 10), tags=['a', 'a']).tags == ['a']


def test_errors_go_to_the_error_channel(monkeypatch, posts):
    monkeypatch.setenv('INVOCATION_ID', 'abc')
    r.INBOX['error_channel'] = 'ops'
    r.report_file_error('/x.yaml', OSError('gone'), {})
    with pytest.raises(SystemExit):
        r.fatal('invalid config')
    assert [p['url'] for p in posts] == ['https://inbox.example/ops'] * 2


def test_failed_post_is_not_recorded_and_stops_the_run(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    monkeypatch.setattr(r.urllib.request, 'urlopen', failing_urlopen(r.urllib.error.URLError('down')))
    state = {}
    with pytest.raises(r.InboxError) as e:
        r.check_reminders([r.Reminder(name='X', next=datetime.date(2026, 6, 10))], state, {}, 'test')
    assert e.value.transient
    assert state == {}  # retried next run


@pytest.mark.parametrize('code,transient', [(401, False), (404, False), (429, True), (503, True)])
def test_http_errors_are_classified(monkeypatch, posts, code, transient):
    monkeypatch.setattr(r.urllib.request, 'urlopen',
                        failing_urlopen(http_error(code, b'{"error": "nope", "problems": ["bad"]}')))
    with pytest.raises(r.InboxError) as e:
        r.post_to_inbox(r.INBOX, 'X')
    assert e.value.transient is transient
    assert f'{code}: nope; bad' in str(e.value)


def test_fatal_posts_to_inbox_when_automated(monkeypatch, posts, notifications):
    monkeypatch.setenv('INVOCATION_ID', 'abc')
    with pytest.raises(SystemExit):
        r.fatal('invalid config')
    assert notifications == []
    assert posts[0]['envelope']['level'] == 'error'
    assert posts[0]['envelope']['body'] == 'invalid config'


def test_fatal_falls_back_to_desktop_when_inbox_refuses(monkeypatch, posts, notifications):
    monkeypatch.setenv('INVOCATION_ID', 'abc')
    monkeypatch.setattr(r.shutil, 'which', lambda _: '/usr/bin/notify-send')
    monkeypatch.setattr(r.urllib.request, 'urlopen', failing_urlopen(http_error(401)))
    with pytest.raises(SystemExit):
        r.fatal('inbox answered 401')
    assert notifications == [('Reminders: error', 'inbox answered 401')]


def test_long_title_and_body_are_cut(posts):
    r.post_to_inbox(r.INBOX, 'x' * 300, 'é' * 20000)
    envelope = posts[0]['envelope']
    assert len(envelope['title']) == 250
    assert len(envelope['body'].encode()) <= 32 * 1024


def test_early_refire_before_due_is_not_late(monkeypatch, notifications):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    state = {'dentist': {'last_notified': r.NOW - datetime.timedelta(days=2),
                         'target_date': '2026-06-13', 'done': False}}
    reminder = r.Reminder(name='Dentist', next=datetime.date(2026, 6, 13), early='3d')
    r.check_reminders([reminder], state, {}, 'test')
    assert notifications == [('Dentist', '2026-06-13')]
    assert notifications.urgencies == ['low']


# --- tag groups ---

@pytest.mark.parametrize('fields,kind', [
    ({'next': datetime.date(2026, 6, 10)}, 'once'),
    ({'last': datetime.date(2026, 6, 1), 'freq': '1w'}, 'recurring'),
    ({'weekly': 'mon'}, 'weekly'),
    ({'monthly': 1}, 'monthly'),
    ({'yearly': '06-10'}, 'yearly'),
])
def test_schedule_kind(fields, kind):
    assert r.schedule_kind(r.Reminder(name='X', **fields)) == kind


@pytest.mark.parametrize('early,late,state', [(True, False, 'early'), (False, True, 'late'),
                                              (False, False, 'due')])
def test_notice_tags_state(early, late, state):
    reminder = r.Reminder(name='X', next=datetime.date(2026, 6, 10))
    assert r.notice_tags(reminder, early, late) == {'state': [state], 'schedule': ['once']}


def test_errors_are_tagged_and_ask_nothing(monkeypatch, posts):
    monkeypatch.setenv('INVOCATION_ID', 'abc')
    r.report_file_error('/x.yaml', OSError('gone'), {})
    with pytest.raises(SystemExit):
        r.fatal('invalid config')
    for post in posts:
        assert post['envelope']['tags'] == {'': ['reminders']}
        assert 'feedback' not in post['envelope']


def test_feedback_off_asks_nothing(monkeypatch, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    r.INBOX['feedback'] = False
    r.check_reminders([r.Reminder(name='X', next=datetime.date(2026, 6, 10))], {}, {}, 'test')
    assert 'feedback' not in posts[0]['envelope']


# --- feedback: done from the inbox ---

def test_occurrence_key_names_the_due_date():
    key = r.occurrence_key('dentist', datetime.datetime(2026, 6, 10, 9, 30))
    assert key == r.message_key('reminder', 'dentist') + '-20260610093000'
    assert len(key) <= 64


def answer(seq, key, choice='done', at='2026-06-11T09:15:00Z', message=None):
    return {'seq': seq, 'message': message or f'm{seq}', 'channel': 'reminders', 'key': key,
            'title': 'x', 'source': 'reminders', 'choice': choice, 'note': None, 'at': at}


@pytest.fixture
def utc(monkeypatch):
    """Local time is UTC, so an answer's `at` maps to the same wall clock."""
    monkeypatch.setenv('TZ', 'UTC')
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_done_answer_bumps_a_recurring_reminder(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)  # water: last 2026-04-28, freq 1w → due 2026-05-05
    key = r.occurrence_key('water-the-plants', datetime.date(2026, 5, 5))
    posts.pages = [{'feedback': [answer(7, key)], 'more': False}]
    r.sync_feedback({'paths': [str(path)]}, {})
    parsed = yaml.safe_load(path.read_text())
    assert parsed[0]['last'] == datetime.date(2026, 6, 11)  # the day it was answered
    assert parsed[1]['last'] == datetime.date(2026, 1, 1)
    assert r.load_cursor() == 7
    assert posts.reads == ['https://inbox.example/feedback?after=0&limit=500']


def test_done_answer_for_an_hourly_reminder_uses_the_answer_time(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 11), hour=12)
    path = tmp_path / 'reminders.yaml'
    path.write_text('- name: "Stretch"\n  last: 2026-06-11T08:00:00\n  freq: 4h\n')
    key = r.occurrence_key('stretch', datetime.datetime(2026, 6, 11, 12, 0))
    posts.pages = [{'feedback': [answer(1, key, at='2026-06-11T12:20:05.000Z')], 'more': False}]
    r.sync_feedback({'paths': [str(path)]}, {})
    assert 'last: 2026-06-11T12:20:05' in path.read_text()


def test_done_answer_silences_a_one_time_reminder(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 11))
    path = tmp_path / 'reminders.yaml'
    path.write_text('- name: "Dentist"\n  next: 2026-06-10\n')
    key = r.occurrence_key('dentist', datetime.date(2026, 6, 10))
    posts.pages = [{'feedback': [answer(3, key)], 'more': False}]
    state = {}
    r.sync_feedback({'paths': [str(path)]}, state)
    assert state['dentist']['done'] is True
    assert r.load_state()['dentist']['done'] is True  # saved before the cursor moves on
    # and the run that follows doesn't notify it again
    r.check_reminders(r.read_reminders(str(path)), state, {}, str(path))
    assert posts == []


def test_answer_for_an_earlier_occurrence_is_ignored(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    key = r.occurrence_key('water-the-plants', datetime.date(2026, 4, 28))
    posts.pages = [{'feedback': [answer(9, key)], 'more': False}]
    r.sync_feedback({'paths': [str(path)]}, {})
    assert path.read_text() == SAMPLE
    assert r.load_cursor() == 9


@pytest.mark.parametrize('records', [
    # cleared after it was answered: the latest record per message wins
    [answer(1, 'K', message='m'), answer(2, 'K', choice=None, message='m')],
    [answer(1, 'K', choice='snooze')],
    [answer(1, 'reminder-unknown-20260505')],
    [answer(1, 'pb-something-else')],
])
def test_other_answers_change_nothing(monkeypatch, tmp_path, posts, records, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    key = r.occurrence_key('water-the-plants', datetime.date(2026, 5, 5))
    for record in records:
        record['key'] = key if record['key'] == 'K' else record['key']
    posts.pages = [{'feedback': records, 'more': False}]
    r.sync_feedback({'paths': [str(path)]}, {})
    assert path.read_text() == SAMPLE


def test_feedback_is_read_page_by_page_from_the_cursor(monkeypatch, tmp_path, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    r.save_cursor(4)
    posts.pages = [{'feedback': [answer(5, 'x', choice=None)], 'more': True},
                   {'feedback': [answer(6, 'y', choice=None)], 'more': False}]
    r.sync_feedback({'paths': []}, {})
    assert posts.reads == ['https://inbox.example/feedback?after=4&limit=500',
                           'https://inbox.example/feedback?after=5&limit=500']
    assert r.load_cursor() == 6


def test_unreachable_feedback_warns_and_keeps_the_cursor(monkeypatch, posts):
    r.save_cursor(4)
    monkeypatch.setattr(r.urllib.request, 'urlopen', failing_urlopen(r.urllib.error.URLError('down')))
    r.sync_feedback({'paths': []}, {})
    assert len(r.WARNINGS) == 1
    assert r.load_cursor() == 4


def test_refused_feedback_raises(monkeypatch, posts):
    monkeypatch.setattr(r.urllib.request, 'urlopen', failing_urlopen(http_error(401)))
    with pytest.raises(r.InboxError):
        r.sync_feedback({'paths': []}, {})


def test_bump_last_missing_entry_raises(tmp_path):
    path = tmp_path / 'reminders.yaml'
    path.write_text(SAMPLE)
    with pytest.raises(LookupError):
        r.bump_last(str(path), 'nope', '2026-06-11')


# --- scheduling in the inbox ---

def run(monkeypatch, tmp_path, files: dict, day_start: int = 0, **inbox):
    """One hourly run of main() over `files` (name -> YAML, None to leave the
    file as it is), posting to the fake inbox."""
    paths = []
    for name, text in files.items():
        path = tmp_path / name
        if text is not None:
            path.write_text(text)
        paths.append(str(path))
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'paths': paths, 'day_start': day_start, 'inbox': {
        'url': 'https://inbox.example', 'token': 'inb_test', **inbox}}))
    monkeypatch.setattr(r.sys, 'argv', ['reminders', '--config', str(config)])
    monkeypatch.setattr(r, 'WARNINGS', [])
    r.main()


RENT = '- name: "Pay rent"\n  desc: "Transfer"\n  next: 2026-06-15\n'
PLANTS = '- name: "Water plants"\n  last: 2026-06-10\n  freq: 1w\n'


def scheduled(posts):
    return [(p['url'], p['envelope']['key'], p['envelope'].get('deliver')) for p in posts]


def test_upcoming_notices_are_scheduled_once(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT + PLANTS}, priority=4)
    rent = r.occurrence_key('pay-rent', datetime.date(2026, 6, 15))
    plants = r.occurrence_key('water-plants', datetime.date(2026, 6, 17))
    assert scheduled(posts) == [
        ('https://inbox.example/reminders', rent, '2026-06-15T00:00:00Z'),
        ('https://inbox.example/reminders', plants, '2026-06-17T00:00:00Z'),
    ]
    # The envelope a run at that time would post, plus deliver.
    envelope = posts[0]['envelope']
    assert envelope['title'] == 'Pay rent' and envelope['body'] == 'Transfer'
    assert envelope['priority'] == 4 and envelope['feedback'] == {'choices': ['done']}
    assert envelope['tags'] == {'state': ['due'], 'schedule': ['once']}

    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': RENT + PLANTS}, priority=4)
    assert posts == [] and posts.deletes == []


def test_an_early_notice_is_scheduled_at_its_trigger(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT + '  early: 2d\n'}, day_start=8)
    envelope = posts[0]['envelope']
    assert envelope['deliver'] == '2026-06-13T08:00:00Z'
    assert envelope['tags']['state'] == ['early'] and envelope['priority'] == 2


def test_an_edit_replaces_and_a_new_date_moves_it(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    old = posts[0]['envelope']['key']
    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': RENT.replace('Transfer', 'Transfer to Ana')})
    assert [p['envelope']['key'] for p in posts] == [old] and posts.deletes == []
    assert posts[0]['envelope']['body'] == 'Transfer to Ana'

    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': RENT.replace('06-15', '06-20')})
    assert posts.deletes == [f'https://inbox.example/reminders?key={old}']
    assert scheduled(posts) == [('https://inbox.example/reminders',
                                 r.occurrence_key('pay-rent', datetime.date(2026, 6, 20)),
                                 '2026-06-20T00:00:00Z')]


def test_a_deleted_reminder_is_cancelled(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT + PLANTS})
    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': PLANTS})
    key = r.occurrence_key('pay-rent', datetime.date(2026, 6, 15))
    assert posts == [] and posts.deletes == [f'https://inbox.example/reminders?key={key}']
    assert list(r.load_scheduled()) == [r.occurrence_key('water-plants', datetime.date(2026, 6, 17))]


def test_a_removed_path_is_cancelled(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT, 'b.yaml': PLANTS})
    run(monkeypatch, tmp_path, {'b.yaml': PLANTS})
    assert len(posts.deletes) == 1 and 'reminder-' in posts.deletes[0]


@pytest.mark.parametrize('broken', [
    None,  # the file is gone
    'not: [a list',  # half-saved YAML
    RENT.replace('next: 2026-06-15', 'next: someday') + PLANTS,  # the entry no longer validates
])
def test_nothing_is_cancelled_from_a_file_that_did_not_read_cleanly(monkeypatch, tmp_path, posts, utc,
                                                                   broken):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT + PLANTS})
    if broken is None:
        (tmp_path / 'a.yaml').unlink()
    try:
        run(monkeypatch, tmp_path, {'a.yaml': broken})
    except SystemExit:
        pass
    assert posts.deletes == []
    assert len(r.load_scheduled()) == 2


def test_a_delivered_notice_is_not_sent_again(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    del posts[:]
    freeze(monkeypatch, datetime.date(2026, 6, 15), hour=9)  # the laptop was off at midnight
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    assert posts == [] and posts.deletes == []
    assert r.load_state()['pay-rent']['last_notified'] == datetime.datetime(2026, 6, 15, 0, 0)
    assert r.load_scheduled() == {}
    # A day after the inbox delivered it, it is re-notified as late, as before.
    freeze(monkeypatch, datetime.date(2026, 6, 16), hour=1)
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    assert [p['envelope']['level']['name'] for p in posts] == ['late']


def test_a_done_occurrence_is_cancelled(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    path = tmp_path / 'a.yaml'
    run(monkeypatch, tmp_path, {'a.yaml': PLANTS})
    old = posts[0]['envelope']['key']
    del posts[:]
    r.apply_done(r.read_reminders(str(path))[0], str(path), r.NOW, {})  # last: 2026-06-12
    run(monkeypatch, tmp_path, {'a.yaml': None})
    assert posts.deletes == [f'https://inbox.example/reminders?key={old}']
    assert posts[0]['envelope']['deliver'] == '2026-06-19T00:00:00Z'


def test_scheduling_is_spread_over_runs(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    many = ''.join(f'- name: "R{i}"\n  next: 2026-07-{i + 1:02d}\n' for i in range(31))
    run(monkeypatch, tmp_path, {'a.yaml': many})
    assert len(posts) == r.SCHEDULE_PER_RUN
    assert posts[0]['envelope']['title'] == 'R0'  # soonest first
    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': many})
    assert [p['envelope']['title'] for p in posts] == ['R30']


def test_nothing_beyond_the_horizon_is_scheduled(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': '- name: "Far"\n  next: 2027-07-01\n'})
    assert posts == []


def test_turning_scheduling_off_cancels_what_waits(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    del posts[:]
    run(monkeypatch, tmp_path, {'a.yaml': RENT}, schedule=False)
    assert posts == [] and len(posts.deletes) == 1
    run(monkeypatch, tmp_path, {'a.yaml': RENT}, schedule=False)
    assert len(posts.deletes) == 1


def test_an_unreachable_inbox_keeps_what_was_scheduled(monkeypatch, tmp_path, posts, utc):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT})
    monkeypatch.setattr(r.urllib.request, 'urlopen', failing_urlopen(r.urllib.error.URLError('down')))
    with pytest.raises(SystemExit):
        run(monkeypatch, tmp_path, {'a.yaml': PLANTS})
    assert list(r.load_scheduled()) == [r.occurrence_key('pay-rent', datetime.date(2026, 6, 15))]


# --- install-units ---

@pytest.fixture
def units(monkeypatch, tmp_path):
    """The units dir, with systemctl calls recorded instead of run."""
    calls = []
    monkeypatch.setattr(r, 'UNITS_DIR', tmp_path / 'systemd')
    monkeypatch.setattr(r, 'systemctl', lambda *args: calls.append(args) or True)
    monkeypatch.setattr(r, 'own_command', lambda: ['/opt/my tools/reminders'])
    return types.SimpleNamespace(dir=r.UNITS_DIR, calls=calls)


def install(monkeypatch, tmp_path, *extra):
    config = tmp_path / 'config.yaml'
    config.write_text(yaml.safe_dump({'paths': [str(tmp_path / 'a.yaml'), str(tmp_path / 'a.yaml'),
                                                str(tmp_path / '100%.yaml')]}))
    monkeypatch.setattr(r.sys, 'argv', ['reminders', '--config', str(config), 'install-units', *extra])
    r.main()
    return config


def test_install_units_writes_and_enables(monkeypatch, tmp_path, units):
    config = install(monkeypatch, tmp_path)
    service = (units.dir / 'reminders.service').read_text()
    assert f'ExecStart="/opt/my tools/reminders" --config {config}\n' in service
    assert 'Type=oneshot' in service
    path = (units.dir / 'reminders.path').read_text()
    assert [l for l in path.splitlines() if l.startswith('PathChanged=')] == [
        f'PathChanged={tmp_path}/a.yaml', f'PathChanged={tmp_path}/100%%.yaml', f'PathChanged={config}']
    assert 'OnCalendar=hourly' in (units.dir / 'reminders.timer').read_text()
    assert units.calls == [('daemon-reload',), ('enable', '--now', 'reminders.timer', 'reminders.path')]


def test_install_units_rewrites_its_own_but_not_others(monkeypatch, tmp_path, units):
    install(monkeypatch, tmp_path)
    install(monkeypatch, tmp_path)  # rerun after a config change: fine
    (units.dir / 'reminders.timer').write_text('[Timer]\nOnCalendar=daily\n')
    with pytest.raises(SystemExit, match='not written by install-units'):
        install(monkeypatch, tmp_path)
    assert (units.dir / 'reminders.timer').read_text() == '[Timer]\nOnCalendar=daily\n'


def test_install_units_remove(monkeypatch, tmp_path, units):
    install(monkeypatch, tmp_path)
    (units.dir / 'reminders.path').write_text('[Path]\n')  # hand-made: kept
    units.calls.clear()
    monkeypatch.setattr(r.sys, 'argv', ['reminders', 'install-units', '--remove'])
    r.main()
    assert sorted(p.name for p in units.dir.iterdir()) == ['reminders.path']
    assert units.calls == [('disable', '--now', 'reminders.timer'), ('daemon-reload',)]
    assert r.WARNINGS


@pytest.mark.parametrize('arg,expected', [
    ('/usr/bin/reminders', '/usr/bin/reminders'),
    ('/home/me/my bin/reminders', '"/home/me/my bin/reminders"'),
    ('/a/50%$x', '/a/50%%$$x'),
    ('/a/"q"', '"/a/\\"q\\""'),
])
def test_exec_arg(arg, expected):
    assert r._exec_arg(arg) == expected


def test_own_command(monkeypatch, tmp_path):
    monkeypatch.setattr(r.sys, 'argv', [str(tmp_path / 'bin' / 'reminders')])
    assert r.own_command() == [str(tmp_path / 'bin' / 'reminders')]
    monkeypatch.setattr(r.sys, 'argv', ['reminders.py'])
    monkeypatch.chdir(tmp_path)
    assert r.own_command() == [r.sys.executable, str(tmp_path / 'reminders.py')]


# --- invalid entries ---

BAD = '- name: "Cycle batteries"\n  freq: 6m\n  next: 2025-03-29\n'


def test_invalid_entries_go_to_the_error_channel(monkeypatch, tmp_path, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 12))
    run(monkeypatch, tmp_path, {'a.yaml': RENT + BAD}, error_channel='errors', schedule=False)
    errors = [p for p in posts if p['url'] == 'https://inbox.example/errors']
    assert len(errors) == 1
    envelope = errors[0]['envelope']
    assert envelope['title'] == 'Reminders: invalid entry'
    assert envelope['level'] == 'error'
    assert envelope['body'].startswith("'Cycle batteries': Value error, 'freq' requires 'last'")
    assert envelope['body'].endswith(f"Skipped in {tmp_path / 'a.yaml'}")


def test_invalid_entries_notify_daily_or_when_they_change(monkeypatch, tmp_path, posts):
    freeze(monkeypatch, datetime.date(2026, 6, 12), hour=9)
    run(monkeypatch, tmp_path, {'a.yaml': BAD}, schedule=False)
    freeze(monkeypatch, datetime.date(2026, 6, 12), hour=10)
    run(monkeypatch, tmp_path, {'a.yaml': None}, schedule=False)
    assert len(posts) == 1
    run(monkeypatch, tmp_path, {'a.yaml': BAD + BAD.replace('Cycle', 'Rotate')}, schedule=False)
    assert posts[-1]['envelope']['title'] == 'Reminders: 2 invalid entries'
    freeze(monkeypatch, datetime.date(2026, 6, 13), hour=10)
    run(monkeypatch, tmp_path, {'a.yaml': None}, schedule=False)
    assert len(posts) == 3
    run(monkeypatch, tmp_path, {'a.yaml': RENT}, schedule=False)  # fixed: forgotten
    assert not any(k.startswith('_invalid:') for k in r.load_state())
