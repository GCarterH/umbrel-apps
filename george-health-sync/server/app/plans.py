"""Workout plans and routines (PUT/GET/DELETE /api/v1/plans and /api/v1/routines), from the app's Train tab, kept as
the app sends them so the dashboard and Claude can see them. The app keeps the plan in use at id "current".

Plan body: {"name", "days": [{"name", "exercises": [{"name", "sets", "reps"}], "cardio"}], "notes", "updated_at"}.
Only the outside is checked (an object; a plan needs a days list); the rest is stored untouched. A PUT replaces the
document and brings back a deleted one. A PUT whose updated_at is older than the stored one's is refused as stale.
"""
import json
from . import db, timeutil as T
from .documents import ID_RE
from .settings import Stale, newer


class Bad(Exception):
    pass


class JsonDocs:
    """A table of JSON documents by id: (id, name, <json_col>, origin, client_updated_at, received_at, updated_at,
    deleted_at)."""
    def __init__(self, table, json_col, kind, out_key, needs_list=None, check=None):
        self.table, self.json_col, self.kind, self.out_key, self.needs_list = table, json_col, kind, out_key, needs_list
        self.check = check   # check(body) raises Bad for a body that doesn't fit
        self.FIELDS = ['id', 'name', out_key, 'origin', 'received_at', 'updated_at']

    def put(self, con, doc_id, body, origin='app'):
        """Store or replace one. Returns {id, created}. Raises Bad or Stale."""
        if not ID_RE.match(doc_id or ''):
            raise Bad('id: letters, digits, dot, dash or underscore, up to 100')
        if not isinstance(body, dict):
            raise Bad('expected a JSON object')
        if self.needs_list and not isinstance(body.get(self.needs_list), list):
            raise Bad(f'{self.needs_list} must be a list')
        name = body.get('name')
        if name is not None and not isinstance(name, str):
            raise Bad('name must be text')
        if self.check:
            self.check(body)
        now = T.now()
        if origin == 'agent' or not body.get('updated_at'):
            body = dict(body, updated_at=now)
        client = body['updated_at']
        old = con.execute(f'SELECT * FROM {self.table} WHERE id = ?', (doc_id,)).fetchone()
        if old and old['deleted_at'] is None and old['client_updated_at'] and newer(old['client_updated_at'], client):
            raise Stale(self.as_dict(old))
        con.execute(f'INSERT INTO {self.table} (id, name, {self.json_col}, origin, client_updated_at, received_at, updated_at, deleted_at) '
                    f'VALUES (?,?,?,?,?,?,?,NULL) ON CONFLICT(id) DO UPDATE SET name = excluded.name, '
                    f'{self.json_col} = excluded.{self.json_col}, origin = excluded.origin, '
                    f'client_updated_at = excluded.client_updated_at, updated_at = excluded.updated_at, deleted_at = NULL',
                    (doc_id, name, json.dumps(body, separators=(',', ':'), ensure_ascii=False), origin, client, now, now))
        db.record_change(con, self.kind, doc_id, 'upsert', origin)
        return dict(id=doc_id, created=old is None or old['deleted_at'] is not None)

    def delete(self, con, doc_id, origin='app'):
        """Mark one deleted. True if it was there and not already deleted."""
        now = T.now()
        n = con.execute(f'UPDATE {self.table} SET deleted_at = ?, updated_at = ?, origin = ? WHERE id = ? AND deleted_at IS NULL',
                        (now, now, origin, doc_id)).rowcount
        if n:
            db.record_change(con, self.kind, doc_id, 'delete', origin)
        return n > 0

    def as_dict(self, r):
        return {'id': r['id'], 'name': r['name'], self.out_key: json.loads(r[self.json_col]), 'origin': r['origin'],
                'received_at': r['received_at'], 'updated_at': r['updated_at']}

    def listing(self, con):
        """Every one, most recently changed first."""
        return [self.as_dict(r) for r in con.execute(
            f'SELECT * FROM {self.table} WHERE deleted_at IS NULL ORDER BY updated_at DESC, id')]

    def one(self, con, doc_id):
        r = con.execute(f'SELECT * FROM {self.table} WHERE id = ? AND deleted_at IS NULL', (doc_id,)).fetchone()
        return self.as_dict(r) if r else None


PLANS = JsonDocs('workout_plans', 'plan_json', 'plan', 'plan', needs_list='days')
ROUTINES = JsonDocs('routines', 'routine_json', 'routine', 'routine')
FIELDS = PLANS.FIELDS
put, delete, as_dict, listing, one = PLANS.put, PLANS.delete, PLANS.as_dict, PLANS.listing, PLANS.one
