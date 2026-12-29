"""Everything the engine needs from the device. Android in the app, desktop fallbacks for tests."""
import base64
import json
import os
import queue
import shutil
import tempfile
import threading
import time

try:
    from java import jclass  # provided by Chaquopy
except ImportError:
    jclass = None


class _Base:
    data_dir = ''

    def __init__(self):
        self.memory_budget_mb = 1200
        self._cpu_last = (time.monotonic(), time.process_time())
        self._cpu_val = 0.0

    def memory(self):
        return {'total': 0, 'avail': 0, 'app': 0, 'low': False}

    def thermal_info(self):
        return {'tempC': None, 'batteryTempC': None, 'socTempC': None, 'thermalStatus': 'unknown',
                'thermalLevel': -1, 'cores': os.cpu_count() or 1}

    def cluster_status(self):
        return {'processes': 1, 'processesUsed': 0, 'busy': 0, 'allowed': 0, 'lowMemory': False, 'throttleReason': ''}

    def max_browsers(self):
        return 1

    def cpu_cores(self):
        return os.cpu_count() or 1

    def cpu_percent(self):
        wall, cpu = time.monotonic(), time.process_time()
        dt = wall - self._cpu_last[0]
        if dt >= 0.5:
            self._cpu_val = max(0.0, min(100.0, 100.0 * (cpu - self._cpu_last[1]) / (dt * max(1, self.cpu_cores()))))
            self._cpu_last = (wall, cpu)
        return round(self._cpu_val, 1)

    def ram_percent(self):
        """Memory pressure for the governor: app usage against its budget, raised when the phone is low."""
        m = self.memory()
        pct = 100.0 * m['app'] / max(1, self.memory_budget_mb * 1024 * 1024)
        if m.get('low'):
            pct = max(pct, 95.0)
        elif 0 < m.get('avail', 0) < 250 * 1024 * 1024:
            pct = max(pct, 92.0)
        return round(min(100.0, pct), 1)

    shared_cookies = False  # True when cookies live in a store the HTTP clients must copy from

    def user_agent(self):
        return ''

    def cookie_header(self, url):
        return ''

    def set_cookie(self, url, cookie):
        pass

    def clear_site_data(self, origins):
        pass

    def abort_browser(self, tag):
        pass

    def export_path(self, name):
        folder = os.path.join(self.data_dir, 'exports')
        os.makedirs(folder, exist_ok=True)
        for old in os.listdir(folder):
            p = os.path.join(folder, old)
            if os.path.isfile(p) and time.time() - os.path.getmtime(p) > 3600:
                os.remove(p)
        return os.path.join(folder, name)


class AndroidPlatform(_Base):
    def __init__(self):
        super().__init__()
        self.j = jclass('com.webscrap.app.Host')
        self.data_dir = str(self.j.dataDir())
        self.lib_dir = str(self.j.nativeLibDir())
        self._mem = (0.0, None)

    def memory(self):
        at, val = self._mem
        if val is None or time.monotonic() - at > 0.5:
            val = json.loads(str(self.j.memoryInfo()))
            self._mem = (time.monotonic(), val)
        return val

    def thermal_info(self):
        try:
            return json.loads(str(self.j.thermalInfo()))
        except Exception:
            return super().thermal_info()

    def cluster_status(self):
        try:
            return json.loads(str(self.j.clusterStatus()))
        except Exception:
            return super().cluster_status()

    def max_browsers(self):
        try:
            return int(self.j.maxBrowsers())
        except Exception:
            return 1

    def binary(self, name):
        # Android only allows executing files from the native library folder.
        path = os.path.join(self.lib_dir, 'lib' + name.replace('-', '') + '.so')
        return path if os.path.isfile(path) else None

    def max_webviews(self, browsers=1, tabs=None):
        if tabs is not None:
            return max(1, int(browsers) * int(tabs))
        return int(self.j.maxWebViews(int(browsers)))

    def browser_info(self):
        return str(self.j.browserInfo())

    def render(self, url, opts):
        return json.loads(str(self.j.render(url, json.dumps(opts))))

    # Cookies of the WebView, OkHttp and the other clients are one store that Android keeps on disk.
    shared_cookies = True

    def user_agent(self):
        return str(self.j.userAgent())

    def cookie_header(self, url):
        return str(self.j.cookieHeader(url) or '')

    def set_cookie(self, url, cookie):
        self.j.setCookie(url, cookie)

    def clear_site_data(self, origins):
        self.j.clearSiteData(json.dumps(origins))

    def has_browser(self):
        return True

    def session_fetch(self, url, opts):
        res = json.loads(str(self.j.sessionFetch(url, json.dumps(opts))))
        if 'body' in res:
            res['body'] = base64.b64decode(res['body'])
        return res

    def set_browser_proxy(self, cfg):
        cfg = cfg or {}
        self.j.setBrowserProxy(cfg.get('server', ''), cfg.get('username', ''), cfg.get('password', ''))

    def close_browser(self):
        self.j.closeBrowser()

    def abort_browser(self, tag):
        self.j.abortBrowser(tag or '')

    def get_secret(self, name):
        return str(self.j.getSecret(name) or '')

    def set_secret(self, name, value):
        self.j.setSecret(name, value or '')

    def tor_new_circuit(self):
        err = str(self.j.torNewCircuit() or '')
        if err:
            raise RuntimeError(err)

    def okhttp_fetch(self, method, url, headers, timeout, max_bytes, proxy):
        r = self.j.httpFetch(method, url, json.dumps(headers), int(timeout * 1000), int(max_bytes), proxy or '')
        return {'status': int(r.status), 'url': str(r.url), 'headers': json.loads(str(r.headers)),
                'body': bytes(r.body), 'peer': '', 'error': str(r.error), 'kind': str(r.kind)}

    def tor_available(self):
        return True

    def start_tor(self, extra_torrc, timeout=60):
        res = json.loads(str(self.j.startTor(extra_torrc, int(timeout * 1000))))
        if res.get('error'):
            raise RuntimeError(res['error'])
        return int(res['socksPort'])

    def stop_tor(self):
        self.j.stopTor()

    def tor_running(self):
        return bool(self.j.torRunning())


class DesktopPlatform(_Base):
    """Used by the test suite on a PC. Renders with desktop Chromium when Playwright is present."""

    def __init__(self):
        super().__init__()
        self.data_dir = os.environ.get('WEBSCRAP_DATA') or tempfile.mkdtemp(prefix='webscrap_')
        os.makedirs(self.data_dir, exist_ok=True)
        self._jobs = None
        self._proxy = None
        self._lock = threading.Lock()

    def memory(self):
        info = {}
        try:
            with open('/proc/meminfo') as f:
                for line in f:
                    k, v = line.split(':', 1)
                    info[k] = int(v.split()[0]) * 1024
            with open('/proc/self/statm') as f:
                app = int(f.read().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        except (OSError, ValueError):
            app = 0
        return {'total': info.get('MemTotal', 0), 'avail': info.get('MemAvailable', 0), 'app': app, 'low': False}

    def binary(self, name):
        return shutil.which(name)

    def _secrets(self):
        try:
            with open(os.path.join(self.data_dir, 'secrets.json'), encoding='utf-8') as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def get_secret(self, name):
        return self._secrets().get(name, '')

    def set_secret(self, name, value):
        with self._lock:
            data = self._secrets()
            data[name] = value or ''
            path = os.path.join(self.data_dir, 'secrets.json')
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(data, f)
            os.chmod(path, 0o600)

    def tor_new_circuit(self):
        raise RuntimeError('Tor is only available inside the Android app')

    def max_webviews(self, browsers=1, tabs=None):
        if tabs is not None:
            return max(1, int(browsers) * int(tabs))
        return max(4, int(browsers) * 16)

    def max_browsers(self):
        return 16

    def thermal_info(self):
        temp = None
        try:
            base = '/sys/class/thermal'
            if os.path.isdir(base):
                for name in os.listdir(base):
                    if name.startswith('thermal_zone'):
                        tf = os.path.join(base, name, 'temp')
                        if os.path.isfile(tf):
                            raw = float(open(tf).read().strip())
                            c = raw / 1000.0 if raw > 1000 else (raw / 10.0 if raw > 200 else raw)
                            if 15 < c < 130 and (temp is None or c > temp):
                                temp = round(c, 1)
        except Exception:
            pass
        return {'tempC': temp, 'batteryTempC': None, 'socTempC': temp,
                'thermalStatus': 'none' if temp is not None else 'unavailable',
                'thermalLevel': 0 if temp is not None else -1, 'cores': os.cpu_count() or 1}

    def has_browser(self):
        try:
            import playwright  # noqa: F401
            return True
        except ImportError:
            return False

    def _worker(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, proxy=self._proxy)
            context = browser.new_context(viewport={'width': 1366, 'height': 768})
            sessions = {}
            while True:
                item = self._jobs.get()
                if item is None:
                    break
                kind, url, opts, done = item
                try:
                    done['res'] = (self._fetch_in(context, sessions, url, opts) if kind == 'fetch'
                                   else self._render_in(context, url, opts))
                except Exception as e:
                    done['res'] = {'error': str(e)[:200]}
                finally:
                    done['event'].set()
            browser.close()

    def _render_in(self, context, url, opts):
        page = context.new_page()
        try:
            resp = page.goto(url, wait_until='load', timeout=opts['timeoutMs'])
            page.wait_for_timeout(250)
            res = {'url': page.url, 'status': resp.status if resp else 200, 'html': page.content()}
            if opts.get('screenshot'):
                res['screenshot'] = base64.b64encode(page.screenshot(full_page=True)).decode()
            if opts.get('pdf'):
                res['pdf'] = base64.b64encode(page.pdf()).decode()
            return res
        finally:
            page.close()

    def _fetch_in(self, context, sessions, url, opts):
        origin = '/'.join(url.split('/')[:3])
        page = sessions.get(origin)
        if page is None:
            page = context.new_page()
            page.goto(origin + '/', wait_until='load', timeout=opts['timeoutMs'])
            sessions[origin] = page
        res = page.evaluate("""async url => {
            const r = await fetch(url, {credentials: 'include'});
            const bytes = new Uint8Array(await r.arrayBuffer());
            let text = '';
            for (let i = 0; i < bytes.length; i += 32768) text += String.fromCharCode.apply(null, bytes.subarray(i, i + 32768));
            return {status: r.status, url: r.url, headers: Object.fromEntries(r.headers), body: btoa(text)};
        }""", url)
        res['body'] = base64.b64decode(res['body'])
        return res

    def browser_info(self):
        with self._lock:
            if self._jobs is None:
                import playwright  # noqa: F401  (raises if unavailable)
                self._jobs = queue.Queue()
                threading.Thread(target=self._worker, daemon=True).start()
        return 'Desktop Chromium (test mode)'

    def _submit(self, kind, url, opts):
        self.browser_info()
        done = {'event': threading.Event()}
        self._jobs.put((kind, url, opts, done))
        if not done['event'].wait(opts['timeoutMs'] / 1000 + 30):
            return {'error': 'browser timed out'}
        return done['res']

    def render(self, url, opts):
        return self._submit('render', url, opts)

    def session_fetch(self, url, opts):
        return self._submit('fetch', url, opts)

    def set_browser_proxy(self, cfg):
        self._proxy = cfg

    def close_browser(self):
        if self._jobs is not None:
            self._jobs.put(None)
            self._jobs = None

    def okhttp_fetch(self, *a):
        return None

    def tor_available(self):
        return bool(shutil.which('tor'))

    def start_tor(self, extra_torrc, timeout=60):
        raise RuntimeError('Tor is only available inside the Android app')

    def stop_tor(self):
        pass

    def tor_running(self):
        return False


host = AndroidPlatform() if jclass else DesktopPlatform()
