"""Qt/engine tests with temporary files and synthetic tasks. No live Codex."""
from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import background_io as io
from conversation_index import freeze_messages


class SnapshotTests(unittest.TestCase):
    def test_detaches_mutable_values_and_shares_frozen_index_batches(self):
        messages = freeze_messages([{'id': 'tool', 'changes': [{'path': 'old'}]}])
        turn = {'messages': messages, 'events': ['a'], 'syncRepeatTimes': {'a': 1}}
        chats = [{'turns': [turn, {'messages': []}, {'messages': [{'nested': ['before']}]}]}]
        snapshot = io.history_snapshot(chats)
        original = json.loads(json.dumps(chats))
        self.assertIs(snapshot[0]['turns'][0]['messages'], messages)
        with self.assertRaises(TypeError):
            messages[0]['changes'][0]['path'] = 'overwritten'
        with self.assertRaises(TypeError):
            messages[0]['changes'].clear()
        with self.assertRaises(TypeError):
            messages.append({})
        turn['messages'] = []
        turn['events'].append('b')
        turn['syncRepeatTimes']['a'] = 99
        chats[0]['turns'][1]['messages'].append('later')
        chats[0]['turns'][2]['messages'][0]['nested'].append('later')
        self.assertEqual(snapshot, original)

    def test_failed_atomic_replace_keeps_previous_file_and_cleans_stage(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'history.json'
            path.write_bytes(b'["before"]')
            with patch.object(io.os, 'replace', side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):
                    io.save_snapshot(path, ['after'])
            self.assertEqual(path.read_bytes(), b'["before"]')
            self.assertEqual(list(path.parent.iterdir()), [path])


class QtTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        from bridge_loader import load_original_module
        original = load_original_module()
        cls.app = original.QApplication.instance() or original.QApplication(['io-qa'])

    def wait_for(self, predicate, timeout=4):
        deadline = time.monotonic() + timeout
        while not predicate() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(.003)
        self.assertTrue(predicate())


class HistoryPrefetchTests(QtTest):
    def setUp(self):
        import chat_backend
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'conversations.json'
        self.path.write_text(json.dumps([{'id': 'local', 'turns': [
            {'status': 'running', 'messages': [{'text': 'x' * 1100000}]}]}]), encoding='utf8')
        self.store_class = chat_backend.HistoryStore
        self.ui = SimpleNamespace(HistoryStore=self.store_class)
        self.context = patch.object(chat_backend, 'data_directory', return_value=self.path.parent)
        self.context.start()
        self.addCleanup(self.context.stop)

    def test_only_first_default_open_can_consume_the_fresh_store(self):
        future = io.prefetch_history(self.ui, self.path.parent, lambda: True)
        warmed = future.result(timeout=4)
        self.assertEqual(warmed.conversations[0]['turns'][0]['status'], 'interrupted')
        self.assertEqual(self.ui.HistoryStore(self.path.parent/'another').conversations, [])
        self.assertIs(self.ui.HistoryStore(None), warmed)
        self.assertIs(self.ui.HistoryStore, self.store_class)
        self.assertIsNot(self.ui.HistoryStore(), warmed)

    def test_changed_file_always_wins(self):
        future = io.prefetch_history(self.ui, self.path.parent, lambda: True)
        self.assertIsNotNone(future.result(timeout=4))
        self.path.write_text('[{"id":"new","turns":[]}]', encoding='utf8')
        self.assertEqual(self.ui.HistoryStore().conversations[0]['id'], 'new')

    def test_corrupt_history_cannot_be_replaced_by_a_blank_store(self):
        self.path.write_text('[' * 1100000, encoding='utf8')
        future = io.prefetch_history(self.ui,self.path.parent,lambda:True)
        with self.assertRaises(RuntimeError):
            future.result(timeout=4)
        with self.assertRaises(RuntimeError):
            self.ui.HistoryStore()
        self.assertEqual(self.path.stat().st_size,1100000)

    def test_no_background_load_for_idle_or_small_history(self):
        future = io.prefetch_history(self.ui, self.path.parent, lambda:False)
        self.assertIsNone(future.result(timeout=3))
        self.assertEqual(self.ui.HistoryStore().conversations[0]['id'],'local')
        self.path.write_text('[]', encoding='utf8')
        self.assertIsNone(io.prefetch_history(self.ui,self.path.parent,lambda:True))


class WriterTests(QtTest):
    def setUp(self):
        import chat_ui
        from PySide6.QtWidgets import QWidget
        from conversation_sync import make_controller_class
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.pet = QWidget()
        Controller = make_controller_class(chat_ui.ChatController, home=self.folder/'index')
        self.controller = Controller(self.pet, directory=self.folder/'pet')
        self.controller.conversation_sync.close()
        self.controller.save_timer.stop()
        self.store = self.controller.store
        self.writer = self.controller._history_writer
        self.store.conversations = [{'title':'测试','turns':[{'events':['first']}]}]
        self.addCleanup(self.dispose)

    def dispose(self):
        self.controller.shutdown()
        for widget in (self.controller.composer,self.controller.window,self.pet):
            widget.deleteLater()
        self.app.processEvents()

    def make_existing_file(self):
        self.store.path.parent.mkdir(parents=True, exist_ok=True)
        original = ('[\n  {"title":"原始记录","turns":[]}\n]\n').encode('utf-8')
        self.store.path.write_bytes(original)
        return original

    def test_bad_checksum_or_failed_rename_leaves_no_partial_backup(self):
        original = self.make_existing_file()
        for failure in (patch.object(io.hashlib, 'file_digest', return_value=io.hashlib.sha256(b'bad')),
                        patch.object(Path, 'rename', side_effect=PermissionError('locked')),
                        patch.object(io.os, 'fsync', side_effect=OSError('disk full'))):
            with failure, self.assertRaises(OSError):
                io.backup_history(self.store.path)
            self.assertEqual(self.store.path.read_bytes(), original)
            self.assertFalse(list((self.store.directory / 'backups').iterdir()))

    def test_backup_never_replaces_an_existing_backup(self):
        original = self.make_existing_file()
        with patch.object(io.time, 'time_ns', return_value=900):
            first = io.backup_history(self.store.path)
            self.store.path.write_bytes(b'["updated"]')
            with self.assertRaises(FileExistsError):
                io.backup_history(self.store.path)
        self.assertEqual(first.read_bytes(), original)

    def test_slow_backup_does_not_block_events_and_precedes_every_save(self):
        from PySide6.QtCore import QTimer
        original = self.make_existing_file()
        copying, release = threading.Event(), threading.Event()
        calls, events = [], []
        backup, save = io.backup_history, io.save_snapshot

        def delayed(*args):
            calls.append(('backup', threading.get_ident()))
            copying.set()
            release.wait(4)
            return backup(*args)

        def traced(*args, **kwargs):
            calls.append(('write', threading.get_ident()))
            return save(*args, **kwargs)

        with patch.object(io, 'backup_history', delayed), patch.object(io, 'save_snapshot', traced):
            try:
                self.controller._backup_history()
                self.assertTrue(copying.wait(2))
                self.assertFalse(self.controller._history_backup_done)
                for i in range(20):
                    self.controller._backup_history()
                    self.store.conversations[0]['title'] = str(i)
                    self.store.save()
                QTimer.singleShot(0, lambda: events.append(True))
                self.wait_for(lambda: bool(events))
                self.assertEqual(self.store.path.read_bytes(), original)
                self.assertEqual(len(calls), 1)
                self.assertNotEqual(calls[0][1], threading.get_ident())
            finally:
                release.set()
            self.wait_for(lambda: not self.writer.busy)
        self.assertEqual(calls, [('backup', calls[0][1]), ('write', calls[0][1])])
        self.assertTrue(self.controller._history_backup_done)
        self.assertEqual(self.writer.backup_path.read_bytes(), original)
        self.assertEqual(json.loads(self.store.path.read_bytes()), self.store.conversations)

    def test_startup_coalescing_and_direct_save_preserve_the_unmerged_file(self):
        from conversation_sync import make_controller_class
        from test_conversation_sync import cached_chat
        import chat_ui
        folder = self.folder / 'legacy'
        folder.mkdir()
        path = folder / 'conversations.json'
        original = json.dumps([cached_chat(), cached_chat('two', turn='turn-2')], ensure_ascii=False).encode()
        path.write_bytes(original)
        cls = make_controller_class(chat_ui.ChatController, home=self.folder / 'missing')
        other = cls(self.pet, directory=folder)
        try:
            other.conversation_sync.close()
            self.assertEqual(len(other.store.conversations), 1)
            other.store.save()
            self.assertTrue(other.shutdown())
            self.assertEqual(other._history_writer.backup_path.read_bytes(), original)
            self.assertEqual(json.loads(path.read_bytes()), other.store.conversations)
            self.assertEqual(len(list((folder / 'backups').iterdir())), 1)
        finally:
            other.shutdown()
            other.window.deleteLater()
            other.composer.deleteLater()

    def test_failure_holds_primary_and_retries_backup_before_saving(self):
        from PySide6.QtWidgets import QMessageBox
        original = self.make_existing_file()
        with patch.object(QMessageBox, 'warning') as warning, patch.object(
                io, 'backup_history', side_effect=PermissionError('locked')):
            self.controller._backup_history()
            self.store.save()
            self.wait_for(lambda: not self.writer.busy)
            self.assertEqual(self.store.path.read_bytes(), original)
            self.assertTrue(self.controller.dirty)
            self.assertFalse(self.controller._history_backup_done)
            self.assertEqual(self.writer.backup_failures, 1)
            self.assertEqual(self.writer.saved, 0)
            warning.assert_called_once()
        self.store.conversations[0]['title'] = 'latest'
        self.controller.flush()
        self.wait_for(lambda: not self.writer.busy)
        self.assertEqual(self.writer.backup_path.read_bytes(), original)
        self.assertEqual(json.loads(self.store.path.read_bytes()), self.store.conversations)

    def test_failed_backup_on_close_keeps_original_and_separate_latest_copy(self):
        from PySide6.QtWidgets import QMessageBox
        original = self.make_existing_file()
        with patch.object(QMessageBox, 'warning'), patch.object(
                io, 'backup_history', side_effect=OSError('fixture full')):
            self.controller._backup_history()
            self.store.save()
            self.store.conversations[0]['title'] = 'last'
            self.assertTrue(self.controller.shutdown())
            self.controller.shutdown()
        self.assertFalse(self.controller._history_backup_done)
        self.assertEqual(self.store.path.read_bytes(), original)
        self.assertEqual(json.loads(self.writer.recovery_path.read_bytes()), self.store.conversations)

    def test_external_replacement_after_backup_is_not_overwritten(self):
        from PySide6.QtWidgets import QMessageBox
        original = self.make_existing_file()
        self.controller._backup_history()
        self.wait_for(lambda: not self.writer.busy)
        self.assertEqual(self.writer.backup_path.read_bytes(), original)
        external = b'["external change"]'
        self.store.path.write_bytes(external)
        with patch.object(QMessageBox, 'warning'):
            self.store.save()
            self.wait_for(lambda: not self.writer.busy)
            self.assertTrue(self.controller.dirty)
            self.assertTrue(self.controller.shutdown())
        self.assertEqual(self.store.path.read_bytes(), external)
        self.assertEqual(json.loads(self.writer.recovery_path.read_bytes()), self.store.conversations)

    def test_replacement_during_copy_cannot_publish_a_backup(self):
        self.make_existing_file()
        digest = io.hashlib.file_digest

        def replace(*args):
            self.store.path.write_bytes(b'["externally updated"]')
            return digest(*args)
        with patch.object(io.hashlib, 'file_digest', side_effect=replace), self.assertRaises(OSError):
            io.backup_history(self.store.path)
        self.assertEqual(self.store.path.read_bytes(), b'["externally updated"]')
        self.assertFalse(list((self.store.directory / 'backups').iterdir()))

    def test_backup_queued_behind_an_earlier_save_is_not_skipped_on_close(self):
        self.make_existing_file()
        self.store.conversations[0]['title'] = 'before sync'
        self.store.save()
        self.controller._backup_history()
        self.store.conversations[0]['title'] = 'after sync'
        self.store.save()
        self.controller.shutdown()
        self.assertEqual(json.loads(self.writer.backup_path.read_bytes())[0]['title'], 'before sync')
        self.assertEqual(json.loads(self.store.path.read_bytes())[0]['title'], 'after sync')

    def test_slow_save_queues_only_latest_model_without_blocking_events(self):
        from PySide6.QtCore import QTimer
        started, release = threading.Event(), threading.Event()
        calls, frames = [], []
        save = io.save_snapshot
        def slow(path, value):
            calls.append((threading.get_ident(), value))
            started.set()
            release.wait(4)
            save(path, value)
        with patch.object(io,'save_snapshot',slow):
            try:
                self.store.save()
                self.assertTrue(started.wait(2))
                QTimer.singleShot(0, lambda: frames.append(1))
                for i in range(40):
                    self.store.conversations[0]['turns'][0]['events'].append(i)
                    self.controller.dirty = True
                    self.controller.flush()
                self.wait_for(lambda: bool(frames))
                self.assertEqual(len(calls),1)
                self.assertNotEqual(calls[0][0],threading.get_ident())
                self.assertEqual(calls[0][1][0]['turns'][0]['events'],['first'])
            finally:
                release.set()
            self.wait_for(lambda: not self.writer.busy)
        self.assertEqual(len(calls),2)
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf8')), self.store.conversations)

    def test_close_with_pending_write_restores_latest_state_once(self):
        self.store.save()
        self.store.conversations[0]['title']='pending'
        self.store.save()
        self.store.conversations[0]['title']='final'
        self.controller.dirty=True
        self.assertTrue(self.controller.shutdown())
        self.assertFalse(self.writer.busy)
        self.assertFalse(self.controller.dirty)
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf8')),self.store.conversations)
        self.assertTrue(self.controller.shutdown())

    def test_write_error_uses_engine_notification_and_next_flush_retries(self):
        from PySide6.QtWidgets import QMessageBox
        with patch.object(QMessageBox,'warning') as warning, patch.object(
                io,'save_snapshot',side_effect=OSError('disk unavailable')):
            self.controller.dirty=True
            self.controller.flush()
            self.wait_for(lambda:not self.writer.busy)
            self.assertTrue(self.controller.dirty)
            warning.assert_called_once()
        self.store.conversations[0]['title']='retry'
        self.controller.flush()
        self.wait_for(lambda:not self.writer.busy)
        self.assertFalse(self.controller.dirty)
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf8')),self.store.conversations)

    def test_shutdown_handles_write_failure_before_timer_fires(self):
        with patch.object(io,'save_snapshot',side_effect=PermissionError('fixture')):
            self.store.save()
            self.controller.shutdown()
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf8')),self.store.conversations)

    def test_direct_new_conversation_save_survives_immediate_exit(self):
        self.store.new(self.folder/'work')
        self.controller.shutdown()
        self.assertEqual(json.loads(self.store.path.read_text(encoding='utf8')),self.store.conversations)


class TaskReadTests(QtTest):
    def setUp(self):
        import desktop_task_sync
        from PySide6.QtCore import QObject
        self.gate = threading.Event()
        self.started = threading.Event()
        self.fail = False
        self.enabled = True
        self.excluded = set()
        self.calls = []
        self.events = []
        self.rows = []
        def read(excluded):
            self.calls.append((threading.get_ident(),excluded))
            rows = self.rows
            self.started.set()
            self.gate.wait(4)
            if self.fail:
                raise OSError('test database busy')
            return rows
        class Pet(QObject):
            settings = SimpleNamespace(value=lambda *a,**k:self.enabled)
            chat = None
            def task_started(owner):self.events.append(('start',threading.get_ident()))
            def task_finished(owner):self.events.append(('finish',threading.get_ident()))
            def task_completed(owner,*args):self.events.append(('done',threading.get_ident()))
            def task_progress(owner,*args):pass
        class Monitor(io.task_sync_class(desktop_task_sync.DesktopTaskSync)):
            def excluded(monitor):return self.excluded
            def history(monitor,snapshot,record):pass
        self.pet=Pet()
        self.monitor=Monitor(self.pet,reader=SimpleNamespace(snapshots=read),clock=lambda:1000)
        self.addCleanup(self.pet.deleteLater)
        self.addCleanup(self.monitor.stop)
        self.addCleanup(self.gate.set)

    def task(self,status='running'):
        return dict(key='t1',thread='thread',turn='turn',status=status,started=1000,
                    messages=[],final='done',alerts=[],error=None,step='test')

    def finish(self):
        self.gate.set()
        self.wait_for(lambda:self.monitor._pending_read is None)

    def test_pending_read_is_not_an_error_and_cannot_finish_a_task(self):
        self.rows=[self.task()]
        self.monitor.poll()
        self.assertTrue(self.started.wait(2))
        for _ in range(12):
            self.monitor.poll()
            self.app.processEvents()
        self.assertEqual(len(self.calls),1)
        self.assertNotEqual(self.calls[0][0],threading.get_ident())
        self.assertTrue(self.monitor.bootstrap)
        self.assertEqual(self.monitor.errors,0)
        self.finish()
        self.assertIn('t1',self.monitor.running)
        self.gate.clear()
        self.rows=[self.task('completed')]
        self.monitor.poll()
        self.app.processEvents()
        self.assertIn('t1',self.monitor.running)
        self.finish()
        self.assertEqual([e[0] for e in self.events].count('done'),1)
        self.assertTrue(all(ident==threading.get_ident() for _,ident in self.events))

    def test_excluded_thread_change_discards_result_then_refreshes(self):
        self.rows=[self.task()]
        self.monitor.poll()
        self.assertTrue(self.started.wait(2))
        self.excluded.add('thread')
        self.rows=[]
        self.finish()
        self.assertFalse(self.monitor.running)
        self.assertFalse(self.events)
        self.assertEqual([x for _,x in self.calls],[frozenset(),frozenset({'thread'})])

    def test_real_error_preserves_activity_and_success_clears_error(self):
        self.rows=[self.task()]
        self.monitor.poll()
        self.finish()
        self.fail=True
        self.monitor.poll()
        self.finish()
        self.assertEqual(self.monitor.errors,1)
        self.assertEqual(self.monitor.running,{'t1'})
        self.fail=False
        self.monitor.poll()
        self.finish()
        self.assertEqual(self.monitor.errors,0)

    def test_disabled_sync_and_shutdown_ignore_late_results(self):
        self.rows=[self.task()]
        self.monitor.poll()
        self.assertTrue(self.started.wait(2))
        self.enabled=False
        self.finish()
        self.assertTrue(self.monitor.bootstrap)
        self.assertFalse(self.events)
        self.enabled=True
        self.gate.clear()
        self.started.clear()
        self.monitor.poll()
        self.assertTrue(self.started.wait(2))
        future=self.monitor._pending_read[0]
        self.monitor.stop()
        self.gate.set()
        future.result(timeout=3)
        self.app.processEvents()
        self.assertFalse(self.events)
        self.assertFalse(self.monitor._ready.isActive())
        self.assertIsNone(self.monitor._executor)
