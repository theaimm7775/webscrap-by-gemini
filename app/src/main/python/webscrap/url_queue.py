"""Disk-backed, streaming SQLite URL queue for arbitrarily large imports (20 MB - 1 GB+).

Avoids holding hundreds of thousands of URLs or raw file contents in RAM on Android devices.
Supports plain TXT/URL lists, CSV (including Story Extractor manifest CSVs), JSON arrays,
JSONL, and {n} pattern expansion, all streamed into SQLite in batched transactions.
"""
import csv
import io
import json
import os
import re
import sqlite3
import threading
import time
from urllib.parse import urlparse

BATCH_SIZE = 2000
_URL_RE = re.compile(
    r'(?:https?://(?:\d{1,3}\.){3}\d{1,3}|(?:https?://)?(?:[\w-]+\.)+[a-z]{2,})'
    r'(?::\d+)?(?:/[^\s"\'<>,\[\]{}|]*)?',
    re.I,
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    list_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    title TEXT NOT NULL DEFAULT '',
    subtitle TEXT NOT NULL DEFAULT '',
    published TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
"""


def extract_urls_from_text(text, upto=0):
    """Yields normalized URLs from a chunk of text, expanding {n} / trailing-number patterns when upto > 0."""
    text = text.replace('{n}', '__N__').replace('\\/', '/')
    for raw in _URL_RE.findall(text):
        u = raw
        if not u.lower().startswith('http'):
            if '/' not in u and u.lower().endswith(('.txt', '.csv', '.json', '.jsonl', '.zip')):
                continue
            u = 'https://' + u
        if upto:
            cut = u.find('/', u.find('//') + 2)
            head, tail = (u, '') if cut < 0 else (u[:cut], u[cut:])
            m = re.search(r'__N__', tail) or re.search(r'\d+(?=\D*$)', tail)
            if m:
                first = 1 if m[0] == '__N__' else int(m[0])
                end = min(upto, first + 1_000_000)
                for i in range(first, end + 1):
                    yield head + tail[:m.start()] + str(i) + tail[m.end():]
                continue
        if '__N__' in u:
            u = u.replace('__N__', '1')
        yield u


def _iter_json_array_stream(f):
    """Streaming JSON array parser that never holds the entire file in memory."""
    decoder = json.JSONDecoder()
    buf = ''
    started = False
    while True:
        chunk = f.read(1 << 20)
        if chunk:
            buf += chunk
        pos = 0
        if not started:
            idx = buf.find('[')
            if idx < 0:
                if not chunk:
                    return
                buf = buf[-32:]
                continue
            pos = idx + 1
            started = True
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
        if not chunk or buf[pos:pos + 1] == ']':
            return
        if len(buf) - pos > 64_000_000:
            # Skip pathological single object instead of OOMing
            return
        buf = buf[pos:]


def _iter_records(f, upto=0):
    """Streams (url, list_url, status, title, subtitle, published, author) tuples from any supported file."""
    head = f.read(4096)
    f.seek(0)
    stripped = head.lstrip('\ufeff \r\n\t')
    if stripped.startswith('PK') or '\x00' in stripped:
        raise ValueError('That is a ZIP or binary file. Import a CSV, JSON, JSONL, or TXT file instead.')

    keep = ('url', 'list_url', 'status', 'title', 'subtitle', 'published', 'author')
    yielded_structured = False

    if stripped.startswith('['):
        for obj in _iter_json_array_stream(f):
            if isinstance(obj, dict) and str(obj.get('url', '')).startswith(('http://', 'https://')):
                yielded_structured = True
                yield tuple(str(obj.get(k) or '') for k in keep)
            elif isinstance(obj, str) and obj.startswith(('http://', 'https://')):
                yielded_structured = True
                yield (obj, '', 'pending', '', '', '', '')
        if yielded_structured:
            return
        f.seek(0)
    elif stripped.startswith('{'):
        for line in f:
            line = line.lstrip('\ufeff').strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and str(obj.get('url', '')).startswith(('http://', 'https://')):
                yielded_structured = True
                yield tuple(str(obj.get(k) or '') for k in keep)
        if yielded_structured:
            return
        f.seek(0)
    elif stripped.lower().startswith('url,'):
        try:
            csv.field_size_limit(50_000_000)
        except OverflowError:
            csv.field_size_limit(2_147_483_647)
        reader = csv.DictReader(line.lstrip('\ufeff') for line in f)
        for r in reader:
            if not isinstance(r, dict):
                continue
            u = str(r.get('url') or r.get('URL') or '').strip()
            if u.startswith(('http://', 'https://')):
                yielded_structured = True
                yield (
                    u,
                    str(r.get('list_url') or ''),
                    str(r.get('status') or 'pending') or 'pending',
                    str(r.get('title') or ''),
                    str(r.get('subtitle') or ''),
                    str(r.get('published') or ''),
                    str(r.get('author') or ''),
                )
        if yielded_structured:
            return
        f.seek(0)

    # Fallback: plain text / arbitrary CSV / line-by-line URL extraction
    buf = []
    buf_chars = 0
    for line in f:
        buf.append(line)
        buf_chars += len(line)
        if buf_chars >= 262_144:
            for u in extract_urls_from_text(''.join(buf), upto=upto):
                yield (u, '', 'pending', '', '', '', '')
            buf.clear()
            buf_chars = 0
    if buf:
        for u in extract_urls_from_text(''.join(buf), upto=upto):
            yield (u, '', 'pending', '', '', '', '')


class UrlQueue:
    """Thread-safe, WAL-mode SQLite URL queue backed by a file on disk."""

    def __init__(self, db_path):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30.0)
        self._conn.execute('PRAGMA journal_mode=WAL')
        self._conn.execute('PRAGMA synchronous=NORMAL')
        self._conn.execute('PRAGMA temp_store=MEMORY')
        self._conn.execute('PRAGMA cache_size=-16384')
        self._conn.executescript(_SCHEMA)
        self._conn.commit()
        self._total = self._count_raw()

    def _count_raw(self):
        row = self._conn.execute('SELECT COUNT(*) FROM queue').fetchone()
        return int(row[0]) if row else 0

    @property
    def total(self):
        with self._lock:
            return self._total

    def clear(self):
        with self._lock:
            self._conn.execute('DELETE FROM queue')
            self._conn.commit()
            self._total = 0

    def ingest_file(self, path, upto=0, progress_cb=None):
        """Streams a file of any size into SQLite. Returns (unique_count, has_structured_list_urls)."""
        with open(path, 'r', encoding='utf-8-sig', errors='replace') as f:
            return self.ingest_stream(f, upto=upto, progress_cb=progress_cb)

    def ingest_text(self, text, upto=0):
        return self.ingest_stream(io.StringIO(str(text or '').lstrip('\ufeff')), upto=upto)

    def ingest_stream(self, f, upto=0, progress_cb=None):
        batch = []
        inserted = 0
        has_list_url = False
        last_report = time.monotonic()

        def flush():
            nonlocal inserted
            if not batch:
                return
            with self._lock:
                before = self._conn.total_changes
                self._conn.executemany(
                    'INSERT OR IGNORE INTO queue (url, list_url, status, title, subtitle, published, author) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?)',
                    batch,
                )
                self._conn.commit()
                inserted += self._conn.total_changes - before
                self._total = self._count_raw()
            batch.clear()

        for rec in _iter_records(f, upto=upto):
            if rec[1]:
                has_list_url = True
            batch.append(rec)
            if len(batch) >= BATCH_SIZE:
                flush()
                if progress_cb and time.monotonic() - last_report > 0.25:
                    progress_cb(inserted)
                    last_report = time.monotonic()
        flush()
        if progress_cb:
            progress_cb(inserted)
        return inserted, has_list_url

    def iter_urls(self, batch_size=1024, start_id=0):
        """Yields (id, url) sequentially without loading the whole table into memory."""
        last_id = int(start_id)
        while True:
            with self._lock:
                rows = self._conn.execute(
                    'SELECT id, url FROM queue WHERE id > ? ORDER BY id ASC LIMIT ?',
                    (last_id, int(batch_size)),
                ).fetchall()
            if not rows:
                break
            for row_id, url in rows:
                last_id = row_id
                yield row_id, url

    def iter_records(self, batch_size=512, start_id=0, status=''):
        """Yields dicts sequentially for streaming exports or Story Extractor feeding."""
        last_id = int(start_id)
        cols = ('id', 'url', 'list_url', 'status', 'title', 'subtitle', 'published', 'author', 'error')
        while True:
            with self._lock:
                if status:
                    rows = self._conn.execute(
                        'SELECT id, url, list_url, status, title, subtitle, published, author, error '
                        'FROM queue WHERE id > ? AND status = ? ORDER BY id ASC LIMIT ?',
                        (last_id, status, int(batch_size)),
                    ).fetchall()
                else:
                    rows = self._conn.execute(
                        'SELECT id, url, list_url, status, title, subtitle, published, author, error '
                        'FROM queue WHERE id > ? ORDER BY id ASC LIMIT ?',
                        (last_id, int(batch_size)),
                    ).fetchall()
            if not rows:
                break
            for r in rows:
                last_id = r[0]
                yield dict(zip(cols, r))

    def sample_hosts(self, limit=1024):
        """Returns up to `limit` distinct hostnames for DNS prewarming."""
        hosts = []
        seen = set()
        for _, url in self.iter_urls(batch_size=1024):
            try:
                h = (urlparse(url).hostname or '').lower().strip()
            except Exception:
                h = ''
            if h and h not in seen:
                seen.add(h)
                hosts.append(url)
                if len(hosts) >= limit:
                    break
        return hosts

    def close(self, delete=False):
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass
        if delete:
            for suffix in ('', '-wal', '-shm'):
                try:
                    os.remove(self.db_path + suffix)
                except OSError:
                    pass
