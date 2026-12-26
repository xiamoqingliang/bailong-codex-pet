"""Check reusable worker sessions without creating a real desktop task."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from conversation_sync import make_controller_class


class RecordingController:
    def submit(self, prompt):
        self.received = self.worker.session


class SessionBindingTests(unittest.TestCase):
    def setUp(self):
        controller = make_controller_class(RecordingController, background=False)
        self.controller = c = object.__new__(controller)
        c._active_removed = c.busy = c.closing = False
        self.session = SimpleNamespace(thread_id=None, cwd='folder-a', close=Mock())
        c.worker = SimpleNamespace(session=self.session, isRunning=Mock(return_value=False))
        c.active = {'threadId': None, 'cwd': 'folder-b'}

    def test_failed_new_thread_cannot_reuse_an_old_folder(self):
        self.controller.submit('fixture')
        self.assertIsNone(self.controller.received)
        self.session.close.assert_called_once_with()

    def test_active_worker_is_never_closed_by_a_second_submission(self):
        self.controller.worker.isRunning.return_value = True
        self.controller.submit('fixture')
        self.session.close.assert_not_called()

    def test_bound_session_reuse_requires_the_current_directory(self):
        self.controller.active['threadId'] = self.session.thread_id = 'thread-1'
        self.controller.active['cwd'] = 'folder-a'
        self.controller.submit('fixture')
        self.assertIs(self.controller.received, self.session)
        self.controller.active['cwd'] = 'folder-b'
        self.controller.submit('fixture')
        self.assertIsNone(self.controller.received)
        self.session.close.assert_called_once_with()
