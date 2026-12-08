"""This week's training days: the plan's schedule (plan.schedule.weekdays, from the app) with the week's moves
(setting week_changes). Weekdays are 1 = Sunday ... 7 = Saturday, as the app counts them; weeks start on Monday.

week_changes = {"week_start": "yyyy-MM-dd" (a Monday), "moves": {"<from weekday>": <to weekday>}, "lighter": bool}
"""
import datetime as dt
from . import settings, timeutil as T
from .config import HOME_TZ

NAMES = {1: 'Sunday', 2: 'Monday', 3: 'Tuesday', 4: 'Wednesday', 5: 'Thursday', 6: 'Friday', 7: 'Saturday'}
NO_PLAN = "the app hasn't sent its plan yet; open Twelve to sync"


def weekday(d):
    return d.isoweekday() % 7 + 1


def today():
    return dt.datetime.now(T.zone(HOME_TZ)).date()


def week_start(d):
    return d - dt.timedelta(days=d.weekday())


def _day(v):
    return isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= 7


def check(value):
    """Raise settings.Bad unless value is a valid week_changes."""
    if not isinstance(value, dict):
        raise settings.Bad('week_changes: expected {"week_start", "moves", "lighter"}')
    try:
        ws = dt.date.fromisoformat(value.get('week_start') or '')
    except (TypeError, ValueError):
        raise settings.Bad('week_changes.week_start must be a yyyy-MM-dd date')
    if ws.weekday() != 0:
        raise settings.Bad('week_changes.week_start must be a Monday')
    moves = value.get('moves', {})
    if not isinstance(moves, dict):
        raise settings.Bad('week_changes.moves must be {"<from weekday>": <to weekday>}')
    for k, v in moves.items():
        if not (isinstance(k, str) and k.isdigit() and _day(int(k))) or not _day(v):
            raise settings.Bad('week_changes.moves: weekdays are 1 (Sunday) to 7 (Saturday)')
    if len(set(moves.values())) != len(moves):
        raise settings.Bad('week_changes.moves: two days moved to the same day')
    if 'lighter' in value and not isinstance(value['lighter'], bool):
        raise settings.Bad('week_changes.lighter must be true or false')


def schedule(plan):
    s = (plan or {}).get('plan', {}).get('schedule') if plan else None
    return s if isinstance(s, dict) else None


def changes_for(con, ws):
    """This week's week_changes, or empty ones when the stored ones are for another week."""
    s = settings.one(con, 'week_changes')
    v = s['value'] if s else None
    if isinstance(v, dict) and v.get('week_start') == ws.isoformat():
        return dict(week_start=ws.isoformat(), moves=dict(v.get('moves') or {}), lighter=bool(v.get('lighter')))
    return dict(week_start=ws.isoformat(), moves={}, lighter=False)


def days(weekdays, moves):
    """The week's training weekdays after moves."""
    out = {d for d in weekdays if str(d) not in moves}
    return out | set(moves.values())


def summary(con, plan, on=None):
    """{week_start, training_days: [{date, weekday, name, moved_from}], moves: [...], lighter} for the week of `on`."""
    sch = schedule(plan)
    on = on or today()
    ws = week_start(on)
    wc = changes_for(con, ws)
    base = [d for d in (sch or {}).get('weekdays', []) if _day(d)]
    back = {v: int(k) for k, v in wc['moves'].items()}
    out = []
    for i in range(7):
        d = ws + dt.timedelta(days=i)
        w = weekday(d)
        if w in days(base, wc['moves']):
            out.append(dict(date=d.isoformat(), weekday=w, name=NAMES[w],
                            moved_from=NAMES[back[w]] if w in back and back[w] != w else None))
    return dict(week_start=wc['week_start'], training_days=out, lighter=wc['lighter'],
                moves=[dict(from_day=NAMES[int(k)], to_day=NAMES[v]) for k, v in sorted(wc['moves'].items()) if int(k) != v])


def move(con, plan, from_date, to_date, on=None):
    """The new week_changes value for moving this week's training day from from_date to to_date. Raises ValueError."""
    sch = schedule(plan)
    if not sch or not isinstance(sch.get('weekdays'), list):
        raise ValueError(NO_PLAN if not plan else "the plan has no schedule yet; open Twelve to sync")
    on = on or today()
    ws = week_start(on)
    try:
        f, t = dt.date.fromisoformat(from_date), dt.date.fromisoformat(to_date)
    except (TypeError, ValueError):
        raise ValueError('from_date and to_date are yyyy-MM-dd dates')
    end = ws + dt.timedelta(days=6)
    for d in (f, t):
        if not ws <= d <= end:
            raise ValueError(f'{d.isoformat()} is outside this week ({ws.isoformat()} to {end.isoformat()})')
    wc = changes_for(con, ws)
    moves = wc['moves']
    base = [d for d in sch['weekdays'] if _day(d)]
    now_days = days(base, moves)
    fw, tw = weekday(f), weekday(t)
    if fw not in now_days:
        raise ValueError(f'{NAMES[fw]} {f.isoformat()} is not a training day this week')
    if tw in now_days:
        raise ValueError(f'{NAMES[tw]} {t.isoformat()} is already a training day this week')
    # Moving a day that was already moved: change where its original day goes.
    origin = next((int(k) for k, v in moves.items() if v == fw), fw)
    moves.pop(str(origin), None)
    if origin != tw:
        moves[str(origin)] = tw
    return dict(week_start=wc['week_start'], moves=moves, lighter=wc['lighter'])
