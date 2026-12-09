"""More MCP tools (mcp_server.mount adds them): the app's food library (recipes, planned portions, saved foods),
quick logging (a recipe portion, a saved food, "same as yesterday", "my usual"), the food goal, a lighter week, sauna
and hot-bath soaks, experiments and periods. Writes go in as origin "agent" and reach the app through the changes feed.
"""
import datetime as dt, json, uuid
from typing import List, Optional
from pydantic import BaseModel, Field
from fastapi.concurrency import run_in_threadpool
from mcp.types import ToolAnnotations
from . import db, food, library, plans, settings, timeutil as T, training_week
from .config import HOME_TZ
from .library import FOODS, PERIODS, PORTIONS, RECIPES, SOAKS
from .mcp_server import DELETE, ID_SPACE, READ, WRITE, _clean, _live_id, _range, _today, _when

APP_TO_FOOD = {'protein': 'protein_g', 'carbs': 'carbs_g', 'fat': 'fat_g', 'satFat': 'sat_fat_g', 'sugar': 'sugar_g',
               'fibre': 'fibre_g', 'salt': 'salt_g'}
FLOW_TYPE = 'HKCategoryTypeIdentifierMenstrualFlow'


def _id(kind, given, fields):
    return given or str(uuid.uuid5(ID_SPACE, kind + json.dumps(fields, sort_keys=True, default=str)))


def meal_at(local):
    """The app's rule (Meal.at): breakfast 04:00-11:00, lunch to 15:00, snack to 17:00, dinner to 21:30, else snack."""
    m = local.hour * 60 + local.minute
    if 240 <= m < 660:
        return 'breakfast'
    if 660 <= m < 900:
        return 'lunch'
    if 900 <= m < 1020:
        return 'snack'
    if 1020 <= m < 1290:
        return 'dinner'
    return 'snack'


def _local_now():
    return dt.datetime.now(T.zone(HOME_TZ))


def _put(con, docs, doc_id, body):
    try:
        return docs.put(con, doc_id, body, origin='agent')
    except plans.Bad as e:
        raise ValueError(str(e))


def _log(con, item, derived):
    """Store one food entry (inside the caller's transaction). Returns (result, entry)."""
    item['id'] = _live_id(con, 'food_log', item['id'], derived)
    item['logged_by'] = 'claude'
    res = food.store(con, [item], origin='agent')
    if res['rejected']:
        raise ValueError(res['rejected'][0]['reason'])
    row = con.execute('SELECT * FROM food_log WHERE id = ?', (item['id'],)).fetchone()
    return ('new' if res['accepted'] else 'already stored'), _clean(food.as_dict(row))


def _food_item(name, kcal, nutrients, logged_at, meal, source, grams=None, brand=None, barcode=None, **extra):
    item = dict(logged_at=logged_at, time_zone=HOME_TZ, meal=meal, name=name, brand=brand, barcode=barcode, source=source,
                serving_g=round(grams, 1) if grams else None, kcal=round(kcal, 1))
    for k, v in nutrients.items():
        if k in APP_TO_FOOD and v is not None:
            item[APP_TO_FOOD[k]] = round(v, 2)
    item.update({k: v for k, v in extra.items() if v is not None})
    return item


def _meal_for(logged_at, meal):
    if meal:
        if meal not in library.MEALS:
            raise ValueError('meal must be breakfast, lunch, dinner or snack')
        return meal
    return meal_at(T.local(logged_at, HOME_TZ))


# ---------------------------------------------------------------- reads
def read_recipes():
    con = db.reader()
    planned = [p['portion'] for p in PORTIONS.listing(con)]
    out = []
    for r in RECIPES.listing(con):
        body = r['recipe']
        n = library.recipe_numbers(body)
        waiting = [p for p in planned if p.get('recipeID') == r['id'] and not p.get('eaten')]
        left = body.get('portionsLeft', body.get('portions'))
        out.append(dict(id=r['id'], name=r['name'], portions=body.get('portions'), portions_left=left,
                        planned=sum(1 for p in waiting if p.get('day')), in_freezer=sum(1 for p in waiting if not p.get('day')),
                        portion_grams=n['portion_grams'], per_portion=n['per_portion'], origin=r['origin'], updated_at=r['updated_at']))
    return dict(recipes=out)


def read_recipe(recipe_id):
    con = db.reader()
    r = RECIPES.one(con, recipe_id)
    if not r:
        raise ValueError(f'no recipe {recipe_id!r}; recipes() lists them')
    plans_ = [dict(p['portion'], id=p['id']) for p in PORTIONS.listing(con) if p['portion'].get('recipeID') == recipe_id]
    return dict(r, numbers=library.recipe_numbers(r['recipe']), planned_portions=plans_)


def read_planned(date_from=None, date_to=None):
    t0 = _today()
    f = date_from or t0.isoformat()
    t = date_to or (t0 + dt.timedelta(days=13)).isoformat()
    con = db.reader()
    names = {r['id']: r['name'] for r in RECIPES.listing(con)}
    days, freezer = [], []
    for p in PORTIONS.listing(con):
        b = dict(p['portion'], id=p['id'], recipe=names.get(p['portion'].get('recipeID')))
        if b.get('eaten'):
            continue
        if not b.get('day'):
            freezer.append(b)
        elif f <= b['day'] <= t:
            days.append(b)
    order = {m: i for i, m in enumerate(library.MEALS)}
    days.sort(key=lambda b: (b['day'], order.get(b.get('meal'), 9)))
    return dict(date_from=f, date_to=t, planned=days, in_freezer=freezer)


def read_my_foods(favourites_only=False):
    out = []
    for r in FOODS.listing(db.reader()):
        b = r['food']
        if favourites_only and not b.get('favourite'):
            continue
        p = b.get('product', {})
        usual = (b.get('usage') or {}).get('lastGrams') or p.get('servingG') or 100
        per = {k: round(v * usual / 100, 1) for k, v in (p.get('per100g') or {}).items() if v is not None}
        out.append(_clean(dict(id=r['id'], name=p.get('name'), brand=p.get('brand'), source=p.get('source'),
                               favourite=b.get('favourite'), own=b.get('own'), usual_grams=usual, usual_amount=per,
                               times_logged=(b.get('usage') or {}).get('count'), per100g=p.get('per100g'))))
    return dict(foods=out)


def read_usual(days=60):
    """What he often has, from the food log: each food by name, how often, its usual meal and last amount."""
    con = db.reader()
    t = _today()
    rows = food.rows(con, (t - dt.timedelta(days=days)).isoformat(), t.isoformat(), newest_first=True)
    seen = {}
    for e in rows:
        k = (e['name'] or '').strip().lower()
        if not k:
            continue
        s = seen.setdefault(k, dict(name=e['name'], times=0, meals={}, last=dict(when=e['local'], kcal=e['kcal'],
                                    grams=e['serving_g'], protein_g=e['protein_g'], entry_id=e['id'])))
        s['times'] += 1
        s['meals'][e['meal']] = s['meals'].get(e['meal'], 0) + 1
    out = sorted(seen.values(), key=lambda s: -s['times'])[:30]
    for s in out:
        s['usual_meal'] = max(s.pop('meals').items(), key=lambda kv: kv[1])[0]
    return dict(days=days, foods=out)


def read_cycle(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 120)
    con = db.reader()
    days = {}
    for r in con.execute('SELECT start_utc, tz, value, label FROM samples WHERE type = ? AND start_utc >= ? AND start_utc < ? '
                         'AND deleted_at IS NULL ORDER BY start_utc',
                         (FLOW_TYPE, f'{(dt.date.fromisoformat(f) - dt.timedelta(days=1)).isoformat()}', f'{t}T23:59:59Z')):
        d = T.local(r['start_utc'], r['tz'] or HOME_TZ).date().isoformat()
        if f <= d <= t:
            days[d] = r['label'] or 'logged'
    for p in PERIODS.listing(con):
        b = p['period']
        if f <= b['date'] <= t and b.get('flow') != 'none':
            days.setdefault(b['date'], b.get('flow', 'unspecified') + ' (logged by Claude)')
    starts, prev = [], None
    for d in sorted(days):
        dd = dt.date.fromisoformat(d)
        if prev is None or (dd - prev).days > 10:
            starts.append(d)
        prev = dd
    gaps = [(dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days for a, b in zip(starts, starts[1:])]
    return dict(date_from=f, date_to=t, period_days=[dict(date=d, flow=v) for d, v in sorted(days.items())], period_starts=starts,
                average_cycle_days=round(sum(gaps) / len(gaps), 1) if gaps else None)


def read_soaks(date_from=None, date_to=None):
    f, t = _range(date_from, date_to, 30)
    out = [dict(p['soak'], id=p['id']) for p in SOAKS.listing(db.reader())
           if f <= T.local(T.norm(p['soak']['date']), HOME_TZ).date().isoformat() <= t]
    out.sort(key=lambda s: s['date'])
    return dict(date_from=f, date_to=t, soaks=out, minutes=sum(s['minutes'] for s in out))


# ---------------------------------------------------------------- writes
class Ingredient(BaseModel):
    name: str
    grams: float = Field(gt=0)
    kcal_per_100g: float = Field(ge=0, le=900)
    protein_per_100g: Optional[float] = None
    carbs_per_100g: Optional[float] = None
    fat_per_100g: Optional[float] = None
    fibre_per_100g: Optional[float] = None
    sugar_per_100g: Optional[float] = None
    sat_fat_per_100g: Optional[float] = None
    salt_per_100g: Optional[float] = None
    brand: Optional[str] = None
    barcode: Optional[str] = None


def _product(name, kcal, per, source, brand=None, barcode=None, serving_g=None, serving_label=None):
    per100 = {'kcal': kcal}
    per100.update({k: v for k, v in per.items() if v is not None})
    return {k: v for k, v in dict(name=name, brand=brand, barcode=barcode, source=source, per100g=per100, servingG=serving_g,
                                  servingLabel=serving_label).items() if v is not None}


def _per(x):
    return dict(protein=x.protein_per_100g, carbs=x.carbs_per_100g, fat=x.fat_per_100g, fibre=x.fibre_per_100g,
                sugar=x.sugar_per_100g, satFat=x.sat_fat_per_100g, salt=x.salt_per_100g)


def write_recipe(name, ingredients, portions=4, cooked_grams=None, portions_left=None, recipe_id=None):
    ing = [x if isinstance(x, Ingredient) else Ingredient(**x) for x in ingredients]
    with db.write_lock:
        con = db.writer()
        with con:
            old = RECIPES.one(con, recipe_id) if recipe_id else None
            ob = old['recipe'] if old else {}
            ids = {i.get('product', {}).get('name', '').lower(): i.get('id') for i in ob.get('ingredients', [])}
            rid = recipe_id or _id('recipe', None, dict(name=name, at=_when(None, 'now')[:16]))
            body = dict(ob, id=rid, name=name, portions=portions,
                        ingredients=[dict(id=ids.get(x.name.lower()) or str(uuid.uuid5(ID_SPACE, rid + x.name.lower())),
                                          product=_product(x.name, x.kcal_per_100g, _per(x), 'quick', x.brand, x.barcode),
                                          grams=x.grams) for x in ing],
                        portionsLeft=portions_left if portions_left is not None else min(ob.get('portionsLeft', portions), portions),
                        cooked=ob.get('cooked') or _when(None, 'now'))
            if cooked_grams is not None:
                body['cookedGrams'] = cooked_grams
            body.pop('updated_at', None)
            res = _put(con, RECIPES, rid, body)
    r = RECIPES.one(db.reader(), rid)
    return dict(result='new' if res['created'] else 'replaced', recipe=dict(r, numbers=library.recipe_numbers(r['recipe'])))


def write_portion_plan(recipe_id, day=None, meal=None, portion_id=None):
    with db.write_lock:
        con = db.writer()
        with con:
            r = RECIPES.one(con, recipe_id)
            if not r:
                raise ValueError(f'no recipe {recipe_id!r}; recipes() lists them')
            mine = [p for p in PORTIONS.listing(con) if p['portion'].get('recipeID') == recipe_id and not p['portion'].get('eaten')]
            left = r['recipe'].get('portionsLeft', r['recipe'].get('portions', 0))
            if not portion_id and len(mine) >= left:
                raise ValueError(f'all {left} portions left of {r["name"]} are already planned or in the freezer')
            pid = portion_id or str(uuid.uuid5(ID_SPACE, f'portion{recipe_id}{len(mine)}{day}{meal}'))
            res = _put(con, PORTIONS, pid, dict(recipeID=recipe_id, day=day, meal=meal, eaten=False))
    return dict(result='new' if res['created'] else 'replaced', planned_portion=PORTIONS.one(db.reader(), pid))


def write_recipe_portion(recipe_id, portions=1, meal=None, eaten_at=None, planned_portion_id=None):
    if portions <= 0:
        raise ValueError('portions must be more than 0')
    logged_at = _when(eaten_at, 'eaten_at')
    with db.write_lock:
        con = db.writer()
        with con:
            r = RECIPES.one(con, recipe_id)
            if not r:
                raise ValueError(f'no recipe {recipe_id!r}; recipes() lists them')
            plan = PORTIONS.one(con, planned_portion_id) if planned_portion_id else None
            if planned_portion_id and not plan:
                raise ValueError(f'no planned portion {planned_portion_id!r}; planned_portions() lists them')
            b, n = r['recipe'], library.recipe_numbers(r['recipe'])
            meal = _meal_for(logged_at, meal or (plan or {}).get('portion', {}).get('meal'))
            per = {k: v * portions for k, v in n['per_portion'].items()}
            item = _food_item(r['name'], per.pop('kcal'), per, logged_at, meal, 'recipe', grams=n['portion_grams'] * portions,
                              recipe_id=recipe_id, portions=b.get('portions'), portions_eaten=portions)
            item['id'] = _id('food', None, dict(item))
            result, entry = _log(con, item, True)
            if result == 'new':
                left = max(0, int(b.get('portionsLeft', b.get('portions', 0))) - int(round(portions)))
                _put(con, RECIPES, recipe_id, {k: v for k, v in dict(b, portionsLeft=left).items() if k != 'updated_at'})
                if plan:
                    _put(con, PORTIONS, planned_portion_id,
                         {k: v for k, v in dict(plan['portion'], eaten=True, eatenEntryID=entry['id']).items() if k != 'updated_at'})
    return dict(result=result, entry=entry, portions_left=RECIPES.one(db.reader(), recipe_id)['recipe'].get('portionsLeft'))


def write_saved_food(name, kcal_per_100g, protein_per_100g=None, carbs_per_100g=None, fat_per_100g=None, fibre_per_100g=None,
                     sugar_per_100g=None, sat_fat_per_100g=None, salt_per_100g=None, serving_g=None, serving_label=None,
                     brand=None, barcode=None, source='quick', favourite=True, food_id=None):
    if source not in ('quick', 'label', 'openfoodfacts', 'cofid'):
        raise ValueError('source must be quick (typed in), label (from a nutrition label), openfoodfacts or cofid')
    per = dict(protein=protein_per_100g, carbs=carbs_per_100g, fat=fat_per_100g, fibre=fibre_per_100g, sugar=sugar_per_100g,
               satFat=sat_fat_per_100g, salt=salt_per_100g)
    product = _product(name, kcal_per_100g, per, source, brand, barcode, serving_g, serving_label)
    product_id = barcode or f'{source}:{name.lower()}'
    fid = food_id or str(uuid.uuid5(ID_SPACE, 'my_food' + product_id))
    with db.write_lock:
        con = db.writer()
        with con:
            old = FOODS.one(con, fid)
            body = dict((old or {}).get('food', {}), product=product, productID=product_id, favourite=favourite,
                        own=source in ('quick', 'label'))
            body.pop('updated_at', None)
            res = _put(con, FOODS, fid, body)
    return dict(result='new' if res['created'] else 'replaced', food=FOODS.one(db.reader(), fid))


def write_favourite(food_id, favourite):
    with db.write_lock:
        con = db.writer()
        with con:
            old = FOODS.one(con, food_id)
            if not old:
                raise ValueError(f'no saved food {food_id!r}; my_foods() lists them')
            _put(con, FOODS, food_id, {k: v for k, v in dict(old['food'], favourite=favourite).items() if k != 'updated_at'})
    return dict(result='set', food=FOODS.one(db.reader(), food_id))


def _log_saved(con, saved, grams, meal, logged_at):
    b = saved['food']
    p = b['product']
    usage = b.get('usage') or {}
    g = grams or usage.get('lastGrams') or p.get('servingG') or 100
    per = {k: v * g / 100 for k, v in p['per100g'].items() if v is not None}
    item = _food_item(p['name'], per.pop('kcal'), per, logged_at, _meal_for(logged_at, meal), p['source'], grams=g,
                      brand=p.get('brand'), barcode=p.get('barcode'))
    item['id'] = _id('food', None, dict(item))
    result, entry = _log(con, item, True)
    if result == 'new':
        usage = dict(usage, count=int(usage.get('count') or 0) + 1, lastGrams=g, lastUsed=logged_at)
        _put(con, FOODS, saved['id'], {k: v for k, v in dict(b, usage=usage).items() if k != 'updated_at'})
    return result, entry


def write_log_saved(food_id, grams=None, meal=None, eaten_at=None):
    logged_at = _when(eaten_at, 'eaten_at')
    with db.write_lock:
        con = db.writer()
        with con:
            saved = FOODS.one(con, food_id)
            if not saved:
                raise ValueError(f'no saved food {food_id!r}; my_foods() lists them')
            result, entry = _log_saved(con, saved, grams, meal, logged_at)
    return dict(result=result, entry=entry)


def write_usual(name, meal=None, eaten_at=None):
    """A saved food whose name matches first (its usual amount), else the last time this food was logged (the same
    amount again)."""
    logged_at = _when(eaten_at, 'eaten_at')
    want = name.strip().lower()
    with db.write_lock:
        con = db.writer()
        with con:
            saved = [s for s in FOODS.listing(con) if want in s['food']['product']['name'].lower()]
            if saved:
                saved.sort(key=lambda s: (s['food']['product']['name'].lower() != want, -int((s['food'].get('usage') or {}).get('count') or 0)))
                result, entry = _log_saved(con, saved[0], None, meal, logged_at)
                return dict(result=result, from_saved_food=saved[0]['id'], entry=entry)
            t = _today()
            past = [e for e in food.rows(con, (t - dt.timedelta(days=120)).isoformat(), t.isoformat(), newest_first=True)
                    if want in (e['name'] or '').lower()]
            if not past:
                raise ValueError(f'nothing called {name!r} in saved foods or the last 120 days of the log; usual_foods() lists what he often has')
            past.sort(key=lambda e: (e['name'].lower() != want,))
            e = past[0]
            per = {k: e[v] for k, v in APP_TO_FOOD.items()}
            item = _food_item(e['name'], e['kcal'], per, logged_at, _meal_for(logged_at, meal or e['meal']), e['source'] or 'quick',
                              grams=e['serving_g'], brand=e['brand'], barcode=e['barcode'], copied_from=e['id'])
            item['id'] = _id('food', None, dict(item))
            result, entry = _log(con, item, True)
    return dict(result=result, copied_from=e['id'], entry=entry)


def write_same_as_yesterday(meal=None, date=None):
    to = dt.date.fromisoformat(date) if date else _today()
    src = to - dt.timedelta(days=1)
    if meal and meal not in library.MEALS:
        raise ValueError('meal must be breakfast, lunch, dinner or snack')
    out = []
    with db.write_lock:
        con = db.writer()
        with con:
            rows = [e for e in food.rows(con, (src - dt.timedelta(days=1)).isoformat(), to.isoformat(), newest_first=False)
                    if e['local'][:10] == src.isoformat() and (not meal or e['meal'] == meal)]
            if not rows:
                raise ValueError(f'nothing logged{" for " + meal if meal else ""} on {src.isoformat()}')
            for e in rows:
                when = T.local(e['logged_at'], e['time_zone']) + dt.timedelta(days=1)
                per = {k: e[v] for k, v in APP_TO_FOOD.items()}
                item = _food_item(e['name'], e['kcal'], per, T.fmt(when), e['meal'], e['source'] or 'quick', grams=e['serving_g'],
                                  brand=e['brand'], barcode=e['barcode'], copied_from=e['id'])
                item['time_zone'] = e['time_zone']
                item['id'] = str(uuid.uuid5(ID_SPACE, 'again' + e['id']))   # copying the same day twice stores nothing new
                result, entry = _log(con, item, True)
                out.append(dict(result=result, entry=entry))
    return dict(copied_from=src.isoformat(), to=to.isoformat(), entries=out)


def write_food_goal(goal=None, pace_percent=None, protein_per_lean_kg=None, fat_per_kg=None, fibre_grams=None):
    with db.write_lock:
        con = db.writer()
        with con:
            old = settings.one(con, 'food_goal')
            v = dict((old or {}).get('value') or {'goal': 'lose', 'pacePercent': 0.5, 'proteinPerLeanKg': 2.2, 'fatPerKg': 0.8,
                                                   'fibreGrams': 30.0})
            for k, x in (('goal', goal), ('pacePercent', pace_percent), ('proteinPerLeanKg', protein_per_lean_kg),
                         ('fatPerKg', fat_per_kg), ('fibreGrams', fibre_grams)):
                if x is not None:
                    v[k] = x
            try:
                settings.put(con, 'food_goal', v, origin='agent')
            except settings.Bad as e:
                raise ValueError(str(e))
    return dict(result='set', food_goal=settings.one(db.reader(), 'food_goal'))


def write_lighter(lighter=True):
    with db.write_lock:
        con = db.writer()
        with con:
            ws = training_week.week_start(training_week.today())
            v = training_week.changes_for(con, ws)
            v['lighter'] = lighter
            settings.put(con, 'week_changes', v, origin='agent')
    return dict(result='set', week_changes=v)


def write_soak(kind, minutes, at=None, soak_id=None):
    when = _when(at, 'at')
    sid = _id('soak', soak_id, dict(kind=kind, at=when))
    with db.write_lock:
        con = db.writer()
        with con:
            res = _put(con, SOAKS, sid, dict(date=when, minutes=minutes, kind=kind))
    return dict(result='new' if res['created'] else 'replaced', soak=SOAKS.one(db.reader(), sid))


def write_experiment(change=None, start_date=None, stop=False):
    with db.write_lock:
        con = db.writer()
        with con:
            if stop:
                return dict(result='stopped' if settings.delete(con, 'experiment', origin='agent') else 'no experiment running')
            day = dt.date.fromisoformat(start_date) if start_date else _today() + dt.timedelta(days=1)   # the app starts tomorrow
            start = dt.datetime.combine(day, dt.time(), T.zone(HOME_TZ))
            try:
                settings.put(con, 'experiment', dict(change=change, start=T.fmt(start), timeZone=HOME_TZ), origin='agent')
            except settings.Bad as e:
                raise ValueError(str(e))
    return dict(result='started', experiment=settings.one(db.reader(), 'experiment'),
                note='Six weeks, the change on alternate weeks; the app compares HRV, sleep and glucose.')


def write_period(date=None, flow='unspecified', period_id=None):
    d = date or _today().isoformat()
    pid = period_id or str(uuid.uuid5(ID_SPACE, 'period' + d))
    with db.write_lock:
        con = db.writer()
        with con:
            res = _put(con, PERIODS, pid, dict(date=d, flow=flow))
    return dict(result='new' if res['created'] else 'replaced', period=PERIODS.one(db.reader(), pid))


# ---------------------------------------------------------------- the tools
def register(mcp):
    @mcp.tool(annotations=ToolAnnotations(title='Recipes', **READ))
    async def recipes() -> dict:
        """His recipes from the app: portions, portions left, how many are planned onto days or in the freezer, and
        one portion's grams and nutrients. recipe(id) for the ingredients."""
        return await run_in_threadpool(read_recipes)

    @mcp.tool(annotations=ToolAnnotations(title='One recipe', **READ))
    async def recipe(recipe_id: str) -> dict:
        """One recipe in full: ingredients with grams and per-100 g numbers, cooked weight, totals, one portion, and
        its planned portions."""
        return await run_in_threadpool(read_recipe, recipe_id)

    @mcp.tool(annotations=ToolAnnotations(title='Planned portions', **READ))
    async def planned_portions(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Recipe portions planned onto days and meals (default the next 14 days), not yet eaten, and the ones in the
        freezer (no day yet)."""
        return await run_in_threadpool(read_planned, date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Saved foods', **READ))
    async def my_foods(favourites_only: bool = False) -> dict:
        """His saved foods: favourites and his own foods (Quick add, nutrition labels), with the usual amount and what
        it adds up to. log_saved_food logs one."""
        return await run_in_threadpool(read_my_foods, favourites_only)

    @mcp.tool(annotations=ToolAnnotations(title='Foods he often has', **READ))
    async def usual_foods(days: int = 60) -> dict:
        """What he often eats, from the food log of the last `days`: each food, how many times, its usual meal and the
        last amount. log_usual logs one again."""
        return await run_in_threadpool(read_usual, max(7, min(days, 365)))

    @mcp.tool(annotations=ToolAnnotations(title='Cycle', **READ))
    async def cycle(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Period days from Apple Health (and any logged through log_period) over a range (default the last 120
        days), when each period started, and the average cycle length."""
        return await run_in_threadpool(read_cycle, date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Sauna and hot baths', **READ))
    async def soaks(date_from: Optional[str] = None, date_to: Optional[str] = None) -> dict:
        """Sauna and hot-bath sessions over a range (default the last 30 days), for heat acclimation."""
        return await run_in_threadpool(read_soaks, date_from, date_to)

    @mcp.tool(annotations=ToolAnnotations(title='Save a recipe', **WRITE))
    async def put_recipe(name: str, ingredients: List[Ingredient], portions: int = 4, cooked_grams: Optional[float] = None,
                         portions_left: Optional[int] = None, recipe_id: Optional[str] = None) -> dict:
        """WRITES to the database: saves a recipe (new, or replaces recipe_id's): each ingredient with grams and its
        numbers per 100 g, how many portions it makes and, if weighed, the cooked weight of the whole pot. Confirm with
        George first."""
        return await run_in_threadpool(write_recipe, name, ingredients, portions, cooked_grams, portions_left, recipe_id)

    @mcp.tool(annotations=ToolAnnotations(title='Plan a recipe portion', **WRITE))
    async def plan_portion(recipe_id: str, day: Optional[str] = None, meal: Optional[str] = None,
                           portion_id: Optional[str] = None) -> dict:
        """WRITES to the database: plans one portion of a recipe onto a day (yyyy-MM-dd) and meal, or with no day puts
        it in the freezer. portion_id changes an existing plan. delete_entry(kind="planned_portion") removes one.
        Confirm with George first."""
        return await run_in_threadpool(write_portion_plan, recipe_id, day, meal, portion_id)

    @mcp.tool(annotations=ToolAnnotations(title='Log a recipe portion', **WRITE))
    async def log_recipe_portion(recipe_id: str, portions: float = 1, meal: Optional[str] = None, eaten_at: Optional[str] = None,
                                 planned_portion_id: Optional[str] = None) -> dict:
        """WRITES to the database: logs portions of a recipe as eaten (its share of the pot), takes them off the
        portions left, and marks a planned portion eaten if given. meal defaults to the plan's, else the time's.
        Confirm with George first."""
        return await run_in_threadpool(write_recipe_portion, recipe_id, portions, meal, eaten_at, planned_portion_id)

    @mcp.tool(annotations=ToolAnnotations(title='Save a food', **WRITE))
    async def save_food(name: str, kcal_per_100g: float, protein_per_100g: Optional[float] = None,
                        carbs_per_100g: Optional[float] = None, fat_per_100g: Optional[float] = None,
                        fibre_per_100g: Optional[float] = None, sugar_per_100g: Optional[float] = None,
                        sat_fat_per_100g: Optional[float] = None, salt_per_100g: Optional[float] = None,
                        serving_g: Optional[float] = None, serving_label: Optional[str] = None, brand: Optional[str] = None,
                        barcode: Optional[str] = None, source: str = 'quick', favourite: bool = True,
                        food_id: Optional[str] = None) -> dict:
        """WRITES to the database: saves one of his own foods (source quick, or label for numbers off a nutrition
        label), per 100 g, as a favourite by default, so it can be logged in one go. Confirm with George first."""
        return await run_in_threadpool(lambda: write_saved_food(
            name, kcal_per_100g, protein_per_100g, carbs_per_100g, fat_per_100g, fibre_per_100g, sugar_per_100g,
            sat_fat_per_100g, salt_per_100g, serving_g, serving_label, brand, barcode, source, favourite, food_id))

    @mcp.tool(annotations=ToolAnnotations(title='Favourite a food', **WRITE))
    async def set_favourite(food_id: str, favourite: bool = True) -> dict:
        """WRITES to the database: marks a saved food as a favourite, or not. Confirm with George first."""
        return await run_in_threadpool(write_favourite, food_id, favourite)

    @mcp.tool(annotations=ToolAnnotations(title='Log a saved food', **WRITE))
    async def log_saved_food(food_id: str, grams: Optional[float] = None, meal: Optional[str] = None,
                             eaten_at: Optional[str] = None) -> dict:
        """WRITES to the database: logs a saved food at its usual amount (or grams). Confirm with George first."""
        return await run_in_threadpool(write_log_saved, food_id, grams, meal, eaten_at)

    @mcp.tool(annotations=ToolAnnotations(title='Log my usual', **WRITE))
    async def log_usual(name: str, meal: Optional[str] = None, eaten_at: Optional[str] = None) -> dict:
        """WRITES to the database: logs a food he has often, by name: a saved food at its usual amount, else the same
        amount as the last time it was logged. Confirm with George first."""
        return await run_in_threadpool(write_usual, name, meal, eaten_at)

    @mcp.tool(annotations=ToolAnnotations(title='Same as yesterday', **WRITE))
    async def same_as_yesterday(meal: Optional[str] = None, date: Optional[str] = None) -> dict:
        """WRITES to the database: copies what he logged the day before `date` (default today), for one meal or the
        whole day, at the same times. Copying the same day again stores nothing new. Confirm with George first."""
        return await run_in_threadpool(write_same_as_yesterday, meal, date)

    @mcp.tool(annotations=ToolAnnotations(title='Set the food goal', **WRITE))
    async def set_food_goal(goal: Optional[str] = None, pace_percent: Optional[float] = None,
                            protein_per_lean_kg: Optional[float] = None, fat_per_kg: Optional[float] = None,
                            fibre_grams: Optional[float] = None) -> dict:
        """WRITES to the database: the goal the app works his targets out from: lose, maintain or gain; pace as % of
        body weight a week (e.g. 0.5); protein per kg of lean mass; minimum fat per kg; fibre grams. Only the given
        ones change. Confirm with George first."""
        return await run_in_threadpool(write_food_goal, goal, pace_percent, protein_per_lean_kg, fat_per_kg, fibre_grams)

    @mcp.tool(annotations=ToolAnnotations(title='Lighter week', **WRITE))
    async def set_lighter_week(lighter: bool = True) -> dict:
        """WRITES to the database: takes this week's training lighter (or back to normal). Confirm with George first."""
        return await run_in_threadpool(write_lighter, lighter)

    @mcp.tool(annotations=ToolAnnotations(title='Log a sauna or hot bath', **WRITE))
    async def log_soak(kind: str, minutes: float, at: Optional[str] = None, soak_id: Optional[str] = None) -> dict:
        """WRITES to the database: logs a sauna (kind "sauna") or hot bath ("hotBath") session. Confirm with George
        first."""
        return await run_in_threadpool(write_soak, kind, minutes, at, soak_id)

    @mcp.tool(annotations=ToolAnnotations(title='Start an experiment', **WRITE))
    async def start_experiment(change: str, start_date: Optional[str] = None) -> dict:
        """WRITES to the database: starts a six-week experiment with one change on alternate weeks (from tomorrow, or
        start_date), replacing any running one. The app compares HRV, sleep and glucose. Confirm with George first."""
        return await run_in_threadpool(write_experiment, change, start_date)

    @mcp.tool(annotations=ToolAnnotations(title='Stop the experiment', **DELETE))
    async def stop_experiment() -> dict:
        """WRITES to the database: stops the running experiment. Confirm with George first."""
        return await run_in_threadpool(lambda: write_experiment(stop=True))

    @mcp.tool(annotations=ToolAnnotations(title='Log a period day', **WRITE))
    async def log_period(date: Optional[str] = None, flow: str = 'unspecified', period_id: Optional[str] = None) -> dict:
        """WRITES to the database: logs a period day (default today) with flow unspecified, light, medium, heavy or
        none. The app writes it into Apple Health when it syncs. Confirm with George first."""
        return await run_in_threadpool(write_period, date, flow, period_id)
