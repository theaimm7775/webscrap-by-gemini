"""End-to-end tests of the engine through the same api.call() the app UI uses."""
import base64
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
import zipfile
from urllib.parse import quote, unquote

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, 'app/src/main/python'), os.path.join(ROOT, 'tests')]
os.environ['WEBSCRAP_DATA'] = tempfile.mkdtemp(prefix='wstest_')
for _k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'NO_PROXY', 'no_proxy'):
    os.environ.pop(_k, None)

import testsite  # noqa: E402
from webscrap import api, engine as E, parquet_lite, vault, warp  # noqa: E402

_real_public, _real_public_ip = E.public, E._is_public_ip
_real_ip_snapshot = E.EGRESS.live_ip_snapshot


def get(path):
    out = json.loads(api.call('GET', path))
    if 'error' in out:
        raise AssertionError(f'{path}: {out["error"]}')
    return out['data']


def post(path, **body):
    out = json.loads(api.call('POST', path, json.dumps(body)))
    if 'error' in out:
        raise AssertionError(f'{path}: {out["error"]}')
    return out['data']


def wait_for(fn, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        value = fn()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError('timed out')


def allow_localhost():
    E.public = lambda url: url.startswith('http://127.0.0.1') or _real_public(url)
    E._is_public_ip = lambda ip: ip.startswith('127.') or _real_public_ip(ip)


def _hf_library_or_stand_in():
    """The upload test needs only the three names below; CI and the app have the real library."""
    try:
        import huggingface_hub  # noqa: F401
    except ImportError:
        stub = types.ModuleType('huggingface_hub')

        class CommitOperationAdd:
            def __init__(self, path_in_repo, path_or_fileobj):
                self.path_in_repo, self.path_or_fileobj = path_in_repo, path_or_fileobj

        class CommitOperationDelete:
            def __init__(self, path_in_repo, is_folder='auto'):
                self.path_in_repo = path_in_repo

        stub.CommitOperationAdd, stub.CommitOperationDelete = CommitOperationAdd, CommitOperationDelete
        stub.hf_hub_url = lambda repo, path, repo_type: f'https://huggingface.co/datasets/{repo}/resolve/main/{quote(path)}'
        sys.modules['huggingface_hub'] = stub


class Dataset:
    """Stands in for the Hugging Face dataset: the files it was sent and the commit messages."""

    def __init__(self):
        self.files, self.messages = {}, []

    def list_repo_files(self, repo, repo_type):
        return ['.gitattributes'] + list(self.files)

    def create_commit(self, repo, ops, commit_message, repo_type):
        self.messages.append(commit_message)
        for op in ops:
            if hasattr(op, 'path_or_fileobj'):
                self.files[op.path_in_repo] = op.path_or_fileobj
            else:
                for name in [f for f in self.files if f == op.path_in_repo
                             or (op.path_in_repo.endswith('/') and f.startswith(op.path_in_repo))]:
                    del self.files[name]


class _Download:
    def __init__(self, blob):
        self.blob = blob

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        yield self.blob

    def close(self):
        pass


class EngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        allow_localhost()
        E.EGRESS.live_ip_snapshot = lambda: {}
        cls.server, cls.base = testsite.serve()
        api.boot()
        post('/api/settings', delay=0.05, workers=4)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        E.EGRESS.live_ip_snapshot = _real_ip_snapshot

    def job(self, jid):
        return next(j for j in get('/api/state')['jobs'] if j['id'] == jid)

    def finish(self, jid):
        job = wait_for(lambda: self.job(jid)['status'] not in ('queued', 'running') and self.job(jid))
        self.assertEqual(job['status'], 'completed', job.get('message'))
        return job

    def test_01_ssrf_guard_blocks_private_addresses(self):
        patched = E._is_public_ip
        E._is_public_ip = _real_public_ip
        E.DNS_CACHE.clear()
        self.addCleanup(setattr, E, '_is_public_ip', patched)
        self.addCleanup(E.DNS_CACHE.clear)
        for url in ('http://127.0.0.1/', 'http://10.0.0.1/', 'http://192.168.1.1/', 'http://[::1]/', 'file:///etc/passwd'):
            self.assertFalse(_real_public(url), url)

    def test_02_settings_are_clamped_and_saved(self):
        out = post('/api/settings', workers=999, http_client='requests', browsers=0, render_default='bogus')
        self.assertEqual(out['cfg']['workers'], 999)
        self.assertEqual(out['cfg']['browsers'], 1)
        self.assertEqual(out['cfg']['render_default'], 'auto')
        clamped = post('/api/settings', workers=99999)
        self.assertEqual(clamped['cfg']['workers'], E.BOUNDS['workers'][1])
        with open(api.SETTINGS_PATH) as f:
            self.assertEqual(json.load(f)['http_client'], 'requests')
        post('/api/settings', workers=4, http_client='auto')

    def test_03_inspect_one_page(self):
        out = post('/api/inspect', url=self.base + '/story/1', render='off')
        self.assertTrue(out['ok'], out)
        self.assertIn('Story 1', out['title'])
        self.assertIn('river town', out['markdown'])

    def test_04_redirect_and_robots(self):
        out = post('/api/inspect', url=self.base + '/moved', render='off')
        self.assertTrue(out['ok'], out)
        blocked = post('/api/inspect', url=self.base + '/private/secret', render='off')
        self.assertFalse(blocked['ok'])
        self.assertIn('robots', blocked['error'])

    def test_05_full_site_job_outputs_and_export(self):
        jid = post('/api/new', sites=self.base, limit=30, render='off')['ids'][0]
        job = self.finish(jid)
        self.assertGreaterEqual(job['done'], 7)
        files = get('/api/tree?force=1')['files']
        mine = [f for f in files if f.startswith(jid + '/')]
        for ext in ('.jsonl', '.md', '.txt', '.json', '.csv'):
            self.assertTrue(any(f.endswith(ext) for f in mine), f'no {ext} in {mine}')
        export = get('/api/export?job=' + jid + '&scope=full')
        with zipfile.ZipFile(export['file']) as z:
            self.assertIsNone(z.testzip())
            self.assertGreater(len(z.namelist()), 3)
        md = next(f for f in mine if f.endswith('.md'))
        self.assertTrue(get('/api/preview?path=' + md)['content'])
        self.assertGreater(get('/api/file?path=' + md)['size'], 100)
        self.assertNotIn('/private/secret', ' '.join(p for p in testsite.Handler.hits if p != '/private/secret'))

    def test_06_scan_details_export_and_selective_download(self):
        post('/api/scan', site=self.base, pages=40, render='off', use_archives=False)
        wait_for(lambda: get('/api/state')['scan']['state'] != 'running')
        scan = get('/api/state')['scan']
        self.assertGreater(scan['found_total'], 5, scan)
        details = get('/api/scan/details?limit=500')
        urls = [i['url'] for i in details['items']]
        self.assertTrue(any(u.endswith('report.pdf') for u in urls), urls)
        for fmt in ('txt', 'csv', 'json'):
            self.assertGreater(get('/api/scan/export?fmt=' + fmt)['size'], 20)
        kinds = {i['category'] for i in details['items'] if i['url'].endswith('report.pdf')}
        jid = post('/api/download', types=sorted(kinds), limit=10, render='off')['id']
        self.assertGreaterEqual(self.finish(jid)['done'], 1)

    def test_07_story_extractor_all_export_formats_and_resume(self):
        post('/api/bulk/start', urls=self.base + '/list', follow=True, render='off', kind='auto', save_hf=False, workers=4, min_words=20)
        wait_for(lambda: get('/api/bulk/status')['state'] != 'running')
        status = get('/api/bulk/status')
        self.assertEqual(status['state'], 'done', status)
        self.assertEqual(status['stories'], 7, status)
        for fmt in ('manifest_csv', 'manifest_json', 'pages_csv', 'jsonl', 'train', 'txt', 'json', 'csv', 'parquet',
                    'train_parquet', 'zip', 'zip_json', 'zip_csv', 'html', 'html_story'):
            with self.subTest(fmt=fmt):
                out = get('/api/bulk/export?fmt=' + fmt)
                self.assertGreater(out['size'], 30)
        with open(get('/api/bulk/export?fmt=parquet')['file'], 'rb') as f:
            data = f.read()
        self.assertEqual((data[:4], data[-4:]), (b'PAR1', b'PAR1'))
        # as if Android had killed the app in the middle
        E.BULK['state'] = 'running'
        E._bulk_persist()
        E.BULK.clear()
        E.BULK['state'] = 'idle'
        E.BULK_ROWS.clear()
        E.BULK_ITEMS.clear()
        self.assertTrue(E.bulk_restore())
        self.assertEqual(get('/api/bulk/status')['state'], 'stopped')
        self.assertEqual(get('/api/bulk/status')['stories'], 7)

    def test_08_proxy_import_and_traffic_goes_through_it(self):
        proxy, proxy_url = testsite.serve(testsite.ProxyHandler)
        real_probe, real_bypass = E.EGRESS.probe_ip, E.should_bypass_egress
        E.EGRESS.probe_ip = lambda *a, **k: {'ip': '203.0.113.7', 'country_code': 'IN', 'verified': True}
        E.should_bypass_egress = lambda url: False
        try:
            out = post('/api/egress/import', provider='proxy', config=proxy_url + ' | IN | local\nsocks5://user:pw@203.0.113.9:1080 | US | paid')
            self.assertEqual(out['added'], 2)
            shown = json.dumps(get('/api/egress/catalog'))
            self.assertNotIn('pw@', shown)
            res = post('/api/egress/connect', provider='proxy', server_id='local')
            self.assertTrue(res.get('ok'), res)
            testsite.ProxyHandler.seen.clear()
            self.assertTrue(post('/api/inspect', url=self.base + '/story/4', render='off')['ok'])
            self.assertTrue(any('/story/4' in p for p in testsite.ProxyHandler.seen), testsite.ProxyHandler.seen)
            post('/api/egress/disconnect')
            testsite.ProxyHandler.seen.clear()
            self.assertTrue(post('/api/inspect', url=self.base + '/story/5', render='off')['ok'])
            self.assertEqual(testsite.ProxyHandler.seen, [])
        finally:
            E.EGRESS.probe_ip, E.should_bypass_egress = real_probe, real_bypass
            proxy.shutdown()
        # saved for the next app start, then removed
        fresh = E.EgressManager()
        self.assertEqual(sorted(fresh.configs['proxy']), ['local', 'paid'])
        post('/api/egress/delete', provider='proxy', server_id='paid')
        self.assertEqual(sorted(E.EgressManager().configs['proxy']), ['local'])

    def test_09_kill_switch_stops_direct_traffic(self):
        with E.EGRESS.lock:
            E.EGRESS.kill_switch = True
        try:
            out = post('/api/inspect', url='https://example.org/', render='off')
            self.assertFalse(out['ok'])
            self.assertIn('Kill-Switch', out['error'])
        finally:
            post('/api/egress/disconnect')

    def test_10_wireguard_warp_and_singbox_config(self):
        private, public = warp.keypair()
        conf = warp.profile_from_response(private, {'config': {
            'peers': [{'public_key': public, 'endpoint': {'host': 'engage.cloudflareclient.com:2408'}}],
            'interface': {'addresses': {'v4': '172.16.0.2', 'v6': '2606:4700:110::2'}}}})
        wg = E.parse_wireguard_conf(conf)
        cfg = E.build_singbox_wg_config(wg, server_ip='162.159.192.1')
        self.assertEqual(cfg['endpoints'][0]['peers'][0]['address'], '162.159.192.1')
        self.assertEqual(cfg['route']['final'], 'vpn-out')
        self.assertIn('Endpoint = 162.159.192.1:2408', E.build_wireproxy_config(wg, server_ip='162.159.192.1'))
        post('/api/egress/import', provider='wireguard', config=conf, label='Home', country='IN')
        self.assertEqual(E.EgressManager().configs['wireguard']['home']['parsed']['server_port'], 2408)
        post('/api/egress/delete', provider='wireguard', server_id='home')

    def test_11_errors_are_reported_not_raised(self):
        for method, path, body in (('POST', '/api/new', {'sites': 'not a site'}), ('GET', '/api/preview?path=../../etc/passwd', None),
                                   ('GET', '/api/nothing', None), ('POST', '/api/reset', {}),
                                   ('POST', '/api/egress/import', {'provider': 'wireguard', 'config': 'junk'}),
                                   ('POST', '/api/webhook/test', {})):
            out = json.loads(api.call(method, path, json.dumps(body or {})))
            self.assertIn('error', out, path)

    def test_12_parquet_writer_shape(self):
        blob = parquet_lite.from_rows([{'a': 1, 'b': 'x'}, {'a': 2, 'b': 'यह'}], int_keys=('a',))
        self.assertEqual(blob[:4], b'PAR1')
        try:
            import io
            import pyarrow.parquet as pq
        except ImportError:
            return
        self.assertEqual(pq.read_table(io.BytesIO(blob)).to_pylist(), [{'a': 1, 'b': 'x'}, {'a': 2, 'b': 'यह'}])

    def test_13_homepage_first_then_the_page_with_the_same_cookies(self):
        E.forget_sites()
        post('/api/settings', browser_session=False)
        self.addCleanup(post, '/api/settings', browser_session=True)
        testsite.Handler.hits.clear()
        html, _, browser, status, _ = E.smart_fetch_html(self.base + '/warm/22', render='off')
        self.assertEqual((status, browser), (200, False))
        self.assertIn(b'Story 1 of the river town', html)
        hits = [h for h in testsite.Handler.hits if h != '/robots.txt']
        self.assertEqual(hits, ['/', '/warm/22'])
        E.smart_fetch_html(self.base + '/warm/23', render='off')
        self.assertEqual(testsite.Handler.hits.count('/'), 1, 'the homepage is visited once per session')

    @unittest.skipUnless(E.host.has_browser(), 'needs the browser engine')
    def test_14_refused_downloads_continue_in_a_browser_session(self):
        E.forget_sites()
        self.addCleanup(E.forget_sites)
        for n in range(3):
            html, _, browser, status, _ = E.smart_fetch_html(f'{self.base}/guarded/{n}')
            self.assertEqual((status, browser), (200, False))
            self.assertIn(b'Story 2 of the river town', html)
        self.assertIn(self.base, E.BROWSER_SITES)
        self.assertEqual(get('/api/state')['needs_user'], {})
        testsite.Handler.hits.clear()
        E.fetch_http(self.base + '/guarded/9')
        self.assertEqual(testsite.Handler.hits, ['/guarded/9'], 'a known site goes straight to the session')

    @unittest.skipUnless(E.host.has_browser(), 'needs the browser engine')
    def test_15_a_human_check_is_reported_and_cleared_after_opening_the_site(self):
        E.forget_sites()
        self.addCleanup(E.forget_sites)
        wayback = E.fetch_wayback_html

        def no_snapshot(url):
            raise RuntimeError('no snapshot')
        E.fetch_wayback_html = no_snapshot
        self.addCleanup(setattr, E, 'fetch_wayback_html', wayback)
        with self.assertRaises(E.Blocked):
            E.smart_fetch_html(self.base + '/locked/1')
        self.assertEqual(get('/api/state')['needs_user'], {self.base: self.base + '/locked/1'})
        opened = post('/api/sites/open', url=self.base + '/locked/1')
        self.assertEqual(opened['ua'], E.effective_ua())
        post('/api/sites/verified', url=opened['url'])
        self.assertEqual(get('/api/state')['needs_user'], {})

    def test_16_missing_pages_do_not_slow_a_site_down(self):
        limiter = E.AIMDHostController()
        start = limiter._get('a.example')['rps']
        for code in (404, 410, 404, 400):
            limiter.record('a.example', status_code=code, ok=False)
        self.assertEqual(limiter._get('a.example')['rps'], start)
        for _ in range(20):
            limiter.record('a.example', status_code=429, ok=False)
        self.assertEqual(limiter._get('a.example')['rps'], limiter.min_rps)
        for _ in range(20):
            limiter.record('a.example', status_code=200)
        self.assertEqual(limiter._get('a.example')['rps'], start)

    @unittest.skipUnless(E.host.has_browser(), 'needs the browser engine')
    def test_17_a_blocking_site_pauses_the_job_and_keeps_its_pages(self):
        E.forget_sites()
        self.addCleanup(E.forget_sites)
        wayback = E.fetch_wayback_html

        def no_snapshot(url):
            raise RuntimeError('no snapshot')
        E.fetch_wayback_html = no_snapshot
        self.addCleanup(setattr, E, 'fetch_wayback_html', wayback)
        locked = [f'{self.base}/locked/{n}' for n in range(1, 7)]
        jid = E.new_job(self.base, len(locked), False, 'auto', locked)
        job = wait_for(lambda: self.job(jid)['status'] not in ('queued', 'running') and self.job(jid))
        self.assertEqual(job['status'], 'blocked', job.get('message'))
        self.assertIn('Open site', job['message'])
        queue = json.loads(E.read(jid + '/checkpoints/state.json'))['queue']
        self.assertTrue(set(locked) <= set(queue), queue)

    def bulk(self, timeout=90, **body):
        post('/api/bulk/start', **dict({'render': 'off', 'min_words': 20, 'delay': 0.05, 'save_hf': False}, **body))
        return self.bulk_end(timeout)

    def bulk_end(self, timeout=90):
        return wait_for(lambda: get('/api/bulk/status')['state'] != 'running' and get('/api/bulk/status'), timeout)

    def test_18_list_pages_are_read_ahead_and_stories_downloaded_together(self):
        testsite.Handler.peak = 0
        began = time.time()
        s = self.bulk(urls=self.base + '/many?page=1', follow=True, workers=16)
        took = time.time() - began
        self.assertEqual((s['state'], s['stories'], s['pages_done'], s['pages_failed']), ('done', 48, 12, 0), s)
        self.assertEqual(s['errors'], [])
        # One after another this is 60 requests of 0.4 s each: 24 s.
        self.assertLess(took, 10, f'took {took:.1f}s')
        self.assertGreaterEqual(testsite.Handler.peak, 6)

    def test_19_links_only_ends_at_the_last_list_page(self):
        testsite.Handler.hits.clear()
        s = self.bulk(urls=self.base + '/many?page=1', follow=True, links_only=True, workers=8)
        self.assertEqual((s['state'], s['phase'], s['stories'], s['found'], s['counts']['pending']),
                         ('done', 'links collected', 0, 48, 48), s)
        self.assertFalse([h for h in testsite.Handler.hits if h.startswith('/ls/')])
        links = E.bulk_export('manifest_txt')[0]
        with open(links, encoding='utf-8') as f:
            self.assertEqual(len(f.read().split()), 48)
        post('/api/bulk/extract')
        s = self.bulk_end()
        self.assertEqual((s['stories'], s['counts']['pending']), (48, 0), s)

    def test_20_stop_ends_work_at_once(self):
        urls = '\n'.join(f'{self.base}/hang/{n}' for n in range(40))
        post('/api/bulk/start', urls=urls, render='off', kind='story', delay=0.05, workers=8, save_hf=False)
        time.sleep(1.5)
        began = time.time()
        post('/api/bulk/stop')
        s = self.bulk_end(10)
        self.assertEqual(s['state'], 'stopped', s)
        self.assertLess(time.time() - began, 2.5)

        jid = E.new_job(self.base, 20, False, 'off', [f'{self.base}/hang/{n}' for n in range(100, 120)])
        wait_for(lambda: self.job(jid)['step'] == '4 Download')
        time.sleep(1)
        began = time.time()
        post('/api/cancel', id=jid)
        wait_for(lambda: self.job(jid)['status'] == 'cancelled' and not E.THREADS[jid].is_alive(), 15)
        self.assertLess(time.time() - began, 4)
        # an interrupted download is neither lost nor counted as failed
        job = self.job(jid)
        self.assertEqual((job['queued'], job['failed'], job['done']), (20, 0, 0), job)

        post('/api/scan', site=self.base + '/hang/1', render='off', use_archives=False)
        time.sleep(1.5)
        began = time.time()
        post('/api/scan_cancel')
        wait_for(lambda: get('/api/state')['scan']['state'] != 'running', 15)
        self.assertLess(time.time() - began, 3)

    def test_21_a_large_export_can_be_imported_again(self):
        head = 'url,list_url,status,title,subtitle,published,author\n'
        row = '{0}/ls/{1},{0}/many,pending,A rather long story title number {1},{2},2026-01-01,Writer\n'
        data = (head + ''.join(row.format(self.base, n, 'subtitle ' * 12) for n in range(30_000))).encode('utf-8')
        self.assertGreater(len(data), 5_000_000)
        for at in range(0, len(data), 524288):
            post('/api/upload', id='import123', first=at == 0, data=base64.b64encode(data[at:at + 524288]).decode())
        s = self.bulk(file='import123', links_only=True, urls='')
        self.assertEqual((s['state'], s['found']), ('done', 30_000), s)
        records = [{'url': f'{self.base}/ls/{n}', 'list_url': '', 'title': 'क' * 200} for n in range(5000)]
        self.assertEqual(len(E.bulk_read(io.StringIO(json.dumps(records, ensure_ascii=False)))[0]), 5000)
        self.assertEqual(len(E.bulk_read(io.StringIO(''.join(json.dumps(r) + '\n' for r in records)))[0]), 5000)
        with self.assertRaises(ValueError):
            E.bulk_read(io.StringIO('PK\x03\x04 zip bytes'))

    def test_22_only_encrypted_files_reach_hugging_face(self):
        _hf_library_or_stand_in()
        out = json.loads(api.call('POST', '/api/secrets', json.dumps({'hf_key': 'short'})))
        self.assertIn('8 characters', out['error'])
        fake = Dataset()
        secret = b'SECRET-STORY-CONTENT ' * 50
        long_name = 'extract/2026/' + 'कहानी' * 40 + '.txt'
        self.addCleanup(E.HF.clear)
        self.addCleanup(E.CFG.__setitem__, 'storage_mode', E.CFG['storage_mode'])
        self.addCleanup(E.invalidate_files_cache)
        E.CFG['storage_mode'] = 'hf'
        E.HF.update(api=fake, repo='me/data', token='t', vault=None)
        E.invalidate_files_cache()
        self.assertEqual(E.storage_mode(), 'local')  # no key: nothing leaves the phone
        with self.assertRaises(RuntimeError):
            E._hf_commit({'a.txt': secret}, 'x')
        self.assertEqual(fake.files, {})

        E.HF['vault'] = vault.Vault('a long private passphrase', 'me/data')
        E.commit({'29122026/1/data/secretsite.com.txt': secret, long_name: secret}, 'job for secretsite.com')
        self.assertEqual(len(fake.files), 2)
        for name, blob in fake.files.items():
            self.assertTrue(name.startswith('wse/'), name)
            self.assertTrue(all(len(part.encode()) <= 200 for part in name.split('/')), name)
            self.assertNotIn(b'SECRET-STORY', blob)
            for word in ('secretsite', 'extract', 'data', '29122026'):
                self.assertNotIn(word, name[4:])
        self.assertEqual(fake.messages, ['webscrap sync'])
        self.assertEqual(sorted(E._hf_list(force=True)), sorted(['29122026/1/data/secretsite.com.txt', long_name]))

        class Reply:
            def __init__(self, blob):
                self.blob = blob

            def raise_for_status(self):
                pass

            def iter_content(self, chunk_size):
                yield self.blob

            def close(self):
                pass
        real_get = E.requests.get
        E.requests.get = lambda url, **kw: Reply(fake.files[unquote(url.split('/resolve/main/')[1])])
        self.addCleanup(setattr, E.requests, 'get', real_get)
        self.assertEqual(E.read(long_name), secret)

        other = vault.Vault('a different passphrase', 'me/data')
        self.assertIsNone(other.local_name(next(iter(fake.files))))
        with self.assertRaises(vault.WrongKey):
            other.open(long_name, fake.files[E.HF['vault'].remote_name(long_name)])
        E.hf_delete(lambda f: f.startswith('29122026/'))
        self.assertEqual(E._hf_list(force=True), [long_name])

    def test_23_a_redirect_to_a_forbidden_page_is_retried_not_reported_as_forbidden(self):
        testsite.Handler.bounced.clear()
        data, final, *_ = E.smart_fetch_html(self.base + '/bounce/1', render='off')
        self.assertIn(b'Story 4', data)
        with self.assertRaises(E.Blocked) as caught:
            E.smart_fetch_html(self.base + '/bounce/always', render='off')
        self.assertIn('redirected', str(caught.exception))
        with self.assertRaises(PermissionError):
            E.smart_fetch_html(self.base + '/private/secret', render='off')
        post('/api/settings', obey_robots=False)
        self.addCleanup(post, '/api/settings', obey_robots=True)
        self.assertIn(b'keep us out', E.smart_fetch_html(self.base + '/private/secret', render='off')[0])

    @unittest.skipUnless(E.host.has_browser(), 'needs the browser engine')
    def test_24_work_waits_for_the_person_and_continues_by_itself(self):
        E.forget_sites()
        self.addCleanup(E.forget_sites)
        testsite.Handler.unlocked = False
        post('/api/settings', challenge_ask=True, archive_fallback=False)
        self.addCleanup(post, '/api/settings', challenge_ask=False, archive_fallback=True)
        urls = '\n'.join(f'{self.base}/gate/{n}' for n in (1, 2, 3))
        post('/api/bulk/start', urls=urls, render='auto', kind='story', min_words=20, delay=0.05, save_hf=False)
        wait_for(lambda: E.WAITING.get(self.base))
        time.sleep(1)
        state = get('/api/state')
        self.assertEqual((state['bulk_state'], list(state['needs_user'])), ('running', [self.base]))
        testsite.Handler.unlocked = True
        post('/api/sites/verified', url=self.base + '/gate/1')
        s = self.bulk_end()
        self.assertEqual((s['state'], s['stories']), ('done', 3), s)

    def test_25_plain_boxes_numbered_pages_and_long_excerpts(self):
        testsite.Handler.hits.clear()
        s = self.bulk(urls=self.base + '/cards?page=1', follow=True, links_only=True, workers=8)
        links = [r['url'] for r in E.bulk_items()]
        self.assertEqual((s['state'], s['pages_done'], len(links)), ('done', 3, 15), (s, links))
        self.assertFalse([u for u in links if 'popular' in u])
        s = self.bulk(urls=self.base + '/excerpts', follow=True, workers=8)
        self.assertEqual((s['state'], s['pages_done'], s['stories']), ('done', 3, 12), s)

    def test_26_fast_grab_saves_every_page_to_one_zip(self):
        urls = [f'{self.base}/quick/{n}' for n in range(1, 41)] + [self.base + '/nowhere']
        testsite.Handler.peak = 0
        began = time.time()
        post('/api/grab/start', urls='\n'.join(urls), browsers=4, tabs=8, mode='fast')
        s = wait_for(lambda: get('/api/grab/status')['state'] != 'running' and get('/api/grab/status'))
        took = time.time() - began
        self.assertEqual((s['state'], s['total'], s['ok'], s['failed']), ('done', 41, 40, 1), s)
        self.assertLess(took, 6, f'40 pages of 0.3 s took {took:.1f}s')  # 12 s one after another
        self.assertGreaterEqual(testsite.Handler.peak, 16)
        with zipfile.ZipFile(E.host.export_path(get('/api/grab/export')['name'])) as z:
            names = z.namelist()
            table = z.read('manifest.csv').decode('utf-8-sig').splitlines()
            self.assertEqual((len(names), len(table)), (41, 42))
            self.assertIn(b'Story 1 of the river town', z.read(sorted(names)[0]))
        # the command line
        self.assertIn('grab [BROWSERSxPAGES]', post('/api/grab/command', line='help')['text'])
        said = post('/api/grab/command', line=f'grab 2x3 fast {self.base}/quick/1 {self.base}/quick/2')['text']
        self.assertIn('2 addresses', said)
        s = wait_for(lambda: get('/api/grab/status')['state'] != 'running' and get('/api/grab/status'))
        self.assertEqual((s['ok'], s['browsers'], s['tabs']), (2, 2, 3), s)
        # stop keeps what was done
        post('/api/grab/start', urls='\n'.join(f'{self.base}/hang/{n}' for n in range(8)), mode='fast')
        time.sleep(1)
        began = time.time()
        post('/api/grab/stop')
        s = wait_for(lambda: get('/api/grab/status')['state'] != 'running' and get('/api/grab/status'))
        self.assertLess(time.time() - began, 2)
        self.assertEqual(s['state'], 'stopped')

    def test_26b_speed_test_measures_levels_and_suggests_a_setting(self):
        from webscrap import grab
        levels = grab.LEVELS
        grab.LEVELS = (('small', 'fast', 1, 2), ('bigger', 'fast', 2, 4))
        try:
            post('/api/grab/speedtest', urls='\n'.join(f'{self.base}/quick/{n}' for n in range(1, 20)))
            s = wait_for(lambda: get('/api/grab/speed')['state'] != 'running' and get('/api/grab/speed'))
        finally:
            grab.LEVELS = levels
        self.assertEqual((s['state'], [r['failed'] for r in s['rows']]), ('done', [0, 0]), s)
        self.assertGreater(s['rows'][1]['rate'], s['rows'][0]['rate'] * 1.5, s['rows'])

    def test_27_full_speed_until_the_site_pushes_back(self):
        limiter = E.AIMDHostController()
        saved = E.CFG['delay']
        self.addCleanup(E.CFG.__setitem__, 'delay', saved)
        E.CFG['delay'] = 0
        began = time.time()
        for _ in range(300):
            limiter.wait('fast.example')
            limiter.record('fast.example', 200)
        self.assertLess(time.time() - began, 0.3)
        limiter.record('fast.example', status_code=429, ok=False)
        began = time.time()
        for _ in range(5):
            limiter.wait('fast.example')
        self.assertGreater(time.time() - began, 0.4)
        for _ in range(60):
            limiter.record('fast.example', 200)
        self.assertGreaterEqual(limiter._get('fast.example')['rps'], limiter.UNPACED)

    def test_28_the_chosen_connection_stays_and_traffic_waits_for_it(self):
        proxy, proxy_url = testsite.serve(testsite.ProxyHandler)
        real_probe, real_bypass, real_hold = E.EGRESS.probe_ip, E.should_bypass_egress, E.HOLD_SECONDS
        E.EGRESS.probe_ip = lambda *a, **k: {'ip': '203.0.113.7', 'country_code': 'IN', 'verified': True}
        E.should_bypass_egress = lambda url: False
        E.HOLD_SECONDS = 2
        try:
            post('/api/egress/import', provider='proxy', config=proxy_url + ' | IN | kept')
            self.assertTrue(post('/api/egress/connect', provider='proxy', server_id='kept').get('ok'))
            # the app closes (not a disconnect) and starts again
            E.EGRESS.disconnect()
            fresh = E.EgressManager()
            fresh.probe_ip = E.EGRESS.probe_ip
            self.assertTrue(fresh.restore())
            wait_for(lambda: fresh.state == 'connected')
            self.assertEqual(fresh.server_id, 'kept')
            fresh.disconnect()
            # while it is down nothing goes out directly
            E.EGRESS.wanted = {'provider': 'proxy', 'server_id': 'gone'}
            E.EGRESS.auto_heal = False
            testsite.Handler.hits.clear()
            out = json.loads(api.call('POST', '/api/inspect', json.dumps({'url': self.base + '/story/6', 'render': 'off'})))
            self.assertIn('not connected', json.dumps(out))
            self.assertNotIn('/story/6', testsite.Handler.hits)
            # disconnecting by hand forgets it
            post('/api/egress/disconnect')
            self.assertIsNone(E.EGRESS.wanted)
            self.assertFalse(E.EgressManager().restore())
            self.assertTrue(post('/api/inspect', url=self.base + '/story/6', render='off')['ok'])
        finally:
            E.EGRESS.auto_heal = True
            E.EGRESS.probe_ip, E.should_bypass_egress, E.HOLD_SECONDS = real_probe, real_bypass, real_hold
            E.EGRESS.disconnect(forget=True)
            post('/api/egress/delete', provider='proxy', server_id='kept')
            proxy.shutdown()

    def test_29_delete_with_backup_keeps_chosen_secrets_and_restores(self):
        _hf_library_or_stand_in()
        fake = Dataset()
        self.addCleanup(E.HF.clear)
        self.addCleanup(E.invalidate_files_cache)
        self.addCleanup(post, '/api/secrets', hf_token='', hf_key='')
        host = E.host
        host.set_secret('hf_token', 'hf_test')
        host.set_secret('hf_key', 'a long private passphrase')
        E.HF.update(api=fake, repo='me/data', token='hf_test', vault=vault.Vault('a long private passphrase', 'me/data'))
        E.invalidate_files_cache()
        real_get = E.requests.get
        E.requests.get = lambda url, **kw: _Download(fake.files[unquote(url.split('/resolve/main/')[1])])
        self.addCleanup(setattr, E.requests, 'get', real_get)
        os.makedirs(os.path.dirname(E.local_path('01012027/1/keep.txt')), exist_ok=True)
        with open(E.local_path('01012027/1/keep.txt'), 'wb') as f:
            f.write(b'PRECIOUS PAGE')

        def finished():
            out = get('/api/backup/status')
            return out['state'] != 'running' and out

        # an upload that fails must not delete anything
        real_commit = fake.create_commit
        fake.create_commit = lambda *a, **k: (_ for _ in ()).throw(ValueError('403 Forbidden'))
        post('/api/reset', confirm='RESET', backup=True)
        self.assertEqual(wait_for(finished)['state'], 'error')
        self.assertTrue(os.path.isfile(E.local_path('01012027/1/keep.txt')))
        fake.create_commit = real_commit

        post('/api/reset', confirm='RESET', backup=True, keep_token=True, keep_key=True)
        done = wait_for(finished)
        self.assertEqual(done['state'], 'done', done)
        self.assertFalse(os.path.isfile(E.local_path('01012027/1/keep.txt')))
        self.assertEqual((host.get_secret('hf_token'), host.get_secret('hf_key')), ('hf_test', 'a long private passphrase'))
        self.assertTrue(fake.files)
        for name, blob in fake.files.items():
            self.assertTrue(name.startswith('wse/'), name)
            self.assertNotIn(b'PRECIOUS', blob)
            self.assertNotIn('backup', name)

        post('/api/restore')
        done = wait_for(finished)
        self.assertEqual(done['state'], 'done', done)
        with open(E.local_path('01012027/1/keep.txt'), 'rb') as f:
            self.assertEqual(f.read(), b'PRECIOUS PAGE')

        post('/api/reset', confirm='RESET', keep_token=False, keep_key=False)
        self.assertEqual((host.get_secret('hf_token'), host.get_secret('hf_key')), ('', ''))

    def test_99_reset_wipes_library(self):
        post('/api/reset', confirm='RESET')
        self.assertEqual(get('/api/tree?force=1')['files'], [])


class BrowserTests(unittest.TestCase):
    """Render mode needs a real browser engine: desktop Chromium here, System WebView on the phone."""

    @classmethod
    def setUpClass(cls):
        try:
            import playwright  # noqa: F401
        except ImportError:
            raise unittest.SkipTest('Playwright not installed')
        allow_localhost()
        cls.server, cls.base = testsite.serve()
        api.boot()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_javascript_page_needs_browser(self):
        out = post('/api/inspect', url=self.base + '/app', render='always')
        self.assertTrue(out['ok'], out)
        self.assertTrue(out['browser'])
        self.assertIn('only exists after JavaScript', out['markdown'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
