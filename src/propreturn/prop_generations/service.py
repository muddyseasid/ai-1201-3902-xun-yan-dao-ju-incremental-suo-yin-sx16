from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3

from ..business_facts.contracts import (
    facts_from_rows, parse_recall, parse_signoff, parse_stop,
)
from ..model import Conflict, ContractError, Missing, encoded, fingerprint, identifier, integer, mapping, text
from .contracts import Snapshot, parse_changes


DDL = '''
CREATE TABLE IF NOT EXISTS editions (
    id INTEGER PRIMARY KEY, previous INTEGER NOT NULL, policy TEXT NOT NULL,
    search_image TEXT NOT NULL, seal TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS edition_items (
    edition INTEGER NOT NULL REFERENCES editions(id), key TEXT NOT NULL,
    revision INTEGER NOT NULL, payload TEXT, PRIMARY KEY (edition, key)
);
CREATE TABLE IF NOT EXISTS switchboard (
    sequence INTEGER PRIMARY KEY, target INTEGER NOT NULL, action TEXT NOT NULL, owner TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exclusion (
    key TEXT PRIMARY KEY, turn INTEGER NOT NULL, withheld INTEGER NOT NULL, comment TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recall_orders (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL, through INTEGER NOT NULL,
    window_start INTEGER NOT NULL, window_end INTEGER NOT NULL,
    region TEXT NOT NULL DEFAULT 'all',
    reason TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS discontinuation_orders (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL, through INTEGER,
    window_start INTEGER NOT NULL, window_end INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, epoch INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS release_signoffs (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL, revision INTEGER NOT NULL, signed_by TEXT NOT NULL,
    window_start INTEGER NOT NULL, window_end INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '', operator TEXT NOT NULL, epoch INTEGER NOT NULL
);
'''


class Database:
    def __init__(self, location):
        self.path = Path(location)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(location)) as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript(DDL)

    @contextmanager
    def transaction(self, modifying=False):
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                db.execute('BEGIN IMMEDIATE' if modifying else 'BEGIN DEFERRED')
                yield db


def pointer(db, expected=None):
    live = db.execute('SELECT sequence, target FROM switchboard ORDER BY sequence DESC LIMIT 1').fetchone()
    sequence, number = live if live else (0,0)
    if expected is not None and sequence != expected:
        raise Conflict('STALE_EPOCH')
    return sequence, number


def materialize(db, number):
    if not number:
        return {}, {}, {}, {}, 0, ''
    meta = db.execute('SELECT previous,policy,search_image,seal FROM editions WHERE id=?', (number,)).fetchone()
    if meta is None:
        raise Missing('UNKNOWN_GENERATION')
    rows, revisions = {}, {}
    for key, revision, item in db.execute('SELECT key,revision,payload FROM edition_items WHERE edition=? ORDER BY key',(number,)):
        revisions[key] = revision
        if item is not None:
            rows[key] = json.loads(item)
    parent, options, search, seal = meta
    return rows, revisions, json.loads(options), json.loads(search), parent, seal


def load_facts(db):
    recalls = db.execute(
        'SELECT id,key,through,window_start,window_end,region,reason,operator,epoch '
        'FROM recall_orders ORDER BY id').fetchall()
    stops = db.execute(
        'SELECT id,key,window_start,window_end,reason,operator,epoch,through '
        'FROM discontinuation_orders ORDER BY id').fetchall()
    signoffs = db.execute(
        'SELECT id,key,revision,signed_by,window_start,window_end,reason,operator,epoch '
        'FROM release_signoffs ORDER BY id').fetchall()
    return facts_from_rows(recalls, stops, signoffs)


def switch(db, version, method, operator):
    command = 'INSERT INTO switchboard(target,action,owner) VALUES (?,?,?)'
    return db.execute(command, (version,method,operator)).lastrowid


def apply_delta(content, stamps, delta):
    for key, item in delta.records.items():
        new_number = item['revision']
        if stamps.get(key, 0) >= new_number:
            if content.get(key) == item:
                continue
            raise Conflict(f'{key}: STALE_RECORD')
        stamps[key] = new_number
        content[key] = item
    for key, new_number in delta.removed.items():
        if new_number <= stamps.get(key, 0):
            raise Conflict(f'{key}: STALE_TOMBSTONE')
        stamps[key] = new_number
        content.pop(key, None)


class Catalog:
    def __init__(self, path, compiler):
        self.database = Database(path)
        self.compiler = compiler

    def read(self):
        with self.database.transaction() as db:
            generation, version = pointer(db)
            documents, _, policy, index, parent, digest = materialize(db, version)
            holds = {key: {'revision': turn,'blocked': bool(blocked),'reason': reason}
                     for key,turn,blocked,reason in db.execute('SELECT * FROM exclusion')}
            facts = load_facts(db)
        return Snapshot(generation, version, parent, digest, index, policy, holds, documents, facts)

    def promote(self, request):
        delta = parse_changes(mapping(request, 'edition delta'))
        actor = identifier(request.get('operator', 'desk'), 'owner')
        gate = integer(request.get('expected_epoch'), 'expected_epoch')
        with self.database.transaction(True) as db:
            epoch, previous = pointer(db, gate)
            records, prior, rules, search, _, digest = materialize(db, previous)
            apply_delta(records, prior, delta)
            if len(records) > 3000:
                raise ContractError('CATALOG_CAPACITY')
            rules = mapping(request.get('policy', rules), 'edition policy')
            search = self.compiler(records, rules, search, delta.records.keys() | delta.removed.keys())
            signature = fingerprint([records, prior, rules, search])
            report = {'digest': signature, 'rejected': delta.rejected, 'accepted': len(delta.records), 'removed': len(delta.removed)}
            if digest == signature:
                return report | {'epoch': epoch, 'version': previous, 'unchanged': True}
            insert = 'INSERT INTO editions(previous,policy,search_image,seal) VALUES (?,?,?,?)'
            number = db.execute(insert,(previous, encoded(rules), encoded(search), signature)).lastrowid
            tuples = ((number,key,serial,encoded(records[key]) if key in records else None) for key,serial in prior.items())
            db.executemany('INSERT INTO edition_items VALUES (?,?,?,?)', tuples)
            return report | {'epoch': switch(db, number, 'publish', actor), 'version': number}

    def restore(self, data):
        new = integer(data.get('version'), 'edition to restore', 1)
        operator = identifier(data.get('operator', 'desk'), 'responsible desk')
        with self.database.transaction(True) as db:
            epoch, old = pointer(db, integer(data.get('expected_epoch'),'expected_epoch'))
            if db.execute('SELECT id FROM editions WHERE id=?',(new,)).fetchone() is None:
                raise Missing('UNKNOWN_GENERATION')
            generation = switch(db, new, 'rollback', operator) if old != new else epoch
        return dict(version=new, epoch=generation, previous=old)

    def hold(self, instruction):
        item = identifier(instruction.get('key'),'frozen entry')
        turn = integer(instruction.get('revision'),'hold revision',1)
        flag = instruction.get('blocked')
        if type(flag) is not bool:
            raise ContractError('blocked: BOOLEAN_REQUIRED')
        why = text(instruction.get('reason'),'restriction explanation',120)
        maker = identifier(instruction.get('operator','desk'),'operator')
        with self.database.transaction(True) as db:
            _, version = pointer(db, integer(instruction.get('expected_epoch'),'expected_epoch'))
            query = '''INSERT INTO exclusion VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE
                       SET turn=excluded.turn, withheld=excluded.withheld, comment=excluded.comment
                       WHERE excluded.turn>exclusion.turn'''
            changed = db.execute(query,(item,turn,int(flag),why)).rowcount
            if not changed:
                raise Conflict('STALE_HOLD')
            epoch = switch(db,version,'hold',maker)
        return {'key':item,'revision':turn,'blocked':flag,'reason':why,'epoch':epoch,'version':version}

    def _record_fact(self, payload, parse, action, insert_sql, params):
        """登记一条与代际内容解耦的当前业务事实，并推动激活代际前进。"""
        parsed = parse(payload)
        gate = integer(payload.get('expected_epoch'), 'expected_epoch')
        with self.database.transaction(True) as db:
            epoch, version = pointer(db, gate)
            new_epoch = switch(db, version, action, parsed['operator'])
            fact_id = db.execute(insert_sql, params(parsed, new_epoch)).lastrowid
        receipt = {'kind': action, 'fact_id': fact_id, 'epoch': new_epoch, 'version': version}
        receipt.update(parsed)
        return receipt

    def register_recall(self, payload):
        """登记撤回令：覆盖 through 修订及更早版本，回滚后依然有效。"""
        return self._record_fact(
            payload, parse_recall, 'recall',
            'INSERT INTO recall_orders(key,through,window_start,window_end,region,reason,operator,epoch)'
            ' VALUES (?,?,?,?,?,?,?,?)',
            lambda p, epoch: (p['key'], p['through'], p['start'], p['end'], p['region'],
                               p['reason'], p['operator'], epoch))

    def register_discontinuation(self, payload):
        """登记停办令：业务停办继续拦截该键（默认全部修订）。"""
        return self._record_fact(
            payload, parse_stop, 'discontinue',
            'INSERT INTO discontinuation_orders(key,through,window_start,window_end,reason,operator,epoch)'
            ' VALUES (?,?,?,?,?,?,?)',
            lambda p, epoch: (p['key'], p['through'], p['start'], p['end'], p['reason'],
                              p['operator'], epoch))

    def register_signoff(self, payload):
        """登记放行签核：只覆盖写明的当前修订。"""
        return self._record_fact(
            payload, parse_signoff, 'signoff',
            'INSERT INTO release_signoffs(key,revision,signed_by,window_start,window_end,reason,operator,epoch)'
            ' VALUES (?,?,?,?,?,?,?,?)',
            lambda p, epoch: (p['key'], p['revision'], p['by'], p['start'], p['end'],
                               p['reason'], p['operator'], epoch))

    def fact_summary(self):
        with self.database.transaction() as db:
            counts = {
                'recalls': db.execute('SELECT count(*) FROM recall_orders').fetchone()[0],
                'discontinuations': db.execute('SELECT count(*) FROM discontinuation_orders').fetchone()[0],
                'signoffs': db.execute('SELECT count(*) FROM release_signoffs').fetchone()[0],
                'freezes': db.execute('SELECT count(*) FROM exclusion WHERE withheld=1').fetchone()[0],
            }
        return counts

    def history(self, after=0):
        with self.database.transaction() as db:
            entries = db.execute('SELECT * FROM switchboard WHERE sequence>? ORDER BY sequence LIMIT 100',(after,)).fetchall()
        return [dict(epoch=seq,version=ver,operation=op,operator=owner) for seq,ver,op,owner in entries]

    def release_info(self, version):
        with self.database.transaction() as db:
            records, revisions, _, _, parent, seal = materialize(db,version)
        return dict(version=version,parent=parent,digest=seal,records=len(records),tombstones=len(revisions)-len(records))
