"""App settings and goals (PUT/GET/DELETE /api/v1/settings/{key}), one JSON value per key, so Claude can see and change
them and the app picks the change up from the changes feed. Known keys (sync-api.md has their shapes): food_target,
food_goal, dose_plan, fasting_goal, training, week_changes, experiment, reminders (the checked ones in CHECKS). Other keys are kept too. An app write carrying an older updated_at than the stored
one is refused as stale (newest wins).
"""
import json
from . import db, timeutil as T
from .documents import ID_RE

KNOWN = ('food_target', 'food_goal', 'dose_plan', 'fasting_goal', 'training', 'week_changes', 'experiment', 'reminders')


class Bad(Exception):
    pass


def _food_goal(v):
    """Targets.Settings: {goal: lose|maintain|gain, pacePercent, proteinPerLeanKg, fatPerKg, fibreGrams}."""
    if not isinstance(v, dict) or v.get('goal') not in ('lose', 'maintain', 'gain'):
        raise Bad('food_goal: expected {"goal": "lose"|"maintain"|"gain", "pacePercent", "proteinPerLeanKg", "fatPerKg", "fibreGrams"}')
    for k, lo, hi in (('pacePercent', 0, 1.5), ('proteinPerLeanKg', 1, 3.5), ('fatPerKg', 0.3, 2), ('fibreGrams', 0, 100)):
        x = v.get(k)
        if x is not None and (isinstance(x, bool) or not isinstance(x, (int, float)) or not lo <= x <= hi):
            raise Bad(f'food_goal.{k} must be a number from {lo} to {hi}')


def _experiment(v):
    """PersonalExperiment: {change, start (ISO time, the first day), timeZone}. Delete the setting to stop it."""
    if not isinstance(v, dict) or not isinstance(v.get('change'), str) or not v['change'].strip() or len(v['change']) > 200:
        raise Bad('experiment: expected {"change": text, "start": ISO time, "timeZone"}')
    try:
        T.norm(v.get('start'))
    except (TypeError, ValueError):
        raise Bad('experiment.start must be an ISO-8601 time')
    if v.get('timeZone') is not None and T.zone(v['timeZone']) is None:
        raise Bad('experiment.timeZone: unknown time zone')


def _reminders(v):
    """{"<kind>": {"on": bool, "minutes": minutes after midnight or null}} for weighIn, bloodPressure, dose, training..."""
    if not isinstance(v, dict):
        raise Bad('reminders: expected {"<kind>": {"on", "minutes"}}')
    for k, r in v.items():
        if not isinstance(r, dict) or not isinstance(r.get('on'), bool):
            raise Bad(f'reminders.{k} needs "on": true or false')
        m = r.get('minutes')
        if m is not None and (isinstance(m, bool) or not isinstance(m, int) or not 0 <= m < 1440):
            raise Bad(f'reminders.{k}.minutes must be minutes after midnight (0 to 1439)')


def _week_changes(v):
    from . import training_week   # imports this module
    training_week.check(v)


CHECKS = {'food_goal': _food_goal, 'experiment': _experiment, 'reminders': _reminders, 'week_changes': _week_changes}


class Stale(Exception):
    def __init__(self, current):
        super().__init__('a newer version is stored')
        self.current = current


def newer(a, b):
    """True if ISO time a is after b (either may be missing or unreadable: then False)."""
    try:
        return T.norm(a) > T.norm(b)
    except (TypeError, ValueError):
        return False


def put(con, key, value, updated_at=None, origin='app'):
    """Store a setting. updated_at is the writer's own time; agent writes use now. Returns the stored setting."""
    if not ID_RE.match(key or ''):
        raise Bad('key: letters, digits, dot, dash or underscore, up to 100')
    if value is None:
        raise Bad('missing value')
    if key in CHECKS:
        CHECKS[key](value)
    now = T.now()
    client = updated_at or now
    old = con.execute('SELECT * FROM settings WHERE key = ?', (key,)).fetchone()
    if old and old['client_updated_at'] and newer(old['client_updated_at'], client):
        raise Stale(as_dict(old))
    con.execute('INSERT INTO settings (key, value_json, origin, client_updated_at, updated_at, deleted_at) VALUES (?,?,?,?,?,NULL) '
                'ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, origin = excluded.origin, '
                'client_updated_at = excluded.client_updated_at, updated_at = excluded.updated_at, deleted_at = NULL',
                (key, json.dumps(value, separators=(',', ':'), ensure_ascii=False), origin, client, now))
    db.record_change(con, 'setting', key, 'upsert', origin)
    return one(con, key)


def delete(con, key, origin='app'):
    n = con.execute('UPDATE settings SET deleted_at = ?, updated_at = ?, origin = ? WHERE key = ? AND deleted_at IS NULL',
                    (T.now(), T.now(), origin, key)).rowcount
    if n:
        db.record_change(con, 'setting', key, 'delete', origin)
    return n > 0


def as_dict(r):
    return dict(key=r['key'], value=json.loads(r['value_json']), origin=r['origin'], updated_at=r['updated_at'],
                client_updated_at=r['client_updated_at'])


def one(con, key):
    r = con.execute('SELECT * FROM settings WHERE key = ? AND deleted_at IS NULL', (key,)).fetchone()
    return as_dict(r) if r else None


def listing(con):
    return [as_dict(r) for r in con.execute('SELECT * FROM settings WHERE deleted_at IS NULL ORDER BY key')]
