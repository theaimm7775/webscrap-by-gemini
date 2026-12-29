"""Web Scrap engine - ported from WebData Studio v7.1 (webdata_server.py) to run inside an Android app."""
import asyncio
import csv
import functools
import getpass
import gzip
import hashlib
import html
import importlib.util
import io
import ipaddress
import itertools
import json
import os
import platform
import random
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
import signal
import tempfile
from collections import OrderedDict, deque
from email.utils import parsedate_to_datetime
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, parse_qs, unquote, urldefrag, urlencode, urljoin, urlparse, urlunparse
from urllib.robotparser import RobotFileParser

# ---------- platform & optional dependencies ----------
import atexit
import sqlite3

from .platform_base import host

# Android has no /tmp: keep temporary files inside the app's own storage.
tempfile.tempdir = os.path.join(host.data_dir, 'tmp')
shutil.rmtree(tempfile.tempdir, ignore_errors=True)
os.makedirs(tempfile.tempdir, exist_ok=True)
BULK_DIR = os.path.join(host.data_dir, 'extract_current')
CACHE_DIR = os.path.join(host.data_dir, 'cache')
TELEMETRY_DIR = os.path.join(CACHE_DIR, 'telemetry')
os.makedirs(TELEMETRY_DIR, exist_ok=True)

try:
    import lxml.etree  # noqa: F401
except Exception:
    pass
try:
    import trafilatura
except Exception:
    trafilatura = None
try:
    import zstandard as _zstd
    HAS_ZSTD = True
except Exception:
    _zstd = None
    HAS_ZSTD = False
try:
    import brotli  # noqa: F401
    HAS_BROTLI = True
except Exception:
    HAS_BROTLI = False
try:
    from curl_cffi import requests as _curl_requests
    _HAS_CURL_CFFI = True
except Exception:
    _curl_requests = None
    _HAS_CURL_CFFI = False
_LexborHTMLParser = None
HAS_LEXBOR = False


def _has_importable(mod_name):
    try:
        __import__(mod_name)
        return True
    except Exception:
        return False


import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from requests.structures import CaseInsensitiveDict
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

from . import parquet_lite, tasks, url_queue, vault, warp
from .clients import OkHttpSession

import unicodedata
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

# ---------- configuration & global state ----------
def child_env():
    """Environment for child processes: only what a proxy engine needs."""
    return {'PATH': os.environ.get('PATH', '/system/bin'), 'HOME': EGRESS_DIR, 'TMPDIR': EGRESS_DIR,
            'ENABLE_DEPRECATED_LEGACY_DNS_SERVERS': 'false'}


VERSION = '1.3.0'
PROXY_URL = ''
MAX_FILE_BYTES = 50_000_000
NL = '\n'
HTTP_UA = (
    'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
# On the phone every client presents the browser that is really there, so HTTP requests, the browser
# engine and the on-screen browser are one consistent visitor with one set of cookies.
HTTP_UA = host.user_agent() or HTTP_UA
ROBOTS_UA = 'WebScrapBot'
_AE_LIST = ['gzip', 'deflate']
if HAS_BROTLI:
    _AE_LIST.append('br')
try:
    import urllib3.util.request as _u3_req
    if HAS_ZSTD and 'zstd' in getattr(_u3_req, 'ACCEPT_ENCODING', ''):
        _AE_LIST.append('zstd')
except Exception:
    pass
ACCEPT_ENCODING = ', '.join(_AE_LIST)
_SSE_SEM = threading.Semaphore(16)
BASE_HEADERS = {
    'User-Agent': HTTP_UA,
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9',
    'Accept-Encoding': ACCEPT_ENCODING,
    'Upgrade-Insecure-Requests': '1',
}
BOOT_READY = threading.Event()
SSE_COND = threading.Condition()
SSE_SEQ = [0]
TELEMETRY_RING = deque(maxlen=60)

SESSIONS = {}  # token -> expires_at
SESSIONS_LOCK = threading.Lock()
SESSION_TTL = 86400.0
LOGS = []
GATE = {}
ROBOTS = {}
JOBS = {}
CANCEL = {}
THREADS = {}
HF = {}
SEEN = [time.time()]
FILES_CACHE = {'ts': 0.0, 'files': []}
FILES_CACHE_LOCK = threading.Lock()
AUTH_FAILS = {}
SHUTDOWN_EVENT = threading.Event()
_ORIG_PROXY_ENV = {k: os.environ.get(k) for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')}

LOCK = threading.Lock()
ROBOTS_LOCK = threading.Lock()
SCAN_LOCK = threading.Lock()
HFLOCK = threading.Lock()
JOBS_LOCK = threading.Lock()
APT_LOCK = threading.Lock()
SLOTS = threading.Semaphore(3)
THREAD_LOCAL = threading.local()

CFG = {
    'workers': 16, 'delay': 0.0, 'browsers': 4, 'tabs': 5,
    'browser_session': True, 'warm_up': True,
    'obey_robots': True, 'challenge_wait': 10, 'challenge_ask': False, 'archive_fallback': True, 'spread_proxies': False, 'vpn_hold': True,
    'http_client': 'auto', 'render_default': 'auto', 'block_images': True, 'browser_timeout': 30,
    'scroll_steps': 2, 'user_agent': '', 'memory_budget_mb': 2000, 'auto_heal': True,
    'storage_mode': 'local', 'hf_repo': '', 'webhook_type': 'json', 'notify': True,
    'polite_bot': False, 'bot_contact': '',
    'redact_pii': False, 'rag_chunk_tokens': 512, 'rag_overlap_tokens': 64,
    'rag_min_quality': 0, 'include_pages_in_rag': True,
}
COND_CACHE = OrderedDict()
COND_CACHE_LOCK = threading.Lock()
COND_CACHE_MAX = 1024
COND_CACHE_MAX_BYTES = 2_000_000
COND_CACHE_MAX_TOTAL_BYTES = 64_000_000
COND_CACHE_BYTES = [0]
BOUNDS = {
    'workers': (1, 4096), 'delay': (0.0, 30.0), 'browsers': (1, 64), 'tabs': (1, 256),
    'rag_chunk_tokens': (128, 4096), 'rag_overlap_tokens': (0, 512), 'rag_min_quality': (0, 100),
    'browser_timeout': (10, 120), 'scroll_steps': (0, 20), 'challenge_wait': (0, 60), 'memory_budget_mb': (256, 16384),
}
BS4_PARSER = 'lxml' if _has_importable('lxml.etree') else 'html.parser'
ACTIVE_HTML_PARSER = 'selectolax-lexbor' if HAS_LEXBOR else BS4_PARSER


# ---------- v7.0 Single-File HookRegistry ----------
class HookRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._hooks = {'discovery': [], 'extractor': [], 'exporter': []}

    def register(self, kind, name, fn, priority=50, enabled_if=None):
        if kind not in self._hooks:
            raise ValueError(f'Unknown hook kind: {kind}')
        with self._lock:
            self._hooks[kind] = [h for h in self._hooks[kind] if h['name'] != name]
            self._hooks[kind].append({
                'name': name, 'fn': fn, 'priority': int(priority), 'enabled_if': enabled_if,
            })
            self._hooks[kind].sort(key=lambda h: (h['priority'], h['name']))

    def run(self, kind, *args, **kwargs):
        with self._lock:
            entries = list(self._hooks.get(kind, []))
        results = []
        for h in entries:
            try:
                if h['enabled_if'] is not None and not h['enabled_if']():
                    continue
                results.append((h['name'], h['fn'](*args, **kwargs)))
            except Exception as e:
                results.append((h['name'], {'error': str(e)[:120]}))
        return results

    def snapshot(self):
        with self._lock:
            return {
                k: [{'name': h['name'], 'priority': h['priority']} for h in v]
                for k, v in self._hooks.items()
            }


REGISTRY = HookRegistry()


# ---------- v7.0 PID ResourceGovernor (L3 Safety Hysteresis) ----------
class ResourceGovernor:
    def __init__(self, target_ram=72.0, kp=0.90, ki=0.08, kd=0.20):
        self._lock = threading.Lock()
        self.target_ram = float(target_ram)
        self.kp, self.ki, self.kd = kp, ki, kd
        self.ram_ema = 40.0
        self.cpu_ema = 20.0
        self._ema_init = False
        self.integral = 0.0
        self.prev_err = 0.0
        self.scale = 1.0
        self.emergency = False
        self._release_ticks = 0
        self._r429 = deque()
        self._rhttp = deque()
        self._last_tick = 0.0

    def record_http_status(self, code):
        now_t = time.monotonic()
        with self._lock:
            self._rhttp.append(now_t)
            if int(code) == 429:
                self._r429.append(now_t)
            cutoff = now_t - 60.0
            while self._rhttp and self._rhttp[0] < cutoff:
                self._rhttp.popleft()
            while self._r429 and self._r429[0] < cutoff:
                self._r429.popleft()

    def _r429_rate_unlocked(self, now_t):
        cutoff = now_t - 60.0
        while self._rhttp and self._rhttp[0] < cutoff:
            self._rhttp.popleft()
        while self._r429 and self._r429[0] < cutoff:
            self._r429.popleft()
        return (len(self._r429) / len(self._rhttp)) if self._rhttp else 0.0

    def tick(self, ram_val=None, cpu_val=None, min_interval_s=1.0):
        now_t = time.monotonic()
        explicit = (ram_val is not None or cpu_val is not None)
        with self._lock:
            if not explicit and self._last_tick and (now_t - self._last_tick) < min_interval_s:
                return self.scale
        r = float(ram() if ram_val is None else ram_val)
        c = float(cpu_pct() if cpu_val is None else cpu_val)
        with self._lock:
            if not self._ema_init:
                self.ram_ema = r
                self.cpu_ema = c
                self._ema_init = True
            else:
                alpha = 0.35
                self.ram_ema = alpha * r + (1.0 - alpha) * self.ram_ema
                self.cpu_ema = alpha * c + (1.0 - alpha) * self.cpu_ema
            # L3 emergency hysteresis bypass: trip >= 88%, release <= 80% for 2 ticks
            if self.ram_ema >= 88.0:
                self.emergency = True
                self._release_ticks = 0
                self.scale = 0.15
                self.integral = 0.0
                self.prev_err = 0.0
                self._last_tick = now_t
                return self.scale
            if self.emergency:
                if self.ram_ema <= 80.0:
                    self._release_ticks += 1
                    if self._release_ticks >= 2:
                        self.emergency = False
                        self._release_ticks = 0
                        self.integral = 0.0
                        self.prev_err = 0.0
                else:
                    self._release_ticks = 0
                if self.emergency:
                    self.scale = 0.15
                    self._last_tick = now_t
                    return self.scale

            raw_err = (self.target_ram - self.ram_ema) / 100.0
            err = 0.0 if abs(raw_err) < 0.03 else (raw_err - 0.03 if raw_err > 0 else raw_err + 0.03)
            dt = max(0.5, min(10.0, now_t - self._last_tick)) if self._last_tick else 1.0
            deriv = (err - self.prev_err) / dt
            self.prev_err = err
            pid_out = 1.0 + self.kp * err + self.ki * self.integral + self.kd * deriv
            if 0.15 < pid_out < 1.0:
                self.integral = max(-0.5, min(0.5, self.integral + err * dt * 0.1))
            if self.cpu_ema > 90.0:
                pid_out = min(pid_out, 0.55)
            r429 = self._r429_rate_unlocked(now_t)
            if len(self._rhttp) >= 5 and r429 > 0.15:
                pid_out *= max(0.35, 1.0 - r429)
            self.scale = max(0.15, min(1.0, pid_out))
            self._last_tick = now_t
            return self.scale

    def _state_atomic(self):
        self.tick()
        with self._lock:
            return self.scale, self.emergency

    def tab_limit(self):
        top = max(1, int(CFG['browsers']) * int(CFG['tabs']))
        sc, em = self._state_atomic()
        if em:
            return 1
        return max(1, min(top, int(round(top * sc))))

    def http_limit(self, base_workers=None):
        top = max(1, int(CFG['workers'] if base_workers is None else base_workers))
        sc, em = self._state_atomic()
        if em:
            return min(2, top)
        return max(1, min(top, int(round(top * sc))))

    def snapshot(self):
        now_t = time.monotonic()
        with self._lock:
            return {
                'ram_ema': round(self.ram_ema, 1),
                'cpu_ema': round(self.cpu_ema, 1),
                'r429_60s': round(self._r429_rate_unlocked(now_t), 3),
                'scale': round(self.scale, 2),
                'emergency': self.emergency,
            }


GOVERNOR = ResourceGovernor()


# ---------- v7.0 Observability: Prometheus, Rotating Telemetry, Webhooks ----------
class _PromRegistry:
    def __init__(self):
        self._lock = threading.Lock()
        self._counters = {}
        self._gauges = {}

    def inc(self, name, val=1.0, labels=None):
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(val)

    def set(self, name, val, labels=None):
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            self._gauges[key] = float(val)

    @staticmethod
    def _esc_lbl(v):
        return str(v).replace('\\', '\\\\').replace('\n', '\\n').replace('"', '\\"')

    def render_text(self):
        lines = []
        with self._lock:
            seen_types = set()
            for (name, lbls), val in sorted(self._counters.items()):
                if name not in seen_types:
                    lines.append(f'# TYPE {name} counter')
                    seen_types.add(name)
                ls = ','.join(f'{k}="{self._esc_lbl(v)}"' for k, v in lbls)
                lines.append(f'{name}{"{" + ls + "}" if ls else ""} {val}')
            for (name, lbls), val in sorted(self._gauges.items()):
                if name not in seen_types:
                    lines.append(f'# TYPE {name} gauge')
                    seen_types.add(name)
                ls = ','.join(f'{k}="{self._esc_lbl(v)}"' for k, v in lbls)
                lines.append(f'{name}{"{" + ls + "}" if ls else ""} {val}')
        return NL.join(lines) + NL


PROM = _PromRegistry()
_TELEMETRY_LOCK = threading.Lock()
_TELEMETRY_PATH = os.path.join(TELEMETRY_DIR, 'events.jsonl')
_WEBHOOK_LOCK = threading.Lock()
_WEBHOOK_COOLDOWN = OrderedDict()
_WEBHOOK_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix='webhook')


def emit_telemetry(event, **fields):
    rec = {'ts': round(time.time(), 3), 'event': str(event), **fields}
    line = json.dumps(rec, ensure_ascii=False, default=str) + NL
    with _TELEMETRY_LOCK:
        try:
            os.makedirs(os.path.dirname(_TELEMETRY_PATH) or '.', exist_ok=True)
            if os.path.exists(_TELEMETRY_PATH) and os.path.getsize(_TELEMETRY_PATH) > 20_000_000:
                rot = _TELEMETRY_PATH + '.1'
                try:
                    os.replace(_TELEMETRY_PATH, rot)
                except Exception:
                    pass
            with open(_TELEMETRY_PATH, 'a', encoding='utf-8') as f:
                f.write(line)
        except Exception:
            pass
    return rec


def emit_webhook(event, title, detail='', cooldown_s=30.0):
    tg_tok = host.get_secret('telegram_token')
    tg_chat = host.get_secret('telegram_chat')
    wh_url = host.get_secret('webhook_url')
    wh_type = str(CFG.get('webhook_type') or 'json').lower()
    if not wh_url and not (tg_tok and tg_chat):
        return False
    now_t = time.monotonic()
    key = f'{event}:{title[:80]}'
    with _WEBHOOK_LOCK:
        prev = _WEBHOOK_COOLDOWN.get(key)
        if prev is not None and (now_t - prev) < cooldown_s:
            return False
        _WEBHOOK_COOLDOWN[key] = now_t
        _WEBHOOK_COOLDOWN.move_to_end(key)
        while len(_WEBHOOK_COOLDOWN) > 1024:
            _WEBHOOK_COOLDOWN.popitem(last=False)

    def _send():
        try:
            msg = f'[Web Scrap] {title}' + (f' — {detail}' if detail else '')
            no_px = {'http': None, 'https': None}
            if tg_tok and tg_chat:
                requests.post(
                    f'https://api.telegram.org/bot{tg_tok}/sendMessage',
                    json={'chat_id': tg_chat, 'text': msg[:3800]},
                    timeout=8, proxies=no_px,
                )
            if wh_url:
                if wh_type == 'discord' or 'discord.com/api/webhooks' in wh_url:
                    payload = {'content': msg[:1900]}
                elif wh_type == 'slack' or 'hooks.slack.com' in wh_url:
                    payload = {'text': msg[:3000]}
                else:
                    payload = {'version': VERSION, 'event': event, 'title': title, 'detail': detail, 'ts': round(time.time(), 3)}
                requests.post(wh_url, json=payload, timeout=8, proxies=no_px)
        except Exception:
            pass

    try:
        _WEBHOOK_POOL.submit(_send)
    except RuntimeError:
        pass
    return True


def sse_notify():
    with SSE_COND:
        SSE_SEQ[0] += 1
        SSE_COND.notify_all()

JOB_TRANSITIONS = {
    'queued': {'running', 'cancelled', 'error'},
    'running': {'completed', 'paused', 'cancelled', 'blocked', 'error'},
    'paused': {'queued', 'running', 'cancelled', 'error'},
    'blocked': {'queued', 'running', 'cancelled', 'error'},
    'cancelled': {'queued', 'running', 'error'},
    'interrupted': {'queued', 'running', 'cancelled', 'error'},
    'error': {'queued', 'running', 'cancelled'},
    'completed': {'completed', 'error'},
}
TRACKER_DOMAINS = (
    'google-analytics.com', 'googletagmanager.com', 'doubleclick.net',
    'googlesyndication.com', 'adservice.google.com', 'connect.facebook.net',
    'facebook.com/tr', 'hotjar.com', 'clarity.ms', 'segment.io', 'sentry.io',
    'mixpanel.com', 'amplitude.com', 'newrelic.com', 'nr-data.net',
)
SETUP_LOCK = threading.Lock()
SETUP_ITEMS = {
    'chromium': {'label': 'Chromium (Android WebView)', 'state': 'pending', 'pct': 0, 'detail': 'Starts when first needed'},
    'sing_box': {'label': 'sing-box (WARP / WireGuard / Tailscale)', 'state': 'pending', 'pct': 0, 'detail': 'Checking...'},
    'tor': {'label': 'Tor', 'state': 'pending', 'pct': 0, 'detail': 'Checking...'},
    'lxml': {'label': 'lxml (fast parser)', 'state': 'ready' if BS4_PARSER == 'lxml' else 'fallback', 'pct': 100, 'detail': 'C parser active' if BS4_PARSER == 'lxml' else 'Using built-in html.parser'},
}

SETUP_STATE = {
    'playwright': 'idle',      # idle | installing | warming | ready | error
    'pct': 0,
    'step': 'Not initialized yet (click Install / Warm or start a browser scan)',
    'detail': '',
    'error': '',
    'started_at': 0.0,
    'ready_at': 0.0,
    'parser': BS4_PARSER,
}


def setup_item_set(key, state=None, pct=None, detail=None):
    with SETUP_LOCK:
        it = SETUP_ITEMS.setdefault(key, {'label': key, 'state': 'pending', 'pct': 0, 'detail': ''})
        if state is not None:
            it['state'] = state
        if pct is not None:
            it['pct'] = max(0, min(100, int(pct)))
        if detail is not None:
            it['detail'] = str(detail)[:120]
PERF_LOCK = threading.Lock()
PERF = {'http_count': 0, 'http_ms': 0.0, 'render_count': 0, 'render_ms': 0.0, 'blocked_assets': 0, 'cond_hits': 0}


def setup_set(**kw):
    with SETUP_LOCK:
        SETUP_STATE.update(kw)


def setup_snapshot():
    with SETUP_LOCK:
        st = dict(SETUP_STATE)
        items = {k: dict(v) for k, v in SETUP_ITEMS.items()}
    # Keep chromium item synced with SETUP_STATE
    items['chromium']['state'] = st['playwright'] if st['playwright'] != 'idle' else items['chromium']['state']
    items['chromium']['pct'] = st['pct']
    if st['step']:
        items['chromium']['detail'] = st['detail'] or st['step']
    vals = [v['pct'] for v in items.values()]
    overall_pct = int(round(sum(vals) / len(vals))) if vals else 100
    if st['playwright'] == 'idle' and items['chromium']['state'] == 'pending':
        items['chromium']['state'] = 'idle'
    busy_any = any(v['state'] in ('pending', 'running', 'installing', 'warming', 'connecting', 'syncing') for v in items.values())
    st['items'] = items
    st['overall_pct'] = overall_pct
    st['busy_any'] = busy_any
    with PERF_LOCK:
        hc, rc = PERF['http_count'], PERF['render_count']
        perf = {
            'parser': ACTIVE_HTML_PARSER,
            'http_avg_ms': round(PERF['http_ms'] / hc, 1) if hc else 0,
            'render_avg_ms': round(PERF['render_ms'] / rc, 1) if rc else 0,
            'http_count': hc,
            'render_count': rc,
            'blocked_assets': PERF['blocked_assets'],
            'cond_hits': PERF.get('cond_hits', 0),
        }
    st['elapsed_s'] = round(
        (st['ready_at'] - st['started_at']) if st['ready_at'] and st['started_at']
        else (time.time() - st['started_at'] if st['started_at'] and st['playwright'] in ('installing', 'warming') else 0),
        1,
    )
    st['bins'] = EGRESS._bins()
    st['perf'] = perf
    st['governor'] = GOVERNOR.snapshot()
    return st

TRACKING_PARAMS = frozenset({
    'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content',
    'fbclid', 'gclid', 'dclid', 'mc_cid', 'mc_eid', 'ref_src', 'ref_url',
})

CHALLENGE_MARKERS = (
    'challenge-platform',
    'cf-turnstile',
    'cf-challenge-running',
    '_cf_chl_opt',
    'just a moment...',
    'checking your browser before accessing',
    'attention required! | cloudflare',
    'enable javascript and cookies to continue',
)

PREVIEWABLE_EXTS = frozenset({'.md', '.txt', '.json', '.jsonl', '.csv', '.xml', '.html', '.htm'})


class Blocked(Exception):
    pass


class KillSwitchTripped(Blocked):
    pass


class FileTooLarge(ValueError):
    pass


_SYSTEM_RESERVED_PATHS = frozenset({'webdata_server.py', '.gitattributes', 'README.md'})


def is_user_accessible_path(path):
    if not path or not isinstance(path, str):
        return False
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        return False
    norm = path.replace('\\', '/').lstrip('/')
    parts = [seg for seg in norm.split('/') if seg]
    if not parts or any(seg in ('.', '..') for seg in parts):
        return False
    canon = '/'.join(parts).lower()
    if canon in {p.lower() for p in _SYSTEM_RESERVED_PATHS} or parts[0].lower() == 'egress_configs':
        return False
    return True


def safe_csv_cell(val):
    s = '' if val is None else str(val)
    stripped = s.lstrip(' ')
    if s and (s[0] in ('=', '+', '-', '@', '\t', '\r', '\n') or (stripped and stripped[0] in ('=', '+', '-', '@'))):
        return "'" + s
    return s


def safe_gunzip(raw_bytes, max_bytes=MAX_FILE_BYTES, max_ratio=50):
    if not raw_bytes or raw_bytes[:2] != b'\x1f\x8b':
        return raw_bytes
    cap = min(max_bytes, max(1_048_576, len(raw_bytes) * max_ratio))
    chunks = []
    total = 0
    with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
        while True:
            chunk = gz.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > cap:
                raise FileTooLarge(f'gzip payload exceeded safety cap ({cap} bytes)')
            chunks.append(chunk)
    return b''.join(chunks)


def safe_xml_parse(text):
    if text and text.startswith('\ufeff'):
        text = text.lstrip('\ufeff')
    if re.search(r'<!\s*(?:ENTITY|DOCTYPE)\b', text or '', re.I):
        raise ET.ParseError('XML entity/DOCTYPE declaration rejected')
    return ET.fromstring(text)


def ensure_disk_headroom(min_free_bytes=500_000_000):
    try:
        return shutil.disk_usage(host.data_dir).free >= min_free_bytes
    except Exception:
        return True


_SYS_CACHE = {'ts': 0.0, 'ram': 0.0, 'cpu': 0.0}
_SYS_LOCK = threading.Lock()


def _refresh_sys_metrics():
    now_t = time.time()
    if now_t - _SYS_CACHE['ts'] < 1.0:
        return _SYS_CACHE['ram'], _SYS_CACHE['cpu']
    with _SYS_LOCK:
        if now_t - _SYS_CACHE['ts'] >= 1.0:
            _SYS_CACHE['ram'] = host.ram_percent()
            _SYS_CACHE['cpu'] = host.cpu_percent()
            _SYS_CACHE['ts'] = now_t
        return _SYS_CACHE['ram'], _SYS_CACHE['cpu']


def ram():
    return _refresh_sys_metrics()[0]


def cpu_pct():
    return _refresh_sys_metrics()[1]


def log(msg):
    line = time.strftime('%H:%M:%S ') + str(msg)
    with LOCK:
        LOGS.append(line)
        del LOGS[:-300]
    print(line, flush=True)



# ---------- Unified VPN / Proxy Egress Router (v4.0 — Default OFF) ----------
EGRESS_DIR = os.path.join(host.data_dir, 'egress')
os.makedirs(EGRESS_DIR, exist_ok=True)
EGRESS_HTTP_PORT = 18080
EGRESS_SOCKS_PORT = 18081

BYPASS_SUFFIXES = (
    'localhost',
    '127.0.0.1',
    '::1',
    'trycloudflare.com',
    'api.cloudflare.com',
    'huggingface.co',
    'hf.co',
)
NO_PROXY_VALUE = '127.0.0.1,localhost,::1,.trycloudflare.com,api.cloudflare.com,.huggingface.co,huggingface.co,.hf.co,cdn-lfs.huggingface.co,cdn-lfs-us-1.huggingface.co'

COUNTRY_NAMES = {
    'AUTO': 'Auto / Fastest', 'US': 'United States', 'NL': 'Netherlands',
    'JP': 'Japan', 'CH': 'Switzerland', 'DE': 'Germany', 'GB': 'United Kingdom',
    'UK': 'United Kingdom', 'SG': 'Singapore', 'CA': 'Canada', 'FR': 'France',
    'SE': 'Sweden', 'IN': 'India', 'AU': 'Australia', 'NO': 'Norway',
    'FI': 'Finland', 'RO': 'Romania', 'PL': 'Poland', 'ES': 'Spain',
    'IT': 'Italy', 'BR': 'Brazil', 'KR': 'South Korea', 'HK': 'Hong Kong',
    'IS': 'Iceland', 'AT': 'Austria', 'BE': 'Belgium', 'IE': 'Ireland',
}

TOR_EXIT_COUNTRIES = [
    {'id': 'tor-auto', 'country': 'AUTO', 'label': 'Tor Auto Circuit', 'meta': 'Fastest available exit'},
    {'id': 'tor-in', 'country': 'IN', 'label': 'India (Tor)', 'meta': 'ExitNodes {in}'},
    {'id': 'tor-us', 'country': 'US', 'label': 'United States (Tor)', 'meta': 'ExitNodes {us}'},
    {'id': 'tor-de', 'country': 'DE', 'label': 'Germany (Tor)', 'meta': 'ExitNodes {de}'},
    {'id': 'tor-nl', 'country': 'NL', 'label': 'Netherlands (Tor)', 'meta': 'ExitNodes {nl}'},
    {'id': 'tor-ch', 'country': 'CH', 'label': 'Switzerland (Tor)', 'meta': 'ExitNodes {ch}'},
    {'id': 'tor-gb', 'country': 'GB', 'label': 'United Kingdom (Tor)', 'meta': 'ExitNodes {gb}'},
    {'id': 'tor-sg', 'country': 'SG', 'label': 'Singapore (Tor)', 'meta': 'ExitNodes {sg}'},
    {'id': 'tor-jp', 'country': 'JP', 'label': 'Japan (Tor)', 'meta': 'ExitNodes {jp}'},
    {'id': 'tor-ca', 'country': 'CA', 'label': 'Canada (Tor)', 'meta': 'ExitNodes {ca}'},
    {'id': 'tor-fr', 'country': 'FR', 'label': 'France (Tor)', 'meta': 'ExitNodes {fr}'},
    {'id': 'tor-se', 'country': 'SE', 'label': 'Sweden (Tor)', 'meta': 'ExitNodes {se}'},
]


AUTOPROXY_COUNTRIES = [
    {'id': 'ap-in', 'country': 'IN', 'label': 'India (Auto Fastest)', 'meta': '1-Click live verified IN proxy'},
    {'id': 'ap-auto', 'country': 'AUTO', 'label': 'Global (Auto Fastest)', 'meta': '1-Click live verified global proxy'},
    {'id': 'ap-sg', 'country': 'SG', 'label': 'Singapore (Auto)', 'meta': 'Low-latency Asia-Pacific exit'},
    {'id': 'ap-us', 'country': 'US', 'label': 'United States (Auto)', 'meta': 'Verified US exit pool'},
    {'id': 'ap-gb', 'country': 'GB', 'label': 'United Kingdom (Auto)', 'meta': 'Verified UK exit pool'},
    {'id': 'ap-de', 'country': 'DE', 'label': 'Germany (Auto)', 'meta': 'Verified EU exit pool'},
    {'id': 'ap-nl', 'country': 'NL', 'label': 'Netherlands (Auto)', 'meta': 'Verified NL exit pool'},
    {'id': 'ap-jp', 'country': 'JP', 'label': 'Japan (Auto)', 'meta': 'Verified JP exit pool'},
    {'id': 'ap-ca', 'country': 'CA', 'label': 'Canada (Auto)', 'meta': 'Verified CA exit pool'},
    {'id': 'ap-fr', 'country': 'FR', 'label': 'France (Auto)', 'meta': 'Verified FR exit pool'},
]

def detect_tun_capable():
    # A system-wide tunnel needs Android's VpnService; the engines here run as local proxies for this app only.
    return False


def mask_proxy_uri(uri):
    if not uri:
        return ''
    try:
        p = urlparse(uri)
        if p.username or p.password:
            host = p.hostname or ''
            port = f':{p.port}' if p.port else ''
            return f'{p.scheme}://***:***@{host}{port}'
        return uri
    except Exception:
        return '***'


def infer_country_code(text):
    s = (text or '').upper()
    m = re.search(r'(?:^|[^A-Z])(US|NL|JP|CH|DE|GB|UK|SG|CA|FR|SE|IN|AU|NO|FI|RO|PL|ES|IT|BR|KR|HK|IS|AT|BE|IE)(?:[^A-Z]|$)', s)
    if m:
        code = m.group(1)
        return 'GB' if code == 'UK' else code
    return 'AUTO'


def parse_wireguard_conf(raw_text):
    iface, peer = {}, {}
    section = None
    meta_name = ''
    for raw_line in (raw_text or '').splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith('#'):
            if not meta_name and len(line) > 2:
                meta_name = line.lstrip('# ').strip()[:64]
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line[1:-1].strip().lower()
            continue
        if '=' not in line:
            continue
        k, v = [x.strip() for x in line.split('=', 1)]
        kl = k.lower()
        if section == 'interface':
            iface[kl] = v
        elif section == 'peer':
            peer[kl] = v
    if not iface.get('privatekey') or not peer.get('publickey') or not peer.get('endpoint'):
        raise ValueError('Invalid WireGuard config: missing PrivateKey, PublicKey, or Endpoint')
    ep = peer['endpoint'].strip()
    if ep.startswith('['):
        m = re.match(r'^\[([^\]]+)\]:(\d+)$', ep)
        if not m:
            raise ValueError('Invalid IPv6 WireGuard Endpoint')
        server, port = m.group(1), int(m.group(2))
    else:
        host_port = ep.rsplit(':', 1)
        if len(host_port) != 2 or not host_port[1].isdigit():
            raise ValueError('Invalid WireGuard Endpoint (expected host:port)')
        server, port = host_port[0], int(host_port[1])
    addrs = [a.strip() for a in iface.get('address', '10.2.0.2/32').split(',') if a.strip()]
    dns_list = [d.strip() for d in iface.get('dns', '1.1.1.1').split(',') if d.strip()]
    mtu = int(iface['mtu']) if iface.get('mtu', '').isdigit() else 1280
    return {
        'private_key': iface['privatekey'],
        'addresses': addrs,
        'dns': dns_list,
        'mtu': mtu,
        'public_key': peer['publickey'],
        'preshared_key': peer.get('presharedkey', ''),
        'server': server,
        'server_port': port,
        'allowed_ips': peer.get('allowedips', '0.0.0.0/0, ::/0'),
        'meta_name': meta_name,
    }


def should_bypass_egress(url):
    try:
        host = (urlparse(url).hostname or '').lower()
        if not host:
            return True
        for suf in BYPASS_SUFFIXES:
            if host == suf or host.endswith('.' + suf):
                return True
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_loopback or ip.is_private or ip.is_link_local:
                return True
        except ValueError:
            pass
    except Exception:
        return False
    return False


def wait_local_port(port, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def resolve_ip(server):
    """Resolve a tunnel endpoint with Android's resolver (the proxy binaries cannot read it themselves)."""
    server = str(server).strip('[]')
    try:
        ipaddress.ip_address(server)
        return server
    except ValueError:
        pass
    infos = socket.getaddrinfo(server, None, type=socket.SOCK_DGRAM)
    infos.sort(key=lambda i: 0 if i[0] == socket.AF_INET else 1)
    return infos[0][4][0]


def singbox_config(endpoint=None, outbound=None, http_port=EGRESS_HTTP_PORT, socks_port=EGRESS_SOCKS_PORT):
    """sing-box 1.14 config: local HTTP and SOCKS inbounds routed into one tunnel or proxy."""
    cfg = {
        'log': {'level': 'warn'},
        'dns': {
            'servers': [
                {'type': 'https', 'tag': 'remote-dns', 'server': '1.1.1.1', 'detour': 'vpn-out'},
                {'type': 'udp', 'tag': 'boot-dns', 'server': '1.1.1.1'},
            ],
            'rules': [{'domain_suffix': list(BYPASS_SUFFIXES), 'server': 'boot-dns'}],
            'final': 'remote-dns',
            'strategy': 'prefer_ipv4',
        },
        'inbounds': [
            {'type': 'http', 'tag': 'http-in', 'listen': '127.0.0.1', 'listen_port': http_port},
            {'type': 'socks', 'tag': 'socks-in', 'listen': '127.0.0.1', 'listen_port': socks_port},
        ],
        'outbounds': [{'type': 'direct', 'tag': 'direct'}],
        'route': {
            'rules': [
                {'ip_is_private': True, 'outbound': 'direct'},
                {'domain_suffix': list(BYPASS_SUFFIXES), 'outbound': 'direct'},
            ],
            'final': 'vpn-out',
            'default_domain_resolver': 'boot-dns',
        },
    }
    if endpoint:
        cfg['endpoints'] = [endpoint]
    if outbound:
        cfg['outbounds'].insert(0, outbound)
    return cfg


def build_singbox_wg_config(wg, server_ip=None, http_port=EGRESS_HTTP_PORT, socks_port=EGRESS_SOCKS_PORT):
    peer = {
        'address': server_ip or wg['server'],
        'port': wg['server_port'],
        'public_key': wg['public_key'],
        'allowed_ips': [a.strip() for a in str(wg.get('allowed_ips') or '0.0.0.0/0, ::/0').split(',') if a.strip()],
        'persistent_keepalive_interval': 25,
    }
    if wg.get('preshared_key'):
        peer['pre_shared_key'] = wg['preshared_key']
    addresses = [a if '/' in a else a + ('/128' if ':' in a else '/32') for a in wg['addresses']]
    return singbox_config(endpoint={
        'type': 'wireguard', 'tag': 'vpn-out', 'system': False,
        'mtu': min(int(wg.get('mtu', 1280) or 1280), 1280),
        'address': addresses, 'private_key': wg['private_key'], 'peers': [peer],
    }, http_port=http_port, socks_port=socks_port)


def proxy_outbound(uri, server_ip=None):
    p = urlparse(uri)
    scheme = p.scheme.lower()
    out = {'type': 'socks' if scheme.startswith('socks') else 'http', 'tag': 'vpn-out',
           'server': server_ip or p.hostname, 'server_port': p.port or (1080 if scheme.startswith('socks') else (443 if scheme == 'https' else 80))}
    if p.username:
        out['username'] = unquote(p.username)
        out['password'] = unquote(p.password or '')
    if scheme.startswith('socks'):
        out['version'] = '5'
    elif scheme == 'https':
        out['tls'] = {'enabled': True, 'server_name': p.hostname}
    return out


def build_wireproxy_config(wg, server_ip=None, http_port=EGRESS_HTTP_PORT, socks_port=EGRESS_SOCKS_PORT):
    server = server_ip or wg['server']
    if ':' in str(server) and not str(server).startswith('['):
        server = f'[{server}]'
    lines = [
        '[Interface]',
        f'PrivateKey = {wg["private_key"]}',
        f'Address = {", ".join(wg["addresses"])}',
        f'DNS = {", ".join(wg.get("dns") or ["1.1.1.1"])}',
        f'MTU = {wg.get("mtu", 1280)}',
        '',
        '[Peer]',
        f'PublicKey = {wg["public_key"]}',
        f'Endpoint = {server}:{wg["server_port"]}',
        f'AllowedIPs = {wg.get("allowed_ips", "0.0.0.0/0, ::/0")}',
        'PersistentKeepalive = 25',
    ]
    if wg.get('preshared_key'):
        lines.append(f'PresharedKey = {wg["preshared_key"]}')
    lines.extend([
        '',
        '[Socks5]',
        f'BindAddress = 127.0.0.1:{socks_port}',
        '',
        '[http]',
        f'BindAddress = 127.0.0.1:{http_port}',
    ])
    return '\n'.join(lines) + '\n'


def kill_proc_clean(proc):
    """Stop a tunnel process and reap it."""
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=4)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass


class _TorHandle:
    """Lets the Tor service be watched and stopped like the other tunnel processes."""

    def poll(self):
        return None if host.tor_running() else 1

    def terminate(self):
        host.stop_tor()

    kill = terminate

    def wait(self, timeout=None):
        return 0


class EgressPoolTracker:
    """Tracks per-exit latency P50/P95, 403/429 block rate, cooldowns, and 30-min domain affinity."""
    def __init__(self, window=60, affinity_ttl=1800.0, max_domains=2000, max_exits=256):
        self._lock = threading.Lock()
        self._window = int(window)
        self._affinity_ttl = float(affinity_ttl)
        self._max_domains = int(max_domains)
        self._max_exits = int(max_exits)
        self._stats = OrderedDict()
        self._affinity = OrderedDict()

    def _entry(self, exit_id):
        return self._stats.setdefault(exit_id, {
            'lat': deque(maxlen=self._window), 'ok': 0, 'block': 0, 'fail': 0, 'cooldown_until': 0.0,
        })

    def record(self, exit_id, latency_ms=None, status_code=200, domain=None):
        if not exit_id:
            return
        now_t = time.monotonic()
        with self._lock:
            e = self._entry(exit_id)
            if latency_ms is not None and latency_ms >= 0:
                e['lat'].append(float(latency_ms))
            sc = int(status_code or 0)
            if 200 <= sc < 400:
                e['ok'] += 1
                if domain:
                    dk = domain.lower()
                    self._affinity[dk] = (exit_id, now_t + self._affinity_ttl)
                    self._affinity.move_to_end(dk)
                    while len(self._affinity) > self._max_domains:
                        self._affinity.popitem(last=False)
            elif sc in (403, 429):
                e['block'] += 1
                e['cooldown_until'] = max(e['cooldown_until'], now_t + min(300.0, 20.0 * e['block']))
            else:
                e['fail'] += 1
                e['cooldown_until'] = max(e['cooldown_until'], now_t + 15.0)
            self._stats.move_to_end(exit_id)
            while len(self._stats) > self._max_exits:
                self._stats.popitem(last=False)

    def preferred_exit(self, domain):
        if not domain:
            return None
        now_t = time.monotonic()
        with self._lock:
            hit = self._affinity.get(domain.lower())
            if hit and hit[1] > now_t:
                st = self._stats.get(hit[0])
                if not st or st['cooldown_until'] <= now_t:
                    return hit[0]
            return None

    def metrics_for(self, exit_id):
        with self._lock:
            e = self._stats.get(exit_id)
            if not e:
                return {'samples': 0, 'p50_ms': 0.0, 'p95_ms': 0.0, 'block_rate': 0.0, 'grade': 'B', 'cooldown': False}
            lats = sorted(e['lat'])
            n = len(lats)
            p50 = lats[n // 2] if n else 0.0
            p95 = lats[min(n - 1, int(n * 0.95))] if n else 0.0
            tot = max(1, e['ok'] + e['block'] + e['fail'])
            br = e['block'] / tot
            fr = (e['block'] + e['fail']) / tot
            if fr < 0.03 and p95 < 600:
                grade = 'A'
            elif fr < 0.10 and p95 < 1200:
                grade = 'B'
            elif fr < 0.25:
                grade = 'C'
            elif fr < 0.50:
                grade = 'D'
            else:
                grade = 'F'
            return {
                'samples': tot,
                'p50_ms': round(p50, 1),
                'p95_ms': round(p95, 1),
                'block_rate': round(br, 3),
                'grade': grade,
                'cooldown': e['cooldown_until'] > time.monotonic(),
            }


class EgressManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.op_lock = threading.Lock()
        self._log_fh = None
        self.enabled = False
        self.state = 'off'  # off | connecting | connected | error
        self.provider = ''  # protonvpn | warp | wireguard | tailscale | proxy | tor
        self.server_id = ''
        self.server_label = ''
        self.country = ''
        self.scope = 'userspace'  # userspace | system_tun
        self.kill_switch = False
        self.generation = 0
        self.http_proxy = ''
        self.socks_proxy = ''
        self.browser_proxy = ''
        self.proc = None
        self.error = ''
        self.connected_at = ''
        self.telemetry = {'ip': '', 'country': '', 'country_code': '', 'city': '', 'org': '', 'latency_ms': 0, 'verified': False}
        self._ip_cache = {'ipv4': '', 'ipv6': '', 'mode': 'Direct', 'gen': -1, 'ts': 0.0, 'checking': False, 'updated_at': ''}
        self._ap_pool = {}       # country -> [(lat_ms, uri, ip), ...]
        self._ap_idx = {}        # country -> current index
        self.failovers = 0
        self.auto_heal = True
        self.wanted = None     # the connection the user asked for; kept until they disconnect it
        self._attempts = 0     # reconnects in a row that did not work
        self._retry_at = 0.0
        self._probe_at = 0.0
        self._probe_fails = 0
        self._fail_streak = 0
        self._watchdog_started = False
        self._bad_proxies = {}   # uri -> expires_at (10m blacklist)
        self.metrics = {'ok': 0, 'fail': 0, 'mbps': 0.0, 'ttfb_ms': 0}
        self.pool_tracker = EgressPoolTracker()
        self.tun_capable = detect_tun_capable()
        self.tailscale_authkey = ''
        self.tailscale_nodes = []
        self.vpngate_rows = []
        self.configs = {
            'protonvpn': {},   # id -> {id, label, country, raw_conf, parsed, source}
            'wireguard': {},   # id -> {id, label, country, raw_conf, parsed, source}
            'proxy': {},       # id -> {id, label, country, uri, source}
        }
        self._load_saved()

    def _bins(self):
        return {
            'sing_box': bool(host.binary('sing-box')),
            'wireproxy': bool(host.binary('wireproxy')),
            'tor': host.tor_available(),
        }

    def restore(self):
        """Puts back the connection that was on when the app last ran (it stays on until disconnected)."""
        try:
            wanted = json.loads(host.get_secret('egress_wanted') or 'null')
        except ValueError:
            wanted = None
        if not isinstance(wanted, dict) or not wanted.get('provider'):
            return False
        with self.lock:
            self.wanted = wanted
            self.kill_switch = bool(wanted.get('kill_switch'))
            self.state, self.provider = 'connecting', wanted['provider']
        log(f'Reconnecting {wanted["provider"]} from last time...')
        self._ensure_watchdog()

        def run():
            if not self.connect(auto=True, **wanted).get('ok'):
                with self.lock:
                    self._attempts, self._retry_at = 1, time.monotonic() + 5
        threading.Thread(target=run, daemon=True).start()
        return True

    def _want(self, wanted):
        self.wanted = wanted
        try:
            host.set_secret('egress_wanted', json.dumps(wanted) if wanted else '')
        except Exception as e:
            log(f'Could not remember the connection: {str(e)[:80]}')

    def _proc_dead(self):
        return bool(self.proc and self.proc.poll() is not None)

    def _hold(self):
        """While a chosen tunnel is down, requests wait for it instead of quietly leaving directly."""
        if not (self.wanted and CFG.get('vpn_hold', True)) or getattr(THREAD_LOCAL, 'tunneling', False):
            return
        deadline = None
        while self.wanted and not (self.enabled and self.state == 'connected' and not self._proc_dead()):
            with self.lock:
                if self._proc_dead() and self.state == 'connected':
                    self.state, self.error = 'error', 'Egress tunnel process exited unexpectedly'
                    self._retry_at = 0.0
            if deadline is None:
                deadline = time.monotonic() + HOLD_SECONDS
                log('The VPN/proxy is not connected - requests are waiting for it to come back')
                self._ensure_watchdog()
            if time.monotonic() > deadline:
                raise KillSwitchTripped('The VPN/proxy is not connected (still retrying). Nothing was sent over your own '
                                        'address. Disconnect it under Network to continue without it.')
            tasks.pause(0.5)

    def _load_saved(self):
        """Restore imported servers from the encrypted on-device store."""
        try:
            data = json.loads(host.get_secret('egress_configs') or '{}')
        except ValueError:
            data = {}
        self.tailscale_authkey = data.get('tailscale_authkey', '')
        self.tailscale_nodes = data.get('tailscale_nodes', [])
        for prov in ('protonvpn', 'wireguard', 'proxy'):
            for cid, item in (data.get(prov) or {}).items():
                try:
                    if prov != 'proxy':
                        item['parsed'] = parse_wireguard_conf(item['raw_conf'])
                    self.configs[prov][cid] = item
                except Exception as e:
                    log(f'Saved {prov} config skipped: {str(e)[:80]}')

    def _persist(self):
        with self.lock:
            data = {prov: {cid: {k: v for k, v in item.items() if k != 'parsed'} for cid, item in self.configs[prov].items()}
                    for prov in ('protonvpn', 'wireguard', 'proxy')}
            data['tailscale_authkey'] = self.tailscale_authkey
            data['tailscale_nodes'] = self.tailscale_nodes
        host.set_secret('egress_configs', json.dumps(data))

    def sync_from_hf(self):
        # Load any saved configs from private HF dataset under egress_configs/<provider>/*.conf
        if not HF.get('api') or not HF.get('repo'):
            return
        try:
            all_files = files_list()
            for p in all_files:
                if not p.startswith('egress_configs/'):
                    continue
                parts = p.split('/')
                if len(parts) < 3:
                    continue
                prov, fname = parts[1].lower(), parts[-1]
                if prov in ('protonvpn', 'wireguard') and fname.endswith('.conf'):
                    raw = read(p).decode('utf-8', 'replace')
                    parsed = parse_wireguard_conf(raw)
                    base = os.path.splitext(fname)[0]
                    cc = infer_country_code(base + ' ' + parsed.get('meta_name', ''))
                    cid = re.sub(r'[^a-zA-Z0-9_-]', '_', base)[:40]
                    with self.lock:
                        self.configs[prov][cid] = {
                            'id': cid, 'label': base, 'country': cc,
                            'raw_conf': raw, 'parsed': parsed, 'source': 'hf', 'hf_path': p,
                        }
                elif prov == 'proxy' and fname.endswith('.json'):
                    data = json.loads(read(p).decode('utf-8', 'replace'))
                    if isinstance(data, list):
                        for item in data:
                            if item.get('uri') and item.get('id'):
                                with self.lock:
                                    self.configs['proxy'][item['id']] = {
                                        'id': item['id'],
                                        'label': item.get('label', item['id']),
                                        'country': (item.get('country') or 'AUTO').upper(),
                                        'uri': item['uri'],
                                        'source': 'hf',
                                    }
        except Exception as e:
            log(f'Egress HF sync skipped: {e}')

    def _apply_env_proxies(self):
        if self.enabled and (self.http_proxy or self.socks_proxy):
            hp = self.http_proxy or self.socks_proxy
            sp = self.socks_proxy or self.http_proxy
            for k in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy'):
                os.environ[k] = hp
            for k in ('ALL_PROXY', 'all_proxy'):
                os.environ[k] = sp
            os.environ['NO_PROXY'] = NO_PROXY_VALUE
            os.environ['no_proxy'] = NO_PROXY_VALUE
        else:
            for k, orig in _ORIG_PROXY_ENV.items():
                if orig is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = orig

    def _open_daemon_log(self, name):
        path = os.path.join(EGRESS_DIR, f'{name}.log')
        if self._log_fh:
            try:
                self._log_fh.close()
            except Exception:
                pass
        self._log_fh = open(path, 'wb')
        return path, self._log_fh

    def _read_log_tail(self, path, max_bytes=240):
        try:
            with open(path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                sz = f.tell()
                f.seek(max(0, sz - max_bytes))
                return f.read().decode('utf-8', 'replace').strip()
        except Exception:
            return ''

    def _stop_proc(self):
        if self.proc:
            kill_proc_clean(self.proc)
            self.proc = None
        if self._log_fh:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None

    def get_requests_proxies(self, url=None):
        with self.lock:
            if not self.enabled or self.state != 'connected':
                return None
            if url and should_bypass_egress(url):
                return None
            p = self.socks_proxy or self.http_proxy
            if not p:
                return None
            return {'http': p, 'https': p}

    def get_browser_proxy(self):
        with self.lock:
            if not self.enabled or self.state != 'connected':
                return None, self.generation
            srv = self.browser_proxy or self.http_proxy or self.socks_proxy
            if not srv:
                return None, self.generation
            return self._browser_cfg(srv), self.generation

    @staticmethod
    def _browser_cfg(srv):
        # Chromium rejects 'socks5h://'; normalize to 'socks5://' (remote DNS enforced via --host-resolver-rules)
        if srv.startswith('socks5h://'):
            srv = 'socks5://' + srv[len('socks5h://'):]
        cfg = {'server': srv, 'bypass': 'localhost,127.0.0.1,.trycloudflare.com,.huggingface.co,.hf.co'}
        try:
            pu = urlparse(srv)
            if pu.username:
                cfg['username'] = pu.username
            if pu.password:
                cfg['password'] = pu.password
            if pu.username or pu.password:
                port = f':{pu.port}' if pu.port else ''
                cfg['server'] = f'{pu.scheme}://{pu.hostname}{port}'
        except Exception:
            pass
        return cfg

    def spread_browser_proxies(self):
        """One saved proxy per browser process, so parallel browsers leave from different addresses.

        WebView cannot log in to SOCKS proxies, so those with a password are left out."""
        with self.lock:
            if not (self.enabled and self.state == 'connected' and self.provider == 'proxy'):
                return []
            saved = [c['uri'] for c in self.configs['proxy'].values() if c.get('uri')]
        usable = [u for u in saved if not (u.startswith('socks') and '@' in u)]
        return [self._browser_cfg(u) for u in usable] if len(usable) > 1 else []

    def is_healthy(self):
        with self.lock:
            if not self.enabled:
                return True
            if self.state != 'connected':
                return False
            if self.proc and self.proc.poll() is not None:
                self.state = 'error'
                self.error = 'Egress tunnel process exited unexpectedly'
                return False
            return True

    def check_kill_switch(self, url=None):
        if url and should_bypass_egress(url):
            return
        self._hold()
        trip_reason = None
        with self.lock:
            if not self.kill_switch:
                return
            if not self.enabled or self.state != 'connected':
                trip_reason = 'disconnected'
            elif self.proc and self.proc.poll() is not None:
                self.state = 'error'
                self.error = 'Egress tunnel process exited unexpectedly'
                trip_reason = 'proc_exited'
        if trip_reason:
            PROM.inc('webdata_killswitch_trips_total')
            emit_telemetry('killswitch_tripped', reason=trip_reason, url=str(url or '')[:160])
            emit_webhook('killswitch', 'Egress Kill-Switch Tripped', f'Reason: {trip_reason} (host IP protected)')
            raise KillSwitchTripped(f'Egress Kill-Switch active: {trip_reason} (host IP protected)')


    def _fetch_single_ip(self, urls, proxies):
        for ep in urls:
            try:
                r = requests.get(ep, proxies=proxies, timeout=5, headers={'User-Agent': HTTP_UA})
                if r.status_code == 200:
                    txt = r.text.strip()
                    if txt.startswith('{'):
                        val = (r.json().get('ip') or '').strip()
                    else:
                        val = txt.splitlines()[0].strip()
                    if val:
                        ipaddress.ip_address(val)
                        return val
            except Exception:
                continue
        return 'Unavailable'

    def probe_dual_stack(self, force=False):
        with self.lock:
            cur_gen = self.generation
            age = time.time() - self._ip_cache['ts']
            if not force and self._ip_cache['gen'] == cur_gen and age < 15.0:
                return dict(self._ip_cache)
            if self._ip_cache['checking'] and not force:
                return dict(self._ip_cache)
            self._ip_cache['checking'] = True
            mode = f'{self.provider.upper()} ({self.country or "ON"})' if (self.enabled and self.state == 'connected') else 'Direct'
            proxies = self.get_requests_proxies('https://api4.ipify.org')

        v4_urls = ('https://api4.ipify.org?format=json', 'https://ipv4.icanhazip.com', 'https://checkip.amazonaws.com')
        v6_urls = ('https://api6.ipify.org?format=json', 'https://ipv6.icanhazip.com')
        v4, v6 = 'Unavailable', 'Unavailable'
        try:
            with ThreadPoolExecutor(max_workers=2) as ex:
                f4 = ex.submit(self._fetch_single_ip, v4_urls, proxies)
                f6 = ex.submit(self._fetch_single_ip, v6_urls, proxies)
                try:
                    v4 = f4.result(timeout=7)
                except Exception:
                    v4 = 'Unavailable'
                try:
                    v6 = f6.result(timeout=5)
                except Exception:
                    v6 = 'Unavailable'
        finally:
            with self.lock:
                self._ip_cache.update({
                    'ipv4': v4, 'ipv6': v6, 'mode': mode,
                    'gen': cur_gen, 'ts': time.time(),
                    'checking': False, 'updated_at': now().isoformat(timespec='seconds'),
                })
                snap = dict(self._ip_cache)
        return snap

    def live_ip_snapshot(self):
        with self.lock:
            snap = dict(self._ip_cache)
            stale = (snap['gen'] != self.generation) or (time.time() - snap['ts'] >= 15.0)
            already = snap['checking']
        if stale and not already:
            threading.Thread(target=self.probe_dual_stack, kwargs={'force': False}, daemon=True).start()
        return snap

    def probe_ip(self, proxy_override=None):
        t0 = time.time()
        proxies = proxy_override
        if proxies is None:
            proxies = self.get_requests_proxies('https://ipwho.is/')
        endpoints = [
            ('https://ipwho.is/', 'ipwho'),
            ('https://ipapi.co/json/', 'ipapi'),
            ('https://api.ipify.org?format=json', 'ipify'),
        ]
        last_err = ''
        for ep, kind in endpoints:
            try:
                r = requests.get(ep, proxies=proxies, timeout=12, headers={'User-Agent': HTTP_UA})
                if r.status_code != 200:
                    last_err = f'HTTP {r.status_code}'
                    continue
                d = r.json()
                ms = int((time.time() - t0) * 1000)
                if kind == 'ipwho' and d.get('ip'):
                    conn = d.get('connection') or {}
                    return {
                        'ip': d.get('ip', ''),
                        'country': d.get('country', ''),
                        'country_code': d.get('country_code', ''),
                        'city': d.get('city', ''),
                        'org': conn.get('isp') or conn.get('org') or '',
                        'latency_ms': ms,
                        'verified': True,
                    }
                if kind == 'ipapi' and d.get('ip'):
                    return {
                        'ip': d.get('ip', ''),
                        'country': d.get('country_name', ''),
                        'country_code': d.get('country_code', ''),
                        'city': d.get('city', ''),
                        'org': d.get('org', ''),
                        'latency_ms': ms,
                        'verified': True,
                    }
                if kind == 'ipify' and d.get('ip'):
                    return {
                        'ip': d.get('ip', ''),
                        'country': 'Unknown',
                        'country_code': '',
                        'city': '',
                        'org': '',
                        'latency_ms': ms,
                        'verified': True,
                        'geo_verified': False,
                    }
            except Exception as e:
                last_err = str(e)[:120]
        return {'ip': '', 'country': '', 'country_code': '', 'city': '', 'org': '', 'latency_ms': 0, 'verified': False, 'error': last_err}

    def _spawn(self, name, args, port, timeout=12.0):
        log_path, log_fh = self._open_daemon_log(name)
        proc = subprocess.Popen(args, stdout=log_fh, stderr=log_fh, env=child_env(), cwd=EGRESS_DIR)
        deadline = time.time() + timeout
        while time.time() < deadline and proc.poll() is None:
            if wait_local_port(port, timeout=0.4):
                return proc
        kill_proc_clean(proc)
        err = self._read_log_tail(log_path, 300) or f'{name} did not open its local port'
        raise RuntimeError(f'{name} failed to start: {err[-260:]}')

    def _run_singbox(self, cfg):
        binary = host.binary('sing-box')
        if not binary:
            raise RuntimeError('sing-box is not part of this build')
        cfg_path = os.path.join(EGRESS_DIR, 'singbox.json')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, indent=2)
        os.chmod(cfg_path, 0o600)
        proc = self._spawn('sing-box', [binary, 'run', '-c', cfg_path, '-D', EGRESS_DIR], EGRESS_HTTP_PORT)
        return proc, f'http://127.0.0.1:{EGRESS_HTTP_PORT}', f'socks5h://127.0.0.1:{EGRESS_SOCKS_PORT}', 'userspace'

    def _start_wireguard_engine(self, wg, scope):
        bins = self._bins()
        server_ip = resolve_ip(wg['server'])
        errors = []
        if bins['sing_box']:
            try:
                return self._run_singbox(build_singbox_wg_config(wg, server_ip=server_ip))
            except Exception as e:
                errors.append(str(e))
        if bins['wireproxy']:
            cfg_path = os.path.join(EGRESS_DIR, 'wireproxy.conf')
            with open(cfg_path, 'w', encoding='utf-8') as f:
                f.write(build_wireproxy_config(wg, server_ip=server_ip))
            os.chmod(cfg_path, 0o600)
            proc = self._spawn('wireproxy', [host.binary('wireproxy'), '-c', cfg_path], EGRESS_HTTP_PORT)
            return proc, f'http://127.0.0.1:{EGRESS_HTTP_PORT}', f'socks5h://127.0.0.1:{EGRESS_SOCKS_PORT}', 'userspace'
        raise RuntimeError(errors[0] if errors else 'No WireGuard engine is part of this build')

    def _ensure_warp_conf(self):
        conf = host.get_secret('warp_conf')
        if not conf:
            log('Registering a free Cloudflare WARP profile...')
            conf = warp.register()
            host.set_secret('warp_conf', conf)
        return parse_wireguard_conf(conf)

    def _start_tailscale(self, exit_node=''):
        if not self.tailscale_authkey:
            raise RuntimeError('Add your Tailscale auth key first (Network > Tailscale).')
        if not exit_node or exit_node == 'auto':
            raise RuntimeError('Add the name or IP of a Tailscale exit node from your tailnet, then pick it.')
        endpoint = {
            'type': 'tailscale', 'tag': 'vpn-out', 'state_directory': os.path.join(EGRESS_DIR, 'tailscale'),
            'auth_key': self.tailscale_authkey, 'hostname': 'webscrap-android', 'exit_node': exit_node,
        }
        return self._run_singbox(singbox_config(endpoint=endpoint))

    def _chain_proxy(self, uri):
        """WebView cannot log in to SOCKS proxies, so proxies with a password go through local sing-box."""
        p = urlparse(uri)
        if not (p.username or p.password) or not host.binary('sing-box'):
            hp = uri if uri.startswith(('http://', 'https://')) else ''
            sp = uri if uri.startswith(('socks5://', 'socks5h://')) else ''
            return None, hp, sp, 'userspace'
        return self._run_singbox(singbox_config(outbound=proxy_outbound(uri, server_ip=None if p.scheme == 'https' else resolve_ip(p.hostname))))

    def _is_blacklisted(self, uri):
        now_t = time.time()
        with self.lock:
            exp = self._bad_proxies.get(uri, 0.0)
            if exp > now_t:
                return True
            if exp:
                self._bad_proxies.pop(uri, None)
        return False

    def _blacklist_proxy(self, uri, ttl=600.0):
        if not uri:
            return
        with self.lock:
            if len(self._bad_proxies) > 2048:
                self._bad_proxies.clear()
            self._bad_proxies[uri] = time.time() + ttl

    def _fetch_autoproxy_candidates(self, country='IN'):
        cc = (country or 'AUTO').upper().strip()
        cc_param = cc if (cc and cc != 'AUTO') else 'all'
        direct_px = {'http': None, 'https': None}
        hdrs = {'User-Agent': HTTP_UA}

        def _src_geonode():
            out = []
            try:
                url = 'https://proxylist.geonode.com/api/proxy-list?limit=35&page=1&sort_by=lastChecked&sort_type=desc'
                if cc and cc != 'AUTO':
                    url += f'&country={cc}'
                r = requests.get(url, timeout=7, proxies=direct_px, headers=hdrs)
                if r.status_code == 200:
                    for row in (r.json().get('data') or []):
                        ip, port = row.get('ip'), row.get('port')
                        protos = [p.lower() for p in (row.get('protocols') or [])]
                        if not ip or not port:
                            continue
                        if 'socks5' in protos:
                            out.append(f'socks5h://{ip}:{port}')
                        elif 'http' in protos or 'https' in protos:
                            out.append(f'http://{ip}:{port}')
            except Exception:
                pass
            return out

        def _src_proxyscrape(proto):
            out = []
            try:
                url = f'https://api.proxyscrape.com/v2/?request=displayproxies&protocol={proto}&timeout=4000&country={cc_param}&ssl=all&anonymity=elite,anonymous'
                r = requests.get(url, timeout=7, proxies=direct_px, headers=hdrs)
                if r.status_code == 200:
                    scheme = 'socks5h' if proto == 'socks5' else 'http'
                    for line in r.text.splitlines()[:30]:
                        line = line.strip()
                        if ':' in line and line[0].isdigit():
                            out.append(f'{scheme}://{line}')
            except Exception:
                pass
            return out

        def _src_raw_feed(url, scheme):
            if cc and cc != 'AUTO':
                return []  # Country-unfiltered raw feeds only used for Global AUTO
            out = []
            try:
                r = requests.get(url, timeout=7, proxies=direct_px, headers=hdrs)
                if r.status_code == 200:
                    for line in r.text.splitlines()[:25]:
                        line = line.strip()
                        if ':' in line and line[0].isdigit():
                            out.append(f'{scheme}://{line}')
            except Exception:
                pass
            return out

        tasks = [
            _src_geonode,
            lambda: _src_proxyscrape('socks5'),
            lambda: _src_proxyscrape('http'),
            lambda: _src_raw_feed('https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/socks5.txt', 'socks5h'),
            lambda: _src_raw_feed('https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/socks5.txt', 'socks5h'),
        ]
        cands = []
        with ThreadPoolExecutor(max_workers=5) as pool:
            for res in pool.map(lambda fn: fn(), tasks):
                cands.extend(res)
        # Deduplicate, filter blacklisted proxies, prioritize socks5h:// over http://
        uniq = [u for u in dict.fromkeys(cands) if not self._is_blacklisted(u)]
        uniq.sort(key=lambda u: (0 if u.startswith('socks5h://') else 1))
        return uniq[:45]

    def _pick_fastest_autoproxy(self, country='IN'):
        cc = (country or 'AUTO').upper().strip()
        cands = self._fetch_autoproxy_candidates(cc)
        if not cands:
            raise RuntimeError(f'No live public proxies returned for {cc} right now. Try Cloudflare WARP or Tor ({cc}).')

        def _test_one(uri):
            t0 = time.time()
            for ep in ('https://api.ipify.org?format=json', 'http://api.ipify.org?format=json'):
                try:
                    r = requests.get(
                        ep,
                        proxies={'http': uri, 'https': uri},
                        timeout=5.5,
                        headers={'User-Agent': HTTP_UA},
                    )
                    if r.status_code == 200:
                        ip = (r.json().get('ip') or '').strip()
                        if ip:
                            # Prefer TLS-capable proxies slightly over HTTP-only
                            tls_bonus = 0 if ep.startswith('https://') else 120
                            return (int((time.time() - t0) * 1000) + tls_bonus, uri, ip)
                except Exception:
                    continue
            return None

        verified = []
        with ThreadPoolExecutor(max_workers=min(24, len(cands))) as pool:
            futs = [pool.submit(_test_one, u) for u in cands]
            deadline = time.time() + 14.0
            pending = set(futs)
            while pending and len(verified) < 8 and time.time() < deadline:
                done_s, pending = wait(pending, timeout=0.6, return_when=FIRST_COMPLETED)
                for fut in done_s:
                    try:
                        res = fut.result()
                        if res:
                            verified.append(res)
                    except Exception:
                        pass
        if not verified:
            raise RuntimeError(f'Tested {len(cands)} live {cc} proxies across 5 feeds; none responded within 14s. Try Cloudflare WARP or Tor.')
        # Composite quality score: latency_ms minus 40ms preference bonus for socks5h:// (remote DNS)
        verified.sort(key=lambda x: x[0] - (40 if x[1].startswith('socks5h://') else 0))
        top15 = verified[:15]
        with self.lock:
            self._ap_pool[cc] = top15
            self._ap_idx[cc] = 0
        best = top15[0]
        return best[1], best[0], best[2]

    def vpngate_list(self, country='AUTO'):
        """Live VPN Gate relays. Android only lets an OpenVPN app open a tunnel, so these are exported as .ovpn files."""
        cc = (country or 'AUTO').upper().strip()
        r = requests.get('https://www.vpngate.net/api/iphone/', timeout=20, proxies={'http': None, 'https': None}, headers={'User-Agent': HTTP_UA})
        r.raise_for_status()
        rows = []
        for line in r.text.splitlines():
            if not line or line.startswith(('*', '#')):
                continue
            cols = line.split(',')
            if len(cols) < 15 or not cols[14]:
                continue
            rows.append({'host': cols[0], 'ip': cols[1], 'ping': cols[3], 'mbps': round(int(cols[4]) / 1e6, 1) if cols[4].isdigit() else 0,
                         'country': cols[6].upper().strip(), 'country_name': cols[5], 'sessions': cols[7], 'ovpn': cols[14]})
        if cc != 'AUTO':
            rows = [x for x in rows if x['country'] == cc]
        rows.sort(key=lambda x: -x['mbps'])
        with self.lock:
            self.vpngate_rows = rows[:60]
        return [{k: v for k, v in x.items() if k != 'ovpn'} for x in rows[:60]]

    def vpngate_export(self, ip):
        import base64
        with self.lock:
            row = next((x for x in self.vpngate_rows if x['ip'] == ip), None)
        if not row:
            raise ValueError('Refresh the VPN Gate list first')
        ovpn = base64.b64decode(row['ovpn']).decode('utf-8', 'replace')
        banned = {'script-security', 'up', 'down', 'route-up', 'route-pre-down', 'ipchange', 'plugin', 'config',
                  'client-connect', 'client-disconnect', 'learn-address', 'auth-user-pass-verify', 'tls-verify',
                  'management', 'iproute', 'log', 'log-append', 'writepid', 'status'}
        for cfg_line in ovpn.splitlines():
            words = cfg_line.strip().split()
            if words and words[0].lstrip('-').strip('"\'').lower() in banned:
                raise ValueError(f'Rejected VPN Gate config: unsafe directive "{words[0]}"')
        path = host.export_path(f'vpngate_{row["country"]}_{row["ip"]}.ovpn')
        with open(path, 'w', encoding='utf-8') as f:
            f.write(ovpn)
        return path

    def _start_tor(self, country='AUTO'):
        if not host.tor_available():
            raise RuntimeError('Tor is not part of this build')
        lines = []
        cc = (country or 'AUTO').upper()
        if cc and cc != 'AUTO':
            lines.append(f'ExitNodes {{{cc.lower()}}}')
            # StrictNodes 0 avoids a permanent hang for countries with few Tor exits (e.g. IN)
            lines.append('StrictNodes 0')
        port = host.start_tor('\n'.join(lines), timeout=90)
        return _TorHandle(), '', f'socks5h://127.0.0.1:{port}', 'userspace'


    def _ensure_watchdog(self):
        with self.lock:
            if self._watchdog_started:
                return
            self._watchdog_started = True
        threading.Thread(target=self._watchdog_loop, daemon=True).start()

    def _watchdog_loop(self):
        while not SHUTDOWN_EVENT.is_set():
            SHUTDOWN_EVENT.wait(3)
            if SHUTDOWN_EVENT.is_set():
                break
            try:
                self._heal_once()
            except Exception as e:
                log(f'Egress watchdog error: {str(e)[:100]}')

    def _heal_once(self):
        """Reconnects the chosen tunnel when it died, stopped answering or never came up. Never gives up."""
        now_m = time.monotonic()
        with self.lock:
            if not self.auto_heal or not self.wanted or self.state == 'connecting':
                return
            up = self.enabled and self.state == 'connected' and not self._proc_dead()
            probe = up and now_m >= self._probe_at
            if probe:
                self._probe_at = now_m + PROBE_EVERY
        if up:
            if not probe:
                return
            # The process can be alive while the tunnel is not: after a change of network, for example.
            tel = self.probe_ip()
            with self.lock:
                if not self.wanted or self.state != 'connected':
                    return
                if tel.get('verified'):
                    self.telemetry, self._probe_fails = tel, 0
                    return
                self._probe_fails += 1
                if self._probe_fails < 3:
                    self._probe_at = time.monotonic() + 10
                    return
                self._probe_fails = 0
                self._retry_at = 0.0
                self.state, self.error = 'error', 'The tunnel stopped answering'
        with self.lock:
            if time.monotonic() < self._retry_at:
                return
            wanted = dict(self.wanted or {})
        if not wanted:
            return
        log(f'Egress watchdog: reconnecting {wanted["provider"]} (attempt {self._attempts + 1})')
        ok = self.connect(auto=True, **wanted).get('ok')
        with self.lock:
            if ok:
                self.failovers += 1
                self._attempts = 0
            else:
                self._attempts += 1
                self._retry_at = time.monotonic() + min(120, 5 * (2 ** min(self._attempts, 5)))

    def smart_connect(self, country='IN', scope='userspace', kill_switch=False):
        cc = (country or 'AUTO').upper().strip()
        tiers = []
        # Tier 1: Imported ProtonVPN / WireGuard matching requested country
        with self.lock:
            for prov in ('protonvpn', 'wireguard'):
                for sid, item in self.configs[prov].items():
                    if cc == 'AUTO' or item.get('country') == cc:
                        tiers.append((prov, sid, f'{prov.upper()} ({item["label"]})'))
                        break
        # Tier 2: 5-Source Auto-Proxy for requested country
        tiers.append(('autoproxy', f'ap-{cc.lower()}', f'Auto-Proxy ({cc})'))
        # Tier 3: Cloudflare WARP (for AUTO) or Tor (for country-specific exit like IN)
        if cc == 'AUTO':
            tiers.append(('warp', 'warp-auto', 'Cloudflare WARP'))
            tiers.append(('tor', 'tor-auto', 'Tor (Auto)'))
        else:
            tiers.append(('tor', f'tor-{cc.lower()}', f'Tor ({cc})'))
            tiers.append(('warp', 'warp-auto', 'Cloudflare WARP (Fallback)'))

        errors = []
        for prov, sid, desc in tiers:
            log(f'Smart Connect ({cc}): trying {desc}...')
            res = self.connect(prov, server_id=sid, country=cc, scope=scope, kill_switch=kill_switch)
            if res.get('ok'):
                res['cascade_used'] = desc
                return res
            errors.append(f'{desc}: {res.get("error", "failed")}')
        return {'error': 'All Smart Connect tiers failed -> ' + ' | '.join(errors)[:240], 'status': self.status()}

    def benchmark(self):
        self.check_kill_switch('https://speed.cloudflare.com/__down?bytes=102400')
        proxies = self.get_requests_proxies('https://speed.cloudflare.com/__down?bytes=102400')
        t0 = time.time()
        tel = self.probe_ip(proxy_override=proxies)
        ttfb_ms = tel.get('latency_ms', 0)
        mbps = 0.0
        dl_err = ''
        try:
            t1 = time.time()
            r = requests.get(
                'https://speed.cloudflare.com/__down?bytes=102400',
                proxies=proxies or {'http': None, 'https': None},
                timeout=12,
                headers={'User-Agent': HTTP_UA},
            )
            dt = max(time.time() - t1, 0.001)
            if r.status_code == 200 and r.content:
                mbps = round((len(r.content) * 8) / (dt * 1_000_000), 2)
        except Exception as e:
            dl_err = str(e)[:100]
        dual = self.probe_dual_stack(force=True)
        with self.lock:
            self.metrics['mbps'] = mbps
            self.metrics['ttfb_ms'] = ttfb_ms
            if self.enabled:
                self.telemetry = tel
        return {
            'ok': bool(tel.get('verified')),
            'ttfb_ms': ttfb_ms,
            'mbps': mbps,
            'ipv4': dual.get('ipv4', 'Unavailable'),
            'ipv6': dual.get('ipv6', 'Unavailable'),
            'telemetry': tel,
            'split_tunnel_ok': should_bypass_egress('https://huggingface.co') and should_bypass_egress('https://abc.trycloudflare.com'),
            'error': dl_err,
            'status': self.status(),
        }

    def rotate(self):
        with self.lock:
            if not self.enabled or self.state != 'connected':
                return {'error': 'Connect to a VPN or Proxy first before rotating IP'}
            prov = self.provider
            cc = self.country or 'AUTO'
            sid = self.server_id
            sc = self.scope
            ks = self.kill_switch

        if prov == 'tor':
            return self.tor_new_circuit()

        if prov == 'autoproxy':
            with self.lock:
                pool = list(self._ap_pool.get(cc) or [])
                idx = self._ap_idx.get(cc, 0)
            if len(pool) > 1:
                nxt = (idx + 1) % len(pool)
                lat_ms, uri, found_ip = pool[nxt]
                with self.lock:
                    self._ap_idx[cc] = nxt
                    _sc_u = urlparse(uri).scheme.lower()
                    hp = uri if _sc_u in ('http', 'https') else ''
                    sp = uri if _sc_u in ('socks5', 'socks5h') else ''
                    self.http_proxy = hp
                    self.socks_proxy = sp
                    self.browser_proxy = hp or sp
                    self.server_label = f'Auto-Proxy {cc} ({lat_ms}ms · #{nxt + 1}/{len(pool)})'
                    self.generation += 1
                    self._fail_streak = 0
                    self._apply_env_proxies()
                tel = self.probe_ip()
                with self.lock:
                    self.telemetry = tel
                log(f'Egress rotated -> {self.server_label} · IP={tel.get("ip") or found_ip}')
                return {'ok': True, 'status': self.status()}
            # Refresh pool if only 1 candidate was cached
            return self.connect('autoproxy', server_id=f'ap-{cc.lower()}', country=cc, scope=sc, kill_switch=ks, auto=True)

        if prov in ('protonvpn', 'wireguard', 'proxy'):
            with self.lock:
                ids = list(self.configs[prov].keys())
            if len(ids) > 1:
                cur_i = ids.index(sid) if sid in ids else -1
                next_sid = ids[(cur_i + 1) % len(ids)]
                return self.connect(prov, server_id=next_sid, scope=sc, kill_switch=ks, auto=True)
            return {'error': f'Import at least 2 {prov.upper()} servers to rotate between them'}

        return {'error': f'IP rotation is not supported for single-endpoint {prov.upper()}'}

    def report_egress_success(self):
        with self.lock:
            if self.enabled and self.state == 'connected':
                self.metrics['ok'] += 1
                self._fail_streak = 0

    def report_egress_failure(self):
        need_failover = False
        dead_uri = ''
        with self.lock:
            if not self.enabled or not self.auto_heal or self.state != 'connected':
                return False
            self.metrics['fail'] += 1
            self._fail_streak += 1
            if self._fail_streak >= 3 and self.provider in ('autoproxy', 'tor'):
                self._fail_streak = 0
                self.failovers += 1
                dead_uri = self.http_proxy or self.socks_proxy
                cc = self.country or 'AUTO'
                if self.provider == 'autoproxy' and cc in self._ap_pool:
                    self._ap_pool[cc] = [x for x in self._ap_pool[cc] if x[1] != dead_uri]
                need_failover = True
        if dead_uri and self.provider == 'autoproxy':
            self._blacklist_proxy(dead_uri, ttl=600.0)
        if need_failover:
            with self.lock:
                if getattr(self, '_failover_inflight', False):
                    return False
                self._failover_inflight = True
            def _run_failover():
                try:
                    self.rotate()
                finally:
                    with self.lock:
                        self._failover_inflight = False
            log(f'Egress auto-failover triggered after 3 proxy transport errors -> rotating {self.provider}...')
            threading.Thread(target=_run_failover, daemon=True).start()
            return True
        return False

    def tor_new_circuit(self):
        with self.lock:
            if not self.enabled or self.provider != 'tor':
                return {'error': 'Tor is not currently active'}
        try:
            host.tor_new_circuit()
            time.sleep(1.2)
            tel = self.probe_ip()
            with self.lock:
                self.telemetry = tel
            log(f'Tor circuit renewed -> {tel.get("ip") or "pending"} ({tel.get("country_code") or "?"})')
            return {'ok': True, 'telemetry': tel}
        except Exception as e:
            return {'error': str(e)[:160]}

    def import_config(self, provider, raw_text='', label='', country='', save_hf=False):
        prov = (provider or '').lower().strip()
        if prov in ('protonvpn', 'wireguard'):
            parsed = parse_wireguard_conf(raw_text)
            cc = (country or '').upper().strip() or infer_country_code(label + ' ' + parsed.get('meta_name', ''))
            lbl = (label or '').strip() or parsed.get('meta_name') or f'{prov.upper()} {cc}'
            cid = re.sub(r'[^a-zA-Z0-9_-]', '_', lbl.lower())[:36] or f'{prov}-{int(time.time())}'
            with self.lock:
                self.configs[prov][cid] = {
                    'id': cid, 'label': lbl, 'country': cc,
                    'raw_conf': raw_text.strip(), 'parsed': parsed, 'source': 'ui',
                }
            if save_hf and HF.get('api'):
                try:
                    _hf_commit({f'egress_configs/{prov}/{cid}.conf': raw_text.strip().encode('utf-8')}, 'save network config')
                except Exception as e:
                    log(f'HF config save warning: {e}')
            self._persist()
            log(f'Egress config imported: {prov}/{lbl} ({cc})')
            return {'ok': True, 'id': cid, 'label': lbl, 'country': cc}
        if prov == 'proxy':
            uri = (raw_text or '').strip()
            p = urlparse(uri)
            p.port  # raises ValueError for a bad port
            if p.scheme not in ('http', 'https', 'socks5', 'socks5h') or not p.hostname:
                raise ValueError('Proxy URL must start with http://, https://, socks5://, or socks5h://')
            cc = (country or '').upper().strip() or infer_country_code(label + ' ' + uri)
            lbl = (label or '').strip() or f'{p.hostname}:{p.port or ""}'
            cid = re.sub(r'[^a-zA-Z0-9_-]', '_', lbl.lower())[:36] or f'proxy-{int(time.time())}'
            payload = None
            with self.lock:
                self.configs['proxy'][cid] = {
                    'id': cid, 'label': lbl, 'country': cc, 'uri': uri, 'source': 'ui',
                }
                if save_hf and HF.get('api'):
                    payload = [
                        {'id': v['id'], 'label': v['label'], 'country': v['country'], 'uri': v['uri']}
                        for v in self.configs['proxy'].values() if v.get('source') in ('ui', 'hf')
                    ]
            if payload is not None:
                try:
                    _hf_commit({'egress_configs/proxy/proxies.json': json.dumps(payload, indent=2).encode('utf-8')}, 'save proxy list')
                except Exception as e:
                    log(f'HF proxy save warning: {e}')
            self._persist()
            log(f'Proxy imported: {lbl} ({cc})')
            return {'ok': True, 'id': cid, 'label': lbl, 'country': cc}
        if prov == 'tailscale':
            key = (raw_text or '').strip()
            node = (label or '').strip()
            if key and not key.startswith('tskey-'):
                raise ValueError('Tailscale auth key should start with tskey-')
            if not key and not node:
                raise ValueError('Enter an auth key or an exit node')
            with self.lock:
                if key:
                    self.tailscale_authkey = key
                if node and not any(n['id'] == node for n in self.tailscale_nodes):
                    self.tailscale_nodes.append({'id': node, 'label': node, 'country': infer_country_code(node)})
            self._persist()
            log('Tailscale settings saved')
            return {'ok': True, 'id': node or 'tailscale-key', 'label': node or 'Tailscale Auth Key', 'country': 'AUTO'}
        raise ValueError(f'Unsupported provider for import: {prov}')

    def delete_config(self, provider, server_id):
        prov = (provider or '').lower().strip()
        if prov == 'tailscale':
            with self.lock:
                self.tailscale_nodes = [n for n in self.tailscale_nodes if n['id'] != server_id]
            self._persist()
            return {'ok': True, 'catalog': self.catalog(), 'status': self.status()}
        if prov not in ('protonvpn', 'wireguard', 'proxy'):
            return {'error': 'Only imported ProtonVPN, WireGuard, or Proxy entries can be removed'}
        need_disc = False
        with self.lock:
            if server_id not in self.configs[prov]:
                return {'error': 'Server config not found'}
            hf_path = self.configs[prov][server_id].get('hf_path')
            del self.configs[prov][server_id]
            need_disc = bool(self.enabled and self.provider == prov and self.server_id == server_id)
        self._persist()
        if need_disc:
            self.disconnect(keep_kill_switch=True, forget=True)
        if HF.get('api') and HF.get('repo'):
            try:
                if prov == 'proxy':
                    with self.lock:
                        payload = [
                            {'id': v['id'], 'label': v['label'], 'country': v['country'], 'uri': v['uri']}
                            for v in self.configs['proxy'].values() if v.get('source') in ('ui', 'hf')
                        ]
                    _local_delete('egress_configs/proxy/proxies.json')  # copy left by earlier versions
                    _hf_commit({'egress_configs/proxy/proxies.json': json.dumps(payload, indent=2).encode('utf-8')}, 'update proxy list')
                else:
                    target_hf = hf_path or f'egress_configs/{prov}/{server_id}.conf'
                    _local_delete(target_hf)
                    hf_delete(lambda f: f == target_hf)
            except Exception as e:
                log(f'HF config delete warning: {e}')
        log(f'Egress config removed: {prov}/{server_id}')
        return {'ok': True, 'catalog': self.catalog(), 'status': self.status()}

    def connect(self, provider, server_id='', country='', scope='userspace', kill_switch=False, auto=False):
        """auto: the app is restoring or repairing the connection; a failure then does not forget it."""
        prov = (provider or '').lower().strip()
        if prov not in ('autoproxy', 'warp', 'protonvpn', 'wireguard', 'tor', 'vpngate', 'tailscale', 'proxy'):
            return {'error': f'Unknown provider: {prov}'}
        previous = getattr(THREAD_LOCAL, 'tunneling', False)
        THREAD_LOCAL.tunneling = True  # what setting up the tunnel sends must not wait for the tunnel
        try:
            res = self._connect(prov, server_id, country, scope, kill_switch, auto)
        finally:
            THREAD_LOCAL.tunneling = previous
        return res

    def _connect(self, prov, server_id, country, scope, kill_switch, auto):
        with self.op_lock:
            if auto and self.wanted is None and self.state in ('off', 'error'):
                return {'error': 'Disconnected meanwhile', 'status': self.status()}
            with self.lock:
                self._stop_proc()
                self.state = 'connecting'
                self.provider = prov
                self.error = ''
                self.kill_switch = bool(kill_switch)
                req_scope = 'system_tun' if (scope == 'system_tun' and self.tun_capable) else 'userspace'
                item_snap = None
                if prov in ('protonvpn', 'wireguard', 'proxy'):
                    pool = self.configs[prov]
                    item_snap = dict(pool.get(server_id)) if (server_id and server_id in pool) else (dict(next(iter(pool.values()))) if pool else None)
            try:
                proc, hp, sp, actual_scope = None, '', '', req_scope
                lbl, cc, sid = '', (country or 'AUTO').upper(), server_id
                if prov in ('protonvpn', 'wireguard'):
                    if not item_snap:
                        raise RuntimeError(f'No {prov.upper()} WireGuard .conf imported yet. Paste a .conf below first.')
                    proc, hp, sp, actual_scope = self._start_wireguard_engine(item_snap['parsed'], req_scope)
                    sid, lbl, cc = item_snap['id'], item_snap['label'], item_snap['country']
                elif prov == 'warp':
                    wg = self._ensure_warp_conf()
                    proc, hp, sp, actual_scope = self._start_wireguard_engine(wg, req_scope)
                    sid, lbl, cc = 'warp-auto', 'Cloudflare WARP', 'AUTO'
                elif prov == 'tailscale':
                    proc, hp, sp, actual_scope = self._start_tailscale(exit_node=sid)
                    sid = sid or 'auto'
                    lbl = f'Tailscale ({sid})'
                    cc = infer_country_code(sid)
                elif prov == 'proxy':
                    if not item_snap:
                        raise RuntimeError('No HTTP/SOCKS5 proxy configured yet. Add one below first.')
                    proc, hp, sp, actual_scope = self._chain_proxy(item_snap['uri'])
                    sid, lbl, cc = item_snap['id'], item_snap['label'], item_snap['country']
                elif prov == 'autoproxy':
                    if sid.startswith('ap-'):
                        cc = sid.split('-', 1)[1].upper()
                    uri, lat_ms, found_ip = self._pick_fastest_autoproxy(country=cc)
                    hp = uri if uri.startswith(('http://', 'https://')) else ''
                    sp = uri if uri.startswith(('socks5://', 'socks5h://')) else ''
                    sid = f'ap-{cc.lower()}'
                    lbl = f'Auto-Proxy {cc} ({lat_ms}ms)'
                    actual_scope = 'userspace'
                elif prov == 'vpngate':
                    raise RuntimeError('VPN Gate relays need an OpenVPN app on Android: use "Browse relays" and export the .ovpn file.')
                elif prov == 'tor':
                    if sid.startswith('tor-'):
                        cc = sid.split('-', 1)[1].upper()
                    proc, hp, sp, actual_scope = self._start_tor(country=cc)
                    sid = f'tor-{cc.lower()}'
                    lbl = f'Tor ({COUNTRY_NAMES.get(cc, cc)})'

                with self.lock:
                    self.proc = proc
                    self.enabled = True
                    self.state = 'connected'
                    self.provider = prov
                    self.server_id = sid
                    self.server_label = lbl
                    self.country = cc
                    self.scope = actual_scope
                    self.http_proxy = hp
                    self.socks_proxy = sp
                    self.browser_proxy = hp or sp
                    self.connected_at = now().isoformat(timespec='seconds')
                    self.generation += 1
                    self._fail_streak = 0
                    self._probe_fails, self._probe_at = 0, time.monotonic() + PROBE_EVERY
                self._apply_env_proxies()
                self._want({'provider': prov, 'server_id': sid, 'country': cc, 'scope': actual_scope,
                            'kill_switch': bool(kill_switch)})
            except Exception as e:
                with self.lock:
                    self._stop_proc()
                    self.enabled = False
                    self.state = 'error'
                    self.error = str(e)[:220]
                    self.http_proxy = self.socks_proxy = self.browser_proxy = ''
                    self.generation += 1
                    self._apply_env_proxies()
                if not auto:
                    self._want(None)  # the user sees the error and decides; nothing keeps retrying it
                log(f'Egress connect failed ({prov}): {self.error}')
                return {'error': self.error, 'status': self.status()}

        self._ensure_watchdog()
        # Verify exit IP outside the lock
        tel = self.probe_ip()
        with self.lock:
            self.telemetry = tel
            if tel.get('country_code') and self.country in ('', 'AUTO'):
                self.country = tel['country_code']
        log(f'Egress connected: {prov} [{self.server_label}] · scope={self.scope} · IP={tel.get("ip") or "unverified"} ({tel.get("country_code") or self.country})')
        return {'ok': True, 'status': self.status()}

    def disconnect(self, keep_kill_switch=False, forget=False):
        """forget: the user disconnected, so it is not restored or reconnected (closing the app keeps it)."""
        if forget:
            self._want(None)
        with self.op_lock:
            if forget:
                self._want(None)
            with self.lock:
                self._stop_proc()
                if not keep_kill_switch:
                    self.kill_switch = False
                self.enabled = False
                self.state = 'off'
                self.provider = ''
                self.server_id = ''
                self.server_label = ''
                self.country = ''
                self.scope = 'userspace'
                self.http_proxy = ''
                self.socks_proxy = ''
                self.browser_proxy = ''
                self.error = ''
                self.connected_at = ''
                self.telemetry = {'ip': '', 'country': '', 'country_code': '', 'city': '', 'org': '', 'latency_ms': 0, 'verified': False}
                self.generation += 1
                self._apply_env_proxies()
        log('Egress disconnected -> Direct mode (Off)')
        return {'ok': True, 'status': self.status()}
    def catalog(self):
        with self.lock:
            bins = self._bins()
            wg_ready = bins['sing_box'] or bins['wireproxy']
            return {
                'bins': bins,
                'tun_capable': self.tun_capable,
                'bypass': list(BYPASS_SUFFIXES),
                'providers': [
                    {
                        'id': 'autoproxy',
                        'name': '1-Click Auto Proxy',
                        'protocol': 'Zero-Config India & Global',
                        'ready': True,
                        'engine_ok': True,
                        'count': len(AUTOPROXY_COUNTRIES),
                        'servers': AUTOPROXY_COUNTRIES,
                    },
                    {
                        'id': 'vpngate',
                        'name': 'VPN Gate (Academic)',
                        'protocol': 'OpenVPN · India & Global',
                        'ready': False,
                        'engine_ok': True,
                        'export_only': True,
                        'count': 5,
                        'servers': [
                            {'id': 'vg-in', 'country': 'IN', 'label': 'India (VPN Gate Auto)', 'meta': 'Fastest Tsukuba IN relay'},
                            {'id': 'vg-auto', 'country': 'AUTO', 'label': 'Global Fastest Relay', 'meta': 'Highest Mbps academic relay'},
                            {'id': 'vg-jp', 'country': 'JP', 'label': 'Japan (VPN Gate)', 'meta': 'University of Tsukuba JP'},
                            {'id': 'vg-us', 'country': 'US', 'label': 'United States (VPN Gate)', 'meta': 'US academic relay'},
                            {'id': 'vg-sg', 'country': 'SG', 'label': 'Singapore (VPN Gate)', 'meta': 'SG academic relay'},
                        ],
                    },
                    {
                        'id': 'protonvpn',
                        'name': 'ProtonVPN',
                        'protocol': 'WireGuard (.conf)',
                        'ready': wg_ready and bool(self.configs['protonvpn']),
                        'engine_ok': wg_ready,
                        'count': len(self.configs['protonvpn']),
                        'servers': [
                            {'id': v['id'], 'label': v['label'], 'country': v['country'], 'meta': v['parsed']['server']}
                            for v in self.configs['protonvpn'].values()
                        ],
                    },
                    {
                        'id': 'warp',
                        'name': 'Cloudflare WARP',
                        'protocol': 'WireGuard Userspace',
                        'ready': wg_ready,
                        'engine_ok': wg_ready,
                        'count': 1,
                        'servers': [
                            {'id': 'warp-auto', 'label': 'Cloudflare WARP (Nearest PoP)', 'country': 'AUTO', 'meta': 'Free zero-account WireGuard'}
                        ],
                    },
                    {
                        'id': 'wireguard',
                        'name': 'WireGuard BYO',
                        'protocol': 'Mullvad / IVPN / Custom',
                        'ready': wg_ready and bool(self.configs['wireguard']),
                        'engine_ok': wg_ready,
                        'count': len(self.configs['wireguard']),
                        'servers': [
                            {'id': v['id'], 'label': v['label'], 'country': v['country'], 'meta': v['parsed']['server']}
                            for v in self.configs['wireguard'].values()
                        ],
                    },
                    {
                        'id': 'tailscale',
                        'name': 'Tailscale Exit',
                        'protocol': 'Userspace Mesh VPN (experimental)',
                        'ready': bins['sing_box'] and bool(self.tailscale_authkey) and bool(self.tailscale_nodes),
                        'engine_ok': bins['sing_box'],
                        'has_key': bool(self.tailscale_authkey),
                        'count': len(self.tailscale_nodes),
                        'servers': list(self.tailscale_nodes),
                    },
                    {
                        'id': 'proxy',
                        'name': 'HTTP / SOCKS5',
                        'protocol': 'Commercial / Private Pool',
                        'ready': bool(self.configs['proxy']),
                        'engine_ok': True,
                        'count': len(self.configs['proxy']),
                        'servers': [
                            {'id': v['id'], 'label': v['label'], 'country': v['country'], 'meta': mask_proxy_uri(v['uri'])}
                            for v in self.configs['proxy'].values()
                        ],
                    },
                    {
                        'id': 'tor',
                        'name': 'Tor Network',
                        'protocol': 'SOCKS5 Onion Routing',
                        'ready': bins['tor'],
                        'engine_ok': bins['tor'],
                        'count': len(TOR_EXIT_COUNTRIES),
                        'servers': TOR_EXIT_COUNTRIES,
                    },
                ],
            }

    def status(self):
        with self.lock:
            return {
                'enabled': self.enabled,
                'state': self.state,
                'provider': self.provider,
                'server_id': self.server_id,
                'server_label': self.server_label,
                'country': self.country,
                'scope': self.scope,
                'kill_switch': self.kill_switch,
                'tun_capable': self.tun_capable,
                'connected_at': self.connected_at,
                'error': self.error,
                'wanted': (self.wanted or {}).get('provider', ''),
                'telemetry': dict(self.telemetry),
                'failovers': self.failovers,
                'metrics': dict(self.metrics),
                'backups': len(self._ap_pool.get(self.country or 'AUTO', [])) if self.provider == 'autoproxy' else len(self.configs.get(self.provider, {})),
                'quality': self.quality_snapshot(),
                'gateway': {
                    'http': mask_proxy_uri(self.http_proxy) if self.enabled else '',
                    'socks': mask_proxy_uri(self.socks_proxy) if self.enabled else '',
                },
            }

    def quality_snapshot(self):
        eid = f'{self.provider}:{self.server_id or self.country or "default"}' if self.enabled else 'direct'
        return self.pool_tracker.metrics_for(eid)

    def find_best_exit_for_domain(self, domain):
        dom = strip_www(urlparse(domain).hostname if '://' in str(domain) else str(domain))
        pref = self.pool_tracker.preferred_exit(dom)
        if pref:
            return {'ok': True, 'domain': dom, 'recommended_exit': pref, 'source': 'affinity', 'metrics': self.pool_tracker.metrics_for(pref)}
        with self.lock:
            candidates = []
            for prov in ('protonvpn', 'wireguard', 'proxy'):
                for sid in self.configs.get(prov, {}):
                    candidates.append(f'{prov}:{sid}')
        if not candidates:
            return {'ok': True, 'domain': dom, 'recommended_exit': self.server_id or 'direct', 'source': 'current', 'metrics': self.quality_snapshot()}
        best = min(candidates, key=lambda eid: (self.pool_tracker.metrics_for(eid)['block_rate'], self.pool_tracker.metrics_for(eid)['p95_ms']))
        return {'ok': True, 'domain': dom, 'recommended_exit': best, 'source': 'pool_ranking', 'metrics': self.pool_tracker.metrics_for(best)}


HOLD_SECONDS = 60   # how long requests wait for a tunnel that is down
PROBE_EVERY = 90    # seconds between checks that the tunnel still carries traffic
EGRESS = EgressManager()

_CURL_EXC_MOD = getattr(_curl_requests, 'exceptions', None) if _HAS_CURL_CFFI else None
_CURL_REQ_EXC = getattr(_CURL_EXC_MOD, 'RequestException', None) or getattr(_curl_requests, 'RequestsError', None)
_HTTP_EXCEPTIONS = (requests.RequestException,) + ((_CURL_REQ_EXC,) if _CURL_REQ_EXC else ())
_PROXY_ERRS = (requests.exceptions.ProxyError, requests.exceptions.ConnectTimeout) + tuple(
    x for x in (getattr(_CURL_EXC_MOD, 'ProxyError', None), getattr(_CURL_EXC_MOD, 'Timeout', None)) if x is not None
)


def http_engine(proxy='', override=None):
    """Which HTTP client to use: explicit override, user's choice, falling back to one available on this device."""
    want = str(override or getattr(THREAD_LOCAL, 'http_client_override', None) or CFG.get('http_client') or 'auto')
    on_android = getattr(host, 'lib_dir', None) is not None
    proxy_has_login = bool(proxy) and '@' in proxy
    if want == 'auto':
        # On the phone cURL is opt-in: its Android build cannot be exercised by the emulator tests.
        if _HAS_CURL_CFFI and not on_android and not CFG.get('polite_bot'):
            return 'curl'
        return 'okhttp' if on_android and not proxy_has_login else 'requests'
    if want == 'curl' and not _HAS_CURL_CFFI:
        return 'okhttp' if on_android else 'requests'
    if want == 'okhttp' and (not on_android or proxy_has_login):
        return 'requests'
    return want


_LANES = itertools.count()


def get_session():
    with EGRESS.lock:
        cur_gen = EGRESS.generation
        THREAD_LOCAL.spread = False
        if EGRESS.enabled and EGRESS.state == 'connected' and (EGRESS.socks_proxy or EGRESS.http_proxy):
            p = EGRESS.socks_proxy or EGRESS.http_proxy
            if CFG.get('spread_proxies') and EGRESS.provider == 'proxy':
                # Each download thread keeps to one of the saved proxies, so parallel requests leave
                # from different addresses.
                saved = [c['uri'] for c in EGRESS.configs['proxy'].values() if c.get('uri')]
                if len(saved) > 1:
                    if getattr(THREAD_LOCAL, 'lane', None) is None:
                        THREAD_LOCAL.lane = next(_LANES)
                    p = saved[THREAD_LOCAL.lane % len(saved)]
                    THREAD_LOCAL.spread = True
            px = {'http': p, 'https': p}
        else:
            px = None
    engine = http_engine(px['https'] if px else '')
    use_h2 = engine == 'curl'
    sess = getattr(THREAD_LOCAL, 'session', None)
    if (sess is None or getattr(THREAD_LOCAL, 'egress_gen', -1) != cur_gen or getattr(THREAD_LOCAL, 'engine', '') != engine
            or getattr(THREAD_LOCAL, 'px', None) != px):
        THREAD_LOCAL.px = px
        if sess is not None:
            try:
                sess.close()
            except Exception:
                pass
        if engine == 'curl':
            h2_hdrs = {k: v for k, v in BASE_HEADERS.items() if k.lower() != 'connection'}
            sess = _curl_requests.Session(trust_env=False, proxies=px or {})
            sess.headers.update(h2_hdrs)
        elif engine == 'okhttp':
            sess = OkHttpSession(proxies=px)
            sess.headers.update(BASE_HEADERS)
        else:
            sess = requests.Session()
            sess.cookies = SHARED_COOKIES
            adapter = PublicOnlyAdapter(pool_connections=128, pool_maxsize=128, max_retries=0)
            sess.mount('http://', adapter)
            sess.mount('https://', adapter)
            sess.headers.update(BASE_HEADERS)
            sess.proxies.update(px if px else {'http': None, 'https': None})
        THREAD_LOCAL.session = sess
        THREAD_LOCAL.egress_gen = cur_gen
        THREAD_LOCAL.use_h2 = use_h2
        THREAD_LOCAL.engine = engine
    return sess


# ---------- URL & host helpers ----------
def strip_www(host):
    host = (host or '').lower().strip()
    return host[4:] if host.startswith('www.') else host


def same_site(url_a, url_b):
    pa, pb = urlparse(url_a), urlparse(url_b)
    if not pa.hostname or not pb.hostname:
        return False
    return strip_www(pa.hostname) == strip_www(pb.hostname)


def same_origin(url_a, url_b):
    pa, pb = urlparse(url_a), urlparse(url_b)
    if not pa.hostname or not pb.hostname:
        return False
    def _eff_port(p):
        if p.port:
            return p.port
        return 443 if p.scheme.lower() == 'https' else 80
    return (
        pa.scheme.lower() == pb.scheme.lower()
        and pa.hostname.lower() == pb.hostname.lower()
        and _eff_port(pa) == _eff_port(pb)
    )


def root_of(s):
    s = (s or '').strip()
    if not s:
        return ''
    if re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*:', s) and not re.match(r'^https?://', s, re.I):
        return ''
    if '://' not in s:
        s = 'https://' + s
    p = urlparse(s)
    if p.scheme.lower() not in ('http', 'https') or not p.hostname or '.' not in p.hostname:
        return ''
    return f'{p.scheme.lower()}://{p.netloc.lower()}'


def normalize_url(base, raw):
    if not raw:
        return ''
    raw = raw.strip()
    if not raw or raw[0] == '#' or raw.startswith(('mailto:', 'tel:', 'javascript:', 'data:', 'blob:')):
        return ''
    try:
        joined = urljoin(base, raw)
        if '#' in joined:
            joined = joined.split('#', 1)[0]
        p = urlparse(joined)
        scheme = p.scheme.lower()
        if (scheme != 'http' and scheme != 'https') or not p.netloc:
            return ''
        if p.query:
            q_pairs = sorted(
                (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                if k.lower() not in TRACKING_PARAMS
            )
            clean_query = urlencode(q_pairs, doseq=True) if q_pairs else ''
        else:
            clean_query = ''
        host = (p.hostname or '').lower()
        if ':' in host:
            host = f'[{host}]'
        port = p.port
        if port and not ((scheme == 'http' and port == 80) or (scheme == 'https' and port == 443)):
            netloc = f'{host}:{port}'
        else:
            netloc = host
        clean_path = p.path or '/'
        if len(clean_path) > 1 and clean_path[-1] == '/':
            clean_path = clean_path.rstrip('/') or '/'
        return urlunparse((scheme, netloc, clean_path, '', clean_query, ''))
    except ValueError:
        return ''


def is_challenge_response(status_code, headers, text_sample):
    h_lower = {k.lower(): v for k, v in (headers or {}).items()}
    if h_lower.get('cf-mitigated', '').lower() == 'challenge':
        return True
    if status_code in (403, 429, 503):
        sample = (text_sample or '')[:8192].lower()
        if any(marker in sample for marker in CHALLENGE_MARKERS):
            return True
    return False


# ---------- SSRF guard (LRU + Pre-Warmer), AIMD rate controller, robots.txt ----------
DNS_CACHE_LOCK = threading.Lock()
DNS_CACHE = OrderedDict()  # host -> (is_public_bool, expires_at)
DNS_TTL = 300.0
DNS_CACHE_MAX = 32768
_DNS_PREWARM_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix='dns-prewarm')
atexit.register(lambda: _DNS_PREWARM_POOL.shutdown(wait=False, cancel_futures=True))


def _is_public_host(host):
    h = (host or '').lower().strip().rstrip('.')
    if not h:
        return False
    now_t = time.monotonic()
    with DNS_CACHE_LOCK:
        hit = DNS_CACHE.get(h)
        if hit and hit[1] > now_t:
            DNS_CACHE.move_to_end(h)
            return hit[0]
    try:
        infos = socket.getaddrinfo(h, None)
        ok = bool(infos) and all(_is_public_ip(a[4][0]) for a in infos)
    except (socket.gaierror, ValueError):
        ok = False
    with DNS_CACHE_LOCK:
        DNS_CACHE[h] = (ok, now_t + DNS_TTL)
        DNS_CACHE.move_to_end(h)
        while len(DNS_CACHE) > DNS_CACHE_MAX:
            DNS_CACHE.popitem(last=False)
    return ok


def prewarm_dns(urls):
    hosts = set()
    for u in (urls or ()):
        try:
            h = (urlparse(u).hostname or '').lower().strip()
            if h and h not in DNS_CACHE:
                hosts.add(h)
        except Exception:
            pass
    for h in list(hosts)[:1024]:
        try:
            _DNS_PREWARM_POOL.submit(_is_public_host, h)
        except Exception:
            pass


def public(url):
    if not isinstance(url, str) or any(ord(c) < 32 or ord(c) == 127 for c in url):
        return False
    m = re.match(r'^https?://([^/?#]*)', url, re.I)
    if not m:
        return False
    authority = m.group(1)
    # Backslashes and userinfo make URL parsers disagree about the real host.
    if any(c in authority for c in '\\@ '):
        return False
    try:
        host = urlparse(url).hostname
        if authority.isascii() and (parse_url(url).host or '').strip('[]').lower() != (host or '').lower():
            return False
    except (ValueError, LocationParseError):
        return False
    return _is_public_host(host)


def _is_public_ip(ip):
    addr = ipaddress.ip_address(ip.split('%')[0])
    return addr.is_global and not addr.is_multicast


def _checked_socket(sock):
    ip = sock.getpeername()[0]
    if not _is_public_ip(ip):
        sock.close()
        raise ValueError('address not allowed (resolved to a private address)')
    return sock


class _GuardedHTTPConnection(HTTPConnection):
    def _new_conn(self):
        return _checked_socket(super()._new_conn())


class _GuardedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        return _checked_socket(super()._new_conn())


class _GuardedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _GuardedHTTPConnection


class _GuardedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _GuardedHTTPSConnection


class PublicOnlyAdapter(HTTPAdapter):
    """Checks the connected IP before any bytes are sent (stops DNS rebinding). Proxies are unaffected."""
    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {'http': _GuardedHTTPPool, 'https': _GuardedHTTPSPool}


def safe_host(origin):
    return public(origin)


def effective_ua():
    if CFG.get('polite_bot'):
        contact = (CFG.get('bot_contact') or '').strip()
        if contact:
            return f'WebScrapBot/{VERSION} (+{contact})'
        return f'WebScrapBot/{VERSION}'
    return CFG.get('user_agent') or HTTP_UA


class AIMDHostController:
    """Per-host pacing that only acts when there is a reason: full speed until a site pushes back (429,
    repeated 5xx/timeouts) or its robots.txt asks for a delay; caps lookahead so parallel pools never
    stall for tens of seconds after a transient error."""
    UNPACED = 200.0   # at this rate and above nothing is held back
    PUSHBACK = 24.0   # the first push-back counts from here, however fast things were going
    MAX_LOOKAHEAD = 3.0  # never pre-reserve future slots more than 3s out (stops 64+ thread herd stalls)

    def __init__(self, ai_step=1.0, min_rps=0.5, max_rps=5000.0):
        self._meta_lock = threading.Lock()
        self._hosts = {}  # host -> {'lock', 'next_at', 'rps', 'floor_delay', 'asked', 'streak'}
        self.ai_step = float(ai_step)
        self.min_rps = float(min_rps)
        self.max_rps = float(max_rps)

    def _get(self, host):
        h = (host or '').lower().strip()
        with self._meta_lock:
            st = self._hosts.get(h)
            if st is None:
                base_delay = max(0.0, float(CFG['delay']))
                st = {
                    'lock': threading.Lock(),
                    'next_at': 0.0,
                    'rps': min(self.max_rps, 1.0 / base_delay) if base_delay else self.max_rps,
                    'floor_delay': base_delay,
                    'asked': False,  # the site pushed back, or its robots.txt asks for a delay
                    'streak': 0,
                }
                self._hosts[h] = st
            return st

    def set_floor_delay(self, host, delay):
        st = self._get(host)
        with st['lock']:
            st['floor_delay'] = max(float(delay), float(CFG['delay']), 0.05)
            st['rps'] = min(st['rps'], 1.0 / st['floor_delay'])
            st['asked'] = True

    def wait(self, host):
        st = self._get(host)
        with st['lock']:
            if not st['asked'] and getattr(THREAD_LOCAL, 'burst', False):
                return
            if not st['floor_delay'] and st['rps'] >= self.UNPACED:
                return
            now_ts = time.monotonic()
            # Keep pre-reservation bounded so dozens/hundreds of parallel workers wake quickly after recovery.
            gap = max(st['floor_delay'], 1.0 / max(self.min_rps, st['rps']))
            max_wait = max(st['floor_delay'], self.MAX_LOOKAHEAD)
            at = min(now_ts + max_wait, max(now_ts, st['next_at']))
            st['next_at'] = min(now_ts + max_wait, at + max(st['floor_delay'], gap * random.uniform(0.85, 1.15)))
        sleep_for = at - now_ts
        if sleep_for > 0:
            tasks.pause(sleep_for)

    def record(self, host, status_code=200, ok=True):
        st = self._get(host)
        with st['lock']:
            floor = st['floor_delay']
            max_allowed = min(self.max_rps, 1.0 / floor) if floor else self.max_rps
            sc = int(status_code or 0)
            if ok and sc < 400:
                st['streak'] = 0
                st['rps'] = min(max_allowed, st['rps'] * 1.2 + self.ai_step)
            elif sc == 429:
                st['asked'] = True
                st['streak'] += 1
                st['rps'] = max(self.min_rps, min(st['rps'], self.PUSHBACK) * 0.40)
            elif sc in (403, 502, 503, 504) or sc >= 500 or not sc:
                st['streak'] += 1
                # A single isolated timeout/error in a 64-worker burst should not crush the whole domain.
                if st['streak'] >= 3 or not getattr(THREAD_LOCAL, 'burst', False):
                    st['asked'] = True
                    factor = 0.55 if sc in (502, 503, 504) else 0.70
                    st['rps'] = max(self.min_rps, min(st['rps'], self.PUSHBACK) * factor)
            # A missing page (404, 410, ...) says nothing about the server's load.
        with self._meta_lock:
            if len(self._hosts) > 4096:
                self._hosts.pop(next(iter(self._hosts)), None)

    def clear(self):
        with self._meta_lock:
            self._hosts.clear()


HOST_LIMITER = AIMDHostController()


def throttle(host):
    HOST_LIMITER.wait(host)


def record_host_outcome(host, ok=True, status_code=None):
    sc = status_code if status_code is not None else (200 if ok else 503)
    HOST_LIMITER.record(host, status_code=sc, ok=ok)


ROBOTS_INFLIGHT = {}


def rules(url):
    p = urlparse(url)
    root = f'{p.scheme.lower()}://{p.netloc.lower()}'
    now_t = time.monotonic()
    with ROBOTS_LOCK:
        cached = ROBOTS.get(root)
        if cached is not None and cached[1] > now_t:
            return cached[0]
        host_lock = ROBOTS_INFLIGHT.setdefault(root, threading.Lock())

    with tasks.holding(host_lock):
        now_t = time.monotonic()
        with ROBOTS_LOCK:
            cached = ROBOTS.get(root)
            if cached is not None and cached[1] > now_t:
                return cached[0]
        rp = RobotFileParser()
        ttl = 3600.0
        try:
            r = fetch_http(root + '/robots.txt', respect_robots=False, timeout=15, max_bytes=512_000)
            if r.status_code == 200 and 'text/html' not in r.headers.get('content-type', '').lower():
                rp.parse(r.text.splitlines())
                delay = rp.crawl_delay(ROBOTS_UA) or rp.crawl_delay('*')
                if delay and CFG.get('obey_robots', True):
                    HOST_LIMITER.set_floor_delay(p.netloc.lower(), min(float(delay), 60.0))
            elif r.status_code >= 500 or r.status_code == 429:
                rp.parse([])
                ttl = 60.0
            else:
                rp.parse([])
        except KillSwitchTripped:
            with ROBOTS_LOCK:
                ROBOTS_INFLIGHT.pop(root, None)
            raise
        except Exception:
            rp.parse([])
            ttl = 60.0

        with ROBOTS_LOCK:
            if len(ROBOTS) > 2048:
                ROBOTS.clear()
            ROBOTS[root] = (rp, time.monotonic() + ttl)
            ROBOTS_INFLIGHT.pop(root, None)
        return rp


def robots_allows(url):
    return not CFG.get('obey_robots', True) or rules(url).can_fetch(ROBOTS_UA, url)


def check_robots(url):
    if not robots_allows(url):
        raise PermissionError('disallowed by robots.txt')


def redirect_refused(url):
    return f'the site redirected to {url[:120]}, which its robots.txt does not allow - usually a rate limit or a check page'


# ---------- bounded-memory HTTP fetcher ----------
class HttpResult:
    __slots__ = ('url', 'status_code', 'headers', 'content', '_text', '_encoding')

    def __init__(self, url, status_code, headers, content, encoding=None):
        self.url = url
        self.status_code = status_code
        self.headers = CaseInsensitiveDict(headers or {})
        self.content = content
        self._text = None
        self._encoding = encoding or 'utf-8'

    @property
    def text(self):
        if self._text is None:
            self._text = self.content.decode(self._encoding, 'replace')
        return self._text

    def json(self):
        if self._text is None and self._encoding.lower() in ('utf-8', 'utf8', 'ascii'):
            try:
                return json.loads(self.content)
            except Exception:
                pass
        return json.loads(self.text)


def _parse_retry_after(val, default_s):
    val = (val or '').strip()
    if not val:
        return default_s
    if val.isdigit():
        return max(0, int(val))
    try:
        dt = parsedate_to_datetime(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return default_s


def _cond_cache_put(cache_key, entry):
    entry_bytes = len(entry.get('content') or b'')
    if entry_bytes > COND_CACHE_MAX_BYTES:
        return
    with COND_CACHE_LOCK:
        old = COND_CACHE.pop(cache_key, None)
        if old is not None:
            COND_CACHE_BYTES[0] = max(0, COND_CACHE_BYTES[0] - len(old.get('content') or b''))
        while COND_CACHE and (
            len(COND_CACHE) >= COND_CACHE_MAX
            or COND_CACHE_BYTES[0] + entry_bytes > COND_CACHE_MAX_TOTAL_BYTES
        ):
            _, evicted = COND_CACHE.popitem(last=False)
            COND_CACHE_BYTES[0] = max(0, COND_CACHE_BYTES[0] - len(evicted.get('content') or b''))
        COND_CACHE[cache_key] = entry
        COND_CACHE_BYTES[0] += entry_bytes


# ---------- sessions: one returning visitor per site ----------
SITE_FILE = os.path.join(host.data_dir, 'site_sessions.json')
SITE_LOCK = threading.Lock()
BROWSER_SITES = {}  # origin -> when it first refused the plain HTTP client
NEEDS_USER = {}     # origin -> address the person should open once in the on-screen browser
WARMED = {}         # origin -> when its homepage was last visited
_WARM_LOCKS = {}
WARM_TTL = 1200.0
SHARED_COOKIES = requests.cookies.RequestsCookieJar()
try:
    with open(SITE_FILE, encoding='utf-8') as _f:
        BROWSER_SITES.update(json.load(_f))
except (OSError, ValueError):
    pass


def origin_of(url):
    p = urlparse(url)
    return f'{p.scheme.lower()}://{p.netloc.lower()}'


def _save_sites():
    try:
        with open(SITE_FILE, 'w', encoding='utf-8') as f:
            json.dump(BROWSER_SITES, f)
    except OSError as e:
        log(f'Could not save site sessions: {str(e)[:80]}')


def browser_allowed():
    return bool(CFG.get('browser_session')) and not getattr(THREAD_LOCAL, 'no_browser', False) and host.has_browser()


def remember_browser_site(url):
    origin = origin_of(url)
    with SITE_LOCK:
        if origin not in BROWSER_SITES:
            BROWSER_SITES[origin] = time.time()
            _save_sites()
            log(f'{origin} refuses plain downloads - continuing inside a browser session')


WAITING = {}    # origin -> how many downloads are holding for the person
VERIFIED = {}   # origin -> how often the person has passed its check


def clear_needs_user(url):
    origin = origin_of(url)
    with SITE_LOCK:
        if not WAITING.get(origin):
            NEEDS_USER.pop(origin, None)


def needs_user(url, detail=''):
    with SITE_LOCK:
        NEEDS_USER[origin_of(url)] = url
    return Blocked(f'{detail or "Human check"} - open the site once with "Open site", pass the check, then resume')


def site_verified(url):
    """The person used the on-screen browser on this site: continue in that session."""
    remember_browser_site(url)
    ASK_GAVE_UP.discard(origin_of(url))
    with SITE_LOCK:
        VERIFIED[origin_of(url)] = VERIFIED.get(origin_of(url), 0) + 1
        NEEDS_USER.pop(origin_of(url), None)
        WARMED[origin_of(url)] = time.monotonic()
    HOST_LIMITER.clear()


def forget_sites():
    with SITE_LOCK:
        origins = sorted(set(BROWSER_SITES) | set(WARMED))
        BROWSER_SITES.clear()
        NEEDS_USER.clear()
        WARMED.clear()
        _save_sites()
    SHARED_COOKIES.clear()
    host.clear_site_data(origins)


def warm_up(url, rendered=False):
    """Arrive like a visitor does: the homepage first (which sets cookies), then the page asked for."""
    if not CFG.get('warm_up') or getattr(THREAD_LOCAL, 'warming', False):
        return
    p = urlparse(url)
    origin = origin_of(url)
    with SITE_LOCK:
        lock = _WARM_LOCKS.setdefault(origin, threading.Lock())
    with tasks.holding(lock):  # parallel workers wait here until the first visit has its cookies
        if time.monotonic() - WARMED.get(origin, -WARM_TTL) < WARM_TTL:
            return
        WARMED[origin] = time.monotonic()
        if p.path in ('', '/') and not p.query:
            return
        THREAD_LOCAL.warming = True
        try:
            if rendered:
                POOL.render(origin + '/')
            else:
                fetch_http(origin + '/', timeout=20, max_bytes=5_000_000)
            tasks.pause(random.uniform(0.3, 0.8))
        except tasks.Cancelled:
            WARMED.pop(origin, None)
            raise
        except KillSwitchTripped:
            raise
        except Exception as e:
            log(f'Homepage visit failed for {origin}: {str(e)[:80]}')
        finally:
            THREAD_LOCAL.warming = False


def _session_get(url, referer, timeout, max_bytes):
    """Downloads with fetch() inside a browser page of the same site: real browser, real cookies,
    and many requests in parallel. None means "not possible here, use the normal way"."""
    host_name = urlparse(url).netloc
    throttle(host_name)
    try:
        r = POOL.session_fetch(url, referer or '', timeout, min(max_bytes, 12_000_000))
        tasks.check()
    except KillSwitchTripped:
        raise
    except Exception as e:
        log(f'Browser session unavailable for {host_name}: {str(e)[:80]}')
        return None
    if r.get('challenge'):
        record_host_outcome(host_name, ok=False, status_code=403)
        raise needs_user(url, f'{host_name} asks for a human check')
    if r.get('error'):
        return None
    final_url = r.get('url') or url
    if not public(final_url):
        raise ValueError('redirected to a disallowed address')
    headers = CaseInsensitiveDict(r.get('headers') or {})
    headers.pop('content-encoding', None)
    status, body = int(r.get('status') or 0), r.get('body') or b''
    res = HttpResult(final_url, status, headers, body, requests.utils.get_encoding_from_headers(headers))
    if is_challenge_response(status, headers, body[:65536].decode('utf-8', 'replace')):
        record_host_outcome(host_name, ok=False, status_code=status)
        raise needs_user(url, f'{host_name} asks for a human check')
    record_host_outcome(host_name, ok=status < 400, status_code=status)
    GOVERNOR.record_http_status(status)
    if status < 400:
        clear_needs_user(url)
        with PERF_LOCK:
            PERF['http_count'] += 1
    return res


def fetch_http(url, respect_robots=True, method='get', timeout=30, extra_headers=None, max_bytes=MAX_FILE_BYTES, referer=None):
    _t0 = time.time()
    errors = 0
    visited = {url}
    headers = dict(BASE_HEADERS)
    headers['User-Agent'] = effective_ua()
    if referer:
        clean_ref = re.sub(r'[\r\n]+', '', str(referer)).strip()
        rp = urlparse(clean_ref)
        if rp.scheme in ('http', 'https') and rp.netloc:
            headers['Referer'] = clean_ref
    if extra_headers:
        for ek, ev in extra_headers.items():
            headers[ek] = re.sub(r'[\r\n]+', '', str(ev))
    extra_key = tuple(sorted((k.lower(), str(v)) for k, v in (extra_headers or {}).items()))

    first_url, sent_back = url, False
    for _ in range(12):
        tasks.check()
        EGRESS.check_kill_switch(url)
        sess = get_session()
        p = urlparse(url)
        if p.scheme not in ('http', 'https') or not public(url):
            raise ValueError('address not allowed')
        if respect_robots:
            if url != first_url and not robots_allows(url):
                # The address asked for was allowed: a busy visitor is usually being sent to a check page.
                # Slow down, wait a moment and ask for the original page again.
                record_host_outcome(urlparse(first_url).netloc, ok=False, status_code=429)
                if sent_back:
                    raise Blocked(redirect_refused(url))
                log(f'{first_url} was redirected to {url} - slowing down and trying again')
                tasks.pause(random.uniform(3.0, 6.0))
                sent_back, url, visited = True, first_url, {first_url}
                continue
            check_robots(url)
        may_session = method.lower() == 'get' and not extra_headers and not url.endswith('/robots.txt') and browser_allowed()
        if may_session and origin_of(url) in BROWSER_SITES:
            res = _session_get(url, referer, timeout, max_bytes)
            if res is not None:
                return res
            may_session = False
        req_headers = headers
        cached_entry = None
        cache_key = (url, headers.get('User-Agent', ''), extra_key)
        if method.lower() == 'get':
            with COND_CACHE_LOCK:
                cached_entry = COND_CACHE.get(cache_key)
                if cached_entry is not None:
                    COND_CACHE.move_to_end(cache_key)
            if cached_entry:
                req_headers = dict(headers)
                if cached_entry.get('etag'):
                    req_headers['If-None-Match'] = cached_entry['etag']
                if cached_entry.get('last_mod'):
                    req_headers['If-Modified-Since'] = cached_entry['last_mod']
        if host.shared_cookies and getattr(THREAD_LOCAL, 'engine', '') != 'okhttp':
            jar_header = host.cookie_header(url)
            if jar_header:
                req_headers = dict(req_headers, Cookie=jar_header)
        throttle(p.netloc)
        try:
            r = sess.request(
                method,
                url,
                headers=req_headers,
                timeout=timeout,
                allow_redirects=False,
                stream=(method.lower() == 'get'),
            )
        except _HTTP_EXCEPTIONS as e:
            if isinstance(e, _PROXY_ERRS):
                if getattr(THREAD_LOCAL, 'spread', False):
                    THREAD_LOCAL.lane += 1  # one dead proxy out of several: this thread moves on
                else:
                    EGRESS.report_egress_failure()
            errors += 1
            record_host_outcome(p.netloc, ok=False, status_code=0)
            if errors > (2 if getattr(THREAD_LOCAL, 'burst', False) else 3):
                raise
            tasks.pause(min(2 ** errors, 2.0) if getattr(THREAD_LOCAL, 'burst', False) else 2 ** errors)
            continue

        try:
            # curl_cffi path: reject after connect if the peer was private (body is never used).
            peer_ip = getattr(r, 'primary_ip', '')
            if (isinstance(peer_ip, str) and peer_ip and not getattr(sess, 'proxies', None)
                    and not requests.utils.get_environ_proxies(url) and not _is_public_ip(peer_ip)):
                raise ValueError('address not allowed (resolved to a private address)')
            _is_redir = getattr(r, 'is_redirect', None)
            if _is_redir is None:
                _is_redir = r.status_code in (301, 302, 303, 307, 308)
            if _is_redir and r.headers.get('location'):
                nxt = urljoin(url, r.headers['location'])
                np = urlparse(nxt)
                if np.scheme not in ('http', 'https'):
                    raise ValueError(f'disallowed redirect scheme: {np.scheme}')
                if nxt in visited:
                    raise ValueError('redirect loop detected')
                visited.add(nxt)
                if not same_origin(url, nxt):
                    for sensitive_h in list(headers.keys()):
                        if sensitive_h.lower() in ('authorization', 'cookie', 'proxy-authorization'):
                            headers.pop(sensitive_h, None)
                    if p.scheme == 'https' and np.scheme == 'http':
                        headers.pop('Referer', None)
                url = nxt
                continue

            cl = r.headers.get('content-length', '')
            if cl.isdigit() and int(cl) > max_bytes:
                raise FileTooLarge(f'file over {max_bytes // 1_000_000} MB')

            if method.lower() == 'get':
                buf_ba = bytearray()
                _iter_kw = {} if getattr(THREAD_LOCAL, 'use_h2', False) else {'chunk_size': 65536}
                for chunk in r.iter_content(**_iter_kw):
                    tasks.check()
                    if not chunk:
                        continue
                    if len(buf_ba) + len(chunk) > max_bytes:
                        raise FileTooLarge(f'file over {max_bytes // 1_000_000} MB')
                    buf_ba.extend(chunk)
                body = bytes(buf_ba)
            else:
                body = b''

            clean_hdrs = CaseInsensitiveDict(r.headers)
            if method.lower() == 'get':
                clean_hdrs.pop('content-encoding', None)
            res = HttpResult(r.url, r.status_code, clean_hdrs, body, r.encoding)
            if host.shared_cookies:
                for c in getattr(r, 'cookies', None) or ():
                    if getattr(c, 'name', None):
                        host.set_cookie(url, f'{c.name}={c.value}; path={c.path or "/"}'
                                        + (f'; domain={c.domain}' if c.domain_specified else ''))
        finally:
            r.close()

        _chal_sample = res.content[:65536].decode(res._encoding, 'replace') if method.lower() == 'get' else ''
        challenged = is_challenge_response(res.status_code, res.headers, _chal_sample)
        if may_session and (challenged or res.status_code in (403, 406)):
            remember_browser_site(url)
            again = _session_get(url, referer, timeout, max_bytes)
            if again is not None:
                return again
        if challenged:
            srv_h = res.headers.get('server') or 'unknown'
            cf_h = res.headers.get('cf-mitigated') or ''
            detail = f'HTTP {res.status_code} bot challenge on {p.netloc} (server={srv_h}' + (f', cf-mitigated={cf_h})' if cf_h else ')')
            raise Blocked(detail)

        GOVERNOR.record_http_status(res.status_code)
        PROM.inc('webdata_http_requests_total', labels={'code': str(res.status_code)})
        EGRESS.pool_tracker.record(
            f'{EGRESS.provider}:{EGRESS.server_id or EGRESS.country or "default"}' if EGRESS.enabled else 'direct',
            latency_ms=(time.time() - _t0) * 1000.0, status_code=res.status_code, domain=p.netloc,
        )
        if res.status_code == 429 or res.status_code >= 500:
            errors += 1
            record_host_outcome(p.netloc, ok=False, status_code=res.status_code)
            burst = getattr(THREAD_LOCAL, 'burst', False)
            if errors > (2 if burst else 3):
                return res
            wait_s = _parse_retry_after(res.headers.get('retry-after', ''), min(2 ** errors, 2.0) if burst else 2 ** errors)
            tasks.pause(min(wait_s, 4.0 if burst else 30.0))
            continue

        if res.status_code == 304 and cached_entry is not None:
            record_host_outcome(p.netloc, ok=True)
            EGRESS.report_egress_success()
            with PERF_LOCK:
                PERF['http_count'] += 1
                PERF['cond_hits'] = PERF.get('cond_hits', 0) + 1
                PERF['http_ms'] += (time.time() - _t0) * 1000.0
            merged_hdrs = CaseInsensitiveDict(cached_entry.get('headers') or {})
            for hk, hv in res.headers.items():
                if hk.lower() != 'content-length':
                    merged_hdrs[hk] = hv
            new_etag = res.headers.get('etag') or cached_entry.get('etag', '')
            new_lm = res.headers.get('last-modified') or cached_entry.get('last_mod', '')
            _cond_cache_put(cache_key, {
                'etag': new_etag,
                'last_mod': new_lm,
                'headers': dict(merged_hdrs),
                'content': cached_entry['content'],
                'encoding': cached_entry.get('encoding') or res._encoding,
            })
            return HttpResult(res.url, 200, merged_hdrs, cached_entry['content'], cached_entry.get('encoding') or res._encoding)

        if res.status_code == 200:
            record_host_outcome(p.netloc, ok=True)
            EGRESS.report_egress_success()
            cc_hdr = (res.headers.get('cache-control') or '').lower()
            vary_hdr = (res.headers.get('vary') or '').strip()
            if (
                method.lower() == 'get'
                and len(res.content) <= COND_CACHE_MAX_BYTES
                and 'no-store' not in cc_hdr
                and vary_hdr != '*'
            ):
                etag = res.headers.get('etag') or ''
                last_mod = res.headers.get('last-modified') or ''
                if etag or last_mod:
                    _cond_cache_put(cache_key, {
                        'etag': etag,
                        'last_mod': last_mod,
                        'headers': dict(res.headers),
                        'content': res.content,
                        'encoding': res._encoding,
                    })
        with PERF_LOCK:
            PERF['http_count'] += 1
            PERF['http_ms'] += (time.time() - _t0) * 1000.0
        return res

    raise ValueError('too many redirects')


# ---------- browser pool (Android System WebView = Chromium; desktop Chromium in tests) ----------
class BrowserPool:
    """Manages offscreen rendering and in-page session fetches without artificial caps."""

    def __init__(self):
        self._lock = threading.Lock()
        self._gate = threading.Condition()
        self.active = 0
        self.fetching = 0
        self.rendered = 0
        self.ready = False
        self._proxy_gen = None

    def _wanted_dims(self):
        ov = getattr(THREAD_LOCAL, 'browser_override', None)
        if ov:
            return max(1, int(ov[0])), max(1, int(ov[1]))
        return max(1, int(CFG['browsers'])), max(1, int(CFG['tabs']))

    def limit(self):
        browsers, tabs = self._wanted_dims()
        top = max(1, browsers * tabs)
        _, emergency = GOVERNOR._state_atomic()
        return max(1, min(top, 4)) if emergency else top

    def fetch_limit(self):
        browsers, tabs = self._wanted_dims()
        top = max(int(CFG.get('workers') or 16), browsers * tabs, 24)
        _, emergency = GOVERNOR._state_atomic()
        return max(2, min(top, 8)) if emergency else min(top, 2048)

    def _enter(self, field, limit):
        """Waits for a free slot. Waiting here, and not inside the browser, lets Stop end the wait at once."""
        with self._gate:
            while getattr(self, field) >= limit():
                tasks.check()
                if SHUTDOWN_EVENT.is_set():
                    raise RuntimeError('shutting down')
                self._gate.wait(0.1)
            tasks.check()
            setattr(self, field, getattr(self, field) + 1)

    def _leave(self, field):
        with self._gate:
            setattr(self, field, getattr(self, field) - 1)
            self._gate.notify_all()

    def ensure(self):
        with self._lock:
            if self.ready:
                return
            t0 = time.time()
            setup_set(playwright='warming', pct=40, step='Starting the built-in Chromium engine...', started_at=t0, ready_at=0.0)
            try:
                info = host.browser_info()
            except Exception as e:
                setup_set(playwright='error', pct=0, step='Browser engine failed to start', error=str(e)[:200])
                raise
            self.ready = True
            setup_set(playwright='ready', pct=100, step='Chromium engine ready', detail=info, error='', ready_at=time.time())

    def warm_async(self):
        if self.ready:
            return False
        threading.Thread(target=self.ensure, daemon=True).start()
        return True

    def _sync_proxy(self):
        cfg, gen = EGRESS.get_browser_proxy()
        with self._lock:
            if gen != self._proxy_gen:
                host.set_browser_proxy(cfg)
                self._proxy_gen = gen
        return cfg

    def _render(self, url, capture_json=False, screenshot=False, pdf=False):
        self.ensure()
        EGRESS.check_kill_switch(url)
        if not public(url):
            raise ValueError('address not allowed')
        throttle(urlparse(url).netloc)
        self._enter('active', self.limit)
        browsers, tabs = self._wanted_dims()
        t0 = time.time()
        try:
            cfg = self._sync_proxy()
            res = host.render(url, {
                'browsers': browsers, 'tabs': tabs, 'proxy': cfg,
                'proxies': EGRESS.spread_browser_proxies() if CFG.get('spread_proxies') else [],
                'blockImages': not (screenshot or pdf) and bool(CFG.get('block_images', True)),
                'captureJson': bool(capture_json), 'screenshot': bool(screenshot), 'pdf': bool(pdf),
                'timeoutMs': self.page_timeout_ms(), 'challengeMs': int(CFG.get('challenge_wait') or 0) * 1000,
                'tag': tasks.tag(), 'scroll': int(CFG.get('scroll_steps') or 0),
                'userAgent': effective_ua(),
                'trackers': list(TRACKER_DOMAINS),
            })
        finally:
            self._leave('active')
        tasks.check()
        if res.get('error'):
            raise RuntimeError(res['error'])
        final_url, status, content = res.get('url') or url, int(res.get('status') or 200), res.get('html') or ''
        if not public(final_url):
            raise ValueError('redirected to a disallowed address')
        if is_challenge_response(status, {}, content):
            raise Blocked(f'Browser HTTP {status} bot challenge on {urlparse(final_url).netloc}')
        if status >= 400:
            raise RuntimeError(f'HTTP {status}')
        if not same_site(final_url, url):
            raise ValueError('redirected off site')
        self.rendered += 1
        clear_needs_user(url)
        with PERF_LOCK:
            PERF['render_count'] += 1
            PERF['render_ms'] += (time.time() - t0) * 1000.0
            PERF['blocked_assets'] += int(res.get('blocked') or 0)
        PROM.inc('webdata_browser_renders_total')
        res.update(url=final_url, status=status, html=content)
        return res

    def session_fetch(self, url, referer, timeout, max_bytes):
        self.ensure()
        EGRESS.check_kill_switch(url)
        self._sync_proxy()
        self._enter('fetching', self.fetch_limit)
        try:
            res = host.session_fetch(url, {
                'referer': referer, 'timeoutMs': int(min(timeout, CFG.get('browser_timeout') or 30) * 1000),
                'challengeMs': int(CFG.get('challenge_wait') or 0) * 1000, 'tag': tasks.tag(),
                'maxBytes': int(max_bytes), 'userAgent': effective_ua(), 'trackers': list(TRACKER_DOMAINS),
            })
            if not res.get('error'):
                self.rendered += 1
            return res
        finally:
            self._leave('fetching')

    def page_timeout_ms(self):
        return max(int(CFG.get('browser_timeout') or 30), int(CFG.get('challenge_wait') or 0) + 5) * 1000

    def render(self, url):
        r = self._render(url)
        return r['html'], r['url'], r['status']

    def render_rich(self, url, capture_json=False, screenshot=False, pdf=False):
        return self._render(url, capture_json=capture_json, screenshot=screenshot, pdf=pdf)

    def shutdown(self):
        host.close_browser()


POOL = BrowserPool()


GRABBING = [lambda: False]  # set by the grab module


def tasks_running():
    return (BULK.get('state') == 'running' or SCAN.get('state') == 'running' or GRABBING[0]()
            or any(t.is_alive() and t is not threading.current_thread() for t in list(THREADS.values())))


def release_browsers():
    """Closes every browser page once nothing needs them any more."""
    if tasks_running() or POOL.active or POOL.fetching:
        return
    try:
        host.close_browser()
    except Exception as e:
        log(f'Could not close the browser: {str(e)[:80]}')


def abort_task(name):
    """Stops the page loads a task still has open."""
    try:
        host.abort_browser(name)
    except Exception as e:
        log(f'Could not stop the browser pages: {str(e)[:80]}')



# ---------- smart unified fetcher (HTTP + automatic Browser fallback) ----------
_SPA_ROOT_RE = re.compile(r'<div[^>]+id=["\'](?:__next|__nuxt|root|app)["\'][^>]*>\s*</div>', re.I)
_THIN_STRIP_BLK_RE = re.compile(r'<(script|style|noscript|svg)\b[^>]*>.*?</\1>', re.I | re.S)
_THIN_TAG_RE = re.compile(r'<[^>]+>')


def parse_html(raw):
    """High-speed HTML parser returning BeautifulSoup."""
    return BeautifulSoup(raw, BS4_PARSER)


def is_thin_html(raw_bytes):
    try:
        head_txt = (raw_bytes[:65536].decode('utf-8', 'ignore') if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)[:65536])
        if _SPA_ROOT_RE.search(head_txt):
            return True
        low = head_txt.lower()
        if '<script' not in low:
            return False
        b_idx = low.find('<body')
        if b_idx >= 0:
            body_slice = _THIN_STRIP_BLK_RE.sub(' ', head_txt[b_idx:b_idx + 32768])
            vis_len = len(_THIN_TAG_RE.sub(' ', body_slice).strip())
            if vis_len >= 600:
                return False
        if HAS_LEXBOR and _LexborHTMLParser is not None:
            tree = _LexborHTMLParser(raw_bytes if isinstance(raw_bytes, str) else raw_bytes.decode('utf-8', 'ignore'))
            if not tree.css_first('script') or not tree.body:
                return False
            tree.strip_tags(['script', 'style', 'noscript', 'svg'])
            return len((tree.body.text(separator=' ', strip=True) if tree.body else '')) < 300
        s = parse_html(raw_bytes)
        has_script = bool(s.find('script'))
        if not has_script or not s.body:
            return False
        for tag in s.body.find_all(['script', 'style', 'noscript', 'svg']):
            tag.decompose()
        body_text = s.body.get_text(' ', strip=True)
        return len(body_text) < 300
    except Exception:
        return False


def fetch_wayback_html(url):
    """Fetches the latest raw archived snapshot from Internet Archive Wayback Machine."""
    api_url = 'https://archive.org/wayback/available?url=' + requests.utils.quote(url, safe='')
    r = fetch_http(api_url, respect_robots=False, timeout=20, max_bytes=1_000_000)
    if r.status_code != 200:
        raise RuntimeError(f'Wayback API HTTP {r.status_code}')
    data = r.json()
    snap = (data.get('archived_snapshots') or {}).get('closest') or {}
    if not snap.get('available') or not snap.get('url'):
        raise RuntimeError('No Wayback Machine snapshot available for this URL')
    ts = snap.get('timestamp', '')
    raw_snap_url = f'https://web.archive.org/web/{ts}id_/{url}' if ts else snap['url']
    res = fetch_http(raw_snap_url, respect_robots=False, timeout=30)
    if res.status_code != 200:
        raise RuntimeError(f'Wayback snapshot HTTP {res.status_code}')
    return res.content, url, False, 200, res.headers.get('content-type', 'text/html; charset=utf-8')


ASK_GAVE_UP = set()  # sites where nobody answered; not waited for again during this run
ASK_SECONDS = 600


def wait_for_person(url, seen):
    """A check only a person can pass: hold this page until they passed it under "Open site".

    seen is VERIFIED[origin] from before the page was tried, so a check passed meanwhile counts."""
    origin = origin_of(url)
    if tasks.stop_event() is None or origin in ASK_GAVE_UP:
        return False
    with SITE_LOCK:
        first = not WAITING.get(origin)
        WAITING[origin] = WAITING.get(origin, 0) + 1
        NEEDS_USER[origin] = url
    if first:
        log(f'{origin} asks for a human check - waiting for you. Tap "Open site" and pass it.')
        emit_webhook('verify', 'A site asks for a human check', origin)
    try:
        deadline = time.monotonic() + ASK_SECONDS
        while time.monotonic() < deadline and origin not in ASK_GAVE_UP:
            if VERIFIED.get(origin, 0) != seen:
                return True
            tasks.pause(0.5)
        ASK_GAVE_UP.add(origin)
        return False
    finally:
        with SITE_LOCK:
            WAITING[origin] -= 1


def smart_fetch_html(url, render='auto', respect_robots=True):
    """Homepage first, then the page: plain HTTP, the site's browser session, a full render, or fast_grab burst HTTP."""
    previous = getattr(THREAD_LOCAL, 'no_browser', False)
    prev_warm = getattr(THREAD_LOCAL, 'warming', False)
    prev_burst = getattr(THREAD_LOCAL, 'burst', False)
    is_fast_grab = render == 'fast_grab'
    THREAD_LOCAL.no_browser = render in ('off', 'fast_grab')
    if is_fast_grab:
        THREAD_LOCAL.warming = True
        THREAD_LOCAL.burst = True
    try:
        if render != 'wayback':
            if respect_robots:
                check_robots(url)
            if render not in ('always', 'fast_grab'):  # Browser arrives on homepage; fast_grab skips it
                warm_up(url, rendered=render == 'full')
        for attempt in (1, 2):
            seen = VERIFIED.get(origin_of(url), 0)
            try:
                return _smart_fetch(url, 'off' if is_fast_grab else render, respect_robots)
            except Blocked as e:
                if render not in ('auto', 'always', 'full') or isinstance(e, KillSwitchTripped):
                    raise
                with SITE_LOCK:
                    NEEDS_USER[origin_of(url)] = url
                if attempt == 2 or not CFG.get('challenge_ask') or not wait_for_person(url, seen):
                    raise
    finally:
        THREAD_LOCAL.no_browser = previous
        THREAD_LOCAL.warming = prev_warm
        THREAD_LOCAL.burst = prev_burst


def _rendered(url, respect_robots):
    dom, final_url, status = POOL.render(url)
    if respect_robots and final_url != url and not robots_allows(final_url):
        raise Blocked(redirect_refused(final_url))
    return dom.encode('utf-8', 'replace'), final_url, True, status, 'text/html; charset=utf-8'


NEEDS_RENDER = {}  # origin -> pages in a row that only made sense after their scripts had run


def _browser_fetch(url, respect_robots):
    """The Browser engine: download from inside the site's browser session (same browser, cookies and
    fingerprint as a page load, many at once) and render only the pages whose scripts have to run."""
    origin = origin_of(url)
    if NEEDS_RENDER.get(origin, 0) < 3 and browser_allowed():
        try:
            r = _session_get(url, None, 30, MAX_FILE_BYTES)
        except KillSwitchTripped:
            raise
        except Blocked:
            r = None  # a check that needs a real page load: the full browser below can wait it out
        if r is not None:
            ct = r.headers.get('content-type', '')
            if r.status_code in (404, 410) or (r.status_code == 200 and 'html' not in ct.lower()):
                return r.content, r.url, True, r.status_code, ct
            if r.status_code == 200:
                if not is_thin_html(r.content):
                    if respect_robots and r.url != url and not robots_allows(r.url):
                        raise Blocked(redirect_refused(r.url))
                    NEEDS_RENDER.pop(origin, None)
                    return r.content, r.url, True, r.status_code, ct
                NEEDS_RENDER[origin] = NEEDS_RENDER.get(origin, 0) + 1
    return _rendered(url, respect_robots)


def _smart_fetch(url, render, respect_robots):
    """
    Returns (html_bytes, final_url, used_browser, status_code, content_type).
    """
    if respect_robots:
        check_robots(url)

    if render == 'wayback':
        return fetch_wayback_html(url)

    if render == 'always':
        return _browser_fetch(url, respect_robots)
    if render == 'full':
        return _rendered(url, respect_robots)

    http_err = None
    p_url = urlparse(url)
    same_origin_ref = f'{p_url.scheme}://{p_url.netloc}/' if (p_url.path and p_url.path != '/') else None
    try:
        r = fetch_http(url, respect_robots=respect_robots, referer=same_origin_ref)
        ct = r.headers.get('content-type', '')
        if r.status_code == 200:
            if 'text/html' in ct.lower() and render == 'auto' and is_thin_html(r.content):
                try:
                    return _rendered(r.url, respect_robots)
                except Blocked:
                    raise
                except Exception as e:
                    log(f'Browser render fallback failed, keeping HTTP HTML for {url}: {str(e)[:80]}')
            return r.content, r.url, False, r.status_code, ct

        if render == 'auto' and r.status_code in (403, 406, 429, 503):
            http_err = f'HTTP {r.status_code}'
        else:
            return r.content, r.url, False, r.status_code, ct
    except (FileTooLarge, KillSwitchTripped):
        raise
    except Blocked as e:
        if render == 'off':
            raise
        http_err = str(e)
        if render == 'auto':
            try:
                log(f'Blocked on HTTP ({http_err}) -> trying the browser for {url}')
                return _rendered(url, respect_robots)
            except KillSwitchTripped:
                raise
            except Exception as pw_err:
                if not CFG.get('archive_fallback'):
                    raise Blocked(f'{http_err} (browser failed too)') from pw_err
                log(f'Browser blocked/failed ({str(pw_err)[:80]}) -> trying Wayback snapshot for {url}')
                try:
                    return fetch_wayback_html(url)
                except Exception as wb_err:
                    log(f'Wayback fallback unavailable for {url}: {str(wb_err)[:80]}')
                    raise Blocked(f'{http_err} (browser & Wayback failed)') from pw_err
    except requests.RequestException as e:
        if render == 'off':
            raise
        http_err = str(e)

    log(f'HTTP fetch ({http_err}) -> trying the browser for {url}')
    return _rendered(url, respect_robots)


# ---------- multi-protocol discovery: WP API, Blogger, RSS/Atom, Sitemaps ----------
def api_json(url):
    try:
        r = fetch_http(url, timeout=20, max_bytes=10_000_000)
        if r.status_code == 200 and 'json' in r.headers.get('content-type', '').lower():
            return r.json()
        return None
    except Exception:
        return None


def parse_feed_xml(raw_bytes, base_root):
    """Parses RSS 2.0 and Atom feeds into [(url, meta_dict), ...]."""
    if raw_bytes[:2] == b'\x1f\x8b':
        try:
            raw_bytes = safe_gunzip(raw_bytes, max_bytes=25_000_000)
        except Exception:
            return []
    text = raw_bytes.decode('utf-8-sig', 'replace').strip()
    if not text.startswith('<'):
        return []
    try:
        root_el = safe_xml_parse(text)
    except ET.ParseError:
        return []

    items = []
    root_tag = root_el.tag.rsplit('}', 1)[-1].lower()

    if root_tag == 'rss' or root_tag == 'rdf':
        for item in root_el.iter():
            if item.tag.rsplit('}', 1)[-1].lower() != 'item':
                continue
            title = ''
            link = ''
            pub = ''
            author = ''
            content = ''
            tags = []
            for ch in item:
                t = ch.tag.rsplit('}', 1)[-1].lower()
                val = (ch.text or '').strip()
                if t == 'title' and val:
                    title = html.unescape(val)
                elif t == 'link' and val:
                    link = normalize_url(base_root, val)
                elif t in ('pubdate', 'date') and val:
                    pub = val
                elif t in ('creator', 'author') and val:
                    author = val
                elif t == 'encoded' and val:
                    content = val
                elif t == 'description' and val and not content:
                    content = val
                elif t == 'category' and val:
                    tags.append(val)
            if link:
                items.append((link, {
                    'type': 'post',
                    'title': title,
                    'published': pub,
                    'author': author,
                    'content': content,
                    'tags': tags,
                }))
    elif root_tag == 'feed':
        for entry in root_el.iter():
            if entry.tag.rsplit('}', 1)[-1].lower() != 'entry':
                continue
            title = ''
            link = ''
            pub = ''
            mod = ''
            author = ''
            content = ''
            tags = []
            for ch in entry:
                t = ch.tag.rsplit('}', 1)[-1].lower()
                val = (ch.text or '').strip()
                if t == 'title' and val:
                    title = html.unescape(val)
                elif t == 'link':
                    href = ch.attrib.get('href', '')
                    rel = ch.attrib.get('rel', 'alternate')
                    if href and rel in ('alternate', ''):
                        link = normalize_url(base_root, href)
                elif t == 'published' and val:
                    pub = val
                elif t == 'updated' and val:
                    mod = val
                elif t == 'author':
                    for sub in ch:
                        if sub.tag.rsplit('}', 1)[-1].lower() == 'name' and sub.text:
                            author = sub.text.strip()
                elif t == 'content' and val:
                    content = val
                elif t == 'summary' and val and not content:
                    content = val
                elif t == 'category':
                    term = ch.attrib.get('term') or val
                    if term:
                        tags.append(term)
            if link:
                items.append((link, {
                    'type': 'post',
                    'title': title,
                    'published': pub or mod,
                    'modified': mod,
                    'author': author,
                    'content': content,
                    'tags': tags,
                }))
    return items


def discover_feeds_from_html(html_bytes, base_url):
    feeds = []
    try:
        s = BeautifulSoup(html_bytes, BS4_PARSER)
        for lnk in s.find_all('link', href=True):
            t = (lnk.get('type') or '').lower()
            rel = ' '.join(lnk.get('rel') or []).lower()
            if 'alternate' in rel and ('rss' in t or 'atom' in t or 'xml' in t):
                u = normalize_url(base_url, lnk['href'])
                if u and u not in feeds:
                    feeds.append(u)
    except Exception:
        pass
    return feeds


def fetch_rss_seeds(root, feed_urls, stop, max_items=None):
    candidates = list(dict.fromkeys(
        list(feed_urls or []) + [
            root + '/feed/',
            root + '/rss.xml',
            root + '/atom.xml',
            root + '/index.xml',
            root + '/rss/',
        ]
    ))
    seen_links = set()
    yielded = 0
    for fu in candidates:
        tasks.check()
        try:
            r = fetch_http(fu, timeout=15, max_bytes=10_000_000)
            if r.status_code != 200 or not r.content:
                continue
            entries = parse_feed_xml(r.content, root)
            if not entries:
                continue
            for link, meta in entries:
                if link in seen_links or not same_site(link, root):
                    continue
                seen_links.add(link)
                yield link, meta
                yielded += 1
                if max_items and yielded >= max_items:
                    return
            if yielded > 0:
                return
        except Exception:
            continue


def probe(root, render='auto'):
    try:
        data, final_url, used_browser, status, _ = smart_fetch_html(root + '/', render=render, respect_robots=True)
        if status != 200:
            return {'ok': False, 'route': f'error {status}', 'root': root, 'browser': used_browser, 'feeds': [], 'error': f'HTTP {status}'}
        canonical = root_of(final_url) or root
        feeds = discover_feeds_from_html(data, final_url)
        frameworks = detect_frameworks(data[:131072].decode('utf-8', 'ignore') if isinstance(data, (bytes, bytearray)) else str(data)[:131072])

        wp = api_json(canonical + '/wp-json/wp/v2/posts?per_page=1')
        if isinstance(wp, list):
            return {'ok': True, 'route': 'wordpress', 'root': canonical, 'browser': used_browser, 'feeds': feeds, 'frameworks': frameworks, 'error': ''}

        bl = api_json(canonical + '/feeds/posts/default?alt=json&max-results=1')
        if isinstance(bl, dict) and 'feed' in bl:
            return {'ok': True, 'route': 'blogger', 'root': canonical, 'browser': used_browser, 'feeds': feeds, 'frameworks': frameworks, 'error': ''}

        if feeds:
            return {'ok': True, 'route': 'rss/atom', 'root': canonical, 'browser': used_browser, 'feeds': feeds, 'frameworks': frameworks, 'error': ''}

        return {'ok': True, 'route': 'sitemap/crawl', 'root': canonical, 'browser': used_browser, 'feeds': [], 'frameworks': frameworks, 'error': ''}
    except Blocked as e:
        return {'ok': False, 'route': 'blocked (bot check)', 'root': root, 'browser': False, 'feeds': [], 'error': str(e)}
    except PermissionError:
        return {'ok': False, 'route': 'disallowed by robots.txt', 'root': root, 'browser': False, 'feeds': [], 'error': 'robots.txt disallows crawling'}
    except Exception as e:
        return {'ok': False, 'route': 'error', 'root': root, 'browser': False, 'feeds': [], 'error': str(e)[:120]}


def _api_pages(address, last, width=4):
    """Numbered API pages in order. After a full first page the rest are fetched a few at a time."""
    first = api_json(address(1))
    yield first
    if not isinstance(first, list) or len(first) < 100:
        return
    with tasks.TaskPool(max_workers=width) as pool:
        for start in range(2, last + 1, width):
            for future in [pool.submit(api_json, address(n)) for n in range(start, min(last + 1, start + width))]:
                while not future.done():
                    tasks.check()
                    wait([future], timeout=0.25)
                yield future.result()


def api_seeds(root, route, stop, max_items=None, feeds=None):
    yielded = 0
    if route == 'wordpress':
        for kind in ('posts', 'pages'):
            address = lambda n, kind=kind: f'{root}/wp-json/wp/v2/{kind}?per_page=100&page={n}'
            for data in _api_pages(address, 200):
                if stop.is_set() or not isinstance(data, list) or not data:
                    break
                for x in data:
                    link = normalize_url(root, x.get('link', ''))
                    if not link:
                        continue
                    yield link, {
                        'title': html.unescape((x.get('title') or {}).get('rendered', '')),
                        'published': x.get('date_gmt', ''),
                        'modified': x.get('modified_gmt', ''),
                        'content': (x.get('content') or {}).get('rendered', ''),
                        'type': 'post' if kind == 'posts' else 'page',
                    }
                    yielded += 1
                    if max_items and yielded >= max_items:
                        return
                if len(data) < 100:
                    break

    elif route == 'blogger':
        idx = 1
        while not stop.is_set() and idx <= 30_000:
            tasks.check()
            data = api_json(f'{root}/feeds/posts/default?alt=json&max-results=150&start-index={idx}')
            entries = (data or {}).get('feed', {}).get('entry', [])
            if not entries:
                break
            for x in entries:
                raw_link = next((l.get('href') for l in x.get('link', []) if l.get('rel') == 'alternate'), None)
                link = normalize_url(root, raw_link or '')
                if not link:
                    continue
                yield link, {
                    'type': 'post',
                    'title': (x.get('title') or {}).get('$t', ''),
                    'published': (x.get('published') or {}).get('$t', ''),
                    'modified': (x.get('updated') or {}).get('$t', ''),
                    'content': (x.get('content') or x.get('summary') or {}).get('$t', ''),
                    'tags': [c.get('term', '') for c in x.get('category', []) if c.get('term')],
                }
                yielded += 1
                if max_items and yielded >= max_items:
                    return
            idx += len(entries)

    elif route == 'rss/atom' or feeds:
        for link, meta in fetch_rss_seeds(root, feeds, stop, max_items=max_items):
            yield link, meta


def parse_sitemap_locs(raw_bytes):
    if not raw_bytes:
        return False, []
    if isinstance(raw_bytes, str):
        raw_bytes = raw_bytes.encode('utf-8')
    if raw_bytes[:2] == b'\x1f\x8b':
        try:
            raw_bytes = safe_gunzip(raw_bytes, max_bytes=50_000_000)
        except Exception:
            return False, []
    if re.search(rb'<!\s*(?:DOCTYPE|ENTITY)\b', raw_bytes, re.I):
        return False, []
    is_index = False
    locs = []
    seen_locs = set()
    try:
        first = True
        for event, el in ET.iterparse(io.BytesIO(raw_bytes), events=('start', 'end')):
            tag = el.tag.rsplit('}', 1)[-1].lower()
            if event == 'start' and first:
                is_index = (tag == 'sitemapindex')
                first = False
            elif event == 'end' and tag == 'loc':
                if el.text:
                    u = el.text.strip()
                    if u and u not in seen_locs:
                        seen_locs.add(u)
                        locs.append(u)
                el.clear()
    except ET.ParseError:
        text = raw_bytes.decode('utf-8-sig', 'replace')
        is_index = '<sitemapindex' in text[:8192].lower()
        for m in re.finditer(r'<(?:\w+:)?loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</(?:\w+:)?loc>', text, re.I | re.S):
            u = html.unescape(m.group(1).strip())
            if u and u not in seen_locs:
                seen_locs.add(u)
                locs.append(u)
    return is_index, locs


def sitemap(root, stop):
    defaults = [
        root + '/sitemap.xml',
        root + '/sitemap_index.xml',
        root + '/wp-sitemap.xml',
        root + '/sitemap-index.xml',
    ]
    robot_maps = list(rules(root).site_maps() or [])
    todo = deque(dict.fromkeys(u for u in (robot_maps + defaults) if same_site(root, u)))
    seen = set()
    out = {}

    def _fetch_one_map(u):
        if not same_site(root, u):
            return False, []
        try:
            r = fetch_http(u, timeout=20, max_bytes=20_000_000)
            if r.status_code != 200 or not r.content:
                return False, []
            return parse_sitemap_locs(r.content)
        except Exception:
            return False, []

    with tasks.TaskPool(max_workers=8) as pool:
        in_flight = {}
        while (todo or in_flight) and not stop.is_set():
            tasks.check()
            while todo and len(in_flight) < 8 and len(seen) < 500:
                u = todo.popleft()
                if u not in seen:
                    seen.add(u)
                    in_flight[pool.submit(_fetch_one_map, u)] = u
            if not in_flight:
                break
            done_futs, _ = wait(in_flight.keys(), timeout=0.25, return_when=FIRST_COMPLETED)
            for fut in done_futs:
                in_flight.pop(fut, None)
                if stop.is_set():
                    break
                try:
                    is_index, locs = fut.result()
                except Exception:
                    continue
                if is_index:
                    for loc in locs:
                        norm = normalize_url(root, loc)
                        if norm and norm not in seen and same_site(root, norm):
                            todo.append(norm)
                else:
                    for loc in locs:
                        norm = normalize_url(root, loc)
                        if norm and same_site(root, norm):
                            out[norm] = True
    return list(out.keys())


# ---------- content cleaning, Markdown extraction, story detection ----------
TYPES = {
    'images': 'jpg jpeg png gif webp svg avif ico bmp tiff',
    'documents': 'pdf doc docx ppt pptx xls xlsx txt csv rtf odt md',
    'ebooks': 'epub mobi azw3 cbz cbr',
    'audio': 'mp3 m4a ogg wav flac aac',
    'video': 'mp4 webm mkv mov m4v avi',
    'archives': 'zip rar 7z gz tar bz2 xz',
    'scripts': 'js mjs cjs',
    'styles': 'css',
    'data': 'json xml yaml yml sql ndjson',
    'fonts': 'woff woff2 ttf otf eot',
}


EXT_TO_CAT = {ext: k for k, v in TYPES.items() for ext in v.split()}
PAGE_EXTS = frozenset(('', 'html', 'htm', 'php', 'asp', 'aspx', 'jsp', 'cfm'))


def category(u):
    ext = os.path.splitext(urlparse(u).path)[1].lower().lstrip('.')
    hit = EXT_TO_CAT.get(ext)
    if hit:
        return hit
    return 'pages' if ext in PAGE_EXTS else None


RE_MULTI_NL = re.compile(r'\n{3,}')
RE_WS = re.compile(r'\s+')
RE_SUBTITLE = re.compile(r'subtitle|sub-title', re.I)


def clean_text(raw_html):
    s = BeautifulSoup(raw_html, BS4_PARSER)
    for x in s(['script', 'style', 'noscript']):
        x.decompose()
    for b in s.find_all('br'):
        b.replace_with(NL)
    for t in s.find_all(['p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'h5', 'blockquote', 'tr', 'pre']):
        t.append(NL + NL)
    lines = NL.join(' '.join(x.split()) for x in s.get_text().splitlines())
    return RE_MULTI_NL.sub(NL + NL, lines).strip()


def _table_to_gfm(tbl):
    rows = []
    for tr in tbl.find_all('tr'):
        cells = [' '.join(c.get_text(' ', strip=True).split()).replace('|', '\\|') for c in tr.find_all(['th', 'td'])]
        if cells:
            rows.append(cells)
    if not rows:
        return ''
    cols = max(len(r) for r in rows)
    norm = [r + [''] * (cols - len(r)) for r in rows]
    out = [
        '| ' + ' | '.join(norm[0]) + ' |',
        '| ' + ' | '.join(['---'] * cols) + ' |',
    ]
    for r in norm[1:]:
        out.append('| ' + ' | '.join(r) + ' |')
    return NL.join(out)


def html_to_markdown(raw_html):
    """Rich deterministic HTML -> GFM Markdown converter (headings h1-h6, GFM tables, code lang tags, figures)."""
    s = parse_html(raw_html)
    for x in s(['script', 'style', 'noscript', 'svg', 'iframe']):
        x.decompose()
    root = s.find('article') or s.find('main') or s.body or s
    blocks = []

    def _walk(node):
        if not getattr(node, 'name', None):
            return
        name = node.name.lower()
        if name in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
            txt = ' '.join(node.get_text(' ', strip=True).split())
            if txt:
                blocks.append('#' * int(name[1]) + ' ' + txt)
            return
        if name == 'table':
            gfm = _table_to_gfm(node)
            if gfm:
                blocks.append(gfm)
            return
        if name == 'pre':
            code_el = node.find('code')
            lang = ''
            if code_el and code_el.get('class'):
                for cls in code_el.get('class'):
                    m = re.match(r'(?:language|lang)-([a-z0-9_+-]+)', str(cls), re.I)
                    if m:
                        lang = m.group(1).lower()
                        break
            code_txt = (code_el.get_text() if code_el else node.get_text()).strip()
            if code_txt:
                blocks.append(f'```{lang}\n{code_txt}\n```')
            return
        if name == 'figure':
            img = node.find('img')
            cap = node.find('figcaption')
            alt = (img.get('alt') or '').strip() if img else ''
            src_u = (img.get('src') or '').strip() if img else ''
            cap_t = ' '.join(cap.get_text(' ', strip=True).split()) if cap else ''
            parts = []
            if src_u:
                parts.append(f'![{alt or cap_t}]({src_u})')
            if cap_t:
                parts.append(f'*{cap_t}*')
            if parts:
                blocks.append(NL.join(parts))
            return
        if name == 'blockquote':
            txt = ' '.join(node.get_text(' ', strip=True).split())
            if txt:
                blocks.append('> ' + txt)
            return
        if name == 'li':
            txt = ' '.join(node.get_text(' ', strip=True).split())
            if txt:
                blocks.append('- ' + txt)
            return
        if name == 'p':
            txt = ' '.join(node.get_text(' ', strip=True).split())
            if txt:
                blocks.append(txt)
            return
        for ch in node.children:
            if getattr(ch, 'name', None):
                _walk(ch)

    _walk(root)
    dedup = []
    for b in blocks:
        if not dedup or dedup[-1] != b:
            dedup.append(b)
    return (NL + NL).join(dedup).strip()


def md_to_plain(md):
    """Fast deterministic Markdown -> plain text derivation (avoids double trafilatura call)."""
    t = re.sub(r'```[a-z0-9_+-]*\n?', '', md or '', flags=re.I)
    t = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', t)
    t = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', t)
    t = re.sub(r'(?m)^#{1,6}\s+', '', t)
    t = re.sub(r'(?m)^>\s?', '', t)
    t = re.sub(r'[*_`~]+', '', t)
    return RE_MULTI_NL.sub(NL + NL, t).strip()


def extract_markdown(raw_html):
    try:
        md = trafilatura.extract(raw_html, output_format='markdown', include_comments=False, favor_recall=True)
        if md and md.strip():
            return md.strip()
    except TypeError:
        pass
    except Exception:
        pass
    return html_to_markdown(raw_html)


_SIMHASH_WORD_RE = re.compile(r'[a-z0-9]{2,}')
_SIMHASH_BYTE_LUT = tuple(
    tuple(1 if (byte_val >> bit) & 1 else -1 for bit in range(8))
    for byte_val in range(256)
)


def simhash64(text):
    """High-speed 8-bit LUT 64-bit blake2b 3-word shingle SimHash (~6-10x faster than bit-loop)."""
    words = _SIMHASH_WORD_RE.findall((text or '').lower())
    n = len(words)
    if n < 12:
        return 0
    v = [0] * 64
    lut = _SIMHASH_BYTE_LUT
    b2 = hashlib.blake2b
    for i in range(n - 2):
        d = b2(f'{words[i]} {words[i + 1]} {words[i + 2]}'.encode('utf-8'), digest_size=8).digest()
        # Big-endian bit mapping: byte 7 -> bits 0..7, ..., byte 0 -> bits 56..63
        for idx in range(8):
            off = (7 - idx) * 8
            row = lut[d[idx]]
            v[off] += row[0]; v[off + 1] += row[1]; v[off + 2] += row[2]; v[off + 3] += row[3]
            v[off + 4] += row[4]; v[off + 5] += row[5]; v[off + 6] += row[6]; v[off + 7] += row[7]
    fp = 0
    for b in range(64):
        if v[b] > 0:
            fp |= (1 << b)
    return fp


class SimHashIndex:
    """4x16-bit pigeonhole SimHash near-duplicate index (Hamming distance <= max_dist)."""
    def __init__(self, max_dist=3):
        self.max_dist = int(max_dist)
        self._buckets = [dict() for _ in range(4)]

    @staticmethod
    def _bands(fp):
        return ((fp >> 48) & 0xFFFF, (fp >> 32) & 0xFFFF, (fp >> 16) & 0xFFFF, fp & 0xFFFF)

    def add_if_unique(self, fp):
        if not fp:
            return True
        bands = self._bands(fp)
        candidates = set()
        for i, b in enumerate(bands):
            candidates.update(self._buckets[i].get(b, ()))
        for cand in candidates:
            if (fp ^ cand).bit_count() <= self.max_dist:
                return False
        for i, b in enumerate(bands):
            self._buckets[i].setdefault(b, []).append(fp)
        return True


def content_fingerprint(text):
    norm = RE_WS.sub(' ', (text or '').strip().lower())
    if len(norm) < 120:
        return ''
    sh = simhash64(norm)
    return f'{sh:016x}' if sh else hashlib.sha256(norm.encode('utf-8')).hexdigest()[:16]


# ---------- v7.0 AI / LLM / RAG Pipeline + Parquet / SQLite FTS5 / Zstd ----------
_PII_PATTERNS = [
    (re.compile(r'\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b'), '[REDACTED_EMAIL]'),
    (re.compile(r'(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]\d{3}[\s.-]\d{4}(?!\w)'), '[REDACTED_PHONE]'),
    (re.compile(r'(?<![\w.+-])(?:\+91[\s-]?|0)?[6-9]\d{4}[\s-]?\d{5}(?![\w-]|\.\d)'), '[REDACTED_PHONE]'),
    (re.compile(r'(?<![\w+])\+\d{1,3}(?:[\s.-]?\d){7,12}(?!\d)'), '[REDACTED_PHONE]'),
    (re.compile(r'\bgithub_pat_[A-Za-z0-9_]{22,}\b'), '[REDACTED_API_KEY]'),
    (re.compile(r'\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|hf_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b'), '[REDACTED_API_KEY]'),
    (re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b'), '[REDACTED_JWT]'),
    (re.compile(r'Bearer\s+[A-Za-z0-9._-]{16,}', re.I), 'Bearer [REDACTED_TOKEN]'),
]


def estimate_tokens(text):
    if not text:
        return 0
    return max(1, int(round(len(text.split()) * 1.33)))


def redact_pii(text):
    if not text:
        return text
    out = text
    for pat, repl in _PII_PATTERNS:
        out = pat.sub(repl, out)
    return out


def compute_content_quality(rec):
    """Deterministic 0-100 content quality score (length, lexical richness, structure, metadata)."""
    txt = rec.get('text') or ''
    md = rec.get('markdown') or txt
    words = txt.split()
    wc = len(words)
    if wc == 0:
        return 0
    score = 0
    score += min(35, int(wc / 12))
    uniq_ratio = len(set(w.lower() for w in words[:500])) / max(1, min(wc, 500))
    score += min(25, int(uniq_ratio * 35))
    if rec.get('title'):
        score += 10
    if rec.get('author') or rec.get('published'):
        score += 10
    if re.search(r'(?m)^#{1,4}\s+', md) or '```' in md or '| ---' in md:
        score += 10
    if len(txt) > 0 and (sum(1 for ch in txt if ch.isalnum()) / len(txt)) > 0.65:
        score += 10
    return max(0, min(100, score))


def _split_section(body, max_words, ov_words):
    """Splits on line boundaries; an open code fence is closed and reopened across chunks."""
    lines = []
    for line in body.split(NL):
        words = line.split()
        if len(words) > max_words:
            lines += [' '.join(words[i:i + max_words]) for i in range(0, len(words), max_words)]
        else:
            lines.append(line)
    parts, cur, count, fence = [], [], 0, ''
    for line in lines:
        n = len(line.split())
        if cur and count + n > max_words:
            parts.append(NL.join(cur + (['```'] if fence else [])))
            tail, used = [], 0
            for prev in reversed(cur):
                size = len(prev.split())
                if used + size > ov_words or prev.strip().startswith('```'):
                    break
                tail.insert(0, prev)
                used += size
            if used + n > max_words:
                tail, used = [], 0
            cur, count = ([fence] if fence else []) + tail, used
        cur.append(line)
        count += n
        if line.strip().startswith('```'):
            fence = '' if fence else line.strip()
    if NL.join(cur).strip():
        parts.append(NL.join(cur))
    return parts


def chunk_markdown_for_rag(md_text, url='', title='', max_tokens=512, overlap_tokens=64):
    """Heading-breadcrumb, code-fence-safe RAG chunker returning chunk dicts."""
    lines = (md_text or '').splitlines()
    sections = []
    heading_stack = []
    buf = []
    in_fence = False

    def _flush():
        body = NL.join(buf).strip()
        if body:
            sections.append((' > '.join(heading_stack) or title or 'Document', body))
        buf.clear()

    for line in lines:
        if line.strip().startswith('```'):
            in_fence = not in_fence
            buf.append(line)
            continue
        if not in_fence:
            hm = re.match(r'^(#{1,6})\s+(.+)$', line)
            if hm:
                _flush()
                lvl = len(hm.group(1))
                htxt = hm.group(2).strip()
                heading_stack = heading_stack[:lvl - 1] + [htxt]
                buf.append(line)
                continue
        buf.append(line)
    _flush()

    chunks = []
    cidx = 0
    max_words = max(32, int(max_tokens / 1.33))
    ov_words = max(0, min(max_words // 2, int(overlap_tokens / 1.33)))
    for crumb, body in sections:
        words = body.split()
        if len(words) <= max_words:
            cidx += 1
            chunks.append({
                'chunk_id': f'{hashlib.sha1((url + str(cidx)).encode()).hexdigest()[:12]}-{cidx:04d}',
                'url': url, 'title': title, 'breadcrumb': crumb,
                'tokens': estimate_tokens(body), 'text': body,
            })
        else:
            for part in _split_section(body, max_words, ov_words):
                cidx += 1
                chunks.append({
                    'chunk_id': f'{hashlib.sha1((url + str(cidx)).encode()).hexdigest()[:12]}-{cidx:04d}',
                    'url': url, 'title': title, 'breadcrumb': crumb,
                    'tokens': estimate_tokens(part), 'text': part,
                })
    return chunks


def build_llms_bundles(site, rows):
    """Generates llms.txt (index) and llms-full.txt (complete corpus) per llmstxt.org."""
    idx_lines = [f'# {site}', '', f'> Exported by Web Scrap v{VERSION} ({len(rows)} documents)', '', '## Documents']
    full_parts = [f'# {site}', '']
    for r in rows:
        t = r.get('title') or r.get('url') or 'Untitled'
        u = r.get('url') or ''
        w = r.get('words') or 0
        idx_lines.append(f'- [{t}]({u}) ({w} words)')
        full_parts.append(f'## {t}\nSource: {u}\n\n{r.get("markdown") or r.get("content") or ""}')
    return NL.join(idx_lines) + NL, (NL + NL + '---' + NL + NL).join(full_parts) + NL


def build_parquet_bytes(rows):
    """Builds the unified 15-column Parquet dataset (ZSTD when available)."""
    if not rows:
        return None
    cols = {
        'number': [int(r.get('number') or i + 1) for i, r in enumerate(rows)],
        'url': [str(r.get('url') or '') for r in rows],
        'title': [str(r.get('title') or '') for r in rows],
        'subtitle': [str(r.get('subtitle') or '') for r in rows],
        'author': [str(r.get('author') or '') for r in rows],
        'published': [str(r.get('published') or '') for r in rows],
        'modified': [str(r.get('modified') or '') for r in rows],
        'lang': [str(r.get('lang') or '') for r in rows],
        'words': [int(r.get('words') or 0) for r in rows],
        'tokens': [int(r.get('tokens') or estimate_tokens(r.get('content', ''))) for r in rows],
        'quality': [int(r.get('quality') or 0) for r in rows],
        'reading_min': [int(r.get('reading_min') or 0) for r in rows],
        'content_hash': [str(r.get('content_hash') or '') for r in rows],
        'content': [str(r.get('content') or '') for r in rows],
        'markdown': [str(r.get('markdown') or '') for r in rows],
    }
    ints = ('number', 'words', 'tokens')
    return parquet_lite.write(
        [(k, 'int' if k in ints or (v and isinstance(v[0], int)) else 'str', v) for k, v in cols.items()], len(rows))


def build_sqlite_fts5_bytes(rows):
    """Builds a self-contained SQLite FTS5 BM25 search index (journal_mode=DELETE, VACUUM)."""
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(suffix='.sqlite')
        os.close(fd)
        conn = sqlite3.connect(tmp_path)
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA synchronous=OFF')
        conn.execute('PRAGMA temp_store=MEMORY')
        conn.execute(
            'CREATE TABLE docs (id INTEGER PRIMARY KEY, url TEXT, title TEXT, author TEXT, published TEXT, '
            'words INTEGER, tokens INTEGER, quality INTEGER, content TEXT, markdown TEXT)'
        )
        conn.execute(
            'CREATE VIRTUAL TABLE docs_fts USING fts5(title, content, markdown, content="docs", content_rowid="id")'
        )
        conn.executemany(
            'INSERT INTO docs (id, url, title, author, published, words, tokens, quality, content, markdown) '
            'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            [
                (
                    i, str(r.get('url') or ''), str(r.get('title') or ''), str(r.get('author') or ''),
                    str(r.get('published') or ''), int(r.get('words') or 0),
                    int(r.get('tokens') or estimate_tokens(r.get('content', ''))),
                    int(r.get('quality') or 0), str(r.get('content') or ''), str(r.get('markdown') or ''),
                )
                for i, r in enumerate(rows, 1)
            ],
        )
        conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
        conn.commit()
        conn.execute('VACUUM')
        conn.close()
        with open(tmp_path, 'rb') as f:
            return f.read()
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def maybe_zstd_compress(raw_bytes):
    if HAS_ZSTD and _zstd is not None:
        cctx = getattr(THREAD_LOCAL, 'zstd_c', None)
        if cctx is None:
            cctx = _zstd.ZstdCompressor(level=3)
            THREAD_LOCAL.zstd_c = cctx
        return cctx.compress(raw_bytes), '.zst'
    return raw_bytes, ''


def safe_decompress(raw_bytes, max_bytes=128_000_000, max_ratio=50):
    """Safe decompression for Zstd or Gzip with byte + compression-ratio bomb cap."""
    if not raw_bytes:
        return b''
    cap = min(max_bytes, max(1_048_576, len(raw_bytes) * max_ratio))
    if raw_bytes[:4] == b'\x28\xb5\x2f\xfd' and HAS_ZSTD and _zstd is not None:
        dctx = getattr(THREAD_LOCAL, 'zstd_d', None)
        if dctx is None:
            dctx = _zstd.ZstdDecompressor()
            THREAD_LOCAL.zstd_d = dctx
        with dctx.stream_reader(io.BytesIO(raw_bytes)) as reader:
            out = bytearray()
            while True:
                chunk = reader.read(65536)
                if not chunk:
                    break
                if len(out) + len(chunk) > cap:
                    raise ValueError('Decompressed payload exceeds safety limit')
                out.extend(chunk)
            return bytes(out)
    if raw_bytes[:2] == b'\x1f\x8b':
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
            out = bytearray()
            while True:
                chunk = gz.read(65536)
                if not chunk:
                    break
                if len(out) + len(chunk) > cap:
                    raise ValueError('Decompressed payload exceeds safety limit')
                out.extend(chunk)
            return bytes(out)
    return raw_bytes


def json_ld(s):
    todo = []
    for x in s.find_all('script', type='application/ld+json'):
        try:
            todo.append(json.loads(x.string or ''))
        except ValueError:
            pass
    article_types = {'Article', 'BlogPosting', 'NewsArticle', 'SocialMediaPosting', 'ShortStory', 'Chapter', 'CreativeWork'}
    while todo:
        d = todo.pop(0)
        if isinstance(d, list):
            todo.extend(d)
        elif isinstance(d, dict):
            raw_type = d.get('@type')
            types = [raw_type] if isinstance(raw_type, str) else (raw_type or [])
            if set(types) & article_types:
                return d
            graph = d.get('@graph')
            if isinstance(graph, list):
                todo.extend(graph)
    return {}


def describe(rec, s, raw, meta, url):
    ld = json_ld(s)
    h1 = s.find('h1')
    path = urlparse(url).path
    og = s.find('meta', property='og:title')
    tt = s.find('time', datetime=True)
    title_now = (
        meta.get('title')
        or ld.get('headline')
        or (h1.get_text(' ', strip=True) if h1 else '')
        or (og.get('content') if og else '')
        or rec.get('title', '')
    )
    pub_now = rec.get('published') or ld.get('datePublished') or (tt['datetime'] if tt else '')
    auth_now = rec.get('author') or ''
    tm = None
    if not (title_now and pub_now and auth_now):
        try:
            tm = trafilatura.extract_metadata(raw)
        except Exception:
            tm = None
    rec['title'] = title_now or (tm.title if tm and tm.title else '')
    sub_el = s.find(class_=RE_SUBTITLE)
    nxt = h1.find_next_sibling() if h1 else None
    if not sub_el and nxt is not None and nxt.name == 'h2':
        sub_el = nxt
    rec['subtitle'] = ld.get('alternativeHeadline') or (sub_el.get_text(' ', strip=True)[:300] if sub_el else '') or rec.get('subtitle', '')
    rec['summary'] = meta.get('summary') or ld.get('description') or rec.get('summary') or rec['subtitle']
    rec['published'] = (
        rec.get('published')
        or ld.get('datePublished')
        or (tt['datetime'] if tt else '')
        or (tm.date if tm and tm.date else '')
        or ''
    )
    rec['modified'] = rec.get('modified') or ld.get('dateModified') or ''
    rec['author'] = rec.get('author') or (tm.author if tm and tm.author else '') or ''
    rec['lang'] = (s.html.get('lang') if s.html else '') or ''
    rec['reading_min'] = max(1, round(rec.get('words', 0) / 220)) if rec.get('words', 0) else 0
    listing = (
        path in ('', '/')
        or len(s.find_all('article')) > 1
        or bool(re.search(r'/(category|tag|author|page|search|label)(/|$)', path, re.I))
    )
    if meta.get('type'):
        rec['story'] = meta['type'] == 'post'
    else:
        rec['story'] = not listing and rec['words'] >= 120 and bool(ld or rec['published'])
    rec['kind'] = 'stories' if rec['story'] else 'pages'


def process(url, meta, fast, mode):
    rec = {'url': url, 'status': 'done', 'kind': 'pages'}

    def end(status, why):
        return dict(rec, status=status, why=why), None, [], ''

    try:
        dom = None
        if fast and meta.get('content'):
            data = meta['content'].encode('utf-8', 'replace')
        else:
            data, final_url, used_browser, status_code, ct = smart_fetch_html(
                url, render=mode, respect_robots=True
            )
            if status_code != 200:
                return end('failed' if status_code >= 429 or status_code == 403 else 'skipped', f'HTTP {status_code}')
            if not same_site(final_url, url):
                return end('skipped', 'redirected off site')
            if len(data) > MAX_FILE_BYTES:
                return end('skipped', 'file over 50 MB')
            if 'text/html' not in ct.lower() and not used_browser:
                c = category(final_url) or category(url)
                ext = os.path.splitext(urlparse(final_url).path)[1].lower()
                if c in (None, 'pages'):
                    ext = '.pdf' if 'pdf' in ct.lower() else ext
                    c = 'documents'
                if not ext:
                    return end('skipped', ct or 'non-html')
                return dict(rec, kind='files/' + c, words=0, title=url.rsplit('/', 1)[-1]), data, [], ext
            if used_browser:
                dom = data.decode('utf-8', 'replace')
                rec['rendered'] = True
                rec['_dom'] = dom

        s = BeautifulSoup(dom or data, BS4_PARSER)

        meta_idx = {}
        for m in s.find_all('meta'):
            val = m.get('content')
            if not val:
                continue
            k = m.get('property') or m.get('name')
            if k and k not in meta_idx:
                meta_idx[k] = val

        def tag(*names):
            for n in names:
                v = meta_idx.get(n)
                if v:
                    return v
            return ''

        links = []
        for a in s.find_all('a', href=True):
            norm = normalize_url(url, a['href'])
            if norm:
                links.append(norm)
        for lnk in s.find_all('link', rel=True, href=True):
            rel = ' '.join(lnk.get('rel') or []).lower()
            if 'next' in rel:
                norm = normalize_url(url, lnk['href'])
                if norm:
                    links.append(norm)

        rec['title'] = meta.get('title') or tag('og:title') or (s.title.get_text(strip=True) if s.title else '')
        rec['subtitle'] = tag('og:description', 'description')
        rec['author'] = tag('author')
        rec['published'] = meta.get('published') or tag('article:published_time')
        if not rec['published']:
            m = re.search(r'"datePublished"\s*:\s*"([0-9T:+.-]+)"', dom or data.decode('utf-8', 'replace'))
            rec['published'] = m.group(1) if m else ''
        rec['modified'] = meta.get('modified') or tag('article:modified_time')
        rec['tags'] = meta.get('tags') or [
            m.get('content') for m in s.find_all('meta', attrs={'property': 'article:tag'}) if m.get('content')
        ]
        if rec['published']:
            rec['kind'] = 'stories'

        feed_body = meta.get('content') or ''
        raw_for_extract = feed_body if fast and feed_body else (dom or data)
        if fast and feed_body:
            md = html_to_markdown(feed_body)
            text = clean_text(feed_body)
        else:
            md = extract_markdown(raw_for_extract)
            text = md_to_plain(md) if md else clean_text(str(s.body or s))
            if not md:
                md = text
            # Feed bodies are often excerpts; use one only if it holds more than the page did.
            if feed_body:
                feed_text = clean_text(feed_body)
                if len(feed_text.split()) > len(text.split()):
                    raw_for_extract, md, text = feed_body, html_to_markdown(feed_body), feed_text

        if CFG.get('redact_pii'):
            text = redact_pii(text)
            md = redact_pii(md)

        rec['text'] = text
        rec['markdown'] = md
        rec['words'] = len(text.split())
        rec['tokens'] = estimate_tokens(text)
        rec['content_hash'] = content_fingerprint(text)
        rec['quality'] = compute_content_quality(rec)
        describe(rec, s, raw_for_extract, meta, url)
        if CFG.get('redact_pii'):
            for key in ('title', 'subtitle', 'summary', 'author'):
                if isinstance(rec.get(key), str):
                    rec[key] = redact_pii(rec[key])
            rec['tags'] = [redact_pii(str(t)) for t in (rec.get('tags') or [])]
            # Redact the stored raw copies too; surrogateescape keeps all other bytes intact.
            data = redact_pii(data.decode('utf-8', 'surrogateescape')).encode('utf-8', 'surrogateescape')
            if rec.get('_dom'):
                rec['_dom'] = redact_pii(rec['_dom'])
        return rec, data, links, '.html'
    except Blocked:
        raise
    except FileTooLarge as e:
        return end('skipped', str(e))
    except PermissionError:
        return end('skipped', 'robots.txt')
    except Exception as e:
        return end('failed', str(e)[:120])


def inspect_single_page(url, render='auto'):
    """Fast single-URL inspector returning diagnostics + Markdown preview."""
    full = url.strip()
    if full and '://' not in full:
        full = 'https://' + full
    norm = normalize_url(full, full)
    if not norm:
        return {'ok': False, 'error': 'Invalid URL'}
    t0 = time.time()
    try:
        rec, data, links, ext = process(norm, {}, False, render)
        elapsed = round(time.time() - t0, 2)
        if rec['status'] != 'done':
            return {'ok': False, 'status': rec['status'], 'error': rec.get('why', 'failed'), 'elapsed': elapsed}
        same_links = sorted({l for l in links if same_site(l, norm)})
        feeds = discover_feeds_from_html(data, norm) if data else []
        return {
            'ok': True,
            'url': norm,
            'title': rec.get('title', ''),
            'author': rec.get('author', ''),
            'published': rec.get('published', ''),
            'words': rec.get('words', 0),
            'reading_min': rec.get('reading_min', 0),
            'kind': rec.get('kind', 'pages'),
            'browser': bool(rec.get('rendered')),
            'links_count': len(same_links),
            'feeds': feeds[:5],
            'elapsed': elapsed,
            'markdown': (rec.get('markdown') or rec.get('text') or '')[:6000],
        }
    except Blocked as e:
        return {'ok': False, 'status': 'blocked', 'error': str(e), 'elapsed': round(time.time() - t0, 2)}
    except Exception as e:
        return {'ok': False, 'status': 'error', 'error': str(e)[:160], 'elapsed': round(time.time() - t0, 2)}


# ---------- multi-format outputs builder (JSONL + Markdown + Plain Text + CSV) ----------
def build_markdown_doc(item):
    fm = [
        '---',
        f'title: {json.dumps(str(item["title"]), ensure_ascii=False)}',
        f'author: {json.dumps(str(item["author"]), ensure_ascii=False)}',
        f'published: {json.dumps(str(item["published"]), ensure_ascii=False)}',
        f'url: {json.dumps(str(item["url"]), ensure_ascii=False)}',
        f'words: {int(item.get("words") or 0)}',
        f'reading_min: {int(item.get("reading_min") or 0)}',
        '---',
        '',
        f'# {item["title"]}' if item.get('title') else '',
        '',
        item.get('markdown') or item.get('content') or '',
        '',
    ]
    return NL.join(fm)


def outputs(jid, info, recs):
    ok = [r for r in recs.values() if r.get('status') == 'done']
    # Near-duplicate deduplication via 64-bit SimHash (Hamming <= 3) + exact hash
    seen_hashes = set()
    sim_index = SimHashIndex(max_dist=3)
    st = []
    deduped = 0
    min_q = int(CFG.get('rag_min_quality') or 0)
    for r in sorted([r for r in ok if r.get('story')], key=lambda r: str(r.get('published', ''))):
        ch = r.get('content_hash')
        if ch and ch in seen_hashes:
            deduped += 1
            continue
        if ch and len(ch) == 16:
            try:
                if not sim_index.add_if_unique(int(ch, 16)):
                    deduped += 1
                    continue
            except ValueError:
                pass
        if ch:
            seen_hashes.add(ch)
        st.append(r)

    out = {}
    rows = []
    texts = []
    mds = []
    js = []

    for n, r in enumerate(st, 1):
        item = {
            'number': n,
            **{k: r.get(k, '') for k in ('title', 'subtitle', 'published', 'modified', 'author', 'tags', 'url', 'words', 'reading_min', 'lang', 'content_hash', 'quality', 'tokens')},
            'content': r.get('text', ''),
            'markdown': r.get('markdown', r.get('text', '')),
        }
        body = NL.join([
            str(item['title']),
            str(item['subtitle']),
            'Published: ' + str(item['published']),
            'Author: ' + str(item['author']),
            'Source: ' + r['url'],
            '',
            item['content'],
            '',
        ])
        md_doc = build_markdown_doc(item)
        name = re.sub(r'[^\w]+', '-', str(item['title'])).strip('-')[:50] or 'story'
        out[f'{jid}/data/clean/txt/{n // 1000:03d}/{n:05d}-{name}.txt'] = body
        out[f'{jid}/data/clean/md/{n // 1000:03d}/{n:05d}-{name}.md'] = md_doc
        js.append(json.dumps(item, ensure_ascii=False))
        texts.append(body)
        mds.append(md_doc)
        rows.append(item)

    csv_fields = ['number', 'title', 'subtitle', 'published', 'author', 'words', 'reading_min', 'url']
    buf = io.StringIO()
    w = csv.DictWriter(buf, csv_fields, extrasaction='ignore')
    w.writeheader()
    for row in rows:
        w.writerow({k: safe_csv_cell(row.get(k, '')) for k in csv_fields})

    pages_js = []
    for r in ok:
        if not r.get('story') and r.get('text'):
            pages_js.append(json.dumps({
                'title': r.get('title', ''),
                'url': r.get('url', ''),
                'words': r.get('words', 0),
                'content': r.get('text', ''),
                'markdown': r.get('markdown', r.get('text', '')),
            }, ensure_ascii=False))

    stats = {
        'urls_found': len(recs) + info.get('queued', 0),
        'items_saved': len(ok),
        'stories': len(st),
        'pages': len(pages_js),
        'deduped': deduped,
        'words': sum(int(r.get('words') or 0) for r in rows),
        'text_bytes': sum(len(r['content'].encode('utf-8')) for r in rows),
        'total_bytes': info.get('bytes', 0),
        'failed': info.get('failed', 0),
        'skipped': info.get('skipped', 0),
    }
    with JOBS_LOCK:
        info['stats'] = stats
    base = jid + '/data/'
    slim_index = ''.join(
        json.dumps({k: v for k, v in r.items() if k not in ('text', 'markdown')}, ensure_ascii=False) + NL
        for r in recs.values()
    )
    # v7.0 RAG chunks, llms.txt / llms-full.txt, Parquet, and SQLite FTS5
    rag_chunks = []
    rag_sources = list(rows)
    if CFG.get('include_pages_in_rag', True):
        for r in ok:
            if not r.get('story') and r.get('text'):
                rag_sources.append({
                    'title': r.get('title', ''), 'url': r.get('url', ''),
                    'words': r.get('words', 0), 'tokens': r.get('tokens', estimate_tokens(r.get('text', ''))),
                    'quality': r.get('quality', compute_content_quality(r)),
                    'content': r.get('text', ''), 'markdown': r.get('markdown', r.get('text', '')),
                })
    for src_item in rag_sources:
        if int(src_item.get('quality', 50)) < min_q:
            continue
        rag_chunks.extend(chunk_markdown_for_rag(
            src_item.get('markdown') or src_item.get('content') or '',
            url=src_item.get('url', ''), title=src_item.get('title', ''),
            max_tokens=int(CFG.get('rag_chunk_tokens') or 512),
            overlap_tokens=int(CFG.get('rag_overlap_tokens') or 64),
        ))
    llms_idx, llms_full = build_llms_bundles(info.get('site', jid), rag_sources)
    stats['rag_chunks'] = len(rag_chunks)
    stats['tokens'] = sum(int(r.get('tokens') or estimate_tokens(r.get('content', ''))) for r in rows)

    out.update({
        base + 'clean/stories.jsonl': NL.join(js),
        base + 'clean/pages.jsonl': NL.join(pages_js),
        base + 'clean/rag_chunks.jsonl': NL.join(json.dumps(c, ensure_ascii=False) for c in rag_chunks),
        base + 'clean/llms.txt': llms_idx,
        base + 'clean/llms-full.txt': llms_full,
        base + 'clean/all_stories.md': (NL + NL + '---' + NL + NL).join(mds),
        base + 'clean/all_stories.txt': (NL + '=' * 40 + NL).join(texts),
        base + 'clean/story_list.csv': buf.getvalue(),
        base + 'stats.json': json.dumps(stats, indent=1),
        base + 'index.jsonl': slim_index,
    })
    pq_bytes = build_parquet_bytes(rag_sources)
    if pq_bytes:
        out[base + 'clean/dataset.parquet'] = pq_bytes
    if rag_sources:
        try:
            out[base + 'clean/search_index.sqlite'] = build_sqlite_fts5_bytes(rag_sources)
        except Exception:
            pass
    for _hname, _hres in REGISTRY.run('exporter', jid=jid, info=info, rows=rag_sources):
        if isinstance(_hres, dict):
            for _k, _v in _hres.items():
                if isinstance(_k, str) and not _k.startswith('/'):
                    out[base + _k] = _v
    return out


# ---------- website scanner ----------
SCAN = {
    'state': 'idle',
    'site': '',
    'checked': 0,
    'found_total': 0,
    'errors': 0,
    'browser': False,
    'counts': {},
    'sources': {},
    'tools': [],
    'elapsed': 0.0,
    'same_origin_only': True,
    'stats': {},
    'files': {},
    'file_sources': {},
    'file_sizes': {},
    'message': '',
}
SCAN_STOP = threading.Event()


def scan_update(**kw):
    with SCAN_LOCK:
        SCAN.update(kw)


def scan_snapshot(include_files=False):
    with SCAN_LOCK:
        if include_files:
            return dict(
                SCAN,
                counts=dict(SCAN['counts']),
                sources=dict(SCAN.get('sources') or {}),
                stats=dict(SCAN.get('stats') or {}),
                files=dict(SCAN['files']),
                file_sources=dict(SCAN.get('file_sources') or {}),
                file_sizes=dict(SCAN.get('file_sizes') or {}),
            )
        return {
            k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v)
            for k, v in SCAN.items()
            if k not in ('files', 'file_sources', 'file_sizes')
        }



# ---------- v6.5 multi-technology deep same-origin discovery engine ----------
RE_CSS_URL = re.compile(r"""url\(\s*['"]?([^'")\s]+)['"]?\s*\)""", re.I)
RE_JS_URL = re.compile(
    r'''['"`]((?:https?:\/\/[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+)|(?:\/[A-Za-z0-9._~\/-]+\.(?:pdf|docx?|pptx?|xlsx?|csv|txt|json|xml|zip|rar|7z|gz|tar|mp3|m4a|ogg|wav|flac|mp4|webm|mkv|mov|png|jpe?g|gif|webp|svg|avif|woff2?|ttf|otf|html?|php|xml)(?:\?[^'"`\s]*)?)|(?:\/api\/[A-Za-z0-9._~\/?=&-]+))['"`]''',
    re.I,
)
RE_LLMS_URL = re.compile(r'https?://[^\s)\]>"]+|\/[A-Za-z0-9._~/-]+\.(?:md|txt|html?|pdf)', re.I)
RE_SRCSET_ITEM = re.compile(r'\s*([^\s,]+)(?:\s+[^,]+)?')
RE_ROBOTS_SITEMAP = re.compile(r'^\s*Sitemap\s*:\s*(\S+)', re.I | re.M)
RE_ROBOTS_ALLOW = re.compile(r'^\s*Allow\s*:\s*(/[^\s*$]+)', re.I | re.M)
OPEN_SOURCE_SCAN_TOOLS = ('katana', 'gau', 'waybackurls', 'hakrawler', 'gospider')
SKIP_STATIC_EXTS = ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.woff2', '.woff', '.ttf', '.mp4', '.mp3', '.zip')


def detect_scan_tools():
    return []  # desktop command-line scanners have no Android build


def _walk_json_urls(obj, base_url, out, depth=0):
    if depth > 6 or len(out) > 400:
        return
    if isinstance(obj, str):
        s = obj.strip()
        if s.startswith(('http://', 'https://', '/')) and len(s) < 512 and ' ' not in s:
            norm = normalize_url(base_url, s)
            if norm:
                out.append(norm)
    elif isinstance(obj, dict):
        for v in obj.values():
            _walk_json_urls(v, base_url, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj[:120]:
            _walk_json_urls(v, base_url, out, depth + 1)


def extract_css_urls(css_text, base_url):
    out = []
    if not css_text:
        return out
    for m in RE_CSS_URL.findall(css_text[:300_000]):
        if m.startswith(('data:', 'javascript:', '#')):
            continue
        norm = normalize_url(base_url, m)
        if norm:
            out.append(norm)
    return out


def extract_js_urls(js_text, base_url):
    out = []
    if not js_text:
        return out
    for m in RE_JS_URL.findall(js_text[:400_000]):
        if m.startswith(('data:', 'javascript:', '//')):
            continue
        norm = normalize_url(base_url, m.replace('\\/', '/'))
        if norm:
            out.append(norm)
    return out


def deep_extract_links(html_bytes, base_url, deep_assets=True):
    """Returns list of (normalized_url, source_tag) from HTML, meta, JSON-LD, CSS, and inline JS."""
    found_pairs = []
    s = BeautifulSoup(html_bytes, BS4_PARSER)
    attr_map = (
        ('a', ('href',)),
        ('area', ('href',)),
        ('img', ('src', 'data-src', 'data-lazy-src', 'data-original')),
        ('source', ('src', 'data-src')),
        ('audio', ('src', 'data-src')),
        ('video', ('src', 'poster', 'data-src')),
        ('track', ('src',)),
        ('link', ('href',)),
        ('script', ('src',)),
        ('iframe', ('src', 'data-src')),
        ('embed', ('src',)),
        ('object', ('data',)),
        ('form', ('action',)),
    )
    for tag_name, attrs in attr_map:
        for t in s.find_all(tag_name):
            for attr in attrs:
                raw = t.get(attr)
                if raw:
                    norm = normalize_url(base_url, raw)
                    if norm:
                        found_pairs.append((norm, 'html'))
            if deep_assets:
                for ss_attr in ('srcset', 'data-srcset'):
                    ss = t.get(ss_attr)
                    if ss:
                        for part in ss.split(','):
                            m = RE_SRCSET_ITEM.match(part)
                            if m:
                                norm = normalize_url(base_url, m.group(1))
                                if norm:
                                    found_pairs.append((norm, 'html'))
                bg = t.get('data-bg') or t.get('data-background')
                if bg:
                    norm = normalize_url(base_url, bg)
                    if norm:
                        found_pairs.append((norm, 'css'))
                style_val = t.get('style')
                if style_val and 'url(' in style_val.lower():
                    for u in extract_css_urls(style_val, base_url):
                        found_pairs.append((u, 'css'))

    if deep_assets:
        for mt in s.find_all('meta'):
            key = (mt.get('property') or mt.get('name') or '').lower()
            if key in ('og:image', 'og:video', 'og:audio', 'twitter:image', 'twitter:image:src'):
                norm = normalize_url(base_url, mt.get('content'))
                if norm:
                    found_pairs.append((norm, 'html'))

        for st in s.find_all('style'):
            txt = st.string or st.get_text() or ''
            if 'url(' in txt.lower():
                for u in extract_css_urls(txt, base_url):
                    found_pairs.append((u, 'css'))

        for sc in s.find_all('script'):
            stype = (sc.get('type') or '').lower()
            sid = (sc.get('id') or '')
            txt = sc.string or ''
            if not txt:
                continue
            if 'ld+json' in stype or sid in ('__NEXT_DATA__', '__NUXT_DATA__'):
                try:
                    data = json.loads(txt)
                    jurls = []
                    _walk_json_urls(data, base_url, jurls)
                    for u in jurls:
                        found_pairs.append((u, 'json_ld'))
                except Exception:
                    pass
            elif ('window.__NUXT__' in txt or 'window.__remixContext' in txt or 'window.__remixManifest' in txt) and len(txt) < 300_000:
                for m_obj in re.findall(r'(?:__NUXT__|__remixContext|__remixManifest)\s*=\s*(\{.+?\});', txt, re.S)[:3]:
                    try:
                        jurls = []
                        _walk_json_urls(json.loads(m_obj), base_url, jurls)
                        for u in jurls:
                            found_pairs.append((u, 'spa_hydration'))
                    except Exception:
                        pass
            elif not sc.get('src') and len(txt) < 150_000:
                for u in extract_js_urls(txt, base_url):
                    found_pairs.append((u, 'js_mining'))

    return found_pairs


def harvest_robots_seeds(canon_root):
    out = []
    try:
        r = fetch_http(f'{canon_root}/robots.txt', respect_robots=False, timeout=10, max_bytes=500_000)
        if r.status_code != 200:
            return out
        txt = r.text
        sitemaps = RE_ROBOTS_SITEMAP.findall(txt)
        for sm_url in sitemaps[:6]:
            try:
                sr = fetch_http(sm_url, respect_robots=False, timeout=12, max_bytes=5_000_000)
                if sr.status_code == 200 and '<loc>' in sr.text.lower():
                    for loc in re.findall(r'<loc>\s*([^<]+?)\s*</loc>', sr.text, re.I)[:1000]:
                        norm = normalize_url(canon_root, html.unescape(loc.strip()))
                        if norm:
                            out.append((norm, 'robots'))
            except Exception:
                pass
        for path in RE_ROBOTS_ALLOW.findall(txt)[:50]:
            norm = normalize_url(canon_root, path)
            if norm:
                out.append((norm, 'robots'))
    except Exception:
        pass
    return out


def harvest_wellknown_seeds(canon_root):
    """Concurrently harvests /llms.txt, /llms-full.txt (2MB), /.well-known/llms.txt, and web manifests."""
    targets = [
        ('/llms.txt', 500_000), ('/llms-full.txt', 2_000_000), ('/.well-known/llms.txt', 500_000),
        ('/manifest.json', 500_000), ('/site.webmanifest', 500_000),
    ]
    out = []

    def _fetch_one(item):
        path, cap = item
        found_local = []
        try:
            r = fetch_http(f'{canon_root}{path}', respect_robots=False, timeout=8, max_bytes=cap)
            if r.status_code != 200:
                return found_local
            if path.endswith('.txt'):
                for m in RE_LLMS_URL.findall(r.text[:400_000]):
                    norm = normalize_url(canon_root, m)
                    if norm:
                        found_local.append((norm, 'llms_txt'))
            else:
                jurls = []
                _walk_json_urls(r.json(), canon_root, jurls)
                for u in jurls:
                    found_local.append((u, 'wellknown'))
        except Exception:
            pass
        return found_local

    with tasks.TaskPool(max_workers=len(targets)) as pool:
        for future in tasks.completed([pool.submit(_fetch_one, t) for t in targets]):
            out.extend(future.result())
    return out


def harvest_api_schemas(canon_root):
    """Probes common OpenAPI/Swagger JSON specs and GraphQL endpoints."""
    paths = ('/openapi.json', '/swagger.json', '/api/openapi.json', '/v3/api-docs', '/graphql')
    out = []
    for path in paths:
        try:
            r = fetch_http(f'{canon_root}{path}', respect_robots=False, timeout=6, max_bytes=1_000_000)
            if r.status_code == 200 and 'json' in (r.headers.get('content-type') or '').lower():
                data = r.json()
                if isinstance(data, dict) and ('openapi' in data or 'swagger' in data or 'paths' in data):
                    out.append((f'{canon_root}{path}', 'api_schema'))
                    for pth in list((data.get('paths') or {}).keys())[:100]:
                        if '{' not in pth:
                            norm = normalize_url(canon_root, pth)
                            if norm:
                                out.append((norm, 'api_schema'))
        except Exception:
            pass
    return out


def detect_frameworks(html_text):
    """Detects frontend/CMS frameworks from HTML markers."""
    t = html_text or ''
    fw = []
    checks = [
        ('Next.js', '__NEXT_DATA__'), ('Nuxt', '__NUXT__'), ('Remix', '__remixContext'),
        ('WordPress', 'wp-content/'), ('Shopify', 'cdn.shopify.com'),
        ('Ghost', 'ghost-sdk'), ('Astro', 'astro-island'), ('Docusaurus', 'docusaurus'),
    ]
    for name, marker in checks:
        if marker in t:
            fw.append(name)
    return fw


def url_cluster_key(url):
    """Normalizes numeric/UUID path segments to detect pagination/calendar spider traps."""
    p = urlparse(url)
    segs = []
    for seg in (p.path or '/').split('/'):
        if not seg:
            continue
        if re.fullmatch(r'\d+', seg):
            segs.append('{N}')
        elif re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', seg, re.I):
            segs.append('{UUID}')
        elif re.fullmatch(r'[0-9a-f]{16,}', seg, re.I):
            segs.append('{HEX}')
        else:
            segs.append(seg.lower())
    qkeys = tuple(sorted(parse_qs(p.query).keys()))
    return (p.netloc.lower(), '/' + '/'.join(segs), qkeys)


def crtsh_subdomains(domain, limit=100):
    """Passive Certificate Transparency subdomain discovery via crt.sh (opt-in)."""
    dom = strip_www(domain)
    if not dom:
        return []
    out = set()
    try:
        r = fetch_http(f'https://crt.sh/?q=%25.{requests.utils.quote(dom)}&output=json', respect_robots=False, timeout=15, max_bytes=2_000_000)
        if r.status_code == 200:
            for row in r.json()[:limit * 4]:
                for name in str(row.get('name_value') or '').splitlines():
                    name = name.strip().lower().lstrip('*.')
                    if name.endswith('.' + dom) or name == dom:
                        out.add(name)
                    if len(out) >= limit:
                        return sorted(out)
    except Exception:
        pass
    return sorted(out)


def probe_head_metadata_batch(urls, max_workers=16):
    """Concurrently probes Content-Length and Content-Type via HEAD with Range: bytes=0-0 fallback."""
    results = {}

    def _one(u):
        try:
            r = fetch_http(u, respect_robots=False, method='head', timeout=8, max_bytes=1024)
            cl = r.headers.get('content-length')
            ct = r.headers.get('content-type', '')
            if r.status_code in (405, 501) or not cl:
                r2 = fetch_http(u, respect_robots=False, method='get', timeout=8, extra_headers={'Range': 'bytes=0-0'}, max_bytes=4096)
                cr = r2.headers.get('content-range', '')
                m = re.search(r'/(\d+)$', cr)
                cl = m.group(1) if m else r2.headers.get('content-length')
                ct = r2.headers.get('content-type', ct)
            return u, {'size': int(cl) if (cl and str(cl).isdigit()) else 0, 'content_type': ct}
        except Exception:
            return u, {'size': 0, 'content_type': ''}

    with tasks.TaskPool(max_workers=min(max_workers, max(1, len(urls)))) as pool:
        for future in tasks.completed([pool.submit(_one, u) for u in urls]):
            u, meta = future.result()
            results[u] = meta
    return results


def wayback_cdx_seeds(canon_root, limit=1000):
    """Open-source Internet Archive CDX index lookup (zero load on target server)."""
    out = []
    host = urlparse(canon_root).netloc
    if not host:
        return out
    api = (
        f'https://web.archive.org/cdx/search/cdx?url={requests.utils.quote(host + "/*", safe="")}'
        f'&output=json&fl=original&collapse=urlkey&limit={int(limit)}'
    )
    try:
        r = fetch_http(api, respect_robots=False, timeout=18, max_bytes=5_000_000)
        if r.status_code == 200:
            rows = r.json()
            for row in rows[1:]:
                if row and isinstance(row, list):
                    norm = normalize_url(canon_root, row[0])
                    if norm:
                        out.append((norm, 'wayback_cdx'))
    except Exception:
        pass
    return out


def commoncrawl_seeds(canon_root, limit=600):
    """Open-source CommonCrawl public index API lookup (zero load on target server)."""
    out = []
    host = urlparse(canon_root).netloc
    if not host:
        return out
    try:
        coll = fetch_http('https://index.commoncrawl.org/collinfo.json', respect_robots=False, timeout=10, max_bytes=500_000)
        if coll.status_code != 200:
            return out
        indexes = coll.json()
        if not isinstance(indexes, list) or not indexes:
            return out
        cdx_api = indexes[0].get('cdx-api')
        if not cdx_api:
            return out
        q = f'{cdx_api}?url={requests.utils.quote(host + "/*", safe="")}&output=json&fl=url&limit={int(limit)}'
        r = fetch_http(q, respect_robots=False, timeout=15, max_bytes=3_000_000)
        if r.status_code == 200:
            for line in r.text.splitlines()[:limit]:
                try:
                    u = json.loads(line).get('url', '')
                    norm = normalize_url(canon_root, u)
                    if norm:
                        out.append((norm, 'commoncrawl'))
                except Exception:
                    continue
    except Exception:
        pass
    return out


def run_cli_scan_tools(canon_root, stop_event, timeout=25):
    """Safely runs any installed open-source CLI scanner (katana/gau/waybackurls/hakrawler/gospider)."""
    host = (urlparse(canon_root).hostname or '').lower()
    if not host or not re.match(r'^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$', host):
        return [], detect_scan_tools()
    EGRESS.check_kill_switch(canon_root)
    safe_env = child_env()
    out = []
    available = detect_scan_tools()
    if not available or stop_event.is_set():
        return out, available
    for tool in available[:2]:
        if stop_event.is_set():
            break
        try:
            if tool == 'katana':
                cmd = [tool, '-u', canon_root, '-d', '2', '-silent', '-nc', '-rl', '20', '-c', '10']
                inp = None
            elif tool == 'gau':
                cmd = [tool, '--subs', '--threads', '4', host]
                inp = None
            elif tool == 'waybackurls':
                cmd = [tool, host]
                inp = None
            elif tool == 'hakrawler':
                cmd = [tool, '-d', '2', '-u', '-subs']
                inp = canon_root + '\n'
            elif tool == 'gospider':
                cmd = [tool, '-s', canon_root, '-d', '2', '-c', '8', '-q']
                inp = None
            else:
                continue
            proc = subprocess.run(cmd, input=inp, capture_output=True, text=True, timeout=timeout, shell=False, env=safe_env)
            for line in (proc.stdout or '').splitlines()[:2000]:
                line = line.strip()
                if not line:
                    continue
                if tool == 'gospider' and ' - ' in line:
                    line = line.rsplit(' - ', 1)[-1].strip()
                if line.startswith(('http://', 'https://')):
                    norm = normalize_url(canon_root, line)
                    if norm:
                        out.append((norm, f'cli:{tool}'))
        except Exception:
            continue
    return out, available


def _url_ext_and_depth(u):
    p = urlparse(u)
    path = p.path or '/'
    ext = os.path.splitext(path)[1].lower().lstrip('.')
    ext_label = f'.{ext}' if ext else '(none)'
    segs = [seg for seg in path.split('/') if seg]
    depth = len(segs)
    top_dir = f'/{segs[0]}' if segs else '/'
    return ext_label, depth, top_dir, bool(p.query)


def compute_scan_stats(found, file_sources, counts, status_counts, elapsed, checked, err_count, dup_skipped, route, used_browser, same_origin_only):
    total = len(found)
    ext_map = {}
    depth_map = {'0 (root)': 0, '1': 0, '2': 0, '3': 0, '4+': 0}
    dir_map = {}
    query_urls = 0
    for u in found.keys():
        ext_lbl, depth, top_dir, has_q = _url_ext_and_depth(u)
        ext_map[ext_lbl] = ext_map.get(ext_lbl, 0) + 1
        if depth == 0:
            depth_map['0 (root)'] += 1
        elif depth == 1:
            depth_map['1'] += 1
        elif depth == 2:
            depth_map['2'] += 1
        elif depth == 3:
            depth_map['3'] += 1
        else:
            depth_map['4+'] += 1
        dir_map[top_dir] = dir_map.get(top_dir, 0) + 1
        if has_q:
            query_urls += 1

    src_map = {}
    for _, s_tag in file_sources.items():
        src_map[s_tag] = src_map.get(s_tag, 0) + 1

    est_total_bytes = sum(int(v.get('bytes') or 0) for v in counts.values())
    urls_per_sec = round(total / elapsed, 1) if elapsed > 0 else float(total)
    pages_per_sec = round(checked / elapsed, 2) if elapsed > 0 else float(checked)
    denom = max(checked, err_count, 1)
    error_rate_pct = min(100.0, round((err_count / denom) * 100.0, 1))

    categories = [
        {
            'name': k,
            'count': int(v.get('n') or 0),
            'pct': round((int(v.get('n') or 0) / max(total, 1)) * 100.0, 1),
            'bytes': int(v.get('bytes') or 0),
        }
        for k, v in sorted(counts.items(), key=lambda kv: int(kv[1].get('n') or 0), reverse=True)
    ]
    sources = [
        {
            'name': k,
            'count': v,
            'pct': round((v / max(total, 1)) * 100.0, 1),
        }
        for k, v in sorted(src_map.items(), key=lambda kv: kv[1], reverse=True)
    ]
    top_exts = [
        {'ext': k, 'count': v, 'pct': round((v / max(total, 1)) * 100.0, 1)}
        for k, v in sorted(ext_map.items(), key=lambda kv: kv[1], reverse=True)[:15]
    ]
    top_dirs = [
        {'dir': k, 'count': v, 'pct': round((v / max(total, 1)) * 100.0, 1)}
        for k, v in sorted(dir_map.items(), key=lambda kv: kv[1], reverse=True)[:12]
    ]
    depths = [
        {'depth': k, 'count': v, 'pct': round((v / max(total, 1)) * 100.0, 1)}
        for k, v in depth_map.items()
        if v > 0
    ]
    statuses = [
        {'status': k, 'count': v}
        for k, v in sorted(status_counts.items(), key=lambda kv: kv[1], reverse=True)[:12]
    ]

    return {
        'total_urls': total,
        'pages_crawled': checked,
        'errors': err_count,
        'error_rate_pct': error_rate_pct,
        'elapsed_sec': round(elapsed, 2),
        'urls_per_sec': urls_per_sec,
        'pages_per_sec': pages_per_sec,
        'est_total_bytes': est_total_bytes,
        'query_urls': query_urls,
        'clean_urls': total - query_urls,
        'dup_skipped': dup_skipped,
        'route': route,
        'engine': 'Browser' if used_browser else 'HTTP',
        'same_origin_only': bool(same_origin_only),
        'categories': categories,
        'sources': sources,
        'top_extensions': top_exts,
        'top_directories': top_dirs,
        'path_depths': depths,
        'statuses': statuses,
    }


def run_scan(root, max_pages, render='auto', same_origin_only=True, deep_assets=True, use_archives=True, use_cli=True, stop=None):
    stop = stop or SCAN_STOP
    ASK_GAVE_UP.clear()
    try:
        with tasks.bound(stop, 'scan'):
            _run_scan(stop, root, max_pages, render, same_origin_only, deep_assets, use_archives, use_cli)
    finally:
        release_browsers()


def _run_scan(stop, root, max_pages, render='auto', same_origin_only=True, deep_assets=True, use_archives=True, use_cli=True):
    _t_start = time.time()
    found = {}
    file_sources = {}
    source_counts = {}
    sizes = {}
    local_lock = threading.Lock()
    used_browser = False
    err_count = 0
    dup_skipped = 0
    status_counts = {}
    last_err = ''
    installed_tools = detect_scan_tools()

    def add(u, c=None, canon_root=root, src_tag='html'):
        norm = normalize_url(canon_root, u)
        if not norm:
            return False
        if same_origin_only and not same_site(norm, canon_root):
            return False
        c = c or category(norm)
        if not c:
            return False
        if c in ('pages', 'stories') and not same_site(norm, canon_root):
            return False
        nonlocal dup_skipped
        with local_lock:
            is_new = norm not in found
            if found.get(norm) != 'stories':
                found[norm] = c
            if is_new:
                file_sources[norm] = src_tag
                source_counts[src_tag] = source_counts.get(src_tag, 0) + 1
            else:
                dup_skipped += 1
            return is_new

    def look(u, canon_root):
        nonlocal used_browser, err_count, last_err
        if stop.is_set():
            return []
        try:
            data, final_url, ub, status, ct = smart_fetch_html(u, render=render, respect_robots=True)
            if ub:
                with local_lock:
                    used_browser = True
            with local_lock:
                sk = f'HTTP {status}'
                status_counts[sk] = status_counts.get(sk, 0) + 1
            if status != 200:
                with local_lock:
                    err_count += 1
                    last_err = f'HTTP {status} on {u}'
                return []
            low_ct = ct.lower()
            if 'text/html' not in low_ct and not ub:
                if 'pdf' in low_ct:
                    add(final_url, 'documents', canon_root, 'html')
                return []
            return deep_extract_links(data, final_url, deep_assets=deep_assets)
        except Exception as e:
            with local_lock:
                err_count += 1
                ename = type(e).__name__
                status_counts[ename] = status_counts.get(ename, 0) + 1
                last_err = str(e)[:120]
            return []

    try:
        canon_root, route, checked, by_cat, head_sizes = root, 'stopped', 0, {}, {}
        try:
            scan_update(
                message=f'Probing {root} ({render})...',
                sources={},
                tools=installed_tools,
                same_origin_only=bool(same_origin_only),
                elapsed=0.0,
            )
            pr = probe(root, render=render)
            if not pr['ok']:
                raise RuntimeError(f"{pr['route']}: {pr['error']}" if pr['error'] else pr['route'])

            canon_root = pr['root']
            route = pr['route']
            used_browser = pr['browser']
            if used_browser and render == 'auto':
                render = 'always'
            scan_update(
                site=canon_root,
                browser=used_browser,
                message=f'Found route: {route}. Running parallel multi-source seed discovery...',
            )

            # Parallel multi-technology seed discovery
            seed_cap = max(max_pages * 5, 500)
            seed_tasks = {}
            with tasks.TaskPool(max_workers=6) as spool:
                seed_tasks['api'] = spool.submit(lambda: list(api_seeds(canon_root, route, stop, max_items=seed_cap, feeds=pr.get('feeds'))))
                seed_tasks['sitemap'] = spool.submit(lambda: list(sitemap(canon_root, stop)))
                seed_tasks['robots'] = spool.submit(harvest_robots_seeds, canon_root)
                seed_tasks['wellknown'] = spool.submit(harvest_wellknown_seeds, canon_root)
                if use_archives:
                    seed_tasks['wayback'] = spool.submit(wayback_cdx_seeds, canon_root, min(1000, seed_cap))
                    seed_tasks['commoncrawl'] = spool.submit(commoncrawl_seeds, canon_root, min(600, seed_cap))
                if use_cli and installed_tools:
                    seed_tasks['cli'] = spool.submit(run_cli_scan_tools, canon_root, stop)

                for name, fut in seed_tasks.items():
                    if stop.is_set():
                        break
                    try:
                        while not fut.done():
                            tasks.check()
                            wait([fut], timeout=0.25)
                        res = fut.result()
                    except Exception:
                        continue
                    if name == 'api':
                        for u, m in res:
                            add(u, 'stories' if m.get('type') == 'post' else 'pages', canon_root, 'wp_api' if route == 'wordpress' else 'feed')
                    elif name == 'sitemap':
                        for u in res:
                            add(u, None, canon_root, 'sitemap')
                    elif name == 'cli':
                        pairs, _ = res
                        for u, tag in pairs:
                            add(u, None, canon_root, tag)
                    else:
                        for u, tag in res:
                            add(u, None, canon_root, tag)

            if route == 'wordpress' and not stop.is_set():
                for n in range(1, 21):
                    if stop.is_set():
                        break
                    data = api_json(f'{canon_root}/wp-json/wp/v2/media?per_page=100&page={n}')
                    if not isinstance(data, list) or not data:
                        break
                    for x in data:
                        su = normalize_url(canon_root, x.get('source_url', ''))
                        if su:
                            add(su, None, canon_root, 'wp_api')
                            z = (x.get('media_details') or {}).get('filesize')
                            if z:
                                sizes[su] = int(z)

            start_url = normalize_url(canon_root, '/')
            queue = deque([start_url] + [u for u, c in found.items() if c in ('pages', 'stories')])
            seen = set()
            scan_workers = max(1, min(CFG['workers'], 24))

            with tasks.TaskPool(scan_workers) as pool:
                inflight = set()
                submitted = 0
                while not stop.is_set():
                    while queue and len(inflight) < scan_workers and submitted < max_pages:
                        u = queue.popleft()
                        if u and u not in seen:
                            seen.add(u)
                            inflight.add(pool.submit(look, u, canon_root))
                            submitted += 1
                    if not inflight:
                        break
                    done_set, inflight = wait(inflight, timeout=0.3, return_when=FIRST_COMPLETED)
                    for fut in done_set:
                        checked += 1
                        try:
                            pairs = fut.result() or []
                        except Exception:
                            pairs = []
                        for l, src_tag in pairs:
                            is_new = add(l, None, canon_root, src_tag)
                            if is_new and found.get(l) == 'pages':
                                queue.append(l)
                    engine_label = 'Browser' if used_browser else 'HTTP'
                    with local_lock:
                        src_snap = dict(source_counts)
                    scan_update(
                        checked=checked,
                        found_total=len(found),
                        errors=err_count,
                        browser=used_browser,
                        sources=src_snap,
                        elapsed=round(time.time() - _t_start, 1),
                        message=f'Deep scanning via {route} ({engine_label}) — {checked}/{max_pages} pages, {len(found)} URLs found',
                    )

            # Shallow static JS & CSS bundle mining (up to 12 same-origin bundles)
            if deep_assets and not stop.is_set():
                with local_lock:
                    bundle_targets = [
                        (u, c) for u, c in found.items()
                        if c in ('scripts', 'styles') and same_site(u, canon_root)
                    ][:12]
                def _mine_bundle(uc):
                    u, c = uc
                    try:
                        r = fetch_http(u, respect_robots=False, timeout=8, max_bytes=600_000)
                        if r.status_code != 200:
                            return []
                        if c == 'scripts':
                            return [(x, 'js_mining') for x in extract_js_urls(r.text, u)]
                        return [(x, 'css') for x in extract_css_urls(r.text, u)]
                    except Exception:
                        return []
                if bundle_targets:
                    with tasks.TaskPool(max_workers=6) as mpool:
                        for future in tasks.completed([mpool.submit(_mine_bundle, t) for t in bundle_targets]):
                            for u, tag in future.result():
                                add(u, None, canon_root, tag)
        except tasks.Cancelled:
            pass
        if stop.is_set():
            abort_task('scan')

        # Parallel HEAD size sampling across all non-page categories
        by_cat = {}
        for u, k in found.items():
            by_cat.setdefault(k, []).append(u)
        try:
            tasks.check()
            head_targets = []
            for c, urls in by_cat.items():
                if c not in ('pages', 'stories') and not any(u in sizes for u in urls):
                    for u in urls[:8]:
                        head_targets.append((c, u))
            if head_targets and not stop.is_set():
                def _probe_head(cu):
                    c, u = cu
                    try:
                        z = fetch_http(u, method='head', timeout=6).headers.get('content-length', '')
                        return c, u, (int(z) if z.isdigit() else 0)
                    except Exception:
                        return c, u, 0
                with tasks.TaskPool(max_workers=12) as hpool:
                    for future in tasks.completed([hpool.submit(_probe_head, t) for t in head_targets]):
                        c, u, sz = future.result()
                        if sz > 0:
                            sizes[u] = sz
                            head_sizes.setdefault(c, []).append(sz)
        except tasks.Cancelled:
            pass
        counts = {}
        for c in sorted(by_cat.keys()):
            urls = by_cat[c]
            known = [sizes[u] for u in urls if u in sizes] or head_sizes.get(c, [])
            counts[c] = {
                'n': len(urls),
                'bytes': int(sum(known) / len(known) * len(urls)) if known else 0,
            }

        state = 'cancelled' if stop.is_set() else 'done'
        elapsed = round(time.time() - _t_start, 1)
        engine_label = 'Browser' if used_browser else 'HTTP'
        note = f'Deep scan complete in {elapsed}s — {checked} pages via {route} ({engine_label}), {len(found)} items found across {len(source_counts)} sources'
        if err_count:
            note += f' ({err_count} errors; last: {last_err})'
        full_stats = compute_scan_stats(
            found=found,
            file_sources=file_sources,
            counts=counts,
            status_counts=status_counts,
            elapsed=elapsed,
            checked=checked,
            err_count=err_count,
            dup_skipped=dup_skipped,
            route=route,
            used_browser=used_browser,
            same_origin_only=same_origin_only,
        )
        scan_update(
            state=state,
            checked=checked,
            found_total=len(found),
            errors=err_count,
            browser=used_browser,
            counts=counts,
            sources=dict(source_counts),
            tools=installed_tools,
            elapsed=elapsed,
            stats=full_stats,
            files=found,
            file_sources=file_sources,
            file_sizes=sizes,
            message=note,
        )

        if found and HF.get('api') and not stop.is_set():
            try:
                commit(
                    {f"scans/{now().strftime('%d%m%Y-%H%M')}-{urlparse(canon_root).netloc}.json": json.dumps({'counts': counts, 'files': found})},
                    'scan ' + canon_root,
                )
            except Exception as e:
                log(f'Scan HF save warning: {str(e)[:120]}')
    except tasks.Cancelled:
        scan_update(state='cancelled', message='Scan stopped')
    except Exception as e:
        log(f'Scan error on {root}: {e}')
        scan_update(state='error', message=str(e)[:220])


# ---------- storage: phone, Hugging Face dataset, or both ----------
def hf_ready():
    """Uploading needs both a connection and the person's encryption key."""
    return bool(HF.get('api') and HF.get('repo') and HF.get('vault'))


def storage_mode():
    mode = CFG.get('storage_mode') or 'local'
    return mode if hf_ready() else 'local'


def local_root():
    path = os.path.join(host.data_dir, 'library')
    os.makedirs(path, exist_ok=True)
    return path


def local_path(path):
    root = os.path.realpath(local_root())
    full = os.path.realpath(os.path.join(root, path))
    if full != root and not full.startswith(root + os.sep):
        raise ValueError('path outside the library')
    return full


def _local_write(files):
    for p, data in files.items():
        full = local_path(p)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        tmp = full + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(data if isinstance(data, bytes) else data.encode('utf-8'))
        os.replace(tmp, full)


def _local_delete(prefix):
    full = local_path(prefix)
    if os.path.isdir(full):
        shutil.rmtree(full, ignore_errors=True)
    elif os.path.isfile(full):
        os.remove(full)


def _local_list():
    root, out = local_root(), []
    for base, _, names in os.walk(root):
        for n in names:
            if not n.endswith('.tmp'):
                out.append(os.path.relpath(os.path.join(base, n), root).replace(os.sep, '/'))
    return out


def invalidate_files_cache():
    with FILES_CACHE_LOCK:
        FILES_CACHE['ts'] = 0.0


def _is_transient_hf_error(exc):
    msg = str(exc).lower()
    return not any(code in msg for code in ('400 client', '401', '403', '404', '422'))


NO_KEY = 'Set your encryption key in Settings first: nothing is uploaded unencrypted'
HF_UNENCRYPTED_SKIP = ('README.md', '.gitattributes', 'webdata_server.py')


def _hf_raw(force=False):
    """The file names exactly as the dataset has them."""
    now_ts = time.time()
    with FILES_CACHE_LOCK:
        if not force and (now_ts - FILES_CACHE['ts']) < 15.0 and FILES_CACHE['files']:
            return list(FILES_CACHE['files'])
    res = list(HF['api'].list_repo_files(HF['repo'], repo_type='dataset'))
    with FILES_CACHE_LOCK:
        FILES_CACHE['files'] = res
        FILES_CACHE['ts'] = time.time()
    return list(res)


def _hf_names(force=False):
    """{readable name: name in the dataset}. Files uploaded by earlier, unencrypted versions stay readable."""
    crypt, out = HF.get('vault'), {}
    for raw in _hf_raw(force):
        if raw.startswith(vault.PREFIX):
            name = crypt.local_name(raw) if crypt else None
            if name:
                out[name] = raw
        elif raw not in HF_UNENCRYPTED_SKIP:
            out.setdefault(raw, raw)
    return out


def _hf_list(force=False):
    return list(_hf_names(force))


def _hf_create(ops, msg, attempts=5):
    for attempt in range(attempts):
        try:
            EGRESS.check_kill_switch('https://huggingface.co')
            with HFLOCK:
                HF['api'].create_commit(HF['repo'], ops, commit_message=msg, repo_type='dataset')
            invalidate_files_cache()
            return
        except Exception as e:
            if not _is_transient_hf_error(e) or attempt == attempts - 1:
                log('HF upload failed: ' + str(e)[:120])
                raise
            wait_s = min(60.0, (5.0 * (2 ** attempt)) + random.uniform(0.5, 3.0))
            log(f'HF upload retry ({attempt + 1}/{attempts}) in {wait_s:.1f}s: ' + str(e)[:120])
            tasks.pause(wait_s)


def _hf_commit(files, msg, delete=None, attempts=5):
    """The only way anything is uploaded: contents and names are encrypted here, on the phone."""
    from huggingface_hub import CommitOperationAdd, CommitOperationDelete
    crypt = HF.get('vault')
    if not crypt:
        raise RuntimeError(NO_KEY)
    ops = [CommitOperationAdd(crypt.remote_name(p), crypt.seal(p, b if isinstance(b, bytes) else b.encode('utf-8')))
           for p, b in files.items()]
    if delete:
        folder = delete.rstrip('/')
        raw = _hf_raw(force=True)
        for prefix in (crypt.remote_name(folder) + '/', folder + '/'):
            if any(f.startswith(prefix) for f in raw):
                ops.append(CommitOperationDelete(prefix, is_folder=True))
    if not ops:
        return
    log(f'Uploading to Hugging Face (encrypted): {msg}')
    # The commit message is public metadata of the dataset: it never names a site, a job or a file.
    _hf_create(ops, 'webscrap sync', attempts)


def hf_delete(wanted):
    """Deletes from the dataset every file whose readable name wanted(name) accepts."""
    if not (HF.get('api') and HF.get('repo')):
        return 0
    from huggingface_hub import CommitOperationDelete
    gone = [raw for name, raw in _hf_names(force=True).items() if wanted(name)]
    for i in range(0, len(gone), 1000):
        _hf_create([CommitOperationDelete(f) for f in gone[i:i + 1000]], 'webscrap delete')
    invalidate_files_cache()
    return len(gone)


def commit(files, msg, delete=None, attempts=5):
    mode = storage_mode()
    if mode in ('local', 'both'):
        _local_write(files)
        if delete:
            _local_delete(delete)
        invalidate_files_cache()
    if mode in ('hf', 'both'):
        try:
            _hf_commit(files, msg, delete=delete, attempts=attempts)
        except Exception:
            if mode == 'hf':
                # Never lose scraped data: keep it on the phone until the upload works.
                _local_write(files)
                log('Upload failed, kept a copy on the phone: ' + msg)
            raise
        if mode == 'hf':
            for p in files:
                _local_delete(p)
            if delete:
                _local_delete(delete)


def files_list(force=False):
    out = set(_local_list())
    if HF.get('api') and HF.get('repo'):
        try:
            out.update(_hf_list(force=force))
        except Exception as e:
            log(f'HF listing failed, showing phone files only: {str(e)[:100]}')
    return sorted(out)


def read(path, max_bytes=None):
    cap = max_bytes or MAX_FILE_BYTES
    full = local_path(path)
    if os.path.isfile(full):
        if os.path.getsize(full) > cap:
            raise FileTooLarge(f'file over {cap // 1_000_000} MB')
        with open(full, 'rb') as f:
            return f.read()
    if not HF.get('api'):
        raise FileNotFoundError(path)
    from huggingface_hub import hf_hub_url
    remote = _hf_names().get(path)
    if remote is None:
        raise FileNotFoundError(path)
    sealed = remote.startswith(vault.PREFIX)
    if sealed:
        cap += 64  # the encryption header
    url = hf_hub_url(HF['repo'], remote, repo_type='dataset')
    r = requests.get(url, headers={'Authorization': f'Bearer {HF["token"]}', 'User-Agent': HTTP_UA}, timeout=60, stream=True)
    try:
        r.raise_for_status()
        chunks, total = [], 0
        for chunk in r.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > cap:
                raise FileTooLarge(f'HF file over {cap // 1_000_000} MB')
            chunks.append(chunk)
        data = b''.join(chunks)
        return HF['vault'].open(path, data) if sealed else data
    finally:
        r.close()


_PRECOMPRESSED_EXTS = ('.parquet', '.zst', '.gz', '.zip', '.png', '.jpg', '.jpeg', '.webp', '.mp4', '.pdf', '.woff2')


def build_job_zip_file(jid, scope='clean', max_files=20000):
    """Streams a job's clean exports or full data into a ZIP file on disk."""
    prefix = f'{jid}/data/clean/' if scope == 'clean' else f'{jid}/data/'
    all_files = files_list()
    all_set = set(all_files)
    targets = [f for f in all_files if f.startswith(prefix)]
    if scope == 'clean':
        for extra in (f'{jid}/data/stats.json', f'{jid}/data/index.jsonl', f'{jid}/info.json'):
            if extra in all_set and extra not in targets:
                targets.append(extra)
    truncated = len(targets) > max_files
    out = host.export_path(re.sub(r'[^A-Za-z0-9._-]', '_', jid) + f'-{scope}.zip')
    with zipfile.ZipFile(out, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=5) as zf:
        def _dl_one(f):
            return f[len(jid) + 1:] if f.startswith(jid + '/') else f, read(f)
        batch = targets[:max_files]
        with ThreadPoolExecutor(max_workers=4) as zpool:
            # Small windows keep memory flat on a phone.
            for i in range(0, len(batch), 32):
                for arcname, raw_b in zpool.map(_dl_one, batch[i:i + 32]):
                    comp = zipfile.ZIP_STORED if arcname.lower().endswith(_PRECOMPRESSED_EXTS) else zipfile.ZIP_DEFLATED
                    zf.writestr(arcname, raw_b, compress_type=comp)
        if truncated:
            zf.writestr('_EXPORT_MANIFEST.txt', f'Truncated to {max_files} of {len(targets)} files.\n')
    return out, truncated, len(targets)


def wipe(jid=None, remote=True):
    keep = ('webdata_server.py', '.gitattributes', 'README.md')
    count = 0
    if jid:
        if not re.fullmatch(r'\d{8}/\d+', jid):
            raise ValueError('bad job id')
        _local_delete(jid)
    else:
        for name in os.listdir(local_root()):
            _local_delete(name)
    if remote and HF.get('api') and HF.get('repo') and (CFG.get('storage_mode') or 'local') != 'local':
        # A full reset only removes job, scan and extract folders, never other files in the repo.
        count = hf_delete(lambda f: f.startswith(jid + '/') if jid else bool(re.match(r'^(\d{8}/|scans/|extract/)', f)))
    invalidate_files_cache()
    with JOBS_LOCK:
        if jid:
            JOBS.pop(jid, None)
            CANCEL.pop(jid, None)
            THREADS.pop(jid, None)
        else:
            JOBS.clear()
            CANCEL.clear()
            THREADS.clear()
    log(f'Deleted {jid or "all data"}' + (f' ({count} files on Hugging Face)' if count else ''))


def clear_work_data():
    """What a full reset removes besides the library: the current extraction, imports and exports."""
    with BULK_LOCK:
        BULK.clear()
        for store in (BULK_ROWS, BULK_PAGES, BULK_ITEMS, BULK_HASHES, BULK_SEEN):
            store.clear()
        BULK_ROWS_SAVED[0] = 0
    for folder in (BULK_DIR, IMPORT_DIR, os.path.join(host.data_dir, 'exports')):
        shutil.rmtree(folder, ignore_errors=True)


def load_jobs():
    info_files = [f for f in files_list(force=True) if re.fullmatch(r'\d{8}/\d+/info\.json', f)]

    def _load_one(f):
        try:
            i = json.loads(read(f))
            if i.get('status') in ('running', 'queued'):
                i['status'] = 'interrupted'
            return i
        except Exception as e:
            log(f'Skipped unreadable job file {f}: {str(e)[:80]}')
            return None
    if info_files:
        with ThreadPoolExecutor(max_workers=min(8, len(info_files))) as lpool:
            for i in lpool.map(_load_one, info_files):
                if i and i.get('id'):
                    with JOBS_LOCK:
                        if i['id'] not in JOBS:
                            JOBS[i['id']] = i
    log(f'{len(JOBS)} earlier jobs loaded')



# ---------- jobs & crawler with circuit breaker ----------
def now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def job_set(info, **kw):
    with JOBS_LOCK:
        if 'status' in kw:
            cur = info.get('status')
            nxt = kw['status']
            allowed = JOB_TRANSITIONS.get(cur)
            if cur and allowed and nxt != cur and nxt not in allowed:
                log(f'Job {info.get("id", "?")} ignored invalid transition {cur} -> {nxt}')
                kw = {k: v for k, v in kw.items() if k != 'status'}
        prev_st = info.get('status')
        info.update(kw)
        new_st = info.get('status')
    sse_notify()
    if 'status' in kw and new_st != prev_st and new_st in ('completed', 'blocked', 'error', 'cancelled'):
        PROM.inc('webdata_jobs_terminal_total', labels={'status': str(new_st)})
        emit_telemetry('job_status', job_id=info.get('id'), status=new_st, site=info.get('site'), done=info.get('done', 0))
        emit_webhook(f'job_{new_st}', f'Job {info.get("id")} {new_st}', f'{info.get("site")} · done={info.get("done", 0)}')


def job_snapshot(info):
    with JOBS_LOCK:
        return dict(info)


def new_job(site, limit, fast, render, urls=None):
    canon = root_of(site)
    if not canon:
        raise ValueError(f'Invalid website URL: {site}')
    with JOBS_LOCK:
        day = now().strftime('%d%m%Y')
        n = max([int(k.split('/')[1]) for k in JOBS if k.startswith(day + '/')], default=0) + 1
        jid = f'{day}/{n}'
        JOBS[jid] = {
            'id': jid,
            'site': canon,
            'status': 'queued',
            'step': 'waiting',
            'route': '',
            'limit': limit,
            'fast': fast,
            'render': render,
            'created': now().isoformat(timespec='seconds'),
            'done': 0,
            'failed': 0,
            'skipped': 0,
            'queued': 0,
            'bytes': 0,
            'parts': 0,
            'ppm': 0.0,
            'message': '',
        }
        snap = dict(JOBS[jid])
    payload = {jid + '/info.json': json.dumps(snap, indent=1)}
    if urls:
        payload[jid + '/selection.json'] = json.dumps(urls)
    try:
        commit(payload, 'new job ' + jid)
    except Exception:
        with JOBS_LOCK:
            JOBS.pop(jid, None)
        raise
    start(jid)
    return jid


def start(jid):
    with JOBS_LOCK:
        if jid in THREADS and THREADS[jid].is_alive():
            return
        if jid not in JOBS or JOBS[jid]['status'] == 'completed':
            return
        CANCEL[jid] = threading.Event()
        ASK_GAVE_UP.clear()
        JOBS[jid].update(status='queued', message='')
        THREADS[jid] = threading.Thread(target=run_job, args=(jid,), daemon=True)
        THREADS[jid].start()


def run_job(jid):
    with JOBS_LOCK:
        info = JOBS[jid]
        stop = CANCEL[jid]
    try:
        with tasks.bound(stop, jid), tasks.holding(SLOTS):
            crawl(jid, info, stop)
    except tasks.Cancelled:
        # stopped before there was anything to build (while waiting, or checking the site)
        job_set(info, status='cancelled', message='Cancelled — tap Resume to continue')
        try:
            commit({jid + '/info.json': json.dumps(job_snapshot(info), indent=1)}, 'cancelled ' + jid)
        except Exception as e:
            log(f'{jid} could not save: {str(e)[:120]}')
    except Exception as e:
            msg = f'{type(e).__name__}: {str(e)[:200]}'
            job_set(info, status='error', message=msg)
            log(f'{jid} {msg}')
            try:
                commit({jid + '/info.json': json.dumps(job_snapshot(info), indent=1)}, 'error ' + jid)
            except Exception:
                pass
    finally:
        release_browsers()


def crawl(jid, info, stop):
    root = info['site']
    fast = info['fast']
    render = info.get('render', 'auto')
    ck = jid + '/checkpoints/'

    job_set(info, status='running', step='1 Load progress')
    recs = {}
    old_pend = {}
    have = files_list(force=True)
    parts = 0

    _part_re = re.compile(r'part-(\d+)\.jsonl(?:\.zst)?$')
    part_files = []
    for f in sorted(have):
        if f.startswith(ck + 'part-'):
            pm = _part_re.search(f)
            if pm:
                parts = max(parts, int(pm.group(1)))
                part_files.append(f)
    if part_files:
        def _load_part(pf):
            if pf.endswith('.zst') and not HAS_ZSTD:
                raise RuntimeError('This job has zstd checkpoints: install the zstandard package to resume')
            raw_b = safe_decompress(read(pf), max_bytes=256_000_000, max_ratio=1000)
            out_recs = []
            for line in raw_b.decode('utf-8', 'replace').split(NL):
                if line.strip():
                    out_recs.append(json.loads(line))
            return out_recs
        with ThreadPoolExecutor(max_workers=min(8, len(part_files))) as rpool:
            for batch_recs in rpool.map(_load_part, part_files):
                for r in batch_recs:
                    recs[r['url']] = r
    if ck + 'state.json' in have:
        st_data = json.loads(read(ck + 'state.json'))
        raw_q = st_data.get('queue', [])
        if isinstance(raw_q, dict):
            old_pend = raw_q
        elif isinstance(raw_q, list):
            old_pend = {u: {} for u in raw_q}

    def sync_counts():
        job_set(
            info,
            parts=parts,
            done=sum(r.get('status') == 'done' for r in recs.values()),
            failed=sum(r.get('status') == 'failed' for r in recs.values()),
            skipped=sum(r.get('status') == 'skipped' for r in recs.values()),
        )

    sync_counts()
    job_set(info, step='2 Check site')
    pr = probe(root, render=render)
    job_set(info, route=pr['route'])
    if not pr['ok']:
        job_set(
            info,
            status='blocked' if 'blocked' in pr['route'] else 'error',
            message=pr['error'] or pr['route'],
        )
        commit({jid + '/info.json': json.dumps(job_snapshot(info), indent=1)}, 'stopped ' + jid)
        return

    root = pr['root']
    if pr['browser'] and render == 'auto':
        render = 'always'
    job_set(info, site=root, render=render, step='3 Find URLs')

    queue = deque()
    pend = {}
    seen = {u for u, r in recs.items() if r.get('status') != 'failed'}
    files = {}
    new = []
    quick = fast and pr['route'] not in ('sitemap/crawl',)

    _cluster_counts = {}

    def push(u, meta=None, listed=False):
        norm = normalize_url(root, u)
        if not norm or not same_site(norm, root) or norm in seen or len(norm) > 500:
            return
        if re.search(r'replytocom=|share=|/wp-admin|[.](jpg|jpeg|png|gif|webp|css|js|zip|mp4|mp3)$', norm, re.I):
            return
        # Spider-trap guard for followed links only; sitemap and feed URLs are always kept.
        if not listed and category(norm) == 'pages':
            ckey = url_cluster_key(norm)
            many_params = len(ckey[2]) >= 3
            if '{N}' in ckey[1] or '{UUID}' in ckey[1] or many_params:
                if _cluster_counts.get(ckey, 0) >= (20 if many_params else 2000):
                    return
                _cluster_counts[ckey] = _cluster_counts.get(ckey, 0) + 1
        seen.add(norm)
        queue.append(norm)
        pend[norm] = meta or {}
        prewarm_dns((norm,))

    picked = jid + '/selection.json' in have
    if picked:
        quick = True
        for u in json.loads(read(jid + '/selection.json')):
            norm = normalize_url(root, u)
            if norm and norm not in seen:
                seen.add(norm)
                queue.append(norm)
                pend[norm] = {}
        for u, meta in api_seeds(root, pr['route'], stop, max_items=info['limit'] * 2, feeds=pr.get('feeds')):
            if u in pend:
                pend[u] = meta
    else:
        # Keep feed details for items beyond this run's limit, so Resume still knows titles and dates.
        seeds = api_seeds(root, pr['route'], stop, max_items=max(info['limit'], 1000), feeds=pr.get('feeds'))
        for i, (u, meta) in enumerate(seeds):
            if i >= info['limit']:
                meta = {k: v for k, v in meta.items() if k != 'content'}
            push(u, meta, listed=True)
        for u, meta in old_pend.items():
            push(u, meta)
        if not quick:
            maps = sitemap(root, stop)
            if maps:
                files[jid + '/data/sitemap.txt'] = NL.join(maps)
            for u in maps:
                push(u, listed=True)
            push(root + '/', listed=True)

    job_set(info, queued=len(pend))

    ckpt_pool = ThreadPoolExecutor(max_workers=1)
    ckpt_fut = [None]

    def flush_checkpoint():
        if ckpt_fut[0] is not None:
            ckpt_fut[0].result()
            ckpt_fut[0] = None

    def checkpoint(sync=False):
        nonlocal parts
        if not new and not files:
            if sync:
                flush_checkpoint()
            return
        flush_checkpoint()
        if new:
            parts += 1
            payload_b = ''.join(json.dumps(r, ensure_ascii=False) + NL for r in new).encode('utf-8')
            comp_b, ext_z = maybe_zstd_compress(payload_b)
            files[f'{ck}part-{parts:06d}.jsonl{ext_z}'] = comp_b
            files[ck + 'manifest.json'] = json.dumps({'parts': parts, 'updated': now().isoformat(timespec='seconds'), 'compression': 'zstd' if ext_z else 'none'})
        job_set(info, parts=parts, updated=now().isoformat(timespec='seconds'), queued=len(pend))
        files[ck + 'state.json'] = json.dumps({'queue': dict(pend)}, ensure_ascii=False)
        files[jid + '/info.json'] = json.dumps(job_snapshot(info), indent=1)
        batch_snap = dict(files)
        part_no = parts
        done_no = info['done']
        files.clear()
        new.clear()

        def _do_commit():
            commit(batch_snap, f'checkpoint {jid} #{part_no}')
            log(f'{jid} checkpoint {part_no}: done {done_no}')

        if sync:
            _do_commit()
        else:
            ckpt_fut[0] = ckpt_pool.submit(_do_commit)

    job_set(info, step='4 Download')
    count = 0
    processed_this_run = 0
    t_start = time.time()
    running = {}
    last = time.time()
    # With "wait for me" on, three refusals in a row mean nobody is there to pass the check. Without it,
    # refused pages are simply skipped until it is clear that the whole site is closed.
    give_up = 3 if CFG.get('challenge_ask') else 15
    size = 0
    consecutive_blocks = 0
    refused = {}  # kept for Resume if the site turns out to be blocking
    recent_outcomes = deque(maxlen=10)
    blocked_msg = ''

    try:
        with tasks.TaskPool(CFG['workers']) as pool:
            while (queue or running) and not stop.is_set():
                while (
                    queue
                    and len(running) < GOVERNOR.http_limit(CFG['workers'])
                    and count < info['limit']
                    and not stop.is_set()
                    and not blocked_msg
                ):
                    u = queue.popleft()
                    running[pool.submit(process, u, pend.get(u, {}), fast, render)] = u
                    count += 1
                if not running:
                    break
                ready, _ = wait(running, timeout=0.3, return_when=FIRST_COMPLETED)
                for f in ready:
                    u = running.pop(f)
                    try:
                        rec, data, links, ext = f.result()
                        consecutive_blocks = 0
                        recent_outcomes.append(False)
                    except tasks.Cancelled:
                        continue  # stays in the queue for Resume
                    except KillSwitchTripped as e:
                        blocked_msg = str(e)
                        continue
                    except Blocked as e:
                        consecutive_blocks += 1
                        recent_outcomes.append(True)
                        prev_status = recs.get(u, {}).get('status')
                        refused[u] = pend.get(u, {})
                        brec = {'url': u, 'status': 'failed', 'kind': 'pages', 'why': f'blocked: {str(e)[:120]}'}
                        recs[u] = brec
                        new.append(brec)
                        pend.pop(u, None)
                        with JOBS_LOCK:
                            if prev_status in ('done', 'failed', 'skipped'):
                                info[prev_status] = max(0, info[prev_status] - 1)
                            info['failed'] += 1
                            info['queued'] = len(pend)
                        if consecutive_blocks >= give_up or (give_up == 3 and len(recent_outcomes) >= 10 and sum(recent_outcomes) >= 6):
                            blocked_msg = ('The site is blocking automated downloads. Tap "Open site", pass its check, '
                                           f'then Resume. ({consecutive_blocks} in a row: {str(e)[:120]})')
                        continue
                    if not quick:
                        for l in links:
                            push(l)
                    if data is not None:
                        h = hashlib.sha256(u.encode('utf-8')).hexdigest()
                        rec['file'] = f'data/{rec["kind"]}/{h[:2]}/{h[:32]}{ext}'
                        rec['sha256'] = hashlib.sha256(data).hexdigest()
                        dom = rec.pop('_dom', None)
                        if dom:
                            files[f'{jid}/{rec["file"]}.rendered.html'] = dom
                            size += len(dom.encode('utf-8'))
                        files[f'{jid}/{rec["file"]}'] = data
                        with JOBS_LOCK:
                            info['bytes'] += len(data)
                        size += len(data)
                    prev_status = recs.get(u, {}).get('status')
                    recs[u] = rec
                    new.append(rec)
                    pend.pop(u, None)
                    processed_this_run += 1
                    elapsed_min = max((time.time() - t_start) / 60.0, 1 / 60.0)
                    with JOBS_LOCK:
                        if prev_status in ('done', 'failed', 'skipped'):
                            info[prev_status] = max(0, info[prev_status] - 1)
                        info[rec['status']] += 1
                        info['queued'] = len(pend)
                        info['ppm'] = round(processed_this_run / elapsed_min, 1)

                if shutil.disk_usage(os.path.expanduser('~')).free < 2_000_000_000:
                    stop.set()
                    log('Low disk space, stopping safely')
                if (new and ram() > 85) or len(new) >= 500 or size > 100_000_000 or (new and time.time() - last > 45):
                    checkpoint()
                    last = time.time()
                    size = 0

        if stop.is_set():
            abort_task(jid)
        elif refused and not blocked_msg and not processed_this_run:
            blocked_msg = ('The site refused every page. Tap "Open site", pass its check, then Resume.')
        if blocked_msg:
            for u, meta in refused.items():
                pend.setdefault(u, meta)
            files[ck + 'state.json'] = ''  # the checkpoint below writes the queue, with these back in it
        sync_counts()
        with tasks.bound(None):  # saving what was collected is not cancelled by the Stop
            checkpoint(sync=True)
    finally:
        ckpt_pool.shutdown(wait=True)
    with tasks.bound(None):
        _finish_job(jid, info, stop, recs, pend, blocked_msg, ck, len(refused))


def _finish_job(jid, info, stop, recs, pend, blocked_msg, ck, skipped_blocked=0):
    job_set(info, step='Stopping - saving what was collected' if stop.is_set() else '5 Build final files')
    left = bool(pend or blocked_msg or stop.is_set())
    final = outputs(jid, info, recs)
    if left:
        if stop.is_set():
            job_set(info, status='cancelled', message='Cancelled — tap Resume to continue')
        elif blocked_msg:
            job_set(info, status='blocked', message=blocked_msg)
        else:
            job_set(info, status='paused', message='Limit reached — tap Resume to continue')
    else:
        job_set(info, status='completed', step='done',
                message=f'{skipped_blocked} pages were skipped: the site asked for a check' if skipped_blocked else '')
    final[jid + '/info.json'] = json.dumps(job_snapshot(info), indent=1)
    try:
        commit(final, f'{info["status"]} {jid}', delete=None if left else ck, attempts=1 if stop.is_set() else 5)
    except Exception:
        job_set(info, status='error')
        raise
    log(f'{jid} {info["status"]}')


# ---------- story extractor (bulk URL lists) ----------
BULK = {'state': 'idle'}
BULK_ROWS, BULK_STOP, BULK_LOCK = [], threading.Event(), threading.Lock()
BULK_ITEMS, BULK_PAGES, BULK_HASHES, BULK_SEEN = {}, [], set(), set()
BULK_ROWS_SAVED = [0]
MAX_BULK_ITEMS = 300_000
_STORY_SEL = '[itemprop=articleBody], .entry-content, .post-content, .story-content, .article-content, .td-post-content, .post-body, article'
_JUNK = re.compile(r'share|related|comment|sidebar|advert|breadcrumb|pagination|newsletter|popup|menu|author-box', re.I)


def bulk_urls(text, upto=0):
    text = text.replace('{n}', '__N__').replace(chr(92) + '/', '/')
    out = {}
    for u in re.findall(r'(?:https?://(?:\d{1,3}\.){3}\d{1,3}|(?:https?://)?(?:[\w-]+\.)+[a-z]{2,})(?::\d+)?(?:/[^\s"\'<>,\[\]{}|]*)?', text, re.I):
        if not u.lower().startswith('http'):
            if '/' not in u and u.lower().endswith(('.txt', '.csv', '.json')):
                continue
            u = 'https://' + u
        cut = u.find('/', u.find('//') + 2)
        head, tail = (u, '') if cut < 0 else (u[:cut], u[cut:])
        m = re.search(r'__N__', tail) or (re.search(r'\d+(?=\D*$)', tail) if upto else None)
        if m and upto:
            first = 1 if m[0] == '__N__' else int(m[0])
            for i in range(first, min(upto, first + 100_000) + 1):
                out[head + tail[:m.start()] + str(i) + tail[m.end():]] = 1
        else:
            out[u] = 1
        if len(out) >= MAX_BULK_ITEMS:
            break
    return list(out)


def bulk_story(html, url):
    soup = BeautifulSoup(html, BS4_PARSER)

    def meta(*names):
        for n in names:
            t = soup.find('meta', attrs={'property': n}) or soup.find('meta', attrs={'name': n})
            if t and t.get('content'):
                return t['content'].strip()
        return ''
    h1 = soup.find('h1')
    title = (h1.get_text(' ', strip=True) if h1 else '') or meta('og:title') or (soup.title.get_text(strip=True) if soup.title else '')
    when = meta('article:published_time', 'datePublished', 'date')
    if not when:
        t = soup.find('time', attrs={'datetime': True})
        m = re.search(rb'"datePublished"\s*:\s*"([^"]+)"', html)
        when = t['datetime'] if t else (m[1].decode('utf-8', 'ignore') if m else '')
    info = {'title': title, 'subtitle': meta('og:description', 'description'), 'published': when,
            'author': meta('author', 'article:author'), 'site': meta('og:site_name') or urlparse(url).netloc, 'url': url}
    for t in soup(['script', 'style', 'noscript', 'nav', 'aside', 'footer', 'form', 'iframe', 'button']):
        t.decompose()
    total = len(soup.get_text()) or 1
    for t in soup.find_all(True):
        if not t.decomposed and t.name not in ('html', 'body') and _JUNK.search(' '.join(t.get('class') or []) + ' ' + (t.get('id') or '')):
            if len(t.get_text()) < total * 0.4:
                t.decompose()
    for br in soup.find_all('br'):
        br.replace_with(NL)
    for t in soup.find_all(['p', 'div', 'li', 'h1', 'h2', 'h3', 'h4', 'blockquote', 'tr']):
        t.insert_before(NL)
        t.append(NL)
    found = soup.select(_STORY_SEL)
    box = max(found, key=lambda t: len(t.get_text())) if found else None
    if box is None or len(box.get_text().split()) < 40:
        by_parent = {}
        for p in soup.find_all('p'):
            by_parent.setdefault(id(p.parent), [p.parent, 0])[1] += len(p.get_text())
        box = max(by_parent.values(), key=lambda v: v[1])[0] if by_parent else (soup.body or soup)
    lines = (' '.join(x.split()) for x in box.get_text().split(NL))
    text = (NL + NL).join(x for x in lines if x and x != title)
    linked = sum(len(a.get_text(strip=True)) for a in box.find_all('a'))
    mostly_links = linked > len(text) * 0.5
    if trafilatura and (len(text.split()) < 120 or mostly_links):
        try:
            other = trafilatura.extract(html, include_comments=False, favor_recall=True) or ''
        except Exception:
            other = ''
        lines = [' '.join(x.split()) for x in other.split(NL)]
        other = (NL + NL).join(x for x in lines if x and x != title)
        if len(other.split()) > max(len(text.split()) * 1.3, 40) and not mostly_links:
            text = other
    return info, text, mostly_links


# Addresses that are never a story, whatever links to them.
_NOT_STORY = re.compile(r'/(page|category|categories|tag|tags|author|authors|login|log-in|signin|sign-in|signup|sign-up|register|contact|contact-us|'
                        r'about|about-us|privacy|privacy-policy|terms|disclaimer|dmca|search|cart|checkout|account|feed|wp-admin|wp-login\.php)(/|\?|$)'
                        r'|[?&](page|replytocom|share)=|\.(jpe?g|png|gif|webp|avif|svg|css|js|zip|mp3|mp4|pdf)($|\?)', re.I)
_SIDE_CLASS = re.compile(r'^(sidebar|side-bar|widget-area|menu|main-menu|nav|navbar|navigation|breadcrumbs?|comments?|comment-list|comment-respond|'
                         r'site-footer|footer|related|related-posts|yarpp-related|jp-relatedposts|share|social)$', re.I)


def _drop_side_areas(soup):
    for t in soup(['nav', 'aside', 'footer', 'script', 'style']):
        t.decompose()
    for t in soup.find_all(True):
        if t.decomposed or t.name in ('html', 'body', 'main', 'article'):
            continue
        names = list(t.get('class') or []) + [t.get('id') or '']
        if any(_SIDE_CLASS.match(n) for n in names if n):
            t.decompose()


def _shape(u):
    """Addresses of the same kind have the same shape: /story/12-a-title and /story/98-another."""
    parts = [x for x in urlparse(u).path.split('/') if x]
    if not parts:
        return ''
    last = parts[-1]
    end = 'n' if re.fullmatch(r'\d+(\.html?)?', last) else 'slug' if len(last) >= 8 and ('-' in last or '_' in last or '%' in last or re.search(r'\d', last)) else 'word'
    head = '/'.join('n' if x.isdigit() else x for x in parts[:-1])
    return f'{len(parts)}|{head}|{end}|{"q" if urlparse(u).query else ""}'


class _Links(dict):
    prose = 0  # words of the longest run of text on the page that belongs to no story card


def bulk_links(soup, url):
    """Story links on a list page, each with the details shown on its card."""
    _drop_side_areas(soup)
    more = re.compile(r'read\s*(more|full|now|story)|full\s*story|continue reading|पढ़|पूरी कहानी|आगे पढ', re.I)
    anchors = {}

    def address(a):
        u = urljoin(url, a.get('href') or '').split('#')[0]
        p = urlparse(u)
        good = p.scheme in ('http', 'https') and u.rstrip('/') != url.rstrip('/') and (p.path.strip('/') or p.query) \
            and not _NOT_STORY.search(u)
        return u if good else ''

    every = soup.find_all('a', href=True)
    picked = soup.select('h1 a, h2 a, h3 a, h4 a, h5 a, a[rel~=bookmark]')
    picked += [a for a in every if a.find(['h1', 'h2', 'h3', 'h4', 'h5']) or more.search(a.get_text(' ', strip=True))]
    for a in picked:
        u = address(a)
        if u:
            anchors.setdefault(u, a)
    # Many sites mark story cards with nothing but a plain link: take the largest family of similar addresses.
    families = {}
    for a in every:
        u = address(a)
        if u and _bulk_host(u) == _bulk_host(url):
            shape = _shape(u)
            if shape:
                families.setdefault(shape, {}).setdefault(u, a)

    def weight(item):
        shape, links = item
        words = sum(len(a.get_text(' ', strip=True)) for a in links.values()) / len(links)
        kind = 1.0 if '|slug|' in shape or '|n|' in shape else 0.35
        return len(links) * min(words, 60) * kind
    if families:
        shape, family = max(families.items(), key=weight)
        specific = '|slug|' in shape or '|n|' in shape
        if len(family) >= (4 if specific else 8) and len(family) >= 2 * len(anchors.keys() & family.keys()) + 2 \
                and len(family) > len(anchors) // 2:
            for u, a in family.items():
                anchors.setdefault(u, a)
    if len(anchors) < 3:
        for a in every:
            u = address(a)
            if u and len(urlparse(u).path.rstrip('/').split('/')[-1]) >= 15:
                anchors.setdefault(u, a)

    out, cards = _Links(), []
    for u, a in anchors.items():
        card = a
        while card.parent is not None and card.parent.name not in ('body', 'html', '[document]'):
            inside = {urljoin(url, x.get('href') or '').split('#')[0] for x in card.parent.find_all('a')}
            if len(inside & anchors.keys()) > 1:
                break
            card = card.parent
        cards.append(card)

        def text(selector):
            t = card.select_one(selector)
            return t.get_text(' ', strip=True) if t else ''
        stamp = card.find('time')
        link_text = a.get_text(' ', strip=True)
        if more.fullmatch(link_text) or len(link_text) < 2:
            link_text = a.get('title') or ''
        out[u] = {'title': text('h1, h2, h3, h4, h5') or link_text, 'subtitle': text('p')[:300],
                  'published': (stamp.get('datetime') or stamp.get_text(strip=True)) if stamp else text('.date, .entry-date, .post-date'),
                  'author': text('[rel~=author], .author, .byline')}
    inside_cards = {id(p) for card in cards for p in card.find_all('p')}
    runs = {}
    for p in soup.find_all('p'):
        if id(p) not in inside_cards:
            runs[id(p.parent)] = runs.get(id(p.parent), 0) + len(p.get_text().split())
    out.prose = max(runs.values(), default=0)
    return out


_NEXT_TEXT = re.compile(r'(?:next(?:\s+page)?|older(?:\s+(?:posts|entries|stories))?|more\s+(?:posts|stories)|load\s+next|'
                        r'अगला(?:\s+(?:पेज|पृष्ठ))?|अगली|अगले\s+(?:पेज|पृष्ठ)|पुरानी\s+पोस्ट)?\s*(?:[»›→>]{1,2})?', re.I)
_NEXT_CLASS = re.compile(r'(^|[-_])(next|nextpostslink|nextpage|blog-pager-older-link|older)($|[-_])', re.I)
_PAGE_NO = re.compile(r'(?:/page[/-]|[?&](?:page|paged|p|pg|page_no)=)(\d+)', re.I)


def bulk_next(soup, url):
    """The address of the following page of a list, or ''."""
    here = url.split('#')[0]

    def use(href):
        u = urljoin(url, href or '').split('#')[0]
        return u if u and u != here and urlparse(u).scheme in ('http', 'https') else ''

    for t in soup.find_all(['link', 'a'], href=True):
        if 'next' in (t.get('rel') or []) and use(t['href']):
            return use(t['href'])
    anchors = soup.find_all('a', href=True)
    for a in anchors:
        text = a.get_text(' ', strip=True)
        if text and _NEXT_TEXT.fullmatch(text) and use(a['href']):
            return use(a['href'])
    for a in anchors:
        label = ' '.join([a.get('aria-label') or '', a.get('title') or ''])
        parent = a.parent.get('class') or [] if a.parent is not None else []
        classed = any(_NEXT_CLASS.search(c) for c in list(a.get('class') or []) + list(parent))
        if (classed or re.search(r'\bnext(\s+page)?\b|अगला', label, re.I)) \
                and not re.search(r'\b(post|story|article|slide|image|photo)\b', label, re.I) and use(a['href']):
            return use(a['href'])
    # Numbered pages only: 1 2 3 4, with no "next" at all.
    m = _PAGE_NO.search(here)
    current = int(m[1]) if m else 1
    marked = soup.select_one('[aria-current=page], .pagination .active, .pagination .current, .page-numbers.current, .nav-links .current, li.active > a, li.active > span')
    if marked is not None and marked.get_text(strip=True).isdigit():
        current = int(marked.get_text(strip=True))
    for a in anchors:
        u = use(a['href'])
        if u and a.get_text(strip=True) == str(current + 1) and _bulk_host(u) == _bulk_host(url):
            found = _PAGE_NO.search(u)
            if marked is not None or (found and int(found[1]) == current + 1):
                return u
    return ''


def next_pattern(url, nxt):
    """When nxt is simply the following number of the same list, returns (before, number, after, step),
    so that the pages after it can be fetched at the same time instead of one after another."""
    a, b = re.split(r'(\d+)', url), re.split(r'(\d+)', nxt)
    if len(a) == len(b):
        changed = [i for i in range(len(a)) if a[i] != b[i]]
        if len(changed) == 1 and changed[0] % 2 == 1:
            i = changed[0]
            step = int(b[i]) - int(a[i])
            if 0 < step <= 100:
                return ''.join(b[:i]), int(b[i]), ''.join(b[i + 1:]), step
    # Page 1 usually has no number at all: .../stories -> .../stories/page/2
    m = re.search(r'((?:/page/|[?&](?:page|paged|p|pg)=))(2)(?=/?$|[/&])', nxt, re.I)
    if m and not re.search(r'(?:/page/|[?&](?:page|paged|p|pg)=)\d', url, re.I):
        return nxt[:m.start(2)], 2, nxt[m.end(2):], 1
    return None


class _Pager:
    """Predicts the list pages ahead and notices where the list ends."""

    def __init__(self, lists, window):
        self.lists, self.window = lists, window
        self.guessed = {}   # address -> (series, number), queued before any page linked to it
        self.linked = set()  # addresses some page really linked to
        self.queued = {}    # series -> highest number queued
        self.end = {}       # series -> first number known to be past the end

    def follow(self, url, nxt, productive):
        self.linked.add(nxt)
        pattern = next_pattern(url, nxt)
        if pattern:
            before, number, after, step = pattern
            if number >= self.end.get((before, after), 10 ** 9):
                # a real link past the supposed end: the earlier miss was a passing error
                del self.end[(before, after)]
                self.queued[(before, after)] = number
        if nxt not in BULK_SEEN and _bulk_host(nxt) == _bulk_host(url) and len(BULK_SEEN) < MAX_BULK_ITEMS:
            BULK_SEEN.add(nxt)
            self.lists.append(nxt)
        if not pattern or not productive or _bulk_host(nxt) != _bulk_host(url):
            return
        before, number, after, step = pattern
        series = (before, after)
        top = max(self.queued.get(series, number), number)
        while top + step <= number + step * self.window and top + step < self.end.get(series, 10 ** 9):
            top += step
            guess = f'{before}{top}{after}'
            if guess not in BULK_SEEN:
                BULK_SEEN.add(guess)
                self.guessed[guess] = (series, top)
                self.lists.append(guess)
        self.queued[series] = top

    def past_end(self, url):
        """True when url was only a guess that turned out not to exist; it then leaves no trace."""
        if url not in self.guessed or url in self.linked:
            return False
        series, number = self.guessed.pop(url)
        self.end[series] = min(number, self.end.get(series, 10 ** 9))
        BULK_SEEN.discard(url)
        return True

    def skip(self, url):
        """A queued guess beyond a known end is not worth a request."""
        if url in self.guessed and url not in self.linked:
            series, number = self.guessed[url]
            if number >= self.end.get(series, 10 ** 9):
                BULK_SEEN.discard(url)
                del self.guessed[url]
                return True
        return False

    def forget_unconfirmed(self, urls):
        for url in urls:
            if url in self.guessed and url not in self.linked:
                BULK_SEEN.discard(url)


def _bulk_host(u):
    return urlparse(u).netloc.lower().removeprefix('www.')


def _bulk_item(url, list_url='', status='pending', **info):
    row = {'url': url, 'list_url': list_url, 'status': status, 'title': '', 'subtitle': '', 'published': '', 'author': '', 'words': 0, 'error': ''}
    row.update({k: v for k, v in info.items() if k in row and v})
    return row


def _bulk_save(kind, html, opt=None):
    if opt and opt.get('no_html'):
        return
    with BULK_LOCK:
        BULK['files'] = BULK.get('files', 0) + 1
        num = BULK['files']
        BULK['bytes'] = BULK.get('bytes', 0) + len(html)
        target = os.path.join(BULK['dir'], f'{kind}_{num:06d}.html')
    with open(target, 'wb') as f:
        f.write(html)


def _bulk_fail(url, e):
    with BULK_LOCK:
        BULK['errors'] = (BULK.get('errors', []) + [f'{url}: {str(e)[:120]}'])[-8:]


def _bulk_fetch(url, opt):
    prev_burst = getattr(THREAD_LOCAL, 'burst', False)
    prev_warm = getattr(THREAD_LOCAL, 'warming', False)
    if opt.get('render') == 'fast_grab' or (opt.get('kind') == 'story' and not float(CFG.get('delay') or 0)):
        THREAD_LOCAL.burst = True
        if opt.get('render') in ('fast_grab', 'off'):
            THREAD_LOCAL.warming = True
    try:
        html, final, _, code, *_ = smart_fetch_html(url, opt['render'])
    finally:
        THREAD_LOCAL.burst = prev_burst
        THREAD_LOCAL.warming = prev_warm
    if code and code >= 400:
        raise RuntimeError(f'HTTP {code}')
    return html, final or url


# These two run in the worker threads, so downloading and reading pages both happen in parallel.
def _read_list(url, html, final, opt):
    soup = BeautifulSoup(html, BS4_PARSER)
    page = {'html': html, 'final': final, 'story': None,
            'next': bulk_next(soup, final) if opt['follow'] else ''}
    page['links'] = {} if opt['kind'] == 'story' else bulk_links(soup, final)
    page['is_list'] = opt['kind'] == 'list'
    if not page['is_list'] and len(page['links']) >= 3:
        # A list is short on text of its own; long excerpts sit inside the cards and do not count.
        _, text, mostly_links = bulk_story(html, final)
        page['is_list'] = mostly_links or len(text.split()) < 250 or page['links'].prose < 150
    if not page['is_list'] and opt['extract'] and not opt['links_only']:
        page['story'] = bulk_story(html, final)
    return page


def _could_render(html, opt):
    """True when running the page's scripts might bring out what the download did not contain."""
    return opt['render'] in ('auto', 'always') and b'<script' in html and host.has_browser()


def _full_render(url):
    try:
        html, final, *_ = smart_fetch_html(url, 'full')
        return html, final or url
    except KillSwitchTripped:
        raise
    except Exception as e:
        log(f'Rendering did not help for {url}: {str(e)[:80]}')
        return None, url


def _scan_list(url, opt):
    html, final = _bulk_fetch(url, opt)
    page = _read_list(url, html, final, opt)
    empty = not page['links'] and len(bulk_story(html, final)[1].split()) < opt['min_words']
    if empty and _could_render(html, opt):
        rendered, landed = _full_render(url)
        if rendered:
            page = _read_list(url, rendered, landed, opt)
    if opt.get('no_html') and page['is_list']:
        page['html'] = b''
    return page


def _fetch_story(url, opt):
    html, final = _bulk_fetch(url, opt)
    if not opt['extract']:
        return html, final, None
    story = bulk_story(html, final)
    if len(story[1].split()) < opt['min_words'] and _could_render(html, opt):
        rendered, landed = _full_render(url)
        if rendered:
            again = bulk_story(rendered, landed)
            if len(again[1].split()) > len(story[1].split()):
                html, final, story = rendered, landed, again
    if opt.get('no_html'):
        # Discard raw HTML immediately on the worker thread so memory stays minimal.
        html = b''
    return html, final, story


def _bulk_set_status(item, new_status):
    old_status = item.get('status')
    if old_status == new_status:
        return
    item['status'] = new_status
    counts = BULK.get('counts')
    if counts is not None:
        if old_status in counts:
            counts[old_status] = max(0, counts[old_status] - 1)
        if new_status in counts:
            counts[new_status] = counts.get(new_status, 0) + 1


def _bulk_story_done(item, html, story, opt):
    if html and not opt.get('no_html'):
        _bulk_save('story', html, opt)
    if story is None:
        with BULK_LOCK:
            _bulk_set_status(item, 'done')
        return
    info, text, _ = story
    for k in ('title', 'subtitle', 'published', 'author'):
        info[k] = info[k] or item[k]
        item[k] = info[k]
    words = item['words'] = len(text.split())
    digest = hashlib.sha512(' '.join(unicodedata.normalize('NFKC', text).casefold().split()).encode()).hexdigest()
    chars = len(text)
    tokens = estimate_tokens(text)
    text_bytes = len(text.encode('utf-8')) if opt.get('no_html') else 0
    with BULK_LOCK:
        if words < opt['min_words']:
            _bulk_set_status(item, 'skipped')
        elif digest in BULK_HASHES:
            _bulk_set_status(item, 'duplicate')
        else:
            BULK_HASHES.add(digest)
            _bulk_set_status(item, 'done')
            row = dict(info, list_url=item['list_url'], text=text, words=words, characters=chars, tokens=tokens, sha512=digest)
            BULK_ROWS.append(row)
            BULK['words_total'] = BULK.get('words_total', 0) + words
            BULK['chars_total'] = BULK.get('chars_total', 0) + chars
            BULK['tokens_total'] = BULK.get('tokens_total', 0) + tokens
            if opt.get('no_html'):
                BULK['bytes'] = BULK.get('bytes', 0) + text_bytes


def _bulk_persist():
    """Saves running extraction progress without holding BULK_LOCK during disk I/O."""
    with BULK_LOCK:
        target_dir = BULK.get('dir')
        if not target_dir:
            return
        fresh = list(BULK_ROWS[BULK_ROWS_SAVED[0]:])
        saved_count = len(fresh)
        bulk_copy = dict(BULK)
        if 'counts' in BULK:
            bulk_copy['counts'] = dict(BULK['counts'])
        data = {
            'bulk': bulk_copy,
            'pages': list(BULK_PAGES),
            'items': dict(BULK_ITEMS),
            'hashes': list(BULK_HASHES),
            'seen': list(BULK_SEEN),
        }
    try:
        if fresh:
            with open(os.path.join(target_dir, 'rows.jsonl'), 'a', encoding='utf-8') as f:
                for row in fresh:
                    f.write(json.dumps(row) + NL)
            with BULK_LOCK:
                BULK_ROWS_SAVED[0] += saved_count
        tmp = os.path.join(target_dir, 'state.tmp')
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp, os.path.join(target_dir, 'state.json'))
    except (OSError, TypeError, ValueError, RuntimeError) as e:
        log(f'Could not save extraction progress: {str(e)[:80]}')


def bulk_restore():
    try:
        with open(os.path.join(BULK_DIR, 'state.json'), encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    rows = data.get('rows') or []
    try:
        with open(os.path.join(BULK_DIR, 'rows.jsonl'), encoding='utf-8') as f:
            for line in f:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass  # a line cut off when the app was killed; that story is fetched again
    except OSError:
        pass
    items = data.get('items') or {}
    counts = {k: 0 for k in ('done', 'pending', 'failed', 'skipped', 'duplicate', 'external')}
    for r in items.values():
        st = r.get('status', 'pending')
        counts[st] = counts.get(st, 0) + 1
    with BULK_LOCK:
        BULK.clear()
        BULK.update(data.get('bulk') or {}, dir=BULK_DIR)
        if BULK.get('state') == 'running':
            BULK.update(state='stopped', phase='interrupted - tap Resume to continue')
        BULK_ROWS[:] = rows
        BULK_ROWS_SAVED[0] = len(rows) if not data.get('rows') else 0
        BULK_PAGES[:] = data.get('pages') or []
        BULK_ITEMS.clear()
        BULK_ITEMS.update(items)
        BULK_HASHES.clear()
        BULK_HASHES.update(data.get('hashes') or [])
        BULK_SEEN.clear()
        BULK_SEEN.update(data.get('seen') or [])
        BULK['counts'] = counts
        BULK['words_total'] = sum(r.get('words', 0) for r in rows)
        BULK['chars_total'] = sum(r.get('characters', 0) for r in rows)
        BULK['tokens_total'] = sum(r.get('tokens', 0) for r in rows)
    return True


def bulk_run(list_urls, opt):
    """List pages and stories are downloaded side by side: stories start as soon as the first list arrives."""
    workers = max(1, int(opt['workers']))
    with BULK_LOCK:
        BULK_SEEN.update(list_urls)
        wanted = not opt['links_only']
        stories = deque(u for u, r in BULK_ITEMS.items() if r['status'] == 'pending') if wanted else deque()
    lists = deque(list_urls)
    pager = _Pager(lists, workers)
    queued = set(stories)
    running = {}
    prewarm_dns(list_urls[:1024] + list(stories)[:256])

    def add_link(link, list_url, info, status='pending'):
        with BULK_LOCK:
            item = BULK_ITEMS.get(link)
            if item is None:
                if len(BULK_ITEMS) >= MAX_BULK_ITEMS:
                    return False
                item = BULK_ITEMS[link] = _bulk_item(link, list_url, status, **info)
                counts = BULK.get('counts')
                if counts is not None:
                    counts[status] = counts.get(status, 0) + 1
        if wanted and item['status'] == 'pending' and link not in queued:
            queued.add(link)
            stories.append(link)
        return True

    def on_list(url, page, err):
        if err is not None:
            if not isinstance(err, Blocked) and pager.past_end(url):
                return
            with BULK_LOCK:
                BULK_PAGES.append({'url': url, 'status': 'failed', 'stories': 0, 'external': 0})
                if opt['kind'] == 'story':
                    existing = BULK_ITEMS.get(url)
                    if existing is None:
                        BULK_ITEMS[url] = _bulk_item(url, status='failed', error=str(err)[:200])
                        BULK['counts']['failed'] = BULK['counts'].get('failed', 0) + 1
                    else:
                        existing['error'] = str(err)[:200]
                        _bulk_set_status(existing, 'failed')
            return _bulk_fail(url, err)
        links, final = page['links'], page['final']
        with BULK_LOCK:
            new = sum(1 for link in links if link not in BULK_ITEMS)
        # A guessed address that shows nothing new (or sends us somewhere else) is past the end.
        if (not new or not page['is_list'] or urldefrag(final)[0].rstrip('/') != url.rstrip('/')) and url in pager.guessed \
                and url not in pager.linked and pager.past_end(url):
            return
        record = {'url': url, 'status': 'scanned', 'stories': 0, 'external': 0}
        with BULK_LOCK:
            BULK_PAGES.append(record)
        if page['next']:
            pager.follow(url if url in pager.guessed else final, page['next'], new > 0)
        if not page['is_list']:
            record['status'] = 'direct story'
            with BULK_LOCK:
                item = BULK_ITEMS.get(url)
                if item is None:
                    item = BULK_ITEMS[url] = _bulk_item(url)
                    BULK['counts']['pending'] = BULK['counts'].get('pending', 0) + 1
            if wanted:
                _bulk_story_done(item, page['html'], page['story'], opt)
            return
        _bulk_save('list', page['html'], opt)
        for link, info in links.items():
            outside = opt['same_domain'] and _bulk_host(link) != _bulk_host(final)
            record['external' if outside else 'stories'] += 1
            add_link(link, url, info, 'external' if outside else 'pending')

    def on_story(url, result, err):
        with BULK_LOCK:
            item = BULK_ITEMS.get(url)
        if item is None:
            return
        try:
            if err is not None:
                raise err
            html, final, story = result
            if opt['same_domain'] and item['list_url'] and _bulk_host(final) != _bulk_host(item['list_url']):
                with BULK_LOCK:
                    _bulk_set_status(item, 'external')
                return
            item['error'] = ''
            _bulk_story_done(item, html, story, opt)
        except Exception as e:
            with BULK_LOCK:
                item['error'] = str(e)[:200]
                _bulk_set_status(item, 'failed')
            _bulk_fail(url, e)

    save_at = time.monotonic() + 8
    try:
        with tasks.TaskPool(max_workers=workers) as pool:
            while True:
                tasks.check()
                listing = sum(kind == 'list' for kind, _ in running.values())
                # While stories wait, list pages take at most half of the slots.
                share = workers if not stories else max(1, workers // 2)
                while len(running) < workers:
                    if lists and listing < share:
                        url = lists.popleft()
                        if not pager.skip(url):
                            running[pool.submit(_scan_list, url, opt)] = ('list', url)
                            listing += 1
                    elif stories:
                        url = stories.popleft()
                        running[pool.submit(_fetch_story, url, opt)] = ('story', url)
                    else:
                        break
                if not running:
                    if lists or stories:
                        continue
                    break
                with BULK_LOCK:
                    BULK['phase'] = ('scanning list pages and downloading stories' if wanted and (lists or listing)
                                      else 'downloading stories' if wanted else 'collecting story links')
                    BULK['active'] = len(running)
                ready, _ = wait(running, timeout=0.25, return_when=FIRST_COMPLETED)
                for f in ready:
                    kind, url = running.pop(f)
                    try:
                        result, err = f.result(), None
                    except Exception as e:
                        result, err = None, e
                    if kind == 'list':
                        on_list(url, result, err)
                    else:
                        on_story(url, result, err)
                if ready:
                    with BULK_LOCK:
                        BULK['pages_done'] = len(BULK_PAGES)
                        BULK['pages_total'] = len(BULK_PAGES) + len(lists) + sum(k == 'list' for k, _ in running.values())
                        BULK['elapsed'] = round(time.time() - BULK['started'], 1)
                        BULK['active'] = len(running)
                if time.monotonic() > save_at:
                    began = time.monotonic()
                    _bulk_persist()
                    # A very large run takes longer to save; save it less often.
                    save_at = time.monotonic() + max(8, 12 * (time.monotonic() - began))
    finally:
        pager.forget_unconfirmed(list(lists) + [url for kind, url in running.values() if kind == 'list'])
        with BULK_LOCK:
            BULK['active'] = 0

    if opt['save_hf'] and BULK_ITEMS and HF.get('api'):
        with BULK_LOCK:
            BULK['phase'] = 'saving to Hugging Face'
        folder = 'extract/' + time.strftime('%Y%m%d-%H%M%S')
        try:
            if not HF.get('vault'):
                raise RuntimeError(NO_KEY)
            files = {}
            fmts = ('manifest_csv', 'pages_csv', 'jsonl', 'train', 'train_parquet', 'zip')
            if not opt.get('no_html'):
                fmts = fmts + ('html',)
            for fmt in fmts:
                if BULK_ROWS or fmt in ('manifest_csv', 'pages_csv', 'html'):
                    if fmt == 'pages_csv' and not BULK_PAGES:
                        continue
                    path, name = bulk_export(fmt)
                    with open(path, 'rb') as f:
                        files[f'{folder}/{name}'] = f.read()
                    os.remove(path)
            commit(files, 'story extraction')
            if storage_mode() == 'local':
                _hf_commit(files, 'story extraction')
            with BULK_LOCK:
                BULK['saved'] = folder
        except Exception as e:
            _bulk_fail('Hugging Face upload', e)


def _bulk_launch(list_urls, opt):
    global BULK_STOP
    BULK_STOP = stop = threading.Event()
    with BULK_LOCK:
        BULK.update(state='running', started=time.time(), errors=[], saved='', opt=opt,
                    links_only=opt['links_only'], no_html=bool(opt.get('no_html')),
                    render=opt.get('render', 'auto'), workers=opt.get('workers', 16), active=0)
    HOST_LIMITER.clear()

    def runner():
        try:
            with tasks.bound(stop, 'bulk'):
                bulk_run(list_urls, opt)
            with BULK_LOCK:
                BULK['state'] = 'done'
                BULK['phase'] = 'links collected' if opt['links_only'] else 'finished'
        except tasks.Cancelled:
            with BULK_LOCK:
                BULK['state'], BULK['phase'] = 'stopped', 'stopped - tap Resume to continue'
        except Exception as e:
            _bulk_fail('run', e)
            with BULK_LOCK:
                BULK['state'] = 'error'
        finally:
            with BULK_LOCK:
                BULK['elapsed'] = round(time.time() - BULK.get('started', time.time()), 1)
                BULK['active'] = 0
                stories = len(BULK_ROWS)
            _bulk_persist()
            release_browsers()
            emit_webhook('extract', 'Story extraction finished', f'{stories} stories')
    threading.Thread(target=runner, daemon=True).start()


def _json_array(f):
    """The objects of a JSON array, read piece by piece: large exports do not fit in memory twice."""
    decoder = json.JSONDecoder()
    buf, started = '', False
    while True:
        chunk = f.read(1 << 20)
        buf += chunk
        pos = 0
        if not started:
            pos, started = buf.find('[') + 1, True
        while True:
            while pos < len(buf) and buf[pos] in ' \r\n\t,':
                pos += 1
            if pos >= len(buf) or buf[pos] == ']':
                break
            try:
                value, pos = decoder.raw_decode(buf, pos)
            except ValueError:
                break
            yield value
        if not chunk or buf[pos:pos + 1] == ']' or len(buf) - pos > 60_000_000:
            return
        buf = buf[pos:]


def bulk_read(f, upto=0):
    """Reads pasted text or an imported file into (rows of an earlier story list, plain addresses)."""
    head = f.read(4096).lstrip('\ufeff \r\n\t')
    f.seek(0)
    if head.startswith('PK') or '\x00' in head:
        raise ValueError('That is a ZIP or other binary file. Import the CSV, JSON, JSONL or TXT export instead.')
    records = None
    if head.startswith('['):
        records = _json_array(f)
    elif head.startswith('{'):
        def lines():
            for line in f:
                try:
                    yield json.loads(line.lstrip('\ufeff'))
                except ValueError:
                    pass
        records = lines()
    elif head.startswith('url,list_url,'):
        csv.field_size_limit(50_000_000)
        records = csv.DictReader(line.lstrip('\ufeff') for line in f)
    if records is not None:
        rows = []
        keep = ('url', 'list_url', 'status', 'title', 'subtitle', 'published', 'author')
        for r in records:
            if isinstance(r, dict) and 'list_url' in r and str(r.get('url', '')).startswith('http'):
                rows.append({k: r.get(k) or '' for k in keep})
                if len(rows) >= MAX_BULK_ITEMS:
                    break
        if rows:
            return rows, []
        f.seek(0)
    urls, batch = {}, []
    for line in f:
        batch.append(line)
        if len(batch) >= 5000:
            urls.update(dict.fromkeys(bulk_urls(''.join(batch), upto)))
            batch = []
            if len(urls) >= MAX_BULK_ITEMS:
                break
    urls.update(dict.fromkeys(bulk_urls(''.join(batch), upto)))
    return [], list(urls)[:MAX_BULK_ITEMS]


IMPORT_DIR = os.path.join(host.data_dir, 'imports')


def import_path(name):
    if not re.fullmatch(r'[a-z0-9]{6,40}', name or ''):
        raise ValueError('bad import id')
    return os.path.join(IMPORT_DIR, name)


def delete_import(name):
    try:
        p = import_path(name)
        if os.path.isfile(p):
            os.remove(p)
        for suffix in ('.queue.db', '.queue.db-wal', '.queue.db-shm'):
            if os.path.isfile(p + suffix):
                os.remove(p + suffix)
    except (ValueError, OSError):
        pass


def import_chunk(name, data, first):
    """Receives a file of any size from the app in pieces without wiping other tools' imports."""
    path = import_path(name)
    os.makedirs(IMPORT_DIR, exist_ok=True)
    if first:
        for suffix in ('', '.queue.db', '.queue.db-wal', '.queue.db-shm'):
            try:
                if os.path.isfile(path + suffix):
                    os.remove(path + suffix)
            except OSError:
                pass
    size = os.path.getsize(path) if os.path.isfile(path) else 0
    free = shutil.disk_usage(host.data_dir).free
    if len(data) + 50_000_000 > free:
        raise ValueError('Not enough free storage on this device to import that file')
    with open(path, 'ab') as f:
        f.write(data)
    return size + len(data)


def bulk_start(b):
    upto = int(b.get('upto') or 0)
    name = str(b.get('file') or '')
    old, urls = [], []
    if name:
        path = import_path(name)
        if not os.path.isfile(path):
            raise ValueError('The imported file is gone. Import it again.')
        q = url_queue.UrlQueue(path + '.bulk.queue.db')
        try:
            q.clear()
            count, has_list = q.ingest_file(path, upto=upto)
            if not count:
                raise ValueError('No valid URLs found')
            if has_list:
                for r in q.iter_records(batch_size=1024):
                    if r.get('status') != 'external':
                        old.append(r)
            else:
                urls = [u for _, u in q.iter_urls(batch_size=2048)]
        finally:
            q.close(delete=True)
    else:
        old, urls = bulk_read(io.StringIO(str(b.get('urls') or '').lstrip('\ufeff')), upto)
    if not urls and not old:
        raise ValueError('No valid URLs found')
    render_choice = b.get('render')
    if render_choice not in ('off', 'auto', 'always', 'full', 'wayback', 'fast_grab'):
        render_choice = 'auto'
    opt = {
        'render': render_choice,
        'kind': b.get('kind') if b.get('kind') in ('auto', 'list', 'story') else 'auto',
        'follow': bool(b.get('follow')),
        'same_domain': b.get('same_domain') is not False,
        'extract': b.get('extract') is not False,
        'save_hf': b.get('save_hf') is not False,
        'links_only': bool(b.get('links_only')),
        'no_html': bool(b.get('no_html')),
        'workers': max(1, min(4096, int(b.get('workers') or CFG['workers']))),
        'min_words': max(1, int(b.get('min_words') or 80)),
    }
    counts = {k: 0 for k in ('done', 'pending', 'failed', 'skipped', 'duplicate', 'external')}
    new_items = {}
    for r in old:
        if r.get('status') != 'external':
            new_items[r['url']] = _bulk_item(**{k: r.get(k, '') for k in ('url', 'list_url', 'title', 'subtitle', 'published', 'author')})
            counts['pending'] += 1
    with BULK_LOCK:
        if BULK.get('state') == 'running':
            raise ValueError('An extraction is already running')
        if BULK.get('dir'):
            shutil.rmtree(BULK['dir'], ignore_errors=True)
        shutil.rmtree(BULK_DIR, ignore_errors=True)
        os.makedirs(BULK_DIR, exist_ok=True)
        for store in (BULK_ROWS, BULK_PAGES, BULK_ITEMS, BULK_HASHES, BULK_SEEN):
            store.clear()
        BULK_ITEMS.update(new_items)
        BULK_ROWS_SAVED[0] = 0
        # Update atomically without resetting state to idle so the UI card never flashes/vanishes.
        BULK.clear()
        BULK.update(
            state='running', phase='starting', dir=BULK_DIR, files=0, bytes=0,
            pages_done=0, pages_total=len(urls), elapsed=0.0, started=time.time(),
            counts=counts, words_total=0, chars_total=0, tokens_total=0,
            render=opt['render'], workers=opt['workers'], no_html=opt['no_html'],
            links_only=opt['links_only'], errors=[], saved='', opt=opt, active=0,
        )
    if b.get('delay') not in (None, ''):
        CFG['delay'] = max(0.0, min(30.0, float(b['delay'])))
    _bulk_launch(urls, opt)


def _bulk_remaining_pages():
    with BULK_LOCK:
        reached = {p['url'] for p in BULK_PAGES}
        BULK['pages_done'] = len(BULK_PAGES)
        return [u for u in BULK_SEEN if u not in reached]


def bulk_retry():
    if BULK.get('state') in (None, 'running'):
        raise ValueError('Nothing to retry right now')
    with BULK_LOCK:
        # direct URLs that failed are fetched again from the page queue
        for u in [p['url'] for p in BULK_PAGES if p['status'] == 'failed']:
            if u in BULK_ITEMS and not BULK_ITEMS[u]['list_url']:
                _bulk_set_status(BULK_ITEMS[u], 'pending')
                old = BULK_ITEMS.pop(u)
                BULK['counts'][old['status']] = max(0, BULK['counts'].get(old['status'], 0) - 1)
        for r in BULK_ITEMS.values():
            if r['status'] == 'failed':
                _bulk_set_status(r, 'pending')
        # failed pages and pages never reached (after Stop) are tried again
        BULK_PAGES[:] = [p for p in BULK_PAGES if p['status'] != 'failed']
        opt = BULK['opt']
    _bulk_launch(_bulk_remaining_pages(), opt)


def bulk_extract_stories():
    """After a links-only run: download the stories that were collected."""
    if BULK.get('state') in (None, 'running') or not BULK.get('opt'):
        raise ValueError('Nothing to extract right now')
    opt = dict(BULK['opt'], links_only=False, extract=True)
    # a direct story address was only noted as a link; it is fetched like any other story now
    _bulk_launch(_bulk_remaining_pages(), opt)


def bulk_status():
    with BULK_LOCK:
        state = BULK.get('state', 'idle')
        if 'counts' in BULK:
            counts = dict(BULK['counts'])
        else:
            counts = {k: 0 for k in ('done', 'pending', 'failed', 'skipped', 'duplicate', 'external')}
            for r in BULK_ITEMS.values():
                st = r.get('status', 'pending')
                counts[st] = counts.get(st, 0) + 1
        stories = len(BULK_ROWS)
        words = BULK.get('words_total') if 'words_total' in BULK else sum(r.get('words', 0) for r in BULK_ROWS)
        characters = BULK.get('chars_total') if 'chars_total' in BULK else sum(r.get('characters', 0) for r in BULK_ROWS)
        tokens = BULK.get('tokens_total') if 'tokens_total' in BULK else sum(r.get('tokens', 0) for r in BULK_ROWS)
        elapsed = round(time.time() - BULK['started'], 1) if state == 'running' and BULK.get('started') else BULK.get('elapsed', 0.0)
        speed = round(stories / elapsed, 2) if elapsed and elapsed > 0.1 else 0.0
        out = {k: v for k, v in BULK.items() if k not in ('dir', 'opt', 'words_total', 'chars_total', 'tokens_total')}
        out.update(
            found=len(BULK_ITEMS),
            counts=counts,
            pages_failed=sum(p['status'] == 'failed' for p in BULK_PAGES),
            stories=stories,
            words=words,
            characters=characters,
            tokens=tokens,
            elapsed=elapsed,
            speed=speed,
        )
        return out


def bulk_items(status='', find=''):
    find = find.lower()
    with BULK_LOCK:
        items = list(BULK_ITEMS.values())
    return [r for r in items if (not status or r['status'] == status) and find in (r['url'] + r['title']).lower()]


def _bulk_csv(f, rows):
    w = csv.DictWriter(f, fieldnames=list(rows[0]))
    w.writeheader()
    for r in rows:
        w.writerow({k: "'" + v if isinstance(v, str) and v.startswith(('=', '+', '-', '@')) else v for k, v in r.items()})


def bulk_export(fmt, status=''):
    with BULK_LOCK:
        rows = list(BULK_ROWS)
        no_html = bool(BULK.get('no_html'))
        bulk_dir = BULK.get('dir')
    listing = fmt.startswith(('manifest_', 'pages_'))
    if listing:
        if fmt.startswith('pages_'):
            with BULK_LOCK:
                rows = list(BULK_PAGES)
        else:
            rows = bulk_items(status)
    if fmt.startswith('html'):
        want = fmt.partition('_')[2]
        html_files = [n for n in sorted(os.listdir(bulk_dir)) if n.endswith('.html') and n.startswith(want)] if bulk_dir and os.path.isdir(bulk_dir) else []
        if not html_files:
            raise ValueError('HTML was not saved for this run ("Don\'t save HTML" is enabled).' if no_html else 'No HTML files saved yet')
    elif not rows:
        raise ValueError('Nothing to export yet')

    def as_text(r):
        head = [r['title'], r['subtitle'], ' | '.join(x for x in (r['published'], r['author'], r['site']) if x), r['url']]
        return NL.join(x for x in head if x) + NL + NL + r['text'] + NL
    handle, path = tempfile.mkstemp()
    os.close(handle)
    kind = fmt.split('_')[-1] if listing else fmt
    if kind in ('jsonl', 'train', 'txt', 'json', 'csv'):
        with open(path, 'w', encoding='utf-8-sig' if kind == 'csv' else 'utf-8', newline='') as f:
            if kind == 'txt':
                f.write(NL.join(r['url'] for r in rows) if listing else (NL + '=' * 40 + NL + NL).join(map(as_text, rows)))
            elif kind == 'json':
                json.dump(rows, f, ensure_ascii=False, indent=1)
            elif kind == 'csv':
                _bulk_csv(f, rows)
            else:
                for r in rows:
                    f.write(json.dumps({'title': r['title'], 'text': r['text']} if kind == 'train' else r, ensure_ascii=False) + NL)
        ext = 'jsonl' if kind == 'train' else kind
    elif fmt in ('parquet', 'train_parquet'):
        data = [{'title': r['title'], 'text': r['text']} for r in rows] if fmt == 'train_parquet' else rows
        keys = list(data[0].keys())
        ints = tuple(k for k in keys if isinstance(data[0][k], int))
        with open(path, 'wb') as f:
            f.write(parquet_lite.from_rows(data, int_keys=ints))
        ext = 'parquet'
    elif fmt in ('zip', 'zip_json', 'zip_csv', 'html', 'html_list', 'html_story'):
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            if fmt.startswith('zip'):
                for i, r in enumerate(rows, 1):
                    name = f'{i:06d}_' + (re.sub(r'[\\/:*?"<>|\s]+', '_', r['title'])[:60] or 'story')
                    if fmt == 'zip_json':
                        z.writestr(name + '.json', json.dumps(r, ensure_ascii=False, indent=1))
                    elif fmt == 'zip_csv':
                        buf = io.StringIO()
                        _bulk_csv(buf, [r])
                        z.writestr(name + '.csv', '\ufeff' + buf.getvalue())
                    else:
                        z.writestr(name + '.txt', as_text(r))
            elif bulk_dir:
                want = fmt.partition('_')[2]
                for n in sorted(os.listdir(bulk_dir)):
                    if n.endswith('.html') and n.startswith(want):
                        z.write(os.path.join(bulk_dir, n), n)
        ext = 'zip'
    else:
        raise ValueError('Unknown format')
    return path, f'{fmt}.{ext}' if not status else f'{fmt}_{status}.{ext}'



