"""Non-blocking adapters for the v051 engine's task reader and history store.

Qt owns the live model. Each worker receives only a frozen exclusion set or a
private JSON snapshot. A slow operation never builds a queue of old snapshots.
"""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
from itertools import batched
import json
import os
from pathlib import Path
import tempfile
import time

from conversation_index import IndexedMessages, freeze_messages


def _stamp(path):
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns


def prefetch_history(ui, directory, needed):
    """Overlap the first large history read with WebM startup, before showing Qt.

    Only the plain Python store is constructed on the worker. Use the normal
    loader if the cache changes, a read fails, or a different folder is opened.
    """
    from PySide6.QtCore import QTimer

    path = directory / 'conversations.json'
    try:
        initial = _stamp(path)
    except OSError:
        return
    if initial[1] < 1024 * 1024:
        return
    original = ui.HistoryStore

    def load():
        if not needed():
            return None
        store = original(directory)
        for chat in store.conversations:
            for turn in chat.get('turns', []):
                if isinstance(turn.get('messages'), list):
                    turn['messages'] = freeze_messages(turn['messages'])
        return store

    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-history-load')
    pending = pool.submit(load)
    pool.shutdown(wait=False)

    def release():
        nonlocal pending
        if ui.HistoryStore is PreparedStore:
            ui.HistoryStore = original
        pending = None

    class PreparedStore(original):
        def __new__(cls, directory=None):
            if directory is not None or pending is None:
                return original(directory)
            task = pending
            release()
            try:
                cached = task.result(timeout=.05)
                if cached is not None and _stamp(path) == initial:
                    return cached
            except (OSError, RuntimeError, ValueError):
                pass
            return original(directory)

    ui.HistoryStore = PreparedStore
    QTimer.singleShot(15000, release)
    return pending


class _CompletedRead:
    """Hand a completed read to the engine's existing status and error handling."""

    def __init__(self, future):
        self.future = future

    def snapshots(self, excluded):
        try:
            return self.future.result()
        except Exception as exc:
            # The engine counts read errors separately from save failures.
            raise OSError('Task snapshot unavailable') from exc


def task_sync_class(original):
    from PySide6.QtCore import QTimer

    class BackgroundTaskSync(original):
        _background_reader = True

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._executor = None
            self._pending_read = None
            self._stopped = False
            self.last_apply_ms = 0
            self.last_read_ms = 0
            self._ready = QTimer(self)
            self._ready.setInterval(20)
            self._ready.timeout.connect(self._finish_read)

        def start(self):
            self._stopped = False
            super().start()

        def _enabled(self):
            return (not self._stopped and getattr(self.pet, 'exit_reason', None) is None
                    and self.pet.settings.value('syncCodexTasks', True, type=bool))

        def poll(self):
            if not self._enabled() or self._pending_read is not None:
                return
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-task-read')
            excluded = frozenset(self.excluded())
            future = self._executor.submit(self.reader.snapshots, excluded)
            self._pending_read = future, excluded, time.monotonic()
            self._ready.start()

        def _finish_read(self):
            if self._pending_read is None:
                return
            future, excluded, started = self._pending_read
            if not future.done():
                return
            self._ready.stop()
            if (not self._enabled() or excluded != frozenset(self.excluded())
                    or time.monotonic() - started > 10):
                self._pending_read = None
                self.poll()
                return
            # Only a real result can advance bootstrap or finish a task.
            # Database exceptions are handled by the original poll method.
            reader = self.reader
            self.reader = _CompletedRead(future)
            applying = time.monotonic()
            self.last_read_ms = round((applying - started) * 1000, 1)
            try:
                super().poll()
            finally:
                self.last_apply_ms = round((time.monotonic() - applying) * 1000, 1)
                self.reader = reader
                self._pending_read = None

        def stop(self):
            self._stopped = True
            super().stop()
            self._ready.stop()
            self._pending_read = None
            if self._executor is not None:
                self._executor.shutdown(wait=False, cancel_futures=True)
                self._executor = None

    return BackgroundTaskSync


def _copy_json(value):
    if isinstance(value, IndexedMessages):
        return value
    if isinstance(value, dict):
        return {key: _copy_json(field) for key, field in value.items()}
    if isinstance(value, (list, tuple)):
        return [_copy_json(item) for item in value]
    return value


def history_snapshot(conversations):
    """Detach mutable containers, sharing the existing immutable text buffers."""
    return _copy_json(conversations)


def backup_history(path, expected=None):
    """Publish a byte-for-byte pre-sync copy only after verifying it on disk."""
    if expected is None:
        expected = _stamp(path)
    elif _stamp(path) != expected:
        raise OSError('备份前历史文件已发生变化，未覆盖。')
    folder = path.parent / 'backups'
    folder.mkdir(exist_ok=True)
    temp = None
    try:
        digest = hashlib.sha256()
        with path.open('rb') as source, tempfile.NamedTemporaryFile(
                'wb', dir=folder, prefix='.history-', suffix='.tmp', delete=False) as output:
            temp = Path(output.name)
            while block := source.read(1024 * 1024):
                output.write(block)
                digest.update(block)
            output.flush()
            os.fsync(output.fileno())
        with temp.open('rb') as check:
            if (temp.stat().st_size != expected[1]
                    or hashlib.file_digest(check, 'sha256').digest() != digest.digest()):
                raise OSError('历史备份校验失败，未替换原文件。')
        if _stamp(path) != expected:
            raise OSError('备份期间历史文件已发生变化，未替换原文件。')
        target = folder / f'conversations-before-thread-sync-{time.time_ns()}.json'
        if target.exists():
            raise FileExistsError('历史备份已存在，未覆盖旧备份。')
        temp.rename(target)
        temp = None
        return target
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def save_snapshot(path, snapshot, *, expected=None):
    """Stream an ordinary UTF-8 JSON list; keep the previous file on any failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent,
                                         prefix='.' + path.name + '.', suffix='.tmp', delete=False) as stream:
            temp = Path(stream.name)
            # Keep the original indented JSON format. Batching encoder tokens
            # avoids a file method call for every quote, comma and number.
            tokens = json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(snapshot)
            for chunk in batched(tokens, 1024):
                stream.write(''.join(chunk))
            stream.flush()
            os.fsync(stream.fileno())
        if expected is not None and _stamp(path) != expected:
            raise OSError('历史文件已被其他程序修改，未覆盖。')
        os.replace(temp, path)
        temp = None
    finally:
        if temp is not None:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass


class HistoryWriter:
    """One worker orders the pre-sync backup, saves and the last flush on exit."""

    def __init__(self, controller):
        from PySide6.QtCore import QTimer
        self.controller = controller
        self.store = controller.store
        self._original_save = self.store.save
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-history-save')
        self._future = None
        self._backup_required = False
        self._backing_up = False
        self._protected_stamp = None
        self.backup_path = None
        self.backup_failures = 0
        self.recovery_path = None
        self._pending = False
        self._error = None
        self.saved = 0
        self.failures = 0
        self.capture_ms = 0
        self._timer = QTimer(controller)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self.poll)
        self.store.save = self.request

    @property
    def busy(self):
        return self._future is not None

    def require_backup(self):
        """Reserve the next slot before a merged snapshot can reach the file."""
        if self.backup_path is not None or self._executor is None:
            return
        self._backup_required = True
        if not self.busy:
            self._start_backup()

    def _start_backup(self):
        try:
            if self._protected_stamp is None:
                self._protected_stamp = _stamp(self.store.path)
            self._future = self._executor.submit(backup_history, self.store.path, self._protected_stamp)
        except OSError as exc:
            # A lock at the initial stat follows the same GUI retry path.
            self._future = Future()
            self._future.set_exception(exc)
        self._backing_up = True
        self._timer.start()

    def request(self):
        if self._executor is None:
            return self._save_on_exit()
        if self._error is not None:
            error, self._error = self._error, None
            raise error
        if self.busy or self._backup_required:
            self._pending = True
            if not self.busy:
                self._start_backup()
            return
        started = time.monotonic()
        snapshot = history_snapshot(self.store.conversations)
        self.capture_ms = round((time.monotonic() - started) * 1000, 1)
        options = {} if self._protected_stamp is None else {'expected': self._protected_stamp}
        self._future = self._executor.submit(save_snapshot, self.store.path, snapshot, **options)
        self._pending = False
        self._timer.start()

    def _finish_job(self):
        future, self._future = self._future, None
        backup, self._backing_up = self._backing_up, False
        self._timer.stop()
        try:
            result = future.result()
        except Exception as exc:
            if backup:
                self.backup_failures += 1
            else:
                self.failures += 1
            reason = str(exc) if isinstance(exc, OSError) else type(exc).__name__
            self._error = OSError(('历史备份失败，原文件已保留。' if backup else '') + reason)
            self.controller.dirty = True
            self._pending = True
            return
        if backup:
            self.backup_path = result
            self.controller._history_backup_done = True
            self._backup_required = False
        else:
            self.saved += 1
            self._protected_stamp = None

    def poll(self):
        if not self.busy or not self._future.done():
            return
        self._finish_job()
        if self._error is not None:
            # Let the engine report this specific failure on the GUI thread.
            # flush leaves dirty set for the next save timer to retry.
            self.controller.flush()
        elif self._backup_required:
            self._start_backup()
        elif self._pending:
            self.request()

    def _save_on_exit(self):
        if not self._backup_required and self._protected_stamp is None:
            return self._original_save()
        if not self._backup_required:
            try:
                save_snapshot(self.store.path, self.store.conversations, expected=self._protected_stamp)
                self._protected_stamp = None
                return
            except OSError:
                pass
        # A failed backup must never be bypassed by the engine's shutdown
        # flush. Leave a separate recoverable copy even if backups/ is locked.
        if self.recovery_path is None:
            self.recovery_path = self.store.path.with_name(f'conversations-recovery-{time.time_ns()}.json')
        save_snapshot(self.recovery_path, self.store.conversations)
        raise OSError(f'原文件已保留，最新内容单独保存到 {self.recovery_path.name}。')

    def close(self):
        if self._executor is None:
            return
        self._timer.stop()
        if self.busy:
            self._finish_job()
        if self._backup_required:
            # A pre-sync save may still have owned the worker when close began.
            self._start_backup()
            self._finish_job()
        self._executor.shutdown(wait=True)
        self._executor = None
        self.store.save = (self._save_on_exit if self._backup_required or self._protected_stamp is not None
                           else self._original_save)
        if self._pending or self._error is not None:
            self.controller.dirty = True
        self._pending = False
        self._error = None
        # Preserve the engine's save-error dialog and retry semantics.
        self.controller.flush()
