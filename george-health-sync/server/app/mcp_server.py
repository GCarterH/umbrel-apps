"""MCP endpoint at /mcp, so Claude (Desktop, Code, phone) can read the health data and log simple entries.

Built on the official `mcp` Python SDK (FastMCP, streamable HTTP, stateless, JSON replies). The SDK needs Python 3.10+,
so it's only installed in the container (requirements.txt marks it for 3.10+); without it, `mount` does nothing and
the rest of the server runs as before. Every request needs the same bearer token as /api/v1.

Each tool wraps the code behind an /api/v1 endpoint. Reads and writes run in the thread pool, as the endpoints'
writes do (db.reader() is per thread, db.writer() is used under db.write_lock). Write tools insert by id, so
calling one again with the same entry_id stores nothing new.
"""
import datetime as dt, hmac, json, logging, uuid
from typing import Any, List, Optional, Union

from pydantic import BaseModel, Field

from fastapi.concurrency import run_in_threadpool

from . import __version__, ai_tokens, body, changes, dailycache, dayview, db, documents, doses, fasts, food, insights, plans, readings, rhythm, settings, timeutil as T, training, training_week, weighins, whoop
from .config import HOME_TZ
from .ingest import Reject

log = logging.getLogger('healthsync')

try:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations
except ImportError:   # Python 3.9 on the Mac, or the package not installed
    FastMCP = None

MAX_DAYS = 400       # longest range a read tool returns in one call
ID_SPACE = uuid.UUID('4f1c6a52-8d3e-4b7a-9a61-2c5e0f7d9b13')   # entry ids made from an entry's contents
SLEEP_COLUMNS = ['Date', 'Sleep (h)', 'Bedtime (hrs)', 'Deep %', 'REM %', 'Awakenings', 'Sleep HR', 'Sleep HRV (ms)']
READ = dict(readOnlyHint=True, openWorldHint=False)
WRITE = dict(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
DELETE = dict(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
MAX_RECORDS = 5000   # most raw records health_records returns in one call
TYPE_PREFIXES = ('HKQuantityTypeIdentifier', 'HKCategoryTypeIdentifier', 'HKDataTypeIdentifier', 'HKCorrelationTypeIdentifier',
                 'HKCharacteristicTypeIdentifier', 'HKScoredAssessmentTypeIdentifier', '')
# Types kept in their own tables (as /export): type -> (table, time column)
OWN_TABLES = {db.SLEEP_TYPE: ('sleep_segments', 'start_utc'), db.WORKOUT_TYPE: ('workouts', 'start_utc'),
              db.ECG_TYPE: ('ecgs', 'time_utc')}
DELETABLE = changes.KINDS   # kind -> (table, key column, current data)


# ---------------------------------------------------------------- helpers (plain Python, also importable on 3.9)
def _today():
    return insights.today()


def _day(s, name):
    try:
        return dt.date.fromisoformat(s)
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be a date like 2026-12-07')


def _range(date_from, date_to, default_days):
    """(from, to) as ISO dates: to defaults to today, from to default_days before it."""
    t = _day(date_to, 'to') if date_to else _today()
    f = _day(date_from, 'from') if date_from else t - dt.timedelta(days=default_days - 1)
    if f > t:
        raise ValueError('from is after to')
    if (t - f).days + 1 > MAX_DAYS:
        raise ValueError(f'at most {MAX_DAYS} days per call; ask for a shorter range')
    return f.isoformat(), t.isoformat()


def _clean(row):
    """Leave out empty fields, so long ranges stay readable."""
    return {k: v for k, v in row.items() if v is not None and v != [] and v != {}}


def _when(s, name):
    """An ISO time -> stored UTC text; missing = now, to the minute (so a retried call makes the same id)."""
    if not s:
        return T.fmt(dt.datetime.now(T.UTC).replace(second=0, microsecond=0))
    try:
        return T.norm(s)
    except (TypeError, ValueError):
        raise ValueError(f'{name} must be an ISO-8601 time like 2026-12-07T08:30:00+00:00')


def _entry_id(kind, given, fields):
    if given:
        return given
    return str(uuid.uuid5(ID_SPACE, kind + json.dumps(fields, sort_keys=True, default=str)))


def _live_id(con, table, rid, derived):
    """An entry deleted earlier stays deleted, so logging it again needs a new id: made here (the same one on a retry)
    when the id was derived from the entry, else refused."""
    for _ in range(100):
        old = con.execute(f'SELECT deleted_at FROM {table} WHERE id = ?', (rid,)).fetchone()
        if not (old and old[0]):
            return rid
        if not derived:
            raise ValueError(f'entry {rid} was deleted; log it with a new entry_id')
        rid = str(uuid.uuid5(ID_SPACE, rid + ':again'))
    raise ValueError('too many deleted copies of this entry; pass a new entry_id')


def _write(store, item, table, derived):
    """Store one item with module.store(con, items, origin='agent') under the write lock. Returns 'new' or 'already stored'."""
    with db.write_lock:
        con = db.writer()
        with con:
            item['id'] = _live_id(con, table, item['id'], derived)
            res = store(con, [item], origin='agent')
    if res['rejected']:
        raise ValueError(res['rejected'][0]['reason'])
    return 'new' if res['accepted'] else 'already stored'


# ---------------------------------------------------------------- reads
def read_daily(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 14)
    return dict(days=[_clean(r) for r in dailycache.rows(db.reader(), f, t)])


def read_sleep(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 14)
    rows = [{k: r.get(k) for k in SLEEP_COLUMNS} for r in dailycache.rows(db.reader(), f, t)]
    return dict(nights=[_clean(r) for r in rows if r.get('Sleep (h)') is not None])


def read_weigh_ins(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 90)
    return dict(weigh_ins=[_clean(w) for w in body.readings(db.reader(), f, t)])


def read_food_log(date=None):
    ds = _day(date, 'date').isoformat() if date else _today().isoformat()
    con = db.reader()
    entries = [_clean(e) for e in food.on_day(con, ds)]
    totals = {k: round(sum(e.get(k) or 0 for e in entries), 1) for k in ('kcal', 'protein_g', 'carbs_g', 'fat_g', 'fibre_g')}
    return dict(date=ds, entries=entries, totals=totals, target=food.target(con))


def read_doses(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 120)
    return dict(doses=[_clean(d) for d in doses.rows(db.reader(), f, t)])


def read_training(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 30)
    return dict(sessions=[_clean(s) for s in training.rows(db.reader(), f, t)])


def read_whoop(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 14)
    return dict(days=[_clean(d) for d in whoop.rows(db.reader(), f, t)])


def read_checkin(week=None):
    return insights.checkin(db.reader(), _day(week, 'week') if week else None)


def read_day(date=None, minute_detail=False):
    ds = _day(date, 'date').isoformat() if date else _today().isoformat()
    d = dayview.day(db.reader(), ds)
    for k in ('groups', 'first_day', 'last_day'):
        d.pop(k, None)
    if d.get('row'):
        d['row'] = _clean(d['row'])
    d['food'] = [_clean(f) for f in d.get('food') or []]
    d['weighins'] = [_clean(w) for w in d.get('weighins') or []]
    if not minute_detail:   # a day of minute points is long; 10-minute averages say the same for most questions
        tens = {}
        for m, bpm in d.get('heart') or []:
            tens.setdefault(m // 10 * 10, []).append(bpm)
        d['heart'] = [[m, round(sum(v) / len(v))] for m, v in sorted(tens.items())]
        for m in d.get('metrics') or []:
            m.pop('points', None)
        if d.get('sleep'):
            d['sleep'].pop('segments', None)
    d['note'] = ('Times are minutes after local midnight (negative = the evening before). heart is [minute, bpm]'
                 + ('' if minute_detail else ' as 10-minute averages; pass minute_detail for every minute and sleep segments') + '.')
    return d


def read_rhythm(week=None):
    ws, we = insights.week_bounds(_day(week, 'week') if week else None)
    return rhythm.week(db.reader(), ws, we)


ALIASES = {'workout': db.WORKOUT_TYPE, 'workouts': db.WORKOUT_TYPE, 'ecg': db.ECG_TYPE, 'ecgs': db.ECG_TYPE,
           'electrocardiogram': db.ECG_TYPE, 'sleep': db.SLEEP_TYPE}


def _resolve_type(con, name):
    name = (name or '').strip()
    if name.lower() in ALIASES:
        return ALIASES[name.lower()]
    known = [r[0] for r in con.execute('SELECT type FROM type_stats WHERE count > 0')] + list(OWN_TABLES)
    for p in TYPE_PREFIXES:
        if p + name in known:
            return p + name
    low = name.lower()
    hits = [k for k in known if k.lower().endswith(low)]
    if len(hits) == 1:
        return hits[0]
    hits = hits or sorted(k for k in known if low in k.lower())
    raise ValueError(f'no records of type {name!r}' + (f'; did you mean one of {hits[:8]}?' if hits else
                     '; status() lists every type held'))


def read_health_records(record_type, date_from=None, date_to=None, limit=500):
    f, t = _range(date_from, date_to, 7)
    limit = max(1, min(int(limit or 500), MAX_RECORDS))
    con = db.reader()
    typ = _resolve_type(con, record_type)
    lo = f + 'T00:00:00Z'
    hi = (dt.date.fromisoformat(t) + dt.timedelta(days=1)).isoformat() + 'T00:00:00Z'
    table, col = OWN_TABLES.get(typ, ('samples', 'start_utc'))
    where = f'{col} >= ? AND {col} < ? AND deleted_at IS NULL' + (' AND type = ?' if table == 'samples' else '')
    args = [lo, hi] + ([typ] if table == 'samples' else [])
    rows = con.execute(f'SELECT * FROM {table} WHERE {where} ORDER BY {col} DESC LIMIT ?', args + [limit + 1]).fetchall()
    out = []
    for r in rows[:limit]:
        d = {k: r[k] for k in r.keys() if k not in ('deleted_at', 'received_at', 'type')}
        for k in [k for k in d if k.endswith('_json')]:
            v = d.pop(k)
            d[k[:-5]] = json.loads(v) if v else None
        if table == 'workouts':
            h = con.execute('SELECT AVG(bpm), MAX(bpm), COUNT(*) FROM workout_hr WHERE workout_uuid = ?', (r['uuid'],)).fetchone()
            if h[2]:
                d.update(avg_hr=round(h[0]), max_hr=round(h[1]))
        d['local'] = T.local(r[col], r['tz']).strftime('%Y-%m-%d %H:%M')
        out.append(_clean(d))
    return dict(type=typ, date_from=f, date_to=t, count=len(out), truncated=len(rows) > limit, records=out,
                note='Newest first. Times are UTC, with the local time beside them.')


def read_documents(kind=None):
    docs = documents.listing(db.reader(), kind)
    return dict(documents=[_clean({k: v for k, v in d.items() if k != 'structured'}) | dict(has_summary=d['structured'] is not None)
                           for d in docs])


def read_plans():
    return dict(plans=[dict(id=p['id'], name=p['name'], days=len(p['plan'].get('days') or []), updated_at=p['updated_at'])
                       for p in plans.listing(db.reader())])


def read_plan(plan_id):
    con = db.reader()
    p = plans.one(con, plan_id)
    if not p:
        if plan_id == 'current':
            return dict(result=training_week.NO_PLAN)
        raise ValueError(f'no plan {plan_id!r}; workout_plans() lists them')
    sch = training_week.schedule(p)
    if plan_id == 'current':
        p = dict(p, schedule=sch, this_week=training_week.summary(con, p) if sch else None)
    return p


def write_move_day(from_date, to_date):
    with db.write_lock:
        con = db.writer()
        with con:
            plan = plans.one(con, 'current')
            value = training_week.move(con, plan, from_date, to_date)
            settings.put(con, 'week_changes', value, origin='agent')
            return dict(result='moved', this_week=training_week.summary(con, plan))


def read_document(document_id):
    d = documents.one(db.reader(), document_id)
    if not d:
        raise ValueError(f'no document {document_id!r}; documents() lists them')
    return _clean(d)


def read_food_entries(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 7)
    con = db.reader()
    lo = (dt.date.fromisoformat(f) - dt.timedelta(days=1)).isoformat()
    hi = (dt.date.fromisoformat(t) + dt.timedelta(days=1)).isoformat()
    entries = [_clean(e) for e in food.rows(con, lo, hi, newest_first=False) if f <= e['local'][:10] <= t]
    days = {}
    for e in entries:
        tot = days.setdefault(e['local'][:10], dict(entries=0, kcal=0, protein_g=0, carbs_g=0, fat_g=0, fibre_g=0))
        tot['entries'] += 1
        for k in ('kcal', 'protein_g', 'carbs_g', 'fat_g', 'fibre_g'):
            tot[k] = round(tot[k] + (e.get(k) or 0), 1)
    return dict(date_from=f, date_to=t, totals_by_day=days, entries=entries, target=food.target(con))


# ---------------------------------------------------------------- writes
def write_food(name, kcal, meal=None, protein_g=None, carbs_g=None, fat_g=None, fibre_g=None, sugar_g=None,
               sat_fat_g=None, salt_g=None, serving_g=None, brand=None, eaten_at=None, entry_id=None):
    item = dict(logged_at=_when(eaten_at, 'eaten_at'), time_zone=HOME_TZ, meal=meal, name=name, brand=brand, source='quick',
                serving_g=serving_g, kcal=kcal, protein_g=protein_g, carbs_g=carbs_g, fat_g=fat_g, fibre_g=fibre_g,
                sugar_g=sugar_g, sat_fat_g=sat_fat_g, salt_g=salt_g)
    item['id'] = _entry_id('food', entry_id, item)
    item['logged_by'] = 'claude'   # kept in extra
    result = _write(food.store, item, 'food_log', not entry_id)
    row = db.reader().execute('SELECT * FROM food_log WHERE id = ?', (item['id'],)).fetchone()
    return dict(result=result, entry=_clean(food.as_dict(row)) if row else None)


def write_weight(weight_kg, body_fat_pct=None, measured_at=None, entry_id=None):
    item = dict(measured_at=_when(measured_at, 'measured_at'), time_zone=HOME_TZ, weight_kg=weight_kg,
                body_fat_pct=body_fat_pct, source='Claude')
    if not isinstance(weight_kg, (int, float)) or isinstance(weight_kg, bool) or not 20 <= weight_kg <= 400:
        raise ValueError('weight_kg must be between 20 and 400')
    if body_fat_pct is not None and not 2 <= body_fat_pct <= 75:
        raise ValueError('body_fat_pct must be between 2 and 75')
    item['id'] = _entry_id('weight', entry_id, item)
    result = _write(weighins.store, item, 'weighins', not entry_id)
    row = db.reader().execute('SELECT * FROM weighins WHERE id = ?', (item['id'],)).fetchone()
    return dict(result=result, weigh_in=_clean(weighins.as_dict(row)) if row else None)


def write_dose(drug, dose_mg=None, site=None, notes=None, taken_at=None, entry_id=None):
    item = dict(taken_at=_when(taken_at, 'taken_at'), time_zone=HOME_TZ, drug=drug, dose_mg=dose_mg, site=site, notes=notes)
    item['id'] = _entry_id('dose', entry_id, item)
    result = _write(doses.store, item, 'doses', not entry_id)
    row = db.reader().execute('SELECT * FROM doses WHERE id = ?', (item['id'],)).fetchone()
    return dict(result=result, dose=_clean(doses.as_dict(row)) if row else None)


class TrainingSet(BaseModel):
    reps: int = Field(ge=0, description='Reps done')
    weight_kg: Optional[float] = Field(None, ge=0, description='Weight in kg; empty for bodyweight')
    rir: Optional[float] = Field(None, ge=0, le=10, description='Reps in reserve')
    kind: str = Field('working', description='warmup, working, drop or failure')


class TrainingExercise(BaseModel):
    name: str = Field(description='Exercise name, e.g. Barbell Bench Press')
    exercise_id: Optional[str] = Field(None, description='free-exercise-db id, or a saved machine (custom-...) from find_machine / add_machine')
    effort: Optional[str] = Field(None, description='How it felt: easy, right or hard')
    sets: List[TrainingSet]


def write_food_target(kcal=None, protein_g=None, carbs_g=None, fat_g=None, fibre_g=None):
    given = dict(kcal=kcal, protein_g=protein_g, carbs_g=carbs_g, fat_g=fat_g, fibre_g=fibre_g)
    with db.write_lock:
        con = db.writer()
        with con:
            cur = food.target(con) or {}
            body = dict(cur.get('extra') or {})   # e.g. weekly_loss_pct, which the weekly check-in uses
            body.update({k: cur.get(k) for k in food.TARGET_KEYS})
            body.update({k: v for k, v in given.items() if v is not None})
            body['set_by'] = 'claude'
            try:
                return dict(result='set', target=food.set_target(con, body, origin='agent'))
            except Reject as e:
                raise ValueError(str(e))


def write_training(name, started, exercises, ended=None, notes=None, session_id=None):
    item = dict(started=_when(started, 'started'), ended=_when(ended, 'ended') if ended else None, time_zone=HOME_TZ,
                name=name, notes=notes,
                exercises=[dict(e if isinstance(e, dict) else e.model_dump(), order=i) for i, e in enumerate(exercises)])
    item['id'] = _entry_id('training', session_id, item)
    item['logged_by'] = 'claude'   # kept in extra
    with db.write_lock:
        con = db.writer()
        with con:
            res = training.store(con, [item], origin='agent')
    if res['rejected']:
        raise ValueError(res['rejected'][0]['reason'])
    row = db.reader().execute('SELECT * FROM training_sessions WHERE id = ?', (item['id'],)).fetchone()
    return dict(result='new' if res['accepted'] else 'replaced (same id)', session=_clean(training.as_dict(db.reader(), row)))


def write_delete(kind, entry_id):
    if kind not in DELETABLE:
        raise ValueError('kind must be ' + ', '.join(DELETABLE))
    table, key, _ = DELETABLE[kind]
    with db.write_lock:
        con = db.writer()
        with con:
            n = changes.soft_delete(con, kind, entry_id, 'agent')
            there = con.execute(f'SELECT 1 FROM {table} WHERE {key} = ?', (entry_id,)).fetchone()
    if n:
        return dict(result='deleted', kind=kind, id=entry_id)
    return dict(result='already deleted' if there else 'not found', kind=kind, id=entry_id)


def write_document(document_id, title, kind=None, issued_on=None, provider=None, notes=None, structured=None, replace=False):
    body = dict(title=title, kind=kind, issued_on=issued_on, provider=provider, notes=notes, structured=structured)
    con = db.reader()
    old = documents.one(con, document_id)
    if old:
        same = all(old.get(k) == v for k, v in body.items())
        if same:
            return dict(result='already stored', document=_clean(old))
        if not replace:
            raise ValueError(f'a document {document_id!r} already exists with different content; pass replace=true to overwrite it')
    with db.write_lock:
        w = db.writer()
        with w:
            try:
                documents.put(w, document_id, body, origin='agent')
            except documents.Bad as e:
                raise ValueError(str(e))
    return dict(result='replaced' if old else 'new', document=_clean(documents.one(db.reader(), document_id)))


def _edit(table, module, kind, rid, fields):
    """Change some fields of one food entry, dose or weigh-in in place (same id), checked as a new one would be."""
    with db.write_lock:
        con = db.writer()
        with con:
            r = con.execute(f'SELECT * FROM {table} WHERE id = ? AND deleted_at IS NULL', (rid,)).fetchone()
            if not r:
                raise ValueError(f'no {kind} {rid!r} (or it was deleted); the read tools show the ids')
            item = {}
            for c in module.COLS:
                if c == 'extra_json':
                    item.update(json.loads(r[c]) if r[c] else {})
                elif c.endswith('_json'):
                    item[c[:-5]] = json.loads(r[c]) if r[c] else None
                else:
                    item[c] = r[c]
            item.update({k: v for k, v in fields.items() if v is not None})
            try:
                row = module._row(item)
            except Reject as e:
                raise ValueError(str(e))
            cols = [c for c in module.COLS if c != 'id']
            con.execute(f'UPDATE {table} SET {", ".join(c + " = ?" for c in cols)}, updated_at = ?, origin = ? WHERE id = ?',
                        [row[c] for c in cols] + [T.now(), 'agent', rid])
            db.record_change(con, kind, rid, 'upsert', 'agent')
    return _clean(module.as_dict(db.reader().execute(f'SELECT * FROM {table} WHERE id = ?', (rid,)).fetchone()))


def edit_food(entry_id, **fields):
    if fields.get('eaten_at'):
        fields['logged_at'] = _when(fields.pop('eaten_at'), 'eaten_at')
    fields.pop('eaten_at', None)
    return dict(result='updated', entry=_edit('food_log', food, 'food', entry_id, fields))


def edit_dose(dose_id, **fields):
    if fields.get('taken_at'):
        fields['taken_at'] = _when(fields['taken_at'], 'taken_at')
    return dict(result='updated', dose=_edit('doses', doses, 'dose', dose_id, fields))


def edit_weigh_in(weigh_in_id, **fields):
    if fields.get('measured_at'):
        fields['measured_at'] = _when(fields['measured_at'], 'measured_at')
    if fields.get('weight_kg') is not None and not 20 <= fields['weight_kg'] <= 400:
        raise ValueError('weight_kg must be between 20 and 400')
    return dict(result='updated', weigh_in=_edit('weighins', weighins, 'weigh_in', weigh_in_id, fields))


def edit_training(session_id, name=None, started=None, ended=None, notes=None, exercises=None):
    con = db.reader()
    r = con.execute('SELECT * FROM training_sessions WHERE id = ? AND deleted_at IS NULL', (session_id,)).fetchone()
    if not r:
        raise ValueError(f'no training session {session_id!r} (or it was deleted); training_sessions shows the ids')
    cur = training.as_dict(con, r)
    item = {k: cur[k] for k in ('id', 'started', 'ended', 'time_zone', 'name', 'plan_day', 'hk_workout_uuid', 'notes', 'exercises')}
    item.update(cur.get('extra') or {})
    if name is not None: item['name'] = name
    if notes is not None: item['notes'] = notes
    if started: item['started'] = _when(started, 'started')
    if ended: item['ended'] = _when(ended, 'ended')
    if exercises is not None:
        item['exercises'] = [dict(e if isinstance(e, dict) else e.model_dump(), order=i) for i, e in enumerate(exercises)]
    with db.write_lock:
        w = db.writer()
        with w:
            res = training.store(w, [item], origin='agent')
    if res['rejected']:
        raise ValueError(res['rejected'][0]['reason'])
    r = db.reader().execute('SELECT * FROM training_sessions WHERE id = ?', (session_id,)).fetchone()
    return dict(result='updated', session=_clean(training.as_dict(db.reader(), r)))


class PlanExercise(BaseModel):
    name: str
    sets: Optional[int] = Field(None, ge=0)
    reps: Optional[Union[int, str]] = Field(None, description='A number or a range like "8-10"')


class PlanDay(BaseModel):
    name: str
    exercises: List[PlanExercise] = []
    cardio: Optional[str] = None


def _put_doc(docs, doc_id, body):
    with db.write_lock:
        con = db.writer()
        with con:
            try:
                res = docs.put(con, doc_id, body, origin='agent')
            except plans.Bad as e:
                raise ValueError(str(e))
    return dict(result='new' if res['created'] else 'replaced', **{docs.out_key: docs.one(db.reader(), doc_id)})


def write_plan(name, days, notes=None, plan_id='current'):
    body = dict(name=name, days=[d if isinstance(d, dict) else d.model_dump() for d in days], notes=notes)
    old = plans.one(db.reader(), plan_id)
    if old:   # keep what Claude doesn't set, such as the app's schedule
        body = dict({k: v for k, v in old['plan'].items() if k not in body}, **body)
    return _put_doc(plans.PLANS, plan_id, body)


def write_routine(routine_id, name, routine):
    return _put_doc(plans.ROUTINES, routine_id, dict(routine or {}, name=name))


def write_fast(started_at, ended_at=None, goal_hours=None, notes=None, fast_id=None):
    body = dict(started_at=_when(started_at, 'started_at'), ended_at=_when(ended_at, 'ended_at') if ended_at else None,
                goal_hours=goal_hours, notes=notes, time_zone=HOME_TZ)
    fid = fast_id or str(uuid.uuid5(ID_SPACE, 'fast' + body['started_at']))   # the same fast when it's ended later
    with db.write_lock:
        con = db.writer()
        with con:
            try:
                res = fasts.put(con, fid, body, origin='agent')
            except Reject as e:
                raise ValueError(str(e))
    return dict(result='new' if res['created'] else 'replaced', fast=fasts.one(db.reader(), fid))


def write_setting(key, value):
    with db.write_lock:
        con = db.writer()
        with con:
            try:
                if key == 'food_target':
                    food.set_target(con, value, origin='agent')
                else:
                    settings.put(con, key, value, origin='agent')
            except (Reject, settings.Bad) as e:
                raise ValueError(str(e))
    return dict(result='set', setting=settings.one(db.reader(), key))


def write_bp(systolic, diastolic, pulse=None, measured_at=None, notes=None, entry_id=None):
    when = _when(measured_at, 'measured_at')
    rid = _entry_id('bp', entry_id, dict(at=when, s=systolic, d=diastolic, p=pulse))
    with db.write_lock:
        con = db.writer()
        with con:
            rid = _live_id(con, 'bp_readings', rid, not entry_id)
            try:
                result = readings.add_bp(con, rid, when, systolic, diastolic, pulse, notes)
            except Reject as e:
                raise ValueError(str(e))
    return dict(result=result, reading=readings.one(db.reader(), 'bp_readings', rid))


def write_glucose(value, unit='mmol/L', context=None, measured_at=None, notes=None, entry_id=None):
    if unit not in ('mmol/L', 'mg/dL'):
        raise ValueError('unit must be mmol/L or mg/dL')
    mmol = value / 18.0 if unit == 'mg/dL' else value
    when = _when(measured_at, 'measured_at')
    rid = _entry_id('glucose', entry_id, dict(at=when, v=round(mmol, 2), c=context))
    with db.write_lock:
        con = db.writer()
        with con:
            rid = _live_id(con, 'glucose_readings', rid, not entry_id)
            try:
                result = readings.add_glucose(con, rid, when, mmol, context, notes)
            except Reject as e:
                raise ValueError(str(e))
    return dict(result=result, reading=readings.one(db.reader(), 'glucose_readings', rid))


# ---------------------------------------------------------------- the MCP server
INSTRUCTIONS = """George's own health data from his Health Sync server: Apple Health, Apple Watch, his smart scale,
WHOOP, food log, medication doses and strength training. Dates are local dates (Europe/London) written YYYY-MM-DD.
Ranges default to the last couple of weeks and return at most 400 days. Figures are measurements, not scores.
The read tools change nothing. Every tool whose description starts with WRITES changes the database, and the app
picks the change up the next time it syncs: confirm with George before calling one."""


def build(status_fn, profile_fn):
    """The FastMCP server with every tool. status_fn and profile_fn come from main.py (they also serve /api/v1)."""
    mcp = FastMCP('Health Sync', instructions=INSTRUCTIONS, host='0.0.0.0',   # not localhost: no Host-header check,
                  streamable_http_path='/mcp', stateless_http=True, json_response=True)   # the token guards it instead
    mcp._mcp_server.version = __version__   # report Health Sync's version, not the SDK's

    def read(fn):
        async def call(*a):
            return await run_in_threadpool(fn, *a)
        return call

    @mcp.tool(annotations=ToolAnnotations(title='Daily summary', **READ))
    async def daily(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """One row per day: steps, distance, exercise minutes, active energy, resting and walking heart rate, VO2 max,
        blood oxygen, sleep, weight, body fat, lean mass, workouts by kind, blood pressure, and food eaten (calories,
        protein, carbs, fat, fibre). Sleep counts on the morning he woke up. Empty fields are left out.
        date_from and date_to are inclusive; default is the last 14 days."""
        return await read(read_daily)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Usual ranges', **READ))
    async def baselines() -> dict:
        """His usual range for each daily measure (resting heart rate, HRV, sleep, steps, active energy, walking heart
        rate, blood oxygen, weight, blood pressure, calories eaten): the middle of days 8 to 97 back, low and high
        edges, the last 7 days' average, whether that is normal, high or low, how many recent days in a row were
        outside the range, and when a measure stepped to a new level, if it did."""
        return await run_in_threadpool(lambda: insights.baselines(db.reader()))

    @mcp.tool(annotations=ToolAnnotations(title='Weekly check-in', **READ))
    async def weekly_checkin(week: Optional[str] = None) -> dict:
        """The weekly check-in for the Monday-to-Sunday week containing `week` (default: the last complete week):
        short lines on weight trend, fat and lean change, food against target, sleep, daily rhythm, measures outside
        their usual range, training and doses. Each line has a tone: good, neutral or watch."""
        return await read(read_checkin)(week)

    @mcp.tool(annotations=ToolAnnotations(title='Weigh-ins', **READ))
    async def weigh_ins(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Every weigh-in: weight, BMI, body fat %, lean mass, and from his smart scale muscle, water, bone, visceral
        fat, BMR and impedance. Apple Health and scale readings of the same weigh-in are merged. Times are UTC with a
        `local` time beside them. Default is the last 90 days."""
        return await read(read_weigh_ins)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Sleep', **READ))
    async def sleep(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Each night, listed on the date he woke up: hours asleep, bedtime (hours after midnight; above 24 is after
        midnight), deep and REM share, awakenings, heart rate and HRV asleep. Default is the last 14 nights. WHOOP's
        own sleep figures are in whoop_daily."""
        return await read(read_sleep)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Food log', **READ))
    async def food_log(date: Optional[str] = None) -> dict:
        """Everything logged as eaten on one local day (default today), in time order: meal, name, brand, serving and
        macros, with the day's totals and the current daily target."""
        return await read(read_food_log)(date)

    @mcp.tool(annotations=ToolAnnotations(title='Food target', **READ))
    async def food_target() -> dict:
        """The current daily food target set in the app: calories, and protein, carbs, fat and fibre in grams.
        Null if none is set."""
        return await run_in_threadpool(lambda: dict(target=food.target(db.reader())))

    @mcp.tool(name='doses', annotations=ToolAnnotations(title='Medication doses', **READ))
    async def doses_taken(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Medication doses taken (such as tirzepatide injections), newest first: drug, amount in mg, injection site,
        notes, time. Default is the last 120 days."""
        return await read(read_doses)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Strength training', **READ))
    async def training_sessions(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Strength-training sessions, newest first, with each exercise and every set (kind, weight in kg, reps, reps
        in reserve) and how the exercise felt. Default is the last 30 days."""
        return await read(read_training)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='WHOOP days', **READ))
    async def whoop_daily(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """WHOOP strap days, newest first, by the day woken on: sleep times and stages, naps, resting heart rate, HRV,
        breathing rate, strain level and why, minutes at high heart rate, and illness signs. Plain figures, no scores.
        Default is the last 14 days."""
        return await read(read_whoop)(date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Server status', **READ))
    async def status() -> dict:
        """The server's version, how many records it holds by type, the newest record, the last upload from the phone
        and the database size. Useful to see how fresh the data is."""
        return await run_in_threadpool(status_fn)

    @mcp.tool(annotations=ToolAnnotations(title='Log food', **WRITE))
    async def log_food(name: str, kcal: float, meal: Optional[str] = None, protein_g: Optional[float] = None,
                       carbs_g: Optional[float] = None, fat_g: Optional[float] = None, fibre_g: Optional[float] = None,
                       sugar_g: Optional[float] = None, sat_fat_g: Optional[float] = None, salt_g: Optional[float] = None,
                       serving_g: Optional[float] = None, brand: Optional[str] = None, eaten_at: Optional[str] = None,
                       entry_id: Optional[str] = None) -> dict:
        """WRITES to the database: adds one food entry to the food log. meal is breakfast, lunch, dinner or snack.
        eaten_at is an ISO time, default now. Calling again with the same entry_id (returned in the result) stores
        nothing new, so retries are safe. The entry shows in food_log here, but it isn't written to Apple Health, so
        the phone and the daily calorie totals won't include it. Confirm with George before logging."""
        return await run_in_threadpool(write_food, name, kcal, meal, protein_g, carbs_g, fat_g, fibre_g, sugar_g, sat_fat_g,
                                       salt_g, serving_g, brand, eaten_at, entry_id)

    @mcp.tool(annotations=ToolAnnotations(title='Log weight', **WRITE))
    async def log_weight(weight_kg: float, body_fat_pct: Optional[float] = None, measured_at: Optional[str] = None,
                         entry_id: Optional[str] = None) -> dict:
        """WRITES to the database: adds one weigh-in (kg, and body fat % if known). measured_at is an ISO time,
        default now. Calling again with the same entry_id stores nothing new. It shows in weigh_ins, but isn't
        written to Apple Health, so the daily weight column and usual ranges won't include it. Confirm with George
        before logging."""
        return await run_in_threadpool(write_weight, weight_kg, body_fat_pct, measured_at, entry_id)

    @mcp.tool(annotations=ToolAnnotations(title='Log dose', **WRITE))
    async def log_dose(drug: str, dose_mg: Optional[float] = None, site: Optional[str] = None, notes: Optional[str] = None,
                       taken_at: Optional[str] = None, entry_id: Optional[str] = None) -> dict:
        """WRITES to the database: adds one medication dose. site is abdomen-left, abdomen-right, thigh-left,
        thigh-right, arm-left, arm-right or empty. taken_at is an ISO time, default now. Calling again with the same
        entry_id stores nothing new. The app's dose log reads the same table. Confirm with George before logging."""
        return await run_in_threadpool(write_dose, drug, dose_mg, site, notes, taken_at, entry_id)

    @mcp.tool(annotations=ToolAnnotations(title='One day in detail', **READ))
    async def day(date: Optional[str] = None, minute_detail: bool = False) -> dict:
        """One local day in detail (default today): the daily summary row, every measure the Watch tracks that day with
        its total or range, steps each hour, heart rate through the day, the night's sleep (woken that morning) with
        time in each stage, workouts with heart rate, blood pressure, weigh-ins, food and the WHOOP day. Heart rate is
        10-minute averages unless minute_detail is true, which also adds per-minute readings and sleep segments."""
        return await run_in_threadpool(read_day, date, minute_detail)

    @mcp.tool(annotations=ToolAnnotations(title='Daily rhythm', **READ))
    async def daily_rhythm(week: Optional[str] = None) -> dict:
        """Daily rhythm for the Monday-to-Sunday week containing `week` (default the last complete week): sleep
        regularity (0-100, 100 = same sleep times every day), the 24-hour heart-rate rhythm (average level, swing, the
        clock hour it peaks and bottoms out), and social jet lag (how much later he sleeps at weekends, in hours), each
        with his usual from the weeks before."""
        return await run_in_threadpool(read_rhythm, week)

    @mcp.tool(annotations=ToolAnnotations(title='Apple Health records', **READ))
    async def health_records(record_type: str, date_from: Optional[str] = None, date_to: Optional[str] = None,
                             limit: int = 500) -> dict:
        """Raw Apple Health records of one type, newest first, for any of the ~190 types the phone sends: e.g.
        BloodPressureSystolic, HeartRateVariabilitySDNN, RestingHeartRate, BodyMass, OxygenSaturation, SleepAnalysis
        (sleep stages), Workout (with average and max heart rate), Electrocardiogram, MindfulSession, StateOfMind.
        The short name or the full HealthKit identifier both work; status() lists every type held. Dates are UTC days,
        default the last 7; at most 5,000 records (truncated says if there were more)."""
        return await run_in_threadpool(read_health_records, record_type, date_from, date_to, limit)

    @mcp.tool(annotations=ToolAnnotations(title='Profile', **READ))
    async def profile() -> dict:
        """His profile from the phone: date of birth, biological sex, blood type and the rest of Apple Health's
        characteristics, plus height (set on the dashboard, else Apple Health's latest)."""
        return await run_in_threadpool(profile_fn)

    @mcp.tool(name='documents', annotations=ToolAnnotations(title='Documents', **READ))
    async def documents_list(kind: Optional[str] = None) -> dict:
        """Reports kept with the health data, such as the pharmacogenomic (DNA medication) report or blood tests:
        id, kind, title, date, provider, notes, whether it has a structured summary. Use document(id) for one in full."""
        return await run_in_threadpool(read_documents, kind)

    @mcp.tool(annotations=ToolAnnotations(title='Workout plans', **READ))
    async def workout_plans() -> dict:
        """His strength-training plans from the app: id, name, how many days, when last changed. The plan in use has
        id "current". Use workout_plan(id) for the days and exercises."""
        return await run_in_threadpool(read_plans)

    @mcp.tool(annotations=ToolAnnotations(title='One workout plan', **READ))
    async def workout_plan(plan_id: str = 'current') -> dict:
        """One workout plan in full, as the app sent it (default the plan in use): each day with its exercises (sets
        and reps) and any cardio, plus notes. For the plan in use, also its schedule (training weekdays, 1 = Sunday,
        session minutes, next day) and this_week: the dates he trains this week after any moves, and whether it's a
        lighter week. training_sessions shows what was actually lifted."""
        return await run_in_threadpool(read_plan, plan_id)

    @mcp.tool(annotations=ToolAnnotations(title='Move a training day', **WRITE))
    async def move_training_day(from_date: str, to_date: str) -> dict:
        """WRITES to the database: moves one of this week's training days (Monday to Sunday) to another day of this
        week, e.g. from_date 2026-12-09 to_date 2026-12-10. Refused if from_date isn't a training day, to_date already
        is one, or either is outside this week. The app shows the move when it syncs. Confirm with George first."""
        return await run_in_threadpool(write_move_day, from_date, to_date)

    @mcp.tool(annotations=ToolAnnotations(title='One document', **READ))
    async def document(document_id: str) -> dict:
        """One stored document in full, with its structured summary (e.g. each gene and what it means for which
        medicines). The PDF itself isn't returned."""
        return await run_in_threadpool(read_document, document_id)

    @mcp.tool(annotations=ToolAnnotations(title='Food over a range', **READ))
    async def food_entries(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Every food log entry across a range of local days (default the last 7), in time order, with totals for
        each day and the current target."""
        return await run_in_threadpool(read_food_entries, date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Set food target', **WRITE))
    async def set_food_target(kcal: Optional[float] = None, protein_g: Optional[float] = None, carbs_g: Optional[float] = None,
                              fat_g: Optional[float] = None, fibre_g: Optional[float] = None) -> dict:
        """WRITES to the database: changes the daily food target the server holds (only the figures given; the rest
        stay). The dashboard, food_log and the weekly check-in measure against it. The app works out its own target
        and isn't changed by this; the next time the app's target changes, it sends it here and replaces this one.
        Confirm with George first."""
        return await run_in_threadpool(write_food_target, kcal, protein_g, carbs_g, fat_g, fibre_g)

    @mcp.tool(annotations=ToolAnnotations(title='Log training session', **WRITE))
    async def log_training_session(name: str, started: str, exercises: List[TrainingExercise], ended: Optional[str] = None,
                                   notes: Optional[str] = None, session_id: Optional[str] = None) -> dict:
        """WRITES to the database: adds one strength-training session with its exercises and sets. started and ended
        are ISO times. Calling again with the same session_id (returned in the result) replaces that session rather
        than adding another. It shows in training_sessions and the weekly check-in, but isn't an Apple Health workout,
        so it won't appear in the app's activity or the daily workout minutes. Confirm with George first."""
        return await run_in_threadpool(write_training, name, started, exercises, ended, notes, session_id)

    @mcp.tool(annotations=ToolAnnotations(title='Delete an entry', **DELETE))
    async def delete_entry(kind: str, entry_id: str) -> dict:
        """WRITES to the database: deletes one entry. kind is food, dose, training, weigh_in, document, plan,
        routine, fast, setting (entry_id = its key), bp or glucose;
        entry_id is the id the read tools show. The row is kept, marked deleted, so it disappears from every read.
        Deleting food or a weigh-in the phone logged doesn't remove it from Apple Health, so daily totals still count
        it. The app sends its plan again when it changes, which brings a deleted plan back. Always confirm the exact
        entry with George first."""
        return await run_in_threadpool(write_delete, kind, entry_id)

    @mcp.tool(annotations=ToolAnnotations(title='Save a document', **WRITE))
    async def save_document(document_id: str, title: str, kind: Optional[str] = None, issued_on: Optional[str] = None,
                            provider: Optional[str] = None, notes: Optional[str] = None,
                            structured: Optional[dict] = None, replace: bool = False) -> dict:
        """WRITES to the database: stores a report or result (e.g. blood test results) as a document. document_id is
        letters, digits, dot, dash or underscore (e.g. bloods-2026-12-07). issued_on is YYYY-MM-DD. structured holds
        the figures as JSON (e.g. {"ferritin_ug_l": 85}). Saving the same content again stores nothing new; different
        content under an existing id is refused unless replace is true. No files (PDFs). Confirm with George first."""
        return await run_in_threadpool(write_document, document_id, title, kind, issued_on, provider, notes, structured, replace)

    return mcp


class _Guard:
    """Checks the bearer token, then hands the request to the MCP app. The phone's token and AI tokens with the write
    scope may call every tool; a read-scope AI token (ai_tokens.py) gets a JSON-RPC error for any tool that writes."""
    def __init__(self, inner, token_fn, writes_fn):
        self.inner, self.token_fn, self.writes_fn = inner, token_fn, writes_fn

    @staticmethod
    async def _reply(send, status, body, headers=()):
        await send({'type': 'http.response.start', 'status': status, 'headers': [
            (b'content-type', b'application/json'), (b'content-length', str(len(body)).encode())] + list(headers)})
        await send({'type': 'http.response.body', 'body': body})

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.inner(scope, receive, send)
        h = dict(scope['headers']).get(b'authorization', b'').decode('latin-1')
        scheme, _, given = h.partition(' ')
        given = given.strip() if scheme.lower() == 'bearer' else ''
        if given and hmac.compare_digest(given.encode(), self.token_fn().encode()):
            return await self.inner(scope, receive, send)
        found = ai_tokens.check(given) if given else None
        if not found:
            return await self._reply(send, 401, b'{"detail":"missing or wrong token"}', [(b'www-authenticate', b'Bearer')])
        if found[1] == 'write':
            return await self.inner(scope, receive, send)
        # Read only: look at the JSON-RPC body before passing it on.
        chunks, more = [], True
        while more:
            m = await receive()
            if m['type'] == 'http.disconnect':
                return
            chunks.append(m.get('body', b''))
            more = m.get('more_body', False)
        body = b''.join(chunks)
        try:
            msg = json.loads(body) if body else None
        except ValueError:
            msg = None
        calls = msg if isinstance(msg, list) else [msg]
        writes = self.writes_fn()
        for c in calls:
            if isinstance(c, dict) and c.get('method') == 'tools/call' and (c.get('params') or {}).get('name') in writes:
                err = dict(jsonrpc='2.0', id=c.get('id'), error=dict(code=-32001, message=(
                    f"This token is read only, so {c['params']['name']} can't run. Make a read-and-write token on the "
                    "server's Connect page to let this assistant change entries.")))
                return await self._reply(send, 200, json.dumps(err, separators=(',', ':')).encode())
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {'type': 'http.request', 'body': body, 'more_body': False}
            return await receive()
        await self.inner(scope, replay, send)


def mount(app, token_fn, status_fn, profile_fn):
    """Add /mcp to the FastAPI app. Returns the FastMCP server (its session_manager must run in the lifespan),
    or None when the SDK isn't installed."""
    if FastMCP is None:
        log.info('MCP endpoint off: the mcp package needs Python 3.10 or newer')
        return None
    from starlette.routing import Route
    mcp = build(status_fn, profile_fn)
    writes = []

    def write_names():
        if not writes:
            writes.extend(t.name for t in mcp._tool_manager.list_tools()
                          if not (t.annotations and t.annotations.readOnlyHint))
        return set(writes)
    app.router.routes.append(Route('/mcp', endpoint=_Guard(mcp.streamable_http_app(), token_fn, write_names)))
    # ------------------------------------------------ changes the app picks up (docs/sync-api.md)
    @mcp.tool(annotations=ToolAnnotations(title='Edit a food entry', **WRITE))
    async def update_food(entry_id: str, name: Optional[str] = None, kcal: Optional[float] = None, meal: Optional[str] = None,
                          protein_g: Optional[float] = None, carbs_g: Optional[float] = None, fat_g: Optional[float] = None,
                          fibre_g: Optional[float] = None, sugar_g: Optional[float] = None, sat_fat_g: Optional[float] = None,
                          salt_g: Optional[float] = None, serving_g: Optional[float] = None, brand: Optional[str] = None,
                          eaten_at: Optional[str] = None) -> dict:
        """WRITES to the database: changes the given fields of one food entry (entry_id from food_log or food_entries);
        the rest stay. The app updates the entry, and its Apple Health record, when it syncs. Confirm with George first."""
        return await run_in_threadpool(lambda: edit_food(entry_id, name=name, kcal=kcal, meal=meal, protein_g=protein_g,
                                                         carbs_g=carbs_g, fat_g=fat_g, fibre_g=fibre_g, sugar_g=sugar_g,
                                                         sat_fat_g=sat_fat_g, salt_g=salt_g, serving_g=serving_g, brand=brand,
                                                         eaten_at=eaten_at))

    @mcp.tool(annotations=ToolAnnotations(title='Edit a dose', **WRITE))
    async def update_dose(dose_id: str, drug: Optional[str] = None, dose_mg: Optional[float] = None, site: Optional[str] = None,
                          notes: Optional[str] = None, taken_at: Optional[str] = None) -> dict:
        """WRITES to the database: changes the given fields of one dose (dose_id from doses); the rest stay.
        Confirm with George first."""
        return await run_in_threadpool(lambda: edit_dose(dose_id, drug=drug, dose_mg=dose_mg, site=site, notes=notes, taken_at=taken_at))

    @mcp.tool(annotations=ToolAnnotations(title='Edit a weigh-in', **WRITE))
    async def update_weigh_in(weigh_in_id: str, weight_kg: Optional[float] = None, body_fat_pct: Optional[float] = None,
                              measured_at: Optional[str] = None) -> dict:
        """WRITES to the database: changes one weigh-in's weight, body fat % or time (weigh_in_id from the weigh-ins
        list's id, which scale weigh-ins have). Confirm with George first."""
        return await run_in_threadpool(lambda: edit_weigh_in(weigh_in_id, weight_kg=weight_kg, body_fat_pct=body_fat_pct,
                                                             measured_at=measured_at))

    @mcp.tool(annotations=ToolAnnotations(title='Edit a training session', **WRITE))
    async def update_training_session(session_id: str, name: Optional[str] = None, started: Optional[str] = None,
                                      ended: Optional[str] = None, notes: Optional[str] = None,
                                      exercises: Optional[List[TrainingExercise]] = None) -> dict:
        """WRITES to the database: changes one strength session (session_id from training_sessions). Fields not given
        stay; exercises, if given, replaces every exercise and set. Confirm with George first."""
        return await run_in_threadpool(edit_training, session_id, name, started, ended, notes, exercises)

    @mcp.tool(annotations=ToolAnnotations(title='Save a workout plan', **WRITE))
    async def put_plan(name: str, days: List[PlanDay], notes: Optional[str] = None, plan_id: str = 'current') -> dict:
        """WRITES to the database: saves a workout plan, replacing the one with that id. plan_id "current" (the
        default) is the plan the app trains from. Each day has a name, exercises (name, sets, reps such as 10 or
        "8-10") and optional cardio. Read workout_plan first and keep what George didn't ask to change. Confirm with
        George first."""
        return await run_in_threadpool(write_plan, name, days, notes, plan_id)

    @mcp.tool(annotations=ToolAnnotations(title='Saved routines', **READ))
    async def routines() -> dict:
        """His saved workout routines from the app, newest change first, each as the app keeps it."""
        return await run_in_threadpool(lambda: dict(routines=plans.ROUTINES.listing(db.reader())))

    @mcp.tool(annotations=ToolAnnotations(title='Save a routine', **WRITE))
    async def put_routine(routine_id: str, name: str, routine: dict) -> dict:
        """WRITES to the database: saves a routine, replacing the one with that id. routine is the routine's JSON in
        the shape routines() shows (keep that shape). Confirm with George first."""
        return await run_in_threadpool(write_routine, routine_id, name, routine)

    @mcp.tool(name='fasts', annotations=ToolAnnotations(title='Fasts', **READ))
    async def fasts_list(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Fasts started in a range of UTC days (default the last 30), newest first: start, end (empty while running),
        hours, goal."""
        f, t = await run_in_threadpool(_range, date_from, date_to, 30)
        return await run_in_threadpool(lambda: dict(fasts=[_clean(x) for x in fasts.rows(db.reader(), f, t)]))

    @mcp.tool(annotations=ToolAnnotations(title='Save a fast', **WRITE))
    async def save_fast(started_at: str, ended_at: Optional[str] = None, goal_hours: Optional[float] = None,
                        notes: Optional[str] = None, fast_id: Optional[str] = None) -> dict:
        """WRITES to the database: starts, logs or ends a fast. Without fast_id, the same started_at is the same fast,
        so calling again with ended_at ends it. To end one the app started, pass its fast_id from fasts.
        Confirm with George first."""
        return await run_in_threadpool(write_fast, started_at, ended_at, goal_hours, notes, fast_id)

    @mcp.tool(name='settings', annotations=ToolAnnotations(title='Settings and goals', **READ))
    async def settings_list() -> dict:
        """The app's settings and goals: food_target (calories and macros), dose_plan (drug, mg, weekday, time,
        reminder), fasting_goal (hours), training (days a week, session length) and any others stored."""
        return await run_in_threadpool(lambda: dict(settings=settings.listing(db.reader())))

    @mcp.tool(annotations=ToolAnnotations(title='Change a setting', **WRITE))
    async def set_setting(key: str, value: Any) -> dict:
        """WRITES to the database: replaces one setting's value. Read settings first and keep its shape, e.g.
        dose_plan {"drug": "Tirzepatide", "mg": 2.5, "weekday": 1, "minutes": 540, "remind": true} (weekday 1 = Sunday,
        minutes after midnight) or fasting_goal {"hours": 16}. Confirm with George first."""
        return await run_in_threadpool(write_setting, key, value)

    @mcp.tool(annotations=ToolAnnotations(title='Log blood pressure', **WRITE))
    async def log_bp(systolic: int, diastolic: int, pulse: Optional[int] = None, measured_at: Optional[str] = None,
                     notes: Optional[str] = None, entry_id: Optional[str] = None) -> dict:
        """WRITES to the database: logs one blood pressure reading (mmHg). The app writes it into Apple Health when it
        syncs. measured_at is an ISO time, default now; the same entry_id again stores nothing new. Confirm with George
        first."""
        return await run_in_threadpool(write_bp, systolic, diastolic, pulse, measured_at, notes, entry_id)

    @mcp.tool(annotations=ToolAnnotations(title='Log glucose', **WRITE))
    async def log_glucose(value: float, unit: str = 'mmol/L', context: Optional[str] = None, measured_at: Optional[str] = None,
                          notes: Optional[str] = None, entry_id: Optional[str] = None) -> dict:
        """WRITES to the database: logs one blood glucose reading in mmol/L or mg/dL. context is fasting, before_meal,
        after_meal, bedtime or random. The app writes it into Apple Health when it syncs. The same entry_id again stores
        nothing new. Confirm with George first."""
        return await run_in_threadpool(write_glucose, value, unit, context, measured_at, notes, entry_id)

    from . import mcp_food   # recipes, saved foods, quick logging, food goal, soaks, experiments, periods
    mcp_food.register(mcp)
    from . import machines
    machines.register(mcp)
    return mcp
