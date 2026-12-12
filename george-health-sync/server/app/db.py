"""SQLite schema (spec 5.3) and connection helper."""
import hashlib, logging, os, sqlite3, threading, time
from . import config

SAMPLES_TABLE = """
CREATE TABLE IF NOT EXISTS {name} (
    uuid TEXT NOT NULL,
    type TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    tz TEXT NOT NULL,
    value REAL,
    unit TEXT,
    label TEXT,
    source TEXT,
    device TEXT,
    metadata_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
)"""
SAMPLE_COLUMNS = 'uuid, type, start_utc, end_utc, tz, value, unit, label, source, device, metadata_json, received_at, deleted_at'

SCHEMA = SAMPLES_TABLE.format(name='samples') + """;
CREATE INDEX IF NOT EXISTS samples_type_start ON samples (type, start_utc);

-- uuid lookups for samples go through this small table: an 8-byte key per record (a hash of the uuid) and the
-- sample's rowid, about 20 bytes per record. The text index on uuid it replaces took about 51; on the Umbrel it
-- stopped fitting in memory at about 2.5 million records, after which every insert cost a random disk read
-- (about 140 records/s).
CREATE TABLE IF NOT EXISTS sample_ids (k INTEGER PRIMARY KEY, rid INTEGER NOT NULL);
"""

SCHEMA += """
CREATE TABLE IF NOT EXISTS sleep_segments (
    uuid TEXT PRIMARY KEY,
    stage TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    tz TEXT NOT NULL,
    source TEXT,
    device TEXT,
    metadata_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS sleep_start ON sleep_segments (start_utc);

CREATE TABLE IF NOT EXISTS workouts (
    uuid TEXT PRIMARY KEY,
    activity_type TEXT NOT NULL,
    activity_type_raw INTEGER,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    tz TEXT NOT NULL,
    duration_s REAL,
    energy_kcal REAL,
    distance_m REAL,
    elevation_m REAL,
    indoor INTEGER,
    weather_json TEXT,
    source TEXT,
    device TEXT,
    metadata_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS workouts_start ON workouts (start_utc);

CREATE TABLE IF NOT EXISTS workout_hr (
    workout_uuid TEXT NOT NULL,
    t_utc TEXT NOT NULL,
    bpm REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS workout_hr_uuid ON workout_hr (workout_uuid, t_utc);

CREATE TABLE IF NOT EXISTS ecgs (
    uuid TEXT PRIMARY KEY,
    time_utc TEXT NOT NULL,
    tz TEXT NOT NULL,
    classification TEXT,
    avg_hr REAL,
    symptoms TEXT,
    source TEXT,
    device TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS ecgs_time ON ecgs (time_utc);

-- Every deletion the phone reports, so a record that arrives after its deletion is still marked deleted.
CREATE TABLE IF NOT EXISTS deletions (
    uuid TEXT PRIMARY KEY,
    type TEXT,
    deleted_at TEXT NOT NULL
);

-- Running totals per type, so /status doesn't count millions of rows. Kept up to date by ingest.py.
CREATE TABLE IF NOT EXISTS type_stats (
    type TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,      -- not deleted
    deleted INTEGER NOT NULL DEFAULT 0,
    newest TEXT
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Scale weigh-ins from the Health Sync app's Weigh In (POST /api/v1/weighins): every measurement the scale gives,
-- including ones Apple Health has no field for. Percentages are 0-100. Any field not listed is kept in extra_json.
CREATE TABLE IF NOT EXISTS weighins (
    id TEXT PRIMARY KEY,
    measured_at TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    weight_kg REAL,
    impedance_ohms INTEGER,
    bmi REAL,
    body_fat_pct REAL,
    lean_mass_kg REAL,
    muscle_mass_kg REAL,
    body_water_pct REAL,
    bone_mass_kg REAL,
    visceral_fat REAL,
    bmr_kcal INTEGER,
    protein_pct REAL,
    profile_json TEXT,
    scale_model TEXT,
    formula TEXT,
    source TEXT,
    app_version TEXT,
    extra_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS weighins_time ON weighins (measured_at);

-- Food log entries from the Health Sync app (POST /api/v1/food, food.py). id is the uuid of the entry's
-- DietaryEnergyConsumed sample, so deleting that sample on the phone deletes the entry. Any field not listed is kept
-- in extra_json.
CREATE TABLE IF NOT EXISTS food_log (
    id TEXT PRIMARY KEY,
    logged_at TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    meal TEXT,
    name TEXT NOT NULL,
    brand TEXT,
    barcode TEXT,
    source TEXT,
    serving_g REAL,
    kcal REAL NOT NULL,
    protein_g REAL,
    carbs_g REAL,
    fat_g REAL,
    sat_fat_g REAL,
    sugar_g REAL,
    fibre_g REAL,
    salt_g REAL,
    extra_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS food_log_time ON food_log (logged_at);

-- Medication doses from the Health Sync app's dose log (POST /api/v1/doses, doses.py), e.g. tirzepatide injections.
-- id is the phone's UUID. DELETE /api/v1/doses/{id} sets deleted_at. Any field not listed is kept in extra_json.
CREATE TABLE IF NOT EXISTS doses (
    id TEXT PRIMARY KEY,
    taken_at TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    drug TEXT NOT NULL,
    dose_mg REAL,
    site TEXT,
    notes TEXT,
    extra_json TEXT,
    received_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS doses_time ON doses (taken_at);

-- Strength-training sessions from the Health Sync app's workout tracker (POST /api/v1/training, training.py), with
-- every set in training_sets. A session is replaced whole when sent again; deleted_at marks a deleted one.
CREATE TABLE IF NOT EXISTS training_sessions (
    id TEXT PRIMARY KEY,
    started TEXT NOT NULL,
    ended TEXT,
    time_zone TEXT NOT NULL,
    name TEXT,
    plan_day TEXT,
    hk_workout_uuid TEXT,
    notes TEXT,
    extra_json TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS training_sessions_time ON training_sessions (started);
CREATE INDEX IF NOT EXISTS training_sessions_hk ON training_sessions (hk_workout_uuid);
CREATE TABLE IF NOT EXISTS training_sets (
    session_id TEXT NOT NULL,
    ex_order INTEGER NOT NULL,
    exercise_id TEXT,
    exercise_name TEXT,
    set_order INTEGER NOT NULL,
    kind TEXT NOT NULL,
    weight_kg REAL,
    reps INTEGER NOT NULL,
    rir REAL,
    done_at TEXT,
    effort TEXT
);
CREATE INDEX IF NOT EXISTS training_sets_session ON training_sets (session_id, ex_order, set_order);
CREATE INDEX IF NOT EXISTS training_sets_exercise ON training_sets (exercise_id);

-- WHOOP strap days from the Health Sync app (POST /api/v1/whoop/daily, whoop.py): one row per local day woken on,
-- replaced when the same day is sent again. Plain figures; no scores.
CREATE TABLE IF NOT EXISTS whoop_days (
    day TEXT PRIMARY KEY,
    time_zone TEXT NOT NULL,
    sleep_start TEXT,
    sleep_end TEXT,
    asleep_min REAL,
    in_bed_min REAL,
    deep_min REAL,
    rem_min REAL,
    light_min REAL,
    nap_min REAL,
    sleep_estimated INTEGER,
    resting_hr INTEGER,
    hrv_rmssd_ms REAL,
    hrv_sdnn_ms REAL,
    breathing_rate REAL,
    strain_level TEXT,
    strain_because TEXT,
    strain_load REAL,
    high_hr_min INTEGER,
    lift_sets INTEGER,
    illness_warning INTEGER NOT NULL,
    illness_signs_json TEXT,
    extra_json TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Reports and results kept with the health data (documents.py), e.g. the pharmacogenomic report. Never expire.
-- The file itself is in data/documents/<file_sha256><ext>.
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    kind TEXT,
    title TEXT,
    issued_on TEXT,
    provider TEXT,
    notes TEXT,
    structured_json TEXT,
    file_name TEXT,
    content_type TEXT,
    file_size INTEGER,
    file_sha256 TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Workout plans from the app's Train tab (plans.py), kept as the app sends them. "current" is the plan in use.
CREATE TABLE IF NOT EXISTS workout_plans (
    id TEXT PRIMARY KEY,
    name TEXT,
    plan_json TEXT NOT NULL,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Every change to a kind the app shows (sync-api.md): the app reads GET /api/v1/changes?since=<seq> and applies them.
-- op is upsert or delete; origin is app (REST, the phone or the Mac) or agent (MCP, Claude). Rows are never removed.
CREATE TABLE IF NOT EXISTS changes (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    id TEXT NOT NULL,
    op TEXT NOT NULL,
    origin TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS changes_kind_id ON changes (kind, id);

-- Saved routines from the app's Train tab (routines.py), kept as sent, like workout_plans.
CREATE TABLE IF NOT EXISTS routines (
    id TEXT PRIMARY KEY,
    name TEXT,
    routine_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Recipes (library.py), JSON documents as the app sends them.
CREATE TABLE IF NOT EXISTS recipes (
    id TEXT PRIMARY KEY,
    name TEXT,
    recipe_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Planned recipe portions (library.py), JSON documents as the app sends them.
CREATE TABLE IF NOT EXISTS planned_portions (
    id TEXT PRIMARY KEY,
    name TEXT,
    portion_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Saved foods: favourites and own foods (library.py), JSON documents as the app sends them.
CREATE TABLE IF NOT EXISTS my_foods (
    id TEXT PRIMARY KEY,
    name TEXT,
    food_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Sauna and hot-bath soaks (library.py), JSON documents as the app sends them.
CREATE TABLE IF NOT EXISTS soaks (
    id TEXT PRIMARY KEY,
    name TEXT,
    soak_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Gym machines saved in the app as custom exercises (library.py), JSON documents as the app sends them; ids custom-<UUID>.
CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY,
    name TEXT,
    machine_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Periods logged for the app to write to Apple Health (library.py), JSON documents as the app sends them.
CREATE TABLE IF NOT EXISTS periods (
    id TEXT PRIMARY KEY,
    name TEXT,
    period_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Fasts (fasts.py): started, ended (null while running), the goal in hours.
CREATE TABLE IF NOT EXISTS fasts (
    id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    goal_hours REAL,
    time_zone TEXT NOT NULL,
    notes TEXT,
    extra_json TEXT,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE INDEX IF NOT EXISTS fasts_started ON fasts (started_at);

-- App settings and goals (settings.py), one JSON value per key: food_target, dose_plan, fasting_goal, training.
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'app',
    client_updated_at TEXT,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Blood pressure and glucose readings logged by Claude (readings.py), for the app to write into Apple Health.
-- The phone's own readings go to Health and arrive as samples, not here.
CREATE TABLE IF NOT EXISTS bp_readings (
    id TEXT PRIMARY KEY,
    measured_at TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    systolic INTEGER NOT NULL,
    diastolic INTEGER NOT NULL,
    pulse INTEGER,
    notes TEXT,
    origin TEXT NOT NULL DEFAULT 'agent',
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS glucose_readings (
    id TEXT PRIMARY KEY,
    measured_at TEXT NOT NULL,
    time_zone TEXT NOT NULL,
    mmol_l REAL NOT NULL,
    context TEXT,
    notes TEXT,
    origin TEXT NOT NULL DEFAULT 'agent',
    received_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

-- Tokens for AI assistants on /mcp (ai_tokens.py): only a hash is kept, so a token is shown once, when it's made.
CREATE TABLE IF NOT EXISTS ai_tokens (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    scope TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE,
    hint TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);

-- Camera and pulse-mirror scans against the strap and Watch (scans.py), kept whole for checking accuracy.
CREATE TABLE IF NOT EXISTS scan_comparisons (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT,
    body_json TEXT NOT NULL,
    received_at TEXT NOT NULL
);

-- Saved daily summary for the dashboard and /daily (dailycache.py): one row per local date, as JSON.
CREATE TABLE IF NOT EXISTS daily_cache (date TEXT PRIMARY KEY, row_json TEXT NOT NULL);
-- Days to recalculate. gen is when a day was last marked: a day is only unmarked once the numbers calculated after
-- that are saved, so it is never missing from /daily in between.
CREATE TABLE IF NOT EXISTS daily_dirty (date TEXT PRIMARY KEY, gen INTEGER NOT NULL DEFAULT 0);
"""

# Names /status uses for the tables that aren't per-type samples.
SLEEP_TYPE, WORKOUT_TYPE, ECG_TYPE = 'HKCategoryTypeIdentifierSleepAnalysis', 'HKWorkoutTypeIdentifier', 'HKDataTypeIdentifierElectrocardiogram'

# One writer at a time; SQLite readers carry on alongside it (WAL mode).
write_lock = threading.Lock()
_writer = {}
_local = threading.local()


def connect(path=None, cache_mb=8):
    path = path or config.DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = sqlite3.connect(path, timeout=60, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA temp_store=MEMORY')
    con.execute(f'PRAGMA cache_size=-{cache_mb * 1024}')
    return con


def writer():
    """The one long-lived connection for writes (use it while holding write_lock). Its cache stays warm."""
    if 'con' not in _writer:
        con = connect(cache_mb=256)   # holds sample_ids (about 20 bytes per record) with room to spare up to ~12 million records
        # No checkpoints on commit: on a hard disk they take 20-30 s. spool.py checkpoints in its own thread instead.
        con.execute('PRAGMA wal_autocheckpoint=0')
        con.execute('PRAGMA journal_size_limit=134217728')   # when the WAL restarts, trim the file back to 128 MB
        _writer['con'] = con
    return _writer['con']


def reader():
    """A long-lived read connection for the current thread."""
    con = getattr(_local, 'con', None)
    if con is None:
        con = _local.con = connect()
    return con


def bump(con, typ, count=0, deleted=0, newest=None):
    con.execute('INSERT INTO type_stats (type, count, deleted, newest) VALUES (?,?,?,?) ON CONFLICT(type) DO UPDATE SET '
                'count = count + excluded.count, deleted = deleted + excluded.deleted, '
                'newest = CASE WHEN excluded.newest > IFNULL(newest, \'\') THEN excluded.newest ELSE newest END',
                (typ, count, deleted, newest))


def item_origin(item, default='app'):
    """origin of one POSTed item: its own "origin" when that is app or agent (the app re-sending an entry Claude
    wrote), else default."""
    o = item.get('origin') if isinstance(item, dict) else None
    return o if o in ('app', 'agent') else default


def record_change(con, kind, rid, op, origin='app'):
    """Note a change for GET /api/v1/changes (changes.py). Call it inside the write's transaction."""
    con.execute('INSERT INTO changes (kind, id, op, origin, at) VALUES (?,?,?,?,?)',
                (kind, rid, op, origin, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))


def set_meta(con, key, value):
    con.execute('INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value', (key, str(value)))


def add_meta(con, key, n):
    con.execute('INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + excluded.value',
                (key, int(n)))


def get_meta(con, key, default=None):
    r = con.execute('SELECT value FROM meta WHERE key = ?', (key,)).fetchone()
    return r[0] if r else default


def build_stats(con):
    """Count everything once (databases made before type_stats existed). Takes a while on a big database."""
    con.execute('DELETE FROM type_stats')
    con.execute("INSERT INTO type_stats SELECT type, SUM(deleted_at IS NULL), SUM(deleted_at IS NOT NULL), MAX(start_utc) FROM samples GROUP BY type")
    for typ, table, col in ((SLEEP_TYPE, 'sleep_segments', 'start_utc'), (WORKOUT_TYPE, 'workouts', 'start_utc'), (ECG_TYPE, 'ecgs', 'time_utc')):
        con.execute(f"INSERT INTO type_stats SELECT t, c, d, m FROM (SELECT ? t, SUM(deleted_at IS NULL) c, SUM(deleted_at IS NOT NULL) d, "
                    f"MAX({col}) m, COUNT(*) n FROM {table}) WHERE n > 0", (typ,))
    set_meta(con, 'workout_hr_points', con.execute('SELECT COUNT(*) FROM workout_hr').fetchone()[0])
    last = max((con.execute(f'SELECT MAX(received_at) FROM {t}').fetchone()[0] or '' for t in ('samples', 'sleep_segments', 'workouts', 'ecgs')))
    if last:
        set_meta(con, 'last_upload', last)
    set_meta(con, 'stats_version', 1)


def uid_key(uuid):
    """8-byte signed key for a sample uuid (the first 8 bytes of its BLAKE2b hash)."""
    return int.from_bytes(hashlib.blake2b(uuid.encode(), digest_size=8).digest(), 'big', signed=True)


def needs_migration(con):
    """True for databases from before 0.1.10, whose samples table has a text index on uuid."""
    return con.execute("SELECT 1 FROM sqlite_master WHERE name = 'sqlite_autoindex_samples_1'").fetchone() is not None


def migrate(path=None):
    """One-off rebuild of samples without the text uuid index, plus sample_ids. One transaction: if it's interrupted,
    the old table is untouched and it runs again on the next start. Rowids are kept."""
    log = logging.getLogger('healthsync')
    con = connect(path, cache_mb=160)
    con.isolation_level = None
    if not needs_migration(con):
        return
    con.create_function('uid_key', 1, uid_key, deterministic=True)
    t = time.monotonic()
    n = con.execute('SELECT MAX(rowid) FROM samples').fetchone()[0] or 0
    log.info('one-off database upgrade: rebuilding the samples table (about %d records); uploads keep queuing meanwhile', n)
    con.execute('BEGIN IMMEDIATE')
    try:
        con.execute('DROP TABLE IF EXISTS samples_new')
        con.execute(SAMPLES_TABLE.format(name='samples_new'))
        con.execute(f'INSERT INTO samples_new (rowid, {SAMPLE_COLUMNS}) SELECT rowid, {SAMPLE_COLUMNS} FROM samples ORDER BY rowid')
        t1 = time.monotonic()
        con.execute('DELETE FROM sample_ids')
        con.execute('INSERT OR IGNORE INTO sample_ids (k, rid) SELECT uid_key(uuid), rowid FROM samples_new ORDER BY 1')
        t2 = time.monotonic()
        con.execute('DROP TABLE samples')
        con.execute('ALTER TABLE samples_new RENAME TO samples')
        con.execute('CREATE INDEX samples_type_start ON samples (type, start_utc)')
        con.execute('COMMIT')
    except Exception:
        con.execute('ROLLBACK')
        raise
    finally:
        con.close()
    log.info('database upgrade done in %.0fs (copy %.0fs, ids %.0fs, index %.0fs)', time.monotonic() - t, t1 - t, t2 - t1,
             time.monotonic() - t2)


# Columns added to existing tables after they were first created: (table, column, type). CREATE TABLE IF NOT EXISTS
# doesn't add them to a database made by an older version, so init() does.
ADDED_COLUMNS = [('training_sets', 'effort', 'TEXT', None)]   # 0.3.1: how an exercise felt (easy/right/hard)
# Who last changed a row (app or agent) and when, for the changes feed. The fill runs once, when the column is added.
for _t in ('food_log', 'doses', 'weighins'):
    ADDED_COLUMNS += [(_t, 'updated_at', 'TEXT', f'UPDATE {_t} SET updated_at = received_at'),
                      (_t, 'origin', 'TEXT', f"UPDATE {_t} SET origin = 'app'")]
ADDED_COLUMNS += [   # entries Claude logged before origin existed
    ('food_log', 'origin', 'TEXT', "UPDATE food_log SET origin = 'agent' WHERE extra_json LIKE '%\"logged_by\":\"claude\"%'"),
    ('weighins', 'origin', 'TEXT', "UPDATE weighins SET origin = 'agent' WHERE source = 'Claude'"),
    ('workout_plans', 'client_updated_at', 'TEXT', None),
    ('workout_plans', 'origin', 'TEXT', "UPDATE workout_plans SET origin = 'app'"),
]


def init(path=None):
    con = connect(path)
    con.executescript(SCHEMA)
    added = set()
    for table, col, typ, fill in ADDED_COLUMNS:
        if (table, col) not in added and col not in [r[1] for r in con.execute(f'PRAGMA table_info({table})')]:
            con.execute(f'ALTER TABLE {table} ADD COLUMN {col} {typ}')
            added.add((table, col))
        if fill and (table, col) in added:
            con.execute(fill)
    # 0.3.7: the food target moved from meta to settings, so it's in the changes feed like other settings.
    old_target = get_meta(con, 'food_target')
    if old_target and not con.execute("SELECT 1 FROM settings WHERE key = 'food_target'").fetchone():
        now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        con.execute("INSERT INTO settings (key, value_json, origin, updated_at) VALUES ('food_target', ?, 'app', ?)", (old_target, now))
    if get_meta(con, 'stats_version') is None:
        with con:
            build_stats(con)
    con.commit()
    return con
