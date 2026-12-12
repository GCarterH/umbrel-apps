"""The app's food library and a few small logs, kept as the app sends them (JSON documents, plans.JsonDocs): each
PUT replaces one, a PUT older than the stored one is refused (409), deletes are soft, and every change goes into the
changes feed. Shapes follow the app's own models (camelCase); docs/sync-api.md has them in full.

  recipe           /api/v1/recipes/{id}           Recipe: name, ingredients [{id, product, grams}], portions,
                                                  cookedGrams, portionsLeft, cooked
  planned_portion  /api/v1/planned-portions/{id}  PlannedPortion: recipeID, day (yyyy-MM-dd; null = in the freezer),
                                                  meal, eaten, eatenEntryID
  my_food          /api/v1/my-foods/{id}          a saved food: product (FoodProduct), productID, favourite, own,
                                                  usage {count, lastGrams, lastUsed}
  soak             /api/v1/soaks/{id}             sauna or hot bath: date, minutes, kind (sauna | hotBath)
  period           /api/v1/periods/{id}           a period day for Apple Health: date (yyyy-MM-dd), flow
  machine          /api/v1/machines/{id}          a gym machine saved as a custom exercise (id custom-<UUID>): name,
                                                  muscle, equipment "machine"
"""
import datetime as dt
from . import timeutil as T
from .plans import Bad, JsonDocs

MEALS = ('breakfast', 'lunch', 'dinner', 'snack')
SOURCES = ('openfoodfacts', 'cofid', 'photo', 'label', 'quick', 'recipe')
NUTRIENTS = ('kcal', 'protein', 'carbs', 'fat', 'satFat', 'sugar', 'fibre', 'salt')
FLOWS = ('unspecified', 'light', 'medium', 'heavy', 'none')


def _num(v, name, lo=0, hi=None, whole=False, optional=False):
    if v is None and optional:
        return
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (whole and int(v) != v) or v < lo or (hi is not None and v > hi):
        rng = f'{lo} to {hi}' if hi is not None else f'{lo} or more'
        raise Bad(f'{name} must be a {"whole " if whole else ""}number from {rng}')


def _text(v, name, optional=False, longest=200):
    if v is None and optional:
        return
    if not isinstance(v, str) or not v.strip() or len(v) > longest:
        raise Bad(f'{name} must be text (1 to {longest} characters)')


def _date(v, name, optional=False):
    if v is None and optional:
        return
    try:
        dt.date.fromisoformat(v)
    except (TypeError, ValueError):
        raise Bad(f'{name} must be a yyyy-MM-dd date')


def _time(v, name, optional=False):
    if v is None and optional:
        return
    try:
        T.norm(v)
    except (TypeError, ValueError):
        raise Bad(f'{name} must be an ISO-8601 time')


def _bool(v, name, optional=True):
    if v is None and optional:
        return
    if not isinstance(v, bool):
        raise Bad(f'{name} must be true or false')


def check_product(p, name='product'):
    """FoodProduct: name, brand, barcode, source, per100g {kcal, protein, ...}, servingG, servingLabel, recipeID,
    recipePortions."""
    if not isinstance(p, dict):
        raise Bad(f'{name} must be an object')
    _text(p.get('name'), f'{name}.name')
    if p.get('source') not in SOURCES:
        raise Bad(f'{name}.source must be one of ' + ', '.join(SOURCES))
    n = p.get('per100g')
    if not isinstance(n, dict):
        raise Bad(f'{name}.per100g must be an object with kcal')
    _num(n.get('kcal'), f'{name}.per100g.kcal', 0, 900)
    for k in NUTRIENTS[1:]:
        _num(n.get(k), f'{name}.per100g.{k}', 0, 100, optional=True)
    _num(p.get('servingG'), f'{name}.servingG', 0, 5000, optional=True)


def check_recipe(b):
    _text(b.get('name'), 'name')
    ing = b.get('ingredients')
    if not isinstance(ing, list) or len(ing) > 200:
        raise Bad('ingredients must be a list (up to 200)')
    for i, x in enumerate(ing):
        if not isinstance(x, dict):
            raise Bad(f'ingredients[{i}] must be an object')
        check_product(x.get('product'), f'ingredients[{i}].product')
        _num(x.get('grams'), f'ingredients[{i}].grams', 0, 20000)
    _num(b.get('portions'), 'portions', 1, 100, whole=True)
    _num(b.get('portionsLeft'), 'portionsLeft', 0, b['portions'], whole=True, optional=True)
    _num(b.get('cookedGrams'), 'cookedGrams', 0, 50000, optional=True)
    _time(b.get('cooked'), 'cooked', optional=True)


def check_portion(b):
    _text(b.get('recipeID'), 'recipeID', longest=100)
    _date(b.get('day'), 'day', optional=True)
    if b.get('meal') is not None and b['meal'] not in MEALS:
        raise Bad('meal must be breakfast, lunch, dinner or snack')
    if b.get('day') and not b.get('meal'):
        raise Bad('a planned day needs a meal')
    _bool(b.get('eaten'), 'eaten')


def check_food(b):
    check_product(b.get('product'))
    _text(b.get('productID'), 'productID', optional=True, longest=300)
    _bool(b.get('favourite'), 'favourite')
    _bool(b.get('own'), 'own')
    u = b.get('usage')
    if u is not None:
        if not isinstance(u, dict):
            raise Bad('usage must be {count, lastGrams, lastUsed}')
        _num(u.get('count'), 'usage.count', 0, whole=True, optional=True)
        _num(u.get('lastGrams'), 'usage.lastGrams', 0, 5000, optional=True)
        _time(u.get('lastUsed'), 'usage.lastUsed', optional=True)


def check_soak(b):
    _time(b.get('date'), 'date')
    _num(b.get('minutes'), 'minutes', 1, 240)
    if b.get('kind') not in ('sauna', 'hotBath'):
        raise Bad('kind must be sauna or hotBath')


def check_period(b):
    _date(b.get('date'), 'date')
    if b.get('flow', 'unspecified') not in FLOWS:
        raise Bad('flow must be one of ' + ', '.join(FLOWS))


MUSCLES = ('chest', 'lats', 'shoulders', 'biceps', 'triceps', 'quadriceps', 'hamstrings', 'glutes', 'calves', 'abdominals')


def check_machine(b):
    _text(b.get('name'), 'name', longest=60)
    if b.get('muscle') is not None and b['muscle'] not in MUSCLES:
        raise Bad('muscle must be one of ' + ', '.join(MUSCLES) + ', or null')
    if b.get('equipment') != 'machine':
        raise Bad('equipment must be "machine"')


class _Machines(JsonDocs):
    """Machine ids are the app's custom exercise ids, custom-<UUID>."""
    def put(self, con, doc_id, body, origin='app'):
        if not (doc_id or '').startswith('custom-'):
            raise Bad('id must start with custom-')
        return super().put(con, doc_id, body, origin)


RECIPES = JsonDocs('recipes', 'recipe_json', 'recipe', 'recipe', needs_list='ingredients', check=check_recipe)
PORTIONS = JsonDocs('planned_portions', 'portion_json', 'planned_portion', 'portion', check=check_portion)
FOODS = JsonDocs('my_foods', 'food_json', 'my_food', 'food', check=check_food)
SOAKS = JsonDocs('soaks', 'soak_json', 'soak', 'soak', check=check_soak)
PERIODS = JsonDocs('periods', 'period_json', 'period', 'period', check=check_period)
MACHINES = _Machines('machines', 'machine_json', 'machine', 'machine', check=check_machine)
# url path -> (docs, one item's name in messages)
ROUTES = {'recipes': (RECIPES, 'recipe'), 'planned-portions': (PORTIONS, 'planned portion'), 'my-foods': (FOODS, 'saved food'),
          'soaks': (SOAKS, 'soak'), 'periods': (PERIODS, 'period'), 'machines': (MACHINES, 'machine')}


def recipe_numbers(r):
    """A recipe's totals and one portion, worked out as the app does (Recipe.total, potGrams, perPortion)."""
    total = {k: 0.0 for k in NUTRIENTS}
    raw = 0.0
    for x in r.get('ingredients', []):
        g = float(x.get('grams') or 0)
        raw += g
        for k in NUTRIENTS:
            v = (x.get('product') or {}).get('per100g', {}).get(k)
            if v is not None:
                total[k] += v * g / 100
    portions = max(int(r.get('portions') or 1), 1)
    pot = r.get('cookedGrams') or raw
    per = {k: round(v / portions, 1) for k, v in total.items()}
    return dict(total={k: round(v, 1) for k, v in total.items()}, pot_grams=round(pot, 1), portion_grams=round(pot / portions, 1),
                per_portion=per)
