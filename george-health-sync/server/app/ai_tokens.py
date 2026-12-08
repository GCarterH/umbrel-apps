"""Tokens for AI assistants (Claude and other MCP clients) on /mcp, made and revoked on the setup page (/connect).

The phone's token (config.get_token) still works everywhere. An AI token works on /mcp only, never on /api/v1:
  read   the read tools only; a call to a tool that changes the database is refused
  write  every tool, reads and writes
Only a SHA-256 hash is stored, so a token is shown once, when it's made, and never again. Revoking is immediate.
"""
import hashlib, secrets, threading, time
from . import db, timeutil as T

SCOPES = {'read': 'Read only', 'write': 'Read and write'}
PREFIX = 'hsai_'
_seen = {}            # token id -> monotonic time last_used_at was written (written at most every 10 minutes)
_seen_lock = threading.Lock()


class Bad(ValueError):
    pass


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def as_dict(r):
    return dict(id=r['id'], name=r['name'], scope=r['scope'], scope_name=SCOPES.get(r['scope'], r['scope']), hint=r['hint'],
                created_at=r['created_at'], last_used_at=r['last_used_at'], revoked_at=r['revoked_at'])


def create(con, name, scope):
    """Make a token. Returns (its row as a dict, the token): the only time the token itself is available."""
    name = (name or '').strip()
    if not name or len(name) > 60:
        raise Bad('name: 1 to 60 characters')
    if scope not in SCOPES:
        raise Bad('scope must be read or write')
    token = PREFIX + secrets.token_urlsafe(32)
    tid = secrets.token_hex(6)
    con.execute('INSERT INTO ai_tokens (id, name, scope, hash, hint, created_at) VALUES (?,?,?,?,?,?)',
                (tid, name, scope, _hash(token), token[-4:], T.now()))
    return as_dict(con.execute('SELECT * FROM ai_tokens WHERE id = ?', (tid,)).fetchone()), token


def revoke(con, tid):
    n = con.execute('UPDATE ai_tokens SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL', (T.now(), tid)).rowcount
    return n > 0


def listing(con):
    return [as_dict(r) for r in con.execute('SELECT * FROM ai_tokens ORDER BY revoked_at IS NOT NULL, created_at DESC')]


def check(token):
    """(id, scope) for a live AI token, else None. Notes when it was last used (at most every 10 minutes)."""
    if not token or not token.startswith(PREFIX):
        return None
    r = db.reader().execute('SELECT id, scope FROM ai_tokens WHERE hash = ? AND revoked_at IS NULL', (_hash(token),)).fetchone()
    if not r:
        return None
    now = time.monotonic()
    with _seen_lock:
        due = now - _seen.get(r['id'], -1e9) > 600
        if due:
            _seen[r['id']] = now
    if due:
        threading.Thread(target=_touch, args=(r['id'],), daemon=True).start()
    return r['id'], r['scope']


def _touch(tid):
    with db.write_lock:
        con = db.writer()
        with con:
            con.execute('UPDATE ai_tokens SET last_used_at = ? WHERE id = ?', (T.now(), tid))
