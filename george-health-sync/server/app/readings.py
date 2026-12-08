"""Blood pressure and glucose readings logged by Claude (MCP log_bp, log_glucose), kept for the app: it reads them from
the changes feed and writes them into Apple Health, from where they come back as ordinary samples. The phone's own
readings go straight to Health, not here. GET /api/v1/bp and /api/v1/glucose list them.
"""
from . import db, timeutil as T
from .config import HOME_TZ
from .ingest import Reject

CONTEXTS = {'fasting', 'before_meal', 'after_meal', 'bedtime', 'random'}
MMOL_PER_MGDL = 1 / 18.0


def _when(s):
    try:
        return T.norm(s)
    except (TypeError, ValueError):
        raise Reject('measured_at must be an ISO-8601 time')


def _whole(v, name, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
        raise Reject(f'{name} must be a number from {lo} to {hi}')
    return int(round(v))


def add_bp(con, rid, measured_at, systolic, diastolic, pulse=None, notes=None, origin='agent'):
    """Insert one reading. Returns 'new' or 'already stored' (an id already there)."""
    row = (rid, _when(measured_at), HOME_TZ, _whole(systolic, 'systolic', 60, 260), _whole(diastolic, 'diastolic', 30, 160),
           None if pulse is None else _whole(pulse, 'pulse', 25, 250), notes, origin)
    if row[3] <= row[4]:
        raise Reject('systolic must be above diastolic')
    now = T.now()
    n = con.execute('INSERT OR IGNORE INTO bp_readings (id, measured_at, time_zone, systolic, diastolic, pulse, notes, origin, '
                    'received_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)', row + (now, now)).rowcount
    if n:
        db.record_change(con, 'bp', rid, 'upsert', origin)
    return 'new' if n else 'already stored'


def add_glucose(con, rid, measured_at, mmol_l, context=None, notes=None, origin='agent'):
    if isinstance(mmol_l, bool) or not isinstance(mmol_l, (int, float)) or not 1 <= mmol_l <= 35:
        raise Reject('mmol_l must be a number from 1 to 35')
    if context is not None and context not in CONTEXTS:
        raise Reject('context must be ' + ', '.join(sorted(CONTEXTS)))
    now = T.now()
    n = con.execute('INSERT OR IGNORE INTO glucose_readings (id, measured_at, time_zone, mmol_l, context, notes, origin, '
                    'received_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                    (rid, _when(measured_at), HOME_TZ, round(float(mmol_l), 2), context, notes, origin, now, now)).rowcount
    if n:
        db.record_change(con, 'glucose', rid, 'upsert', origin)
    return 'new' if n else 'already stored'


def as_dict(r):
    d = {k: r[k] for k in r.keys() if k != 'deleted_at'}
    d['local'] = T.local(r['measured_at'], r['time_zone']).strftime('%Y-%m-%d %H:%M')
    if 'mmol_l' in d:
        d['mg_dl'] = round(d['mmol_l'] * 18)
    return d


def rows(con, table, date_from=None, date_to=None):
    where, args = ['deleted_at IS NULL'], []
    if date_from:
        where.append('measured_at >= ?'); args.append(date_from + 'T00:00:00Z')
    if date_to:
        where.append('measured_at <= ?'); args.append(date_to + 'T23:59:59Z')
    return [as_dict(r) for r in con.execute(f'SELECT * FROM {table} WHERE {" AND ".join(where)} ORDER BY measured_at DESC', args)]


def one(con, table, rid):
    r = con.execute(f'SELECT * FROM {table} WHERE id = ? AND deleted_at IS NULL', (rid,)).fetchone()
    return as_dict(r) if r else None
