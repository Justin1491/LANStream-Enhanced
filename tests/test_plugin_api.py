import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from directory_index import DirectoryIndex, root_id


class PluginCatalogRoutes(unittest.TestCase):
    def setUp(self):
        import app as server

        self.server = server
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        work = Path(self.temp.name)
        self.root = work / 'Media'
        self.other = work / 'Other'
        for root in (self.root / 'Private', self.other):
            root.mkdir(parents=True)
        (self.root / 'clip.mp4').write_bytes(b'clip')
        (self.root / 'still.png').write_bytes(b'image')
        (self.root / 'Private' / 'hidden.mp4').write_bytes(b'private')
        (self.other / 'other.mp4').write_bytes(b'other')
        self.config = work / 'config.txt'
        self.config.write_text(f'<fixture>\n{self.root}\n-/Private\n{self.other}\n', encoding='utf-8')
        self.database = work / 'cache' / 'index.sqlite3'
        self.index = DirectoryIndex(self.database, server.kind_for_suffix)
        self.addCleanup(self.index.close)
        for name, value in [('CONFIG_FILE', self.config), ('directory_index', self.index)]:
            patcher = patch.object(server, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = server.app.test_client()
        for root, relative in [(self.root, ''), (self.root, 'Private'), (self.other, '')]:
            self.index.listing(root, relative)
        self.assertTrue(self.index.wait_for_idle())

    def credential(self, *, refresh=False):
        from plugin_catalog import issue_token

        return issue_token(self.database, 'Fixture worker', 'fixture', [root_id(self.root)], refresh)

    def request(self, path, token, method='GET', **kwargs):
        return self.client.open('/api/plugins/v1' + path, method=method,
                                headers={'Authorization': 'Bearer ' + token}, **kwargs)

    def files(self, token, **query):
        response = self.request('/files', token, query_string=query)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def changes(self, token, cursor):
        response = self.request('/changes', token, query_string={'cursor': cursor})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def rescan(self, root=None, relative=''):
        self.index.listing(root or self.root, relative, refresh=True)
        self.assertTrue(self.index.wait_for_idle())

    def test_catalog_auth_scope_and_revocation(self):
        from plugin_catalog import issue_token, revoke_token

        path = '/api/plugins/v1/files'
        self.assertEqual(self.client.get(path).status_code, 401)
        self.client.post('/login', data={'password': 'fixture'})
        self.assertEqual(self.client.get(path).status_code, 401)
        identifier, token = self.credential()
        remote = {'REMOTE_ADDR': '192.0.2.42'}
        self.assertEqual(self.request('/files', token, environ_overrides=remote).status_code, 403)
        self.assertEqual(self.request('/files', token, base_url='https://lan.test',
                                      environ_overrides=remote).status_code, 200)
        self.client.get('/logout')
        self.assertEqual(self.client.get('/api/search', headers={'Authorization': 'Bearer ' + token}).status_code, 401)
        result = self.files(token, kind='video')
        self.assertEqual([item['rel'] for item in result['files']], ['clip.mp4'])
        self.assertNotIn(str(self.root), str(result))
        self.assertEqual(self.request('/files', token, query_string={'library': root_id(self.other)}).status_code, 404)
        self.assertEqual(self.request('/files/' + result['files'][0]['id'], token).get_json()['rel'], 'clip.mp4')
        self.config.write_text(self.config.read_text(encoding='utf-8') +
                               f'<full fixture>\n{self.root}\n', encoding='utf-8')
        _, full = issue_token(self.database, 'Full worker', 'full fixture', [root_id(self.root)])
        private = next(file for file in self.files(full)['files'] if file['rel'].startswith('Private/'))
        self.assertEqual(self.request('/files/' + private['id'], token).status_code, 404)
        self.assertTrue(revoke_token(self.database, identifier))
        self.assertEqual(self.request('/files', token).status_code, 401)

    def test_initial_pages_resume_with_changes_and_tags(self):
        from library_trash import fingerprint

        _, token = self.credential()
        first = self.files(token, limit=1)
        self.assertTrue(first['next_cursor'])
        (self.root / 'new.mp4').write_bytes(b'new')
        self.rescan()
        page = first
        files = {}
        while True:
            files.update((file['id'], file) for file in page['files'])
            if not page['next_cursor']:
                break
            page = self.files(token, limit=1, cursor=page['next_cursor'])
        data = self.changes(token, first['change_cursor'])
        self.assertEqual([event['file']['rel'] for event in data['changes']], ['new.mp4'])
        self.assertEqual(self.changes(token, first['change_cursor'])['changes'], data['changes'])
        new = data['changes'][0]['file']
        self.index.file_tags(self.root, new['rel'], fingerprint(self.root / new['rel']),
                             change=('Road Trip', True), observed=1)
        tagged = self.changes(token, data['next_cursor'])
        self.assertEqual(tagged['changes'][0]['file']['tags'], ['Road Trip'])
        self.assertEqual(tagged['changes'][0]['file']['revision'], new['revision'])
        identity = fingerprint(self.root / new['rel'])
        current = self.index.file_details(self.root, new['rel'], identity, True)
        metadata = dict(title='Road Trip', performers=['Avery Quinn'], studio='Ridgeway Films')
        self.index.file_details(self.root, new['rel'], identity, True,
                                change=dict(version=current['version'], metadata=metadata), observed=time.time_ns())
        updated = self.changes(token, tagged['next_cursor'])['changes'][0]['file']
        self.assertEqual(updated['metadata'], metadata)
        self.assertEqual(updated['revision'], new['revision'])
        self.assertTrue(files)

    def test_edits_renames_replacements_and_removed_subtrees(self):
        from library_trash import fingerprint

        _, token = self.credential()
        initial = self.files(token, kind='video')
        original = initial['files'][0]
        source = self.root / 'clip.mp4'
        source.write_bytes(b'edited clip')
        self.rescan()
        edited = self.changes(token, initial['change_cursor'])
        updated = edited['changes'][0]['file']
        self.assertEqual(updated['id'], original['id'])
        self.assertNotEqual(updated['revision'], original['revision'])

        before = fingerprint(source)
        target = self.root / 'renamed.mp4'
        source.rename(target)
        self.index.rename_file(self.root, source.name, target.name, before=before, fingerprint=fingerprint(target))
        self.assertTrue(self.index.wait_for_idle())
        renamed = self.changes(token, edited['next_cursor'])
        self.assertEqual(len(renamed['changes']), 1)
        self.assertEqual(renamed['changes'][0]['file']['id'], original['id'])
        self.assertEqual(renamed['changes'][0]['file']['revision'], updated['revision'])

        folder = self.root / 'Album'
        folder.mkdir()
        (folder / 'inside.mp4').write_bytes(b'inner')
        self.rescan(relative='Album')
        self.rescan()
        visible = self.files(token, kind='video')
        inside = next(file for file in visible['files'] if file['rel'] == 'Album/inside.mp4')
        (folder / 'inside.mp4').unlink()
        folder.rmdir()
        self.rescan()
        self.assertEqual(self.changes(token, visible['change_cursor'])['changes'],
                         [{'type': 'remove', 'id': inside['id']}])

        replacement = self.root / 'replacement.mp4'
        replacement.write_bytes(target.read_bytes())
        metadata = target.stat()
        os.utime(replacement, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        replacement.replace(target)
        self.rescan()
        changed = self.changes(token, renamed['next_cursor'])['changes']
        self.assertIn({'type': 'remove', 'id': original['id']}, changed)
        replaced = next(event['file'] for event in changed
                        if event['type'] == 'upsert' and event['file']['rel'] == target.name)
        self.assertNotEqual(replaced['id'], original['id'])

    def test_same_size_replacement_after_first_sync_changes_catalog(self):
        _, token = self.credential()
        initial = self.files(token, kind='video')
        original = initial['files'][0]
        source = self.root / original['rel']
        stamp = source.stat()
        replacement = self.root / 'replacement.tmp'
        replacement.write_bytes(b'next')
        os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        replacement.replace(source)
        self.rescan()
        events = self.changes(token, initial['change_cursor'])['changes']
        updated = next(event['file'] for event in events if event['type'] == 'upsert')
        self.assertNotEqual(updated['revision'], original['revision'])
        self.assertNotEqual(updated['id'], original['id'])
        self.assertIn({'type': 'remove', 'id': original['id']}, events)

    def test_legacy_snapshot_refreshes_unverified_revision_once(self):
        with self.index._lock, self.index._db:
            self.index._db.execute('UPDATE entries SET identity=NULL,stamp=NULL')
        _, token = self.credential()
        first = self.files(token, kind='video')
        self.rescan()
        changed = self.changes(token, first['change_cursor'])
        record = changed['changes'][0]['file']
        self.assertEqual(record['id'], first['files'][0]['id'])
        self.assertNotEqual(record['revision'], first['files'][0]['revision'])
        self.rescan()
        self.assertEqual(self.changes(token, changed['next_cursor'])['changes'], [])

    @unittest.skipUnless(os.name == 'nt', 'tests case aliases on a Windows volume')
    def test_directory_case_alias_and_legacy_duplicate_removals(self):
        folder = self.root / 'Album'
        folder.mkdir()
        if not (self.root / 'album').exists():
            self.skipTest('fixture volume distinguishes directory case')
        (folder / 'inside.mp4').touch()
        self.rescan(relative='album')
        self.rescan(relative='Album')
        self.rescan()
        rid = root_id(self.root)
        _, token = self.credential()

        def paths():
            return [item for item in self.files(token)['files'] if item['name'] == 'inside.mp4']

        original, = paths()
        self.assertEqual(original['rel'], 'Album/inside.mp4')
        for spelling in ('album', 'Album'):
            self.assertEqual(self.index.listing(self.root, spelling)['items'][0]['rel'], original['rel'])
            self.assertEqual(self.index.search([self.root], query='inside', scope_root=rid,
                                              scope_relative=spelling, recursive=False)['total'], 1)
        with self.index._lock, self.index._db as db:
            # An older cache indexed both spellings before the parent was refreshed.
            db.execute("INSERT INTO folders SELECT root,'album',version,updated FROM folders "
                       "WHERE root=? AND directory='Album'", (rid,))
            db.execute("INSERT INTO entries SELECT root,'album',version,name,'album/'||name,kind,size,"
                       "mtime,folded,identity,stamp FROM entries WHERE root=? AND directory='Album'", (rid,))
            db.execute("INSERT INTO plugin_files SELECT lower(hex(randomblob(16))),root,'album','album/inside.mp4',"
                       "kind,size,mtime,revision,identity,stamp,NULL,1 FROM plugin_files WHERE id=?", (original['id'],))
            db.execute("INSERT INTO favorites VALUES('viewer',?,'album/inside.mp4','video','inside.mp4')", (rid,))
            db.execute("INSERT INTO media_metadata VALUES(?,'album/inside.mp4',?,?, '{}',42,'ready',0,'')",
                       (rid, original['size'], original['mtime']))
        legacy = next(item for item in paths() if item['rel'].startswith('album/'))
        cursor = self.files(token)['change_cursor']
        self.rescan()
        self.assertEqual(paths(), [original])
        favorite, = self.index.favorites('viewer', [self.root])['items']
        self.assertEqual((favorite['rel'], favorite['duration']), ('Album/inside.mp4', 42))
        changes = self.changes(token, cursor)
        self.assertEqual(changes['changes'], [{'type': 'remove', 'id': legacy['id']}])
        (folder / 'inside.mp4').unlink()
        folder.rmdir()
        self.rescan()
        self.assertEqual(paths(), [])
        self.assertEqual(self.index.search([self.root], query='inside')['total'], 0)
        self.assertEqual(self.changes(token, changes['next_cursor'])['changes'],
                         [{'type': 'remove', 'id': original['id']}])

    def test_scope_changes_foreign_and_modified_cursors(self):
        _, token = self.credential()
        _, other = self.credential()
        cursor = self.files(token)['change_cursor']
        self.assertEqual(self.request('/changes', other, query_string={'cursor': cursor}).status_code, 409)
        self.assertEqual(self.request('/changes', token, query_string={'cursor': cursor + 'a'}).status_code, 409)
        self.config.write_text(f'<fixture>\n{self.root}\n-/Private\n-/clip.mp4\n', encoding='utf-8')
        self.assertEqual(self.request('/changes', token, query_string={'cursor': cursor}).status_code, 409)
        self.assertEqual([file['rel'] for file in self.files(token)['files']], ['still.png'])

    def test_offline_does_not_delete_records_and_restart_keeps_cursor(self):
        _, token = self.credential()
        initial = self.files(token)
        offline = self.root.with_name('Disconnected')
        self.root.rename(offline)
        self.rescan()
        self.assertEqual(self.changes(token, initial['change_cursor'])['changes'], [])
        offline.rename(self.root)
        self.index.close()
        reopened = DirectoryIndex(self.database, self.server.kind_for_suffix)
        self.addCleanup(reopened.close)
        with patch.object(self.server, 'directory_index', reopened):
            self.assertEqual(self.files(token)['files'], initial['files'])
            self.assertEqual(self.changes(token, initial['change_cursor'])['changes'], [])

    @unittest.skipUnless(os.name == 'nt', 'native Trash lifecycle is Windows-only')
    def test_trash_removal_and_restore_reuse_the_same_file_id(self):
        from library_trash import fingerprint

        _, token = self.credential()
        initial = self.files(token, kind='video')
        source = self.root / 'clip.mp4'
        saved = self.root.with_name('saved.mp4')
        identity = fingerprint(source)
        self.index.hide_file(self.root, source.name, fingerprint=identity, pending=True)
        source.rename(saved)
        self.index.hide_file(self.root, source.name, fingerprint=identity)
        removed = self.changes(token, initial['change_cursor'])
        self.assertEqual(removed['changes'], [{'type': 'remove', 'id': initial['files'][0]['id']}])
        saved.rename(source)
        self.assertEqual(identity, fingerprint(source))
        self.index.hide_file(self.root, source.name, False, fingerprint=identity)
        self.assertTrue(self.index.wait_for_idle())
        restored = self.changes(token, removed['next_cursor'])['changes']
        self.assertEqual(restored, [{'type': 'upsert', 'file': initial['files'][0]}])

    def test_refresh_is_scoped_deduplicated_and_respects_pause(self):
        _, basic = self.credential()
        _, token = self.credential(refresh=True)
        initial = self.files(token)
        library = root_id(self.root)
        self.assertEqual(self.request('/index/refresh', basic, 'POST', json={'library': library}).status_code, 403)
        self.assertEqual(self.request('/index/refresh', token, 'POST',
                                      json={'library': root_id(self.other)}).status_code, 404)
        self.assertEqual(self.request('/libraries', token).get_json()['libraries'][0]['id'], library)
        (self.root / 'new.mp4').write_bytes(b'new')
        entered, release = threading.Event(), threading.Event()
        scan = self.index._scan

        def held(job):
            entered.set()
            release.wait(5)
            scan(job)

        with patch.object(self.index, '_scan', held):
            try:
                response = self.request('/index/refresh', token, 'POST', json={'library': library})
                self.assertEqual(response.status_code, 202)
                self.assertTrue(entered.wait(5))
                duplicate = self.request('/index/refresh', token, 'POST', json={'library': library})
                self.assertEqual(duplicate.get_json()['job_id'], response.get_json()['job_id'])
            finally:
                release.set()
            deadline = time.monotonic() + 5
            while True:
                status = self.request('/index/jobs/' + library, token).get_json()['indexing']
                if not status['running']:
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.01)
        events = self.changes(token, initial['change_cursor'])['changes']
        self.assertEqual([event['file']['rel'] for event in events], ['new.mp4'])
        self.index.crawl_pause(self.server.profile_id_for_password('fixture'), self.root)
        self.assertEqual(self.request('/index/refresh', token, 'POST', json={'library': library}).status_code, 409)

    def test_changes_are_paged_and_compaction_requires_a_full_sync(self):
        _, token = self.credential()
        start = self.files(token, kind='video')['change_cursor']
        for number in range(3):
            (self.root / f'clip{number}.mp4').touch()
        self.rescan()
        cursor, seen = start, []
        while True:
            page = self.request('/changes', token, query_string={'cursor': cursor, 'limit': 1}).get_json()
            self.assertLessEqual(len(page['changes']), 1)
            seen.extend(event['file']['rel'] for event in page['changes'])
            cursor = page['next_cursor']
            if not page['has_more']:
                break
        self.assertCountEqual(seen, ['clip0.mp4', 'clip1.mp4', 'clip2.mp4'])
        with patch('plugin_catalog.CHANGE_LIMIT', 1):
            self.rescan()
        response = self.request('/changes', token, query_string={'cursor': start})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()['code'], 'resync_required')
