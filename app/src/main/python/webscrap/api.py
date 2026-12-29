"""In-process API between the app UI and the engine. No sockets, no server: Java calls call() directly."""
import base64
import csv
import io
import json
import os
import re
import shutil
import threading
import time
import traceback
from urllib.parse import parse_qs, urlparse

from . import engine as E
from . import backup, grab, vault, warp
from .platform_base import host

_LOCK = threading.RLock()
_BOOTED = threading.Event()
SETTINGS_PATH = os.path.join(host.data_dir, 'settings.json')
SCAN_PATH = os.path.join(host.data_dir, 'last_scan.json')
SECRET_NAMES = ('hf_token', 'hf_key', 'telegram_token', 'telegram_chat', 'webhook_url')

_BOOL_KEYS = ('polite_bot', 'redact_pii', 'include_pages_in_rag', 'block_images', 'auto_heal', 'notify',
              'browser_session', 'warm_up', 'obey_robots', 'challenge_ask', 'archive_fallback', 'spread_proxies', 'vpn_hold')
_CHOICES = {
    'http_client': ('auto', 'okhttp', 'curl', 'requests'),
    'render_default': ('auto', 'off', 'always', 'full', 'wayback'),
    'storage_mode': ('local', 'both', 'hf'),
    'webhook_type': ('json', 'discord', 'slack'),
}


class ApiError(Exception):
    pass


# ---------- settings ----------
def apply_settings(values, save=True):
    cfg = E.CFG
    with _LOCK:
        old_delay, old_polite = cfg['delay'], cfg['polite_bot']
        for key, (lo, hi) in E.BOUNDS.items():
            if key in values:
                val = max(lo, min(float(values[key]), hi))
                cfg[key] = val if key == 'delay' else int(val)
        for key in _BOOL_KEYS:
            if key in values:
                cfg[key] = bool(values[key])
        for key, allowed in _CHOICES.items():
            if values.get(key) in allowed:
                cfg[key] = values[key]
        for key, size in (('bot_contact', 160), ('user_agent', 300), ('hf_repo', 96)):
            if key in values:
                cfg[key] = re.sub(r'[\r\n]+', '', str(values[key] or '')).strip()[:size]
        if cfg['delay'] != old_delay:
            E.HOST_LIMITER.clear()
        if cfg['polite_bot'] != old_polite:
            with E.ROBOTS_LOCK:
                E.ROBOTS.clear()
        host.memory_budget_mb = int(cfg['memory_budget_mb'])
        E.EGRESS.auto_heal = bool(cfg['auto_heal'])
        if save:
            tmp = SETTINGS_PATH + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(cfg, f, indent=1)
            os.replace(tmp, SETTINGS_PATH)


def _load_settings():
    try:
        with open(SETTINGS_PATH, encoding='utf-8') as f:
            saved = json.load(f)
        if 'challenge_wait' not in saved:
            # Saved by a version with slower defaults: values that were never changed move to the new ones.
            for key, old in (('delay', (0.25, 0.15)), ('tabs', (3,)), ('browsers', (1,)), ('memory_budget_mb', (1200,))):
                if saved.get(key) in old:
                    del saved[key]
        if 'vpn_hold' not in saved:
            # 1.3 made parallel work really parallel: the old pacing values would hold it back.
            for key in ('delay', 'browsers', 'tabs', 'workers'):
                saved.pop(key, None)
        apply_settings(saved, save=False)
    except (OSError, ValueError, TypeError):
        apply_settings({}, save=False)


def settings_view():
    return {'cfg': dict(E.CFG), 'bounds': E.BOUNDS, 'secrets': {n: bool(host.get_secret(n)) for n in SECRET_NAMES}}


# ---------- Hugging Face ----------
def hf_connect():
    token = host.get_secret('hf_token')
    if not token:
        E.HF.clear()
        return
    try:
        E.HF.update(state='connecting', error='')
        from huggingface_hub import HfApi
        api = HfApi(token=token)
        user = api.whoami()['name']
        repo = E.CFG.get('hf_repo') or 'webscrap-data'
        if '/' not in repo:
            repo = f'{user}/{repo}'
        api.create_repo(repo, repo_type='dataset', private=True, exist_ok=True)
        # The dataset holds scraped data and imported configs, so it must stay private.
        info = api.repo_info(repo, repo_type='dataset')
        if not info.private:
            api.update_repo_settings(repo, private=True, repo_type='dataset')
        crypt, key_error = _open_vault(api, repo)
        E.HF.update(api=api, repo=repo, token=token, user=user, state='connected', vault=crypt, key_error=key_error)
        E.invalidate_files_cache()
        E.load_jobs()
        E.EGRESS.sync_from_hf()
        E.log(f'Hugging Face connected: private dataset {repo}')
    except Exception as e:
        E.HF.clear()
        E.HF.update(state='error', error=str(e)[:200])
        E.log(f'Hugging Face connection failed: {str(e)[:120]}')


def _open_vault(api, repo):
    """The encryption key the person entered, checked against what the dataset already holds."""
    key = host.get_secret('hf_key')
    if not key:
        return None, E.NO_KEY
    try:
        crypt = vault.Vault(key, repo)
        sealed = next((f for f in api.list_repo_files(repo, repo_type='dataset') if f.startswith(vault.PREFIX)), None)
        if sealed and crypt.local_name(sealed) is None:
            return None, 'This key does not open the data already in the dataset. Enter the key used before, or use another dataset.'
        return crypt, ''
    except ValueError as e:
        return None, str(e)


def hf_view():
    return {'connected': bool(E.HF.get('api')), 'repo': E.HF.get('repo', ''), 'user': E.HF.get('user', ''),
            'state': E.HF.get('state', 'off'), 'error': E.HF.get('error', ''), 'has_token': bool(host.get_secret('hf_token')),
            'encrypted': bool(E.HF.get('vault')), 'has_key': bool(host.get_secret('hf_key')), 'key_error': E.HF.get('key_error', '')}


SYNC = {'state': 'idle', 'done': 0, 'total': 0, 'error': ''}


def _sync_local(offload):
    """Uploads phone files to the Hugging Face dataset; with offload=True removes the phone copy afterwards."""
    try:
        files = [p for p in E._local_list() if E.is_user_accessible_path(p)]
        SYNC.update(state='running', done=0, total=len(files), error='')
        batch, size = {}, 0

        def flush():
            if not batch:
                return
            E._hf_commit(batch, f'sync {len(batch)} files from Web Scrap')
            if offload:
                for p in batch:
                    E._local_delete(p)
            SYNC['done'] += len(batch)
            batch.clear()

        for p in files:
            full = E.local_path(p)
            n = os.path.getsize(full)
            if batch and (size + n > 40_000_000 or len(batch) >= 100):
                flush()
                size = 0
            with open(full, 'rb') as f:
                batch[p] = f.read()
            size += n
        flush()
        E.invalidate_files_cache()
        SYNC['state'] = 'done'
        E.log(f'Synced {SYNC["done"]} files to Hugging Face' + (' and freed phone storage' if offload else ''))
    except Exception as e:
        SYNC.update(state='error', error=str(e)[:200])
        E.log(f'Sync failed: {str(e)[:120]}')


def _delete_data(keep_token, keep_key, remote):
    E.wipe(remote=remote)
    E.clear_work_data()
    E.forget_sites()
    grab.GRAB.clear()
    grab.GRAB['state'] = 'idle'
    E.scan_update(state='idle', site='', checked=0, found_total=0, errors=0, browser=False, counts={}, sources={},
                  stats={}, files={}, file_sources={}, file_sizes={}, elapsed=0.0, message='')
    _save_scan()
    if not keep_key:
        host.set_secret('hf_key', '')
        E.HF.pop('vault', None)
    if not keep_token:
        host.set_secret('hf_token', '')
        E.HF.clear()


def _after_restore():
    E.invalidate_files_cache()
    _load_settings()
    _restore_scan()
    E.bulk_restore()
    E.load_jobs()


def storage_view():
    total = count = 0
    for base, _, names in os.walk(E.local_root()):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(base, n))
                count += 1
            except OSError:
                pass
    disk = shutil.disk_usage(host.data_dir)
    return {'library_bytes': total, 'library_files': count, 'free_bytes': disk.free, 'total_bytes': disk.total,
            'mode': E.storage_mode(), 'sync': dict(SYNC)}


# ---------- state ----------
def is_busy():
    with E.JOBS_LOCK:
        jobs = any(t.is_alive() for t in E.THREADS.values())
    active = []
    if jobs:
        active.append('crawling')
    if E.SCAN.get('state') == 'running':
        active.append('scanning')
    if E.BULK.get('state') == 'running':
        active.append('extracting stories')
    if grab.GRAB.get('state') == 'running':
        active.append('grabbing pages')
    if grab.SPEED.get('state') == 'running':
        active.append('measuring speed')
    if backup.running():
        active.append('backing up')
    if SYNC.get('state') == 'running':
        active.append('syncing')
    return active


def busy_info():
    """Polled by the Android foreground service."""
    active = is_busy()
    with E.JOBS_LOCK:
        done = sum(j.get('done', 0) for j in E.JOBS.values() if j.get('status') == 'running')
    text = ', '.join(active)
    vpn = E.EGRESS.status()
    wanted = bool(E.EGRESS.wanted)
    if wanted and not active:
        text = f'VPN/Proxy {vpn["server_label"] or E.EGRESS.wanted["provider"]} - ' + (
            'on' if vpn['state'] == 'connected' else 'reconnecting')
    if E.BULK.get('state') == 'running':
        text += f' · {len(E.BULK_ROWS)} stories'
    elif done:
        text += f' · {done} pages'
    elif E.SCAN.get('state') == 'running':
        text += f' · {E.SCAN.get("found_total", 0)} found'
    return json.dumps({'busy': bool(active), 'tunnel': wanted, 'text': text, 'notify': bool(E.CFG.get('notify', True))})


def stop_all():
    """Notification button: stop every running task (finished data is kept)."""
    with E.JOBS_LOCK:
        for event in E.CANCEL.values():
            event.set()
    E.SCAN_STOP.set()
    E.BULK_STOP.set()
    grab.stop()
    E.abort_task('')


def build_state():
    with E.LOCK:
        logs = list(E.LOGS[-80:])
    with E.JOBS_LOCK:
        jobs = [dict(j) for j in E.JOBS.values()]
    jobs.sort(key=lambda j: j.get('created', ''), reverse=True)
    mem = host.memory()
    return {
        'version': E.VERSION, 'ready': _BOOTED.is_set(), 'jobs': jobs, 'logs': logs,
        'sys': {'cpu': E.cpu_pct(), 'ram': E.ram(), 'tabs': E.POOL.active, 'max': E.POOL.limit(), 'rendered': E.POOL.rendered,
                'app_mb': round(mem.get('app', 0) / 1048576), 'avail_mb': round(mem.get('avail', 0) / 1048576)},
        'cfg': dict(E.CFG), 'scan': E.scan_snapshot(include_files=False), 'egress': E.EGRESS.status(),
        'setup': E.setup_snapshot(), 'live_ip': E.EGRESS.live_ip_snapshot(), 'hf': hf_view(), 'sync': dict(SYNC),
        'grab': {k: v for k, v in grab.status().items() if k != 'rows'}, 'speed': grab.SPEED.get('state', 'idle'), 'backup': backup.status(),
        'bulk_now': {'stories': len(E.BULK_ROWS), 'found': len(E.BULK_ITEMS), 'phase': E.BULK.get('phase', '')},
        'bulk_state': E.BULK.get('state', 'idle'), 'needs_user': dict(E.NEEDS_USER),
    }


def _encryption_works():
    try:
        crypt = vault.Vault('self-test-key', 'self/test')
        sealed = crypt.seal('a/b.txt', b'ok')
        return crypt.open('a/b.txt', sealed) == b'ok' and crypt.local_name(crypt.remote_name('a/b.txt')) == 'a/b.txt'
    except Exception as e:
        E.log(f'Encryption self-test failed: {str(e)[:120]}')
        return False


def diagnostics():
    mem = host.memory()
    bins = E.EGRESS._bins()
    return {
        'version': E.VERSION,
        'engines': {
            'Python': __import__('sys').version.split()[0],
            'OkHttp (HTTP/2)': getattr(host, 'lib_dir', None) is not None,
            'curl_cffi (HTTP/2)': E._HAS_CURL_CFFI,
            'requests (HTTP/1.1)': True,
            'Encryption (AES-256)': _encryption_works(),
            'trafilatura': E.trafilatura is not None,
            'lxml': E.BS4_PARSER == 'lxml',
            'Zstandard': E.HAS_ZSTD,
            'Brotli': E.HAS_BROTLI,
            'sing-box': bins['sing_box'],
            'wireproxy': bins['wireproxy'],
            'Tor': bins['tor'],
        },
        'memory': mem,
        'data_dir': host.data_dir,
    }


# ---------- files ----------
MIME = {'.md': 'text/markdown', '.txt': 'text/plain', '.json': 'application/json', '.jsonl': 'application/x-ndjson',
        '.csv': 'text/csv', '.xml': 'application/xml', '.html': 'text/html', '.zip': 'application/zip',
        '.pdf': 'application/pdf', '.png': 'image/png', '.jpg': 'image/jpeg', '.parquet': 'application/octet-stream',
        '.sqlite': 'application/vnd.sqlite3', '.db': 'application/vnd.sqlite3', '.ovpn': 'application/x-openvpn-profile',
        '.zst': 'application/zstd'}


def _file_result(path, name=None, **extra):
    name = name or os.path.basename(path)
    return dict(extra, file=path, name=name, mime=MIME.get(os.path.splitext(name)[1].lower(), 'application/octet-stream'),
                size=os.path.getsize(path))


def _export_bytes(name, data):
    path = host.export_path(name)
    with open(path, 'wb') as f:
        f.write(data)
    return _file_result(path, name)


def _checked_path(p):
    if not E.is_user_accessible_path(p):
        raise ApiError('Access denied')
    if p not in E.files_list():
        raise ApiError('File not found')
    return p


def _scan_export(fmt):
    snap = E.scan_snapshot(include_files=True)
    files, src, size = snap.get('files') or {}, snap.get('file_sources') or {}, snap.get('file_sizes') or {}
    if not files:
        raise ApiError('Run a scan first')
    stem = 'scan_' + re.sub(r'[^A-Za-z0-9.-]+', '_', urlparse(snap.get('site') or '').netloc or 'site')

    def row(u, c):
        ext, depth, top, _ = E._url_ext_and_depth(u)
        return {'url': u, 'category': c, 'source': src.get(u, 'html'), 'extension': ext, 'depth': depth,
                'top_dir': top, 'size_bytes': int(size.get(u) or 0)}
    rows = [row(u, c) for u, c in sorted(files.items())]
    if fmt == 'json':
        data = {'site': snap.get('site', ''), 'total': len(rows), 'stats': snap.get('stats') or {},
                'sources': snap.get('sources') or {}, 'counts': snap.get('counts') or {}, 'items': rows}
        return _export_bytes(stem + '.json', json.dumps(data, indent=1).encode())
    if fmt == 'csv':
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(list(rows[0]))
        for r in rows:
            w.writerow([E.safe_csv_cell(v) if isinstance(v, str) else v for v in r.values()])
        return _export_bytes(stem + '.csv', buf.getvalue().encode())
    return _export_bytes(stem + '.txt', '\n'.join(r['url'] for r in rows).encode())


def _scan_details(q):
    get = lambda k: (q.get(k, [''])[0] or '').strip().lower()
    offset = max(0, int(get('offset') or 0))
    limit = max(1, min(int(get('limit') or 100), 500))
    snap = E.scan_snapshot(include_files=True)
    files, src, size = snap.get('files') or {}, snap.get('file_sources') or {}, snap.get('file_sizes') or {}
    cats, srcs, exts, matched = set(), set(), set(), []
    for url in sorted(files):
        cat, source = files[url], src.get(url, 'html')
        ext, depth, top, _ = E._url_ext_and_depth(url)
        cats.add(cat)
        srcs.add(source)
        exts.add(ext)
        if (get('q') and get('q') not in url.lower()) or (get('cat') and cat.lower() != get('cat')) \
                or (get('src') and source.lower() != get('src')) or (get('ext') and ext.lower() != get('ext')):
            continue
        matched.append({'url': url, 'category': cat, 'source': source, 'ext': ext, 'depth': depth, 'dir': top,
                        'size_bytes': int(size.get(url) or 0)})
    return {'site': snap.get('site', ''), 'total_filtered': len(matched), 'total_all': len(files), 'offset': offset,
            'limit': limit, 'items': matched[offset:offset + limit],
            'filters': {'categories': sorted(cats), 'sources': sorted(srcs), 'extensions': sorted(exts)}}


def _save_scan():
    try:
        snap = E.scan_snapshot(include_files=True)
        with open(SCAN_PATH, 'w', encoding='utf-8') as f:
            json.dump(snap, f)
    except (OSError, TypeError, ValueError) as e:
        E.log(f'Could not save scan: {str(e)[:80]}')


def _run_scan(*args):
    try:
        E.run_scan(*args)
    finally:
        _save_scan()
        E.emit_webhook('scan', 'Scan finished', f'{E.SCAN.get("site")} · {E.SCAN.get("found_total", 0)} URLs')


def _restore_scan():
    try:
        with open(SCAN_PATH, encoding='utf-8') as f:
            snap = json.load(f)
    except (OSError, ValueError):
        return
    if snap.get('state') == 'running':
        snap['state'] = 'done'
        snap['message'] = 'Interrupted: showing what was found'
    with E.SCAN_LOCK:
        E.SCAN.update(snap)


def _scan_running():
    return E.scan_snapshot()['state'] == 'running'


def _capture(url, kind):
    """Full-page screenshot or PDF of one page, saved into the library."""
    url = url.strip()
    if '://' not in url:
        url = 'https://' + url
    url = E.normalize_url(url, url)
    if not url or not E.public(url):
        raise ApiError('Enter a valid public web address')
    E.check_robots(url)
    res = E.POOL.render_rich(url, screenshot=kind == 'png', pdf=kind == 'pdf')
    blob = res.get('screenshot' if kind == 'png' else 'pdf')
    if not blob:
        raise ApiError('The page could not be captured')
    data = base64.b64decode(blob)
    host_name = re.sub(r'[^A-Za-z0-9.-]+', '_', urlparse(url).netloc)
    path = f'captures/{E.now().strftime("%d%m%Y")}/{host_name}_{E.now().strftime("%H%M%S")}.{kind}'
    E.commit({path: data}, 'capture ' + url)
    return {'ok': True, 'path': path, 'bytes': len(data)}


# ---------- routes ----------
def _get(path, q):
    one = lambda k, d='': q.get(k, [d])[0]
    if path == '/api/state':
        return build_state()
    if path == '/api/settings':
        return settings_view()
    if path == '/api/diagnostics':
        return diagnostics()
    if path == '/api/storage':
        return storage_view()
    if path == '/api/metrics':
        E.PROM.set('webdata_cpu_percent', E.cpu_pct())
        E.PROM.set('webdata_ram_percent', E.ram())
        return {'text': E.PROM.render_text()}
    if path == '/api/network/ip':
        return E.EGRESS.probe_dual_stack(force=True)
    if path == '/api/egress/status':
        return E.EGRESS.status()
    if path == '/api/egress/catalog':
        return E.EGRESS.catalog()
    if path == '/api/egress/vpngate':
        return {'rows': E.EGRESS.vpngate_list(one('country', 'AUTO'))}
    if path == '/api/egress/vpngate/export':
        return _file_result(E.EGRESS.vpngate_export(one('ip')))
    if path == '/api/scan/details':
        return _scan_details(q)
    if path == '/api/scan/export':
        return _scan_export(one('fmt', 'txt').lower())
    if path == '/api/tree':
        files = [f for f in E.files_list(force=one('force') == '1') if E.is_user_accessible_path(f)]
        local = set(E._local_list())
        sizes = {}
        for f in files:
            if f in local:
                try:
                    sizes[f] = os.path.getsize(E.local_path(f))
                except OSError:
                    pass
        return {'files': files, 'sizes': sizes}
    if path == '/api/preview':
        p = _checked_path(one('path'))
        if os.path.splitext(p)[1].lower() not in E.PREVIEWABLE_EXTS:
            raise ApiError('This file type cannot be previewed. Use Open or Save.')
        return {'path': p, 'content': E.read(p)[:200_000].decode('utf-8', 'replace')}
    if path == '/api/file':
        p = _checked_path(one('path'))
        name = re.sub(r'[^A-Za-z0-9._-]', '_', os.path.basename(p)) or 'file'
        full = E.local_path(p)
        return _file_result(full, name) if os.path.isfile(full) else _export_bytes(name, E.read(p))
    if path == '/api/export':
        jid, scope = one('job'), 'full' if one('scope') == 'full' else 'clean'
        with E.JOBS_LOCK:
            if jid not in E.JOBS:
                raise ApiError('Job not found')
        zpath, truncated, total = E.build_job_zip_file(jid, scope=scope)
        return _file_result(zpath, re.sub(r'[^A-Za-z0-9._-]', '_', jid) + f'-{scope}.zip', truncated=truncated, total=total)
    if path == '/api/bulk/status':
        return E.bulk_status()
    if path == '/api/bulk/items':
        found = E.bulk_items(one('status'), one('q'))
        at = max(0, int(one('at', '0')))
        return {'total': len(found), 'rows': found[at:at + 50]}
    if path == '/api/backup/status':
        return backup.status()
    if path == '/api/grab/status':
        return grab.status()
    if path == '/api/grab/speed':
        return grab.speed_status()
    if path == '/api/grab/export':
        done, name = grab.result_file()
        return _file_result(done, name)
    if path == '/api/bulk/export':
        tmp, name = E.bulk_export(one('fmt'), one('status'))
        out = host.export_path(name)
        shutil.move(tmp, out)
        return _file_result(out, name)
    if path == '/api/logs/export':
        with E.LOCK:
            text = '\n'.join(E.LOGS)
        return _export_bytes('webscrap_log.txt', text.encode())
    raise ApiError('Unknown request')


def _post(path, b):
    limit = max(1, min(int(b.get('limit') or 50), 20000))
    render = b.get('render') if b.get('render') in ('off', 'auto', 'always', 'full', 'wayback') else E.CFG['render_default']
    if path == '/api/settings':
        old_repo = E.CFG.get('hf_repo')
        apply_settings(b)
        if E.CFG.get('hf_repo') != old_repo and host.get_secret('hf_token'):
            threading.Thread(target=hf_connect, daemon=True).start()
        return settings_view()
    if path == '/api/sites/open':
        url = str(b.get('url', '')).strip()
        if '://' not in url:
            url = 'https://' + url
        url = E.normalize_url(url, url)
        if not url or not E.public(url):
            raise ApiError('Enter a valid public web address')
        # The on-screen browser must follow the same VPN / proxy rules as every download.
        E.EGRESS.check_kill_switch(url)
        E.POOL._sync_proxy()
        return {'url': url, 'ua': E.effective_ua()}
    if path == '/api/sites/verified':
        url = str(b.get('url', ''))
        if not url.startswith(('http://', 'https://')):
            raise ApiError('Not a web address')
        E.site_verified(url)
        return {'ok': True}
    if path == '/api/sites/forget':
        E.forget_sites()
        return {'ok': True}
    if path == '/api/secrets':
        key = str(b.get('hf_key') or '').strip()
        if key and len(key) < vault.MIN_KEY:
            raise ApiError(f'The encryption key needs at least {vault.MIN_KEY} characters')
        for name in SECRET_NAMES:
            if name in b:
                value = str(b[name] or '').strip()[:500]
                if name == 'webhook_url' and value and not value.startswith('https://'):
                    raise ApiError('The webhook address must start with https://')
                host.set_secret(name, value)
        if 'hf_token' in b or 'hf_key' in b:
            hf_connect()
            if b.get('hf_token') and not E.HF.get('api'):
                raise ApiError('Hugging Face rejected the token: ' + E.HF.get('error', ''))
            if key and E.HF.get('api') and not E.HF.get('vault'):
                raise ApiError(E.HF.get('key_error') or 'The encryption key could not be used')
        return settings_view()
    if path == '/api/webhook/test':
        sent = E.emit_webhook('test', 'Test notification', 'Web Scrap is connected', cooldown_s=0)
        if not sent:
            raise ApiError('Add a webhook address or a Telegram bot first')
        return {'ok': True}
    if path == '/api/storage/sync':
        if not E.HF.get('api'):
            raise ApiError('Connect Hugging Face first')
        if not E.hf_ready():
            raise ApiError(E.HF.get('key_error') or E.NO_KEY)
        if is_busy():
            raise ApiError('Wait until running jobs finish')
        offload = bool(b.get('offload'))
        SYNC.update(state='running', done=0, total=0, error='')
        threading.Thread(target=_sync_local, args=(offload,), daemon=True).start()
        return {'ok': True}
    if path == '/api/scan':
        site = E.root_of(b.get('site', ''))
        if not site:
            raise ApiError('Enter a valid website address')
        with E.SCAN_LOCK:
            if E.SCAN['state'] == 'running':
                raise ApiError('A scan is already running')
            E.SCAN_STOP = stop = threading.Event()  # a new one, so a stopped scan stays stopped
            same = bool(b.get('same_origin_only', True))
            E.SCAN.update(state='running', site=site, checked=0, found_total=0, errors=0, browser=False, counts={},
                          sources={}, stats={}, files={}, file_sources={}, file_sizes={}, same_origin_only=same,
                          elapsed=0.0, message='Starting deep scan...')
        pages = max(1, min(int(b.get('pages') or 150), 5000))
        threading.Thread(target=_run_scan, args=(site, pages, render, same, bool(b.get('deep_assets', True)),
                                                 bool(b.get('use_archives', True)), False, stop), daemon=True).start()
        return {'ok': True}
    if path == '/api/scan_cancel':
        E.SCAN_STOP.set()
        E.abort_task('scan')
        return {'ok': True}
    if path == '/api/download':
        snap = E.scan_snapshot(include_files=True)
        if not snap.get('site'):
            raise ApiError('Run a website scan first')
        wanted = set(b.get('types', []))
        urls = [u for u, c in snap['files'].items() if c in wanted][:limit]
        if not urls:
            raise ApiError('Select at least one file type')
        return {'ok': True, 'id': E.new_job(snap['site'], len(urls), False, render, urls)}
    if path == '/api/new':
        sites = [x.strip() for x in str(b.get('sites', '')).replace(',', '\n').splitlines() if x.strip()]
        if not sites:
            raise ApiError('Enter at least one website address')
        bad = [s for s in sites if not E.root_of(s)]
        if bad:
            raise ApiError('Not a website address: ' + bad[0][:80])
        return {'ok': True, 'ids': [E.new_job(s, limit, bool(b.get('fast')), render) for s in sites]}
    if path == '/api/cancel':
        with E.JOBS_LOCK:
            ev = E.CANCEL.get(b.get('id'))
        if ev:
            ev.set()
            E.abort_task(b.get('id'))
        return {'ok': True}
    if path == '/api/resume':
        jid = b.get('id')
        with E.JOBS_LOCK:
            if jid not in E.JOBS:
                raise ApiError('Job not found')
            E.JOBS[jid]['limit'] = limit
        E.start(jid)
        return {'ok': True}
    if path == '/api/delete':
        jid = b.get('id')
        with E.JOBS_LOCK:
            exists = jid in E.JOBS
            alive = jid in E.THREADS and E.THREADS[jid].is_alive()
        if not exists or alive:
            raise ApiError('Cancel the job first and wait for it to stop')
        E.wipe(jid)
        return {'ok': True}
    if path == '/api/file/delete':
        p = _checked_path(b.get('path', ''))
        E._local_delete(p)
        E.hf_delete(lambda f: f == p)
        E.invalidate_files_cache()
        return {'ok': True}
    if path == '/api/reset':
        if b.get('confirm') != 'RESET':
            raise ApiError('Type RESET to confirm')
        if is_busy():
            raise ApiError('Stop all jobs and scans first')
        keep_token, keep_key = b.get('keep_token') is not False, b.get('keep_key') is not False
        if b.get('backup'):
            # Nothing is deleted unless the whole backup is confirmed to be on Hugging Face; the dataset,
            # which now holds that backup, is left as it is.
            backup.back_up_then(lambda: _delete_data(keep_token, keep_key, remote=False))
            return {'ok': True, 'background': True}
        _delete_data(keep_token, keep_key, remote=True)
        return {'ok': True}
    if path == '/api/restore':
        if is_busy():
            raise ApiError('Stop all jobs and scans first')
        backup.restore(_after_restore)
        return {'ok': True}
    if path == '/api/grab/start':
        grab.start(b)
        return grab.status()
    if path == '/api/grab/speedtest':
        grab.speed_start(b)
        return grab.speed_status()
    if path == '/api/grab/speed_apply':
        apply_settings(grab.speed_apply())
        return settings_view()
    if path == '/api/grab/stop':
        grab.stop()
        return {'ok': True}
    if path == '/api/grab/command':
        return grab.command(b.get('line'), b.get('urls'), b.get('file', ''))
    if path == '/api/bulk/start':
        E.bulk_start(b)
        return {'ok': True}
    if path == '/api/bulk/retry':
        E.bulk_retry()
        return {'ok': True}
    if path == '/api/bulk/stop':
        E.BULK_STOP.set()
        E.abort_task('bulk')
        return {'ok': True}
    if path == '/api/bulk/extract':
        E.bulk_extract_stories()
        return {'ok': True}
    if path == '/api/upload':
        data = base64.b64decode(str(b.get('data', '')), validate=True)
        return {'bytes': E.import_chunk(str(b.get('id', '')), data, bool(b.get('first')))}
    if path == '/api/upload/clear':
        E.delete_import(str(b.get('id', '')))
        return {'ok': True}
    if path == '/api/stop_all':
        stop_all()
        return {'ok': True}
    if path == '/api/shutdown':
        stop_all()
        shutdown()
        return {'ok': True}
    if path == '/api/inspect':
        try:
            return E.inspect_single_page(b.get('url', ''), render=render)
        finally:
            E.release_browsers()
    if path == '/api/capture':
        try:
            return _capture(str(b.get('url', '')), 'pdf' if b.get('kind') == 'pdf' else 'png')
        finally:
            E.release_browsers()
    if path == '/api/sitemap':
        root = E.root_of(b.get('site', ''))
        if not root:
            raise ApiError('Enter a valid website address')
        pr = E.probe(root, render=render)
        urls = E.sitemap(pr['root'], threading.Event()) if pr['ok'] else []
        return {'route': pr['route'], 'root': pr['root'], 'browser': pr['browser'], 'feeds': pr.get('feeds', []),
                'error': pr['error'], 'urls': urls}
    if path == '/api/setup/browser':
        E.POOL.ensure()
        return {'ok': True}

    eg = E.EGRESS
    if path == '/api/egress/connect':
        return eg.connect(provider=b.get('provider', ''), server_id=b.get('server_id', ''), country=b.get('country', ''),
                          scope='userspace', kill_switch=bool(b.get('kill_switch')))
    if path == '/api/egress/disconnect':
        return eg.disconnect(forget=True)
    if path == '/api/egress/test':
        tel = eg.probe_ip()
        with eg.lock:
            if eg.enabled:
                eg.telemetry = tel
        return {'ok': tel.get('verified', False), 'telemetry': tel, 'status': eg.status()}
    if path == '/api/egress/smart_connect':
        return eg.smart_connect(country=b.get('country', 'IN'), scope='userspace', kill_switch=bool(b.get('kill_switch')))
    if path == '/api/egress/benchmark':
        return eg.benchmark()
    if path == '/api/egress/rotate':
        return eg.rotate()
    if path == '/api/egress/best_exit':
        return eg.find_best_exit_for_domain(b.get('domain', ''))
    if path == '/api/egress/tor_new_circuit':
        return eg.tor_new_circuit()
    if path == '/api/egress/warp_reset':
        host.set_secret('warp_conf', '')
        return {'ok': True}
    if path == '/api/egress/delete':
        return eg.delete_config(b.get('provider', ''), b.get('server_id', ''))
    if path == '/api/egress/import':
        provider, text = str(b.get('provider', '')), str(b.get('config', ''))
        lines = [x.strip() for x in text.splitlines() if x.strip() and not x.strip().startswith('#')]
        if provider == 'proxy' and (len(lines) > 1 or '|' in text):
            added, errors = 0, []
            for line in lines[:500]:
                parts = [p.strip() for p in line.split('|')]
                try:
                    eg.import_config('proxy', parts[0], parts[2] if len(parts) > 2 else '',
                                     parts[1] if len(parts) > 1 else b.get('country', ''), save_hf=False)
                    added += 1
                except Exception as e:
                    errors.append(str(e)[:80])
            if not added:
                raise ApiError(errors[0] if errors else 'No proxy lines found')
            return {'ok': True, 'added': added, 'failed': len(errors), 'catalog': eg.catalog()}
        res = eg.import_config(provider=provider, raw_text=text, label=b.get('label', ''), country=b.get('country', ''),
                               save_hf=bool(b.get('save_hf')))
        res['catalog'] = eg.catalog()
        return res
    raise ApiError('Unknown request')


def call(method, path, body=''):
    """Entry point for the UI. Always returns a JSON string: {"ok":..., "data":...} or {"error": "..."}."""
    try:
        boot()
        u = urlparse(path)
        if method.upper() == 'GET':
            data = _get(u.path, parse_qs(u.query))
        else:
            payload = json.loads(body or '{}')
            if not isinstance(payload, dict):
                raise ApiError('Expected an object')
            data = _post(u.path, payload)
        return json.dumps({'data': data}, separators=(',', ':'), default=str)
    except (ApiError, ValueError, RuntimeError, PermissionError, E.Blocked) as e:
        return json.dumps({'error': str(e)[:300] or type(e).__name__})
    except Exception as e:
        E.log(f'{method} {path} failed: {type(e).__name__}: {str(e)[:160]}')
        traceback.print_exc()
        return json.dumps({'error': f'{type(e).__name__}: {str(e)[:200]}'})


def boot():
    """Restores saved state once per app process."""
    if _BOOTED.is_set():
        return
    with _LOCK:
        if _BOOTED.is_set():
            return
        _load_settings()
        bins = E.EGRESS._bins()
        for key, ok in (('sing_box', bins['sing_box']), ('tor', bins['tor'])):
            E.setup_item_set(key, 'ready' if ok else 'fallback', 100, 'Included in the app' if ok else 'Not in this build')
        E.setup_item_set('chromium', 'ready', 100, 'Starts when first needed')
        _restore_scan()
        E.bulk_restore()
        try:
            E.load_jobs()
        except Exception as e:
            E.log(f'Could not load earlier jobs: {str(e)[:100]}')
        _BOOTED.set()
        E.BOOT_READY.set()
    E.EGRESS.restore()
    if host.get_secret('hf_token'):
        threading.Thread(target=hf_connect, daemon=True).start()


def shutdown():
    E.SHUTDOWN_EVENT.set()
    E.EGRESS.disconnect()
    E.POOL.shutdown()
