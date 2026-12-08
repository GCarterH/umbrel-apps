"""Scan comparisons (POST/GET /api/v1/scan-comparisons): a camera vitals or pulse-mirror scan with what the strap and
the Watch measured over the same minutes, sent by the app to check the scans' accuracy. Body {"items": [{id, kind
(camera_vitals/pulse_mirror), start, end, phone {...}, strap {...}, watch {...}, pairs [...], app_version}]}, gzip or
plain; each kept whole. Reply {stored, rejected: [{id, reason}]}: stored counts new and already-stored items, so
stored + rejected = items sent.
"""
import json
from . import timeutil as T

KINDS = {'camera_vitals', 'pulse_mirror'}


def store(con, items):
    stored, rejected, now = 0, [], T.now()
    for it in items:
        iid = it.get('id') if isinstance(it, dict) else None
        reason = None
        if not isinstance(iid, str) or not iid:
            reason = 'missing id'
        elif it.get('kind') not in KINDS:
            reason = 'kind must be camera_vitals or pulse_mirror'
        elif not isinstance(it.get('phone'), dict):
            reason = 'missing phone'
        else:
            try:
                start = T.norm(it.get('start'))
                end = T.norm(it['end']) if it.get('end') else None
            except (TypeError, ValueError):
                reason = 'bad start or end time'
        if reason:
            rejected.append(dict(id=iid if isinstance(iid, str) else None, reason=reason))
            continue
        con.execute('INSERT OR IGNORE INTO scan_comparisons (id, kind, start, "end", body_json, received_at) VALUES (?,?,?,?,?,?)',
                    (iid, it['kind'], start, end, json.dumps(it, separators=(',', ':'), ensure_ascii=False), now))
        stored += 1
    return dict(stored=stored, rejected=rejected)


def rows(con, date_from=None, date_to=None):
    where, args = ['1 = 1'], []
    if date_from:
        where.append('start >= ?'); args.append(date_from + 'T00:00:00Z')
    if date_to:
        where.append('start <= ?'); args.append(date_to + 'T23:59:59Z')
    return [dict(json.loads(r['body_json']), received_at=r['received_at'])
            for r in con.execute(f'SELECT * FROM scan_comparisons WHERE {" AND ".join(where)} ORDER BY start DESC', args)]
