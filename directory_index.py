"""Local immutable directory snapshots; requests never touch media filesystems.

OS SMB calls cannot safely be killed. Timed-out workers remain occupied until
the OS returns, bounding abandoned work to the configured daemon worker count.
"""
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid

from plugin_catalog import PluginCatalog, observation as catalog_observation
from collections import deque
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path, PurePosixPath


FILE_TYPE_KINDS = {
    'all': (),
    'videos': ('folder', 'video'),
    'pictures': ('folder', 'image'),
    'documents': ('folder', 'pdf', 'comic', 'text'),
}

METADATA_SORTS = {
    'title': "nullif(json_extract(v.metadata,'$.title'),'')",
    'performer': "(SELECT min(p.value COLLATE NATURAL_NAME) FROM json_each(v.metadata,'$.performers') p)",
    'studio': "nullif(json_extract(v.metadata,'$.studio'),'')",
}
SEARCH_FIELDS = {'all', 'filename', 'tag', *METADATA_SORTS}


def root_id(root: Path) -> str:
    return 'root_' + hashlib.sha256(os.path.normcase(os.path.abspath(root)).encode('utf-8')).hexdigest()[:16]


def is_reserved_path(path):
    return '.lanstream-trash' in str(path).replace('\\', '/').casefold().split('/')


def _path_key(root, relative):
    return os.path.normcase(os.path.abspath(os.path.join(root, *relative.split('/'))))


FINGERPRINT_FIELDS = ('size', 'mtime', 'mtime_ns', 'ctime_ns', 'ino', 'dev')


def file_fingerprint(metadata):
    return {field: getattr(metadata, 'st_' + field) for field in FINGERPRINT_FIELDS}


def tag_revision(fingerprint):
    return hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode('ascii')).hexdigest()


def _relative(value):
    value = str(value)
    if '\\' in value or ':' in value or '\x00' in value or value.startswith('/') or '..' in value.split('/'):
        raise ValueError('Invalid relative path')
    for part in value.split('/'):
        if part in ('', '.'):
            continue
        if part.endswith(('.', ' ')) or re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?', part, re.IGNORECASE):
            raise ValueError('Invalid relative path')
    normalized = str(PurePosixPath(value)) if value else ''
    return '' if normalized == '.' else normalized


@lru_cache(maxsize=2048)
def _natural(value):
    return tuple((1, int(part)) if part.isascii() and part.isdigit() else (0, part) for part in re.split(r'(\d+)', value.casefold()))


def _compare_names(a, b):
    left, right = _natural(a), _natural(b)
    return (left > right) - (left < right)


class DirectoryIndex:
    def __init__(self, db_path, kind_for_suffix, ttl=300, workers=2, max_pending=32, scan_timeout=30, profiles=None):
        self.kind_for_suffix = kind_for_suffix
        self.ttl, self.scan_timeout = ttl, scan_timeout
        self.profiles = profiles
        self._automatic_libraries = {}
        self._next_library_refresh = 0
        self._crawl_after = ('', '')
        self.max_pending = max(1, max_pending)
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        self._db_path = Path(db_path).absolute()
        self._db = sqlite3.connect(str(self._db_path), check_same_thread=False, timeout=5)
        try:
            self._configure_queries(self._db)
            self._db.execute('PRAGMA journal_mode=WAL')
            schema = self._db.execute('PRAGMA user_version').fetchone()[0]
            if schema not in (0, 1):
                raise ValueError('Unsupported directory index schema')
            self._db.executescript('''
                CREATE TABLE IF NOT EXISTS folders(root TEXT, directory TEXT, version TEXT,
                    updated REAL, PRIMARY KEY(root,directory));
                CREATE TABLE IF NOT EXISTS entries(root TEXT, directory TEXT, version TEXT,
                    name TEXT, rel TEXT, kind TEXT, size INTEGER, mtime REAL, folded TEXT, identity TEXT, stamp TEXT,
                    PRIMARY KEY(root,directory,version,name));
                CREATE TABLE IF NOT EXISTS favorites(profile TEXT, root TEXT, rel TEXT,
                    kind TEXT, name TEXT, PRIMARY KEY(profile,root,rel));
                CREATE INDEX IF NOT EXISTS entries_name_order ON entries
                    (root,directory,version,(kind='folder') DESC,name COLLATE NATURAL_NAME);
                CREATE INDEX IF NOT EXISTS entries_thumbnail_order ON entries(root,rel COLLATE BINARY);
                CREATE TABLE IF NOT EXISTS crawls(profile TEXT,root TEXT,path TEXT,relative TEXT,
                    excluded TEXT,paused INTEGER,PRIMARY KEY(profile,root));
                CREATE TABLE IF NOT EXISTS crawl_frontier(profile TEXT,root TEXT,directory TEXT,
                    state TEXT,PRIMARY KEY(profile,root,directory));
                CREATE INDEX IF NOT EXISTS crawl_frontier_directory ON crawl_frontier(root,directory);
                CREATE TABLE IF NOT EXISTS index_roots(root TEXT PRIMARY KEY,path TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS hidden_files(path TEXT PRIMARY KEY,fingerprint TEXT,
                    pending INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS hidden_aliases(root TEXT,rel TEXT,path TEXT,
                    PRIMARY KEY(root,rel));
                CREATE TABLE IF NOT EXISTS media_metadata(root TEXT,rel TEXT,size INTEGER,mtime REAL,
                    fingerprint TEXT,duration REAL,status TEXT,attempted REAL,error TEXT,
                    PRIMARY KEY(root,rel));
                CREATE INDEX IF NOT EXISTS entries_path_lookup ON entries(root,casefold(rel));
                CREATE INDEX IF NOT EXISTS favorites_path_lookup ON favorites(root,casefold(rel));
                CREATE INDEX IF NOT EXISTS metadata_path_lookup ON media_metadata(root,casefold(rel));
                CREATE INDEX IF NOT EXISTS folders_path_lookup ON folders(root,casefold(directory));
                CREATE TABLE IF NOT EXISTS folder_aliases(root TEXT, alias TEXT, directory TEXT NOT NULL,
                    PRIMARY KEY(root,alias));
                CREATE INDEX IF NOT EXISTS folder_alias_target ON folder_aliases(root,directory);
                CREATE TABLE IF NOT EXISTS tags(key TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS file_tags(
                    path TEXT NOT NULL, directory TEXT NOT NULL, revision TEXT NOT NULL,
                    size INTEGER NOT NULL, mtime REAL NOT NULL, observed INTEGER NOT NULL,
                    visible INTEGER NOT NULL, tag TEXT NOT NULL, PRIMARY KEY(path,revision,tag));
                CREATE INDEX IF NOT EXISTS file_tags_directory ON file_tags(directory,path);
                CREATE TABLE IF NOT EXISTS video_details(
                    path TEXT NOT NULL, directory TEXT NOT NULL, revision TEXT NOT NULL,
                    size INTEGER NOT NULL, mtime REAL NOT NULL, observed INTEGER NOT NULL,
                    visible INTEGER NOT NULL, metadata TEXT NOT NULL, PRIMARY KEY(path,revision));
                CREATE INDEX IF NOT EXISTS video_details_directory ON video_details(directory,path);
                UPDATE crawls SET paused=1;
                UPDATE crawl_frontier SET state='pending' WHERE state='scanning';
                PRAGMA user_version=1;
            ''')
            hidden_columns = {row['name'] for row in self._db.execute('PRAGMA table_info(hidden_files)')}
            with self._db:
                entry_columns = {row['name'] for row in self._db.execute('PRAGMA table_info(entries)')}
                for column in ('identity', 'stamp'):
                    if column not in entry_columns:
                        self._db.execute(f'ALTER TABLE entries ADD COLUMN {column} TEXT')
                if 'fingerprint' not in hidden_columns:
                    self._db.execute('ALTER TABLE hidden_files ADD COLUMN fingerprint TEXT')
                if 'pending' not in hidden_columns:
                    self._db.execute('ALTER TABLE hidden_files ADD COLUMN pending INTEGER NOT NULL DEFAULT 0')
            self._known_roots = dict(self._db.execute('SELECT root,path FROM index_roots'))
            self.plugin_catalog = PluginCatalog(self._db)
        except Exception:
            self._db.close()
            raise
        self._pending = deque()
        self._jobs = {}
        self._hosts = set()
        self._errors = {}
        self._closed = False
        self._counts = dict(scans_started=0, scans_completed=0, scans_failed=0, cache_hits=0, rejected=0)
        self._threads = [threading.Thread(target=self._worker, daemon=True, name=f'directory-index-{i}') for i in range(max(1, workers))]
        for thread in self._threads:
            thread.start()
        self._crawl_wake = threading.Event()
        self._crawl_thread = threading.Thread(target=self._crawl_worker, daemon=True, name='directory-crawler')
        self._crawl_thread.start()

    @staticmethod
    def _configure_queries(db):
        db.row_factory = sqlite3.Row
        db.create_function('casefold', 1, lambda value: value.casefold(), deterministic=True)
        db.create_function('reserved_path', 1, is_reserved_path, deterministic=True)
        db.create_function('path_key', 2, _path_key, deterministic=True)
        db.create_collation('NATURAL_NAME', _compare_names)

    def _register_roots(self, roots):
        roots = tuple(Path(root) for root in roots)
        if all(root_id(root) in self._known_roots for root in roots):
            return roots
        with self._lock, self._db:
            for root in roots:
                rid, path = root_id(root), os.path.abspath(root)
                self._db.execute('INSERT OR IGNORE INTO index_roots VALUES(?,?)', (rid, path))
                for row in self._db.execute('SELECT path FROM hidden_files').fetchall():
                    try:
                        alias = Path(row['path']).relative_to(Path(os.path.normcase(path))).as_posix()
                    except ValueError:
                        continue
                    self._db.execute('INSERT OR IGNORE INTO hidden_aliases VALUES(?,?,?)', (rid, alias.casefold(), row['path']))
                self._known_roots[rid] = path
        return roots

    @contextmanager
    def _reader(self, *, timeout=15):
        db = sqlite3.connect(self._db_path.as_uri() + '?mode=ro', uri=True, timeout=5)
        try:
            self._configure_queries(db)
            deadline = time.monotonic() + timeout
            db.set_progress_handler(lambda: self._closed or time.monotonic() > deadline, 10000)
            db.execute('BEGIN')
            yield db
        finally:
            db.close()

    @staticmethod
    def _visible_sql(alias='e'):
        return (f"instr('/'||lower(replace({alias}.rel,char(92),'/'))||'/','/.lanstream-trash/')=0 "
                f'AND {alias}.root NOT IN (SELECT root FROM index_roots WHERE reserved_path(path)) '
                f'AND (NOT EXISTS (SELECT 1 FROM hidden_files) OR NOT EXISTS '
                f'(SELECT 1 FROM hidden_aliases h WHERE h.root={alias}.root AND h.rel=casefold({alias}.rel)))')

    @staticmethod
    def _metadata_join():
        return ' LEFT JOIN media_metadata m ON m.root=e.root AND m.rel=e.rel AND m.size=e.size AND m.mtime=e.mtime '

    @staticmethod
    def _metadata_columns():
        return ",m.duration AS duration,coalesce(m.status,'missing') AS metadata_status "

    @staticmethod
    def _host(root):
        absolute = os.path.abspath(root)
        if absolute.startswith('\\\\'):
            return absolute.lstrip('\\').split('\\', 1)[0].casefold()
        return 'local'

    def _schedule(self, root, relative, *, background=False):
        self._register_roots([root])
        key = (root_id(root), relative)
        if self._closed:
            return
        if is_reserved_path(root) or is_reserved_path(relative):
            self._errors[key] = ('error', 'Reserved directory')
            return
        if key in self._jobs:
            if not background:
                self._jobs[key]['background'] = False
            return
        if len(self._pending) >= self.max_pending:
            displaced = next((job for job in reversed(self._pending) if job['background']), None) if not background else None
            if displaced is None:
                self._counts['rejected'] += 1
                return
            self._pending.remove(displaced)
            self._jobs.pop(displaced['key'])
            with self._db:
                self._db.execute("UPDATE crawl_frontier SET state='pending' WHERE root=? AND directory=? AND state='scanning'", displaced['key'])
        job = dict(key=key, root=Path(root), relative=relative, host=self._host(root), expired=False, finished=False, background=background)
        self._jobs[key] = job
        self._pending.append(job)
        self._condition.notify_all()

    def _worker(self):
        while True:
            with self._condition:
                job = None
                while job is None:
                    if self._closed:
                        return
                    for candidate in sorted(self._pending, key=lambda item: item['background']):
                        if candidate['host'] not in self._hosts:
                            job = candidate
                            self._pending.remove(job)
                            self._hosts.add(job['host'])
                            break
                    if job is None:
                        self._condition.wait()
                self._counts['scans_started'] += 1
            timer = threading.Timer(self.scan_timeout, self._timeout, args=(job,))
            timer.daemon = True
            timer.start()
            try:
                self._scan(job)
            except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
                with self._condition:
                    if not job['expired']:
                        job['finished'] = True
                        self._errors[job['key']] = ('error' if isinstance(exc, (ValueError, sqlite3.Error)) else 'offline', 'Directory unavailable. Try refreshing later.')
                        self._counts['scans_failed'] += 1
            finally:
                timer.cancel()
                with self._condition:
                    self._jobs.pop(job['key'], None)
                    self._hosts.discard(job['host'])
                    if job.get('refresh_after') and not self._closed:
                        self._schedule(job['root'], job['relative'])
                    self._condition.notify_all()
                    self._crawl_wake.set()

    def _timeout(self, job):
        with self._condition:
            if job['key'] in self._jobs and not job['finished']:
                job['expired'] = True
                self._errors[job['key']] = ('error', 'Directory scan timed out. Try refreshing later.')
                self._counts['scans_failed'] += 1

    @staticmethod
    def _safe_target(root, relative):
        # Check every configured-root descendant before enumeration, including junctions.
        base = root.resolve(strict=True)
        target = root
        for part in PurePosixPath(relative).parts:
            target = target / part
            metadata = target.lstat()
            if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Unsafe directory')
        actual = target.resolve(strict=True).relative_to(base)
        # Use the on-disk spelling for case aliases; retain the configured path for other aliases.
        return root / actual if actual == Path(relative) else target

    @staticmethod
    def _cached_directory(db, rid, relative):
        if os.name == 'nt' and relative:
            row = db.execute('SELECT directory FROM folder_aliases WHERE root=? AND alias=?',
                             (rid, relative)).fetchone()
            if row:
                return row[0]
        return relative

    def _cached_file(self, rid, relative):
        parent, _, name = relative.rpartition('/')
        return '/'.join(filter(None, (self._cached_directory(self._db, rid, parent), name)))

    def _drop_subtree(self, rid, relative, scanning):
        prefix = relative + '/'
        if self.plugin_catalog.active:
            self.plugin_catalog.drop_subtree(rid, relative)
        for table in ('entries', 'folders', 'crawl_frontier', 'folder_aliases'):
            # Keep both branches indexed, including for large roots with only one removed folder.
            self._db.execute(f'DELETE FROM {table} WHERE (root=? AND directory=?) '
                             'OR (root=? AND directory>=? AND directory<?)',
                             (rid, relative, rid, prefix, relative + '0'))
        for (root, directory), pending in self._jobs.items():
            if pending is not scanning and root == rid and (directory == relative or directory.startswith(prefix)):
                pending['expired'] = True

    def _windows_branches(self, rid, directory, children):
        # Legacy deep links could create snapshots without ever indexing their parent.
        prefix = directory + '/' if directory else ''
        bounds = ' AND directory<?' if prefix else ''
        params = (rid, prefix, directory + '0') if prefix else (rid, '')
        cached = self._db.execute('SELECT directory FROM folders WHERE root=? AND directory>?' + bounds, params)
        branches = {prefix + path[len(prefix):].partition('/')[0] for path, in cached}
        # A formerly aliased name may now exist independently on a case-sensitive share.
        aliases = self._db.execute('SELECT alias,directory FROM folder_aliases WHERE root=? AND alias>?'
                                   + (' AND alias<?' if prefix else ''), params)
        invalid = []
        for alias, actual in aliases:
            child = prefix + alias[len(prefix):].partition('/')[0]
            if child in children and actual != child and not actual.startswith(child + '/'):
                invalid.append((rid, alias))
        return branches - children, invalid

    def _remember_folder_alias(self, rid, alias, directory):
        self._db.execute('INSERT OR REPLACE INTO folder_aliases VALUES(?,?,?)', (rid, alias, directory))
        # Preserve saved paths from older snapshots; an existing canonical record wins a conflict.
        for table in ('favorites', 'media_metadata'):
            match = 'WHERE root=? AND (rel=? OR (rel>=? AND rel<?))'
            params = (rid, alias, alias + '/', alias + '0')
            self._db.execute(f'UPDATE OR IGNORE {table} SET rel=?||substr(rel,?) ' + match,
                             (directory, len(alias) + 1, *params))
            self._db.execute(f'DELETE FROM {table} ' + match, params)
        if self.plugin_catalog.active:
            self.plugin_catalog.relocate_hidden(rid, alias, directory)

    def _scan(self, job):
        if job['expired'] or self._closed:
            return
        rid, requested = job['key']
        target = self._safe_target(job['root'], requested)
        directory = _relative(target.relative_to(job['root']).as_posix())
        version = uuid.uuid4().hex
        batch, replacements, observed_tags = [], {}, []
        children = set()
        with self._lock:
            hidden = {row['rel']: row for row in self._db.execute(
                'SELECT a.rel,a.path,h.fingerprint,h.pending FROM hidden_aliases a '
                'JOIN hidden_files h ON h.path=a.path WHERE a.root=?', (rid,)).fetchall()
                if row['rel'].rpartition('/')[0] == directory.casefold()}
            physical_directory = _path_key(job['root'], directory)
            annotated_paths = {row['path'] for row in self._db.execute(
                'SELECT path FROM file_tags WHERE directory=? UNION SELECT path FROM video_details WHERE directory=?',
                (physical_directory, physical_directory))}
            restore_keys = {}
            restoring = self.plugin_catalog.restore_paths(rid, directory) if self.plugin_catalog.active else set()
            if self.plugin_catalog.active and requested != directory:
                restoring.update(directory + rel[len(requested):]
                                 for rel in self.plugin_catalog.restore_paths(rid, requested))
        try:
            with os.scandir(target) as entries:
                for entry in entries:
                    if job['expired'] or self._closed:
                        return
                    if is_reserved_path(entry.name) or entry.is_symlink():
                        continue
                    metadata = entry.stat(follow_symlinks=False)
                    if getattr(metadata, 'st_file_attributes', 0) & 0x400:
                        continue
                    kind = 'folder' if stat.S_ISDIR(metadata.st_mode) else self.kind_for_suffix(Path(entry.name).suffix.lower()) if stat.S_ISREG(metadata.st_mode) else None
                    if kind is None:
                        continue
                    relative = '/'.join(filter(None, (directory, entry.name)))
                    if kind == 'folder' and os.name == 'nt':
                        children.add(relative)
                    identity, stamp = catalog_observation(metadata) if kind != 'folder' else (None, None)
                    tombstone = hidden.get(relative.casefold())
                    if tombstone:
                        expected = json.loads(tombstone['fingerprint']) if tombstone['fingerprint'] else None
                        if tombstone['pending'] or not expected:
                            continue
                        if any(expected.get(field) and not getattr(metadata, 'st_' + field, 0) for field in ('ino', 'dev')):
                            # Windows DirEntry.stat omits file IDs; check only confirmed tombstone candidates.
                            metadata = os.stat(target / entry.name, follow_symlinks=False)
                            if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
                                continue
                        if (any(not hasattr(metadata, 'st_' + field) for field in expected)
                                or all(getattr(metadata, 'st_' + field) == value for field, value in expected.items())):
                            continue
                        replacements[tombstone['path']] = tombstone['fingerprint']
                    if kind != 'folder':
                        physical = _path_key(job['root'], relative) if annotated_paths else None
                        tagged = physical in annotated_paths
                        restoring_entry = relative in restoring
                        if tagged or restoring_entry:
                            observed = time.time_ns()
                            if os.name == 'nt':
                                try:
                                    metadata = os.stat(target / entry.name, follow_symlinks=False)
                                except FileNotFoundError:
                                    continue
                                if not stat.S_ISREG(metadata.st_mode) or getattr(metadata, 'st_file_attributes', 0) & 0x400:
                                    continue
                            revision = tag_revision(file_fingerprint(metadata))
                            if tagged:
                                observed_tags.append((physical, revision, observed))
                            if restoring_entry:
                                restore_keys[relative] = revision
                    batch.append((rid, directory, version, entry.name, relative, kind, metadata.st_size,
                                  metadata.st_mtime, entry.name.casefold(), identity, stamp))
                    if len(batch) == 256:
                        self._insert(batch)
                        batch.clear()
            if batch:
                self._insert(batch)
            missing, invalid_aliases, aliases = set(), [], {}
            if os.name == 'nt':
                with self._lock:
                    if job['expired'] or self._closed:
                        return
                    missing, invalid_aliases = self._windows_branches(rid, directory, children)
                if missing:
                    spellings = {os.path.normcase(child) for child in children}
                    for old in missing:
                        if os.path.normcase(old) in spellings:
                            try:
                                actual = self._safe_target(job['root'], old).relative_to(job['root']).as_posix()
                            except (OSError, ValueError, RuntimeError):
                                continue
                            if actual in children:
                                aliases[old] = actual
                if requested != directory:
                    aliases[requested] = directory
            with self._condition:
                if job['expired'] or self._closed:
                    return
                with self._db:
                    for physical, revision, observed in observed_tags:
                        if self._observe_annotations(physical, revision, observed):
                            self._plugin_annotations_changed(physical)
                    for physical, fingerprint in replacements.items():
                        current = self._db.execute('SELECT 1 FROM hidden_files WHERE path=? AND fingerprint=? AND pending=0',
                                                   (physical, fingerprint)).fetchone()
                        if current:
                            self._invalidate_path(physical, keep=(rid, directory, version))
                            self._db.execute('DELETE FROM hidden_aliases WHERE path=?', (physical,))
                            self._db.execute('DELETE FROM hidden_files WHERE path=?', (physical,))
                    removed = self._db.execute("SELECT e.rel FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version WHERE e.root=? AND e.directory=? AND e.kind='folder' AND NOT EXISTS(SELECT 1 FROM entries n WHERE n.root=e.root AND n.directory=e.directory AND n.version=? AND n.name=e.name AND n.kind='folder')", (rid, directory, version)).fetchall()
                    missing.update(row['rel'] for row in removed)
                    self._db.executemany('DELETE FROM folder_aliases WHERE root=? AND alias=?', invalid_aliases)
                    if requested != directory:
                        self._db.execute('UPDATE OR IGNORE crawl_frontier SET directory=? WHERE root=? AND directory=?',
                                         (directory, rid, requested))
                        missing.add(requested)
                    for relative in missing:
                        self._drop_subtree(rid, relative, job)
                    for alias, actual in aliases.items():
                        self._remember_folder_alias(rid, alias, actual)
                    if os.name == 'nt' and requested == directory and requested:
                        self._db.execute('DELETE FROM folder_aliases WHERE root=? AND alias=?', (rid, requested))
                    if self.plugin_catalog.active:
                        self.plugin_catalog.publish(rid, directory, version, restore_keys)
                    self._db.execute('INSERT OR REPLACE INTO folders VALUES(?,?,?,?)', (rid, directory, version, time.time()))
                    self._db.execute('DELETE FROM entries WHERE root=? AND directory=? AND version<>?', (rid, directory, version))
                self._errors.pop(job['key'], None)
                self._errors.pop((rid, directory), None)
                job['finished'] = True
                self._counts['scans_completed'] += 1
        finally:
            with self._lock:
                if not self._closed:
                    with self._db:
                        self._db.execute('DELETE FROM entries WHERE root=? AND directory=? AND version=? AND NOT EXISTS (SELECT 1 FROM folders WHERE root=? AND directory=? AND version=?)', (rid, directory, version, rid, directory, version))

    def _insert(self, batch):
        with self._lock:
            if not self._closed:
                with self._db:
                    self._db.executemany('INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?,?,?)', batch)

    @staticmethod
    def _exclusion_sql(root, excluded, alias='e'):
        clauses, params = [], []
        for value in excluded:
            raw = str(value)
            if Path(raw).is_absolute():
                try:
                    absolute = os.path.abspath(raw)
                    absolute_root = os.path.abspath(root)
                    if os.path.normcase(os.path.commonpath((absolute, absolute_root))) == os.path.normcase(absolute):
                        raw = ''
                    else:
                        raw = os.path.relpath(absolute, absolute_root)
                except ValueError:
                    continue
                if raw == '..' or raw.startswith('..' + os.sep):
                    continue
                raw = raw.replace(os.sep, '/')
            relative = _relative(raw)
            folded = '' if relative == '.' else relative.casefold()
            clauses.append(f'NOT (casefold({alias}.rel)=? OR substr(casefold({alias}.rel),1,?)=?)')
            prefix = folded + '/' if folded else ''
            params.extend((folded, len(prefix), prefix))
        return clauses, params

    def _page(self, sql, params, page, page_size, sort='name', descending=False, file_type='all', include_duration=False, db=None, tag=''):
        db = db or self._db
        page, page_size = max(1, int(page)), min(500, max(1, int(page_size)))
        kinds = FILE_TYPE_KINDS[file_type]
        if kinds:
            sql += ' AND e.kind IN (' + ','.join('?' for _ in kinds) + ')'
            params = [*params, *kinds]
        sql += ' AND ' + self._visible_sql()
        if tag:
            sql += ' AND EXISTS (SELECT 1 FROM file_tags t WHERE ' + self._indexed_tag_match + ' AND t.tag=?)'
            params = [*params, tag]
        field = {'name': 'e.name COLLATE NATURAL_NAME', 'date': 'e.mtime', 'mtime': 'e.mtime', 'size': 'e.size', 'type': 'e.kind', 'duration': 'm.duration'}.get(sort, 'e.name COLLATE NATURAL_NAME')
        total = db.execute('SELECT count(*) ' + sql, params).fetchone()[0]
        page = min(page, max(1, (total + page_size - 1) // page_size))
        if sort == 'tag':
            field = f'(SELECT min(t.tag) FROM file_tags t WHERE {self._indexed_tag_match})'
        elif sort in METADATA_SORTS:
            field = f'(SELECT {METADATA_SORTS[sort]} FROM video_details v WHERE {self._indexed_video_match}) COLLATE NATURAL_NAME'
        direction = 'DESC' if descending else 'ASC'
        # Names are always present. NULLS LAST would prevent using entries_name_order for ascending names.
        nulls = '' if sort == 'name' else ' NULLS LAST'
        rows = db.execute('SELECT e.* ' + (self._metadata_columns() if include_duration else '') + sql +
                          f" ORDER BY (e.kind='folder') DESC,{field} {direction}{nulls},e.name COLLATE BINARY,e.rel,e.root LIMIT ? OFFSET ?",
                          [*params, page_size, (page - 1) * page_size]).fetchall()
        items = [{key: row[key] for key in ('name', 'rel', 'kind', 'size', 'mtime')} | {'root_id': row['root'], 'parent': row['rel'].rpartition('/')[0]} for row in rows]
        if include_duration:
            for item, row in zip(items, rows):
                item.update(duration=row['duration'], metadata_status=row['metadata_status'])
        return dict(items=items, total=total, page=page, page_size=page_size, pages=(total + page_size - 1) // page_size)

    _indexed_annotation_match = ('{alias}.path=path_key((SELECT path FROM index_roots WHERE root=e.root),e.rel) '
                                 'AND {alias}.visible=1 AND {alias}.size=e.size AND {alias}.mtime=e.mtime')
    _indexed_tag_match = "e.kind<>'folder' AND " + _indexed_annotation_match.format(alias='t')
    _indexed_video_match = "e.kind='video' AND " + _indexed_annotation_match.format(alias='v')

    def tag_names(self):
        with self._lock:
            return [row['name'] for row in self._db.execute('SELECT name FROM tags ORDER BY key')]

    def _observe_annotations(self, path, revision, observed):
        # A slower scan may finish after an edit or another scan of an overlapping root.
        params = (path, observed, path, observed)
        changed = False
        for table in ('file_tags', 'video_details'):
            eligible = ('path=? AND observed<=? AND NOT EXISTS '
                        f'(SELECT 1 FROM {table} newer WHERE newer.path=? AND newer.observed>?)')
            if self.plugin_catalog.active and not changed:
                changed = bool(self._db.execute(
                    f'SELECT 1 FROM {table} WHERE ' + eligible + ' AND visible<>(revision=?) LIMIT 1',
                    (*params, revision)).fetchone())
            self._db.execute(f'UPDATE {table} SET visible=(revision=?),observed=? WHERE ' + eligible,
                             (revision, observed, *params))
        return changed

    def _plugin_annotations_changed(self, path):
        for rid, root_path, alias, _ in self._path_aliases(path):
            self.plugin_catalog.annotations_changed(rid, root_path, alias, path)

    def file_tags(self, root, relative, fingerprint, *, change=None, observed=None):
        path = _path_key(root, relative)
        revision = tag_revision(fingerprint)
        if change is not None:
            self._register_roots([root])
        with self._lock, self._db:
            if change is not None:
                name, enabled = change
                key = name.casefold()
                if enabled:
                    self._db.execute('INSERT OR IGNORE INTO tags VALUES(?,?)', (key, name))
                    changed = self._db.execute('INSERT OR IGNORE INTO file_tags VALUES(?,?,?,?,?,?,0,?)',
                                               (path, os.path.dirname(path), revision, fingerprint['size'],
                                                fingerprint['mtime'], 0, key))
                else:
                    changed = self._db.execute('DELETE FROM file_tags WHERE path=? AND revision=? AND tag=?',
                                               (path, revision, key))
                visibility_changed = self._observe_annotations(path, revision, observed)
                if self.plugin_catalog.active and (changed.rowcount or visibility_changed):
                    self._plugin_annotations_changed(path)
                    self.plugin_catalog.prune()
            tags = self._file_tag_names(path, revision)
        return dict(tags=tags, revision=revision)

    def _file_tag_names(self, path, revision):
        return [row['name'] for row in self._db.execute(
            'SELECT n.name FROM file_tags t JOIN tags n ON n.key=t.tag '
            'WHERE t.path=? AND t.revision=? ORDER BY t.tag', (path, revision))]

    def _file_details(self, path, revision, video):
        result = dict(tags=self._file_tag_names(path, revision), revision=revision, metadata=None)
        if video:
            row = self._db.execute('SELECT metadata FROM video_details WHERE path=? AND revision=?',
                                   (path, revision)).fetchone()
            result['metadata'] = json.loads(row[0]) if row else dict(title='', performers=[], studio='')
        return dict(result, version=hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest())

    def file_details(self, root, relative, fingerprint, video, *, change=None, observed=None):
        path = _path_key(root, relative)
        revision = tag_revision(fingerprint)
        if change is not None:
            self._register_roots([root])
        with self._lock, self._db:
            current = self._file_details(path, revision, video)
            if change is None:
                return current
            if change['version'] != current['version']:
                return None
            if 'tags' in change:
                extra = {tag.casefold(): tag for tag in change['tags']}
                existing = {tag.casefold() for tag in current['tags']}
                self._db.executemany('DELETE FROM file_tags WHERE path=? AND revision=? AND tag=?',
                                     ((path, revision, key) for key in existing - extra.keys()))
                for key in extra.keys() - existing:
                    self._db.execute('INSERT OR IGNORE INTO tags VALUES(?,?)', (key, extra[key]))
                    self._db.execute('INSERT INTO file_tags VALUES(?,?,?,?,?,?,0,?)',
                                     (path, os.path.dirname(path), revision, fingerprint['size'],
                                      fingerprint['mtime'], 0, key))
            metadata = change.get('metadata', current['metadata'])
            if metadata != current['metadata']:
                if any(metadata.values()):
                    self._db.execute('INSERT OR REPLACE INTO video_details VALUES(?,?,?,?,?,?,0,?)',
                                     (path, os.path.dirname(path), revision, fingerprint['size'],
                                      fingerprint['mtime'], 0, json.dumps(metadata)))
                else:
                    self._db.execute('DELETE FROM video_details WHERE path=? AND revision=?', (path, revision))
            visibility_changed = self._observe_annotations(path, revision, observed)
            updated = self._file_details(path, revision, video)
            if self.plugin_catalog.active and (updated != current or visibility_changed):
                self._plugin_annotations_changed(path)
                self.plugin_catalog.prune()
            return updated

    def indexed_video_details(self, items, roots):
        keys = [(_path_key(roots[item['root_id']], item['rel']), item['size'], item['mtime'])
                if item['kind'] == 'video' else None for item in items]
        paths = sorted({key[0] for key in keys if key is not None})
        details = {}
        if paths:
            placeholders = ','.join('?' for _ in paths)
            with self._lock:
                for row in self._db.execute(
                    f'SELECT path,size,mtime,metadata FROM video_details WHERE visible=1 AND path IN ({placeholders})',
                    paths):
                    details[row['path'], row['size'], row['mtime']] = json.loads(row['metadata'])
        return [details.get(key) for key in keys]

    def indexed_file_tags(self, items, roots):
        keys = [(None if item['kind'] == 'folder' else _path_key(roots[item['root_id']], item['rel']),
                 item['size'], item['mtime']) for item in items]
        paths = sorted({path for path, _, _ in keys if path is not None})
        tags = {}
        if paths:
            placeholders = ','.join('?' for _ in paths)
            with self._lock:
                for row in self._db.execute(
                    'SELECT t.path,t.size,t.mtime,n.name FROM file_tags t JOIN tags n ON n.key=t.tag '
                    f'WHERE t.visible=1 AND t.path IN ({placeholders}) ORDER BY t.tag', paths):
                    tags.setdefault((row['path'], row['size'], row['mtime']), []).append(row['name'])
        return [tags.get(key, []) for key in keys]

    def listing(self, root, relative='', *, page=1, page_size=100, sort='name', descending=False, query='', excluded=(), refresh=False, file_type='all', include_duration=False):
        self._register_roots([root])
        include_duration = include_duration or sort == 'duration'
        requested = _relative(relative)
        rid = root_id(root)
        with self._condition:
            relative = self._cached_directory(self._db, rid, requested)
            key = rid, requested
            folder = self._db.execute('SELECT * FROM folders WHERE root=? AND directory=?', (rid, relative)).fetchone()
            stale = folder is not None and time.time() - folder['updated'] >= self.ttl
            if refresh or ((folder is None or stale) and key not in self._errors):
                self._schedule(root, requested)
            if folder:
                self._counts['cache_hits'] += 1
            clauses = ['e.root=?', 'e.directory=?', 'e.version=?', 'instr(e.folded,?)>0']
            params = [rid, relative, folder['version'] if folder else '', query.casefold()]
            extra, values = self._exclusion_sql(root, excluded)
            # Visibility filters otherwise make SQLite sort the entire folder for name pages.
            source = 'FROM entries e INDEXED BY entries_name_order ' if sort == 'name' else 'FROM entries e '
            result = self._page(source + (self._metadata_join() if include_duration else '') + ' WHERE ' + ' AND '.join(clauses + extra), params + values, page, page_size, sort, descending, file_type, include_duration)
            error_state, error = self._errors.get(key, self._errors.get((rid, relative), (None, None)))
            result.update(version=folder['version'] if folder else None, updated_at=folder['updated'] if folder else None, state=error_state or ('stale' if stale else 'ready' if folder else 'loading'), refreshing=key in self._jobs or (rid, relative) in self._jobs, error=error)
            return result

    def image_siblings(self, root, relative, excluded=()):
        """Return adjacent visible images, or None for a missing snapshot or file."""
        directory, _, name = _relative(relative).rpartition('/')
        rid = root_id(root)
        extra, values = self._exclusion_sql(root, excluded)
        with self._condition:
            directory = self._cached_directory(self._db, rid, directory)
            current = self._db.execute(
                'SELECT f.version,f.updated FROM folders f JOIN entries e USING(root,directory,version) '
                "WHERE f.root=? AND f.directory=? AND e.name=? AND e.kind='image'",
                (rid, directory, name)).fetchone()
            if not current or time.time() - current['updated'] >= self.ttl:
                self._schedule(root, directory)
            if not current:
                return None

            def neighbor(op, order):
                # Seek into entries_name_order, breaking natural ties (1 vs 01) by spelling.
                row = self._db.execute(
                    'SELECT e.rel FROM entries e INDEXED BY entries_name_order '
                    "WHERE e.root=? AND e.directory=? AND e.version=? AND (e.kind='folder')=0 "
                    f"AND e.kind='image' AND e.name COLLATE NATURAL_NAME {op}= ? "
                    f'AND (e.name COLLATE NATURAL_NAME,e.name) {op} (?,?) '
                    'AND ' + ' AND '.join([self._visible_sql(), *extra]) +
                    f' ORDER BY e.name COLLATE NATURAL_NAME {order},e.name {order} LIMIT 1',
                    (rid, directory, current['version'], name, name, name, *values)).fetchone()
                return row[0] if row else None

            return neighbor('<', 'DESC'), neighbor('>', 'ASC')

    def thumbnail_entry(self, root, relative):
        relative = _relative(relative)
        self._register_roots([root])
        with self._lock:
            rid = root_id(root)
            relative = self._cached_file(rid, relative)
            row = self._db.execute(
                'SELECT e.kind,e.size,e.mtime,e.version,(' + self._visible_sql() + ') AS visible '
                'FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
                'WHERE e.root=? AND e.directory=? AND e.rel=?',
                (rid, relative.rpartition('/')[0], relative)).fetchone()
            if row is None and self._db.execute('SELECT 1 FROM hidden_aliases WHERE root=? AND rel=?',
                                                (root_id(root), relative.casefold())).fetchone():
                return dict(visible=False, kind=None, size=None, mtime=None)
            return dict(row) if row else None

    def thumbnail_sources(self, root, relative='', excluded=()):
        self._register_roots([root])
        relative, after = _relative(relative), ''
        extra, values = self._exclusion_sql(root, excluded)
        while True:
            with self._lock:
                rows = self._db.execute(
                    'SELECT e.rel FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory '
                    'AND e.version=f.version WHERE e.root=? AND e.directory=? AND e.rel COLLATE BINARY>? '
                    "AND e.kind IN ('video','image','pdf','comic') "
                    + ' AND ' + self._visible_sql()
                    + ''.join(' AND ' + clause for clause in extra)
                    + ' ORDER BY e.rel COLLATE BINARY LIMIT 100',
                    [root_id(root), self._cached_directory(self._db, root_id(root), relative), after, *values]).fetchall()
            if not rows:
                return
            for row in rows:
                yield row['rel']
            after = rows[-1]['rel']

    def automatic_thumbnail_sources(self, root, excluded=()):
        """Yield recursively indexed media in bounded batches without accessing media disks."""
        self._register_roots([root])
        extra, values = self._exclusion_sql(root, excluded)
        after = ''
        while not self._closed:
            with self._reader() as db:
                rows = db.execute(
                    'SELECT e.rel FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory '
                    'AND e.version=f.version WHERE e.root=? AND e.rel COLLATE BINARY>? '
                    "AND e.kind IN ('video','image','pdf','comic') AND " + self._visible_sql()
                    + ''.join(' AND ' + clause for clause in extra)
                    + ' ORDER BY e.rel COLLATE BINARY LIMIT 100', [root_id(root), after, *values]).fetchall()
            if not rows:
                return
            for row in rows:
                yield row['rel']
            after = rows[-1]['rel']

    def search(self, roots, *, query, excluded=None, scope_root=None, scope_relative='', recursive=True,
               page=1, page_size=100, file_type='all', tag='', sort='name', descending=False, field='filename',
               include_duration=False):
        roots = self._register_roots(roots)
        scope_relative = _relative(scope_relative)
        scope_relative = '' if scope_relative == '.' else scope_relative
        excluded = excluded or {}
        with self._lock:
            refreshing_roots = {key[0] for key in self._jobs}
        with self._reader(timeout=math.inf) as db:
            clauses, params, coverage = [], [], []
            for root in roots:
                if is_reserved_path(root):
                    continue
                rid = root_id(root)
                if scope_root is not None and rid != (scope_root if isinstance(scope_root, str) and scope_root.startswith('root_') else root_id(scope_root)):
                    continue
                extra, extra_values = self._exclusion_sql(root, excluded.get(rid, ()))
                part, values = self._root_scope(root, excluded, scope_relative, recursive)
                clauses.append('(' + ' AND '.join(part) + ')')
                params.extend(values)
                folder_clauses = ['f.root=?', 'NOT reserved_path(f.directory)', *(clause.replace('e.rel', 'f.directory') for clause in extra)]
                folders = db.execute('SELECT count(*),max(updated) FROM folders f WHERE ' + ' AND '.join(folder_clauses), [rid, *extra_values]).fetchone()
                count = db.execute('SELECT count(*) FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version WHERE ' + ' AND '.join(part) + ' AND ' + self._visible_sql(), values).fetchone()[0]
                coverage.append(dict(root_id=rid, folders=folders[0], items=count, updated_at=folders[1], refreshing=rid in refreshing_roots))
            sql = 'FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version'
            if include_duration:
                sql += self._metadata_join()
            sql += ' WHERE (' + (' OR '.join(clauses) or '0') + ')'
            if query:
                folded = query.casefold()
                text_fields = []
                def may_match(table, predicate, needles):
                    # Scoped searches can check the files in scope more cheaply than scanning other libraries.
                    sql = 'SELECT 1 FROM ' + table
                    if scope_root is None:
                        sql += ' WHERE ' + predicate
                    return db.execute(sql + ' LIMIT 1', needles if scope_root is None else ()).fetchone()

                if field in ('all', 'filename'):
                    text_fields.append('instr(e.folded,?)>0')
                    params.append(folded)
                if field in ('all', 'tag'):
                    tag_match = 'instr(t.tag,?)>0'
                    if may_match('file_tags t', 't.visible=1 AND ' + tag_match, (folded,)):
                        text_fields.append(f'EXISTS (SELECT 1 FROM file_tags t WHERE {self._indexed_tag_match} AND {tag_match})')
                        params.append(folded)
                metadata_fields = {
                    'title': "instr(casefold(coalesce(json_extract(v.metadata,'$.title'),'')),?)>0",
                    'performer': "EXISTS (SELECT 1 FROM json_each(v.metadata,'$.performers') p WHERE instr(casefold(p.value),?)>0)",
                    'studio': "instr(casefold(coalesce(json_extract(v.metadata,'$.studio'),'')),?)>0",
                }
                matches = [match for name, match in metadata_fields.items() if field in ('all', name)]
                if matches:
                    metadata_match = '(' + ' OR '.join(matches) + ')'
                    needles = [folded] * len(matches)
                    if may_match('video_details v', 'v.visible=1 AND ' + metadata_match, needles):
                        text_fields.append(f'EXISTS (SELECT 1 FROM video_details v WHERE {self._indexed_video_match} AND {metadata_match})')
                        params.extend(needles)
                sql += ' AND (' + (' OR '.join(text_fields) or '0') + ')'
            result = self._page(sql, params, page, page_size, sort=sort, descending=descending,
                                file_type=file_type, tag=tag, db=db, include_duration=include_duration)
            result.update(coverage=coverage, state='ready', refreshing=any(x['refreshing'] for x in coverage), version=None, updated_at=max((x['updated_at'] or 0 for x in coverage), default=0), error=None)
            return result

    def _root_scope(self, root, excluded, relative, recursive):
        rid = root_id(root)
        extra, values = self._exclusion_sql(root, excluded.get(rid, ()))
        clauses, values = ['e.root=?', *extra], [rid, *values]
        if relative:
            directory = 'coalesce((SELECT directory FROM folder_aliases WHERE root=? AND alias=?),?)'
            clauses.append(f"instr(e.rel,{directory}||'/')=1" if recursive else f'e.directory={directory}')
            values.extend((rid, relative, relative))
        elif not recursive:
            clauses.append("e.directory=''")
        return clauses, values

    def _cleanup_source(self, roots, excluded, scope_root, scope_relative, recursive, query='', file_type='all', *, materialized=False):
        relative = _relative(scope_relative)
        scope_id = scope_root if isinstance(scope_root, str) and scope_root.startswith('root_') else root_id(scope_root) if scope_root is not None else None
        clauses, params = [], []
        selected = []
        for root in roots:
            if is_reserved_path(root) or (scope_id is not None and root_id(root) != scope_id):
                continue
            part, values = self._root_scope(root, excluded or {}, relative, recursive)
            clauses.append('(' + ' AND '.join(part) + ')')
            params.extend(values)
            selected.append(root_id(root))
        hint = ' MATERIALIZED' if materialized and sqlite3.sqlite_version_info >= (3, 35, 0) else ''
        sql = (f"WITH authorized AS{hint} (SELECT e.*" + self._metadata_columns()
               + ',path_key(r.path,e.rel) AS physical FROM entries e '
               'JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
               'JOIN index_roots r ON r.root=e.root ' + self._metadata_join()
               + " WHERE e.kind<>'folder' AND " + self._visible_sql()
               + ' AND (' + (' OR '.join(clauses) or '0') + ') AND instr(e.folded,?)>0')
        params.append(query.casefold())
        kinds = tuple(kind for kind in FILE_TYPE_KINDS[file_type] if kind != 'folder')
        if kinds:
            sql += ' AND e.kind IN (' + ','.join('?' for _ in kinds) + ')'
            params.extend(kinds)
        sql += (') , ranked AS (SELECT *,row_number() OVER (PARTITION BY physical ORDER BY root,rel) AS alias_rank '
                'FROM authorized), files AS (SELECT * FROM ranked WHERE alias_rank=1) ')
        return sql, params, selected

    @staticmethod
    def _cleanup_group_value(group_by):
        if group_by == 'size':
            return 'size', '1'
        if group_by == 'duration':
            return 'CAST(duration AS INTEGER)', "kind='video' AND metadata_status='ready' AND duration>=0"
        raise ValueError('Invalid cleanup grouping')

    @staticmethod
    def _cleanup_group_page(db, sql, params, source, order, page, page_size, *, missing=False):
        missing_count = ("(SELECT count(*) FROM files WHERE kind='video' AND "
                         "(duration IS NULL OR duration<0 OR metadata_status<>'ready'))" if missing else '0')
        hint = ' MATERIALIZED' if sqlite3.sqlite_version_info >= (3, 35, 0) else ''
        sql += (f', selected AS{hint} (SELECT * FROM {source}), '
                f'summary AS (SELECT count(*) AS total,{missing_count} AS missing_durations FROM selected), '
                'paging AS (SELECT *,min(?,max(1,(total+?-1)/?)) AS page FROM summary), '
                f'page_rows AS (SELECT *,1 AS present FROM selected ORDER BY {order} '
                'LIMIT ? OFFSET (SELECT (page-1)*? FROM paging)) '
                f'SELECT * FROM paging LEFT JOIN page_rows ON 1 ORDER BY {order}')
        rows = db.execute(sql, [*params, page, page_size, page_size, page_size, page_size]).fetchall()
        return [row for row in rows if row['present']], rows[0]['total'], rows[0]['page'], rows[0]['missing_durations']

    def cleanup_groups(self, roots, *, query='', excluded=None, scope_root=None, scope_relative='', recursive=True,
                       page=1, page_size=20, file_type='all', group_by='size'):
        value, eligible = self._cleanup_group_value(group_by)
        roots = self._register_roots(roots)
        sql, params, selected = self._cleanup_source(roots, excluded, scope_root, scope_relative, recursive,
                                                     file_type=file_type, materialized=True)
        grouped = (sql + f', grouped AS (SELECT {value} AS value,count(*) AS count,sum(size) AS total_size '
                   f'FROM files WHERE {eligible} GROUP BY {value} '
                   'HAVING count(*)>1 AND max(instr(folded,?)>0)) ')
        page, page_size = max(1, int(page)), min(20, max(1, int(page_size)))
        with self._reader() as db:
            rows, total, page, missing = self._cleanup_group_page(db, grouped, [*params, query.casefold()],
                                                                 'grouped', 'value DESC', page, page_size, missing=True)
            status = self._cleanup_status(db, roots, selected, excluded)
        return dict(items=[dict(group_key=str(row['value']), **{key: row[key] for key in ('value', 'count', 'total_size')})
                           for row in rows], total=total,
                    page=page, page_size=page_size, pages=(total + page_size - 1) // page_size,
                    missing_durations=missing, **status)

    def cleanup(self, roots, *, query='', excluded=None, scope_root=None, scope_relative='', recursive=True,
                page=1, page_size=100, sort='name', descending=False, file_type='all', matching_sizes=False,
                group_by=None, group_key=None):
        grouped = group_by is not None or group_key is not None
        if grouped:
            value, eligible = self._cleanup_group_value(group_by)
            if not isinstance(group_key, str) or not group_key or not group_key.isascii() or not group_key.isdecimal():
                raise ValueError('Invalid cleanup group key')
            normalized = group_key.lstrip('0') or '0'
            if len(normalized) > 19 or int(normalized) > 9223372036854775807:
                raise ValueError('Invalid cleanup group key')
            group_value = int(normalized)
        roots = self._register_roots(roots)
        sql, params, selected = self._cleanup_source(roots, excluded, scope_root, scope_relative, recursive,
                                                     '' if grouped else query, file_type, materialized=grouped)
        sql += ', counted AS (SELECT *,count(*) OVER (PARTITION BY size) AS size_count FROM files) '
        where = ' WHERE size_count>1' if matching_sizes else ''
        field = {'name': 'name COLLATE NATURAL_NAME', 'location': 'parent COLLATE NATURAL_NAME',
                 'size': 'size', 'duration': 'duration', 'date': 'mtime', 'mtime': 'mtime', 'type': 'kind'}.get(sort, 'name COLLATE NATURAL_NAME')
        order = f"{field} {'DESC' if descending else 'ASC'},name COLLATE NATURAL_NAME,rel,root"
        if sort == 'duration':
            order = '(duration IS NULL),' + order
        if matching_sizes:
            order = f"size {'DESC' if descending else 'ASC'},rel COLLATE NATURAL_NAME,root"
        table = 'counted'
        if grouped:
            sql += (f', grouped AS (SELECT *,{value} AS group_value FROM counted WHERE {eligible}), '
                    'selected_group AS (SELECT group_value FROM grouped WHERE group_value=? GROUP BY group_value '
                    'HAVING count(*)>1 AND max(instr(folded,?)>0)) ')
            params = [*params, group_value, query.casefold()]
            table = 'grouped'
            where = ' WHERE group_value IN (SELECT group_value FROM selected_group)'
            order = 'parent COLLATE NATURAL_NAME,name COLLATE NATURAL_NAME,rel,root'
        # Parent is derived in SQL so location sorting covers all results before paging.
        source = f'(SELECT *,substr(rel,1,length(rel)-length(name)-1) AS parent FROM {table})'
        page, page_size = max(1, int(page)), min(100 if grouped else 500, max(1, int(page_size)))
        with self._reader() as db:
            if grouped:
                rows, total, page, _ = self._cleanup_group_page(db, sql, params, source + where, order, page, page_size)
            else:
                total = db.execute(sql + 'SELECT count(*) FROM ' + table + where, params).fetchone()[0]
                page = min(page, max(1, (total + page_size - 1) // page_size))
                rows = db.execute(sql + 'SELECT * FROM ' + source + where + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?',
                                  [*params, page_size, (page - 1) * page_size]).fetchall()
            status = self._cleanup_status(db, roots, selected, excluded)
        items = [{key: row[key] for key in ('name', 'rel', 'kind', 'size', 'mtime', 'duration', 'metadata_status', 'version', 'size_count')}
                 | {'root_id': row['root'], 'parent': row['rel'].rpartition('/')[0]} for row in rows]
        return dict(items=items, total=total, page=page, page_size=page_size, pages=(total + page_size - 1) // page_size,
                    **status)

    def _cleanup_status(self, db, roots, selected, excluded):
        coverage = []
        for rid in selected:
            root = next(root for root in roots if root_id(root) == rid)
            extra, values = self._exclusion_sql(root, (excluded or {}).get(rid, ()), alias='f')
            extra = [clause.replace('f.rel', 'f.directory') for clause in extra]
            summary = db.execute('SELECT count(*),max(updated),min(updated) FROM folders f WHERE f.root=?'
                                 + ''.join(' AND ' + clause for clause in extra)
                                 + ' AND NOT reserved_path(f.directory)', [rid, *values]).fetchone()
            coverage.append(dict(root_id=rid, folders=summary[0], updated_at=summary[1],
                                 state='stale' if summary[0] and time.time() - summary[2] >= self.ttl else 'ready' if summary[0] else 'loading',
                                 refreshing=any(key[0] == rid for key in tuple(self._jobs))))
        failures = [value for key, value in tuple(self._errors.items()) if key[0] in selected]
        updated = max((row['updated_at'] or 0 for row in coverage), default=0)
        state = 'stale' if any(row['state'] == 'stale' for row in coverage) else 'ready' if any(row['folders'] for row in coverage) else 'loading'
        return dict(coverage=coverage, state=failures[0][0] if failures else state, refreshing=any(row['refreshing'] for row in coverage),
                    updated_at=updated, version=None, error=failures[0][1] if failures else None)

    def cleanup_folders(self, root, relative='', *, excluded=(), page=1, page_size=100):
        self._register_roots([root])
        relative = _relative(relative)
        extra, values = self._exclusion_sql(root, excluded)
        with self._reader() as db:
            relative = self._cached_directory(db, root_id(root), relative)
            folder = db.execute('SELECT version,updated FROM folders WHERE root=? AND directory=?', (root_id(root), relative)).fetchone()
            result = self._page('FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
                                "WHERE e.root=? AND e.directory=? AND e.kind='folder'"
                                + ''.join(' AND ' + clause for clause in extra),
                                [root_id(root), relative, *values], page, page_size, db=db)
        result.update(state='ready', refreshing=False, version=folder['version'] if folder else None,
                      updated_at=folder['updated'] if folder else None, error=None)
        return result

    def save_duration(self, root, relative, fingerprint, duration, error='', *, require_entry=True):
        self._register_roots([root])
        relative = _relative(relative)
        if is_reserved_path(root) or is_reserved_path(relative):
            return False
        if duration is not None and (isinstance(duration, bool) or not isinstance(duration, (float, int)) or not math.isfinite(duration) or duration < 0):
            raise ValueError('Invalid duration')
        if not require_entry and duration is None:
            return False
        status = 'ready' if duration is not None else 'failed'
        if duration is None and not error:
            error = 'Duration unavailable'
        fingerprint = {key: fingerprint[key] for key in ('size', 'mtime', 'mtime_ns', 'ctime_ns', 'ino', 'dev')}
        values = (fingerprint['size'], fingerprint['mtime'], json.dumps(fingerprint), duration, status, str(error)[:500])
        with self._lock, self._db:
            relative = self._cached_file(root_id(root), relative)
            if require_entry:
                current = self._db.execute('SELECT 1 FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
                                          "WHERE e.root=? AND e.rel=? AND e.kind='video' AND e.size=? AND e.mtime=? AND " + self._visible_sql(),
                                          (root_id(root), relative, fingerprint['size'], fingerprint['mtime'])).fetchone()
                if not current:
                    return False
            saved = self._db.execute('SELECT size,mtime,fingerprint,duration,status,error FROM media_metadata WHERE root=? AND rel=?',
                                     (root_id(root), relative)).fetchone()
            if saved is not None and tuple(saved) == values:
                return True
            self._db.execute('INSERT OR REPLACE INTO media_metadata VALUES(?,?,?,?,?,?,?,?,?)',
                             (root_id(root), relative, *values[:5], time.time(), values[5]))
        return True

    def duration_candidates(self, roots, *, excluded=None, scope_root=None, scope_relative='', recursive=True, retry_failed=False, batch_size=100):
        roots = self._register_roots(roots)
        sql, params, _ = self._cleanup_source(roots, excluded, scope_root, scope_relative, recursive, file_type='videos')
        batch_size = min(500, max(1, int(batch_size)))
        with self._reader() as db:
            db.execute('PRAGMA temp_store=FILE')
            db.execute('CREATE TEMP TABLE duration_candidates AS ' + sql
                       + "SELECT root,rel,size,mtime,version FROM files WHERE metadata_status='missing'"
                       + (" OR metadata_status='failed'" if retry_failed else ''), params)
            # Release the library snapshot before slow probes; TEMP storage keeps Python memory bounded.
            db.commit()
            db.set_progress_handler(None, 0)
            cursor = db.execute('SELECT * FROM duration_candidates ORDER BY root,rel')
            while not self._closed:
                rows = cursor.fetchmany(batch_size)
                if not rows:
                    return
                for row in rows:
                    yield dict(root_id=row['root'], rel=row['rel'], size=row['size'], mtime=row['mtime'], version=row['version'])

    def _path_aliases(self, physical):
        aliases = []
        for rid, path in self._known_roots.items():
            try:
                alias = Path(physical).relative_to(Path(os.path.normcase(path))).as_posix()
            except ValueError:
                continue
            directory = alias.rpartition('/')[0]
            if os.name == 'nt':
                # Physical keys are lowercase on Windows; refresh using the saved snapshot spelling.
                folder = self._db.execute('SELECT directory FROM folders WHERE root=? AND casefold(directory)=? '
                                          'ORDER BY updated DESC,directory LIMIT 1', (rid, directory.casefold())).fetchone()
                if folder:
                    directory = folder['directory']
            aliases.append((rid, path, alias, directory))
        return aliases

    def _invalidate_path(self, physical, keep=None):
        aliases = self._path_aliases(physical)
        for rid, path, alias, directory in aliases:
            # SQLite can otherwise choose a root-wide index scan for these mutations.
            sql = 'DELETE FROM entries INDEXED BY entries_path_lookup WHERE root=? AND casefold(rel)=?'
            self._db.execute(sql + (' AND NOT (root=? AND directory=? AND version=?)' if keep else ''),
                             (rid, alias.casefold(), *keep) if keep else (rid, alias.casefold()))
            self._db.execute('DELETE FROM media_metadata INDEXED BY metadata_path_lookup WHERE root=? AND casefold(rel)=?', (rid, alias.casefold()))
            self._db.execute('UPDATE folders INDEXED BY folders_path_lookup SET updated=0 WHERE root=? AND casefold(directory)=?', (rid, directory.casefold()))
            for key, job in self._jobs.items():
                if key[0] == rid and key[1].casefold() == directory.casefold() and (not keep or key != keep[:2]):
                    job['expired'] = True
        return aliases

    def hide_file(self, root, relative, hidden=True, *, fingerprint=None, pending=False, purged=False):
        self._register_roots([root])
        relative = _relative(relative)
        physical = _path_key(os.path.abspath(root), relative)
        original_fingerprint = fingerprint
        restore_key = tag_revision(fingerprint) if fingerprint is not None else None
        with self._condition, self._db:
            existing = self._db.execute('SELECT fingerprint FROM hidden_files WHERE path=?', (physical,)).fetchone()
            matches = True
            if existing and fingerprint is not None and (not hidden or not pending):
                # Only a new pending move can claim a path already owned by a different file.
                matches = bool(existing['fingerprint']) and json.loads(existing['fingerprint']) == fingerprint
                if hidden and not matches:
                    return
            if hidden:
                if fingerprint is not None:
                    fingerprint = json.dumps(fingerprint)
                elif existing:
                    fingerprint = existing['fingerprint']
                else:
                    snapshot = self._db.execute('SELECT e.size,e.mtime FROM entries e JOIN folders f '
                                                'ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
                                                'WHERE e.root=? AND casefold(e.rel)=?', (root_id(root), relative.casefold())).fetchone()
                    fingerprint = json.dumps(dict(snapshot)) if snapshot else None
                self._db.execute('INSERT OR REPLACE INTO hidden_files(path,fingerprint,pending) VALUES(?,?,?)',
                                 (physical, fingerprint, int(pending)))
            elif matches:
                self._db.execute('DELETE FROM hidden_files WHERE path=?', (physical,))
                self._db.execute('DELETE FROM hidden_aliases WHERE path=?', (physical,))
            for rid, path, alias, directory in self._invalidate_path(physical):
                if purged and self.plugin_catalog.active:
                    self.plugin_catalog.purge(rid, path, alias, physical, restore_key)
                if hidden:
                    self._db.execute('INSERT OR REPLACE INTO hidden_aliases VALUES(?,?,?)', (rid, alias.casefold(), physical))
                    if self.plugin_catalog.active:
                        self.plugin_catalog.hide(rid, path, alias, physical, restore_key, original_fingerprint)
                elif (rid, directory) in self._jobs:
                    self._jobs[(rid, directory)]['refresh_after'] = True
                else:
                    self._schedule(Path(path), directory)
            if self.plugin_catalog.active:
                self.plugin_catalog.prune()
            self._condition.notify_all()

    def rename_file(self, root, relative, renamed_to, *, before, fingerprint):
        self._register_roots([root])
        relative, renamed_to = _relative(relative), _relative(renamed_to)
        physical = _path_key(root, relative)
        name = Path(renamed_to).name
        with self._condition, self._db:
            entries, favorites, metadata = [], [], []
            for rid, path, alias, directory in self._path_aliases(physical):
                # Restrict by indexed alias before checking the platform's exact physical key.
                params = (rid, alias.casefold(), path, physical)
                entries.extend(self._db.execute('SELECT e.* FROM entries e JOIN folders f '
                    'ON e.root=f.root AND e.directory=f.directory AND e.version=f.version '
                    'WHERE e.root=? AND casefold(e.rel)=? AND path_key(?,e.rel)=?', params).fetchall())
                favorites.extend(self._db.execute('SELECT * FROM favorites '
                    'WHERE root=? AND casefold(rel)=? AND path_key(?,rel)=?', params).fetchall())
                metadata.extend(self._db.execute('SELECT * FROM media_metadata '
                    'WHERE root=? AND casefold(rel)=? AND path_key(?,rel)=?', params).fetchall())
                if self.plugin_catalog.active:
                    self.plugin_catalog.rename(rid, path, alias, physical, name, before)
            destination = _path_key(root, renamed_to)
            original_revision, revision = tag_revision(before), tag_revision(fingerprint)
            if physical != destination or original_revision != revision:
                for table in ('file_tags', 'video_details'):
                    self._db.execute(f'UPDATE {table} SET visible=0 WHERE path=? AND revision<>?',
                                     (destination, revision))
                    self._db.execute(f'UPDATE OR REPLACE {table} SET path=?,directory=?,revision=?,size=?,mtime=?,'
                                     'visible=1,observed=? WHERE path=? AND revision=?',
                                     (destination, os.path.dirname(destination), revision, fingerprint['size'],
                                      fingerprint['mtime'], time.time_ns(), physical, original_revision))
            tombstone = self._db.execute('SELECT fingerprint FROM hidden_files WHERE path=? AND pending=0', (destination,)).fetchone()
            if tombstone and tombstone['fingerprint'] and json.loads(tombstone['fingerprint']) != fingerprint:
                self._db.execute('DELETE FROM hidden_aliases WHERE path=?', (destination,))
                self._db.execute('DELETE FROM hidden_files WHERE path=?', (destination,))
            aliases = self._invalidate_path(physical) + self._invalidate_path(destination)
            # Keep the renamed file visible while the authoritative folder scan catches up.
            for row in entries:
                if row['size'] == before['size'] and row['mtime'] == before['mtime']:
                    rel = Path(row['rel']).with_name(name).as_posix()
                    self._db.execute('INSERT OR REPLACE INTO entries VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                                     (row['root'], row['directory'], row['version'], name, rel, row['kind'],
                                      fingerprint['size'], fingerprint['mtime'], name.casefold(), row['identity'], None))
            for row in favorites:
                rel = Path(row['rel']).with_name(name).as_posix()
                self._db.execute('UPDATE OR REPLACE favorites SET rel=?,name=? WHERE profile=? AND root=? AND rel=?',
                                 (rel, name, row['profile'], row['root'], row['rel']))
            for row in metadata:
                if json.loads(row['fingerprint']) == before:
                    rel = Path(row['rel']).with_name(name).as_posix()
                    self._db.execute('INSERT OR REPLACE INTO media_metadata VALUES(?,?,?,?,?,?,?,?,?)',
                                     (row['root'], rel, fingerprint['size'], fingerprint['mtime'], json.dumps(fingerprint),
                                      row['duration'], row['status'], row['attempted'], row['error']))
            for rid, path, alias, directory in aliases:
                if (rid, directory) in self._jobs:
                    self._jobs[(rid, directory)]['refresh_after'] = True
                else:
                    self._schedule(Path(path), directory)
            if self.plugin_catalog.active:
                self.plugin_catalog.prune()
            self._condition.notify_all()

    def set_favorite(self, profile_id, root, relative, kind, name, enabled):
        self._register_roots([root])
        relative = _relative(relative)
        with self._lock, self._db:
            rid = root_id(root)
            relative = self._cached_directory(self._db, rid, relative) if kind == 'folder' else self._cached_file(rid, relative)
            if enabled:
                self._db.execute('INSERT OR REPLACE INTO favorites VALUES(?,?,?,?,?)', (str(profile_id), root_id(root), relative, kind, name))
            else:
                self._db.execute('DELETE FROM favorites WHERE profile=? AND root=? AND rel=?', (str(profile_id), root_id(root), relative))

    def favorites(self, profile_id, roots, *, excluded=None, page=1, page_size=100, file_type='all'):
        roots = self._register_roots(roots)
        excluded = excluded or {}
        with self._lock:
            clauses, params = [], []
            for root in roots:
                rid = root_id(root)
                extra, values = self._exclusion_sql(root, excluded.get(rid, ()))
                clauses.append('(' + ' AND '.join(['e.root=?', *extra]) + ')')
                params.extend([rid, *values])
            sql = ('FROM (SELECT fav.root,fav.rel,fav.kind,fav.name,i.size,i.mtime FROM favorites fav '
                   'LEFT JOIN entries i ON i.root=fav.root AND i.rel=fav.rel '
                   'AND i.version=(SELECT version FROM folders f WHERE f.root=i.root AND f.directory=i.directory) '
                   'WHERE fav.profile=?) e '
                   + self._metadata_join() + ' WHERE (' + (' OR '.join(clauses) or '0') + ')')
            result = self._page(sql, [str(profile_id), *params], page, page_size, file_type=file_type, include_duration=True)
            result.update(state='ready', refreshing=False, version=None, updated_at=None, error=None)
            return result

    def favorite_flags(self, profile_id, items):
        """Mark one bounded response page without reading media or all favorites."""
        if len(items) > 500:
            raise ValueError('Favorite lookup exceeds page limit')
        keys = [(item['root_id'], _relative(item['rel'])) for item in items]
        if not keys:
            return []
        with self._lock:
            clauses = ' OR '.join('(root=? AND rel=?)' for _ in keys)
            rows = self._db.execute('SELECT root,rel FROM favorites e WHERE profile=? AND (' + clauses + ') AND ' + self._visible_sql(), [str(profile_id), *(value for key in keys for value in key)]).fetchall()
            found = {(row['root'], row['rel']) for row in rows}
            return [key in found for key in keys]

    def metrics(self):
        with self._lock:
            return dict(self._counts, pending=len(self._pending), active=len(self._hosts), in_flight=len(self._jobs))

    def _refresh_libraries(self):
        try:
            configured = {(str(profile['id']), root_id(root)): (Path(root), tuple(map(str, profile['excluded'])))
                          for profile in self.profiles() for root in profile['roots']}
            for root, excluded in configured.values():
                self._exclusion_sql(root, excluded)
        except (OSError, UnicodeError, ValueError):
            logging.getLogger(__name__).warning('Unable to read library configuration; automatic indexing will retry.')
            return
        with self._condition:
            if self._closed:
                return
            with self._db:
                for row in self._db.execute('SELECT profile,root FROM crawls').fetchall():
                    identity = (row['profile'], row['root'])
                    if identity not in configured:
                        self._db.execute('DELETE FROM crawl_frontier WHERE profile=? AND root=?', identity)
                        self._db.execute('DELETE FROM crawls WHERE profile=? AND root=?', identity)
            roots = {identity[1] for identity in configured}
            for key, job in self._jobs.items():
                if key[0] not in roots:
                    job['expired'] = True
            for identity, (root, excluded) in configured.items():
                crawl = self._db.execute('SELECT relative,paused FROM crawls WHERE profile=? AND root=?', identity).fetchone()
                unfinished = self._db.execute("SELECT 1 FROM crawl_frontier WHERE profile=? AND root=? AND state IN ('pending','scanning') LIMIT 1", identity).fetchone()
                changed = self._automatic_libraries.get(identity) != (root, excluded)
                if changed or not crawl or crawl['relative'] or (not crawl['paused'] and not unfinished):
                    self.crawl_start(identity[0], root, excluded=excluded)
            self._automatic_libraries = configured

    def crawl_start(self, profile_id, root, relative='', excluded=(), *, refresh=False):
        relative = _relative(relative)
        rid = root_id(root)
        with self._condition, self._db:
            relative = self._cached_directory(self._db, rid, relative)
            previous = self._db.execute('SELECT relative,excluded FROM crawls WHERE profile=? AND root=?', (str(profile_id), rid)).fetchone()
            exclusions = json.dumps([str(value) for value in excluded])
            unfinished = self._db.execute("SELECT 1 FROM crawl_frontier WHERE profile=? AND root=? AND state IN ('pending','scanning') LIMIT 1", (str(profile_id), rid)).fetchone()
            if refresh or (previous and (previous['relative'] != relative or previous['excluded'] != exclusions or not unfinished)):
                self._db.execute('DELETE FROM crawl_frontier WHERE profile=? AND root=?', (str(profile_id), rid))
                self._db.execute('UPDATE folders SET updated=0 WHERE root=? AND (directory=? OR substr(directory,1,?)=?)', (rid, relative, len(relative) + 1 if relative else 0, relative + '/' if relative else ''))
            self._db.execute('INSERT OR REPLACE INTO crawls VALUES(?,?,?,?,?,0)', (str(profile_id), rid, os.path.abspath(root), relative, exclusions))
            self._db.execute("UPDATE crawl_frontier SET state='pending' WHERE profile=? AND root=? AND state='error'", (str(profile_id), rid))
            self._db.execute("INSERT OR IGNORE INTO crawl_frontier VALUES(?,?,?,'pending')", (str(profile_id), rid, relative))
        self._crawl_wake.set()
        return self.crawl_status(profile_id, [root])[0]

    def plugin_refresh(self, profile, root):
        with self._condition:
            statuses = self.crawl_status(profile['id'], [root])
            if statuses and (statuses[0]['paused'] or statuses[0]['running']):
                return statuses[0]
            return self.crawl_start(profile['id'], root, excluded=profile['excluded'], refresh=True)

    def crawl_pause(self, profile_id, root, paused=True):
        with self._lock, self._db:
            self._db.execute('UPDATE crawls SET paused=? WHERE profile=? AND root=?', (int(paused), str(profile_id), root_id(root)))
        self._crawl_wake.set()

    def crawl_status(self, profile_id, roots):
        result = []
        with self._lock:
            for root in roots:
                rid = root_id(root)
                crawl = self._db.execute('SELECT relative,paused FROM crawls WHERE profile=? AND root=?', (str(profile_id), rid)).fetchone()
                if not crawl:
                    continue
                states = dict(self._db.execute('SELECT state,count(*) FROM crawl_frontier WHERE profile=? AND root=? GROUP BY state', (str(profile_id), rid)).fetchall())
                pending, scanning = states.get('pending', 0), states.get('scanning', 0)
                result.append(dict(root_id=rid, relative=crawl['relative'], paused=bool(crawl['paused']), running=not bool(crawl['paused']) and bool(pending + scanning), completed=states.get('done', 0), pending=pending, scanning=scanning, errors=states.get('error', 0), automatic=self.profiles is not None))
        return result

    def _crawl_worker(self):
        while True:
            self._crawl_wake.wait(.1)
            self._crawl_wake.clear()
            if self.profiles is not None and time.monotonic() >= self._next_library_refresh:
                self._next_library_refresh = time.monotonic() + max(.1, self.ttl)
                self._refresh_libraries()
            # One coordinator shares the bounded scan queue and never enumerates files itself.
            with self._condition:
                if self._closed:
                    return
                busy = tuple({key[0] for key in self._jobs})
                available = ' AND c.root NOT IN (' + ','.join('?' for _ in busy) + ')' if busy else ''
                rows = self._db.execute("SELECT c.*,f.directory,f.state FROM crawls c JOIN crawl_frontier f ON c.profile=f.profile AND c.root=f.root WHERE c.paused=0 AND f.state IN ('pending','scanning')" + available + " ORDER BY (c.profile<? OR (c.profile=? AND c.root<=?)),c.profile,c.root,f.state DESC LIMIT 1", (*busy, self._crawl_after[0], *self._crawl_after)).fetchall()
                if not rows:
                    continue
                row = rows[0]
                self._crawl_after = (row['profile'], row['root'])
                key = row['root'], row['directory']
                identity = row['profile'], row['root'], row['directory']
                if key in self._jobs:
                    continue
                exclusions = json.loads(row['excluded'])
                extra, values = self._exclusion_sql(Path(row['path']), exclusions)
                allowed = self._db.execute('SELECT 1 FROM (SELECT ? AS rel) e WHERE ' + (' AND '.join(extra) or '1'), [row['directory'], *values]).fetchone()
                if not allowed:
                    with self._db:
                        self._db.execute('DELETE FROM crawl_frontier WHERE profile=? AND root=? AND directory=?', identity)
                    continue
                folder = self._db.execute('SELECT updated FROM folders WHERE root=? AND directory=?', key).fetchone()
                if row['state'] == 'pending' and (not folder or time.time() - folder['updated'] >= self.ttl):
                    self._errors.pop(key, None)
                    self._schedule(Path(row['path']), row['directory'], background=True)
                    if key in self._jobs:
                        with self._db:
                            self._db.execute("UPDATE crawl_frontier SET state='scanning' WHERE profile=? AND root=? AND directory=?", identity)
                    continue
                if key in self._errors or not folder:
                    with self._db:
                        self._db.execute("UPDATE crawl_frontier SET state='error' WHERE profile=? AND root=? AND directory=?", identity)
                    continue
                with self._db:
                    sql = "INSERT OR IGNORE INTO crawl_frontier SELECT ?,e.root,e.rel,'pending' FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version WHERE e.root=? AND e.directory=? AND e.kind='folder'"
                    sql += ' AND ' + self._visible_sql()
                    if extra:
                        sql += ' AND ' + ' AND '.join(extra)
                    self._db.execute(sql, [row['profile'], *key, *values])
                    self._db.execute("UPDATE crawl_frontier SET state='done' WHERE profile=? AND root=? AND directory=?", identity)

    def wait_for_idle(self, timeout=30):
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._jobs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._condition.wait(remaining)
            return True

    def close(self):
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._crawl_wake.set()
            self._pending.clear()
            self._condition.notify_all()
            self._db.close()
