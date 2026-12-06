"""Lossless content dictionary for preference records and native executions.

This changes representation, not retention or the information given to a model.
Text and JSON spelling round-trip exactly. Immutable contents precede references,
so a rolled-back business transaction can leave an orphan, never a dangling ID.
"""
from cortex import paths
import hashlib
from collections import OrderedDict
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zlib

PREFIX = '@preference-content-v1:'
MAGIC = b'\xffPC1'
TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"', re.S)
MESSAGE = re.compile(r'(T[A-Z0-9]+):([CG][A-Z0-9]+):(\d+\.\d+)\Z')
SOURCE_TOKEN = re.compile(r'"(T[A-Z0-9]+:[CG][A-Z0-9]+:\d+\.\d+)"')
VERSION = '2026-11-04-lossless-segments-v2'
TEXT_BLOCK = 32768


def integers(values):
    """Unsigned varints: small dictionary IDs cost 1–3 bytes, not UUID strings."""
    out = bytearray()
    for value in values:
        while value >= 128:
            out.append((value & 127) | 128); value >>= 7
        out.append(value)
    return bytes(out)


def numbers(raw):
    value = shift = 0
    for byte in raw:
        value |= (byte & 127) << shift
        if byte & 128:
            shift += 7
        else:
            yield value
            value = shift = 0
    if shift:
        raise ValueError('incomplete content reference')


def pack_segment(rows):
    """Internal node representation; retains every ID, including non-root nodes."""
    out = bytearray()
    for ident, kind, compressed, data in rows:
        raw = zlib.decompress(data) if compressed else data
        out.extend(integers((ident, ord(kind), len(raw))))
        out.extend(raw)
    return bytes(out)


def unpack_segment(raw):
    offset = 0; entries = {}
    def number():
        nonlocal offset
        value = shift = 0
        while offset < len(raw):
            byte = raw[offset]; offset += 1
            value |= (byte & 127) << shift
            if not byte & 128: return value
            shift += 7
        raise ValueError('incomplete legacy segment')
    while offset < len(raw):
        ident, kind, length = number(), number(), number()
        if offset + length > len(raw): raise ValueError('short legacy segment')
        entries[ident] = (chr(kind), 0, raw[offset:offset+length]); offset += length
    return entries


class Content:
    def __init__(self, root, *, readonly=False):
        path = Path(root) / 'content.sqlite3'
        self._maintenance = None
        if not readonly:
            self._maintenance = (Path(root) / 'storage-maintenance.lock').open('a+b')
            fcntl.flock(self._maintenance, fcntl.LOCK_SH)
        self.db = sqlite3.connect(path.resolve().as_uri() + ('?mode=ro' if readonly else '?mode=rwc'),
                                  uri=True, timeout=30)
        if not readonly:
            os.chmod(path, 0o600)
            self.db.execute('pragma journal_mode=WAL')
            self.db.executescript('''
            create table if not exists content(
              id integer primary key, digest blob not null unique,
              kind text not null, compressed integer not null, data blob not null);
            create table if not exists slack_messages(
              id integer primary key,
              team integer not null, channel integer not null, ts integer not null,
              unique(team,channel,ts));
            create table if not exists executions(
              id integer primary key, created real not null, state text not null,
              native_directory text not null, rollout text, error text);
            create table if not exists execution_packets(
              id integer primary key, execution integer not null, direction text not null,
              at real not null, content integer not null);
            create table if not exists execution_files(
              execution integer not null, name text not null, format text not null,
              content integer not null, primary key(execution,name));
            create table if not exists storage_incident_outbox(
              execution integer primary key, source text not null, observed real not null,
              state text not null, error text);
            create table if not exists content_segments(
              last integer primary key, first integer not null, count integer not null, data blob not null);
            create table if not exists storage_meta(key text primary key,value integer not null);
            ''')
            columns = {r[1] for r in self.db.execute('pragma table_info(executions)')}
            for name, kind in (('owner_pid', 'integer'), ('owner_birth', 'text'), ('source', 'text')):
                if name not in columns:
                    self.db.execute(f'alter table executions add column {name} {kind}')
            self.db.commit()
        self.readonly = readonly
        self._segments = bool(self.db.execute("select 1 from sqlite_master where name='content_segments'").fetchone())
        self._segment_cache = OrderedDict()
        self._floor = 0
        if self._segments:
            row = self.db.execute("select value from storage_meta where key='id_floor'").fetchone()
            self._floor = row[0] if row else 0

    def close(self):
        self.db.close()
        if self._maintenance: self._maintenance.close()

    def _find(self, digest):
        row = self.db.execute('select id from content where digest=?', (digest,)).fetchone()
        return row[0] if row else None

    def _insert(self, digest, kind, raw):
        compressed = zlib.compress(raw, 6)
        use = len(compressed) < len(raw)
        self.db.execute('''insert or ignore into content(id,digest,kind,compressed,data)
                        values(max(coalesce((select max(id) from content),0),
                        coalesce((select value from storage_meta where key='id_floor'),0))+1,?,?,?,?)''',
                        (digest, kind, int(use), compressed if use else raw))
        return self._find(digest)

    def put(self, text):
        raw = text.encode('utf-8', 'surrogatepass')
        digest = hashlib.sha256(b't' + raw).digest()
        found = self._find(digest)
        if found is not None:
            if self.get(found) != text:
                raise ValueError('content digest collision')
            return found
        match = MESSAGE.fullmatch(text)
        if match:
            parts = [self.put(part) for part in match.groups()]
            ident = self._insert(digest, 'm', integers(parts))
            self.db.execute('insert or ignore into slack_messages values(?,?,?,?)', (ident, *parts))
            return ident
        # Only decode complete JSON, never guess that arbitrary prose is JSON.
        value = None
        if text[:1] in ('{', '[', '"'):
            try: value = json.loads(text)
            except (ValueError, RecursionError): pass
        if isinstance(value, str):
            for ascii_mode in (False, True):
                if json.dumps(value, ensure_ascii=ascii_mode) == text:
                    return self._insert(digest, 'e' if ascii_mode else 'u', integers([self.put(value)]))
        if isinstance(value, (list, dict)):
            # Coordinates retain their stable identity, not a row for every key,
            # punctuation fragment, escaped spelling and ordinary JSON string.
            for source in SOURCE_TOKEN.finditer(text):
                self.put(source.group(1))
            refs = []; offset = 0
            for token in TOKEN.finditer(text):
                if len(token.group()) < 1024:
                    continue
                if token.start() > offset:
                    refs.append(self._text(text[offset:token.start()]))
                refs.append(self.put(token.group()))
                offset = token.end()
            if refs:
                if offset < len(text): refs.append(self._text(text[offset:]))
                return self._insert(digest, 'j', integers(refs))
        return self._text(text, digest=digest)

    def _text(self, text, *, digest=None):
        raw = text.encode('utf-8', 'surrogatepass')
        digest = digest or hashlib.sha256(b't' + raw).digest()
        found = self._find(digest)
        if found is not None: return found
        if len(text) > TEXT_BLOCK:
            refs = [self._text(text[i:i+TEXT_BLOCK]) for i in range(0, len(text), TEXT_BLOCK)]
            return self._insert(digest, 'j', integers(refs))
        return self._insert(digest, 'r', raw)

    def put_bytes(self, raw):
        digest = hashlib.sha256(b'b' + raw).digest()
        found = self._find(digest)
        if found is not None:
            if self.get(found) != raw: raise ValueError('content digest collision')
            return found
        return self._insert(digest, 'b', raw)

    def _legacy(self, ident):
        for last, entries in list(self._segment_cache.items()):
            if ident in entries:
                self._segment_cache.move_to_end(last)
                return entries[ident]
        row = self.db.execute('select last,first,data from content_segments where last>=? order by last limit 1', (ident,)).fetchone()
        if row is None or ident < row[1]: return None
        entries = unpack_segment(zlib.decompress(row[2]))
        self._segment_cache[row[0]] = entries
        while len(self._segment_cache) > 16: self._segment_cache.popitem(last=False)
        return entries.get(ident)

    def get(self, ident):
        row = None if ident <= self._floor else self.db.execute('select kind,compressed,data from content where id=?', (ident,)).fetchone()
        if row is None and self._segments: row = self._legacy(ident)
        if row is None: raise ValueError('missing content reference: ' + str(ident))
        kind, compressed, raw = row
        if compressed: raw = zlib.decompress(raw)
        if kind == 'r': return raw.decode('utf-8', 'surrogatepass')
        if kind == 'b': return raw
        refs = list(numbers(raw))
        if kind in ('e', 'u'): return json.dumps(self.get(refs[0]), ensure_ascii=kind == 'e')
        if kind == 'm': return ':'.join(self.get(ref) for ref in refs)
        if kind == 'j': return ''.join(self.get(ref) for ref in refs)
        raise ValueError('invalid content kind')

    def encode(self, raw):
        if raw is None or isinstance(raw, bytes) and raw.startswith(MAGIC): return raw
        ident = self.put(raw)
        # The content commit must precede the referencing business commit.
        self.db.commit()
        return MAGIC + integers([ident])

    def decode(self, raw):
        if isinstance(raw, bytes) and raw.startswith(MAGIC):
            refs = list(numbers(raw[len(MAGIC):]))
            if len(refs) != 1: raise ValueError('invalid root reference')
            return self.get(refs[0])
        # Read the transitional representation written by the first migration.
        if isinstance(raw, str) and raw.startswith(PREFIX) and raw[len(PREFIX):].isdigit():
            return self.get(int(raw[len(PREFIX):]))
        return raw

    def archive_sqlite(self, path):
        """All schema and table values, including BLOBs and rowids, not selected fields."""
        db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
        try:
            db.execute('begin')
            schema = db.execute('select type,name,tbl_name,sql from sqlite_master order by rowid').fetchall()
            tables = []
            for kind, name, _, sql in schema:
                if kind != 'table': continue
                quote = '"' + name.replace('"', '""') + '"'
                columns = db.execute('pragma table_xinfo(' + quote + ')').fetchall()
                # An explicit rowid preserves tables whose key is not INTEGER PRIMARY KEY.
                try:
                    cursor = db.execute('select rowid,* from ' + quote)
                    has_rowid = True
                except sqlite3.OperationalError:
                    cursor = db.execute('select * from ' + quote); has_rowid = False
                rows = []
                for row in cursor:
                    cells = [('blob-ref', self.put_bytes(cell)) if isinstance(cell, bytes) else
                             ('text-ref', self.put(cell)) if isinstance(cell, str) else ('value', cell) for cell in row]
                    rows.append(self.put(json.dumps(cells, ensure_ascii=False, separators=(',', ':'))))
                tables.append({'name': name, 'columns': columns, 'rowid': has_rowid, 'rows': rows})
            data = {'storage_format': 'sqlite-tables-v2', 'schema': schema, 'tables': tables,
                    'pragmas': {key: db.execute('pragma ' + key).fetchone()[0]
                                for key in ('user_version', 'application_id', 'encoding')}}
            ident = self.put(json.dumps(data, ensure_ascii=False, separators=(',', ':')))
            self.db.commit()
            self.verify_sqlite(ident, db)
            return ident
        finally:
            db.close()

    def verify_sqlite(self, ident, db):
        data = json.loads(self.get(ident))
        actual = [list(row) for row in db.execute('select type,name,tbl_name,sql from sqlite_master order by rowid')]
        if sorted(data['schema']) != sorted(actual): raise ValueError('native schema readback mismatch')
        for key, value in data['pragmas'].items():
            if db.execute('pragma ' + key).fetchone()[0] != value:
                raise ValueError('native pragma readback mismatch: ' + key)
        for table in data['tables']:
            quoted = '"' + table['name'].replace('"', '""') + '"'
            actual = iter(db.execute(('select rowid,* from ' if table['rowid'] else 'select * from ') + quoted))
            for ref in table['rows']:
                expected = tuple(self._cell(kind, value) for kind, value in json.loads(self.get(ref)))
                if next(actual, None) != expected: raise ValueError('native row readback mismatch')
            if next(actual, None) is not None: raise ValueError('native row count mismatch')

    def restore_sqlite(self, ident, destination):
        """Rebuild the logical database for the installed Codex reader or inspection."""
        data = json.loads(self.get(ident))
        db = sqlite3.connect(destination)
        try:
            if db.execute('select 1 from sqlite_master').fetchone():
                raise ValueError('restore destination is not empty')
            db.execute("pragma encoding='" + data['pragmas']['encoding'].replace("'", "''") + "'")
            for kind, name, _, sql in data['schema']:
                if kind == 'table' and sql and not name.startswith('sqlite_'):
                    db.execute(sql)
            # SQLite retains sqlite_sequence after an AUTOINCREMENT table was
            # dropped/migrated away. Its current schema need not create it again.
            if any(table['name'] == 'sqlite_sequence' for table in data['tables']) and not db.execute(
                    "select 1 from sqlite_master where name='sqlite_sequence'").fetchone():
                bootstrap = '_preference_sequence_restore'
                names = {table['name'] for table in data['tables']}
                while bootstrap in names: bootstrap += '_'
                db.execute('create table "' + bootstrap + '"(id integer primary key autoincrement)')
                db.execute('drop table "' + bootstrap + '"')
            for table in data['tables']:
                quoted = '"' + table['name'].replace('"', '""') + '"'
                columns = [item for item in table['columns'] if item[-1] == 0]
                names = (['rowid'] if table['rowid'] else []) + [item[1] for item in columns]
                select = ([0] if table['rowid'] else []) + [item[0] + int(table['rowid']) for item in columns]
                db.execute('delete from ' + quoted)
                for ref in table['rows']:
                    all_cells = [self._cell(kind, value) for kind, value in json.loads(self.get(ref))]
                    values = [all_cells[index] for index in select]
                    db.execute('insert into ' + quoted + '(' + ','.join('"'+name.replace('"','""')+'"' for name in names)
                               + ') values(' + ','.join('?' for _ in values) + ')', values)
            for kind, _, _, sql in data['schema']:
                if kind != 'table' and sql: db.execute(sql)
            for key in ('user_version', 'application_id'):
                db.execute('pragma ' + key + '=' + str(data['pragmas'][key]))
            db.commit()
        finally:
            db.close()

    def _cell(self, kind, value):
        if kind == 'blob': return bytes.fromhex(value)
        if kind in ('blob-ref', 'text-ref'): return self.get(value)
        return value

    def restore_file(self, execution, name, destination):
        row = self.db.execute('select format,content from execution_files where execution=? and name=?', (execution,name)).fetchone()
        if row is None: raise ValueError('missing execution file')
        fmt, ref = row
        if fmt in ('sqlite-tables-v1', 'sqlite-tables-v2'):
            self.restore_sqlite(ref, destination)
        elif fmt == 'utf8-lines-v1':
            with Path(destination).open('xb') as stream:
                for line in json.loads(self.get(ref)):
                    stream.write(self.get(line).encode('utf-8', 'surrogatepass'))
        elif fmt == 'bytes-chunks-v1':
            with Path(destination).open('xb') as stream:
                for chunk in json.loads(self.get(ref)): stream.write(self.get(chunk))
        else: raise ValueError('unknown execution file format: ' + fmt)

    def archive_lines(self, stream):
        refs = []
        for line in stream:
            text = line.decode('utf-8', 'surrogatepass') if isinstance(line, bytes) else line
            ref = self.put(text)
            if self.get(ref) != text: raise ValueError('rollout readback mismatch')
            refs.append(ref)
        root = self.put(json.dumps(refs, separators=(',', ':')))
        self.db.commit()
        return root


class Database(sqlite3.Connection):
    """Compatibility reader: SQL columns return the same original text values."""
    def close(self):
        super().close()
        if getattr(self, 'content', None): self.content.close()


def connect(path, *, readonly=False, root=None):
    path = Path(path).resolve()
    db = sqlite3.connect(path.as_uri() + ('?mode=ro' if readonly else '?mode=rwc'),
                         uri=True, timeout=30, factory=Database)
    content_path = Path(root or path.parent)
    if readonly and not (content_path / 'content.sqlite3').exists():
        db.content = None
        db.create_function('storage_json', 1, lambda x: x)
        db.row_factory = sqlite3.Row
        return db
    db.content = Content(content_path, readonly=readonly)
    db.create_function('storage_json', 1, db.content.decode)
    if not readonly: db.create_function('storage_pack', 1, db.content.encode)
    def factory(cursor, row):
        return sqlite3.Row(cursor, tuple(db.content.decode(value) for value in row))
    db.row_factory = factory
    return db


def install(db, fields):
    """Pack only enumerated fields; keep other consumers' compatibility projections."""
    for table, columns in fields.items():
        for column in columns:
            name = f'content_{table}_{column}'
            for event in ('insert', 'update'):
                db.execute(f'drop trigger if exists {name}_{event}')
                operation = 'update of ' + column if event == 'update' else event
                db.execute(f'''create trigger {name}_{event} after {operation} on {table}
                  when new.{column} is not null and
                    (typeof(new.{column}) != 'blob' or substr(new.{column},1,{len(MAGIC)}) != x'{MAGIC.hex()}')
                  begin update {table} set {column}=storage_pack(new.{column}) where rowid=new.rowid; end''')
    db.commit()


class Execution:
    """Keep scratch files on any failure until full ingestion and readback succeed."""
    def __init__(self, root, directory, *, source=None):
        self.directory = Path(directory)
        self.source = source
        self.rollout = None
        self._lock = self._acquire(self.directory)
        try: self.content = Content(root)
        except BaseException:
            self._lock.close(); raise
        cur = self.content.db.execute('insert into executions(created,state,native_directory,owner_pid,owner_birth,source) values(?,?,?,?,?,?)',
                                      (time.time(), 'running', str(directory), os.getpid(), process_birth(os.getpid()), source))
        self.id = cur.lastrowid
        self.content.db.commit()
        self.report_failures()

    @staticmethod
    def _acquire(directory):
        handle = (directory / '.archive.lock').open('a+b')
        try: fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            handle.close(); raise
        return handle

    def report_failures(self):
        """Durable, idempotent intake; the common publisher owns Slack delivery."""
        pending = self.content.db.execute("select execution,source,observed,error from storage_incident_outbox where state='pending' order by execution limit 20").fetchall()
        for execution, source, observed, saved_error in pending:
            try:
                row = self.content.db.execute('select native_directory,error from executions where id=?',(execution,)).fetchone()
                database = self.content.db.execute('pragma database_list').fetchone()[2]
                event = {'service':'preference-storage','collector':'reported','check_kind':'archive',
                         'failure_code':'storage_archive_failed','observation':f'archive:{database}:{execution}',
                         'observed_at':observed,'evidence_path':database,
                         'snapshot':{'execution':execution,'source':source,'directory':row[0],
                                     'error':row[1] or saved_error,'stage':'archive/restore-readback','version':VERSION}}
                result = subprocess.run([
                    str((paths.resolve_infractl() or paths.executable("infractl"))),'report','--file','-'],
                    input=json.dumps(event,ensure_ascii=False),capture_output=True,text=True,check=True,timeout=15)
                if json.loads(result.stdout).get('ok') is not True:
                    raise ValueError('incident intake unconfirmed')
            except Exception as exc:
                self.content.db.execute('update storage_incident_outbox set error=coalesce(error,?) where execution=?',
                                        (type(exc).__name__, execution))
            else:
                self.content.db.execute("update storage_incident_outbox set state='journalled',error=null where execution=?", (execution,))
            self.content.db.commit()

    def audit(self, direction, packet):
        ref = self.content.put(json.dumps(packet, ensure_ascii=False, separators=(',', ':')))
        self.content.db.execute('insert into execution_packets(execution,direction,at,content) values(?,?,?,?)',
                                (self.id, direction, time.time(), ref))
        thread = (packet.get('result') or {}).get('thread') if isinstance(packet.get('result'), dict) else None
        if isinstance(thread, dict) and thread.get('path'):
            self.rollout = thread['path']
            self.content.db.execute('update executions set rollout=? where id=?', (self.rollout,self.id))
        # Retain crash durability for every protocol packet. Batching uncommitted
        # deltas would lose the last batch on SIGKILL; node granularity, not
        # dropping that durability, removes the dominant write amplification.
        self.content.db.commit()

    def suspend(self, error):
        """A failed process close must retain both packets and recoverable files."""
        self.content.db.execute("update executions set state='archive_failed',owner_pid=null,owner_birth=null,rollout=?,error=? where id=?",
                                (self.rollout,repr(error),self.id))
        self.content.db.execute('insert or ignore into storage_incident_outbox values(?,?,?,?,?)',
                                (self.id,self.source or str(self.directory),time.time(),'pending',repr(error)))
        self.content.db.commit()
        try:self.report_failures()
        finally:self.content.close();self._lock.close()

    def finish(self):
        stage = 'enumerate'
        try:
            from cortex_harness.storage_autonomy import is_ephemeral_codex_cache_relpath
            self.content.db.commit()
            files = []
            for path in self.directory.rglob('*'):
                if not path.is_file() or path.is_symlink() or path.name == '.archive.lock':
                    continue
                if path == Path(self.rollout or '') or path.name.endswith(('-wal', '-shm')):
                    continue
                rel_name = str(path.relative_to(self.directory))
                if is_ephemeral_codex_cache_relpath(rel_name):
                    continue
                files.append((rel_name, path))
            if self.rollout and Path(self.rollout).is_file():
                files.append(('rollout', Path(self.rollout)))
            for name, path in files:
                stage = 'archive:' + name
                if path.suffix in ('.sqlite', '.sqlite3'):
                    ref = self.content.archive_sqlite(path); fmt = 'sqlite-tables-v2'
                    # Verify the actual native-reader recovery path, not only
                    # decoding the archive next to its producer.
                    with tempfile.TemporaryDirectory(prefix='archive-readback-', dir=self.directory.parent) as work:
                        target = Path(work) / 'restored.sqlite'
                        stage = 'restore-readback:' + name
                        self.content.restore_sqlite(ref, target)
                        with sqlite3.connect(target.resolve().as_uri()+'?mode=ro',uri=True) as restored:
                            self.content.verify_sqlite(ref, restored)
                else:
                    try:
                        with path.open('rb') as stream: ref = self.content.archive_lines(stream)
                        fmt = 'utf8-lines-v1'
                    except UnicodeError:
                        self.content.db.rollback()
                        refs=[]
                        with path.open('rb') as stream:
                            while chunk := stream.read(65536):
                                item=self.content.put_bytes(chunk)
                                if self.content.get(item)!=chunk:raise ValueError('binary file readback mismatch')
                                refs.append(item)
                        ref=self.content.put(json.dumps(refs,separators=(',',':')));fmt='bytes-chunks-v1'
                self.content.db.execute('insert or replace into execution_files values(?,?,?,?)',
                                        (self.id, name, fmt, ref))
                self.content.db.commit()
            self.content.db.execute('update executions set state=?,rollout=?,error=null where id=?',
                                    ('archived_pending_cleanup', str(self.rollout) if self.rollout else None, self.id))
            self.content.db.commit()
            # Content has been decoded and compared with each original before removal.
            stage = 'cleanup'
            self._cleanup()
        except BaseException as exc:
            detail = stage + ': ' + repr(exc)
            if isinstance(exc, sqlite3.Error):
                detail += f' [sqlite_errorcode={getattr(exc,"sqlite_errorcode",None)}, sqlite_errorname={getattr(exc,"sqlite_errorname",None)}]'
            self.content.db.execute("update executions set state=case when state='archived_pending_cleanup' then state else 'archive_failed' end,owner_pid=null,owner_birth=null,error=? where id=?",
                                    (detail, self.id))
            self.content.db.commit()
            self.content.db.execute('insert or ignore into storage_incident_outbox values(?,?,?,?,?)',
                                    (self.id, self.source or str(self.directory), time.time(), 'pending', detail))
            self.content.db.commit()
            self.report_failures()
            raise
        finally:
            self.content.close()
            self._lock.close()

    def _cleanup(self):
        if self.directory.exists(): shutil.rmtree(self.directory)
        if self.rollout and not Path(self.rollout).is_relative_to(self.directory): Path(self.rollout).unlink(missing_ok=True)
        self.content.db.execute("update executions set state='archived',error=null where id=?",(self.id,))
        self.content.db.commit()


def process_birth(pid):
    try: return Path(f'/proc/{pid}/stat').read_text().split(') ',1)[1].split()[19]
    except (OSError,IndexError): return None


def directory_in_use(directory):
    """Old executions lack leases; inspect the actual native argv and open files."""
    prefix = str(directory.resolve())
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid(): continue
        try:
            if prefix.encode() in (proc/'cmdline').read_bytes(): return True
            for fd in (proc/'fd').iterdir():
                try: target = os.readlink(fd)
                except OSError: continue
                if target.startswith(prefix+'/'): return True
        except (OSError,PermissionError): continue
    return False


def recover_executions(root, *, limit=6):
    """Retry preserved work at consumer boundaries; never kill an active owner."""
    content = Content(root)
    try:
        reporter = object.__new__(Execution);reporter.content=content
        reporter.report_failures()
        rows = content.db.execute("select id,native_directory,rollout,source,owner_pid,owner_birth,state from executions where state!='archived' order by id").fetchall()
    finally: content.close()
    results = []
    for ident, directory, rollout, source, pid, birth, state in rows:
        directory = Path(directory)
        if not directory.is_dir() and state!='archived_pending_cleanup': continue
        if pid and birth and process_birth(pid) == birth: continue
        if directory_in_use(directory): continue
        try: handle = Execution._acquire(directory) if directory.is_dir() else None
        except BlockingIOError: continue
        execution = object.__new__(Execution)
        execution.directory, execution.source, execution.rollout = directory, source, rollout
        execution.id, execution._lock = ident, handle
        execution.content = Content(root)
        if state=='archived_pending_cleanup':
            try:
                # All files were committed and compared before this marker.
                # Do not re-ingest a half-unlinked SQLite/WAL pair.
                execution._cleanup();results.append({'execution':ident,'state':'archived'})
            finally:
                execution.content.close()
                if handle:handle.close()
            continue
        # Recover pre-v2 thread/start receipts, including rollouts outside scratch.
        if not rollout:
            for (ref,) in execution.content.db.execute('select content from execution_packets where execution=? order by id', (ident,)):
                packet = json.loads(execution.content.get(ref))
                thread = (packet.get('result') or {}).get('thread') if isinstance(packet.get('result'), dict) else None
                if isinstance(thread, dict) and thread.get('path'):
                    execution.rollout = thread['path']; break
        if not execution.rollout:
            created = execution.content.db.execute('select created from executions where id=?',(ident,)).fetchone()[0]
            candidates = set()
            for path in directory.glob('state_*.sqlite'):
                with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as native:
                    if native.execute("select 1 from sqlite_master where name='threads'").fetchone():
                        candidates.update(row[0] for row in native.execute(
                            'select rollout_path from threads where created_at>=?',(int(created),)) if row[0])
            if len(candidates) == 1: execution.rollout=candidates.pop()
        try:
            execution.finish(); results.append({'execution': ident, 'state': 'archived'})
        except Exception as exc:
            results.append({'execution': ident, 'state': 'archive_failed', 'error': repr(exc)})
        if len(results) >= limit: break
    return results


def execution_home(directory, source, *, assets=None, shared_root=None):
    """Share provider material, never another invocation's sessions/SQLite."""
    from cortex_harness.storage_autonomy import link_ephemeral_codex_home

    home = link_ephemeral_codex_home(
        Path(directory) / 'provider-home',
        Path(source),
        shared_root=shared_root,
    )
    if assets is not None:
        # Reuse this reviewer's existing catalog, not the owner's possibly
        # different skill catalog. Native startup otherwise reinstalls and
        # archives the same bundled skills/images in every invocation.
        shared = Path(assets);shared.mkdir(mode=0o700,exist_ok=True)
        (shared/'skills').mkdir(mode=0o700,exist_ok=True)
        if not (home/'skills').exists() and not (home/'skills').is_symlink():
            (home/'skills').symlink_to((shared/'skills').resolve())
        if (shared/'installation_id').is_file() and not (home/'installation_id').exists() and not (home/'installation_id').is_symlink():
            (home/'installation_id').symlink_to((shared/'installation_id').resolve())
    return home
