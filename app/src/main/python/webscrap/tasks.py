"""Stopping work quickly.

Every background task (crawl job, scan, story extraction) has a stop event. It is bound to the thread
that runs the task and carried into the helper threads it starts, so that every wait inside ends the
moment the person taps Stop, instead of after the queue of retries and page loads has run out.
"""
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

_local = threading.local()


class Cancelled(BaseException):
    """The task was stopped. Not an Exception, so "try another way" handlers do not swallow it."""


def stop_event():
    return getattr(_local, 'stop', None)


def tag():
    return getattr(_local, 'tag', '')


def stopped():
    event = stop_event()
    return event is not None and event.is_set()


def check():
    if stopped():
        raise Cancelled()


def pause(seconds):
    """time.sleep that a Stop ends at once."""
    event = stop_event()
    if event is None:
        time.sleep(seconds)
    elif event.wait(seconds):
        raise Cancelled()


class holding:
    """"with lock:" that does not outlive the task."""

    def __init__(self, lock):
        self.lock = lock

    def __enter__(self):
        while not self.lock.acquire(timeout=0.25):
            check()

    def __exit__(self, *exc):
        self.lock.release()
        return False


class bound:
    """Runs a block as part of a task; bound(None) shields clean-up work from the Stop that caused it."""

    def __init__(self, stop, name=''):
        self.new = (stop, name)

    def __enter__(self):
        self.old = (stop_event(), tag())
        _local.stop, _local.tag = self.new

    def __exit__(self, *exc):
        _local.stop, _local.tag = self.old
        return False


def carry(fn):
    """fn, to be run in another thread, as part of the caller's task."""
    stop, name = stop_event(), tag()

    def run(*args, **kwargs):
        with bound(stop, name):
            check()
            return fn(*args, **kwargs)
    return run


class TaskPool(ThreadPoolExecutor):
    """A pool whose work belongs to the current task. A stopped task does not wait for stragglers."""

    def submit(self, fn, /, *args, **kwargs):
        return super().submit(carry(fn), *args, **kwargs)

    def __exit__(self, *exc):
        stop = stopped()
        self.shutdown(wait=not stop, cancel_futures=stop)
        return False


def completed(futures):
    """Like as_completed, but raises Cancelled promptly while everything is still busy."""
    pending = set(futures)
    while pending:
        done, pending = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
        check()
        yield from done
