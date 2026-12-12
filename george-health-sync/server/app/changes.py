"""The changes feed (GET /api/v1/changes?since=<seq>&limit=): what changed in the kinds the app shows, so a change made
anywhere (the app itself, the Mac, or Claude through /mcp) reaches the app. docs/sync-api.md is the contract.

Each write records (kind, id, op, origin) in the changes table inside its own transaction (db.record_change). The feed
gives each changed item once per page, at its latest seq, with its current data: an upsert with the row as the read
endpoints give it, or a delete (a tombstone, data null) when the item is deleted or gone.
"""
from . import db, documents, doses, fasts, food, readings, settings, timeutil as T, training, weighins
from .plans import PLANS, ROUTINES
from .library import FOODS, MACHINES, PERIODS, PORTIONS, RECIPES, SOAKS

MAX_LIMIT = 1000


def _row(table, key='id'):
    return lambda con, rid: con.execute(f'SELECT * FROM {table} WHERE {key} = ? AND deleted_at IS NULL', (rid,)).fetchone()


# kind -> (table, key column, current data or None)
KINDS = {
    'food': ('food_log', 'id', lambda con, i: (lambda r: r and food.as_dict(r))(_row('food_log')(con, i))),
    'weigh_in': ('weighins', 'id', lambda con, i: (lambda r: r and weighins.as_dict(r))(_row('weighins')(con, i))),
    'dose': ('doses', 'id', lambda con, i: (lambda r: r and doses.as_dict(r))(_row('doses')(con, i))),
    'training': ('training_sessions', 'id', lambda con, i: (lambda r: r and training.as_dict(con, r))(_row('training_sessions')(con, i))),
    'plan': ('workout_plans', 'id', PLANS.one),
    'routine': ('routines', 'id', ROUTINES.one),
    'fast': ('fasts', 'id', fasts.one),
    'setting': ('settings', 'key', settings.one),
    'document': ('documents', 'id', documents.one),
    'bp': ('bp_readings', 'id', lambda con, i: readings.one(con, 'bp_readings', i)),
    'glucose': ('glucose_readings', 'id', lambda con, i: readings.one(con, 'glucose_readings', i)),
    'recipe': ('recipes', 'id', RECIPES.one),
    'planned_portion': ('planned_portions', 'id', PORTIONS.one),
    'my_food': ('my_foods', 'id', FOODS.one),
    'soak': ('soaks', 'id', SOAKS.one),
    'period': ('periods', 'id', PERIODS.one),
    'machine': ('machines', 'id', MACHINES.one),
}


def latest(con):
    return con.execute('SELECT IFNULL(MAX(seq), 0) FROM changes').fetchone()[0]


def feed(con, since=0, limit=500, kinds=None):
    """{changes: [{seq, kind, id, op, origin, at, data}], next, more, latest}. Read again with since=next until more is
    false. kinds (a list) narrows it; next still moves past the others."""
    limit = max(1, min(int(limit), MAX_LIMIT))
    rows = con.execute('SELECT MAX(seq) AS seq, kind, id, origin, at FROM changes WHERE seq > ? GROUP BY kind, id '
                       'ORDER BY seq LIMIT ?', (since, limit + 1)).fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    out = []
    for r in rows:
        if kinds and r['kind'] not in kinds:
            continue
        get = KINDS.get(r['kind'])
        data = get[2](con, r['id']) if get else None
        out.append(dict(seq=r['seq'], kind=r['kind'], id=r['id'], op='upsert' if data else 'delete', origin=r['origin'],
                        at=r['at'], data=data))
    return dict(changes=out, next=rows[-1]['seq'] if rows else since, more=more, latest=latest(con))


def soft_delete(con, kind, rid, origin='app'):
    """Mark one item of any kind deleted. True if it was there and not already deleted."""
    if kind not in KINDS:
        raise ValueError('kind must be ' + ', '.join(KINDS))
    table, key, _ = KINDS[kind]
    cols = [c[1] for c in con.execute(f'PRAGMA table_info({table})')]
    sets, args = ['deleted_at = ?'], [T.now()]
    if 'updated_at' in cols:
        sets.append('updated_at = ?'); args.append(T.now())
    if 'origin' in cols:
        sets.append('origin = ?'); args.append(origin)
    n = con.execute(f'UPDATE {table} SET {", ".join(sets)} WHERE {key} = ? AND deleted_at IS NULL', args + [rid]).rowcount
    if n:
        db.record_change(con, kind, rid, 'delete', origin)
    return n > 0
