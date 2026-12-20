"""Runs backend calls on a per-account worker thread and reports back on the main loop."""

from __future__ import annotations

import itertools
import logging
import queue
import threading
import time

from gi.repository import GLib

from .message import parse_message

log = logging.getLogger(__name__)

PREFETCH_BATCH = 3

# After the server refuses the second connection, use one connection for this long, then try again.
SECOND_CONNECTION_RETRY = 600

# Returned by a background job that was handed to the main connection instead; not a result.
_MOVED = object()

# Job priorities: lower runs first.
URGENT = 0
BACKGROUND = 5
_STOP = 9


def _deliver(callback, value):
    def run():
        callback(value)
        return GLib.SOURCE_REMOVE

    GLib.idle_add(run)


def run_in_thread(fn, done=None, error=None):
    def target():
        try:
            result = fn()
        except Exception as err:
            log.warning("Background task failed", exc_info=True)
            if error:
                _deliver(error, err)
            return
        if done:
            _deliver(done, result)

    threading.Thread(target=target, daemon=True).start()


class Worker:
    """A single thread that runs jobs by priority, so one IMAP connection is never shared."""

    def __init__(self, name: str):
        self._queue: queue.PriorityQueue = queue.PriorityQueue()
        self._order = itertools.count()
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def submit(self, fn, done=None, error=None, priority=URGENT):
        self._queue.put((priority, next(self._order), (fn, done, error)))

    def stop(self):
        self._queue.put((_STOP, next(self._order), None))

    def _loop(self):
        while (job := self._queue.get()[2]) is not None:
            fn, done, error = job
            try:
                result = fn()
            except Exception as err:
                log.info("Task failed: %s", err, exc_info=log.isEnabledFor(logging.DEBUG))
                if error:
                    _deliver(error, err)
                continue
            if done:
                _deliver(done, result)


class MailService:
    """One account: its (caching) backends, their workers and its folders.

    With a second backend, the account gets a second connection and thread for
    unhurried work (counting unread mail in every folder, checking for new mail to
    notify about, downloading bodies for offline reading), so that work never holds
    up what the user is waiting for: the message list, new mail, an opened message.
    Without one, everything shares a single connection. So does an account whose
    server refuses a second connection (some allow only a few per user).

    on_status(stage), set by the window, is called on the main thread as the main
    connection starts work: "connecting", "folders" or "messages".
    """

    def __init__(self, account, backend, background=None):
        self.account = account
        self.backend = backend
        self.background = background or backend
        self.folders = []
        self.on_status = None
        self.connected = False  # main connection signed in (as last reported; main thread)
        self._prefetch_generation = 0
        self._worker = Worker(f"brev-{account.id}")
        self._bg_worker = Worker(f"brev-{account.id}-bg") if background is not None else self._worker
        self._second_refused_until = 0.0  # read and written on the background thread only
        remote = getattr(backend, "remote", None)
        if remote is not None and hasattr(remote, "on_status"):
            remote.on_status = lambda stage: _deliver(self._status, stage)
        else:
            self.connected = True  # a backend without a connection to report on (the demo)

    def _status(self, stage):
        self.connected = stage != "connecting"
        if self.on_status is not None:
            self.on_status(stage)

    # --- online state (main thread) -----------------------------------

    @property
    def online(self) -> bool:
        return self.backend.online

    @online.setter
    def online(self, value: bool):
        self.backend.online = value
        self.background.online = value

    # --- calls ---------------------------------------------------------

    def call(self, method: str, *args, done=None, error=None, priority=URGENT, background=False):
        """Run a backend method on the worker. background: on the second connection, if any."""
        if not background or self._bg_worker is self._worker:
            self._worker.submit(lambda: getattr(self.backend, method)(*args), done, error, priority)
            return

        def job():
            if time.monotonic() >= self._second_refused_until:
                try:
                    return getattr(self.background, method)(*args)
                except Exception as err:
                    if not self._second_refused(err):
                        raise
            # Run it on the main connection instead (its queue is thread-safe).
            self._worker.submit(lambda: getattr(self.backend, method)(*args), done, error, priority)
            return _MOVED

        def moved_or(callback):
            if callback is None:
                return None
            return lambda value: None if value is _MOVED else callback(value)

        self._bg_worker.submit(job, moved_or(done), error, priority)

    def _second_refused(self, err) -> bool:
        """True if err means the server will not open a second connection (background thread).

        The second connection failed to sign in while the main one is signed in: the
        server is reachable, so it is limiting connections. Use one connection for a while.
        """
        remote = getattr(self.background, "remote", None)
        main = getattr(self.backend, "remote", None)
        if not getattr(self.background, "online", True):
            return False  # offline: nothing was tried
        if remote is None or main is None or getattr(remote, "connected", True):
            return False  # a real error on a working connection
        if not getattr(main, "connected", False):
            return False  # no connection works: offline, or a problem with the account
        log.info("The server refused a second connection (%s); using one for now", err or "no reason given")
        self._second_refused_until = time.monotonic() + SECOND_CONNECTION_RETRY
        return True

    def fetch_message(self, folder: str, uid: int, done=None, error=None):
        self._worker.submit(lambda: parse_message(self.backend.fetch_raw(folder, uid)), done, error)

    def prefetch(self, folder: str, summaries, done=None):
        """Download bodies in the background, a few per job.

        Each batch is its own low-priority job, so opening a message or loading
        more of the list never waits for more than one small batch. Starting a
        new prefetch (or cancel_prefetch) drops batches that have not run yet.
        done(count) is called exactly once.
        """
        self._prefetch_generation += 1
        generation = self._prefetch_generation
        wanted = self.background.prefetch_candidates(folder, summaries)
        batches = [wanted[i:i + PREFETCH_BATCH] for i in range(0, len(wanted), PREFETCH_BATCH)] or [[]]
        fetched = [0]

        refused = time.monotonic() < self._second_refused_until  # a float: safe to read here
        backend, worker = (self.backend, self._worker) if refused else (self.background, self._bg_worker)

        def job(batch):
            if generation != self._prefetch_generation:
                return fetched[0]
            if backend is self.background and time.monotonic() < self._second_refused_until:
                return fetched[0]  # refused since these were queued; the next prefetch uses the main one
            count = backend.prefetch_batch(folder, batch)
            fetched[0] += count
            if backend is self.background and batch and not count:
                # prefetch_batch never raises, so check whether the connection was refused.
                self._second_refused(None)
            return fetched[0]

        for index, batch in enumerate(batches):
            last = index == len(batches) - 1
            worker.submit(lambda b=batch: job(b), done if last else None, done if last else None, BACKGROUND)

    def cancel_prefetch(self):
        self._prefetch_generation += 1

    # Cache reads are quick enough for the main thread.
    def cached_folders(self):
        return self.backend.cached_folders()

    def cached_messages(self, folder, limit, older_than=None, unread_only=False):
        return self.backend.cached_messages(folder, limit, older_than, unread_only)

    def outbox_count(self) -> int:
        return self.backend.outbox_count()

    def folder_for_role(self, role: str):
        return next((f for f in self.folders if f.role == role), None)

    def folder_named(self, name: str):
        return next((f for f in self.folders if f.name == name), None)

    def send(self, message, done=None, error=None):
        """Send on its own thread. done(True) if sent, done(False) if kept in the outbox."""
        sent = self.folder_for_role("sent")

        def finished(delivered):
            if delivered and self.account.saves_sent_copy and sent is not None:
                self.call("append", sent.name, message.as_bytes(), "(\\Seen)")
            if done:
                done(delivered)

        run_in_thread(lambda: self.backend.send(message), finished, error)

    def shutdown(self):
        self._worker.submit(self.backend.close, priority=_STOP - 1)
        self._worker.stop()
        if self._bg_worker is not self._worker:
            self._bg_worker.submit(self.background.close, priority=_STOP - 1)
            self._bg_worker.stop()
