"""Full backup to the private Hugging Face dataset (encrypted on the phone) and restoring it.

Everything goes through engine._hf_commit, the single upload path, which seals contents and names."""
import json
import os
import threading
import time

from . import engine as E
from .platform_base import host

ROOT = 'backup/'
BATCH_BYTES = 40_000_000
BATCH_FILES = 100
MAX_RESTORE_BYTES = 500_000_000  # one file
# Settings and state outside the library. Secrets (token, key, passwords) are never part of a backup.
APP_FILES = ('settings.json', 'last_scan.json')

STATE = {'state': 'idle', 'step': '', 'done': 0, 'total': 0, 'error': '', 'name': ''}
_LOCK = threading.Lock()


def running():
    return STATE['state'] == 'running'


def status():
    return dict(STATE)


def _require_hf():
    if not E.HF.get('api') or not E.HF.get('repo'):
        raise ValueError('Connect Hugging Face first (Settings → Storage)')
    if not E.HF.get('vault'):
        raise ValueError('Save your encryption key first (Settings → Storage): nothing is uploaded without it')


def _sources():
    """(name inside the backup, file on the phone)"""
    for rel in E._local_list():
        yield 'library/' + rel, E.local_path(rel)
    if os.path.isdir(E.BULK_DIR):
        for name in sorted(os.listdir(E.BULK_DIR)):
            if not name.endswith('.tmp'):
                yield 'extract/' + name, os.path.join(E.BULK_DIR, name)
    for name in APP_FILES:
        path = os.path.join(host.data_dir, name)
        if os.path.isfile(path):
            yield 'app/' + name, path


def upload(stamp):
    """Uploads everything and checks that the dataset lists every file. Raises if anything is missing."""
    base = f'{ROOT}{stamp}/'
    files = list(_sources())
    STATE.update(step='Backing up (encrypted)', done=0, total=len(files), name=stamp)
    batch, size, sent = {}, 0, []

    def flush():
        if batch:
            E._hf_commit(dict(batch), f'backup of {len(batch)} files')
            sent.extend(batch)
            STATE['done'] = len(sent)
            batch.clear()

    for name, path in files:
        length = os.path.getsize(path)
        if batch and (size + length > BATCH_BYTES or len(batch) >= BATCH_FILES):
            flush()
            size = 0
        with open(path, 'rb') as f:
            batch[base + name] = f.read()
        size += length
    flush()
    manifest = json.dumps({'created': stamp, 'version': E.VERSION, 'files': [n for n, _ in files]}).encode()
    E._hf_commit({base + 'manifest.json': manifest}, 'backup manifest')  # last: its presence means complete
    STATE['step'] = 'Checking the upload'
    E.invalidate_files_cache()
    there = set(E._hf_names(force=True))
    missing = [p for p in sent + [base + 'manifest.json'] if p not in there]
    if missing:
        raise RuntimeError(f'{len(missing)} files did not arrive on Hugging Face')
    return len(files)


def start(job, after):
    """Runs job() in the background with the state the screen polls; after() runs only if it succeeded."""
    with _LOCK:
        if running():
            raise ValueError('A backup or restore is already running')
        STATE.update(state='running', step='Starting', done=0, total=0, error='', name='')

    def run():
        try:
            count = job()
            after()
            STATE.update(state='done', step=f'Finished ({count} files)')
        except Exception as e:
            E.log(f'Backup/restore failed: {type(e).__name__}: {str(e)[:120]}')
            STATE.update(state='error', error=(str(e) or type(e).__name__)[:200])
    threading.Thread(target=run, daemon=True).start()


def back_up_then(delete):
    _require_hf()
    stamp = time.strftime('%Y%m%d-%H%M%S')

    def after():
        STATE['step'] = 'Deleting from the phone'
        delete()
    start(lambda: upload(stamp), after)


def latest():
    _require_hf()
    E.invalidate_files_cache()
    done = sorted(n for n in E._hf_names(force=True) if n.startswith(ROOT) and n.endswith('/manifest.json'))
    if not done:
        raise ValueError('No complete backup was found in the dataset')
    return done[-1][:-len('manifest.json')]


def _target(name):
    """Where a file of the backup belongs on the phone."""
    kind, _, rest = name.partition('/')
    if kind == 'library':
        return E.local_path(rest)
    if kind == 'extract' and rest and '/' not in rest and rest not in ('.', '..'):
        return os.path.join(E.BULK_DIR, rest)
    if kind == 'app' and rest in APP_FILES:
        return os.path.join(host.data_dir, rest)
    raise ValueError(f'Unexpected file in the backup: {name[:80]}')


def restore(after):
    base = latest()

    def job():
        manifest = json.loads(E.read(base + 'manifest.json', max_bytes=50_000_000))
        files = manifest.get('files') or []
        STATE.update(step='Restoring', total=len(files), name=base[len(ROOT):-1])
        for name in files:
            target = _target(name)
            data = E.read(base + name, max_bytes=MAX_RESTORE_BYTES)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target + '.tmp', 'wb') as f:
                f.write(data)
            os.replace(target + '.tmp', target)
            STATE['done'] += 1
        return len(files)
    start(job, after)
