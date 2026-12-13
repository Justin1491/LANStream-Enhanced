"""Route checks use fictional media/config and never access configured real shares."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


class ExplorerRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='lanstream-routes-')
        cls.work = Path(cls.temp.name)
        cls.config = cls.work / 'config.txt'
        cls.config.write_text('port=8061\n', encoding='utf-8')
        os.environ['LANSTREAM_CONFIG_FILE'] = str(cls.config)
        os.environ['LANSTREAM_CACHE_DIR'] = str(cls.work / 'cache')
        import app
        cls.server = app
        app.directory_index.close()
        app.directory_index = app.DirectoryIndex(cls.work / 'index.sqlite3', app.kind_for_suffix)
        app.app.config.update(TESTING=True)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls.server, 'cleanup_service'):
            cls.server.cleanup_service.close()
        if hasattr(cls.server, 'directory_index'):
            cls.server.directory_index.close()
        cls.server.image_scheduler.close() if hasattr(cls.server.image_scheduler, 'close') else None
        cls.temp.cleanup()

    def setUp(self):
        self.root = self.work / self.id().rsplit('.', 1)[-1]
        self.root.mkdir()
        (self.root / 'Private').mkdir()
        (self.root / 'Private' / 'Hidden.mp4').touch()
        (self.root / 'Café Clip 2.mp4').write_bytes(b'0123456789')
        (self.root / 'Café Clip 10.mp4').touch()
        self.config.write_text(f'port=8061\n<alice>\n{self.root}\n-/Private\n<bob>\n{self.root}\n', encoding='utf-8')
        self.client = self.server.app.test_client()
        self.client.post('/login', data={'password': 'alice'})

    def warm(self, relative=''):
        url = '/api/browse/0/' + relative
        self.client.get(url)
        self.assertTrue(self.server.directory_index.wait_for_idle())
        return self.client.get(url)

    def test_quest_https_redirect_precedes_login_and_preserves_deep_links(self):
        client = self.server.app.test_client()
        headers = {'User-Agent': 'Mozilla/5.0 (Linux; Android) OculusBrowser/40.0',
                   'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Mode': 'navigate'}
        path = '/play/0/Caf%C3%A9%20%252F%23%3F.mp4?vr180=1&name=a%2Fb%26c'
        with patch.dict(self.server.SETTINGS, quest_https_origin='https://media.example.test:8443'):
            for method, url in [('GET', '/'), ('HEAD', '/login?next=%2Fplay%2F0%2Fclip.mp4'),
                                ('GET', path)]:
                with self.subTest(method=method, url=url):
                    response = client.open(url, method=method, headers=headers,
                                           base_url='http://media.example.test:8061')
                    self.assertEqual(response.status_code, 302)
                    self.assertEqual(response.headers['Location'], 'https://media.example.test:8443' + url)
                    self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
                    self.assertNotIn('Set-Cookie', response.headers)
            for base_url, remote in [('https://other.example.test', '192.0.2.2'),
                                     ('http://media.example.test:8443', '127.0.0.1'),
                                     ('http://media.example.test:8443', '::1')]:
                response = client.get('/login', headers=headers, base_url=base_url,
                                      environ_overrides={'REMOTE_ADDR': remote})
                self.assertEqual(response.status_code, 200)
            response = client.get('/login', headers={**headers, 'X-Forwarded-Proto': 'https',
                                                     'X-Forwarded-Host': 'media.example.test:8443'},
                                  environ_overrides={'REMOTE_ADDR': '192.0.2.2'})
            self.assertEqual(response.headers['Location'], 'https://media.example.test:8443/login')
            response = client.get('/login', headers=headers,
                                  base_url='http://media.example.test:8443',
                                  environ_overrides={'REMOTE_ADDR': '192.0.2.2'})
            self.assertEqual(response.headers['Location'], 'https://media.example.test:8443/login')
            response = client.get(path, headers=headers,
                                  environ_overrides={'RAW_URI': '', 'REQUEST_URI': ''})
            self.assertEqual(response.headers['Location'], 'https://media.example.test:8443' + path)

    def test_quest_https_redirect_skips_other_clients_resources_and_invalid_settings(self):
        quest = {'User-Agent': 'OculusBrowser/40.0'}
        with patch.dict(self.server.SETTINGS, quest_https_origin='https://media.example.test:8443'):
            for user_agent in ['Mozilla/5.0 (Linux; Android) Chrome/130', 'Mozilla/5.0 Chrome/130']:
                self.assertEqual(self.client.get('/login', headers={'User-Agent': user_agent}).status_code, 200)
            cases = [('POST', '/login', quest), ('GET', '/api/settings', quest),
                     ('GET', '/static/does-not-exist.js', quest),
                     ('GET', '/media/0/Caf%C3%A9%20Clip%202.mp4', quest),
                     ('GET', '/', {**quest, 'Range': 'bytes=0-9'}),
                     ('GET', '/', {**quest, 'Sec-Fetch-Dest': 'empty'}),
                     ('GET', '/', {**quest, 'Sec-Fetch-Mode': 'cors'})]
            for method, url, headers in cases:
                with self.subTest(method=method, url=url, headers=headers):
                    response = self.client.open(url, method=method, headers=headers)
                    self.assertFalse(response.headers.get('Location', '').startswith('https://'))
        for origin in ['', 'http://media.example.test', '//media.example.test',
                       'https://user:password@media.example.test', 'https://media.example.test/path',
                       'https://media.example.test?next=x', 'https://media.example.test#fragment',
                       'https://media.example.test:0', 'https://media.example.test:99999',
                       'https://media.example.test////', 'https://[:::]',
                       'https://media.example.test\r\nInjected: value']:
            with self.subTest(origin=origin), patch.dict(self.server.SETTINGS, quest_https_origin=origin):
                response = self.client.get('/login', headers=quest)
                self.assertEqual(response.status_code, 200)

    def csrf(self, client=None):
        client = client or self.client
        client.get('/')
        with client.session_transaction() as session:
            return {'X-LANStream-CSRF': session['csrf_token']}

    def test_video_details_and_player_reuse_probe_and_refresh_changed_file(self):
        import json
        from types import SimpleNamespace
        source = self.root / 'Café Clip 2.mp4'
        info = {'format': {'duration': '20'}, 'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'width': 320, 'height': 240},
            {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'}]}
        result = SimpleNamespace(returncode=0, stdout=json.dumps(info), stderr='')
        with patch.object(self.server.subprocess, 'run', return_value=result) as run, \
             patch.object(self.server.image_scheduler, 'submit'):
            self.assertEqual(self.client.get('/video/0/Café Clip 2.mp4').status_code, 200)
            self.assertEqual(self.client.get('/play/0/Café Clip 2.mp4').status_code, 200)
            self.assertEqual(run.call_count, 1)
            self.assertIn('avg_frame_rate', run.call_args.args[0][4])
            source.write_bytes(b'new and longer content')
            self.assertEqual(self.client.get('/play/0/Café Clip 2.mp4').status_code, 200)
            self.assertEqual(run.call_count, 2)
            bob = self.server.app.test_client()
            bob.post('/login', data={'password': 'bob'})
            self.assertEqual(bob.get('/play/0/Private/Hidden.mp4').status_code, 200)
            with patch.object(self.server, 'render_template', return_value=''):
                self.assertEqual(self.client.get('/play/0/Private/Hidden.mp4').status_code, 404)
            self.assertEqual(run.call_count, 3)

    def test_player_suggests_vr_for_supported_formats_with_vr180_hints(self):
        video = {'codec_type': 'video', 'codec_name': 'hevc', 'width': 3840, 'height': 2160}
        with patch.object(self.server, 'probe_with_saved_duration', return_value={'streams': [video]}):
            for name, suggested in [('Trip_VR180.mp4', True), ('Trip.180_LR.mp4', True),
                                    ('Trip-vr-180-SBS.mp4', True), ('Trip_fisheye.mp4', True),
                                    ('Trip_SBS.mp4', False), ('Trip_VR1800.mp4', False),
                                    ('Trip_VR180.mkv', False), ('Trip.mp4', False)]:
                with self.subTest(name=name):
                    (self.root / name).touch()
                    page = self.client.get('/play/0/' + name).get_data(as_text=True)
                    self.assertIn('const vrSuggested=' + str(suggested).lower() + ';', page)
                    if suggested:
                        options_end = page.index('</details>', page.index('class="vr-options"'))
                        self.assertLess(options_end, page.index('id="enterVr"'))

    def test_vr180_uses_original_hevc_and_respects_profile_scope(self):
        info = {'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc', 'width': 5760, 'height': 2880,
             'avg_frame_rate': '60000/1001'},
            {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
        ]}
        path = '/play/0/Caf%C3%A9%20Clip%202.mp4'
        with patch.object(self.server, 'probe_with_saved_duration', return_value=info):
            normal = self.client.get(path).get_data(as_text=True)
            self.assertIn('id="enterVr" type="button" disabled>Enter VR</button>', normal)
            self.assertIn('id="vrVideo" playsinline', normal)
            self.assertNotRegex(normal, r'<video\b[^>]*\ssrc(?:\s|=|>)')
            self.assertIn('data-frame-rate="60000/1001"', normal)
            self.assertIn('const nativePlayback=false;', normal)
            self.assertIn('const vrSuggested=true;', normal)
            self.assertIn('value="equirect" selected', normal)
            self.assertIn('class="vr-options-toggle" title="VR projection options" aria-label="VR projection options"', normal)
            self.assertIn('<label id="vrHandChoice" hidden><input id="vrHands" type="checkbox" autocomplete="off" checked> Hand input</label>', normal)
            self.assertLess(normal.index('class="vr-options-toggle"'), normal.index('id="enterVr"'))
            self.assertIn('["INPUT","SELECT","BUTTON","SUMMARY"]', normal)
            self.assertLess(normal.index('/static/vr180-fisheye.js'), normal.index('/static/vr180.js'))
            vr = self.client.get(path + '?vr180=1')
            self.assertEqual(vr.status_code, 200)
            page = vr.get_data(as_text=True)
            self.assertIn('data-src="/media/0/Caf%C3%A9%20Clip%202.mp4"', page)
            self.assertIn('id="vrVideoStage" class="video-stage" hidden', page)
            self.assertNotRegex(page, r'<video\b[^>]*\s(?:controls|src)(?:\s|=|>)')
            self.assertIn('data-frame-rate="60000/1001"', page)
            self.assertLess(page.index('/static/vr180-controllers.js'), page.index('/static/vr180.js'))
            self.assertLess(page.index('/static/vr180-fisheye.js'), page.index('/static/vr180.js'))
            self.assertIn('id="vrProjection"', page)
            self.assertIn('<input id="vrHands" type="checkbox" autocomplete="off" checked>', page)
            self.assertNotIn('/stream/', page)
            self.assertEqual(self.client.get('/play/0/Private/Hidden.mp4?vr180=1').status_code, 404)
            self.assertEqual(self.client.get('/media/0/Private/Hidden.mp4').status_code, 404)

        info['streams'][0]['width'] = 3840
        with patch.object(self.server, 'probe_with_saved_duration', return_value=info):
            page = self.client.get(path).get_data(as_text=True)
            self.assertIn('class="vr-options-toggle" title="VR projection options" aria-label="VR projection options"', page)
            self.assertIn('id="enterVr"', page)
            options_end = page.index('</details>', page.index('class="vr-options"'))
            self.assertLess(page.index('id="enterVr"'), options_end)
            self.assertIn('value="equirect" selected', page)
            self.assertEqual(self.client.get(path + '?vr180=1').status_code, 200)

            (self.root / 'Dual Fisheye LEFT RIGHT.mp4').touch()
            fisheye_path = '/play/0/Dual%20Fisheye%20LEFT%20RIGHT.mp4'
            for suffix in ('', '?vr180=1'):
                page = self.client.get(fisheye_path + suffix).get_data(as_text=True)
                self.assertIn('value="fisheye" selected', page)
                self.assertNotIn('<summary>VR projection options</summary>', page)

        info['streams'][0]['codec_name'] = 'vp9'
        with patch.object(self.server, 'probe_with_saved_duration', return_value=info):
            self.assertNotIn('id="vrProjection"', self.client.get(path).get_data(as_text=True))
            self.assertEqual(self.client.get(path + '?vr180=1').status_code, 415)

        info['streams'][0]['codec_name'] = 'h264'
        with patch.object(self.server, 'probe_with_saved_duration', return_value=info):
            self.assertIn('id="vrProjection"', self.client.get(path).get_data(as_text=True))
            self.assertEqual(self.client.get(path + '?vr180=1').status_code, 200)
            (self.root / 'Clip.mkv').touch()
            self.assertNotIn('id="vrProjection"', self.client.get('/play/0/Clip.mkv').get_data(as_text=True))
            self.assertEqual(self.client.get('/play/0/Clip.mkv?vr180=1').status_code, 415)

    def test_probe_shares_concurrent_work_and_retries_failures(self):
        import json
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from types import SimpleNamespace
        source = self.root / 'Café Clip 2.mp4'
        started, waiting, finish = threading.Event(), threading.Event(), threading.Event()
        result = SimpleNamespace(returncode=0, stdout=json.dumps({'format': {'duration': '20'}}), stderr='')

        def slow_probe(*args, **kwargs):
            started.set()
            self.assertTrue(finish.wait(5))
            return result

        with patch.object(self.server.subprocess, 'run', side_effect=slow_probe) as run:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.server.probe, source)
                self.assertTrue(started.wait(5))
                with self.server._probe_lock:
                    pending = next(iter(self.server._probe_pending.values()))
                original_result = pending.result
                def wait_for_result():
                    waiting.set()
                    return original_result()
                with patch.object(pending, 'result', side_effect=wait_for_result):
                    second = pool.submit(self.server.probe, source)
                    try:
                        self.assertTrue(waiting.wait(5))
                    finally:
                        finish.set()
                    self.assertEqual(first.result()['format']['duration'], '20')
                    self.assertEqual(second.result()['format']['duration'], '20')
            self.assertEqual(run.call_count, 1)
        changed = self.server.probe(source)
        changed['format']['duration'] = 'incorrect'
        self.assertEqual(self.server.probe(source)['format']['duration'], '20')
        source.write_bytes(b'different size after first probe')
        failure = SimpleNamespace(returncode=1, stdout='', stderr='failed')
        with patch.object(self.server.subprocess, 'run', side_effect=[failure, result]) as run:
            with self.assertRaises(RuntimeError):
                self.server.probe(source)
            self.assertEqual(self.server.probe(source)['format']['duration'], '20')
            self.assertEqual(run.call_count, 2)

    def test_probe_custom_runner_keeps_cancellation_and_activity_tracking(self):
        from types import SimpleNamespace
        source = self.root / 'Café Clip 2.mp4'
        key = os.path.normcase(os.path.abspath(source))
        result = SimpleNamespace(returncode=0, stdout='{"format":{"duration":"20"}}', stderr='')

        def cancelled(*args, **kwargs):
            self.assertEqual(self.server.ACTIVE_PROBES[key], 1)
            raise RuntimeError('idle job cancelled')

        with patch.object(self.server.subprocess, 'run', return_value=result) as run:
            # A cancelled idle probe must not poison the foreground cache.
            with self.assertRaisesRegex(RuntimeError, 'idle job cancelled'):
                self.server.probe(source, runner=cancelled)
            self.assertNotIn(key, self.server.ACTIVE_PROBES)
            self.assertEqual(self.server.probe(source)['format']['duration'], '20')
            # A warm foreground cache must not bypass the idle runner's cancellation.
            with self.assertRaisesRegex(RuntimeError, 'idle job cancelled'):
                self.server.probe(source, runner=cancelled)
            self.assertEqual(self.server.probe(source)['format']['duration'], '20')
            self.assertEqual(run.call_count, 1)
        self.assertNotIn(key, self.server.ACTIVE_PROBES)

    def test_probe_decodes_utf8_track_titles(self):
        import json
        import subprocess
        import sys
        title = 'Áudio 日本語'
        payload = json.dumps({'streams': [{'tags': {'title': title}}]}, ensure_ascii=False).encode('utf-8')

        def run_probe(command, **options):
            self.assertEqual(options['encoding'], 'utf-8')
            return subprocess.run([sys.executable, '-c', f'import sys; sys.stdout.buffer.write({payload!r})'],
                                  **options)

        info = self.server._run_probe(self.root / 'Café Clip 2.mp4', runner=run_probe)
        self.assertEqual(info['streams'][0]['tags']['title'], title)

    def test_probe_cache_still_rejects_files_with_pending_cleanup(self):
        from types import SimpleNamespace
        source = self.root / 'Café Clip 2.mp4'
        result = SimpleNamespace(returncode=0, stdout='{"format":{"duration":"20"}}', stderr='')
        with patch.object(self.server.subprocess, 'run', return_value=result) as run:
            self.server.probe(source)
            with patch.object(self.server.cleanup_service.trash, 'is_busy', return_value=True):
                with self.assertRaisesRegex(RuntimeError, 'pending cleanup'):
                    self.server.probe(source)
            self.assertEqual(run.call_count, 1)
        self.assertNotIn(os.path.normcase(os.path.abspath(source)), self.server.ACTIVE_PROBES)

    def test_probe_cache_expires(self):
        from types import SimpleNamespace
        source = self.root / 'Café Clip 2.mp4'
        result = SimpleNamespace(returncode=0, stdout='{"format":{"duration":"20"}}', stderr='')
        with patch.object(self.server.subprocess, 'run', return_value=result) as run:
            with patch.object(self.server.time, 'monotonic', return_value=1000):
                self.server.probe(source)
                self.server.probe(source)
            with patch.object(self.server.time, 'monotonic', return_value=1301):
                self.server.probe(source)
            self.assertEqual(run.call_count, 2)

    def test_cold_shell_and_warm_page_do_not_enumerate_in_request(self):
        response = self.client.get('/browse/0/')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'explorer', response.data)
        response = self.warm()
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload['total'], 2)
        self.assertEqual([item['name'] for item in payload['items']], ['Café Clip 2.mp4', 'Café Clip 10.mp4'])
        with patch('os.scandir', side_effect=AssertionError('warm request scanned media')):
            self.assertEqual(self.client.get('/api/browse/0/').status_code, 200)

    def test_thumbnail_preparation_requires_csrf_and_respects_profile_folder_scope(self):
        import time
        from image_scheduler import ImageScheduler
        (self.root / 'Notes.txt').touch()
        self.warm()
        generated = []
        def generate(source, output, *args):
            generated.append(source.name)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(b'jpeg')
        scheduler = ImageScheduler(generate)
        try:
            with patch.object(self.server, 'image_scheduler', scheduler):
                url = '/api/prepare-thumbnails/0'
                self.assertEqual(self.client.post(url, json={'action': 'start'}).status_code, 403)
                self.assertEqual(self.client.post(url, json=[], headers=self.csrf()).status_code, 400)
                self.assertEqual(self.client.post(url, json={'action': 'unknown'}, headers=self.csrf()).status_code, 400)
                self.assertEqual(self.client.post(url + '?relative=Private', json={'action': 'start'}, headers=self.csrf()).status_code, 404)
                response = self.client.post(url, json={'action': 'start'}, headers=self.csrf())
                self.assertEqual(response.status_code, 200)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    preparation = self.client.get(url).get_json()['preparation']
                    if not preparation['running']:
                        break
                    time.sleep(.01)
                self.assertFalse(preparation['running'])
                self.assertEqual((preparation['ready'], preparation['failed']), (2, 0))
                self.assertEqual(set(generated), {'Café Clip 2.mp4', 'Café Clip 10.mp4'})
                bob = self.server.app.test_client()
                bob.post('/login', data={'password': 'bob'})
                self.assertIsNone(bob.get(url).get_json()['preparation'])
        finally:
            scheduler.close()

    @unittest.skipUnless(os.name == 'nt', 'Windows short paths')
    def test_short_root_supports_thumbnail_preparation_and_image_navigation(self):
        import ctypes
        import threading

        short = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(self.root), short, len(short)):
            self.skipTest('Windows short path unavailable')
        short_root = Path(short.value)
        if short_root == self.root.resolve():
            self.skipTest('Windows did not provide a distinct short path')

        (self.root / '01.png').touch()
        (self.root / '02.png').touch()
        self.config.write_text(f'port=8061\n<alice>\n{short_root}\n-/Private\n', encoding='utf-8')
        self.warm()
        profile = self.server.load_profiles()[0]
        jobs = list(self.server.thumbnail_jobs(0, profile, short_root, '', ('Private',), threading.Event()))
        self.assertEqual({source.name for source, _, _ in jobs},
                         {'01.png', '02.png', 'Café Clip 2.mp4', 'Café Clip 10.mp4'})
        for source, output, _ in jobs:
            self.assertEqual(output, self.server.cache_path('thumbs', 0, self.root, source))
        navigation = self.client.get('/api/image-navigation/0/01.png')
        self.assertEqual(navigation.status_code, 200)
        self.assertEqual(navigation.get_json()['next']['relpath'], '02.png')
        self.assertEqual(self.client.get('/api/browse/0/Private').status_code, 404)

    def test_search_exclusions_scope_and_full_parent_paths(self):
        self.warm()
        bob = self.server.app.test_client()
        bob.post('/login', data={'password': 'bob'})
        bob.get('/api/browse/0/Private')
        self.server.directory_index.wait_for_idle()
        self.assertEqual(self.client.get('/api/search?q=HIDDEN').get_json()['total'], 0)
        results = self.client.get('/api/search?q=CAFÉ').get_json()
        self.assertEqual(results['total'], 2)
        self.assertNotIn(str(self.root), str(results))
        self.assertEqual(self.client.get('/api/browse/0/Private').status_code, 404)

    def test_shared_tags_search_sort_and_access(self):
        self.warm()
        bob = self.server.app.test_client()
        bob.post('/login', data={'password': 'bob'})
        bob.get('/api/browse/0/Private')
        self.assertTrue(self.server.directory_index.wait_for_idle())
        clip = '/api/tags/0/Caf%C3%A9%20Clip%2010.mp4'
        private = '/api/tags/0/Private/Hidden.mp4'

        def change(client, url, tag, enabled=True):
            revision = client.get(url).get_json()['revision']
            return client.post(url, headers=self.csrf(client),
                               json=dict(tag=tag, enabled=enabled, revision=revision))

        self.assertEqual(self.client.post(clip, json={}).status_code, 403)
        self.assertEqual(change(self.client, clip, '   ').status_code, 400)
        self.assertEqual(change(self.client, clip, '  Road   Trip ').status_code, 200)
        self.assertEqual(change(bob, clip, 'ROAD TRIP').get_json()['tags'], ['Road Trip'])
        self.assertEqual(change(bob, private, 'Road Trip').status_code, 200)
        self.assertEqual(self.client.get(private).status_code, 404)
        self.assertEqual(self.client.post(private, headers=self.csrf(), json={}).status_code, 404)
        self.assertIn('Road Trip', self.client.get('/api/tags').get_json()['tags'])
        self.assertEqual(bob.get('/api/search?tag=road+trip').get_json()['total'], 2)
        result = self.client.get('/api/search?tag=road+trip&q=caf%C3%A9').get_json()
        self.assertEqual([(item['name'], item['tags']) for item in result['items']],
                         [('Café Clip 10.mp4', ['Road Trip'])])
        for endpoint in ('/api/browse/0/?sort=tag', '/api/search?sort=tag'):
            result = self.client.get(endpoint).get_json()
            self.assertEqual(result['items'][0]['name'], 'Café Clip 10.mp4')
        self.assertEqual(change(bob, clip, 'road trip', False).get_json()['tags'], [])
        self.assertEqual(self.client.get('/api/search?tag=road+trip').get_json()['total'], 0)
        self.assertEqual(change(bob, private, 'road trip', False).get_json()['tags'], [])
        self.assertIn('Road Trip', self.client.get('/api/tags').get_json()['tags'])

    def test_file_editor_saves_distinct_metadata_and_tags_with_conflict_check(self):
        url = '/api/file-details/0/Caf%C3%A9%20Clip%202.mp4'
        initial = self.client.get(url).get_json()
        self.assertEqual(initial['metadata'], dict(title='', performers=[], studio=''))
        edited = dict(title='Café Sessions', performers=['Avery Quinn', 'Jordan Vale'], studio='Ridgeway Films')
        data = dict(revision=initial['revision'], version=initial['version'], tags=['Travel'], metadata=edited)
        self.assertEqual(self.client.post(url, json=data).status_code, 403)
        saved = self.client.post(url, json=data, headers=self.csrf())
        self.assertEqual(saved.status_code, 200, saved.get_data(as_text=True))
        self.assertEqual(saved.get_json()['metadata'], edited)
        self.assertEqual(saved.get_json()['tags'], ['Travel'])
        self.assertEqual(self.client.get(url).get_json(), saved.get_json())
        self.assertEqual(self.client.post(url, json=data, headers=self.csrf()).status_code, 409)
        self.assertTrue((self.root / 'Café Clip 2.mp4').exists())
        self.assertEqual(self.client.get('/api/file-details/0/Private/Hidden.mp4').status_code, 404)
        with patch.object(self.server, 'probe_with_saved_duration', return_value={}), \
             patch.object(self.server.image_scheduler, 'submit'):
            page = self.client.get('/video/0/Caf%C3%A9%20Clip%202.mp4')
        self.assertIn('Café Sessions', page.get_data(as_text=True))
        self.assertIn(b'Avery Quinn', page.data)
        self.assertIn(b'data-inline-tags', page.data)
        index = self.server.DirectoryIndex(self.server.directory_index._db_path, self.server.kind_for_suffix)
        try:
            with patch.object(self.server, 'directory_index', index):
                self.assertEqual(self.client.get(url).get_json(), saved.get_json())
        finally:
            index.close()

    def test_tags_persist_and_do_not_attach_to_same_size_same_mtime_replacement(self):
        self.warm()
        source = self.root / 'Café Clip 2.mp4'
        url = '/api/tags/0/Caf%C3%A9%20Clip%202.mp4'
        revision = self.client.get(url).get_json()['revision']
        data = dict(tag='Keep', enabled=True, revision=revision)
        self.assertEqual(self.client.post(url, headers=self.csrf(), json=data).status_code, 200)
        original = self.server.directory_index
        reopened = self.server.DirectoryIndex(original._db_path, self.server.kind_for_suffix)
        try:
            with patch.object(self.server, 'directory_index', reopened):
                self.assertEqual(self.client.get(url).get_json()['tags'], ['Keep'])
                self.assertEqual(self.client.get('/api/search?tag=keep').get_json()['total'], 1)
        finally:
            reopened.close()

        saved = source.stat()
        replacement = self.root / 'replacement.mp4'
        replacement.write_bytes(b'abcdefghij')
        os.utime(replacement, ns=(saved.st_atime_ns, saved.st_mtime_ns))
        replacement.replace(source)
        self.assertEqual(self.client.post(url, headers=self.csrf(), json=data).status_code, 409)
        self.assertEqual(self.client.get(url).get_json()['tags'], [])
        self.assertEqual(self.client.post('/api/refresh/0/', headers=self.csrf()).status_code, 200)
        self.assertTrue(original.wait_for_idle())
        self.assertEqual(self.client.get('/api/search?tag=keep').get_json()['total'], 0)

    def test_search_and_sort_video_metadata_with_tags_and_exclusions(self):
        from library_trash import fingerprint

        (self.root / 'Unlabeled.mp4').touch()
        self.warm()
        self.server.directory_index.listing(self.root, 'Private')
        self.assertTrue(self.server.directory_index.wait_for_idle())
        index = self.server.directory_index

        def annotate(relative, title, performers, studio, tags):
            identity = fingerprint(self.root / relative)
            state = index.file_details(self.root, relative, identity, True)
            index.file_details(self.root, relative, identity, True, observed=1,
                               change=dict(version=state['version'], tags=tags,
                                           metadata=dict(title=title, performers=performers, studio=studio)))

        a, b, untagged = 'Café Clip 2.mp4', 'Café Clip 10.mp4', 'Unlabeled.mp4'
        annotate(a, 'Northbound 12', ['Zoë Vale', 'Ada Strauss'], 'Ridgeway Films', ['On Location', 'Travel'])
        annotate(b, 'Northbound 2', ['Björk Hall'], 'Arctic Works', ['Winter'])
        annotate('Private/Hidden.mp4', 'Northbound 1', ['Björk Hall'], 'Arctic Works', ['Travel'])

        def results(path='/api/search', **query):
            response = self.client.get(path, query_string=query)
            self.assertEqual(response.status_code, 200)
            return response.get_json()

        def names(data):
            return [item['name'] for item in data['items'] if item['kind'] == 'video']

        self.assertEqual(names(results(field='performer', q='BJÖRK')), [b])
        self.assertEqual(names(results(field='performer', q='strauss', tag='travel')), [a])
        self.assertEqual(names(results(field='studio', q='works', tag='travel')), [])
        self.assertEqual(names(results(field='tag', q='location')), [a])
        self.assertEqual(names(results(field='all', q='ridgeway')), [a])
        self.assertEqual(names(results(field='all', q='location')), [a])
        self.assertEqual(names(results(field='all', q='northbound')), [a, b])
        self.assertEqual(names(results(field='all', q='BJÖRK')), [b])
        self.assertEqual(names(results(field='all', q='CAFÉ')), [a, b])
        self.assertEqual(names(results(q='northbound')), [])
        self.assertEqual(names(results(field='title', q='CAFÉ')), [])
        self.assertEqual(results(field='title', q='Northbound', tag='Travel')['items'][0]['metadata']['studio'],
                         'Ridgeway Films')
        self.assertEqual(names(results(sort='title')), [b, a, untagged])
        self.assertEqual(names(results(sort='title', direction='desc')), [a, b, untagged])
        self.assertEqual(names(results('/api/browse/0/', sort='performer')), [a, b, untagged])
        self.assertEqual(names(results('/api/browse/0/', sort='studio', direction='desc')), [a, b, untagged])
        page = index.search([self.root], query='northbound', field='title', sort='title',
                            excluded={self.server.root_id(self.root): ('Private',)}, page_size=1, page=2)
        self.assertEqual((page['total'], names(page)), (2, [a]))

    def test_search_details_returns_only_current_saved_durations(self):
        from library_trash import fingerprint

        self.warm()
        clip = self.root / 'Café Clip 2.mp4'
        index = self.server.directory_index
        self.assertTrue(index.save_duration(self.root, clip.name, fingerprint(clip), 75.5))
        self.assertNotIn('duration', self.client.get('/api/search?q=clip').get_json()['items'][0])

        def durations():
            items = self.client.get('/api/search?q=clip&details=1').get_json()['items']
            return [item['duration'] for item in items]

        self.assertEqual(durations(), [75.5, None])
        clip.write_bytes(b'changed')
        index.listing(self.root, refresh=True)
        self.assertTrue(index.wait_for_idle())
        self.assertEqual(durations(), [None, None])

    def test_browse_checks_write_permission_once_per_page(self):
        for n in range(100):
            (self.root / f'clip-{n}.mp4').touch()
        self.warm()
        for enabled in (True, False):
            with patch.object(self.server.cleanup_service, 'writes_enabled', return_value=enabled) as permission:
                rows = self.client.get('/api/browse/0/').get_json()['items']
            self.assertEqual(len(rows), 100)
            permission.assert_called_once_with()
            self.assertTrue(all(('selection_token' in row) == enabled for row in rows if row['kind'] == 'video'))

    def test_search_scope_context_names_authorized_location_without_server_paths(self):
        response = self.client.get('/api/search?scope=folder&root=0&relative=Albums/Nature')
        self.assertEqual(response.status_code, 200)
        context = response.get_json()['scope_context']
        self.assertEqual(context, dict(root_label=self.server.root_label(self.root, 0),
                                       relative='Albums/Nature', recursive=False))
        self.assertNotIn(str(self.root), response.get_data(as_text=True))
        subtree = self.client.get('/api/search?scope=subtree&root=0&relative=Albums').get_json()
        self.assertTrue(subtree['scope_context']['recursive'])
        self.assertIsNone(self.client.get('/api/search').get_json()['scope_context'])
        self.assertEqual(self.client.get('/api/search?scope=folder&root=0&relative=Private').status_code, 404)
        self.assertEqual(self.client.get('/api/search?scope=folder&root=99').status_code, 404)

    def test_file_type_filter_in_browse_and_search_keeps_folders(self):
        (self.root / 'Albums').mkdir()
        for name in ('Photo.png', 'Guide.pdf', 'Story.cbz', 'Archive.cbr', 'Notes.txt', 'Readme.md', 'Ignored.bin'):
            (self.root / name).touch()
        (self.root / 'Private' / 'Hidden.png').touch()
        self.warm()
        all_names = {'Albums', 'Café Clip 2.mp4', 'Café Clip 10.mp4', 'Photo.png',
                     'Guide.pdf', 'Story.cbz', 'Archive.cbr', 'Notes.txt', 'Readme.md'}
        cases = {
            'all': all_names,
            'videos': {'Albums', 'Café Clip 2.mp4', 'Café Clip 10.mp4'},
            'pictures': {'Albums', 'Photo.png'},
            'documents': {'Albums', 'Guide.pdf', 'Story.cbz', 'Archive.cbr', 'Notes.txt', 'Readme.md'},
        }
        for endpoint in ('/api/browse/0/', '/api/search'):
            for file_type, names in cases.items():
                with self.subTest(endpoint=endpoint, file_type=file_type):
                    response = self.client.get(endpoint, query_string={'file_type': file_type})
                    self.assertEqual(response.status_code, 200)
                    result = response.get_json()
                    self.assertEqual({item['name'] for item in result['items']}, names)
                    self.assertEqual(result['total'], len(names))
            self.assertEqual(self.client.get(endpoint).get_json()['total'], 9)
            self.assertEqual(self.client.get(endpoint, query_string={'file_type': 'pictures', 'q': 'Guide'}).get_json()['total'], 0)
            self.assertEqual(self.client.get(endpoint, query_string={'file_type': 'documents', 'q': 'GUIDE'}).get_json()['items'][0]['name'], 'Guide.pdf')

    def test_file_type_filter_applies_before_pagination_and_sorting(self):
        for number in range(101):
            (self.root / f'Notes {number}.txt').touch()
        for name in ('Photo 2.png', 'Photo 10.png', 'Photo 20.png'):
            (self.root / name).touch()
        self.warm()
        for endpoint in ('/api/browse/0/', '/api/search'):
            result = self.client.get(endpoint, query_string={'file_type': 'pictures', 'page': 2}).get_json()
            self.assertEqual((result['total'], result['pages'], result['page']), (3, 1, 1))
            self.assertEqual([item['name'] for item in result['items']], ['Photo 2.png', 'Photo 10.png', 'Photo 20.png'])
            result = self.client.get(endpoint, query_string={'file_type': 'documents', 'page': 2}).get_json()
            self.assertEqual((result['total'], result['pages'], len(result['items'])), (101, 2, 1))
        result = self.client.get('/api/browse/0/', query_string={'file_type': 'pictures', 'direction': 'desc'}).get_json()
        self.assertEqual([item['name'] for item in result['items']], ['Photo 20.png', 'Photo 10.png', 'Photo 2.png'])

    def test_file_type_filter_in_favorites_with_multiple_roots(self):
        other = self.root / 'Other root'
        other.mkdir()
        (other / 'Other clip.mp4').touch()
        self.config.write_text(f'port=8061\n<alice>\n{self.root}\n{other}\n-/Private\n', encoding='utf-8')
        for root_index, relative, kind in ((0, 'Café Clip 2.mp4', 'video'), (0, 'Other root', 'folder'), (1, 'Other clip.mp4', 'video')):
            response = self.client.post('/api/favorites', json=dict(root_index=root_index, rel=relative, kind=kind, enabled=True), headers=self.csrf())
            self.assertEqual(response.status_code, 200)
        for file_type, names in (('all', {'Other root', 'Café Clip 2.mp4', 'Other clip.mp4'}),
                                 ('videos', {'Other root', 'Café Clip 2.mp4', 'Other clip.mp4'}),
                                 ('pictures', {'Other root'}), ('documents', {'Other root'})):
            with self.subTest(file_type=file_type):
                result = self.client.get('/api/favorites', query_string={'file_type': file_type}).get_json()
                self.assertEqual({item['name'] for item in result['items']}, names)
                self.assertEqual(result['total'], len(names))

    def test_invalid_file_type_is_rejected(self):
        for endpoint in ('/api/browse/0/', '/api/search', '/api/favorites'):
            for file_type in ('audio', '', "videos') OR 1=1 --"):
                with self.subTest(endpoint=endpoint, file_type=file_type):
                    self.assertEqual(self.client.get(endpoint, query_string={'file_type': file_type}).status_code, 400)

    def test_favorite_profile_isolation_csrf_and_missing_source(self):
        self.warm()
        payload = dict(root_index=0, rel='Café Clip 2.mp4', kind='video', enabled=True)
        self.assertEqual(self.client.post('/api/favorites', json=payload).status_code, 403)
        response = self.client.post('/api/favorites', json=payload, headers=self.csrf())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get('/api/favorites').get_json()['total'], 1)
        bob = self.server.app.test_client()
        bob.post('/login', data={'password': 'bob'})
        self.assertEqual(bob.get('/api/favorites').get_json()['total'], 0)
        (self.root / 'Café Clip 2.mp4').unlink()
        self.assertEqual(self.client.get('/api/favorites').get_json()['total'], 1)
        self.assertEqual(self.client.get('/media/0/Café Clip 2.mp4').status_code, 404)

    def test_traversal_and_unauthenticated_api_are_rejected(self):
        for path in ['../Private', 'C:/Windows', '..%5cPrivate', '%2f%2fhost/share', 'Private%00']:
            self.assertIn(self.client.get('/api/browse/0/' + path).status_code, (400, 403, 404))
        self.assertEqual(self.server.app.test_client().get('/api/search?q=Clip').status_code, 401)

    def test_direct_byte_range_and_qsv_seek_audio_command(self):
        response = self.client.get('/media/0/Café Clip 2.mp4', headers={'Range': 'bytes=2-5'})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response.data, b'2345')
        response.close()
        command = self.server.transcode_command('qsv', self.root / 'Café Clip 2.mp4', 2, 12.5)
        self.assertIn('h264_qsv', command)
        self.assertEqual(command[command.index('-ss') + 1], '12.500')
        self.assertIn('0:2', command)

    def test_direct_head_preserves_headers_without_registering_playback(self):
        tracker = self.server.StreamTracker()
        with patch.object(self.server, 'stream_tracker', tracker):
            for headers, status, length in (({}, 200, 10), ({'Range': 'bytes=2-5'}, 206, 4)):
                with self.subTest(headers=headers):
                    with self.client.head('/media/0/Café Clip 2.mp4', headers=headers) as response:
                        self.assertEqual(response.status_code, status)
                        self.assertEqual(response.content_length, length)
                        self.assertEqual(response.data, b'')
                        if status == 206:
                            self.assertEqual(response.headers['Content-Range'], 'bytes 2-5/10')
                    self.assertEqual(tracker.snapshot(), [])
            with self.client.head('/media/0/Café Clip 10.mp4', headers={'Range': 'bytes=-1'}) as response:
                self.assertEqual(response.status_code, 416)
                self.assertEqual(response.headers['Content-Range'], 'bytes */0')
            self.assertEqual(tracker.snapshot(), [])

    def test_transcode_head_does_not_start_an_encoder_or_register_playback(self):
        import io
        from unittest.mock import Mock
        proc = Mock(stdout=io.BytesIO(), stderr=io.BytesIO(), returncode=0)
        proc.poll.return_value = 0
        tracker = self.server.StreamTracker()
        backend = {'ok': True, 'key': 'software', 'label': 'Software'}
        with patch.object(self.server, 'stream_tracker', tracker), \
             patch.object(self.server, 'selected_transcoder', return_value=backend) as select_backend, \
             patch.object(self.server.hls_streams, 'own_process'), \
             patch.object(self.server.hls_streams, 'get') as start_hls, \
             patch.object(self.server.subprocess, 'Popen', return_value=proc) as start_mp4:
            start_hls.return_value.wait_for.return_value.read_text.return_value = '#EXTM3U\n'
            start_hls.return_value.process.poll.return_value = None
            for route, mimetype in (
                ('/transcode/0/Café Clip 2.mp4', 'video/mp4'),
                ('/stream/0/Café Clip 2.mp4/video.mp4', 'video/mp4'),
                ('/hls/0/Café Clip 2.mp4/index.m3u8?stream=' + 'a' * 32 + '-1',
                 'application/vnd.apple.mpegurl'),
            ):
                with self.subTest(route=route), self.client.head(route) as response:
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.mimetype, mimetype)
                    self.assertEqual(response.data, b'')
                    self.assertNotIn('Content-Length', response.headers)
            select_backend.assert_not_called()
            start_mp4.assert_not_called()
            start_hls.assert_not_called()
            self.assertEqual(tracker.snapshot(), [])

    def test_closing_unconsumed_media_response_releases_resources(self):
        import io
        from unittest.mock import Mock
        tracker = self.server.StreamTracker()
        proc = Mock(stdout=io.BytesIO(b'fixture-mp4'), stderr=io.BytesIO())
        proc.poll.side_effect = lambda: proc.returncode
        proc.returncode = None
        proc.wait.side_effect = lambda **kwargs: setattr(proc, 'returncode', 1)
        backend = {'ok': True, 'key': 'software', 'label': 'Software'}
        with patch.object(self.server, 'stream_tracker', tracker), \
             patch.object(self.server, 'selected_transcoder', return_value=backend), \
             patch.object(self.server.hls_streams, 'own_process'), \
             patch.object(self.server.subprocess, 'Popen', return_value=proc):
            for url, headers in (
                ('/media/0/Café Clip 2.mp4', {}),
                ('/media/0/Café Clip 2.mp4', {'Range': 'bytes=2-5'}),
                ('/stream/0/Café Clip 2.mp4/video.mp4', {}),
            ):
                with self.subTest(url=url, headers=headers), \
                     self.server.app.test_request_context(url, headers=headers):
                    with patch.object(self.server, 'active_profile', return_value={
                        'roots': [self.root], 'excluded': [],
                    }):
                        response = self.server.app.dispatch_request()
                        body = response(self.server.request.environ, lambda status, headers: None)
                        body.close()
                    remaining = tracker.snapshot()
                    for stream in remaining:
                        tracker.stop(stream['id'])
                    self.assertEqual(remaining, [])
            self.assertIsNotNone(proc.returncode)
            self.assertTrue(proc.stdout.closed and proc.stderr.closed)

    def test_streamed_mp4_drains_encoder_errors_and_logs_only_the_tail(self):
        import sys
        # A broken reader must fail this test without leaving a blocked child.
        child = """
import os, sys, threading
watchdog = threading.Timer(5, lambda: os._exit(42))
watchdog.daemon = True
watchdog.start()
os.write(1, b'first')
sys.stderr.buffer.write(b'old message' + b'x' * 524288 + b'last message')
sys.stderr.buffer.flush()
os.write(1, b'last')
sys.exit(17)
"""
        backend = {'ok': True, 'key': 'software', 'label': 'Software'}
        tracker = self.server.StreamTracker()
        with patch.object(self.server, 'stream_tracker', tracker), \
             patch.object(self.server, 'selected_transcoder', return_value=backend), \
             patch.object(self.server, 'transcode_command', return_value=[sys.executable, '-c', child]), \
             self.assertLogs(self.server.app.logger, level='ERROR') as logs:
            with self.client.get('/stream/0/Café Clip 2.mp4/video.mp4') as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, b'firstlast')
        self.assertEqual(tracker.snapshot(), [])
        message = logs.records[-1].getMessage()
        self.assertIn('exited 17', message)
        self.assertTrue(message.endswith('last message'))
        self.assertNotIn('old message', message)
        self.assertLess(len(message), 4200)

    def test_transcoded_player_url_identifies_mp4_and_preserves_source_path(self):
        import io
        import json
        import re
        from unittest.mock import MagicMock
        from urllib.parse import urlsplit
        source = self.root / 'Café clip.mp4.mkv'
        source.touch()
        info = {'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc', 'width': 1920, 'height': 1080},
            {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
        ], 'format': {'duration': '60'}}
        with patch.object(self.server, 'probe', return_value=info):
            page = self.client.get('/play/0/Café clip.mp4.mkv')
        match = re.search(rb'const transcodeBase=(.*);', page.data)
        stream_url = json.loads(match.group(1))
        self.assertTrue(urlsplit(stream_url).path.endswith('/video.mp4'), stream_url)
        self.assertEqual(urlsplit(stream_url).query, 'even=1')

        for mode in ('', '&low=1'):
            with self.subTest(mode=mode):
                proc = MagicMock()
                proc.stdout = io.BytesIO(b'fixture-mp4')
                proc.stderr = io.BytesIO()
                proc.poll.return_value = proc.returncode = 0
                with patch.object(self.server, 'probe', side_effect=AssertionError('Seek must reuse player dimensions')), \
                        patch.object(self.server, 'selected_transcoder', return_value={
                            'key': 'software', 'label': 'Software', 'ok': True,
                        }), patch.object(self.server.hls_streams, 'own_process') as own_process, \
                        patch.object(self.server.subprocess, 'Popen', return_value=proc) as popen:
                    response = self.client.get(stream_url + '&start=12.5&audio=1' + mode)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.content_type, 'video/mp4')
                    self.assertEqual(response.data, b'fixture-mp4')
                    response.close()
                    own_process.assert_called_once_with(proc)
                    command = popen.call_args.args[0]
                    self.assertEqual(command[command.index('-i') + 1], str(source.resolve()))
                    self.assertEqual(command[command.index('-c:v') + 1], 'libx264')
                    self.assertEqual(command[command.index('-ss') + 1], '12.500')
                    self.assertNotIn('pad=', command[command.index('-vf') + 1])
                    self.assertIn('0:1', command)
        self.assertEqual(self.server.app.test_client().get(stream_url).status_code, 302)
        self.assertEqual(self.client.get('/stream/0/Private/Hidden.mp4/video.mp4').status_code, 404)

    def test_hevc_sources_offer_normal_and_low_and_reject_removed_copy_mode(self):
        import re
        (self.root / 'clip.mkv').touch()
        info = {'streams': [
            {'index': 0, 'codec_type': 'video', 'codec_name': 'hevc'},
            {'index': 1, 'codec_type': 'audio', 'codec_name': 'aac'},
        ], 'format': {'duration': '60'}}
        with patch.object(self.server, 'probe', return_value=info):
            page = self.client.get('/play/0/clip.mkv')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(re.findall(rb'name="qualityMode" value="([^"]+)"', page.data),
                         [b'normal', b'low'])
        with patch.object(self.server, 'selected_transcoder',
                          side_effect=AssertionError('Removed mode must not start an encoder')):
            for route in ('/transcode/0/clip.mkv', '/stream/0/clip.mkv/video.mp4',
                          '/hls/0/clip.mkv/index.m3u8'):
                with self.subTest(route=route):
                    response = self.client.get(route + '?hevc=1&audio=1&start=0')
                    self.assertEqual(response.status_code, 400)
                    self.assertIn(b'Normal or Low Bandwidth', response.data)

    def test_low_bandwidth_command_uses_configured_bitrate_and_safe_scale(self):
        command = self.server.transcode_command('qsv', self.root / 'Café Clip 2.mp4', 0, 0, low=True)
        self.assertIn('2M', command)
        self.assertIn('128k', command)
        self.assertIn('scale=', command[command.index('-vf') + 1])
        for backend in ('qsv', 'amf', 'nvenc', 'vaapi', 'software'):
            with self.subTest(backend=backend):
                command = self.server.transcode_command(backend, self.root / 'Café Clip 2.mp4', 0, 0, low=True)
                self.assertEqual(command[command.index('-b:v') + 1], '2M')
                if '-rc' in command:
                    self.assertNotEqual(command[command.index('-rc') + 1], 'cqp')

    def test_player_marks_even_dimensions_from_existing_probe_for_both_stream_urls(self):
        import json
        import re
        from urllib.parse import urlsplit
        for width, height, expected_query in [(320, 240, 'even=1'), (321, 240, ''), (320, 241, ''), (0, None, '')]:
            with self.subTest(width=width, height=height):
                info = {'streams': [{'codec_type': 'video', 'codec_name': 'hevc', 'width': width, 'height': height}]}
                with patch.object(self.server, 'probe_with_saved_duration', return_value=info) as probe:
                    page = self.client.get('/play/0/Café Clip 2.mp4').get_data(as_text=True)
                probe.assert_called_once()
                for base in ('transcodeBase', 'hlsBase'):
                    url = json.loads(re.search(r'const ' + base + r'=(.*);', page).group(1))
                    self.assertEqual(urlsplit(url).query, expected_query)

    def test_padding_only_for_normal_transcodes_without_known_even_dimensions(self):
        for backend, expected_filter in [('software', 'format=yuv420p'), ('qsv', 'format=nv12'),
                                         ('nvenc', 'format=nv12'), ('amf', 'format=nv12'),
                                         ('vaapi', 'format=nv12,hwupload')]:
            with self.subTest(backend=backend):
                params = (backend, self.root / 'clip.mkv', None, 0)
                for directory in (None, self.work / 'hls-pad'):
                    even = self.server.transcode_command(*params, hls_dir=directory, even_dimensions=True)
                    self.assertEqual(even[even.index('-vf') + 1], expected_filter)
                    odd = self.server.transcode_command(*params, hls_dir=directory)
                    self.assertEqual(odd[odd.index('-vf') + 1], 'pad=ceil(iw/2)*2:ceil(ih/2)*2,' + expected_filter)
                    low = self.server.transcode_command(*params, low=True, hls_dir=directory)
                    self.assertNotIn('pad=', low[low.index('-vf') + 1])

    def test_hls_commands_keep_qsv_low_bitrate_and_software_encoding(self):
        directory = self.work / 'hls-command'
        for backend, low, codec in [('qsv', False, 'h264_qsv'), ('qsv', True, 'h264_qsv'),
                                     ('software', True, 'libx264'), ('software', False, 'libx264')]:
            with self.subTest(backend=backend, low=low):
                command = self.server.transcode_command(backend, self.root / 'clip.mkv', None, 7, low, directory)
                self.assertEqual(command[command.index('-c:v') + 1], codec)
                self.assertEqual(command[command.index('-f') + 1], 'hls')
                self.assertEqual(command[command.index('-readrate') + 1], '1')
                self.assertIn('-an', command)
                self.assertNotIn('pipe:1', command)
                self.assertEqual(command[-1], str(directory / 'index.m3u8'))
                self.assertIn('-force_key_frames', command)
                if low:
                    self.assertIn('2M', command)

    def test_qsv_hls_forced_keyframes_are_idr_frames_for_segment_boundaries(self):
        for low in (False, True):
            command = self.server.transcode_command('qsv', self.root / 'clip.mkv', 1, 0, low, self.work / 'hls-idr')
            self.assertIn('-forced_idr', command, 'QSV forced I frames must be random-access segment boundaries')
            self.assertEqual(command[command.index('-forced_idr') + 1], '1')
            self.assertEqual(command[command.index('-force_key_frames') + 1], 'expr:gte(t,n_forced*2)')

    def test_hls_rejects_nonfinite_start_and_reports_encoder_failure(self):
        from unittest.mock import MagicMock
        (self.root / 'clip.mkv').touch()
        url = '/hls/0/clip.mkv/index.m3u8?stream=' + 'b' * 32 + '-1'
        streams = MagicMock()
        streams.get.side_effect = OSError('fixture encoder failed')
        with patch.object(self.server, 'hls_streams', streams), \
                patch.object(self.server, 'selected_transcoder', return_value={
                    'key': 'software', 'label': 'Software', 'ok': True,
                }), patch.object(self.server.app.logger, 'error'):
            for start in ('nan', 'inf'):
                self.assertEqual(self.client.get(url + '&start=' + start).status_code, 400)
            streams.get.assert_not_called()
            response = self.client.get(url)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(b'fixture encoder failed', response.data)

    def test_hls_preparation_waits_without_a_media_503_and_reuses_encoder(self):
        import json
        import sys
        import time
        from hls_streams import HLSStreams
        (self.root / 'clip.mkv').touch()
        streams = HLSStreams(self.work / 'hls-preparation', self.server.stream_tracker)
        token = 'c' * 32 + '-1'
        url = '/hls/0/clip.mkv/index.m3u8?even=1&stream=' + token + '&start=0&audio=1'
        commands = []

        def command(backend, source, audio, start, low, directory, *, even_dimensions):
            commands.append(backend)
            self.assertTrue(even_dimensions)
            # A controlled publisher, not a software encoder. Release it only after
            # the first readiness request has returned to the browser.
            code = ("import pathlib,sys,time; p=pathlib.Path(sys.argv[1]); "
                    "exec(\"while not (p/'release').exists(): time.sleep(.01)\"); "
                    "(p/'init.mp4').write_bytes(b'init'); "
                    "(p/'segment000000.m4s').write_bytes(b'segment'); "
                    "(p/'index.m3u8').write_text('#EXTM3U\\n#EXT-X-MAP:URI=\"init.mp4\"\\n"
                    "#EXTINF:2,\\nsegment000000.m4s\\n')")
            return [sys.executable, '-c', code, str(directory)]

        try:
            with patch.object(self.server, 'hls_streams', streams), \
                    patch.object(self.server, 'selected_transcoder', return_value={
                        'key': 'qsv', 'label': 'Intel QSV', 'ok': True,
                    }), patch.object(self.server, 'transcode_command', side_effect=command):
                began = time.monotonic()
                response = self.client.get(url + '&prepare=1')
                self.assertEqual(response.status_code, 200)
                self.assertLess(time.monotonic() - began, 2, 'Readiness must not wait for a playlist')
                report = response.get_json()
                self.assertEqual(report['state'], 'starting')
                self.assertEqual(report['backend'], 'qsv')
                self.assertIn('build', report['server'])
                self.assertIn('instance', report['server'])
                self.assertNotIn(str(self.root), json.dumps(report))
                stream = streams.lookup(token, (self.root / 'clip.mkv').resolve())
                (stream.directory / 'release').touch()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    report = self.client.get(url + '&prepare=1').get_json()
                    if report['state'] == 'ready':
                        break
                    time.sleep(.01)
                self.assertEqual(report['state'], 'ready')
                self.assertEqual(self.client.get(url).status_code, 200)
                self.assertEqual(commands, ['qsv'], 'Readiness polling must reuse the same encoder')
                self.assertEqual(self.server.app.test_client().get(url + '&prepare=1').status_code, 302)
                self.assertEqual(self.client.get(url.replace('/clip.mkv/', '/Private/Hidden.mp4/') + '&prepare=1').status_code, 404)
        finally:
            streams.close()

    def test_explicit_qsv_diagnostics_never_run_a_software_encoder_test(self):
        from types import SimpleNamespace
        with patch.object(self.server, 'os', SimpleNamespace(name='nt')), \
                patch.object(self.server, 'TRANSCODER_PREFERENCE', 'qsv'), \
                patch.object(self.server, 'run_encoder_test', return_value=(True, 'fixture')) as encode:
            results = self.server.available_transcoder_tests()
        self.assertEqual([call.args[0] for call in encode.call_args_list], ['h264_qsv'])
        self.assertEqual([result[0] for result in results], ['qsv'])

    def test_hls_preparation_reports_spawn_errors_without_private_exception_text(self):
        from unittest.mock import Mock
        (self.root / 'clip.mkv').touch()
        streams = Mock()
        streams.get.side_effect = PermissionError(13, 'private failure', 'private-server-path')
        with patch.object(self.server, 'hls_streams', streams), \
                patch.object(self.server, 'selected_transcoder', return_value={
                    'key': 'qsv', 'label': 'Intel QSV', 'ok': True,
                }), patch.object(self.server.app.logger, 'error'):
            response = self.client.get('/hls/0/clip.mkv/index.m3u8?stream=' + 'a' * 32 + '-1&prepare=1')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()['phase'], 'process_start')
        self.assertEqual(response.get_json()['errno'], 13)
        self.assertEqual(response.get_json()['error_type'], 'PermissionError')
        self.assertNotIn(b'private', response.data)

    def test_hls_playlist_serves_completed_segments_with_ranges_and_scope_checks(self):
        import re
        from unittest.mock import MagicMock
        from hls_streams import HLSStreams
        (self.root / 'clip.mkv').touch()
        streams = HLSStreams(self.work / 'hls-route-cache', self.server.stream_tracker)
        proc = MagicMock()
        proc.poll.return_value = proc.returncode = 0
        commands = []

        def encode(command, **kwargs):
            commands.append(command)
            directory = Path(command[-1]).parent
            (directory / 'init.mp4').write_bytes(b'init')
            (directory / 'segment000000.m4s').write_bytes(b'0123456789')
            (directory / 'index.m3u8').write_text(
                '#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXT-X-MAP:URI="init.mp4"\n'
                '#EXTINF:2,\nsegment000000.m4s\n#EXT-X-ENDLIST\n')
            return proc

        token = 'a' * 32 + '-1'
        playlist_url = '/hls/0/clip.mkv/index.m3u8?stream=' + token + '&start=12.5&audio=1&low=1'
        try:
            with patch.object(self.server, 'hls_streams', streams, create=True), \
                    patch.object(self.server, 'selected_transcoder', return_value={
                        'key': 'software', 'label': 'Software', 'ok': True,
                    }), patch('hls_streams.subprocess.Popen', side_effect=encode):
                response = self.client.get(playlist_url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, 'application/vnd.apple.mpegurl')
                playlist = response.get_data(as_text=True)
                self.assertIn('#EXT-X-ENDLIST', playlist)
                init_url = re.search(r'URI="([^"]+)"', playlist).group(1)
                segment_url = next(line for line in playlist.splitlines() if line and not line.startswith('#'))
                self.assertEqual(self.client.get(init_url).data, b'init')
                segment = self.client.get(segment_url, headers={'Range': 'bytes=2-4'})
                self.assertEqual(segment.status_code, 206)
                self.assertEqual(segment.data, b'234')
                self.assertEqual(segment.headers['Content-Range'], 'bytes 2-4/10')
                segment.close()
                self.assertEqual(self.client.get(playlist_url).status_code, 200)
                self.assertEqual(len(commands), 1, 'Playlist refresh must reuse the encoder')
                command = commands[0]
                self.assertIn('libx264', command)
                self.assertIn('0:1', command)
                self.assertEqual(command[command.index('-ss') + 1], '12.500')
                self.assertIn('2M', command)
                self.assertEqual(self.server.app.test_client().get(segment_url).status_code, 302)
                self.assertEqual(self.client.get(segment_url.replace('/clip.mkv/', '/Private/Hidden.mp4/')).status_code, 404)
                self.assertEqual(self.client.get(segment_url.replace('segment000000.m4s', 'stderr.log')).status_code, 404)
                self.assertEqual(self.client.get(playlist_url.replace(token, '../bad')).status_code, 400)
                with patch.object(self.server, 'send_file', side_effect=FileNotFoundError):
                    self.assertEqual(self.client.get(segment_url).status_code, 404)
                # The client read the playlist before FFmpeg rolled this segment out.
                Path(command[-1]).with_name('segment000000.m4s').unlink()
                proc.poll.return_value = None
                with patch('hls_streams.time.sleep', side_effect=AssertionError('Waited for an expired segment')):
                    self.assertEqual(self.client.get(segment_url).status_code, 404)
                proc.poll.return_value = 3
                with patch.object(self.server.app.logger, 'error') as log:
                    self.assertEqual(self.client.get(playlist_url).status_code, 503)
                    log.assert_called_once()
        finally:
            streams.close()

    def test_folder_preview_never_returns_excluded_cached_descendant(self):
        cache = self.server.cache_root_dir('thumbs', self.root) / 'Private'
        cache.mkdir(parents=True)
        self.server.Image.new('RGB', (4, 4)).save(cache / 'Hidden.mp4.jpg')
        response = self.client.get('/folder-preview/0/')
        self.assertEqual(response.status_code, 404)
        response.close()

    def cached_thumbnail(self, relative='Café Clip 2.mp4', kind='thumbs'):
        source = self.root / relative
        output = self.server.cache_path(kind, 0, self.root, source.resolve())
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(b'fictional-jpeg')
        self.assertTrue(self.server.image_scheduler.cached(source, output))
        return output

    def test_confirmed_thumbnail_and_readiness_do_not_touch_media_filesystem(self):
        self.warm()
        self.cached_thumbnail()
        confirmed = self.client.get('/thumb/0/Café Clip 2.mp4')
        self.assertEqual(confirmed.status_code, 200)
        confirmed.close()
        original_stat, original_resolve = Path.stat, Path.resolve
        def guard(original):
            def call(path, *args, **kwargs):
                if path == self.root or path.is_relative_to(self.root):
                    raise AssertionError('cached thumbnail contacted media share')
                return original(path, *args, **kwargs)
            return call
        with patch.object(Path, 'stat', guard(original_stat)), patch.object(Path, 'resolve', guard(original_resolve)):
            response = self.client.get('/thumb/0/Café Clip 2.mp4')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, b'fictional-jpeg')
            self.assertEqual(response.headers.get('X-LANStream-Thumbnail-Cache'), 'tab-session')
            self.assertIn('no-store', response.headers['Cache-Control'])
            response.close()
            ready = self.client.get('/api/image-ready/thumbs/0/Café Clip 2.mp4').get_json()
            self.assertTrue(ready['ready'])

    def test_indexed_thumbnail_rejects_changed_size_and_removed_or_hidden_files(self):
        self.warm()
        self.cached_thumbnail()
        source = self.root / 'Café Clip 2.mp4'
        before = source.stat()
        source.write_bytes(b'a different size even when timestamps are retained')
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.server.directory_index.listing(self.root, refresh=True)
        self.assertTrue(self.server.directory_index.wait_for_idle())
        self.assertEqual(self.client.get('/thumb/0/Café Clip 2.mp4').status_code, 404)
        other = self.root / 'Café Clip 10.mp4'
        self.cached_thumbnail(other.name)
        self.server.directory_index.hide_file(self.root, other.name, pending=True)
        self.assertEqual(self.client.get('/thumb/0/Café Clip 10.mp4').status_code, 404)
        self.server.directory_index.hide_file(self.root, other.name, hidden=False)
        other.unlink()
        self.server.directory_index.listing(self.root, refresh=True)
        self.assertTrue(self.server.directory_index.wait_for_idle())
        self.assertEqual(self.client.get('/thumb/0/Café Clip 10.mp4').status_code, 404)

    def test_confirmed_thumbnail_still_checks_current_profile_exclusions(self):
        self.warm()
        bob = self.server.app.test_client()
        bob.post('/login', data={'password': 'bob'})
        bob.get('/api/browse/0/Private')
        self.assertTrue(self.server.directory_index.wait_for_idle())
        self.cached_thumbnail('Private/Hidden.mp4')
        response = bob.get('/thumb/0/Private/Hidden.mp4')
        self.assertEqual(response.status_code, 200)
        response.close()
        self.assertEqual(self.client.get('/thumb/0/Private/Hidden.mp4').status_code, 404)
        self.assertEqual(self.client.get('/thumb/0/.lanstream-trash/hidden.mp4').status_code, 404)
        self.assertEqual(self.client.get('/thumb/0/../outside.mp4').status_code, 403)

    @unittest.skipUnless(os.name == 'nt', 'Windows short paths')
    def test_confirmed_thumbnail_cannot_bypass_canonical_exclusion_through_short_root(self):
        import ctypes
        short = ctypes.create_unicode_buffer(32768)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(self.root), short, len(short)):
            self.skipTest('Windows short path unavailable')
        alias = Path(short.value)
        if alias == self.root.resolve():
            self.skipTest('Windows did not provide a distinct short path')
        self.config.write_text(f'port=8061\n<alice>\n{alias}\n-{self.root / "Private"}\n<bob>\n{alias}\n', encoding='utf-8')
        bob = self.server.app.test_client()
        bob.post('/login', data={'password': 'bob'})
        bob.get('/api/browse/0/Private')
        self.assertTrue(self.server.directory_index.wait_for_idle())
        self.cached_thumbnail('Private/Hidden.mp4')
        response = self.client.get('/thumb/0/Private/Hidden.mp4')
        try:
            self.assertEqual(response.status_code, 404)
        finally:
            response.close()

    @unittest.skipUnless(os.name == 'nt', 'Windows junction test')
    def test_cached_thumbnail_follows_root_alias_after_index_refresh(self):
        import subprocess
        first, second, alias = (self.root / name for name in ('First', 'Second', 'Alias'))
        for target, value in ((first, b'first-jpeg'), (second, b'second-jpeg')):
            target.mkdir()
            source = target / 'clip.mp4'
            source.write_bytes(b'media')
            os.utime(source, (1000000000, 1000000000))
            output = self.server.cache_path('thumbs', 0, target, source.resolve())
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(value)
        def link(target):
            return subprocess.run(['cmd', '/c', 'mklink', '/J', str(alias), str(target)], capture_output=True)
        if link(first).returncode:
            self.skipTest('junction creation unavailable')
        try:
            self.config.write_text(f'port=8061\n<alice>\n{alias}\n', encoding='utf-8')
            self.warm()
            response = self.client.get('/thumb/0/clip.mp4')
            self.assertEqual(response.data, b'first-jpeg')
            response.close()
            alias.rmdir()
            self.assertEqual(link(second).returncode, 0)
            self.server.directory_index.listing(alias, refresh=True)
            self.assertTrue(self.server.directory_index.wait_for_idle())
            response = self.client.get('/thumb/0/clip.mp4')
            try:
                self.assertEqual(response.data, b'second-jpeg')
            finally:
                response.close()
        finally:
            if alias.exists():
                alias.rmdir()

    def test_login_page_in_an_already_signed_in_tab_keeps_current_cache_scope(self):
        scope = self.warm().get_json()['thumbnail_scope']
        self.assertIn(f'name="lanstream-thumbnail-scope" content="{scope}"'.encode(), self.client.get('/login').data)

    def test_thumbnail_session_scope_changes_with_login_and_access_settings(self):
        first = self.warm().get_json()['thumbnail_scope']
        self.assertEqual(first, self.client.get('/api/browse/0/').get_json()['thumbnail_scope'])
        page = self.client.get('/browse/0/').data
        self.assertIn(f'name="lanstream-thumbnail-scope" content="{first}"'.encode(), page)
        self.client.get('/logout')
        self.client.post('/login', data={'password': 'bob'})
        second = self.client.get('/api/browse/0/').get_json()['thumbnail_scope']
        self.assertNotEqual(first, second)
        self.config.write_text(self.config.read_text(encoding='utf-8') + '-/Private\n', encoding='utf-8')
        third = self.client.get('/api/browse/0/').get_json()['thumbnail_scope']
        self.assertNotEqual(second, third)
        self.client.get('/logout')
        self.assertIn(b'name="lanstream-thumbnail-scope" content=""', self.client.get('/login').data)

    def test_private_metadata_and_images_are_not_browser_cached_between_profiles(self):
        self.warm()
        response = self.client.get('/api/browse/0/')
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))

    def test_index_actions_reject_non_object_json(self):
        self.assertEqual(self.client.post('/api/index/0', json=['start'], headers=self.csrf()).status_code, 400)


if __name__ == '__main__':
    unittest.main()
