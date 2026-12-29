"""Fast Grab: high-concurrency batch downloader, streaming disk-backed queue, CLI, and hardware-aware Speed Test."""
import csv
import io
import json
import os
import re
import shutil
import threading
import time
import zipfile
from urllib.parse import urlparse

from . import engine as E
from . import tasks, url_queue
from .platform_base import host

MODES = {'fast': 'off', 'http': 'off', 'auto': 'auto', 'browser': 'full'}
ENGINES = ('auto', 'okhttp', 'curl', 'requests')
MAX_BROWSERS = 64
MAX_TABS = 256
MAX_CONCURRENCY = 4096

GRAB = {'state': 'idle'}
SPEED = {'state': 'idle', 'rows': []}
_LOCK = threading.Lock()
_STOP = threading.Event()

E.GRABBING[0] = lambda: GRAB.get('state') == 'running' or SPEED.get('state') == 'running'

HELP = (
    'grab [BROWSERSxPAGES] [fast|auto|browser] [--engine=auto|okhttp|curl|requests] [addresses...]\n'
    '  grab 8x20 browser site.com/a   8 browsers × 20 pages (160 concurrent, never silently clamped)\n'
    '  grab 500 fast                  500 concurrent HTTP downloads, no browser\n'
    '  grab 1000 fast --engine=okhttp force OkHttp HTTP/2 at 1000 concurrency\n'
    '  grab fast                      use the box / imported file, download only\n'
    'stop                             end the running grab or speed test\n'
    'close                            close every browser now\n'
    'speedtest [addresses...]         measure CPU/RAM/thermals & scale up to real device limits\n'
    'status                           live progress & telemetry'
)


def _clamp(value, low, high, default):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _normalize_mode(mode):
    m = str(mode or 'auto').lower().strip()
    if m == 'http':
        return 'fast'
    if m not in MODES:
        raise ValueError('Mode is fast, auto or browser')
    return m


def _normalize_engine(engine):
    e = str(engine or 'auto').lower().strip()
    return e if e in ENGINES else 'auto'


def _effective_http_label(engine_choice):
    resolved = E.http_engine(override=engine_choice)
    return {'okhttp': 'OkHttp (HTTP/2)', 'curl': 'cURL (HTTP/2)', 'requests': 'Python requests'}.get(resolved, resolved)


def read_urls(text):
    rows, urls = E.bulk_read(io.StringIO(str(text or '').lstrip('\ufeff')))
    return list(dict.fromkeys(urls or [r['url'] for r in rows]))


def _build_queue(b):
    """Creates a disk-backed SQLite UrlQueue from an imported file or pasted text."""
    file_id = str(b.get('file') or '').strip()
    text = str(b.get('urls') or '')
    if file_id:
        src = E.import_path(file_id)
        if not os.path.isfile(src):
            raise ValueError('The imported file is gone. Import it again.')
        db_path = os.path.join(host.data_dir, f'grab_q_{int(time.time() * 1000)}.db')
        q = url_queue.UrlQueue(db_path)
        count, _ = q.ingest_file(src)
        if not count:
            q.close(delete=True)
            raise ValueError('No valid web addresses found in the imported file')
        return q
    if not text.strip():
        raise ValueError('Paste at least one web address or import a file')
    db_path = os.path.join(host.data_dir, f'grab_q_{int(time.time() * 1000)}.db')
    q = url_queue.UrlQueue(db_path)
    count, _ = q.ingest_text(text)
    if not count:
        q.close(delete=True)
        raise ValueError('No valid web addresses found')
    return q


def command(line, box='', file_id=''):
    """The command line of the Fast Grab screen."""
    words = str(line or '').split()
    if not words or words[0].lower() in ('help', '?'):
        return {'text': HELP}
    verb = words[0].lower()
    if verb == 'stop':
        stop()
        return {'text': 'Stopping…'}
    if verb == 'close':
        stop()
        E.release_browsers()
        return {'text': 'Browsers closed.'}
    if verb == 'status':
        s = status()
        if s.get('mode') == 'fast':
            lbl = f"{s.get('concurrency', 0)} concurrent · {s.get('engine_label', 'HTTP')}"
        else:
            lbl = f"{s.get('browsers', 0)}×{s.get('tabs', 0)} ({s.get('concurrency', 0)} concurrent)"
        return {'text': f"{s['state']}: {s.get('done', 0)}/{s.get('total', 0)} done · {s.get('ok', 0)} saved · {s.get('failed', 0)} failed · {s.get('rate', 0)} pages/s · {lbl} · {s.get('seconds', 0)} s"}
    if verb == 'speedtest':
        req = {'urls': '', 'file': file_id}
        addrs = []
        for word in words[1:]:
            opt_eng = re.fullmatch(r'-{0,2}(?:engine|client)=(\w+)', word.lower())
            if opt_eng:
                req['engine'] = opt_eng[1]
            else:
                addrs.append(word)
        req['urls'] = '\n'.join(addrs) if addrs else box
        if addrs:
            req['file'] = ''
        speed_start(req)
        return {'text': 'Speed test started; live CPU, RAM, thermal & scaling results appear above.'}
    if verb != 'grab':
        return {'text': f'Unknown command: {verb}\n\n{HELP}'}

    request, addresses = {'file': file_id}, []
    for word in words[1:]:
        low = word.lower()
        size = re.fullmatch(r'(\d+)[x×*](\d+)', low)
        option = re.fullmatch(r'-{0,2}(browsers|tabs|pages|mode|concurrency|engine|client)=(\w+)', low)
        plain_num = re.fullmatch(r'\d+', low)
        if size:
            request['browsers'], request['tabs'] = int(size[1]), int(size[2])
            request['concurrency'] = int(size[1]) * int(size[2])
        elif option:
            key = {'pages': 'tabs', 'client': 'engine'}.get(option[1], option[1])
            request[key] = option[2]
        elif plain_num and 'concurrency' not in request and 'browsers' not in request:
            request['concurrency'] = int(plain_num[0])
        elif low in MODES:
            request['mode'] = low
        else:
            addresses.append(word)
    if addresses:
        request['urls'] = '\n'.join(addresses)
        request['file'] = ''
    elif not file_id:
        request['urls'] = box
    start(request)
    s = status()
    if s['mode'] == 'fast':
        detail = f"{s['concurrency']} concurrent · {s['engine_label']}"
    else:
        detail = f"{s['browsers']} browsers × {s['tabs']} pages ({s['concurrency']} concurrent) · {s['mode']}"
    return {'text': f"Started: {s['total']:,} addresses · {detail}"}


def start(b):
    mode = _normalize_mode(b.get('mode'))
    engine_choice = _normalize_engine(b.get('engine'))
    browsers = _clamp(b.get('browsers'), 1, MAX_BROWSERS, int(E.CFG['browsers']))
    tabs = _clamp(b.get('tabs'), 1, MAX_TABS, int(E.CFG['tabs']))
    if b.get('concurrency') not in (None, ''):
        req_width = _clamp(b.get('concurrency'), 1, MAX_CONCURRENCY, browsers * tabs)
    else:
        req_width = max(1, min(MAX_CONCURRENCY, browsers * tabs))
    # Never mutate global E.CFG for a single grab run — keep concurrency scoped to this job.
    q = _build_queue(b)
    total = q.total
    engine_label = _effective_http_label(engine_choice) if mode == 'fast' else (
        'Browser (Chromium)' if mode == 'browser' else f'Auto ({_effective_http_label(engine_choice)} + Browser)'
    )
    global _STOP
    with _LOCK:
        if GRAB.get('state') == 'running' or SPEED.get('state') == 'running':
            q.close(delete=True)
            raise ValueError('A grab or speed test is already running')
        _STOP = threading.Event()
        GRAB.clear()
        GRAB.update(
            state='running', total=total, done=0, ok=0, failed=0, bytes=0, in_flight=0,
            seconds=0.0, rate=0.0, mode=mode, engine=engine_choice, engine_label=engine_label,
            browsers=browsers, tabs=tabs, concurrency=req_width, effective_concurrency=req_width,
            backpressure='', rows=[], name='', path='', started=time.monotonic(),
        )
    E.HOST_LIMITER.clear()
    threading.Thread(target=_run, args=(q, mode, engine_choice, browsers, tabs, req_width, _STOP), daemon=True).start()


# ---------- Hardware Telemetry Sampler ----------
class _TelemetrySampler:
    """Samples CPU %, app RSS/PSS, system free RAM, and device thermals while a step runs."""

    def __init__(self, interval=0.12):
        self.interval = interval
        self._stop = threading.Event()
        self._thread = None
        self.cpu_samples = []
        self.app_mb_samples = []
        self.free_mb_min = 0
        self.temp_start = None
        self.temp_peak = None
        self.thermal_status = 'unknown'
        self.thermal_level = -1
        self._last_wall = time.monotonic()
        self._last_cpu = time.process_time()
        self._cores = max(1, host.cpu_cores())

    def start(self):
        th = host.thermal_info()
        self.temp_start = th.get('tempC')
        self.temp_peak = self.temp_start
        self.thermal_status = th.get('thermalStatus', 'unknown')
        self.thermal_level = int(th.get('thermalLevel', -1))
        m = host.memory()
        self.free_mb_min = round(m.get('avail', 0) / 1048576) if m.get('avail') else 0
        if m.get('app'):
            self.app_mb_samples.append(m['app'] / 1048576.0)
        self._last_wall = time.monotonic()
        self._last_cpu = time.process_time()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _sample(self):
        wall, cpu = time.monotonic(), time.process_time()
        dt = wall - self._last_wall
        if dt >= 0.08:
            pct = max(0.0, min(100.0, 100.0 * (cpu - self._last_cpu) / (dt * self._cores)))
            self.cpu_samples.append(pct)
            self._last_wall, self._last_cpu = wall, cpu
        m = host.memory()
        if m.get('app'):
            self.app_mb_samples.append(m['app'] / 1048576.0)
        avail_mb = round(m.get('avail', 0) / 1048576)
        if avail_mb and (not self.free_mb_min or avail_mb < self.free_mb_min):
            self.free_mb_min = avail_mb
        th = host.thermal_info()
        tc = th.get('tempC')
        if tc is not None and (self.temp_peak is None or tc > self.temp_peak):
            self.temp_peak = tc
        lvl = int(th.get('thermalLevel', -1))
        if lvl >= self.thermal_level:
            self.thermal_level = lvl
            self.thermal_status = th.get('thermalStatus', self.thermal_status)

    def _loop(self):
        while not self._stop.wait(self.interval):
            try:
                self._sample()
            except Exception:
                pass

    def finish(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=1.0)
        try:
            self._sample()
        except Exception:
            pass
        cpu_avg = round(sum(self.cpu_samples) / len(self.cpu_samples), 1) if self.cpu_samples else host.cpu_percent()
        cpu_peak = round(max(self.cpu_samples), 1) if self.cpu_samples else cpu_avg
        ram_avg = round(sum(self.app_mb_samples) / len(self.app_mb_samples), 1) if self.app_mb_samples else 0.0
        ram_peak = round(max(self.app_mb_samples), 1) if self.app_mb_samples else 0.0
        return {
            'cpu_avg': cpu_avg,
            'cpu_peak': cpu_peak,
            'ram_app_mb': ram_avg,
            'ram_peak_mb': ram_peak,
            'free_mb': self.free_mb_min,
            'temp_c': self.temp_start,
            'temp_peak_c': self.temp_peak,
            'thermal_status': self.thermal_status,
            'thermal_level': self.thermal_level,
        }


# ---------- Speed Test: progressive scaling with real hardware telemetry ----------
PRACTICE = [f'https://books.toscrape.com/catalogue/page-{n}.html' for n in range(1, 51)]
# (label, mode, browsers, pages per browser) — scales far past 60 / 5x8; stops only on real limits.
LEVELS = (
    ('Download only, 8 concurrent', 'fast', 1, 8),
    ('Download only, 32 concurrent', 'fast', 1, 32),
    ('Download only, 64 concurrent', 'fast', 1, 64),
    ('Download only, 128 concurrent', 'fast', 1, 128),
    ('Download only, 256 concurrent', 'fast', 1, 256),
    ('Download only, 512 concurrent', 'fast', 1, 512),
    ('Download only, 1000 concurrent', 'fast', 1, 1000),
    ('1 browser × 4 pages', 'browser', 1, 4),
    ('1 browser × 8 pages', 'browser', 1, 8),
    ('2 browsers × 5 pages', 'browser', 2, 5),
    ('3 browsers × 6 pages', 'browser', 3, 6),
    ('4 browsers × 8 pages', 'browser', 4, 8),
    ('5 browsers × 12 pages', 'browser', 5, 12),
    ('8 browsers × 16 pages', 'browser', 8, 16),
    ('10 browsers × 20 pages', 'browser', 10, 20),
    ('16 browsers × 25 pages', 'browser', 16, 25),
)


def speed_start(b):
    file_id = str(b.get('file') or '').strip()
    if file_id:
        src = E.import_path(file_id)
        if not os.path.isfile(src):
            raise ValueError('Imported file is gone. Import it again.')
        q = url_queue.UrlQueue(os.path.join(host.data_dir, f'speed_q_{int(time.time() * 1000)}.db'))
        count, _ = q.ingest_file(src)
        urls = [u for _, u in q.iter_urls(batch_size=256)][:500] if count else []
        q.close(delete=True)
    elif str(b.get('urls') or '').strip():
        urls = read_urls(b.get('urls'))[:500]
    else:
        urls = list(PRACTICE)
    if not urls:
        raise ValueError('No web addresses found')
    engine_choice = _normalize_engine(b.get('engine'))
    global _STOP
    with _LOCK:
        if GRAB.get('state') == 'running' or SPEED.get('state') == 'running':
            raise ValueError('A grab or speed test is already running')
        _STOP = threading.Event()
        SPEED.clear()
        SPEED.update(
            state='running', rows=[], step='', best=None, best_fast=None, best_browser=None,
            best_note='', done=0, total=len(LEVELS), engine=engine_choice,
            engine_label=_effective_http_label(engine_choice), stopped_reason='',
        )
    threading.Thread(target=_speed_run, args=(urls, engine_choice, _STOP), daemon=True).start()


def speed_status():
    with _LOCK:
        return dict(SPEED, rows=list(SPEED.get('rows') or []))


def _level(urls, start_at, label, mode, browsers, tabs, engine_choice='auto'):
    """Loads a batch at one setting and records speed, latency, and real hardware telemetry."""
    width = max(1, browsers * tabs)
    # Keep batch sizes snappy at very high concurrency while still saturating the pool.
    count = max(16, min(max(width, width * 2), 256 if mode == 'fast' else 160))
    batch = [urls[(start_at + i) % len(urls)] for i in range(count)]
    E.HOST_LIMITER.clear()
    sampler = _TelemetrySampler(interval=0.12)
    sampler.start()
    began = time.monotonic()
    ok = size = 0
    errors = {}
    latencies = []
    with tasks.TaskPool(max_workers=min(width, 2048)) as pool:
        futures = [pool.submit(_one, i, u, mode, engine_choice, browsers, tabs) for i, u in enumerate(batch)]
        for future in tasks.completed(futures):
            record, html = future.result()
            latencies.append(record['seconds'] * 1000.0)
            if html is None:
                key = (record['error'] or 'unknown')[:80]
                errors[key] = errors.get(key, 0) + 1
            else:
                ok += 1
                size += len(html)
    seconds = max(0.001, time.monotonic() - began)
    hw = sampler.finish()
    latencies.sort()
    lat_avg = round(sum(latencies) / len(latencies), 1) if latencies else 0.0
    p95_idx = min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1)))) if latencies else 0
    lat_p95 = round(latencies[p95_idx], 1) if latencies else 0.0
    return {
        'label': label,
        'mode': mode,
        'engine': engine_choice,
        'engine_label': _effective_http_label(engine_choice) if mode == 'fast' else 'Browser',
        'browsers': browsers,
        'tabs': tabs,
        'concurrency': width,
        'pages': count,
        'ok': ok,
        'failed': count - ok,
        'seconds': round(seconds, 2),
        'rate': round(ok / seconds, 1),
        'mbps': round(size * 8 / seconds / 1e6, 1),
        'latency_avg_ms': lat_avg,
        'latency_p95_ms': lat_p95,
        'error': max(errors, key=errors.get) if errors else '',
        **hw,
    }


def _pick_zero_loss_best(rows):
    """Strictly requires failed == 0 and ok > 0. Never marks a failing tier as zero-loss best."""
    clean = [r for r in rows if r.get('failed', 0) == 0 and r.get('ok', 0) > 0]
    if not clean:
        return None
    top = max(r['rate'] for r in clean)
    return next(r for r in clean if r['rate'] >= 0.95 * top)


def _speed_run(urls, engine_choice, stop_event):
    state = 'done'
    stopped_reason = ''
    fast_peak = 0.0
    browser_peak = 0.0
    try:
        with tasks.bound(stop_event, 'grab'):
            E.prewarm_dns(urls[:200])
            position = 0
            for label, mode, browsers, tabs in LEVELS:
                tasks.check()
                with _LOCK:
                    SPEED['step'] = label
                row = _level(urls, position, label, mode, browsers, tabs, engine_choice)
                position += row['pages']
                if mode != 'fast':
                    host.close_browser()
                with _LOCK:
                    SPEED['rows'].append(row)
                    SPEED['done'] += 1
                E.log(
                    f"Speed test {label}: {row['rate']} p/s, {row['failed']} failed, "
                    f"CPU {row['cpu_avg']}%/{row['cpu_peak']}%, RAM {row['ram_peak_mb']} MB ({row['free_mb']} MB free), "
                    f"Thermal {row['thermal_status']}" + (f" {row['temp_peak_c']}°C" if row['temp_peak_c'] is not None else '')
                )
                # Real hardware guardrails instead of arbitrary hardcoded ceilings
                if row['free_mb'] and row['free_mb'] < 250:
                    stopped_reason = f"Stopped safely at {label}: free RAM fell to {row['free_mb']} MB"
                    break
                if row['thermal_level'] >= 3:
                    stopped_reason = f"Stopped safely at {label}: thermal throttling ({row['thermal_status']})"
                    break
                fail_ratio = row['failed'] / max(1, row['pages'])
                if mode == 'fast':
                    if row['rate'] > fast_peak:
                        fast_peak = row['rate']
                    elif fast_peak > 10 and row['rate'] < fast_peak * 0.45 and fail_ratio > 0.2:
                        stopped_reason = f"HTTP throughput dropped sharply with {row['failed']} failures at {label}"
                        # Skip remaining fast levels, still run browser levels
                        continue
                else:
                    if row['rate'] > browser_peak:
                        browser_peak = row['rate']
                    elif browser_peak > 4 and row['rate'] < browser_peak * 0.4 and fail_ratio > 0.25:
                        stopped_reason = f"Browser throughput collapsed with {row['failed']} failures at {label}"
                        break
    except tasks.Cancelled:
        state = 'stopped'
    except Exception as e:
        E.log(f'Speed test failed: {type(e).__name__}: {str(e)[:120]}')
        state = 'error'
    with _LOCK:
        rows = SPEED['rows']
        fast_rows = [r for r in rows if r['mode'] == 'fast']
        browser_rows = [r for r in rows if r['mode'] != 'fast']
        best_fast = _pick_zero_loss_best(fast_rows)
        best_browser = _pick_zero_loss_best(browser_rows)
        best = best_browser or best_fast
        note = ''
        if not best_browser and browser_rows:
            note = 'No zero-loss browser setting found (every browser tier had failures).'
        if not best_fast and fast_rows:
            note = (note + ' ' if note else '') + 'No zero-loss download-only setting found.'
        SPEED.update(
            state=state, step='', best=best, best_fast=best_fast,
            best_browser=best_browser, best_note=note, stopped_reason=stopped_reason,
        )
    E.release_browsers()


def speed_apply():
    best_fast = SPEED.get('best_fast')
    best_browser = SPEED.get('best_browser')
    if not best_fast and not best_browser:
        raise ValueError('No zero-loss setting found yet — run the speed test first')
    out = {}
    if best_browser:
        out['browsers'] = best_browser['browsers']
        out['tabs'] = best_browser['tabs']
    if best_fast:
        out['workers'] = best_fast['concurrency']
    return out


def stop():
    _STOP.set()
    E.abort_task('grab')


def status():
    with _LOCK:
        out = {k: v for k, v in GRAB.items() if k not in ('path', 'started', 'rows')}
        out['rows'] = list(GRAB.get('rows') or [])[-30:]
        if GRAB.get('state') == 'running':
            secs = max(0.01, time.monotonic() - GRAB['started'])
            out['seconds'] = round(secs, 2)
            out['rate'] = round(out.get('done', 0) / secs, 1)
    return out


def result_file():
    """(path, name) of the finished ZIP."""
    with _LOCK:
        if not GRAB.get('path') or GRAB.get('state') == 'running':
            raise ValueError('Nothing to export yet')
        return GRAB['path'], GRAB['name']


def _file_name(number, url):
    p = urlparse(url)
    slug = re.sub(r'[^A-Za-z0-9]+', '_', f'{p.netloc}{p.path}').strip('_')[:80]
    return f'{number:05d}_{slug or "page"}.html'


def _one(number, url, mode, engine_choice='auto', browsers=None, tabs=None):
    """Downloads one address with scoped engine/browser overrides. Returns (record, html or None)."""
    prev_warm = getattr(E.THREAD_LOCAL, 'warming', False)
    prev_burst = getattr(E.THREAD_LOCAL, 'burst', False)
    prev_eng = getattr(E.THREAD_LOCAL, 'http_client_override', None)
    prev_br = getattr(E.THREAD_LOCAL, 'browser_override', None)
    E.THREAD_LOCAL.warming = True
    E.THREAD_LOCAL.burst = True
    E.THREAD_LOCAL.http_client_override = engine_choice if engine_choice in ENGINES and engine_choice != 'auto' else None
    if browsers and tabs:
        E.THREAD_LOCAL.browser_override = (browsers, tabs)
    began = time.monotonic()
    record = {'n': number, 'url': url, 'final_url': '', 'status': 0, 'bytes': 0, 'how': '', 'file': '', 'error': ''}
    html = None
    try:
        body, final, rendered, code, *_ = E.smart_fetch_html(url, MODES[mode])
        record.update(final_url=final or url, status=int(code or 200), how='browser' if rendered else 'download')
        if record['status'] >= 400:
            record['error'] = f'HTTP {record["status"]}'
        else:
            html = body
            record.update(bytes=len(body), file=_file_name(number, url))
    except E.KillSwitchTripped as e:
        record['error'] = str(e)[:200]
    except Exception as e:
        record['error'] = (str(e) or type(e).__name__)[:200]
    finally:
        E.THREAD_LOCAL.warming = prev_warm
        E.THREAD_LOCAL.burst = prev_burst
        E.THREAD_LOCAL.http_client_override = prev_eng
        E.THREAD_LOCAL.browser_override = prev_br
    record['seconds'] = round(time.monotonic() - began, 2)
    return record, html


def _run(q, mode, engine_choice, browsers, tabs, req_width, stop_event):
    stamp = time.strftime('%Y%m%d_%H%M%S')
    name = f'grab_{stamp}.zip'
    path = host.export_path(name)
    records = []
    width = max(1, min(req_width, MAX_CONCURRENCY))
    state = 'done'
    try:
        with zipfile.ZipFile(path + '.part', 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            try:
                with tasks.bound(stop_event, 'grab'):
                    E.prewarm_dns(q.sample_hosts(limit=1024))
                    url_iter = q.iter_urls(batch_size=1024)
                    exhausted = False
                    with tasks.TaskPool(max_workers=width) as pool:
                        running = set()
                        while running or not exhausted:
                            # Transparent live RAM backpressure only if device truly runs low
                            mem = host.memory()
                            avail_mb = mem.get('avail', 0) / 1048576.0 if mem.get('avail') else 9999.0
                            if mem.get('low') or (0 < avail_mb < 250):
                                eff_width = max(2, min(width, 16))
                                bp = f'Low memory ({round(avail_mb)} MB free) — throttled to {eff_width}'
                            else:
                                eff_width = width
                                bp = ''
                            while not exhausted and len(running) < eff_width:
                                try:
                                    number, url = next(url_iter)
                                except StopIteration:
                                    exhausted = True
                                    break
                                running.add(pool.submit(_one, number, url, mode, engine_choice, browsers, tabs))
                            with _LOCK:
                                GRAB['in_flight'] = len(running)
                                GRAB['effective_concurrency'] = eff_width
                                GRAB['backpressure'] = bp
                            if not running:
                                break
                            ready, running = tasks.wait(running, timeout=0.05, return_when=tasks.FIRST_COMPLETED)
                            tasks.check()
                            for future in ready:
                                record, html = future.result()
                                # Update live counters BEFORE zip write so UI polls reflect progress immediately.
                                _count(record, in_flight=len(running))
                                if html is not None:
                                    archive.writestr(record['file'], html)
                                records.append(record)
            finally:
                table = io.StringIO()
                writer = csv.DictWriter(table, ['n', 'url', 'final_url', 'status', 'bytes', 'seconds', 'how', 'file', 'error'])
                writer.writeheader()
                writer.writerows(sorted(records, key=lambda r: r['n']))
                archive.writestr('manifest.csv', '\ufeff' + table.getvalue())
        state = 'done'
    except tasks.Cancelled:
        state = 'stopped'
    except Exception as e:
        E.log(f'Fast Grab failed: {type(e).__name__}: {str(e)[:120]}')
        state = 'error'
    finally:
        q.close(delete=True)
    try:
        shutil.move(path + '.part', path)
    except OSError as e:
        E.log(f'Could not finish the ZIP: {e}')
        state, path, name = 'error', '', ''
    with _LOCK:
        secs = max(0.01, time.monotonic() - GRAB['started'])
        GRAB.update(
            state=state, path=path, name=name, in_flight=0,
            seconds=round(secs, 2), rate=round(GRAB.get('done', 0) / secs, 1),
        )
    E.release_browsers()
    E.log(f'Fast Grab: {GRAB["ok"]} of {GRAB["total"]} pages in {GRAB["seconds"]} s ({GRAB["rate"]} p/s)')
    E.emit_webhook('grab', 'Fast Grab finished', json.dumps({k: GRAB[k] for k in ('ok', 'failed', 'seconds')}))


def _count(record, in_flight=0):
    with _LOCK:
        GRAB['done'] += 1
        GRAB['ok' if record['file'] else 'failed'] += 1
        GRAB['bytes'] += record['bytes']
        GRAB['in_flight'] = in_flight
        secs = max(0.01, time.monotonic() - GRAB['started'])
        GRAB['seconds'] = round(secs, 2)
        GRAB['rate'] = round(GRAB['done'] / secs, 1)
        GRAB['rows'].append({k: record[k] for k in ('url', 'status', 'bytes', 'seconds', 'how', 'error')})
        del GRAB['rows'][:-30]
