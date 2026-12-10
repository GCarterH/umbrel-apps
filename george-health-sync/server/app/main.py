"""HTTP API (spec 5.2). Run with:  uvicorn app.main:app --host 0.0.0.0 --port 8787"""
import contextlib, datetime as dt, hmac, html, json, logging, os, time
from urllib.parse import quote, urlsplit

import segno
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from . import __version__, ai_tokens, body, config, mcp_server, daily as D, dailycache, dayview, db, documents, doses, food, insights, rhythm, training, whoop, idindex, ingest, plans, spool, timeutil as T, weighins
from . import changes, fasts, library, readings, scans, settings
from .plans import ROUTINES

log = logging.getLogger('healthsync')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
STATE = {}


@contextlib.asynccontextmanager
async def lifespan(app):
    startup()
    if MCP is None:
        yield
    else:
        async with MCP.session_manager.run():   # the /mcp endpoint (mcp_server.py)
            yield


app = FastAPI(title='Health Sync', version=__version__, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=2048)


def startup():
    db.init().close()   # first start after an upgrade counts the existing records once (can take a minute)
    spool.start()
    dailycache.start()
    STATE['token'] = config.get_token()
    url = config.PUBLIC_URL or 'http://<this-machine>:8787'
    payload = config_link(url, STATE['token'])
    print(f'\nHealth Sync {__version__}  data: {config.DATA_DIR}\nToken: {STATE["token"]}\nQR payload: {payload}', flush=True)
    try:
        segno.make(payload, error='m').terminal(compact=True)
    except Exception:   # some log viewers can't show the block characters
        pass
    print('Setup page (token, QR, sync status, CSV export) at /' if config.SETUP_PAGE
          else 'Setup page off (set HEALTHSYNC_SETUP_PAGE=1 to turn it on)', flush=True)


def config_link(url, token):
    return f'healthsync://config?url={quote(url, safe="")}&token={quote(token, safe="")}'


# ---------------------------------------------------------------- auth and bodies
def auth(request: Request):
    h = request.headers.get('authorization', '')
    scheme, _, given = h.partition(' ')
    if scheme.lower() != 'bearer' or not given or not hmac.compare_digest(given.strip().encode(), STATE['token'].encode()):
        raise HTTPException(401, 'missing or wrong token', headers={'WWW-Authenticate': 'Bearer'})


async def upload(request: Request, kind):
    """Check the upload, spool it to disk and answer; the database write happens in the background (spool.py).
    ?wait=1 waits for the write and returns the real counts (used by import_exports.py and the tests)."""
    auth(request)
    t0 = time.monotonic()
    raw = await request.body()
    t1 = time.monotonic()
    try:
        name, recs, res, (t_check, t_spool) = await run_in_threadpool(
            spool.put, kind, raw, request.headers.get('content-encoding', '').lower().strip())
    except spool.BadBody as e:
        headers = {'Retry-After': '30'} if e.status == 503 else None
        if e.status == 503:
            log.info('POST %s: %s', kind, e)
        raise HTTPException(e.status, str(e), headers=headers)
    if res['rejected']:
        log.info('POST %s: rejected %d, e.g. %s', kind, len(res['rejected']), res['rejected'][0])
    log.info('POST %s: %d records, %d KB: receive %.3fs, check %.3fs, spool %.3fs, total %.3fs', kind, len(recs), len(raw) // 1024,
             t1 - t0, t_check, t_spool, time.monotonic() - t0)
    if name and request.query_params.get('wait') in ('1', 'true'):
        done = await run_in_threadpool(spool.wait, name)
        if done is None:
            raise HTTPException(504, 'still writing; the upload is safely queued')
        res = dict(done, rejected=res['rejected'])
    return res


# ---------------------------------------------------------------- uploads
@app.post('/api/v1/samples')
async def post_samples(request: Request):
    return await upload(request, 'samples')


@app.post('/api/v1/workouts')
async def post_workouts(request: Request):
    return await upload(request, 'workouts')


@app.post('/api/v1/ecgs')
async def post_ecgs(request: Request):
    return await upload(request, 'ecgs')


@app.post('/api/v1/deletions')
async def post_deletions(request: Request):
    return await upload(request, 'deletions')


@app.post('/api/v1/have')
async def post_have(request: Request):
    """Which of these uuids does the server not hold yet? Body (gzip or plain): {"type": "<HK identifier>",
    "uuids": [...]}, at most 50,000. Reply {"missing": [...]}: uuids neither stored nor waiting in the upload queue.
    Any type works (samples, sleep, HKWorkoutTypeIdentifier, HKDataTypeIdentifierElectrocardiogram). 503 with
    Retry-After while the id index is still loading after a restart."""
    auth(request)
    t0 = time.monotonic()
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    try:
        body = await run_in_threadpool(_have_body, raw, enc)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    uuids = body.get('uuids') if isinstance(body, dict) else None
    if not isinstance(uuids, list) or not all(isinstance(u, str) for u in uuids):
        raise HTTPException(400, 'expected {"type": "...", "uuids": ["...", ...]}')
    if len(uuids) > 50000:
        raise HTTPException(413, 'at most 50,000 uuids per request')
    if not idindex.ready():
        raise HTTPException(503, 'still loading record ids after a restart; try again shortly', headers={'Retry-After': '30'})
    miss = await run_in_threadpool(idindex.missing, uuids)
    log.info('have %s: %d asked, %d missing, %.3fs', body.get('type'), len(uuids), len(miss), time.monotonic() - t0)
    return {'missing': miss}


def _have_body(raw, enc):
    if enc not in ('', 'identity', 'gzip'):
        raise spool.BadBody(415, f'unsupported Content-Encoding {enc}')
    if enc == 'gzip' or raw[:2] == b'\x1f\x8b':
        import zlib
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            raw = d.decompress(raw, config.MAX_BODY)
        except zlib.error:
            raise spool.BadBody(400, 'body is not valid gzip')
    try:
        return json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        raise spool.BadBody(400, 'body is not valid JSON')


# ---------------------------------------------------------------- reads
def status_data():
    """From the running totals in type_stats: a few rows, however big the database gets."""
    con = db.reader()
    types = {r['type']: dict(count=r['count'], deleted=r['deleted'], newest=r['newest'])
             for r in con.execute('SELECT type, count, deleted, newest FROM type_stats ORDER BY type') if r['count'] or r['deleted']}
    hr = int(db.get_meta(con, 'workout_hr_points', 0))
    last = db.get_meta(con, 'last_upload')
    pages = con.execute('PRAGMA page_count').fetchone()[0] * con.execute('PRAGMA page_size').fetchone()[0]
    wal = config.DB_PATH + '-wal'
    size = pages + (os.path.getsize(wal) if os.path.exists(wal) else 0)
    q_uploads, q_records = spool.queued()
    received, dups = int(db.get_meta(con, 'received_total', 0)), int(db.get_meta(con, 'duplicates_total', 0))
    return dict(version=__version__, total_records=sum(t['count'] for t in types.values()), queued_uploads=q_uploads, queued_records=q_records,
                received_records=received, duplicate_records=dups, counted_since='0.1.9',
                workout_hr_points=hr,
                newest=max((t['newest'] for n, t in types.items() if t['newest'] and not n.startswith(PROFILE)), default=None), last_upload=last,
                database_bytes=size, database_mb=round(size / 1e6, 1), types=types)


@app.get('/api/v1/status')
def get_status(request: Request):
    auth(request)
    return status_data()


PROFILE = 'HKCharacteristicTypeIdentifier'   # profile snapshot (sex, date of birth...): no real time


@app.get('/api/v1/profile')
def get_profile(request: Request):
    """The latest value the phone sent for each profile characteristic, e.g. date of birth."""
    auth(request)
    return profile_data()


def profile_data():
    # A range on type (not LIKE) so SQLite uses the (type, start_utc) index instead of reading every row.
    rows = db.reader().execute('SELECT type, label, value, MAX(received_at) received FROM samples WHERE type >= ? AND type < ? '
                               'AND deleted_at IS NULL GROUP BY type', (PROFILE, PROFILE[:-1] + chr(ord(PROFILE[-1]) + 1))).fetchall()
    return {r['type'][len(PROFILE):]: dict(value=r['label'] if r['label'] is not None else r['value'], received=r['received']) for r in rows}


def _date(s, name):
    try:
        return dt.date.fromisoformat(s).isoformat()
    except (TypeError, ValueError):
        raise HTTPException(400, f'{name} must be YYYY-MM-DD')


@app.post('/api/v1/weighins')
async def post_weighins(request: Request):
    """Scale weigh-ins from the app's Weigh In: {"weighins": [{id, measured_at, time_zone, weight_kg, impedance_ohms,
    bmi, body_fat_pct, lean_mass_kg, muscle_mass_kg, body_water_pct, bone_mass_kg, visceral_fat, bmr_kcal, protein_pct,
    profile{}, scale_model, formula, source, app_version, ...}]}, gzip or plain. Percentages 0-100. An id already stored
    is a duplicate. Fields not listed are kept too (extra). Reply {accepted, duplicates, rejected}."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        b = _have_body(raw, enc)
        items = b.get('weighins') if isinstance(b, dict) else None
        if not isinstance(items, list):
            raise spool.BadBody(400, 'expected {"weighins": [...]}')
        if len(items) > 5000:
            raise spool.BadBody(413, 'at most 5,000 weigh-ins per request')
        with db.write_lock:
            con = db.writer()
            try:
                with con:
                    return weighins.store(con, items)
            except Exception:
                log.exception('storing weigh-ins failed')
                raise
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    log.info('POST weighins: %d new, %d duplicates, %d rejected', res['accepted'], res['duplicates'], len(res['rejected']))
    return res


@app.get('/api/v1/weighins')
def get_weighins(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Every scale weigh-in with all its measurements, newest first. from/to are UTC dates (inclusive), both optional."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=weighins.FIELDS, weighins=weighins.rows(db.reader(), f, t))


@app.post('/api/v1/food')
async def post_food(request: Request):
    """Food log entries from the app: {"food": [{id, logged_at, time_zone, meal, name, brand, barcode, source,
    serving_g, kcal, protein_g, carbs_g, fat_g, sat_fat_g, sugar_g, fibre_g, salt_g, ...}]}, gzip or plain. id is the
    uuid of the entry's DietaryEnergyConsumed sample; an id already stored is a duplicate. Fields not listed are kept too (extra).
    Reply {accepted, duplicates, rejected}."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        b = _have_body(raw, enc)
        items = b.get('food') if isinstance(b, dict) else None
        if not isinstance(items, list):
            raise spool.BadBody(400, 'expected {"food": [...]}')
        if len(items) > 5000:
            raise spool.BadBody(413, 'at most 5,000 food entries per request')
        with db.write_lock:
            con = db.writer()
            try:
                with con:
                    return food.store(con, items)
            except Exception:
                log.exception('storing food entries failed')
                raise
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    log.info('POST food: %d new, %d duplicates, %d rejected', res['accepted'], res['duplicates'], len(res['rejected']))
    return res


@app.delete('/api/v1/food/{food_id}')
async def delete_food(food_id: str, request: Request):
    """Delete a food entry (the row is kept, marked deleted): for entries whose id isn't a Health sample uuid, such as
    Claude's, when they're deleted in Apple Health. 404 if there's no such entry, or it's already deleted."""
    auth(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return food.delete(con, food_id)
    if not await run_in_threadpool(work):
        raise HTTPException(404, 'no such food entry')
    return dict(deleted=food_id)


@app.get('/api/v1/food')
def get_food(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Every food log entry, newest first (deleted ones left out). from/to are UTC dates (inclusive), both optional."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=food.FIELDS, food=food.rows(db.reader(), f, t))


@app.post('/api/v1/doses')
async def post_doses(request: Request):
    """Medication doses from the app: {"doses": [{id, taken_at, time_zone, drug, dose_mg, site, notes, ...}]}, gzip or
    plain. site is abdomen-left/right, thigh-left/right, arm-left/right or null. An id already stored is a duplicate.
    Fields not listed are kept too (extra). Reply {accepted, duplicates, rejected}."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        b = _have_body(raw, enc)
        items = b.get('doses') if isinstance(b, dict) else None
        if not isinstance(items, list):
            raise spool.BadBody(400, 'expected {"doses": [...]}')
        if len(items) > 5000:
            raise spool.BadBody(413, 'at most 5,000 doses per request')
        with db.write_lock:
            con = db.writer()
            with con:
                return doses.store(con, items)
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    log.info('POST doses: %d new, %d duplicates, %d rejected', res['accepted'], res['duplicates'], len(res['rejected']))
    return res


@app.get('/api/v1/doses')
def get_doses(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Every dose, newest first (deleted ones left out). from/to are UTC dates (inclusive), both optional."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=doses.FIELDS, doses=doses.rows(db.reader(), f, t))


@app.delete('/api/v1/doses/{dose_id}')
async def delete_dose(dose_id: str, request: Request):
    """Delete a dose (the row is kept, marked deleted). 404 if there's no such dose, or it's already deleted."""
    auth(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return doses.delete(con, dose_id)
    if not await run_in_threadpool(work):
        raise HTTPException(404, 'no such dose')
    return dict(deleted=dose_id)


@app.post('/api/v1/training')
async def post_training(request: Request):
    """Strength-training sessions with their sets, from the app's workout tracker: one session object, or
    {"sessions": [...]}; gzip or plain. Each session {id, started, ended, time_zone, name, plan_day, hk_workout_uuid,
    notes, exercises: [{exercise_id, name, order, sets: [{order, kind, weight_kg, reps, rir, done_at}]}]} is upserted by
    id (sending it again replaces it and its sets). Reply {accepted (new), updated, rejected}."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        b = _have_body(raw, enc)
        items = b.get('sessions') if isinstance(b, dict) and 'sessions' in b else [b] if isinstance(b, dict) and 'id' in b else None
        if not isinstance(items, list):
            raise spool.BadBody(400, 'expected a session object or {"sessions": [...]}')
        if len(items) > 1000:
            raise spool.BadBody(413, 'at most 1,000 sessions per request')
        with db.write_lock:
            con = db.writer()
            with con:
                return training.store(con, items)
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    log.info('POST training: %d new, %d updated, %d rejected', res['accepted'], res['updated'], len(res['rejected']))
    return res


@app.get('/api/v1/training')
def get_training(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Training sessions with their exercises and sets, newest first (deleted ones left out). from/to are UTC dates."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=training.FIELDS, sessions=training.rows(db.reader(), f, t))


@app.delete('/api/v1/training/{session_id}')
async def delete_training(session_id: str, request: Request):
    """Delete a training session (kept, marked deleted). 404 if there's no such session, or it's already deleted."""
    auth(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return training.delete(con, session_id)
    if not await run_in_threadpool(work):
        raise HTTPException(404, 'no such session')
    return dict(deleted=session_id)


@app.post('/api/v1/whoop/daily')
async def post_whoop_daily(request: Request):
    """WHOOP strap days from the app: {"days": [{day, time_zone, illness_warning, sleep_start, sleep_end, asleep_min,
    in_bed_min, deep_min, rem_min, light_min, sleep_estimated, nap_min, resting_hr, hrv_rmssd_ms, hrv_sdnn_ms,
    breathing_rate, strain_level, strain_because, strain_load, high_hr_min, lift_sets, illness_signs}]}, gzip or
    plain. Upserted by day: a resend replaces it. Reply {accepted (new), updated, rejected: [{day, reason}]}."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        b = _have_body(raw, enc)
        items = b.get('days') if isinstance(b, dict) else None
        if not isinstance(items, list):
            raise spool.BadBody(400, 'expected {"days": [...]}')
        if len(items) > 5000:
            raise spool.BadBody(413, 'at most 5,000 days per request')
        with db.write_lock:
            con = db.writer()
            with con:
                return whoop.store(con, items)
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    log.info('POST whoop/daily: %d new, %d updated, %d rejected', res['accepted'], res['updated'], len(res['rejected']))
    return res


@app.get('/api/v1/whoop/daily')
def get_whoop_daily(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """WHOOP strap days, newest first. from/to are local dates (the day woken on), both optional."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=whoop.FIELDS, days=whoop.rows(db.reader(), f, t))


@app.get('/api/v1/baselines')
def get_baselines(request: Request):
    """Your usual range for each daily measure (median ± 1.5 robust sd of days 8–97 back, at least 30 days with data),
    the last 7 days' mean, whether that's normal, high or low, how many recent days in a row were outside the range,
    and when it stepped to a new level, if it did (shift)."""
    auth(request)
    return insights.baselines(db.reader())


@app.get('/api/v1/rhythm')
def get_rhythm(request: Request, week: str = None):
    """Sleep regularity, the heart-rate daily rhythm and social jet lag (rhythm.py) for the week starting on (or
    containing) `week`, default the last complete week, with your usual from the weeks before."""
    auth(request)
    ws, we = insights.week_bounds(dt.date.fromisoformat(_date(week, 'week')) if week else None)
    return rhythm.week(db.reader(), ws, we)


@app.get('/api/v1/checkin')
def get_checkin(request: Request, week: str = None):
    """The weekly check-in for the week starting on (or containing) `week` (YYYY-MM-DD; weeks start on Monday),
    default the last complete week: {week_start, week_end, generated_at, lines: [{kind, text, tone}]}."""
    auth(request)
    return insights.checkin(db.reader(), dt.date.fromisoformat(_date(week, 'week')) if week else None)


@app.get('/api/v1/food/target')
def get_food_target(request: Request):
    """The current daily food target the phone last sent, or {"target": null}."""
    auth(request)
    return dict(target=food.target(db.reader()))


@app.put('/api/v1/food/target')
async def put_food_target(request: Request):
    """Set the daily food target: {"kcal": 2200, "protein_g": 160, "carbs_g": 220, "fat_g": 70, "fibre_g": 30}
    (kcal required; others optional; extra keys kept). Replaces the previous one."""
    auth(request)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, 'expected JSON')

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return food.set_target(con, body)
    try:
        return dict(target=await run_in_threadpool(work))
    except ingest.Reject as e:
        raise HTTPException(400, str(e))


@app.put('/api/v1/documents/{doc_id}')
async def put_document(doc_id: str, request: Request):
    """Store or replace a document: {"kind", "title", "issued_on": "YYYY-MM-DD", "provider", "notes", "structured": {...},
    "file": {"name", "content_type", "base64"}}, gzip or plain. Without "file", a stored file is kept."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        body = _have_body(raw, enc)
        with db.write_lock:
            con = db.writer()
            with con:
                return documents.put(con, doc_id, body)
    try:
        res = await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    except documents.Bad as e:
        raise HTTPException(400, str(e))
    log.info('document %s %s (%s bytes)', doc_id, 'stored' if res['created'] else 'updated', res['file_size'])
    return res


@app.get('/api/v1/documents')
def get_documents(request: Request, kind: str = None):
    """All documents (metadata and structured summary; not the files), newest first. ?kind= filters."""
    auth(request)
    return dict(fields=documents.FIELDS, documents=documents.listing(db.reader(), kind))


@app.get('/api/v1/documents/{doc_id}')
def get_document(doc_id: str, request: Request):
    auth(request)
    d = documents.one(db.reader(), doc_id)
    if not d:
        raise HTTPException(404, 'no such document')
    return d


@app.delete('/api/v1/documents/{doc_id}')
async def delete_document(doc_id: str, request: Request):
    """Delete a document (kept, marked deleted; its file stays). 404 if there's no such document, or it's already deleted."""
    auth(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return documents.delete(con, doc_id)
    if not await run_in_threadpool(work):
        raise HTTPException(404, 'no such document')
    return dict(deleted=doc_id)


# ---------------------------------------------------------------- app data Claude can change too (docs/sync-api.md)
async def _put(request, fn):
    """Read a JSON body (gzip or plain), run fn(con, body) in one write transaction. 400 for a bad body, 409 with the
    stored version when the body's updated_at is older than it (newest wins)."""
    auth(request)
    raw = await request.body()
    enc = request.headers.get('content-encoding', '').lower().strip()

    def work():
        body = _have_body(raw, enc)
        with db.write_lock:
            con = db.writer()
            with con:
                return fn(con, body)
    try:
        return await run_in_threadpool(work)
    except spool.BadBody as e:
        raise HTTPException(e.status, str(e))
    except (plans.Bad, settings.Bad, ingest.Reject) as e:
        raise HTTPException(400, str(e))
    except settings.Stale as e:
        return JSONResponse(status_code=409, content=dict(detail='a newer version is stored', current=e.current))


async def _delete(request, fn, rid, what):
    auth(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return fn(con, rid)
    if not await run_in_threadpool(work):
        raise HTTPException(404, f'no such {what}')
    return dict(deleted=rid)


def _one(found, what):
    if not found:
        raise HTTPException(404, f'no such {what}')
    return found


@app.get('/api/v1/changes')
def get_changes(request: Request, since: int = 0, limit: int = 500, kinds: str = None):
    """What changed after seq `since` in the kinds the app shows, each item once at its latest seq, with its current
    data or as a tombstone: {changes: [{seq, kind, id, op, origin, at, data}], next, more, latest}. Read again with
    since=next while more is true. kinds = comma-separated, to narrow it."""
    auth(request)
    want = [k.strip() for k in kinds.split(',') if k.strip()] if kinds else None
    if want and any(k not in changes.KINDS for k in want):
        raise HTTPException(400, 'kinds: ' + ', '.join(changes.KINDS))
    return changes.feed(db.reader(), max(0, since), limit, want)


@app.put('/api/v1/plans/{plan_id}')
async def put_plan(plan_id: str, request: Request):
    """Store or replace a workout plan as the app sends it: {"name", "days": [{"name", "exercises": [{"name", "sets",
    "reps"}], "cardio"}], "notes", "updated_at"}, gzip or plain. Only an object with a days list is required. The app
    keeps the plan in use at id "current". Reply {id, created}; 409 {detail, current} if updated_at is older than
    the stored plan's."""
    return await _put(request, lambda con, b: plans.put(con, plan_id, b))


@app.get('/api/v1/plans')
def get_plans(request: Request):
    """Every workout plan, most recently changed first (deleted ones left out)."""
    auth(request)
    return dict(fields=plans.FIELDS, plans=plans.listing(db.reader()))


@app.get('/api/v1/plans/{plan_id}')
def get_plan(plan_id: str, request: Request):
    auth(request)
    return _one(plans.one(db.reader(), plan_id), 'plan')


@app.delete('/api/v1/plans/{plan_id}')
async def delete_plan(plan_id: str, request: Request):
    """Delete a plan (kept, marked deleted). 404 if there's no such plan, or it's already deleted."""
    return await _delete(request, plans.delete, plan_id, 'plan')


@app.put('/api/v1/routines/{routine_id}')
async def put_routine(routine_id: str, request: Request):
    """Store or replace a saved routine as the app sends it ({"name", ..., "updated_at"}; any object). Reply {id,
    created}; 409 {detail, current} if updated_at is older than the stored one's."""
    return await _put(request, lambda con, b: ROUTINES.put(con, routine_id, b))


@app.get('/api/v1/routines')
def get_routines(request: Request):
    auth(request)
    return dict(fields=ROUTINES.FIELDS, routines=ROUTINES.listing(db.reader()))


@app.get('/api/v1/routines/{routine_id}')
def get_routine(routine_id: str, request: Request):
    auth(request)
    return _one(ROUTINES.one(db.reader(), routine_id), 'routine')


@app.delete('/api/v1/routines/{routine_id}')
async def delete_routine(routine_id: str, request: Request):
    return await _delete(request, ROUTINES.delete, routine_id, 'routine')


# The app's food library and small logs (library.py): the same four routes for each, like routines.
def _library_routes(path, docs, what):
    async def put_doc(doc_id: str, request: Request):
        return await _put(request, lambda con, b: docs.put(con, doc_id, b))

    def list_docs(request: Request):
        auth(request)
        return {'fields': docs.FIELDS, path.replace('-', '_'): docs.listing(db.reader())}

    def get_doc(doc_id: str, request: Request):
        auth(request)
        return _one(docs.one(db.reader(), doc_id), what)

    async def delete_doc(doc_id: str, request: Request):
        return await _delete(request, docs.delete, doc_id, what)
    put_doc.__doc__ = f'Store or replace a {what} as the app sends it (docs/sync-api.md). Reply {{id, created}}; 409 if stale.'
    app.add_api_route(f'/api/v1/{path}/{{doc_id}}', put_doc, methods=['PUT'])
    app.add_api_route(f'/api/v1/{path}', list_docs, methods=['GET'])
    app.add_api_route(f'/api/v1/{path}/{{doc_id}}', get_doc, methods=['GET'])
    app.add_api_route(f'/api/v1/{path}/{{doc_id}}', delete_doc, methods=['DELETE'])


for _path, (_docs, _what) in library.ROUTES.items():
    _library_routes(_path, _docs, _what)


@app.put('/api/v1/fasts/{fast_id}')
async def put_fast(fast_id: str, request: Request):
    """Store or replace a fast: {"started_at", "ended_at" (null while running), "goal_hours", "time_zone", "notes",
    "updated_at"}. Ending a fast is a PUT with ended_at. Reply {id, created}; 409 {detail, current} if stale."""
    return await _put(request, lambda con, b: fasts.put(con, fast_id, b))


@app.get('/api/v1/fasts')
def get_fasts(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Fasts started from/to (UTC dates, both optional), newest first."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=fasts.FIELDS, fasts=fasts.rows(db.reader(), f, t))


@app.get('/api/v1/fasts/{fast_id}')
def get_fast(fast_id: str, request: Request):
    auth(request)
    return _one(fasts.one(db.reader(), fast_id), 'fast')


@app.delete('/api/v1/fasts/{fast_id}')
async def delete_fast(fast_id: str, request: Request):
    return await _delete(request, fasts.delete, fast_id, 'fast')


@app.put('/api/v1/settings/{key}')
async def put_setting(key: str, request: Request):
    """Store a setting: {"value": <any JSON>, "updated_at": "<ISO time>"}. Keys: food_target (as PUT /food/target),
    dose_plan, fasting_goal, training; others are kept too. Reply the stored setting; 409 {detail, current} if stale."""
    def work(con, b):
        if not isinstance(b, dict) or 'value' not in b:
            raise settings.Bad('expected {"value": ..., "updated_at": ...}')
        if key == 'food_target':
            food.set_target(con, b['value'], updated_at=b.get('updated_at'))
            return settings.one(con, key)
        return settings.put(con, key, b['value'], b.get('updated_at'))
    return await _put(request, work)


@app.get('/api/v1/settings')
def get_settings(request: Request):
    auth(request)
    return dict(settings=settings.listing(db.reader()))


@app.get('/api/v1/settings/{key}')
def get_setting(key: str, request: Request):
    auth(request)
    return _one(settings.one(db.reader(), key), 'setting')


@app.delete('/api/v1/settings/{key}')
async def delete_setting(key: str, request: Request):
    return await _delete(request, settings.delete, key, 'setting')


@app.get('/api/v1/bp')
def get_bp(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Blood pressure readings Claude logged, for the app to write into Apple Health (UTC dates, both optional)."""
    auth(request)
    return dict(readings=readings.rows(db.reader(), 'bp_readings', _date(from_, 'from') if from_ else None, _date(to, 'to') if to else None))


@app.get('/api/v1/glucose')
def get_glucose(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """Glucose readings Claude logged, for the app to write into Apple Health (UTC dates, both optional)."""
    auth(request)
    return dict(readings=readings.rows(db.reader(), 'glucose_readings', _date(from_, 'from') if from_ else None, _date(to, 'to') if to else None))


@app.post('/api/v1/scan-comparisons')
async def post_scan_comparisons(request: Request):
    """Scan comparisons from the app: {"items": [{id, kind, start, end, phone, strap, watch, pairs, app_version}]}, gzip
    or plain, kept whole (scans.py). Reply {stored (new and already stored), rejected: [{id, reason}]}."""
    def work(con, b):
        items = b.get('items') if isinstance(b, dict) else None
        if not isinstance(items, list):
            raise ingest.Reject('expected {"items": [...]}')
        if len(items) > 5000:
            raise spool.BadBody(413, 'at most 5,000 items per request')
        return scans.store(con, items)
    return await _put(request, work)


@app.get('/api/v1/scan-comparisons')
def get_scan_comparisons(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    auth(request)
    return dict(items=scans.rows(db.reader(), _date(from_, 'from') if from_ else None, _date(to, 'to') if to else None))


@app.get('/api/v1/documents/{doc_id}/file')
def get_document_file(doc_id: str, request: Request):
    auth(request)
    d = documents.one(db.reader(), doc_id)
    p = documents.file_path(d)
    if not p:
        raise HTTPException(404, 'no file for this document')
    return FileResponse(p, media_type=d['content_type'] or 'application/octet-stream', filename=d['file_name'] or os.path.basename(p))


@app.get('/api/v1/body')
def get_body(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """One row per weigh-in: weight, BMI, fat %, lean mass, plus the scale's extra measurements (muscle, water, bone,
    visceral fat, BMR, protein, impedance) when Health Sync's own scale reading has them. from/to are UTC dates
    (inclusive); both optional. Overlapping Zepp Life and Health Sync samples of one weigh-in are merged."""
    auth(request)
    f = _date(from_, 'from') if from_ else None
    t = _date(to, 'to') if to else None
    return dict(fields=body.FIELDS, readings=body.readings(db.reader(), f, t))


@app.get('/api/v1/daily')
def get_daily(request: Request, from_: str = Query(None, alias='from'), to: str = None):
    """from/to are local dates, inclusive. Default: the last 30 days."""
    auth(request)
    today = dt.date.today()
    f = _date(from_, 'from') if from_ else (today - dt.timedelta(days=29)).isoformat()
    t = _date(to, 'to') if to else today.isoformat()
    if f > t:
        raise HTTPException(400, 'from is after to')
    rows = dailycache.rows(db.reader(), f, t)
    return dict(columns=D.COLUMNS, rows=rows)


EXPORT_TABLES = {   # type name -> (table, time column)
    'HKCategoryTypeIdentifierSleepAnalysis': ('sleep_segments', 'start_utc'),
    'HKWorkoutTypeIdentifier': ('workouts', 'start_utc'),
    'HKDataTypeIdentifierElectrocardiogram': ('ecgs', 'time_utc'),
    'weighins': ('weighins', 'measured_at'),
    'food_log': ('food_log', 'logged_at'),
    'doses': ('doses', 'taken_at'),
    'training': ('training_sessions', 'started'),
    'whoop': ('whoop_days', 'day'),
}


def _bound(s, name, end=False):
    if not s:
        return None
    if len(s) == 10:
        d = dt.date.fromisoformat(_date(s, name))
        return (d + dt.timedelta(days=1 if end else 0)).isoformat() + 'T00:00:00Z'
    try:
        return T.norm(s)
    except ValueError:
        raise HTTPException(400, f'{name} must be YYYY-MM-DD or an ISO-8601 time')


@app.get('/api/v1/day')
def get_day(request: Request, date: str):
    """One local day in detail: its /daily row, steps per hour, heart rate per minute, the night's sleep stages,
    workouts with heart rate, blood pressure and weigh-ins. Times are minutes after that day's local midnight."""
    auth(request)
    return dayview.day(db.reader(), _date(date, 'date'))


@app.get('/api/v1/export')
def get_export(request: Request, from_: str = Query(None, alias='from'), to: str = None, types: str = None,
               include_deleted: bool = False):
    """Raw records as JSON: {"samples": [...], "sleep": [...], "workouts": [...], "ecgs": [...], "weighins": [...], "food_log": [...], "doses": [...], "training": [...], "whoop": [...]}.
    from/to are UTC dates (to inclusive) or ISO times (to exclusive). types = comma-separated HealthKit identifiers."""
    auth(request)
    lo, hi = _bound(from_, 'from'), _bound(to, 'to', end=True)
    want = [t.strip() for t in types.split(',') if t.strip()] if types else None
    sample_types = [t for t in want if t not in EXPORT_TABLES] if want else None
    parts = [('samples', 'samples', 'start_utc', sample_types)]
    for name, key in (('HKCategoryTypeIdentifierSleepAnalysis', 'sleep'), ('HKWorkoutTypeIdentifier', 'workouts'),
                      ('HKDataTypeIdentifierElectrocardiogram', 'ecgs'), ('weighins', 'weighins'),
                      ('food_log', 'food_log'), ('doses', 'doses'), ('training', 'training'),
                      ('whoop', 'whoop')):
        if not want or name in want:
            parts.append((key, *EXPORT_TABLES[name], None))
    if want and not sample_types:
        parts = parts[1:]

    def gen():
        con = db.connect()
        try:
            yield '{"from":%s,"to":%s' % (json.dumps(lo), json.dumps(hi))
            for key, table, col, tlist in parts:
                where, args = [], []
                cut = (lambda v: v[:10]) if table == 'whoop_days' else (lambda v: v)   # whoop rows are keyed by local date
                if lo: where.append(f'{col} >= ?'); args.append(cut(lo))
                if hi: where.append(f'{col} < ?'); args.append(cut(hi))
                if not include_deleted and table != 'whoop_days': where.append('deleted_at IS NULL')
                if tlist: where.append('type IN (%s)' % ','.join('?' * len(tlist))); args += tlist
                sql = f'SELECT * FROM {table}' + (' WHERE ' + ' AND '.join(where) if where else '') + f' ORDER BY {col}'
                yield ',"%s":[' % key
                first, buf = True, []
                for r in con.execute(sql, args):
                    d = dict(r)
                    for k in ('metadata_json', 'weather_json', 'profile_json', 'extra_json'):
                        if k in d:
                            d[k[:-5]] = json.loads(d.pop(k)) if d[k] else None
                    if table == 'training_sessions':
                        d['exercises'] = training._exercises(con, d['id'])
                    if table == 'workouts':
                        d['hr'] = [{'t': t, 'bpm': b} for t, b in con.execute(
                            'SELECT t_utc, bpm FROM workout_hr WHERE workout_uuid = ? ORDER BY t_utc', (d['uuid'],))]
                    buf.append(('' if first else ',') + json.dumps(d, separators=(',', ':'), ensure_ascii=False))
                    first = False
                    if len(buf) >= 2000:
                        yield ''.join(buf); buf = []
                yield ''.join(buf) + ']'
            yield '}'
        finally:
            con.close()
    return StreamingResponse(gen(), media_type='application/json')


# ---------------------------------------------------------------- setup page (token + QR)
STATIC = os.path.join(os.path.dirname(__file__), 'static')


HEIGHT = 'HKQuantityTypeIdentifierHeight'


def about_you(con):
    """Date of birth and sex from the phone's profile, and height: one set earlier (meta height_cm), else the latest
    Apple Health height. The MCP profile() tool returns these."""
    prof = {r['type'][len(PROFILE):]: r['label'] if r['label'] is not None else r['value'] for r in con.execute(
        'SELECT type, label, value, MAX(received_at) FROM samples WHERE type IN (?, ?) AND deleted_at IS NULL GROUP BY type',
        (PROFILE + 'DateOfBirth', PROFILE + 'BiologicalSex'))}
    out = dict(dob=prof.get('DateOfBirth'), sex=prof.get('BiologicalSex'), height_cm=None, height_from=None, height_date=None)
    set_on_page = db.get_meta(con, 'height_cm')
    if set_on_page:
        out.update(height_cm=float(set_on_page), height_from='set by hand')
    h = con.execute('SELECT value, unit, start_utc FROM samples WHERE type = ? AND deleted_at IS NULL ORDER BY start_utc DESC LIMIT 1',
                    (HEIGHT,)).fetchone()
    if h:
        cm = h['value'] * {'m': 100, 'cm': 1, 'mm': 0.1, 'in': 2.54, 'ft': 30.48}.get(h['unit'], 1)
        out['health_height_cm'] = round(cm, 1)
        if not set_on_page:
            out.update(height_cm=round(cm, 1), height_from='Apple Health', height_date=h['start_utc'][:10])
    return out




@app.get('/', response_class=HTMLResponse)
def home_page(request: Request):
    """The one page behind the Umbrel login: connect a phone, watch it sync, download everything as CSV, connect an AI.
    The phone is where the data is looked at, so there are no charts here."""
    if not config.SETUP_PAGE:
        return HTMLResponse('<p>Health Sync server {} is running. The setup page is turned off; the token is in the server log.</p>'.format(__version__))
    url = config.PUBLIC_URL or str(request.base_url).rstrip('/')
    link = config_link(url, STATE['token'])
    qr = segno.make(link, error='m').svg_inline(scale=6, border=2, dark='#000000')
    synced = bool(db.get_meta(db.reader(), 'last_upload'))
    connect = f"""<div class="box center"><p class="lead">In the app, open <b>Settings</b> and scan this code.</p><div class="qr">{qr}</div></div>
<div class="box"><div class="row"><div class="label">Server address</div><code>{html.escape(url)}</code></div>
<div class="row"><div class="label">Token</div><code class="secret" onclick="this.classList.remove('secret')" title="Click to show">{html.escape(STATE['token'])}</code></div>
<form method="post" action="/setup/rotate" class="row" onsubmit="return confirm('Make a new token? Phones stop syncing until they scan the new code.')">
<button>Make a new token</button><p class="muted">Phones stop syncing until they scan the new code.</p></form></div>"""
    if synced:   # once a phone has synced, the code folds away
        connect = f'<details class="fold"><summary>Connect another phone</summary>{connect}</details>'
    today = dt.date.today().isoformat()
    return HTMLResponse(f"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Health Sync</title><link rel="icon" href="/icon.png"><link rel="apple-touch-icon" href="/icon.png"><style>
:root{{color-scheme:light;--page:#F2F2F7;--surface:#FFFFFF;--raised:#F2F2F7;--hairline:rgba(0,0,0,.08);--text:#000;--muted:#8A8A8F;--accent:#007AFF;--soft:rgba(0,122,255,.10);--good:#34C759;--wait:#FF9F0A}}
@media (prefers-color-scheme:dark){{:root{{color-scheme:dark;--page:#000;--surface:#1C1C1E;--raised:#2C2C2E;--hairline:rgba(255,255,255,.1);--text:#fff;--muted:#8E8E93;--accent:#0A84FF;--soft:rgba(10,132,255,.18);--good:#30D158;--wait:#FF9F0A}}}}
body{{margin:0;background:var(--page);color:var(--text);font:17px/1.4 -apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;-webkit-font-smoothing:antialiased}}
main{{max-width:560px;margin:0 auto;padding:18px 24px 56px}} a{{color:var(--accent);font-weight:600;text-decoration:none}}
h1{{font-size:30px;font-weight:700;margin:22px 0 2px}} h2{{font-size:22px;font-weight:700;margin:40px 0 0}} .muted{{color:var(--muted);font-size:13px;margin:6px 0 0}}
.box{{background:var(--surface);border-radius:24px;padding:20px;margin-top:14px}} .center{{text-align:center}} .lead{{margin:0 0 14px}}
.qr{{background:#fff;border-radius:16px;padding:10px;display:inline-block}} .qr svg{{display:block;max-width:100%;height:auto}}
.row{{padding:12px 0;border-top:1px solid var(--hairline)}} .row:first-child{{border-top:0;padding-top:0}} .row:last-child{{padding-bottom:0}}
.label{{color:var(--muted);font-size:13px;font-weight:600}} .pair{{display:flex;justify-content:space-between;align-items:baseline;gap:16px}}
code{{font:15px ui-monospace,SFMono-Regular,Menlo,monospace;word-break:break-all;user-select:all}}
code.secret{{filter:blur(6px);cursor:pointer;user-select:none}}
.fig{{font-family:ui-rounded,"SF Pro Rounded",-apple-system,sans-serif;font-variant-numeric:tabular-nums;font-weight:600}}
button{{font:inherit;font-size:15px;font-weight:600;border:0;border-radius:999px;padding:10px 18px;background:var(--soft);color:var(--accent);cursor:pointer;width:100%}}
button.primary{{background:var(--accent);color:#fff}}
.state{{display:flex;align-items:center;gap:12px}} .dot{{width:12px;height:12px;border-radius:6px;background:var(--wait);flex:none}} .dot.ok{{background:var(--good)}}
.state b{{font-size:20px}} details summary{{cursor:pointer;color:var(--accent);font-weight:600;font-size:15px;list-style:none}} details summary::-webkit-details-marker{{display:none}}
details.fold{{margin-top:14px}} details.types{{margin-top:14px}} .types .pair{{padding:8px 0;border-top:1px solid var(--hairline);font-size:15px}}
.dates{{display:flex;gap:12px;margin-bottom:14px}} .dates label{{flex:1}}
input[type=date]{{font:inherit;font-size:16px;width:100%;box-sizing:border-box;padding:9px 12px;border-radius:12px;border:0;background:var(--raised);color:var(--text);margin-top:4px}}
</style></head><body><main>
<h1>Health Sync</h1>
<div class="muted">Server {__version__}</div>
<div id="sync">{_sync_html()}</div>
<h2>Phone</h2>
{connect}
<h2>Export</h2>
<form class="box" method="get" action="/export.zip">
<div class="dates"><label class="label">From<input type="date" name="from" max="{today}"></label><label class="label">To<input type="date" name="to" max="{today}"></label></div>
<button class="primary">Download CSV files</button>
<p class="muted">A ZIP with one CSV for each kind of data, and daily.csv with one row a day. Leave the dates empty for everything.</p>
</form>
{_ai_section(url)}
<script>
setInterval(()=>{{if(document.hidden||document.querySelector('#sync details[open]'))return;
fetch('/home/sync',{{cache:'no-store'}}).then(r=>r.ok?r.text():null).then(t=>{{if(t)document.getElementById('sync').innerHTML=t}}).catch(()=>{{}})}},15000)
</script>
</main></body></html>""")


def _ago(iso):
    """'2 min ago', '3 h ago', '4 days ago' from a UTC time; the date past a week."""
    try:
        t = dt.datetime.fromisoformat(iso.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        return None
    s = (dt.datetime.now(dt.timezone.utc) - t).total_seconds()
    if s < 60:
        return 'just now'
    if s < 3600:
        return f'{int(s // 60)} min ago'
    if s < 86400:
        return f'{int(s // 3600)} h ago'
    if s < 7 * 86400:
        d = int(s // 86400)
        return f'{d} day{"s" if d > 1 else ""} ago'
    return t.date().isoformat()


def _type_name(t):
    """HKQuantityTypeIdentifierStepCount -> Step count."""
    import re
    named = {'HKWorkoutTypeIdentifier': 'Workouts', 'HKDataTypeIdentifierElectrocardiogram': 'ECGs', 'HKCategoryTypeIdentifierSleepAnalysis': 'Sleep'}
    if t in named:
        return named[t]
    t = re.sub(r'^HK\w*?TypeIdentifier', '', t) or t
    words = re.findall(r'[A-Z0-9]+(?![a-z])|[A-Z]?[a-z]+|\d+', t)
    s = ' '.join(w if w.isupper() and len(w) > 1 else w.lower() for w in words) or t
    return s[:1].upper() + s[1:]


APP_TABLES = [('Weigh-ins', 'weighins'), ('Food entries', 'food_log'), ('Doses', 'doses'), ('Training sessions', 'training_sessions'),
              ('Blood pressure', 'bp_readings'), ('Glucose', 'glucose_readings'), ('Fasts', 'fasts'), ('WHOOP days', 'whoop_days')]


def _sync_html():
    """The sync box on the home page, also served alone at /home/sync so the page can refresh it."""
    s = status_data()
    con = db.reader()
    last = s['last_upload']
    if not last:
        head = '<div class="state"><span class="dot"></span><div><b>Waiting for the phone</b><div class="muted">Scan the code below in the app to start.</div></div></div>'
    elif s['queued_records']:
        head = f'<div class="state"><span class="dot"></span><div><b>Saving {s["queued_records"]:,} records</b><div class="muted">Last upload {html.escape(_ago(last) or last)}</div></div></div>'
    else:
        head = f'<div class="state"><span class="dot ok"></span><div><b>Synced {html.escape(_ago(last) or last)}</b><div class="muted">Everything received is saved.</div></div></div>'
    newest = (s['newest'] or '')[:10] or 'none yet'
    rows = [('Records stored', f'{s["total_records"]:,}'), ('Newest record', newest), ('Database', f'{s["database_mb"]:,} MB')]
    body = ''.join(f'<div class="row pair"><span class="label">{a}</span><span class="fig">{html.escape(b)}</span></div>' for a, b in rows)
    kinds = [(_type_name(n), t['count'], (t['newest'] or '')[:10]) for n, t in s['types'].items() if t['count'] and not n.startswith(PROFILE)]
    for name, table in APP_TABLES:
        try:
            n = con.execute(f'SELECT COUNT(*) FROM {table}' + ('' if table == 'whoop_days' else ' WHERE deleted_at IS NULL')).fetchone()[0]
        except Exception:   # a table without deleted_at
            n = con.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
        if n:
            kinds.append((name, n, ''))
    kinds.sort(key=lambda k: -k[1])
    if kinds:
        items = ''.join(f'<div class="pair"><span>{html.escape(a)}</span><span class="fig">{n:,}<span class="muted"> {html.escape(d)}</span></span></div>'
                        for a, n, d in kinds)
        body += f'<details class="types"><summary>{len(kinds)} kinds of data</summary>{items}</details>'
    return f'<div class="box">{head}</div><div class="box">{body}</div>'


@app.get('/home/sync', response_class=HTMLResponse)
def home_sync():
    if not config.SETUP_PAGE:
        raise HTTPException(404)
    return HTMLResponse(_sync_html(), headers={'Cache-Control': 'no-store'})


@app.get('/connect', include_in_schema=False)
def setup_page():
    return RedirectResponse('/', status_code=301)   # the old setup page is now the home page


# ---------------------------------------------------------------- CSV export (behind the Umbrel login, like the page)
# One CSV per table, in a ZIP streamed as it's written, so millions of records need no memory or temp file.
# (file, table, time column for from/to); the time column of each table, in UTC except whoop_days (local day).
CSV_TABLES = [('records.csv', 'samples', 'start_utc'), ('sleep.csv', 'sleep_segments', 'start_utc'),
              ('workouts.csv', 'workouts', 'start_utc'), ('workout_heart_rate.csv', 'workout_hr', 't_utc'),
              ('ecgs.csv', 'ecgs', 'time_utc'), ('weigh_ins.csv', 'weighins', 'measured_at'), ('food.csv', 'food_log', 'logged_at'),
              ('doses.csv', 'doses', 'taken_at'), ('training_sessions.csv', 'training_sessions', 'started'),
              ('training_sets.csv', 'training_sets', None), ('blood_pressure.csv', 'bp_readings', 'measured_at'),
              ('glucose.csv', 'glucose_readings', 'measured_at'), ('fasts.csv', 'fasts', 'started_at'), ('whoop.csv', 'whoop_days', 'day')]


class _Pipe:
    """A write-only file for zipfile: collects what it writes until the response takes it."""
    def __init__(self):
        self.parts = []

    def write(self, b):
        self.parts.append(bytes(b))
        return len(b)

    def flush(self):
        pass

    def take(self):
        out, self.parts = b''.join(self.parts), []
        return out


@app.get('/export.zip')
def export_zip(from_: str = Query(None, alias='from'), to: str = None):
    """Everything as CSV in a ZIP. from/to are dates (to inclusive), both optional."""
    if not config.SETUP_PAGE:
        raise HTTPException(404)
    lo = _date(from_, 'from') if from_ else None
    hi = (dt.date.fromisoformat(_date(to, 'to')) + dt.timedelta(days=1)).isoformat() if to else None
    import csv, io, zipfile

    def gen():
        con = db.connect()
        pipe = _Pipe()
        try:
            with zipfile.ZipFile(pipe, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as z:
                def table(fname, cols, rows):
                    info = zipfile.ZipInfo(fname, dt.datetime.now().timetuple()[:6])
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with z.open(info, 'w', force_zip64=True) as f:
                        text = io.TextIOWrapper(f, encoding='utf-8', newline='')
                        w = csv.writer(text)
                        w.writerow(cols)
                        for i, r in enumerate(rows):
                            w.writerow(r)
                            if i % 5000 == 4999:
                                text.flush()
                                yield pipe.take()
                        text.flush()
                        text.detach()
                    yield pipe.take()

                # daily.csv: the saved daily summary, one row a day (local dates)
                where = ' WHERE 1=1' + (' AND date >= ?' if lo else '') + (' AND date < ?' if hi else '')
                days = (json.loads(r[0]) for r in con.execute('SELECT row_json FROM daily_cache' + where + ' ORDER BY date',
                                                              [a for a in (lo, hi) if a]))
                yield from table('daily.csv', D.COLUMNS, ([d.get(c) for c in D.COLUMNS] for d in days))

                for fname, tbl, col in CSV_TABLES:
                    cols = [r[1] for r in con.execute(f'PRAGMA table_info({tbl})')]
                    where, args = [], []
                    if 'deleted_at' in cols:
                        where.append('deleted_at IS NULL')
                    if col:
                        if lo: where.append(f'{col} >= ?'); args.append(lo)
                        if hi: where.append(f'{col} < ?'); args.append(hi)
                    elif tbl == 'training_sets' and (lo or hi):
                        sub = ' AND '.join(c for c, v in (('started >= ?', lo), ('started < ?', hi)) if v)
                        where.append(f'session_id IN (SELECT id FROM training_sessions WHERE {sub})'); args += [a for a in (lo, hi) if a]
                    shown = [c for c in cols if c != 'deleted_at']
                    sql = f'SELECT {", ".join(shown)} FROM {tbl}' + (' WHERE ' + ' AND '.join(where) if where else '') + \
                          (f' ORDER BY {col}' if col else '')
                    if not con.execute(f'SELECT 1 FROM ({sql}) LIMIT 1', args).fetchone():
                        continue   # no empty files
                    yield from table(fname, shown, con.execute(sql, args))
            yield pipe.take()
        finally:
            con.close()
    name = 'health-sync-export' + (f'-from-{lo}' if lo else '') + (f'-to-{to}' if to else '') + f'-{dt.date.today().isoformat()}.zip'
    return StreamingResponse(gen(), media_type='application/zip', headers={'Content-Disposition': f'attachment; filename="{name}"'})


def _ai_section(url):
    """The "Connect your AI" part of the home page (static/connect-ai.html)."""
    if MCP is None:
        return '<p class="muted" style="margin-top:40px">Connecting an AI assistant (MCP) needs Python 3.10 or newer on this server.</p>'
    with open(os.path.join(os.path.dirname(__file__), 'static', 'connect-ai.html')) as f:
        part = f.read()
    port = str(urlsplit(url).port or (443 if url.startswith('https') else 80))
    return part.replace('__HOME_MCP__', json.dumps(url + '/mcp').replace('<', '\\u003c')).replace('__PORT__', port)


@app.get('/icon.png', include_in_schema=False)
def icon():
    return FileResponse(os.path.join(os.path.dirname(__file__), 'static', 'icon.png'), media_type='image/png')


@app.post('/setup/rotate')
def setup_rotate():
    if not config.SETUP_PAGE:
        raise HTTPException(404)
    STATE['token'] = config.rotate_token()
    log.warning('token rotated from the setup page')
    return RedirectResponse('/', status_code=303)


# ---------------------------------------------------------------- AI tokens, made on the setup page (ai_tokens.py)
# Behind the same guard as the home page (on Umbrel, the Umbrel login). JSON bodies only and no cross-site requests, so
# another web page can't make or revoke a token in the background.
def _setup_only(request: Request, body=True):
    if not config.SETUP_PAGE:
        raise HTTPException(404)
    if request.headers.get('sec-fetch-site', 'same-origin') not in ('same-origin', 'none'):
        raise HTTPException(403, 'only from the setup page')
    if body and not request.headers.get('content-type', '').startswith('application/json'):
        raise HTTPException(415, 'expected JSON')


@app.get('/setup/ai-tokens')
def list_ai_tokens(request: Request):
    _setup_only(request, body=False)
    return dict(tokens=ai_tokens.listing(db.reader()), scopes=ai_tokens.SCOPES)


@app.post('/setup/ai-tokens')
async def make_ai_token(request: Request):
    """{"name", "scope": "read"|"write"} -> the token, this once, with its details."""
    _setup_only(request)
    try:
        b = await request.json()
    except ValueError:
        raise HTTPException(400, 'expected {"name", "scope"}')
    if not isinstance(b, dict):
        raise HTTPException(400, 'expected {"name", "scope"}')

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return ai_tokens.create(con, b.get('name'), b.get('scope'))
    try:
        row, token = await run_in_threadpool(work)
    except ai_tokens.Bad as e:
        raise HTTPException(400, str(e))
    log.warning('AI token made from the setup page: %s (%s)', row['name'], row['scope'])
    return dict(row, token=token)


@app.post('/setup/ai-tokens/{token_id}/revoke')
async def revoke_ai_token(token_id: str, request: Request):
    _setup_only(request)

    def work():
        with db.write_lock:
            con = db.writer()
            with con:
                return ai_tokens.revoke(con, token_id)
    if not await run_in_threadpool(work):
        raise HTTPException(404, 'no such token, or already revoked')
    log.warning('AI token %s revoked from the setup page', token_id)
    return dict(revoked=token_id)


# ---------------------------------------------------------------- MCP (for Claude), at /mcp with the same token
MCP = mcp_server.mount(app, lambda: STATE['token'], status_data,
                       lambda: dict(characteristics=profile_data(), about=about_you(db.reader())))
