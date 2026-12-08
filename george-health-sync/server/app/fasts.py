"""Fasts (PUT/GET/DELETE /api/v1/fasts/{id}) from the app's fasting timer: when it started, when it ended (null while
running) and the goal in hours. A PUT replaces the fast (ending one is a PUT with ended_at), and one whose updated_at
is older than the stored one's is refused as stale. Fields not listed are kept too (extra).
"""
import json
from . import db, timeutil as T
from .config import HOME_TZ
from .documents import ID_RE
from .ingest import Reject
from .settings import Stale, newer

KNOWN = {'id', 'started_at', 'ended_at', 'goal_hours', 'time_zone', 'notes', 'updated_at'}
FIELDS = ['id', 'started_at', 'ended_at', 'local_start', 'hours', 'goal_hours', 'time_zone', 'notes', 'extra', 'origin',
          'received_at', 'updated_at']


def _row(fid, f):
    if not ID_RE.match(fid or ''):
        raise Reject('id: letters, digits, dot, dash or underscore, up to 100')
    if not isinstance(f, dict):
        raise Reject('expected a JSON object')
    try:
        start = T.norm(f.get('started_at'))
        end = T.norm(f['ended_at']) if f.get('ended_at') else None
    except (TypeError, ValueError):
        raise Reject('started_at and ended_at must be ISO-8601 times')
    if end and end < start:
        raise Reject('ended_at is before started_at')
    goal = f.get('goal_hours')
    if goal is not None and (isinstance(goal, bool) or not isinstance(goal, (int, float)) or not 0 < goal <= 168):
        raise Reject('goal_hours must be a number from 0 to 168')
    tz = f.get('time_zone') or HOME_TZ
    if not isinstance(tz, str) or T.zone(tz) is None:
        raise Reject('unknown time_zone')
    notes = f.get('notes')
    if notes is not None and not isinstance(notes, str):
        raise Reject('notes must be text')
    extra = {k: v for k, v in f.items() if k not in KNOWN}
    return dict(id=fid, started_at=start, ended_at=end, goal_hours=float(goal) if goal is not None else None, time_zone=tz,
                notes=notes, extra_json=json.dumps(extra, separators=(',', ':'), ensure_ascii=False) if extra else None)


def put(con, fid, f, origin='app'):
    """Store or replace a fast. Returns {id, created}. Raises Reject or Stale."""
    row = _row(fid, f)
    now = T.now()
    client = now if origin == 'agent' else (f.get('updated_at') or now)
    old = con.execute('SELECT * FROM fasts WHERE id = ?', (fid,)).fetchone()
    if old and old['deleted_at'] is None and old['client_updated_at'] and newer(old['client_updated_at'], client):
        raise Stale(as_dict(old))
    cols = ['id', 'started_at', 'ended_at', 'goal_hours', 'time_zone', 'notes', 'extra_json']
    con.execute(f'INSERT INTO fasts ({",".join(cols)}, origin, client_updated_at, received_at, updated_at, deleted_at) '
                f'VALUES ({",".join("?" * (len(cols) + 4))}, NULL) ON CONFLICT(id) DO UPDATE SET '
                + ', '.join(f'{c} = excluded.{c}' for c in cols[1:])
                + ', origin = excluded.origin, client_updated_at = excluded.client_updated_at, updated_at = excluded.updated_at, deleted_at = NULL',
                [row[c] for c in cols] + [origin, client, now, now])
    db.record_change(con, 'fast', fid, 'upsert', origin)
    return dict(id=fid, created=old is None or old['deleted_at'] is not None)


def delete(con, fid, origin='app'):
    now = T.now()
    n = con.execute('UPDATE fasts SET deleted_at = ?, updated_at = ?, origin = ? WHERE id = ? AND deleted_at IS NULL',
                    (now, now, origin, fid)).rowcount
    if n:
        db.record_change(con, 'fast', fid, 'delete', origin)
    return n > 0


def as_dict(r):
    d = {k: r[k] for k in r.keys() if k not in ('extra_json', 'deleted_at', 'client_updated_at')}
    d['extra'] = json.loads(r['extra_json']) if r['extra_json'] else None
    d['local_start'] = T.local(r['started_at'], r['time_zone']).strftime('%Y-%m-%d %H:%M')
    d['hours'] = round((T.from_db(r['ended_at']) - T.from_db(r['started_at'])).total_seconds() / 3600, 2) if r['ended_at'] else None
    return {k: d.get(k) for k in FIELDS}


def rows(con, date_from=None, date_to=None):
    """Fasts started in date_from..date_to (UTC dates), newest first."""
    where, args = ['deleted_at IS NULL'], []
    if date_from:
        where.append('started_at >= ?'); args.append(date_from + 'T00:00:00Z')
    if date_to:
        where.append('started_at <= ?'); args.append(date_to + 'T23:59:59Z')
    return [as_dict(r) for r in con.execute(f'SELECT * FROM fasts WHERE {" AND ".join(where)} ORDER BY started_at DESC', args)]


def one(con, fid):
    r = con.execute('SELECT * FROM fasts WHERE id = ? AND deleted_at IS NULL', (fid,)).fetchone()
    return as_dict(r) if r else None
