"""Gym machines for Claude (mcp_server.mount adds the tools): find_machine says which exercise a machine is, matching
his saved machines first, then the exercise library the app ships (exercises.json, cut down to id, name, equipment,
level and main muscles). The library match is the app's own plain matcher (GymMatcher.ids), so Claude and the phone
agree. add_machine saves a new machine as a custom exercise (custom-<UUID>), which reaches the phone through the
changes feed as kind "machine".
"""
import json, os, re, uuid
from typing import Optional
from fastapi.concurrency import run_in_threadpool
from mcp.types import ToolAnnotations
from . import db, plans
from .library import MACHINES, MUSCLES
from .mcp_server import READ, WRITE

MACHINE_KIT = ('machine', 'cable')
# Brand names say nothing about the exercise, so they're taken out before matching.
BRANDS = ('hammer strength', 'life fitness', 'technogym', 'matrix', 'cybex', 'precor', 'nautilus')

# GymMatcher.names: common names for machines and kit, and the exercises each stands for, best first.
NAMES = [
    (['chest press'], ['Leverage_Chest_Press', 'Machine_Bench_Press', 'Cable_Chest_Press']),
    (['incline press', 'incline chest'], ['Leverage_Incline_Chest_Press', 'Incline_Cable_Chest_Press']),
    (['shoulder press', 'overhead press'], ['Machine_Shoulder_Military_Press', 'Leverage_Shoulder_Press', 'Cable_Shoulder_Press']),
    (['lat pulldown', 'pulldown', 'pull down', 'lat pull'], ['Wide-Grip_Lat_Pulldown', 'Close-Grip_Front_Lat_Pulldown', 'V-Bar_Pulldown']),
    (['seated row', 'cable row', 'low row', 'row machine'], ['Seated_Cable_Rows', 'Leverage_Iso_Row', 'Leverage_High_Row']),
    (['high row'], ['Leverage_High_Row']),
    (['leg press'], ['Leg_Press', 'Calf_Press_On_The_Leg_Press_Machine']),
    (['hack squat'], ['Hack_Squat']),
    (['smith'], ['Smith_Machine_Squat', 'Smith_Machine_Bench_Press', 'Smith_Machine_Incline_Bench_Press',
                 'Smith_Machine_Stiff-Legged_Deadlift', 'Smith_Machine_Overhead_Shoulder_Press', 'Smith_Machine_Calf_Raise']),
    (['leg extension', 'quad extension'], ['Leg_Extensions']),
    (['seated leg curl', 'seated hamstring'], ['Seated_Leg_Curl']),
    (['lying leg curl', 'prone leg curl'], ['Lying_Leg_Curls']),
    (['leg curl', 'hamstring curl'], ['Seated_Leg_Curl', 'Lying_Leg_Curls']),
    (['pec deck', 'pec fly', 'chest fly', 'butterfly'], ['Butterfly']),
    (['rear delt', 'reverse fly', 'reverse pec'], ['Reverse_Machine_Flyes', 'Cable_Rear_Delt_Fly']),
    (['bicep curl', 'biceps curl', 'arm curl', 'preacher'], ['Machine_Bicep_Curl', 'Machine_Preacher_Curls']),
    (['tricep', 'triceps'], ['Machine_Triceps_Extension', 'Dip_Machine']),
    (['dip'], ['Dip_Machine']),
    (['abductor', 'hip abduction', 'outer thigh'], ['Thigh_Abductor']),
    (['adductor', 'hip adduction', 'inner thigh'], ['Thigh_Adductor']),
    (['calf'], ['Seated_Calf_Raise', 'Standing_Calf_Raises', 'Calf_Press']),
    (['ab crunch', 'abdominal', 'ab machine', 'crunch machine'], ['Ab_Crunch_Machine']),
    (['glute', 'kickback'], ['One-Legged_Cable_Kickback', 'Glute_Ham_Raise']),
    (['back extension', 'hyperextension', 'roman chair'], ['Hyperextensions_Back_Extensions', 'Reverse_Hyperextension']),
    (['cable', 'functional trainer', 'crossover', 'pulley'],
     ['Cable_Crossover', 'Triceps_Pushdown_-_Rope_Attachment', 'Cable_Rope_Overhead_Triceps_Extension', 'Standing_Biceps_Cable_Curl',
      'Cable_Seated_Lateral_Raise', 'Face_Pull', 'Cable_Rear_Delt_Fly', 'Cable_Crunch', 'Pull_Through', 'One-Legged_Cable_Kickback',
      'Cable_Chest_Press', 'Seated_Cable_Rows', 'Wide-Grip_Lat_Pulldown']),
]
# Longest name first, so "seated leg curl" beats "leg curl".
NAMES_LONGEST = sorted(NAMES, key=lambda e: -max(len(w) for w in e[0]))
# GymMatcher.kit: kit that stands for every exercise with that equipment.
KIT = [(['dumbbell', 'db'], 'dumbbell'), (['barbell', 'squat rack', 'power rack', 'rack', 'olympic bar'], 'barbell'),
       (['kettlebell'], 'kettlebells'), (['ez bar', 'ez-bar', 'curl bar'], 'e-z curl bar')]

_LIB = None


def library():
    """[{id, name, equipment, level, muscles}] in the app's order, and the same by id."""
    global _LIB
    if _LIB is None:
        with open(os.path.join(os.path.dirname(__file__), 'exercises.json'), encoding='utf-8') as f:
            rows = [dict(id=i, name=n, equipment=e, level=l, muscles=m) for i, n, e, l, m in json.load(f)]
        _LIB = (rows, {r['id']: r for r in rows})
    return _LIB


def ids_for(line):
    """GymMatcher.ids: the library exercises one line stands for, best first; empty when it isn't recognised."""
    rows, by_id = library()
    raw = line.lower()
    padded = ' ' + raw.replace('machine', '').replace('  ', ' ') + ' '
    for words, ids in NAMES_LONGEST:
        if any(w in raw or ' ' + w in padded for w in words):
            found = [i for i in ids if i in by_id]
            if found:
                return found
    for words, equipment in KIT:
        if any(w in raw for w in words):
            return [r['id'] for r in rows if r['equipment'] == equipment and r['level'] != 'expert']
    words = [w for w in re.split(r'[^a-z]+', raw) if len(w) > 2 and w != 'machine']
    if not words:
        return []
    hits = [r for r in rows if all(w in r['name'].lower() or w[:-1] in r['name'].lower() for w in words)]
    hits.sort(key=lambda r: (r['equipment'] not in MACHINE_KIT, len(r['name'])))
    return [r['id'] for r in hits[:3]]


def _clean_text(text):
    t = (text or '').lower()
    for b in BRANDS:
        t = t.replace(b, ' ')
    return t


def _library_matches(text, muscle=None):
    """MachineMatcher.plain: each line of the text matched, machines and cables first, then (with a muscle) the ones
    that work it."""
    _, by_id = library()
    out = []
    for line in re.split(r'[\n;,]+', _clean_text(text)):
        if line.strip():
            for i in ids_for(line):
                if i not in out:
                    out.append(i)
    rows = [by_id[i] for i in out]
    rows.sort(key=lambda r: (r['equipment'] not in MACHINE_KIT, bool(muscle) and muscle not in r['muscles']))
    return rows


def _saved(con):
    return [m for m in MACHINES.listing(con)]


def read_find(text, muscle=None):
    if not (text or '').strip():
        raise ValueError('text: what the machine is called, or what its plate says')
    if muscle is not None and muscle not in MUSCLES:
        raise ValueError('muscle must be one of ' + ', '.join(MUSCLES))
    want = ' '.join(text.lower().split())
    con = db.reader()
    found = []
    saved = _saved(con)
    # His own machines: the same name first, then a name inside the text or the text inside a name.
    exact = [m for m in saved if ' '.join((m['name'] or '').lower().split()) == want]
    near = [m for m in saved if m not in exact and m['name'] and (m['name'].lower() in want or want in m['name'].lower())]
    for m in exact + near:
        found.append(dict(exercise_id=m['id'], name=m['name'], source='custom'))
    for r in _library_matches(text, muscle):
        found.append(dict(exercise_id=r['id'], name=r['name'], source='library'))
    found = found[:3]
    return dict(matches=found, hint='nothing fits: add_machine(name) saves it as his own machine' if not found else
                'pick the closest; if none is this machine, add_machine(name) saves it as his own')


def write_add(name, muscle=None):
    name = ' '.join((name or '').split())
    with db.write_lock:
        con = db.writer()
        for m in _saved(con):
            if (m['name'] or '').lower() == name.lower():
                return dict(exercise_id=m['id'], name=m['name'], created=False)
        mid = 'custom-' + str(uuid.uuid4()).upper()
        with con:
            try:
                MACHINES.put(con, mid, dict(name=name, muscle=muscle, equipment='machine'), origin='agent')
            except plans.Bad as e:
                raise ValueError(str(e))
    return dict(exercise_id=mid, name=name, created=True)


def register(mcp):
    @mcp.tool(annotations=ToolAnnotations(title='Find a machine', **READ))
    async def find_machine(text: str, muscle: Optional[str] = None) -> dict:
        """Which exercise a gym machine is, from what he calls it or what its plate says (one line per line of text
        from a photo). Up to 3 matches, best first, each {exercise_id, name, source}: his own saved machines
        ("custom") first, then the app's exercise library ("library"), machines and cables first. muscle (chest,
        lats, shoulders, biceps, triceps, quadriceps, hamstrings, glutes, calves, abdominals) puts the ones that work
        it first. Brand names alone mean nothing. Use the exercise_id and name in log_training_session."""
        return await run_in_threadpool(read_find, text, muscle)

    @mcp.tool(annotations=ToolAnnotations(title='Add a machine', **WRITE))
    async def add_machine(name: str, muscle: Optional[str] = None) -> dict:
        """WRITES to the database: saves a gym machine as his own exercise when find_machine has nothing that fits,
        and returns {exercise_id, name, created}. A saved machine with the same name is returned instead of a new
        one. It reaches the app on the next sync. Confirm the name with George first."""
        return await run_in_threadpool(write_add, name, muscle)
