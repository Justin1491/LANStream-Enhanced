import os
import sys
import subprocess
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from directory_index import DirectoryIndex, root_id


class DirectoryIndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'media'
        self.root.mkdir()
        self.db = Path(self.tmp.name) / 'index.sqlite3'
        self.index = DirectoryIndex(self.db, lambda suffix: 'video' if suffix == '.mp4' else None)

    def tearDown(self):
        self.index.close()
        self.tmp.cleanup()

    def ready(self, relative='', **kwargs):
        self.index.listing(self.root, relative, **kwargs)
        self.assertTrue(self.index.wait_for_idle())
        return self.index.listing(self.root, relative, **kwargs)

    def test_empty_one_and_hundred(self):
        self.assertEqual(self.ready()['total'], 0)
        for n in range(100):
            (self.root / f'file{n}.mp4').touch()
        self.index.listing(self.root, refresh=True)
        self.assertTrue(self.index.wait_for_idle())
        self.assertEqual(self.index.listing(self.root)['total'], 100)
        self.assertEqual(len(self.index.listing(self.root, page_size=1)['items']), 1)

    def test_unmatched_annotations_search_uses_independent_snapshot(self):
        (self.root / 'movie.mp4').touch()
        self.ready()
        from directory_index import file_fingerprint
        fingerprint = file_fingerprint((self.root / 'movie.mp4').stat())
        initial = self.index.file_details(self.root, 'movie.mp4', fingerprint, True)
        self.index.file_details(self.root, 'movie.mp4', fingerprint, True, observed=time.time_ns(),
                                change=dict(version=initial['version'], tags=['Travel'],
                                            metadata=dict(title='Holiday', studio='', performers=[])))
        entered, release = threading.Event(), threading.Event()
        page = self.index._page

        def held_page(sql, *args, **kwargs):
            self.assertNotIn('FROM file_tags', sql)
            self.assertNotIn('FROM video_details', sql)
            self.assertIsNot(kwargs['db'], self.index._db)
            entered.set()
            release.wait(5)
            return page(sql, *args, **kwargs)

        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(self.index, '_page', side_effect=held_page):
            search = pool.submit(self.index.search, [self.root], query='movie', field='all')
            try:
                self.assertTrue(entered.wait(3))
                pool.submit(self.index.set_favorite, 'fixture', self.root, 'movie.mp4',
                            'video', 'movie.mp4', True).result(timeout=2)
            finally:
                release.set()
            self.assertEqual(search.result()['total'], 1)
        for field in ('title', 'tag', 'performer', 'studio'):
            self.assertEqual(self.index.search([self.root], query='movie', field=field)['total'], 0)

    def test_old_snapshot_acquires_identity_columns_without_rescanning(self):
        database = Path(self.tmp.name) / 'legacy.sqlite'
        rid = root_id(self.root)
        with closing(sqlite3.connect(database)) as db, db:
            db.executescript('''
                PRAGMA user_version=1;
                CREATE TABLE entries(root TEXT,directory TEXT,version TEXT,name TEXT,rel TEXT,
                    kind TEXT,size INTEGER,mtime REAL,folded TEXT, PRIMARY KEY(root,directory,version,name));
                CREATE TABLE folders(root TEXT,directory TEXT,version TEXT,updated REAL,PRIMARY KEY(root,directory));
            ''')
            db.execute('INSERT INTO folders VALUES(?,?,?,?)', (rid, '', 'saved', time.time()))
            db.execute('INSERT INTO entries VALUES(?,?,?,?,?,?,?,?,?)',
                       (rid, '', 'saved', 'movie.mp4', 'movie.mp4', 'video', 4, 1, 'movie.mp4'))
        with closing(DirectoryIndex(database, lambda suffix: 'video')) as legacy:
            self.assertEqual(legacy.listing(self.root)['items'][0]['rel'], 'movie.mp4')
            self.assertEqual(legacy.metrics()['scans_started'], 0)
            with legacy._lock:
                legacy.plugin_catalog.enable(legacy._visible_sql())
                record, = legacy.plugin_catalog.files({rid: ()}, 'video')
            self.assertEqual(record['rel'], 'movie.mp4')

    def test_thumbnail_sources_cover_folder_in_batches_without_crawling_or_exclusions(self):
        for number in range(205):
            (self.root / f'clip-{number:03}.mp4').touch()
        (self.root / 'nested').mkdir()
        (self.root / 'nested' / 'child.mp4').touch()
        self.ready()
        self.ready('nested')
        with patch('directory_index.os.scandir', side_effect=AssertionError('Preparation rescanned media')):
            sources = list(self.index.thumbnail_sources(self.root, excluded=('clip-001.mp4',)))
        self.assertEqual(len(sources), 204)
        self.assertNotIn('clip-001.mp4', sources)
        self.assertNotIn('nested/child.mp4', sources)
        self.assertEqual(len(set(sources)), 204)

    def test_page_is_clamped_when_refresh_removes_last_page(self):
        for name in ('one.mp4', 'two.mp4'):
            (self.root / name).touch()
        self.ready(page_size=1)
        (self.root / 'two.mp4').unlink()
        self.index.listing(self.root, refresh=True)
        self.index.wait_for_idle()
        result = self.index.listing(self.root, page=2, page_size=1)
        self.assertEqual(result['page'], 1)
        self.assertEqual(len(result['items']), 1)

    def test_natural_unicode_sort_filter_and_exclusion(self):
        for name in ['item10.mp4', 'item2.mp4', 'ÉCOLE.mp4', 'STRASSE.mp4']:
            (self.root / name).touch()
        (self.root / 'zfolder').mkdir()
        result = self.ready(page_size=2)
        self.assertEqual([x['name'] for x in result['items']], ['zfolder', 'item2.mp4'])
        self.assertEqual(self.index.listing(self.root, query='école')['total'], 1)
        self.assertEqual(self.index.listing(self.root, query='straße')['total'], 1)
        result = self.index.listing(self.root, excluded=(self.root / 'zfolder',), page_size=1)
        self.assertEqual(result['total'], 4)
        self.assertEqual(result['items'][0]['name'], 'item2.mp4')
        self.assertEqual(self.index.listing(self.root, excluded=(self.root.parent,))['total'], 0)

    def test_no_filesystem_on_warm_request(self):
        self.ready()
        with patch('directory_index.os.scandir', side_effect=AssertionError('request scanned')):
            self.assertEqual(self.index.listing(self.root)['state'], 'ready')

    def test_validation(self):
        for relative in ['../x', '/x', 'C:/x', '\\\\host\\share', 'a\\b', 'a/../b', 'a:b', 'CON', 'a/NUL.txt', 'LPT1', 'x.', 'x ']:
            with self.subTest(relative=relative), self.assertRaises(ValueError):
                self.index.listing(self.root, relative)

    def test_persistence_favorites_and_search(self):
        (self.root / 'nested').mkdir()
        (self.root / 'nested' / 'Straße.mp4').touch()
        self.ready('nested')
        self.index.set_favorite('p', self.root, 'nested/Straße.mp4', 'video', 'Straße.mp4', True)
        self.index.close()
        self.index = DirectoryIndex(self.db, lambda suffix: 'video')
        result = self.index.search([self.root], query='STRASSE')
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['parent'], 'nested')
        self.assertEqual(self.index.favorites('p', [Path('/unrelated'), self.root])['total'], 1)
        self.assertEqual(self.index.favorites('other', [self.root])['total'], 0)
        self.assertEqual(self.index.favorites('p', [self.root], excluded={root_id(self.root): ('nested',)})['total'], 0)
        self.assertEqual(self.index.favorite_flags('p', result['items']), [True])
        self.assertEqual(self.index.favorite_flags('other', result['items']), [False])
        excluded = self.index.search([self.root], query='', excluded={root_id(self.root): ('nested',)})
        self.assertEqual(excluded['coverage'][0]['folders'], 0)

    def test_favorites_reuse_current_indexed_metadata_and_invalidate_changed_duration(self):
        path = self.root / 'clip.mp4'
        path.write_bytes(b'video')
        indexed = self.ready()['items'][0]
        info = path.stat()
        fingerprint = {key: getattr(info, 'st_' + key) for key in ('size', 'mtime', 'mtime_ns', 'ctime_ns', 'ino', 'dev')}
        self.assertTrue(self.index.save_duration(self.root, 'clip.mp4', fingerprint, 12.5))
        self.index.set_favorite('p', self.root, 'clip.mp4', 'video', 'clip.mp4', True)
        item = self.index.favorites('p', [self.root])['items'][0]
        self.assertEqual((item['size'], item['mtime'], item['duration'], item['metadata_status']),
                         (5, indexed['mtime'], 12.5, 'ready'))
        path.write_bytes(b'replacement')
        self.ready(refresh=True)
        item = self.index.favorites('p', [self.root])['items'][0]
        self.assertEqual(item['size'], 11)
        self.assertIsNone(item['duration'])
        self.assertEqual(item['metadata_status'], 'missing')

    def test_favorites_preserve_unknown_and_offline_items_without_filesystem_io(self):
        (self.root / 'cached.mp4').write_bytes(b'cached')
        indexed = self.ready()['items'][0]
        for name in ('cached.mp4', 'unknown.mp4'):
            self.index.set_favorite('p', self.root, name, 'video', name, True)
        with patch('directory_index.os.scandir', side_effect=OSError('offline')):
            self.index.listing(self.root, refresh=True)
            self.assertTrue(self.index.wait_for_idle())
        with patch('directory_index.os.scandir', side_effect=AssertionError('Favorites scanned media')), \
             patch.object(Path, 'stat', side_effect=AssertionError('Favorites statted media')):
            result = self.index.favorites('p', [self.root])
        self.assertEqual(result['total'], 2)
        cached, unknown = result['items']
        self.assertEqual((cached['size'], cached['mtime']), (6, indexed['mtime']))
        self.assertEqual((unknown['size'], unknown['mtime'], unknown['duration']), (None, None, None))
        self.assertEqual(unknown['metadata_status'], 'missing')

    def test_favorite_metadata_preserves_profile_root_exclusion_type_and_page_boundaries(self):
        other = self.root.parent / 'other'
        other.mkdir()
        (other / 'clip.mp4').write_bytes(b'other root')
        self.index.listing(other)
        self.assertTrue(self.index.wait_for_idle())
        for name, kind in (('clip.mp4', 'video'), ('excluded.mp4', 'video'), ('picture.jpg', 'image')):
            self.index.set_favorite('p', self.root, name, kind, name, True)
        self.index.set_favorite('p', other, 'clip.mp4', 'video', 'clip.mp4', True)
        self.index.set_favorite('other', self.root, 'private.mp4', 'video', 'private.mp4', True)
        result = self.index.favorites('p', [self.root], excluded={root_id(self.root): ('excluded.mp4',)},
                                      file_type='videos', page=9, page_size=1)
        self.assertEqual((result['total'], result['page'], result['pages']), (1, 1, 1))
        self.assertEqual(result['items'][0]['rel'], 'clip.mp4')
        self.assertIsNone(result['items'][0]['size'])
        result = self.index.favorites('p', [other])
        self.assertEqual((result['total'], result['items'][0]['size']), (1, 10))
        self.assertEqual(self.index.favorites('p', [])['total'], 0)

    def test_offline_retains_snapshot(self):
        (self.root / 'one.mp4').touch()
        initial = self.ready()
        with patch('directory_index.os.scandir', side_effect=OSError('private secret path')):
            self.index.listing(self.root, refresh=True)
            self.assertTrue(self.index.wait_for_idle())
        result = self.index.listing(self.root)
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['version'], initial['version'])
        self.assertEqual(result['state'], 'offline')
        self.assertNotIn('secret', result['error'])

    def test_deduplicates_and_timeout_is_bounded(self):
        gate = threading.Event()
        real_scandir = os.scandir
        def slow(path):
            gate.wait(2)
            return real_scandir(path)
        self.index.scan_timeout = .05
        with patch('directory_index.os.scandir', side_effect=slow):
            start = time.monotonic()
            for _ in range(20):
                self.index.listing(self.root)
            self.assertLess(time.monotonic() - start, .5)
            time.sleep(.1)
            self.assertEqual(self.index.metrics()['scans_started'], 1)
            self.assertEqual(self.index.listing(self.root)['state'], 'error')
            gate.set()
            self.assertTrue(self.index.wait_for_idle())

    def test_symlink_skip(self):
        outside = Path(self.tmp.name) / 'outside'
        outside.mkdir()
        (outside / 'secret.mp4').touch()
        try:
            (self.root / 'link').symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('symlink permission unavailable')
        self.assertEqual(self.ready()['total'], 0)
        self.assertEqual(self.ready('link')['state'], 'error')

    def stream_listing(self, count):
        class Stream:
            def __enter__(self):
                return (SimpleNamespace(name=f'video{n}.mp4', is_symlink=lambda: False,
                        stat=lambda **kw: SimpleNamespace(st_mode=0o100644, st_size=10, st_mtime=1,
                            st_ino=0, st_mtime_ns=10**9, st_ctime_ns=10**9))
                        for n in range(count))

            def __exit__(self, *args):
                pass

        with patch('directory_index.os.scandir', return_value=Stream()):
            self.index.listing(self.root)
            self.assertTrue(self.index.wait_for_idle())

    def test_first_name_page_does_not_sort_the_whole_folder(self):
        from directory_index import _natural

        self.stream_listing(1000)
        with patch('directory_index._natural', wraps=_natural) as keys:
            result = self.index.listing(self.root, page_size=10)
        self.assertEqual([x['name'] for x in result['items']], [f'video{n}.mp4' for n in range(10)])
        self.assertLess(keys.call_count, 1000)

    def test_streams_25969_entries_and_filters_before_paging(self):
        self.stream_listing(25969)
        result = self.index.listing(self.root, page=260)
        self.assertEqual(result['total'], 25969)
        self.assertEqual(len(result['items']), 69)
        result = self.index.listing(self.root, query='video25968', page_size=1)
        self.assertEqual(result['total'], 1)
        self.assertEqual(result['items'][0]['name'], 'video25968.mp4')

    def test_streams_hundred_thousand_entries_into_bounded_pages(self):
        self.stream_listing(100000)
        result = self.index.listing(self.root, page=1000)
        self.assertEqual(result['total'], 100000)
        self.assertEqual(len(result['items']), 100)
        self.assertEqual(result['items'][-1]['name'], 'video99999.mp4')

    def test_corrupt_or_unknown_schema_fails_without_deleting_data(self):
        broken = Path(self.tmp.name) / 'broken.sqlite3'
        broken.write_bytes(b'not a database; preserve this file')
        with self.assertRaises(sqlite3.DatabaseError):
            DirectoryIndex(broken, lambda suffix: None)
        self.assertEqual(broken.read_bytes(), b'not a database; preserve this file')
        future = Path(self.tmp.name) / 'future.sqlite3'
        with closing(sqlite3.connect(future)) as connection:
            connection.execute('PRAGMA user_version=99')
        with self.assertRaises(ValueError):
            DirectoryIndex(future, lambda suffix: None)
        with closing(sqlite3.connect(future)) as connection:
            self.assertEqual(connection.execute('PRAGMA user_version').fetchone()[0], 99)

    def test_failed_partial_snapshot_never_replaces_last_good(self):
        (self.root / 'original.mp4').touch()
        original = self.ready()
        class BrokenStream:
            def __enter__(self):
                def entries():
                    for n in range(257):
                        yield SimpleNamespace(name=f'new{n}.mp4', is_symlink=lambda: False,
                            stat=lambda **kw: SimpleNamespace(st_mode=0o100644, st_size=1, st_mtime=1,
                                st_ino=0, st_mtime_ns=10**9, st_ctime_ns=10**9))
                    raise OSError('interrupted')
                return entries()
            def __exit__(self, *args):
                pass
        with patch('directory_index.os.scandir', return_value=BrokenStream()):
            self.index.listing(self.root, refresh=True)
            self.assertTrue(self.index.wait_for_idle())
        result = self.index.listing(self.root)
        self.assertEqual(result['version'], original['version'])
        self.assertEqual(result['total'], 1)

    def test_stale_queues_refresh_and_size_sort_uses_whole_folder(self):
        for n in range(4):
            (self.root / f'{n}.mp4').write_bytes(b'x' * n)
        self.ready()
        result = self.index.listing(self.root, sort='size', descending=True, page_size=1)
        self.assertEqual(result['items'][0]['size'], 3)
        self.index.ttl = -1
        result = self.index.listing(self.root)
        self.assertEqual(result['state'], 'stale')
        self.assertTrue(result['refreshing'])
        self.assertTrue(self.index.wait_for_idle())

    def test_host_queue_does_not_block_other_host(self):
        other_same_host = Path(self.tmp.name) / 'media2'
        other_host = Path(self.tmp.name) / 'backup'
        other_same_host.mkdir()
        other_host.mkdir()
        self.index._host = lambda root: root.name[0]
        gate, started, other_started, same_started = threading.Event(), threading.Event(), threading.Event(), threading.Event()
        real_scandir = os.scandir
        def controlled(path):
            if path == self.root:
                started.set()
                gate.wait(2)
            elif path == other_host:
                other_started.set()
            elif path == other_same_host:
                same_started.set()
            return real_scandir(path)
        with patch('directory_index.os.scandir', side_effect=controlled):
            self.index.listing(self.root)
            self.assertTrue(started.wait(1))
            self.index.listing(other_same_host)
            self.index.listing(other_host)
            self.assertTrue(other_started.wait(1))
            self.assertFalse(same_started.is_set())
            gate.set()
            self.assertTrue(self.index.wait_for_idle())
        self.assertEqual(self.index.metrics()['scans_completed'], 3)

    def test_browsing_runs_before_queued_background_scans(self):
        for name in ('background', 'visible'):
            (self.root / name).mkdir()
        with patch('directory_index.os.scandir', wraps=os.scandir) as scans:
            with self.index._condition:
                self.index._schedule(self.root, 'background', background=True)
                self.index.listing(self.root, 'visible')
            self.assertTrue(self.index.wait_for_idle())
        self.assertEqual([call.args[0].name for call in scans.call_args_list], ['visible', 'background'])

    def test_browsing_promotes_an_existing_background_scan(self):
        for name in ('background', 'visible'):
            (self.root / name).mkdir()
        with patch('directory_index.os.scandir', wraps=os.scandir) as scans:
            with self.index._condition:
                self.index._schedule(self.root, 'background', background=True)
                self.index._schedule(self.root, 'visible', background=True)
                self.index.listing(self.root, 'visible')
                self.assertEqual(len(self.index._jobs), 2)
            self.assertTrue(self.index.wait_for_idle())
        self.assertEqual([call.args[0].name for call in scans.call_args_list], ['visible', 'background'])

    def test_browsing_displaces_background_work_when_queue_is_full(self):
        self.index.max_pending = 1
        for name in ('background', 'visible'):
            (self.root / name).mkdir()
        with patch('directory_index.os.scandir', wraps=os.scandir) as scans:
            with self.index._condition:
                self.index.crawl_start('p', self.root, 'background')
                self.index._schedule(self.root, 'background', background=True)
                with self.index._db:
                    self.index._db.execute("UPDATE crawl_frontier SET state='scanning'")
                self.index.listing(self.root, 'visible')
            self.assertEqual(self.wait_crawl()['errors'], 0)
            self.assertTrue(self.index.wait_for_idle())
        self.assertEqual([call.args[0].name for call in scans.call_args_list], ['visible', 'background'])

    def test_bounded_pending_queue(self):
        self.index.max_pending = 1
        gate, started = threading.Event(), threading.Event()
        real_scandir = os.scandir
        def controlled(path):
            started.set()
            gate.wait(2)
            return real_scandir(path)
        for name in ('two', 'three'):
            (self.root / name).mkdir()
        with patch('directory_index.os.scandir', side_effect=controlled):
            self.index.listing(self.root)
            self.assertTrue(started.wait(1))
            self.index.listing(self.root, 'two')
            self.index.listing(self.root, 'three')
            self.assertEqual(self.index.metrics()['pending'], 1)
            self.assertEqual(self.index.metrics()['rejected'], 1)
            gate.set()
            self.assertTrue(self.index.wait_for_idle())

    @unittest.skipUnless(os.name == 'nt', 'Windows junction test')
    def test_junction_skip_and_traversal(self):
        outside = Path(self.tmp.name) / 'outside'
        outside.mkdir()
        junction = self.root / 'junction'
        result = subprocess.run(['cmd', '/c', 'mklink', '/J', str(junction), str(outside)], capture_output=True)
        if result.returncode:
            self.skipTest('junction creation unavailable')
        self.assertEqual(self.ready()['total'], 0)
        self.assertEqual(self.ready('junction')['state'], 'error')

    def wait_crawl(self):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            status = self.index.crawl_status('p', [self.root])[0]
            if not status['running']:
                return status
            time.sleep(.025)
        self.fail('crawl did not finish')

    def test_recursive_crawl_exclusions_and_profile_scope(self):
        (self.root / 'allowed' / 'child').mkdir(parents=True)
        (self.root / 'blocked').mkdir()
        (self.root / 'allowed' / 'child' / 'findme.mp4').touch()
        (self.root / 'blocked' / 'secret.mp4').touch()
        self.index.crawl_start('p', self.root, excluded=('blocked',))
        status = self.wait_crawl()
        self.assertEqual(status['completed'], 3)
        self.assertEqual(status['errors'], 0)
        self.assertEqual(self.index.search([self.root], query='findme')['total'], 1)
        self.assertEqual(self.index.search([self.root], query='secret')['total'], 0)
        self.assertEqual(self.index.crawl_status('other', [self.root]), [])

    def test_crawl_pause_restart_and_explicit_resume(self):
        for n in range(8):
            (self.root / f'dir{n}').mkdir()
        self.index.crawl_start('p', self.root)
        self.index.crawl_pause('p', self.root)
        self.assertFalse(self.index.crawl_status('p', [self.root])[0]['running'])
        self.index.close()
        self.index = DirectoryIndex(self.db, lambda suffix: 'video')
        status = self.index.crawl_status('p', [self.root])[0]
        self.assertTrue(status['paused'])
        self.assertFalse(status['running'])
        time.sleep(.2)
        self.assertEqual(self.index.metrics()['scans_started'], 0)
        self.index.crawl_start('p', self.root)
        self.assertEqual(self.wait_crawl()['completed'], 9)

    def test_completed_crawl_can_discover_additions_on_explicit_restart(self):
        self.index.crawl_start('p', self.root)
        self.wait_crawl()
        (self.root / 'new').mkdir()
        (self.root / 'new' / 'added.mp4').touch()
        self.index.crawl_start('p', self.root)
        self.wait_crawl()
        self.assertEqual(self.index.search([self.root], query='added')['total'], 1)

    def test_parent_refresh_retires_removed_descendants_but_keeps_favorites(self):
        folder = self.root / 'old'
        folder.mkdir()
        (folder / 'needle.mp4').touch()
        self.ready()
        self.ready('old')
        self.index.set_favorite('p', self.root, 'old/needle.mp4', 'video', 'needle.mp4', True)
        (folder / 'needle.mp4').unlink()
        folder.rmdir()
        self.index.listing(self.root, refresh=True)
        self.index.wait_for_idle()
        self.assertEqual(self.index.search([self.root], query='needle')['total'], 0)
        self.assertEqual(self.index.favorites('p', [self.root])['total'], 1)
        item = self.index.favorites('p', [self.root])['items'][0]
        self.assertEqual((item['size'], item['mtime'], item['duration']), (None, None, None))


if __name__ == '__main__':
    unittest.main()
