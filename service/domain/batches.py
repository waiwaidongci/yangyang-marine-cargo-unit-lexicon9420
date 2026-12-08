"""Issue manifest batch conclusions pinned to a single evidence snapshot."""
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import journal, postings, semantics, withdrawals


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS payload_batch(
        batch TEXT PRIMARY KEY, digest TEXT NOT NULL, conclusion TEXT NOT NULL,
        version INTEGER NOT NULL, incident_cutoff INTEGER NOT NULL, evidence TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')


def corrections(db, version, evidence):
    """Publication changes after `version` that touch records the batch relied on."""
    current = journal.current(db)
    if not evidence or current <= version:
        return []
    involved = set(evidence)
    report = postings.difference(db, {'previous': version, 'version': current})
    return [item for item in report['difference'] if item['record'] in involved]


def incidents(db, cutoff, evidence):
    """Corrective events after the cutoff that target records the batch relied on."""
    if not evidence:
        return []
    placeholders = ','.join('?' for _ in evidence)
    rows = db.execute(f'''SELECT sequence,incident,record,change,effect,cause FROM incident_event
        WHERE sequence>? AND record IN ({placeholders}) ORDER BY sequence''', (cutoff, *evidence))
    return [dict(row) for row in rows]


def respond(db, row, created):
    conclusion = json.loads(row['conclusion'])
    evidence = json.loads(row['evidence'])
    return {**conclusion, 'batch': row['batch'], 'created': created,
            'version': row['version'], 'incident_cutoff': row['incident_cutoff'],
            'unadopted': {'corrections': corrections(db, row['version'], evidence),
                          'incidents': incidents(db, row['incident_cutoff'], evidence)}}


def check(db, data):
    if data.get('batch') is None:
        return semantics.compare_loads(db, data)
    batch = journal.identifier(data.get('batch'), 'batch')
    entries, maximum = semantics.payload_lines(data)
    digest = payload_hash({'lines': entries, 'reefer_payload_kg': maximum})
    row = db.execute('SELECT * FROM payload_batch WHERE batch=?', (batch,)).fetchone()
    if row is not None:
        if row['digest'] != digest:
            raise ServiceError(409, 'batch_reused', 'Batch identifier is already bound to a different manifest')
        return respond(db, row, False)
    version = journal.current(db)
    cutoff = withdrawals.sequence(db)
    conclusion, evidence = semantics.evaluate_loads(db, entries, maximum, version, cutoff)
    db.execute('INSERT INTO payload_batch(batch,digest,conclusion,version,incident_cutoff,evidence) VALUES(?,?,?,?,?,?)',
               (batch, digest, encode(conclusion), version, cutoff, encode(evidence)))
    row = db.execute('SELECT * FROM payload_batch WHERE batch=?', (batch,)).fetchone()
    return respond(db, row, True)


def read(db, data):
    batch = journal.identifier(data.get('batch'), 'batch')
    row = db.execute('SELECT * FROM payload_batch WHERE batch=?', (batch,)).fetchone()
    if row is None:
        raise ServiceError(404, 'batch_unknown', 'The requested batch conclusion is missing')
    return respond(db, row, False)
