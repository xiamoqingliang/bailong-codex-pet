"""Full Bailong companion with its own attached controls.

Codex's dedicated list entry selects this mode. The native Mini is managed
separately by the supervisor; its geometry never controls or moves this pet.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time

DIRECTORY = Path(__file__).resolve().parent
STATE_FILE = DIRECTORY / "codex-state.json"
STOP_FILE = DIRECTORY / "pet.stop"
STATUS_FILE = DIRECTORY / "pet-status.json"
LAYOUT_FILE = DIRECTORY / "bridge-layout.json"
_STARTUP_STAGE = "bridge-import"
_LAST_SELECTION = None
_LAST_SELECTION_AT = None
_LAST_SELECTION_CONTEXT = None


def write_json(path, value):
    temporary = None
    try:
        # Shutdown's watchdog can publish while Qt finishes its last update.
        # Each writer owns its temporary file; no shared lock can hold up exit.
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=f".{path.name}.{os.getpid()}.", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
        for attempt in range(3):
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.01)
    finally:
        # Never remove a concurrent writer's file, including after failure.
        try:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        except OSError:
            pass


def save_status(value):
    write_json(STATUS_FILE, {"stage": _STARTUP_STAGE, **value})


def read_layout_position(path):
    """Ignore damaged saved layouts, including values QPoint cannot represent."""
    try:
        layout = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    position = layout.get("position") if isinstance(layout, dict) else None
    if (isinstance(position, list) and len(position) == 2
            and all(type(number) is int and -(2**31) <= number < 2**31 for number in position)):
        return position
    return None


def force_shutdown_exit(reason, host_pid):
    """Retire this worker after its cleanup budget, preserving why it closed."""
    try:
        save_status({"pid": os.getpid(), "phase": "stopped", "updatedAt": time.time(),
                     "exitReason": reason or "error", "exitHostPid": host_pid,
                     "exitWatchdogExpired": True, "visible": False,
                     "toolbarVisible": False, "trayVisible": False})
    finally:
        # No Qt methods here: this runs even when its main thread is blocked.
        # A failed status write must not strand the singleton process forever.
        os._exit(0)


def report_stage(stage, phase="initializing"):
    global _STARTUP_STAGE
    _STARTUP_STAGE = stage
    save_status({"pid": os.getpid(), "phase": phase, "updatedAt": time.time()})


def log_error():
    """Keep one bounded structural error report, never messages or source lines."""
    error = sys.exception()
    frames = []
    trace = error.__traceback__ if error is not None else None
    while trace is not None:
        code = trace.tb_frame.f_code
        frames.append({"file": Path(code.co_filename).name[:100],
                       "line": trace.tb_lineno, "function": code.co_name[:100]})
        frames = frames[-12:]
        trace = trace.tb_next
    report = {"pid": os.getpid(), "stage": _STARTUP_STAGE, "updatedAt": time.time(),
              "errorType": type(error).__name__[:100] if error is not None else "UnknownError",
              "frames": frames}
    code = getattr(error, "winerror", None)
    if type(code) is int:
        report["winerror"] = code
    try:
        # Replace the last error instead of appending raw tracebacks forever.
        write_json(DIRECTORY / "pet-errors.log", report)
    except OSError:
        pass


def record_startup_failure():
    log_error()
    try:
        save_status({"pid": os.getpid(), "phase": "error", "updatedAt": time.time(),
                     "exitReason": "error", "errorType": type(sys.exception()).__name__[:100]})
    except OSError:
        pass


try:
    if __name__ == "__main__":
        report_stage("bridge-import")
    from bridge_policy import full_mode_visible
    from pet_lifecycle import ExitWatchdog, PetLifecycle
    from native_visibility import (BoundedStateFile, mask_ready, observer_generation,
                                   request_visibility, valid_observer_state)
    _STATE_READER = BoundedStateFile(max_age=15.0, validator=valid_observer_state)
except Exception:
    if __name__ != "__main__":
        raise
    record_startup_failure()
    raise SystemExit(1)


def read_state(*, now=None, monotonic_now=None):
    global _LAST_SELECTION, _LAST_SELECTION_AT, _LAST_SELECTION_CONTEXT
    now = time.time() if now is None else now
    monotonic_now = time.monotonic() if monotonic_now is None else monotonic_now
    generation = observer_generation(DIRECTORY, now=now, monotonic_now=monotonic_now)
    if generation is None:
        _STATE_READER.clear()
        _LAST_SELECTION = _LAST_SELECTION_AT = _LAST_SELECTION_CONTEXT = None
        return None
    value = _STATE_READER.read(STATE_FILE, now=now, monotonic_now=monotonic_now,
                               generation=generation["generation"], minimum_mtime=generation["minimumMtime"])
    if value is None:
        return None
    value["_observerGeneration"] = generation["generation"]
    context = (str(STATE_FILE), generation["generation"], value.get("pid"), value.get("appStartedAt"))
    if context != _LAST_SELECTION_CONTEXT:
        _LAST_SELECTION = _LAST_SELECTION_AT = None
        _LAST_SELECTION_CONTEXT = context
    if value.get("selectionKnown") is True:
        _LAST_SELECTION = dict(value)
        _LAST_SELECTION_AT = _STATE_READER.verified_at
        return value
    # A failed metadata projection is not a user choice. Keep only the last
    # verified selection fields briefly; explicit Hide/None/new IDs win now.
    explicit_change = (value.get("running") is False or value.get("overlayOpen") is False
                       or value.get("nativePetVisible") is False
                       or _LAST_SELECTION is not None and value.get("selectedAvatarId") not in
                       (None, _LAST_SELECTION.get("selectedAvatarId")))
    if explicit_change:
        _LAST_SELECTION = _LAST_SELECTION_AT = None
        return value
    if (_LAST_SELECTION is not None and _LAST_SELECTION_AT is not None
            and 0 <= monotonic_now - _LAST_SELECTION_AT <= 1.0):
        for key in ("selectionKnown", "selectedAvatarId", "nativePetVisible", "fullBailongMigratedIds"):
            if key in _LAST_SELECTION:
                value[key] = _LAST_SELECTION[key]
    return value


def main():
    report_stage("original-import")
    from bridge_loader import load_original_module
    original = load_original_module()
    from v051_behavior import V051Behavior, MetadataActivityDriver, configure_preferences
    configure_preferences(original)
    report_stage("integration-import")
    from desktop_chat_link import install_desktop_chat_link
    install_desktop_chat_link(original)
    from conversation_sync import install_conversation_sync
    install_conversation_sync(original)
    from asset_source import configure_asset_source
    asset_status = configure_asset_source(original)
    from bailong_toolbar import create_toolbar
    from activity_cards import create_activity_cards
    from dock_controls import create_dock_controls
    from activity_runtime import ActivityRuntime
    report_stage("qt-init")
    app = original.QApplication([str(Path(__file__).resolve())])
    app.setQuitOnLastWindowClosed(False)
    from bailong_theme import configure_fonts
    configure_fonts(app)

    report_stage("singleton")
    connection = original.QLocalSocket()
    connection.connectToServer("bailong-desktop-pet-v1")
    if connection.waitForConnected(200):
        connection.disconnectFromServer()
        save_status({"pid": os.getpid(), "phase": "existing-pet", "updatedAt": time.time()})
        return 0
    server = original.QLocalServer()
    original.QLocalServer.removeServer("bailong-desktop-pet-v1")
    if not server.listen("bailong-desktop-pet-v1"):
        raise RuntimeError("Could not acquire the original pet singleton endpoint")

    report_stage("loading-animations", "loading-animations")
    save_status({"pid": os.getpid(), "phase": "loading-animations", "updatedAt": time.time(), **asset_status})

    starting_state = read_state()
    starting_host = starting_state.get("pid") if starting_state else None
    starting_host_birth = starting_state.get("appStartedAt") if starting_state else None

    class LoadingCancelled(Exception):
        def __init__(self, reason):
            self.reason = reason

    def check_loading_host():
        nonlocal starting_host, starting_host_birth
        if STOP_FILE.exists():
            raise LoadingCancelled("supervisor-stop")
        state = read_state()
        if state and state.get("running") is False:
            raise LoadingCancelled("codex-closed")
        if state and state.get("running") is True:
            birth = state.get("appStartedAt")
            if starting_host is not None and (
                    state.get("pid") != starting_host or
                    starting_host_birth is not None and birth is not None and birth != starting_host_birth):
                raise LoadingCancelled("codex-closed")
            starting_host = state.get("pid")
            if starting_host_birth is None:
                starting_host_birth = birth

    from animation_stream import StreamedAnimations

    class LinkedPet(PetLifecycle, V051Behavior, StreamedAnimations, original.Pet):
        toolbar = None
        activity_driver = None
        loading = True
        _read_bridge_state = staticmethod(read_state)
        _finish_exit = staticmethod(lambda: original.QApplication.exit(0))

        def __init__(self):
            self._exit_watchdog = ExitWatchdog(
                lambda: force_shutdown_exit(self.exit_reason, self.exit_host_pid))
            super().__init__()

        def _request_native_visibility(self, visible, state):
            return request_visibility(DIRECTORY, visible, state)

        def _native_can_show(self, state):
            return full_mode_visible(state) and mask_ready(DIRECTORY, state)

        def _publish_closing(self):
            self.cancel_decode()
            save_status({"pid": os.getpid(), "phase": "closing", "updatedAt": time.time(),
                         "exitReason": self.exit_reason, "exitHostPid": self.exit_host_pid,
                         "visible": False, "toolbarVisible": False, "trayVisible": False})

        def load(self, item):
            if self.loading:
                check_loading_host()
            frames = super().load(item)
            if self.loading:
                check_loading_host()
            return frames

        def idle(self):
            if self.activity_driver is not None and self.activity_driver.on_idle():
                return
            super().idle()

        def constrained_position(self, position, pointer=None):
            point = super().constrained_position(position, pointer)
            if self.toolbar is not None:
                point = self.toolbar.constrained_owner_position(point, pointer)
            return point

    try:
        check_loading_host()
        if (app.platformName() != 'offscreen'
                and original.QSettings().value('syncCodexTasks', True, type=bool)):
            import chat_ui
            from chat_backend import data_directory
            from activity_source import snapshot
            from background_io import prefetch_history

            def active_desktop_task():
                current = snapshot(app_started_at=starting_host_birth)
                return any(not item['external'] and item['state'] == 'running'
                           for item in current['sessions'])

            prefetch_history(chat_ui, data_directory(), active_desktop_task)
        widget = LinkedPet()
        check_loading_host()
        widget.loading = False
        widget.host_pid = starting_host
        widget.host_app_started_at = starting_host_birth
    except LoadingCancelled as cancelled:
        # Construction has not entered app.exec(). Retire its loading dialog
        # and any partially prepared tray as soon as the host closes.
        for window in app.topLevelWidgets():
            window.hide()
            tray = getattr(window, "tray", None)
            if tray is not None:
                tray.hide()
        server.close()
        save_status({"pid": os.getpid(), "phase": "stopped", "updatedAt": time.time(),
                     "exitReason": cancelled.reason, "exitHostPid": starting_host})
        return 0
    report_stage("controls-init")
    widget.native_sync_ready = True
    toolbar = create_toolbar(original, widget)
    activity_cards = create_activity_cards(original, widget, on_activate=lambda key: activity_runtime.activate(key))
    widget.activity_cards = activity_cards
    widget.toolbar = toolbar
    widget.dock_controls = create_dock_controls(widget)
    activity_driver = MetadataActivityDriver(original, widget,
                                              is_popup_open=lambda: bool(original.QApplication.activePopupWidget()))
    widget.activity_driver = activity_driver
    activity_runtime = ActivityRuntime(original, widget, activity_cards, activity_driver)
    position = read_layout_position(LAYOUT_FILE)
    if position is not None:
        widget.move(widget.constrained_position(original.QPoint(*position)))

    class FollowSelection:
        def __init__(self):
            self.last_active = None
            self.last_native_open = None
            self.last_report = 0.0
            self.last_signature = None
            self.last_position = None
            self.last_tick = None
            self.long_ticks = 0
            self.very_long_ticks = 0
            self.max_tick_ms = 0
            widget.tick.timeout.connect(self.measure_tick)
            self.timer = original.QTimer()
            self.timer.setInterval(300)
            self.timer.timeout.connect(self.update)
            self.timer.start()

        def measure_tick(self):
            # Observe the existing animation timer without adding a polling
            # loop. The counters describe event-loop gaps, not video FPS.
            now = time.monotonic()
            if self.last_tick is not None:
                delay = (now - self.last_tick) * 1000
                self.max_tick_ms = max(self.max_tick_ms, delay)
                self.long_ticks += delay > 50
                self.very_long_ticks += delay > 100
            self.last_tick = now

        def update(self):
            try:
                if widget.exit_reason is not None:
                    return
                if STOP_FILE.exists():
                    toolbar.set_active(False)
                    activity_cards.set_active(False)
                    widget.request_exit("supervisor-stop")
                    return
                state = read_state()
                if not widget.follow_host(state):
                    return
                active = widget.allow_native_visible(state, full_mode_visible(state) and mask_ready(DIRECTORY, state))
                if state and state.get("running") is False:
                    widget.request_exit("codex-closed")
                    return

                native_open = bool(state and state.get("overlayOpen"))
                show_request = native_open and self.last_native_open is not True
                if not active:
                    toolbar.set_active(False)
                    if not widget.manual_hidden:
                        widget.apply_native_hidden(True)
                elif self.last_active is not True or show_request or widget.manual_hidden:
                    widget.apply_native_hidden(False)
                widget.dock_controls.refresh()
                if not widget.isVisible() or not widget.tick.isActive():
                    self.last_tick = None
                toolbar.sync_visibility(active)
                activity_runtime.poll(active, state)
                self.last_active = active
                if state is not None:
                    self.last_native_open = native_open

                position = [widget.x(), widget.y()]
                if active and not widget.dragging and position != self.last_position:
                    write_json(LAYOUT_FILE, {"position": position})
                    self.last_position = position

                signature = (active, bool(widget.manual_hidden), bool(widget.fullscreen_hidden),
                             widget.isVisible(), toolbar.isVisible(), *position,
                             len(activity_cards.sessions), activity_driver.state, activity_runtime.available,
                             widget.bubble.isVisible(), widget.bubble_timer.isActive(),
                             bool(getattr(widget, 'notification_bubble', None) and widget.notification_bubble.isVisible()))
                if signature != self.last_signature or time.monotonic() - self.last_report >= 5:
                    history_writer = getattr(widget.chat, '_history_writer', None)
                    save_status({
                        "pid": os.getpid(), "phase": "running", "updatedAt": time.time(),
                        "mode": "dedicated-toolbar", "upstreamVersion": "0.5.1", "fullSelected": active,
                        "dockEdge": widget.dock_edge, "sizePercent": widget.size_percent,
                        "fixedPet": widget.fixed_pet,
                        "petOnly": widget.pet_only,
                        "dockControlsVisible": widget.dock_controls.visible,
                        "desktopSyncRunningCount": len(widget.desktop_sync.running),
                        "desktopSyncErrorCount": widget.desktop_sync.errors,
                        "taskActive": widget.task_active,
                        "observerFresh": state is not None,
                        "manualHidden": bool(widget.manual_hidden),
                        "fullscreenHidden": bool(widget.fullscreen_hidden),
                        "visible": widget.isVisible(), "position": position,
                        "trayVisible": widget.tray.isVisible(),
                        "windowId": int(widget.winId()),
                        "toolbarVisible": toolbar.isVisible(), "toolbarWindowId": int(toolbar.winId()),
                        "toolbarPosition": [toolbar.x(), toolbar.y()],
                        "toolbarSize": [toolbar.width(), toolbar.height()],
                        **widget.animation_status(), "interactionVariants": len(widget.variants),
                        "originalEngine": True, "nativeMiniGeometryModified": False,
                        "chatBusy": bool(getattr(getattr(widget, 'chat', None), 'busy', False)),
                        "chatTransport": "codex-desktop-owner-stream",
                        "chatHistorySyncAvailable": getattr(getattr(widget.chat, "conversation_sync", None), "available", None),
                        "chatHistorySyncError": getattr(getattr(widget.chat, "conversation_sync", None), "error_type", None),
                        "taskReadsInBackground": getattr(widget.desktop_sync, '_background_reader', False),
                        "historyWritesInBackground": history_writer is not None,
                        "historyWritesCompleted": getattr(history_writer, 'saved', 0),
                        "historyWriteFailures": getattr(history_writer, 'failures', 0),
                        "historyBackupVerified": getattr(history_writer, 'backup_path', None) is not None,
                        "historyBackupFailures": getattr(history_writer, 'backup_failures', 0),
                        "lastHistoryCaptureMs": getattr(history_writer, 'capture_ms', 0),
                        "lastTaskReadMs": getattr(widget.desktop_sync, 'last_read_ms', 0),
                        "lastTaskApplyMs": getattr(widget.desktop_sync, 'last_apply_ms', 0),
                        "uiGapsOver50ms": self.long_ticks,
                        "uiGapsOver100ms": self.very_long_ticks,
                        "maxUiGapSinceReportMs": round(self.max_tick_ms, 1),
                        "chatHistoryVisibleConversations": sum(not chat.get("codexHidden") for chat in widget.chat.store.conversations) if widget.chat else 0,
                        "chatHistoryTurns": sum(len(chat.get("turns", [])) for chat in widget.chat.store.conversations if not chat.get("codexHidden")) if widget.chat else 0,
                        **asset_status,
                        **activity_runtime.diagnostics(),
                        "externalActivityState": activity_driver.state,
                        "externalActivityAnimation": activity_driver.last_action,
                        "externalActivityError": activity_driver.last_error,
                        "activityCardsVisible": activity_cards.isVisible(),
                        "activityCardsWindowId": int(activity_cards.winId()),
                        "quotaResultVisible": bool(widget.quota_panel is not None and widget.quota_panel.isVisible()),
                        "settingsVisible": bool(widget.settings_panel is not None and widget.settings_panel.isVisible()),
                        "originalBubbleVisible": widget.bubble.isVisible(),
                        "originalBubbleRemainingMs": widget.bubble_timer.remainingTime(),
                        "notificationVisible": bool(getattr(widget, 'notification_bubble', None) and widget.notification_bubble.isVisible()),
                        "notificationPosition": ([widget.notification_bubble.x(), widget.notification_bubble.y()]
                                                 if getattr(widget, 'notification_bubble', None) else None),
                        "windowLayerOrder": widget.window_policy().last_order,
                        "deferredPopup": (widget.window_policy().pending[0] if widget.window_policy().pending else None),
                        "uiMotionSpeed": 0.5,
                        "uiMotionComplete": True,
                        "activeUiMotions": sum(motion.active() or motion.size_animation is not None
                                               for motion in getattr(widget, '_ui_motions', ())),
                    })
                    self.last_report = time.monotonic()
                    self.last_signature = signature
                    self.max_tick_ms = 0
            except Exception:
                log_error()

    follower = FollowSelection()

    def reveal_existing():
        while server.hasPendingConnections():
            socket = server.nextPendingConnection()
            if socket:
                socket.disconnectFromServer()
                socket.deleteLater()
        if full_mode_visible(read_state()):
            follower.last_active = None
            follower.update()

    report_stage("running", "running")
    server.newConnection.connect(reveal_existing)
    follower.update()
    # A host can close while the original constructor preloads animations.
    # exit() before exec() has no effect; do not enter a new loop after cleanup.
    try:
        result = 0 if widget.exit_reason is not None else app.exec()
    finally:
        widget.desktop_sync.stop()
        writer = getattr(getattr(widget, 'chat', None), '_history_writer', None)
        if writer is not None:
            writer.close()
        widget.close_decoder()
        activity_runtime.close()
        server.close()
    save_status({"pid": os.getpid(), "phase": "stopped", "updatedAt": time.time(),
                 "exitReason": widget.exit_reason or "user", "exitHostPid": widget.exit_host_pid or widget.host_pid})
    widget._exit_watchdog.cancel()
    return result


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        record_startup_failure()
        raise SystemExit(1)
