"""Stop a simulated Desktop turn without opening a real pipe, chat or window."""
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from desktop_chat_link import make_session_class
from desktop_chat_window import DesktopChatWindow
from desktop_ipc import DesktopOutcomeUnknown, DesktopPipeMissing, DesktopRequestError, DesktopUnavailable
from test_desktop_chat_link import Cancelled, FakeClock, Ipc, OriginalSession, snapshot
from test_desktop_chat_window import History, turn


class ChatCancelTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.cancel = Event()
        self.ipc = Ipc(self.clock)
        self.ipc.interrupt = Mock(return_value={})
        self.actions = []

    def session(self, *, window=None, on_bound=None):
        def emit(kind, value):
            if kind == "codex_turn":
                if on_bound:
                    on_bound()
                self.cancel.set()

        backend = SimpleNamespace(CodexSession=OriginalSession, TaskCancelled=Cancelled)
        session = make_session_class(backend, client_factory=lambda: self.ipc,
                    window_factory=lambda *args: window, open_thread=lambda thread_id: None,
                    clock=self.clock, sleep=self.clock.sleep)
        return session("fixture-cwd", "thread-1", cancel=self.cancel, emit=emit)

    def native_session(self, *, before_stop=None, after_stop=None, open_thread=None):
        self.ipc.connect = Mock(side_effect=DesktopPipeMissing("fixture"))
        self.history = History()
        window = DesktopChatWindow(self.cancel, open_thread or Mock(), reader=self.history)
        window.connect = lambda: None

        def invoke(operation, before_commit, *, prompt=None):
            before_commit()
            self.actions.append(operation)
            if operation == "send":
                self.history.turns.append(turn("new-turn", prompt, status="running"))
            elif after_stop:
                after_stop()

        window._invoke = invoke
        return self.session(window=window, on_bound=before_stop)

    def assert_stop_error(self, session, message):
        # TaskCancelled is itself a RuntimeError. The worker marks only the
        # former as interrupted and shows the "stopped" notification.
        with self.assertRaisesRegex(RuntimeError, message) as raised:
            session.run("fixture")
        self.assertNotIsInstance(raised.exception, Cancelled)

    def test_window_unreadable_before_stop_never_clicks(self):
        def unavailable():
            self.history.read = Mock(return_value={"available": False, "threads": {}})

        self.assert_stop_error(self.native_session(before_stop=unavailable), "未能发出停止请求")
        self.assertEqual(self.actions, ["send"])
        self.assertEqual(self.history.turns[0]["status"], "running")

    def test_window_cannot_reopen_target_before_stop(self):
        reopen = Mock(side_effect=OSError("fixture"))
        self.assert_stop_error(self.native_session(open_thread=reopen), "未能发出停止请求")
        reopen.assert_called_once_with("thread-1")
        self.assertEqual(self.actions, ["send"])

    def test_window_disappears_after_click_outcome_unknown(self):
        def disappeared():
            self.history.read = Mock(return_value={"available": True, "threads": {}})

        self.assert_stop_error(self.native_session(after_stop=disappeared), "未能确认停止结果")
        self.assertEqual(self.actions, ["send", "stop"])

    def test_window_confirmed_interrupted(self):
        def stopped():
            self.history.turns[0]["status"] = "interrupted"

        with self.assertRaisesRegex(Cancelled, "已停止"):
            self.native_session(after_stop=stopped).run("fixture")
        self.assertEqual(self.actions, ["send", "stop"])

    def assert_ipc_once(self):
        self.ipc.interrupt.assert_called_once_with("thread-1", "new-turn")
        self.assertEqual(sum(call[0] == "start_turn" for call in self.ipc.calls), 1)
        self.assertTrue(self.ipc.closed)

    def test_ipc_rejection(self):
        self.ipc.interrupt.side_effect = DesktopRequestError("fixture")
        self.assert_stop_error(self.session(), "拒绝了停止请求")
        self.assert_ipc_once()

    def test_ipc_unknown_delivery(self):
        self.ipc.interrupt.side_effect = DesktopOutcomeUnknown("fixture")
        self.assert_stop_error(self.session(), "未能确认停止结果")
        self.assert_ipc_once()

    def test_ipc_receipt_and_other_turn_interruption_cannot_confirm_stop(self):
        self.ipc.after_send = [snapshot("thread-1", 2, "other-turn", "interrupted")]
        self.assert_stop_error(self.session(), "未能确认停止结果")
        self.assertLess(self.clock.value, 6)
        self.assert_ipc_once()

    def test_ipc_disconnect_during_confirmation(self):
        self.ipc.after_send = []
        self.ipc.receive_error = DesktopUnavailable("fixture")
        self.assert_stop_error(self.session(), "未能确认停止结果")
        self.assert_ipc_once()

    def test_ipc_interrupted_after_receipt(self):
        self.ipc.after_send = [snapshot("thread-1", 2, "new-turn", "interrupted")]
        with self.assertRaises(Cancelled):
            self.session().run("fixture")
        self.assertFalse(self.ipc.changes)
        self.assert_ipc_once()

    def test_ipc_completion_wins_stop_race(self):
        self.assertEqual(self.session().run("fixture")["text"], "final output")
        self.assert_ipc_once()

    def test_ipc_failure_wins_stop_race(self):
        self.ipc.after_send = [snapshot("thread-1", 2, "new-turn", "failed")]
        self.assert_stop_error(self.session(), "Codex 未能完成任务")
        self.assert_ipc_once()
