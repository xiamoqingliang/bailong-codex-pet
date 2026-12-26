"""Non-blocking local task metadata feed for the companion UI.

The only persisted diagnostics are counts and availability. Task titles/routes
stay in memory, and no chat transcript or tool payload is read here.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
import subprocess
import time
from urllib.parse import urlparse, unquote

from activity_source import MAX_ROOTS, snapshot

BASE = Path(__file__).resolve().parent
POLL_SECONDS = 2.0
STALE_SECONDS = 8.0
TERMINAL_SECONDS = 60.0
ACTIVE_STATES = ('running', 'needs_input')
TERMINAL_STATES = ('completed', 'failed')
ENDED_STATES = TERMINAL_STATES + ('idle',)


def apply_ui_hints(sessions, hints):
    """Use explicit native status only for a uniquely identified known root."""
    counts = Counter(item.get('title') for item in sessions)
    valid_hints = [item for item in hints if isinstance(item, dict)
                   and isinstance(item.get('title'), str) and item['title'].strip()
                   and item['title'] != '未命名任务'
                   and item.get('state') in ('running', 'needs_input', 'failed')]
    hint_counts = Counter(item['title'] for item in valid_hints)
    by_title = {item['title']: item['state'] for item in valid_hints if hint_counts[item['title']] == 1}
    result = []
    for item in sessions:
        updated = dict(item)
        title = item.get('title')
        hint = None if item.get('external') else by_title.get(title)
        promote = (item.get('state') in ('idle', 'completed', 'failed', 'unknown')
                   and hint in ('running', 'needs_input'))
        if counts[title] == 1 and hint is not None and (item.get('state') == 'running' or promote):
            updated['state'] = hint
            updated['stateEvidence'] = 'native-ui-label'
            if promote:
                # This is evidence of current activity, not a new SQL turn.
                updated['activity_token'] = 'native-ui:' + str(item.get('turn_id') or '')
        result.append(updated)
    return result


@dataclass
class _InferredActivity:
    baseline_turn: str | None
    baseline_completed_at: float | None
    observed_at: float
    last_seen: float
    linked_turn: str | None
    baseline_was_active: bool

    def matches_end(self, item, observed_at):
        turn = item.get('turn_id')
        if not turn:
            return False
        if self.linked_turn is not None:
            return turn == self.linked_turn
        # A lingering sidebar label can mask the first terminal snapshot of
        # the exact indexed turn we were already following.
        if self.baseline_was_active and turn == self.baseline_turn:
            return True
        completed_at = item.get('completed_at')
        return (type(completed_at) in (int, float)
                and int(self.observed_at) <= completed_at <= observed_at + 1
                and (turn != self.baseline_turn or completed_at != self.baseline_completed_at))


class ActivityReducer:
    """Keep active tasks and bounded new completion/failure notifications."""
    def __init__(self):
        self.previous = {}
        self.terminal_until = {}
        self.inferred_turns = set()
        self.inferred_activity = {}
        self.cards = []
        self.last_observed_at = None

    def accept(self, sessions, now, *, observed_at=None):
        observed_at = time.time() if observed_at is None else observed_at
        cards = []
        current = {}
        current_turns = set()
        for item in sessions:
            key = item.get('key')
            if not key:
                continue
            base_token = (key, item.get('turn_id'))
            current_turns.add(base_token)
            activity_token = item.get('activity_token')
            token = (key, activity_token or item.get('turn_id'))
            state = item.get('state')
            inferred = self.inferred_activity.get(key)
            if inferred is not None and now - inferred.last_seen >= TERMINAL_SECONDS:
                self.inferred_activity.pop(key)
                inferred = None
            if activity_token:
                self.inferred_turns.add(base_token)
                if state in ACTIVE_STATES:
                    linked_turn = (activity_token.removeprefix('linked-turn:')
                                   if activity_token.startswith('linked-turn:') else None)
                    if inferred is None or (linked_turn is not None
                                            and inferred.linked_turn not in (None, linked_turn)):
                        inferred = _InferredActivity(
                            item.get('turn_id'), item.get('completed_at'), observed_at, now, linked_turn,
                            baseline_was_active=self.previous.get(base_token) in ACTIVE_STATES)
                        self.inferred_activity[key] = inferred
                    else:
                        inferred.last_seen = now
                        if linked_turn is not None:
                            inferred.linked_turn = linked_turn
            elif state in ACTIVE_STATES:
                # A fresh root turn restores normal completion tracking.
                self.inferred_turns.discard(base_token)
                self.inferred_activity.pop(key, None)
                inferred = None

            inferred_ended = bool(inferred is not None and not activity_token
                                  and state in ENDED_STATES
                                  and inferred.matches_end(item, observed_at))
            if inferred_ended:
                self.inferred_turns.discard(base_token)
                self.inferred_activity.pop(key, None)
            previous = self.previous.get(token)
            if state in TERMINAL_STATES and not activity_token:
                completed_at = item.get('completed_at')
                finished_between_polls = (item.get('external') and previous not in TERMINAL_STATES
                                          and self.last_observed_at is not None
                                          and type(completed_at) in (int, float)
                                          and int(self.last_observed_at) <= completed_at <= observed_at)
                if previous in ACTIVE_STATES or inferred_ended or finished_between_polls:
                    self.terminal_until[token] = now + TERMINAL_SECONDS
            current[token] = state
            show = state in ACTIVE_STATES
            if state in TERMINAL_STATES:
                show = (self.terminal_until.get(token, 0) > now
                        or (inferred is None and base_token not in self.inferred_turns
                            and item.get('initial_visible')))
            if show:
                cards.append(dict(item))
            elif inferred is not None and not inferred_ended and now - inferred.last_seen < STALE_SECONDS:
                # The activity signal can disappear before the index reports its result.
                cards.append(dict(item, state='unknown'))
        self.previous = current
        self.inferred_turns.intersection_update(current_turns)
        keys = {key for key, _ in current_turns}
        self.inferred_activity = {key: activity for key, activity in self.inferred_activity.items() if key in keys}
        self.terminal_until = {token: deadline for token, deadline in self.terminal_until.items()
                               if token in current and deadline > now}
        self.cards = cards
        self.last_observed_at = observed_at
        return cards

    def unknown(self):
        return [dict(item, state='unknown') for item in self.cards]


class ActivityRuntime:
    def __init__(self, original, pet, cards, animation, opener=None):
        self.original = original
        self.pet = pet
        self.cards = cards
        self.animation = animation
        self.opener = opener
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-activity')
        self.future = None
        self.reducer = ActivityReducer()
        self.routes = {}
        self.sessions = []
        self.animation_sessions = []
        self.last_good_at = None
        self.next_poll = 0.0
        self.active = False
        self.context = None
        self.epoch = 0
        self.available = False
        self.reason = 'not-started'
        self.truncated = False
        self.ui_hint_count = 0
        self.ui_promotion_count = 0
        self._ui_cache = []
        self._ui_at = 0.0
        self._ui_context = None
        self.closed = False
        self.last_open_succeeded = None
        self.last_open_at = None

    def _collect(self, process_id, app_started_at):
        observed_at = time.time()
        result = snapshot(app_started_at=app_started_at, now=observed_at)
        result['capturedAt'] = observed_at
        result['uiHintCount'] = 0
        result['uiPromotionCount'] = 0
        if not result.get('available'):
            return result
        sessions = result.get('sessions', [])
        title_counts = Counter(item.get('title') for item in sessions)
        titles = sorted({item['title'] for item in sessions if isinstance(item.get('title'), str)
                         and item['title'].strip() and item['title'] != '未命名任务'
                         and not item.get('external') and title_counts[item['title']] == 1})[:MAX_ROOTS]
        selected = set(titles)
        title_keys = tuple(sorted(
            (item['title'], item.get('key'), item.get('turn_id'), item.get('state'), item.get('completed_at'))
            for item in sessions if item.get('title') in selected))
        context = (process_id, app_started_at, title_keys)
        now = time.monotonic()
        if titles and (context != self._ui_context or not 0 <= now - self._ui_at < 4):
            self._ui_context, self._ui_at, self._ui_cache = context, now, []
            powershell = Path(os.environ.get('SystemRoot', 'C:/Windows')) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
            try:
                completed = subprocess.run(
                    [str(powershell), '-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
                     str(BASE / 'activity_ui_hints.ps1'), '-TargetProcessId', str(process_id)],
                    input=json.dumps({'titles': titles}, ensure_ascii=True).encode('ascii'),
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2.5,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                if completed.returncode == 0 and len(completed.stdout) <= 65536:
                    payload = json.loads(completed.stdout.decode('utf-8-sig'))
                    if (isinstance(payload, dict) and payload.get('available') is True
                            and isinstance(payload.get('hints'), list)):
                        self._ui_cache = payload['hints']
            except (OSError, ValueError, subprocess.TimeoutExpired):
                pass
        elif not titles:
            self._ui_cache = []
            self._ui_context = None
        result['sessions'] = apply_ui_hints(sessions, self._ui_cache)
        result['uiHintCount'] = len(self._ui_cache)
        result['uiPromotionCount'] = sum(item.get('activity_token', '').startswith('native-ui:')
                                         for item in result['sessions'])
        return result

    def poll(self, active, state):
        if self.closed:
            return
        now = time.monotonic()
        context = (state.get('pid'), state.get('appStartedAt')) if state else None
        if bool(active) != self.active or (active and context != self.context):
            self.active = bool(active)
            self.context = context
            self.epoch += 1
            self.reducer = ActivityReducer()
            self.sessions = []
            self.animation_sessions = []
            self.routes = {}
            self.available = False
            self.ui_hint_count = self.ui_promotion_count = 0
            self.last_good_at = None
            self.next_poll = 0
            self.cards.set_sessions([])
            self.animation.update([], active=False, available=False)
        if self.future is not None and self.future[0].done():
            future, epoch = self.future
            self.future = None
            if active and epoch == self.epoch:
                try:
                    data = future.result()
                except Exception:
                    data = {'available': False, 'reason': 'metadata-reader-error'}
                if data.get('available'):
                    self.last_good_at = now
                    self.available = True
                    self.reason = None
                    self.truncated = bool(data.get('truncated'))
                    self.ui_hint_count = data.get('uiHintCount', 0)
                    self.ui_promotion_count = data.get('uiPromotionCount', 0)
                    self.sessions = data.get('sessions', [])
                    visible = self.reducer.accept(self.sessions, now, observed_at=data.get('capturedAt'))
                    self.animation_sessions = visible
                    self.routes = {item['key']: item.get('routeUri') for item in visible}
                    self.cards.set_sessions(visible)
                else:
                    self.reason = data.get('reason', 'metadata-unavailable')
        if active and self.future is None and now >= self.next_poll and context and context[0]:
            self.future = (self.executor.submit(self._collect, *context), self.epoch)
            self.next_poll = now + POLL_SECONDS
        if active and (self.last_good_at is None or now - self.last_good_at > STALE_SECONDS):
            self.available = False
            self.cards.set_sessions(self.reducer.unknown())
            self.animation.update([], active=self.pet.isVisible(), available=False)
        elif active and self.available:
            self.animation.update(self.animation_sessions, active=self.pet.isVisible(), available=True)
        self.cards.set_active(bool(active))

    def activate(self, key):
        if not self.active or not self.available:
            return False
        uri = self.routes.get(key)
        if not isinstance(uri, str):
            return False
        parsed = urlparse(uri)
        identifier = unquote(parsed.path.removeprefix('/'))
        if (parsed.scheme != 'codex' or parsed.netloc != 'threads' or parsed.query or parsed.fragment
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}', identifier)):
            return False
        if self.opener:
            result = bool(self.opener(uri))
        else:
            from PySide6.QtCore import QUrl
            from PySide6.QtGui import QDesktopServices
            result = QDesktopServices.openUrl(QUrl(uri))
        self.last_open_succeeded = bool(result)
        self.last_open_at = time.time()
        return bool(result)

    def diagnostics(self):
        return {'activitySource': 'local-thread-index', 'activityAvailable': self.available,
                'activityReason': self.reason, 'activityCount': len(self.cards.sessions),
                'activityStates': dict(Counter(item['state'] for item in self.cards.sessions)),
                'activitySourceTruncated': self.truncated, 'activityUiHintCount': self.ui_hint_count,
                'activityUiPromotionCount': self.ui_promotion_count,
                'activityLinkedTurnCount': sum(item.get('activity_token', '').startswith('linked-turn:')
                                               for item in self.sessions),
                'activityLastOpenSucceeded': self.last_open_succeeded, 'activityLastOpenAt': self.last_open_at,
                'activityWaitingCoverage': 'available-native-ui-labels'}

    def close(self):
        self.closed = True
        self.cards.set_active(False)
        self.animation.update([], active=False, available=False)
        self.executor.shutdown(wait=False, cancel_futures=True)
