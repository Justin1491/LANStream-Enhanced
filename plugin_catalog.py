"""Durable catalog records and change log for the plugin API."""

import argparse
from contextlib import closing
from getpass import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3


TOKEN_TABLE = """CREATE TABLE IF NOT EXISTS plugin_tokens (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, verifier TEXT NOT NULL,
    profile TEXT NOT NULL, libraries TEXT NOT NULL, refresh INTEGER NOT NULL)"""
CHANGE_LIMIT = 250_000


def token_digest(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def issue_token(database, name, password, libraries, refresh=False):
    identifier = secrets.token_hex(16)
    token = f'ls1_{identifier}.{secrets.token_urlsafe(32)}'
    Path(database).parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database, timeout=5)) as db, db:
        db.execute(TOKEN_TABLE)
        db.execute('INSERT INTO plugin_tokens VALUES(?,?,?,?,?,?)',
                   (identifier, name, token_digest(token), token_digest(password),
                    json.dumps(sorted(set(libraries))), int(refresh)))
    return identifier, token


def revoke_token(database, identifier):
    with closing(sqlite3.connect(database, timeout=5)) as db, db:
        db.execute(TOKEN_TABLE)
        return db.execute('DELETE FROM plugin_tokens WHERE id=?', (identifier,)).rowcount == 1


def observation(metadata):
    # Use directory enumeration metadata. Opening every file would add a network round trip on SMB.
    birth = getattr(metadata, 'st_birthtime_ns', None)
    inode = (metadata.st_dev, metadata.st_ino) if metadata.st_ino else None
    identity = json.dumps([inode, (birth or metadata.st_ctime_ns) if os.name == 'nt' else birth])
    stamp = str(metadata.st_mtime_ns) if os.name == 'nt' else f'{metadata.st_mtime_ns}:{metadata.st_ctime_ns}'
    return identity, stamp


class PluginCatalog:
    """The directory index owns the connection, transaction, and lock."""

    def __init__(self, db):
        self.db = db
        db.execute(TOKEN_TABLE)
        db.executescript('''
            CREATE TABLE IF NOT EXISTS plugin_catalog_state (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), signing_key TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS plugin_files (
                id TEXT PRIMARY KEY, root TEXT NOT NULL, directory TEXT NOT NULL, rel TEXT NOT NULL,
                kind TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, revision TEXT NOT NULL,
                identity TEXT, stamp TEXT, restore_key TEXT, visible INTEGER NOT NULL);
            CREATE UNIQUE INDEX IF NOT EXISTS plugin_file_path ON plugin_files(root,rel) WHERE visible=1;
            CREATE INDEX IF NOT EXISTS plugin_file_folded_path ON plugin_files(root,casefold(rel)) WHERE visible=1;
            CREATE INDEX IF NOT EXISTS plugin_file_folder ON plugin_files(root,directory,visible);
            CREATE INDEX IF NOT EXISTS plugin_file_library ON plugin_files(root,id) WHERE visible=1;
            CREATE INDEX IF NOT EXISTS plugin_file_restore ON plugin_files(root,rel,restore_key)
                WHERE visible=0;
            CREATE TABLE IF NOT EXISTS plugin_changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT NOT NULL, root TEXT NOT NULL,
                kind TEXT NOT NULL, old_rel TEXT, new_rel TEXT);
            CREATE INDEX IF NOT EXISTS plugin_changes_library ON plugin_changes(root,seq);
            CREATE TRIGGER IF NOT EXISTS plugin_file_added AFTER INSERT ON plugin_files WHEN new.visible=1
            BEGIN
                INSERT INTO plugin_changes(file_id,root,kind,new_rel) VALUES(new.id,new.root,new.kind,new.rel);
            END;
            CREATE TRIGGER IF NOT EXISTS plugin_file_updated AFTER UPDATE ON plugin_files
            WHEN old.visible<>new.visible OR (new.visible=1 AND (old.rel<>new.rel OR old.revision<>new.revision))
            BEGIN
                INSERT INTO plugin_changes(file_id,root,kind,old_rel,new_rel)
                VALUES(new.id,new.root,new.kind,CASE WHEN old.visible=1 THEN old.rel END,
                       CASE WHEN new.visible=1 THEN new.rel END);
            END;
            CREATE TRIGGER IF NOT EXISTS plugin_file_removed AFTER DELETE ON plugin_files WHEN old.visible=1
            BEGIN
                INSERT INTO plugin_changes(file_id,root,kind,old_rel) VALUES(old.id,old.root,old.kind,old.rel);
            END;
        ''')
        row = db.execute('SELECT signing_key FROM plugin_catalog_state').fetchone()
        self.signing_key = row['signing_key'] if row else None

    @property
    def active(self):
        return self.signing_key is not None

    def enable(self, visible_sql):
        if not self.active:
            key = secrets.token_hex(32)
            with self.db:
                self.db.execute('INSERT INTO plugin_catalog_state VALUES (1,?)', (key,))
                self.db.execute('''
                    INSERT INTO plugin_files(id,root,directory,rel,kind,size,mtime,revision,visible,identity,stamp)
                    SELECT lower(hex(randomblob(16))),e.root,e.directory,e.rel,e.kind,e.size,e.mtime,
                           lower(hex(randomblob(16))),1,e.identity,e.stamp
                    FROM entries e JOIN folders f ON e.root=f.root AND e.directory=f.directory AND e.version=f.version
                    WHERE e.kind<>'folder' AND ''' + visible_sql)
                self.prune()
            self.signing_key = key
        return self.signing_key

    def prune(self):
        self.db.execute('DELETE FROM plugin_changes WHERE seq <= (SELECT max(seq)-? FROM plugin_changes)',
                        (CHANGE_LIMIT,))

    def bounds(self):
        return self.db.execute('SELECT coalesce((SELECT min(seq)-1 FROM plugin_changes),0),'
                               'coalesce((SELECT max(seq) FROM plugin_changes),0)').fetchone()

    def credential(self, token):
        identifier = token.partition('.')[0].removeprefix('ls1_')
        row = self.db.execute('SELECT * FROM plugin_tokens WHERE id=?', (identifier,)).fetchone()
        if row and secrets.compare_digest(row['verifier'], token_digest(token)):
            return dict(row)
        return None

    def restore_paths(self, root, directory):
        return {row['rel'] for row in self.db.execute(
            'SELECT rel FROM plugin_files WHERE root=? AND directory=? AND visible=0', (root, directory))}

    def publish(self, root, directory, version, restore_keys):
        old = {row['rel']: row for row in self.db.execute(
            'SELECT * FROM plugin_files WHERE root=? AND directory=? AND visible=1', (root, directory))}
        removed = []
        inserted = []
        updated = []
        restored = []
        learned = []
        for row in self.db.execute('SELECT rel,kind,size,mtime,identity,stamp FROM entries '
                                   "WHERE root=? AND directory=? AND version=? AND kind<>'folder'",
                                   (root, directory, version)):
            rel, kind, size, mtime, identity, stamp = row
            previous = old.pop(rel, None)
            if previous and (previous['kind'] != kind or
                             previous['identity'] and identity and previous['identity'] != identity):
                removed.append((previous['id'],))
                previous = None
            if previous is None:
                restore_key = restore_keys.get(rel)
                saved = restore_key and self.db.execute(
                    'SELECT id FROM plugin_files WHERE root=? AND rel=? AND restore_key=? AND visible=0 LIMIT 1',
                    (root, rel, restore_key)).fetchone()
                if saved:
                    restored.append((identity, stamp, saved['id']))
                else:
                    inserted.append((root, directory, rel, kind, size, mtime, identity, stamp))
            elif (previous['size'] != size or previous['mtime'] != mtime or (identity and previous['identity'] is None)
                  or (previous['stamp'] and stamp and previous['stamp'] != stamp)):
                updated.append((size, mtime, identity, stamp, previous['id']))
            elif identity is not None and previous['stamp'] is None:
                learned.append((identity, stamp, previous['id']))
        removed.extend((row['id'],) for row in old.values())
        self.db.executemany('DELETE FROM plugin_files WHERE id=?', removed)
        self.db.executemany('UPDATE plugin_files SET size=?,mtime=?,identity=?,stamp=?,'
                            'revision=lower(hex(randomblob(16))) WHERE id=?', updated)
        self.db.executemany('UPDATE plugin_files SET identity=?,stamp=? WHERE id=?', learned)
        self.db.executemany('UPDATE plugin_files SET identity=?,stamp=?,restore_key=NULL,visible=1 WHERE id=?', restored)
        self.db.executemany('''
            INSERT INTO plugin_files(id,root,directory,rel,kind,size,mtime,revision,identity,stamp,visible)
            VALUES(lower(hex(randomblob(16))),?,?,?,?,?,?,lower(hex(randomblob(16))),?,?,1)
        ''', inserted)
        self.prune()

    def drop_subtree(self, root, relative):
        prefix = relative + '/'
        self.db.execute('DELETE FROM plugin_files WHERE visible=1 AND ((root=? AND directory=?) '
                        'OR (root=? AND directory>=? AND directory<?))', (root, relative, root, prefix, relative + '0'))

    def relocate_hidden(self, root, alias, directory):
        self.db.execute('UPDATE plugin_files SET directory=?||substr(directory,?),rel=?||substr(rel,?) '
                        'WHERE visible=0 AND root=? AND (directory=? OR (directory>=? AND directory<?))',
                        (directory, len(alias) + 1, directory, len(alias) + 1, root, alias, alias + '/', alias + '0'))

    def _at_path(self, root, root_path, relative, physical):
        return self.db.execute(
            'SELECT id,rel,size,mtime FROM plugin_files WHERE root=? AND visible=1 '
            'AND casefold(rel)=? AND path_key(?,rel)=?', (root, relative.casefold(), root_path, physical)).fetchone()

    def hide(self, root, root_path, relative, physical, restore_key, fingerprint):
        previous = self._at_path(root, root_path, relative, physical)
        if previous:
            if (restore_key and previous['size'] == fingerprint['size'] and
                    previous['mtime'] == fingerprint['mtime']):
                self.db.execute('UPDATE plugin_files SET visible=0,restore_key=? WHERE id=?',
                                (restore_key, previous['id']))
            else:
                self.db.execute('DELETE FROM plugin_files WHERE id=?', (previous['id'],))

    def purge(self, root, root_path, relative, physical, restore_key):
        self.db.execute('DELETE FROM plugin_files WHERE root=? AND visible=0 AND restore_key=? '
                        'AND casefold(rel)=? AND path_key(?,rel)=?',
                        (root, restore_key, relative.casefold(), root_path, physical))

    def rename(self, root, root_path, relative, physical, name, before):
        previous = self._at_path(root, root_path, relative, physical)
        target = relative.rpartition('/')[0]
        target = '/'.join(filter(None, (target, name)))
        destination = os.path.normcase(os.path.abspath(Path(root_path) / target))
        if destination != physical:
            conflict = self._at_path(root, root_path, target, destination)
            if conflict:
                self.db.execute('DELETE FROM plugin_files WHERE id=?', (conflict['id'],))
        if previous:
            if previous['size'] == before['size'] and previous['mtime'] == before['mtime']:
                rel = Path(previous['rel']).with_name(name).as_posix()
                self.db.execute('UPDATE plugin_files SET rel=?,stamp=NULL WHERE id=?', (rel, previous['id']))
            else:
                self.db.execute('DELETE FROM plugin_files WHERE id=?', (previous['id'],))

    def annotations_changed(self, root, root_path, relative, physical):
        row = self._at_path(root, root_path, relative, physical)
        if row:
            self.db.execute('INSERT INTO plugin_changes(file_id,root,kind,new_rel) '
                            'SELECT id,root,kind,rel FROM plugin_files WHERE id=?', (row['id'],))

    @staticmethod
    def _scope_where(libraries, kind, columns):
        roots, params = [], []
        for root, prefixes in libraries.items():
            params.append(root)
            visible = []
            for column in columns:
                clauses = [f'{column} IS NOT NULL', f'NOT reserved_path({column})']
                for value in prefixes:
                    folded = value.casefold()
                    prefix = folded + '/'
                    clauses.append(f'casefold({column})<>? AND substr(casefold({column}),1,?)<>?')
                    params.extend((folded, len(prefix), prefix))
                visible.append('(' + ' AND '.join(clauses) + ')')
            roots.append('(root=? AND (' + ' OR '.join(visible) + '))')
        where = '(' + (' OR '.join(roots) or '0') + ')'
        if kind:
            where += ' AND kind=?'
            params.append(kind)
        return where, params

    def files(self, libraries, kind, *, after='', limit=100, identifiers=None):
        where, params = self._scope_where(libraries, kind, ('rel',))
        if identifiers is not None:
            if not identifiers:
                return []
            where += ' AND id IN (' + ','.join('?' for _ in identifiers) + ')'
            params.extend(identifiers)
        return self.db.execute('SELECT id,root AS root_id,rel,kind,size,mtime,revision FROM plugin_files '
                               'WHERE visible=1 AND ' + where + ' AND id>? ORDER BY id LIMIT ?',
                               (*params, after, limit)).fetchall()

    def changes(self, libraries, kind, after, limit):
        where, params = self._scope_where(libraries, kind, ('old_rel', 'new_rel'))
        return self.db.execute('SELECT seq,file_id FROM plugin_changes WHERE seq>? AND ' + where
                               + ' ORDER BY seq LIMIT ?', (after, *params, limit)).fetchall()


def main():
    from directory_index import root_id

    parser = argparse.ArgumentParser(description='Manage local LANStream plugin credentials')
    parser.add_argument('--cache-dir', type=Path, default=Path(os.environ.get('LANSTREAM_CACHE_DIR',
                        str(Path(__file__).resolve().parent / 'cache'))))
    commands = parser.add_subparsers(dest='action', required=True)
    issue = commands.add_parser('issue', help='Issue a catalog bearer token')
    issue.add_argument('name')
    issue.add_argument('--library', type=Path, action='append', required=True)
    issue.add_argument('--allow-refresh', action='store_true')
    revoke = commands.add_parser('revoke', help='Revoke a token by ID')
    revoke.add_argument('id')
    arguments = parser.parse_args()
    database = arguments.cache_dir / 'index.sqlite3'
    if arguments.action == 'revoke':
        if not database.is_file() or not revoke_token(database, arguments.id):
            parser.error('Token ID was not found')
        print('Token revoked.')
        return
    if any(not path.is_absolute() for path in arguments.library):
        parser.error('Use the absolute library paths configured for this profile')
    password = getpass('LANStream profile password (empty for passwordless mode): ')
    identifier, token = issue_token(database, arguments.name, password,
                                    [root_id(path) for path in arguments.library], arguments.allow_refresh)
    print(f'Token ID: {identifier}\nBearer token (shown once): {token}')


if __name__ == '__main__':
    main()
