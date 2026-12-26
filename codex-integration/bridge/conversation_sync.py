"""Mirror bound Codex conversations, preserving user/assistant chronology.

Public messages and command/file-change metadata form one timeline. Tool
output and diffs are read on demand. This reader does not open rollout files,
execute tools, send prompts, or change any Codex database.
"""
from __future__ import annotations
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import hashlib
import html
import importlib
import json
import uuid
from background_io import HistoryWriter, backup_history, task_sync_class
from conversation_index import (ACTIVE, MAX_DETAIL_CHARS, ConversationReader, IndexedMessages,
                                text, timestamp, valid_id)
from file_diff import code_html, file_placeholder, create_file_views


def code_excerpt(value, max_lines=8, max_chars=800):
    value = text(value)
    lines = value.splitlines()
    excerpt = '\n'.join(lines[:max_lines])[:max_chars]
    return excerpt, len(lines) > max_lines or len(excerpt) < len(value.rstrip('\r\n'))


def output_excerpt(value):
    value = text(value)
    lines = value.splitlines()
    if len(lines) <= 20 and len(value) <= 2000:
        return value, False
    start = '\n'.join(lines[:12])[:1000]
    end = '\n'.join(lines[-8:])[-1000:]
    return start + '\n…\n' + end, True


def tool_token(thread_id, item_id):
    return hashlib.sha256((thread_id + '\0' + item_id).encode('utf-8')).hexdigest()[:32]


def timeline_groups(messages):
    groups = []
    for message in messages:
        if (message.get('role') == 'tool' and groups
                and groups[-1][0].get('role') == 'tool'
                and groups[-1][0].get('toolType') == message.get('toolType')):
            groups[-1].append(message)
        else:
            groups.append([message])
    return groups


def tool_status(message):
    status = message.get('status')
    if message.get('toolType') == 'commandExecution' and message.get('exitCode') not in (None, 0):
        return '执行失败'
    return {'inProgress': '执行中', 'running': '执行中', 'completed': '已完成',
            'failed': '执行失败', 'declined': '已拒绝', 'interrupted': '已中断',
            'waitingForApproval': '等待确认', 'waitingForInput': '等待输入'}.get(status, '状态待更新')


def legacy_turn_id(chat, turn):
    if valid_id(turn.get('codexTurnId')):
        return turn['codexTurnId']
    key = chat.get('desktopTurnKey')
    if len(chat.get('turns', [])) == 1 and isinstance(key, str):
        prefix = text(chat.get('threadId')) + ':'
        value = key[len(prefix):] if key.startswith(prefix) else key.partition(':')[2]
        return value if valid_id(value) else None
    return None


def coalesce_conversations(conversations, aliases=None, preferred_id=None):
    chats, redirects, _ = _combine_conversations(conversations, aliases, preferred_id)
    return chats, redirects


def _combine_conversations(conversations, aliases=None, preferred_id=None):
    """Track structural changes directly so a poll needs no copy of history."""
    aliases = aliases or {}
    groups, output, redirects = {}, [], {}
    changed = False
    for chat in conversations:
        thread = chat.get('threadId')
        key = aliases.get(thread, thread)
        if not valid_id(key):
            output.append(chat)
        else:
            groups.setdefault(key, []).append(chat)
    for thread, entries in groups.items():
        chosen = next((chat for chat in entries if chat['id'] == preferred_id), None)
        chosen = chosen or next((chat for chat in entries if not chat.get('desktopSync')), entries[0])
        merged, known = [], {}
        for chat in entries:
            redirects[chat['id']] = chosen['id']
            for turn in chat.get('turns', []):
                key = legacy_turn_id(chat, turn)
                if key and turn.get('codexTurnId') != key:
                    turn['codexTurnId'] = key
                    changed = True
                if key and key in known:
                    changed = True
                    previous = known[key]
                    if len(text(turn.get('output'))) > len(text(previous.get('output'))):
                        previous.update(turn)
                else:
                    merged.append(turn)
                    if key:
                        known[key] = turn
        if (len(entries) != 1 or chosen.get('threadId') != thread or 'desktopTurnKey' in chosen
                or 'turns' not in chosen or len(merged) != len(chosen['turns'])):
            chosen['threadId'] = thread
            chosen['turns'] = merged
            chosen.pop('desktopTurnKey', None)
            changed = True
        output.append(chosen)
    output.sort(key=lambda chat: chat.get('created', ''))
    changed |= any(old is not new for old, new in zip(conversations, output))
    return output, redirects, changed


def _apply_fields(target, values):
    """Copy only changed mutable fields. The reader's cache belongs to its worker."""
    changed = False
    for key, value in values.items():
        if key not in target or target[key] != value:
            target[key] = deepcopy(value) if isinstance(value, (list, dict)) else value
            changed = True
        elif isinstance(value, IndexedMessages) and not isinstance(target[key], IndexedMessages):
            # Adopt a verified read-only batch after loading a plain JSON file.
            # The persisted value hasn't changed, so no write is necessary.
            target[key] = value
    return changed


def _project_turn(turn, incoming, live):
    """Protect streamed text while the same turn is still being indexed."""
    if not incoming['messages'] and turn.get('messages'):
        return {key: value for key, value in incoming.items()
                if key not in ('messages', 'prompt', 'output', 'result', 'summary')}
    # A terminal status and the user item can both land before the reply.
    # Preserve a locally delivered reply across polls after the worker stops.
    waiting_for_reply = (not incoming.get('output') and (turn.get('output') or turn.get('result'))
                         and (live or not any(item.get('role') == 'assistant'
                                              for item in (turn.get('messages') or ()))))
    if waiting_for_reply or (live and incoming.get('status') in ACTIVE):
        values = dict(incoming)
        for key in ('prompt', 'output', 'summary', 'result'):
            previous = text(turn.get(key))
            if previous and previous.startswith(text(values.get(key))):
                values.pop(key, None)
        return values
    return incoming


def _display_messages(turn):
    """Include public output that arrived before the corresponding item."""
    messages = turn.get('messages')
    output = turn.get('output') or turn.get('result')
    if not messages or not output:
        return messages
    if turn.get('status') != 'running':
        if any(item.get('role') == 'assistant' for item in messages):
            return messages
        return [*messages, {'role': 'assistant', 'text': output, 'phase': 'final_answer'}]
    indexed = '\n\n'.join(item['text'] for item in messages if item.get('role') == 'assistant')
    if not output.startswith(indexed) or output == indexed:
        return messages
    suffix = output[len(indexed):]
    if messages[-1].get('role') == 'assistant' and not suffix.startswith('\n\n'):
        return [*messages[:-1], dict(messages[-1], text=messages[-1]['text'] + suffix)]
    return [*messages, {'role': 'assistant', 'text': suffix.lstrip('\n'), 'phase': 'commentary'}]


def _append_plain_tail(view, previous, updated):
    """Extend the final plain paragraph without laying out the entire chat."""
    end = '</p>'
    if not previous or not previous.endswith(end) or not updated.endswith(end):
        return False
    boundary = len(previous) - len(end)
    if len(updated) <= len(previous) or not updated.startswith(previous[:boundary]):
        return False
    marker = '<p style="white-space:pre-wrap">'
    start = previous.rfind(marker)
    if start < 0 or '<' in previous[start + len(marker):boundary]:
        return False
    extra = updated[boundary:-len(end)]
    if '<' in extra:
        return False  # A new block, link or file placeholder needs normal rendering.
    text_tail = html.unescape(extra)
    if any(ch in text_tail for ch in ('\n', '\r', '\u2028', '\u2029')):
        return False
    from PySide6.QtGui import QTextCursor
    cursor = QTextCursor(view.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    if cursor.charFormat().isAnchor() or not cursor.block().text():
        return False
    cursor.insertText(text_tail)
    return True


def merge_thread(chat, record, running_turn=None):
    fields = {'threadId': record['threadId'], 'codexHidden': not record['visible'],
              'codexHiddenReason': record.get('reason')}
    if record['visible']:
        fields['title'] = ('Codex同步 · ' if chat.get('desktopSync') else '') + record['title']
        fields['cwd'] = record['cwd'] or chat.get('cwd', '')
    changed = _apply_fields(chat, fields)
    if record.get('historyAvailable'):
        old = chat.get('turns', [])
        by_id = {turn.get('codexTurnId'): turn for turn in old if turn.get('codexTurnId')}
        # Alias coalescing can have retained another copy of the same turn.
        # Future stream events still update this exact object.
        if running_turn is not None and running_turn.get('codexTurnId'):
            by_id[running_turn['codexTurnId']] = running_turn
        remaining = [turn for turn in old if not turn.get('codexTurnId')]
        ordered = []
        prompt_counts = Counter(turn['prompt'] for turn in record['turns']) if remaining else {}
        for incoming in record['turns']:
            turn = by_id.pop(incoming['codexTurnId'], None)
            if turn is None and remaining and prompt_counts[incoming['prompt']] == 1:
                turn = next((value for value in remaining if value.get('prompt') == incoming['prompt']), None)
                if turn is not None:
                    remaining.remove(turn)
            turn = turn if turn is not None else {'events': []}
            values = _project_turn(turn, incoming, turn is running_turn)
            changed |= _apply_fields(turn, values)
            ordered.append(turn)
        ordered.extend(remaining)
        # A notification or a fast local turn may arrive after this snapshot
        # was taken. Only the index supplies codexOrdinal and messages. Once
        # seen there, a turn absent from a later projection stays removed.
        if by_id:
            ordered.extend(turn for turn in by_id.values()
                           if 'codexOrdinal' not in turn and 'messages' not in turn)
        if running_turn is not None and not any(turn is running_turn for turn in ordered):
            ordered.append(running_turn)
        if ('turns' not in chat or len(ordered) != len(old)
                or any(a is not b for a, b in zip(ordered, old))):
            chat['turns'] = ordered
            changed = True
        changed |= _apply_fields(chat, {'codexHistoryVersion': 1})
    return changed


def make_controller_class(original_class, *, home=None, background=True, reader_factory=None):
    class LinkedController(original_class):
        _bailong_conversation_sync = True

        def __init__(self, pet, directory=None):
            self._history_redirects = {}
            self._render_key = None
            self._render_signature = None
            self._render_html = None
            self._history_backup_done = False
            self._active_removed = False
            self._expanded_tools = set()
            self._expanded_tool_groups = set()
            self._seen_tool_groups = set()
            self._group_targets = set()
            self._expanded_summaries = set()
            self._summary_targets = set()
            self._tool_details = {}
            self._tool_targets = {}
            self._preserve_tool_scroll = False
            self._history_anchor = None
            self._history_follow_latest = True
            self._history_scroll_pending = False
            self._history_restore_busy = False
            self._opening_history = False
            self._history_pending = False
            self._history_writer = None
            self._history_horizontal_position = 0
            self._history_render_busy = False
            self._file_targets = {}
            self.file_views = None
            super().__init__(pet, directory=directory)
            policy = getattr(pet, 'window_policy', None)
            if policy is not None:
                policy().watch(self.composer, 'composer')
            from PySide6.QtCore import Qt
            from bailong_theme import SCROLLBAR_STYLE
            self.window.setStyleSheet(self.window.styleSheet() + SCROLLBAR_STYLE)
            self.composer.setStyleSheet(self.composer.styleSheet() + SCROLLBAR_STYLE)
            self.window.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.file_views = create_file_views(self.window.view)
            self.window.view.anchorClicked.connect(self._toggle_tool_detail)
            bar = self.window.view.verticalScrollBar()
            bar.rangeChanged.connect(self._queue_history_scroll)
            bar.actionTriggered.connect(self._history_user_scroll)
            bar.sliderPressed.connect(self._history_user_scroll)
            bar.sliderReleased.connect(self._remember_history_scroll)
            horizontal = self.window.view.horizontalScrollBar()
            horizontal.valueChanged.connect(self._remember_history_horizontal)
            horizontal.rangeChanged.connect(self._queue_history_scroll)
            self.window.installEventFilter(self)
            self.window.view.installEventFilter(self)
            self.window.view.viewport().installEventFilter(self)
            if background:
                # Upstream also saves directly from task notifications and new().
                self._history_writer = HistoryWriter(self)
                # Desktop notifications may save before the first index poll.
                # Protect existing, not-yet-migrated threads before that happens.
                if any(valid_id(chat.get('threadId')) and chat.get('codexHistoryVersion') != 1
                       for chat in self.store.conversations):
                    self._backup_history()
            self._coalesce()
            self.conversation_sync = ConversationSync(self, (reader_factory or ConversationReader)(home), background=background)
            self.refresh_list()

        def toggle(self):
            policy = getattr(self.pet, 'window_policy', None)
            if policy is not None and not self.enabled:
                policy().user_open('composer')
            super().toggle()
            if policy is not None:
                policy().schedule_stack()

        def position(self):
            toolbar = getattr(self.pet, 'toolbar', None)
            if self.enabled and toolbar is not None:
                # Share the obstacle-aware placement used during pet dragging;
                # the upstream positioner always puts the composer underneath.
                if (getattr(toolbar, 'follows_owner_geometry', False)
                        and getattr(toolbar, '_dragging', False)):
                    return
                toolbar.sync_geometry()
                return
            super().position()

        def _backup_history(self):
            if self._history_backup_done or not self.store.path.exists():
                return
            if self._history_writer is not None:
                self._history_writer.require_backup()
                return
            # Deterministic mode used by isolated non-background controllers.
            backup_history(self.store.path)
            self._history_backup_done = True

        def _coalesce(self, aliases=None):
            preferred = self.running_chat or self.active
            chats, redirects, changed = _combine_conversations(
                self.store.conversations, aliases, preferred['id'] if preferred else None)
            if changed:
                self._backup_history()
                self.store.conversations = chats
                self._history_redirects.update(redirects)
                if self.active:
                    selected = redirects.get(self.active['id'], self.active['id'])
                    self.active = next((chat for chat in chats if chat['id'] == selected), None)
                self.dirty = True
            return changed

        def refresh_list(self):
            from PySide6.QtCore import Qt
            from PySide6.QtWidgets import QListWidgetItem
            if self.active and self.active.get('codexHidden'):
                self.active = None
                self._active_removed = True
            if not self._opening_history and not self.window.isVisible():
                self._history_pending = True
                return
            self._history_pending = False
            visible = [chat for chat in self.store.conversations if not chat.get('codexHidden')]
            self.window.list.blockSignals(True)
            self.window.list.clear()
            for chat in reversed(visible):
                item = QListWidgetItem(chat['title'])
                item.setToolTip(chat['title'])
                item.setData(Qt.ItemDataRole.UserRole, chat['id'])
                self.window.list.addItem(item)
                if self.active is chat:
                    self.window.list.setCurrentItem(item)
            self.window.list.blockSignals(False)
            self.render()
            if self._active_removed and self.active is None:
                self.window.status.setText('此对话已在 Codex 中移除，请选择其他对话或新建对话。')

        def select(self, chat_id):
            previous_id = self.active.get('id') if self.active else None
            chat_id = self._history_redirects.get(chat_id, chat_id)
            self.active = next((chat for chat in self.store.conversations
                                if chat['id'] == chat_id and not chat.get('codexHidden')), None)
            if self.active is not None:
                self._active_removed = False
            if (self.active.get('id') if self.active else None) != previous_id:
                self._history_anchor = None
                self._history_follow_latest = True
                self._history_horizontal_position = 0
            self.render()
            sync = getattr(self, 'conversation_sync', None)
            if sync is not None:
                sync.request()

        def new_chat(self):
            super().new_chat()
            if self.active is not None and not self.active.get('codexHidden'):
                self._active_removed = False

        def submit(self, prompt):
            if self._active_removed and self.active is None:
                self.pet.say('这段对话已在 Codex 中移除，请先选择或新建对话。')
                return
            # The engine otherwise reuses sessions when both thread IDs are
            # empty, including after a failed start in a different folder.
            if not self.busy and not self.closing and self.worker is not None and not self.worker.isRunning():
                previous = getattr(self.worker, 'session', None)
                if previous is not None and (not valid_id(previous.thread_id)
                        or self.active and str(previous.cwd) != str(self.active.get('cwd'))):
                    previous.close()
                    self.worker.session = None
            super().submit(prompt)

        def receive(self, kind, value):
            if kind == 'codex_turn' and self.running_turn is not None and valid_id(value):
                self.running_turn['codexTurnId'] = value
            super().receive(kind, value)
            if kind in ('thread', 'codex_turn'):
                self.conversation_sync.request()

        def finish(self):
            # A fast local turn can begin and finish between two polls.
            if self.running_chat is not None:
                self.conversation_sync.invalidate(self.running_chat)
            return super().finish()

        def _toggle_tool_detail(self, url):
            if url.scheme() not in ('bailong-tool', 'bailong-summary', 'bailong-group') or url.query() or url.fragment() or url.host():
                return
            token = url.path()
            targets = (self._group_targets if url.scheme() == 'bailong-group' else
                       self._summary_targets if url.scheme() == 'bailong-summary' else self._tool_targets)
            if token not in targets:
                return
            self._capture_history_anchor(url.toString())
            if url.scheme() == 'bailong-group':
                if token not in self._group_targets:
                    return
                if token in self._expanded_tool_groups:
                    self._expanded_tool_groups.remove(token)
                else:
                    self._expanded_tool_groups.add(token)
            elif url.scheme() == 'bailong-summary':
                if token not in self._summary_targets:
                    return
                if token in self._expanded_summaries:
                    self._expanded_summaries.remove(token)
                else:
                    self._expanded_summaries.add(token)
            else:
                if token not in self._tool_targets:
                    return
                if token in self._expanded_tools:
                    self._expanded_tools.remove(token)
                else:
                    self._expanded_tools.add(token)
                    entry = self._tool_details.get(token)
                    if entry is not None and entry.get('state') == 'error':
                        self._tool_details.pop(token, None)
            self._preserve_tool_scroll = True
            self._render_signature = None
            self.render()

        def _history_link_cursor(self, href):
            from PySide6.QtGui import QTextCursor
            document = self.window.view.document()
            block = document.begin()
            while block.isValid():
                iterator = block.begin()
                while not iterator.atEnd():
                    fragment = iterator.fragment()
                    if fragment.isValid() and fragment.charFormat().anchorHref() == href:
                        cursor = QTextCursor(document)
                        cursor.setPosition(fragment.position())
                        return cursor
                    iterator += 1
                block = block.next()
            return None

        def _capture_history_anchor(self, href):
            cursor = self._history_link_cursor(href)
            self._history_follow_latest = False
            if cursor is not None and self.active is not None:
                self._history_anchor = {'href': href, 'chat': self.active['id'],
                                        'offset': self.window.view.cursorRect(cursor).top()}

        def _queue_history_scroll(self, *args):
            if self._history_scroll_pending or self._history_restore_busy:
                return
            from PySide6.QtCore import QTimer
            self._history_scroll_pending = True
            QTimer.singleShot(0, self._apply_history_scroll)

        def _apply_history_scroll(self):
            self._history_scroll_pending = False
            if self._history_restore_busy or getattr(self, 'closing', False):
                return
            self._history_restore_busy = True
            try:
                view = self.window.view
                view.document().documentLayout().documentSize()
                bar = view.verticalScrollBar()
                anchor = self._history_anchor
                if anchor is not None and self.active and anchor['chat'] == self.active['id']:
                    cursor = self._history_link_cursor(anchor['href'])
                    if cursor is not None:
                        view.setTextCursor(cursor)
                        delta = view.cursorRect(cursor).top() - anchor['offset']
                        bar.setValue(bar.value() + delta)
                elif self._history_follow_latest:
                    bar.setValue(bar.maximum())
                horizontal = view.horizontalScrollBar()
                target = min(self._history_horizontal_position, horizontal.maximum())
                horizontal.setValue(target)
                self._history_horizontal_position = target
            finally:
                self._history_restore_busy = False

        def _history_user_scroll(self, *args):
            from PySide6.QtCore import QTimer
            self._history_anchor = None
            self._history_follow_latest = False
            QTimer.singleShot(0, self._remember_history_scroll)

        def _remember_history_scroll(self):
            bar = self.window.view.verticalScrollBar()
            self._history_follow_latest = bar.value() >= bar.maximum() - 20

        def _remember_history_horizontal(self, value):
            if not self._history_restore_busy and not self._history_render_busy:
                self._history_horizontal_position = value

        def eventFilter(self, watched, event):
            from PySide6.QtCore import QEvent, Qt
            if (watched is self.window and event.type() == QEvent.Type.Show
                    and self._history_pending and not self._opening_history):
                self.refresh_list()
            if watched in (self.window.view, self.window.view.viewport()):
                if event.type() in (QEvent.Type.Wheel, QEvent.Type.MouseButtonPress):
                    self._history_user_scroll()
                elif event.type() == QEvent.Type.KeyPress and event.key() in (
                        Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                        Qt.Key.Key_Home, Qt.Key.Key_End, Qt.Key.Key_Space):
                    self._history_user_scroll()
            return super().eventFilter(watched, event)

        def _summary_html(self, thread_id, item_id, body, title='思考摘要（公开）'):
            token = tool_token('summary:' + thread_id, item_id)
            self._summary_targets.add(token)
            expanded = token in self._expanded_summaries
            result = '<h3 style="color:#89739f">' + html.escape(title) + '</h3>'
            result += '<p><a style="color:#8061a3" href="bailong-summary:' + token + '">' + ('收起' if expanded else '展开') + '</a></p>'
            if expanded:
                result += '<p style="white-space:pre-wrap">' + html.escape(body) + '</p>'
            return result

        def accept_tool_detail(self, token, key, result):
            entry = self._tool_details.get(token)
            if entry is None or entry['key'] != key:
                return
            entry['state'] = 'ready' if result.get('available') else 'error'
            if result.get('available') or not (entry.get('value') or {}).get('available'):
                entry['value'] = result
            if token in self._expanded_tools and token in self._tool_targets:
                self._preserve_tool_scroll = bool(entry.get('user_open'))
                self._render_signature = None
                self.render()

        def _release_hidden_details(self):
            # Keep expansion choices, not the command outputs and full diffs
            # of collapsed tools, closed groups or other conversations.
            sync = getattr(self, 'conversation_sync', None)
            for token in list(self._tool_details):
                if token not in self._expanded_tools or token not in self._tool_targets:
                    del self._tool_details[token]
                    if sync is not None:
                        sync.cancel_tool_detail(token)

        def _tool_html(self, thread_id, message, requests):
            token = tool_token(thread_id, text(message.get('id')))
            key = (thread_id, message['id'], message.get('revision'))
            self._tool_targets[token] = key
            expanded = token in self._expanded_tools
            command = message['toolType'] == 'commandExecution'
            status = tool_status(message)
            color = '#ac5475' if status == '执行失败' else '#6b4d91'
            parts = ['<h3 style="color:' + color + '">' + ('命令执行' if command else '文件编辑') + ' · ' + status + '</h3>']
            parts.append('<p><a style="color:#8061a3" href="bailong-tool:' + token + '">' + ('收起详情' if expanded else '展开详情') + '</a></p>')
            if not expanded:
                return ''.join(parts)
            metadata = []
            if command:
                if message.get('cwd'):
                    metadata.append('目录：' + message['cwd'])
                if message.get('exitCode') is not None:
                    metadata.append('退出码：' + str(message['exitCode']))
                duration = message.get('durationMs')
                if isinstance(duration, (int, float)) and duration >= 0:
                    metadata.append('耗时：' + (f'{duration / 1000:.1f} 秒' if duration >= 1000 else f'{duration:g} 毫秒'))
                if message.get('outputLength'):
                    metadata.append('输出：' + str(message['outputLength']) + ' 字符')
            else:
                changes = message.get('changes', [])
                for change in changes[:5]:
                    kind = {'add': '新增', 'delete': '删除', 'update': '修改', 'move': '移动'}.get(change.get('kind'), '变更')
                    path = text(change.get('path'))
                    if change.get('movePath'):
                        kind = '移动'
                        path += ' → ' + text(change['movePath'])
                    metadata.append(kind + '：' + path)
                if len(changes) > 5:
                    metadata.append(f'另有 {len(changes) - 5} 个文件')
            if metadata:
                parts.append('<p style="color:#89739f">' + (' · ' if command else '<br>').join(html.escape(value) for value in metadata) + '</p>')
            entry = self._tool_details.get(token)
            if entry is None or entry['key'] != key:
                previous = entry.get('value') if entry is not None else None
                entry = {'key': key, 'state': 'loading', 'value': previous,
                         'user_open': self._preserve_tool_scroll}
                self._tool_details[token] = entry
                requests.append((token, key))
            detail = entry.get('value') or {}
            if detail.get('available'):
                def pre(body):
                    return '<pre style="font-family:Consolas;background-color:#f0eaf8;white-space:pre-wrap">' + code_html(body) + '</pre>'
                if command:
                    snippet, shortened = code_excerpt(detail.get('command'), max_lines=6, max_chars=500)
                    parts.append('<h4>命令' + ('（节选）' if shortened else '') + '</h4>' + pre(snippet))
                    if shortened:
                        parts.append('<p style="color:#89739f">长代码仅显示节选。</p>')
                    output, output_shortened = output_excerpt(detail.get('output'))
                    parts.append('<h4>输出' + ('（节选）' if output_shortened else '') + '</h4>' + pre(output or '暂无输出。'))
                else:
                    for index, change in enumerate(detail.get('changes', [])):
                        path = change['path'] + (' → ' + change['movePath'] if change.get('movePath') else '')
                        file_key = tool_token('file:' + thread_id, message['id'] + ':' + str(index) + ':' + change['path'])
                        self._file_targets[file_key] = change
                        parts.append('<h4>' + html.escape(path) + '</h4>' + file_placeholder(file_key))
                if detail.get('truncated'):
                    parts.append('<p>内容较长，当前详情保留了部分内容。</p>')
            if entry['state'] == 'loading':
                parts.append('<p>正在更新详情…</p>' if detail else '<p>正在读取详情…</p>')
            elif entry['state'] == 'error':
                parts.append('<p>暂时无法读取详情，可收起后重新展开。</p>')
            return ''.join(parts)

        def _tool_group_html(self, thread_id, messages, requests):
            if len(messages) == 1:
                return self._tool_html(thread_id, messages[0], requests)
            kind = messages[0]['toolType']
            token = tool_token('group:' + thread_id, kind + ':' + messages[0]['id'])
            self._group_targets.add(token)
            if token not in self._seen_tool_groups:
                self._seen_tool_groups.add(token)
                if any(tool_token(thread_id, message['id']) in self._expanded_tools for message in messages):
                    self._expanded_tool_groups.add(token)
            counts = Counter(tool_status(message) for message in messages)
            status = next(iter(counts)) if len(counts) == 1 else '，'.join(f'{count}项{label}' for label, count in counts.items())
            color = '#ac5475' if '执行失败' in counts else '#6b4d91'
            expanded = token in self._expanded_tool_groups
            title = ('命令执行' if kind == 'commandExecution' else '文件编辑') + f' · {len(messages)} 项 · ' + status
            content = ['<h3 style="color:' + color + '">' + html.escape(title) + '</h3>',
                       '<p><a style="color:#8061a3" href="bailong-group:' + token + '">' +
                       ('收起记录' if expanded else f'展开 {len(messages)} 项记录') + '</a></p>']
            if expanded:
                for index, message in enumerate(messages, 1):
                    content.append('<p style="color:#89739f">第 ' + str(index) + ' 项</p>')
                    content.append(self._tool_html(thread_id, message, requests))
            return ''.join(content)

        def render(self):
            if not self._opening_history and not self.window.isVisible():
                self._history_pending = True
                return
            chat = self.active
            if hasattr(self.window, 'set_chat_header'):
                self.window.set_chat_header(chat)
            if not chat:
                self._render_signature = None
                self._render_html = None
                self._summary_targets = set()
                self._tool_targets = {}
                self._release_hidden_details()
                self._group_targets = set()
                self._history_anchor = None
                self._file_targets = {}
                if self.file_views is not None:
                    self.file_views.sync({})
                return super().render()
            displayed = [(_display_messages(turn), turn.get('status'), turn.get('error'),
                          turn.get('prompt') if not turn.get('messages') else None,
                          turn.get('summary') if not turn.get('messages') else None,
                          turn.get('events') if not turn.get('messages') else None,
                          turn.get('output') if not turn.get('messages') else None,
                          turn.get('result') if not turn.get('messages') else None) for turn in chat['turns']]
            # A rollout alias may become a logical ID without a text change.
            # Rebuild the links so they address the new conversation.
            thread_key = chat.get('threadId') or chat['id']
            signature = hashlib.sha256(json.dumps((thread_key, displayed), ensure_ascii=False,
                                                    sort_keys=True).encode('utf-8')).digest()
            self.window.path_label.setText('任务文件夹：' + chat.get('cwd', ''))
            if self._render_key != chat['id']:
                self._history_anchor = None
                self._history_follow_latest = True
            if self._render_key == chat['id'] and signature == self._render_signature:
                return
            def block(title, body, color='#38294d'):
                return '<h3 style="color:' + color + '">' + html.escape(title) + '</h3><p style="white-space:pre-wrap">' + html.escape(body) + '</p>'
            content = []
            requests = []
            self._tool_targets = {}
            self._summary_targets = set()
            self._group_targets = set()
            self._file_targets = {}
            for turn_index, turn in enumerate(chat['turns']):
                messages = displayed[turn_index][0]
                if messages:
                    for entries in timeline_groups(messages):
                        message = entries[0]
                        if message['role'] == 'tool':
                            content.append(self._tool_group_html(chat['threadId'], entries, requests))
                            continue
                        if message['role'] == 'user':
                            title = '主人' + (' · ' + message['created'] if message.get('created') else '')
                            content.append(block(title, message['text'], '#6f4697'))
                        elif message['role'] == 'summary':
                            content.append(self._summary_html(thread_key, message['id'], message['text']))
                        else:
                            content.append(block('白龙 · 回复' if message.get('phase') in ('final_answer', 'final') else '白龙 · 进展', message['text']))
                else:
                    content.append(block('主人 · ' + turn.get('created', ''), text(turn.get('prompt')), '#6f4697'))
                    legacy_key = (turn.get('codexTurnId') or turn.get('created') or 'turn') + ':' + str(turn_index)
                    if turn.get('summary'):
                        content.append(self._summary_html(thread_key, 'legacy:' + legacy_key, text(turn['summary'])))
                    if turn.get('events'):
                        content.append(self._summary_html(thread_key, 'events:' + legacy_key,
                                                         '\n\n'.join(map(str, turn['events'])), '执行记录'))
                    body = text(turn.get('output')) or text(turn.get('result'))
                    if body:
                        content.append(block('白龙 · 回复', body))
                if turn.get('status') in ('failed', 'interrupted') and turn.get('error'):
                    content.append(block('本轮未完成', text(turn['error'])))
            self._release_hidden_details()
            bar = self.window.view.verticalScrollBar()
            near_bottom = bar.value() >= bar.maximum() - 20
            if self._history_anchor is None and not self._opening_history and self._render_key == chat['id']:
                self._history_follow_latest = near_bottom
            at_bottom = (not self._preserve_tool_scroll and self._history_anchor is None
                         and (self._opening_history or self._render_key != chat['id'] or near_bottom))
            previous = bar.value()
            horizontal = self.window.view.horizontalScrollBar()
            if self._render_key == chat['id'] and not self._opening_history:
                self._history_horizontal_position = horizontal.value()
            self.window.path_label.setText('任务文件夹：' + chat.get('cwd', ''))
            rendered = ''.join(content)
            if self._render_key != chat['id'] or rendered != self._render_html:
                self._history_render_busy = True
                try:
                    appended = (self._render_key == chat['id'] and not self._file_targets
                                and _append_plain_tail(self.window.view, self._render_html, rendered))
                    if not appended:
                        if self.file_views is not None:
                            self.file_views.before_document_reset()
                        self.window.view.setHtml(rendered)
                finally:
                    self._history_render_busy = False
            if self.file_views is not None:
                self.file_views.sync(self._file_targets)
            if self._render_key != chat['id'] or rendered != self._render_html:
                bar.setValue(bar.maximum() if at_bottom else min(previous, bar.maximum()))
            self._render_html = rendered
            self._render_key, self._render_signature = chat['id'], signature
            self._preserve_tool_scroll = False
            self._apply_history_scroll()
            self._queue_history_scroll()
            sync = getattr(self, 'conversation_sync', None)
            if sync is not None:
                for token, key in requests:
                    sync.request_tool_detail(token, key)

        def open_history(self, chat_id=None):
            policy = getattr(self.pet, 'window_policy', None)
            if policy is not None:
                policy().user_open('history')
            self._history_anchor = None
            self._history_follow_latest = True
            self._history_horizontal_position = 0
            self._opening_history = True
            try:
                self.conversation_sync.request()
                super().open_history(chat_id)
            finally:
                self._opening_history = False
            self._apply_history_scroll()
            self._queue_history_scroll()

            policy = getattr(self.pet, 'window_policy', None)
            if policy is not None:
                policy().watch(self.window)
                policy().schedule_stack()

        def shutdown(self):
            sync = getattr(self, 'conversation_sync', None)
            if sync is not None:
                sync.close()
            writer = getattr(self, '_history_writer', None)
            if writer is not None:
                writer.close()
            return super().shutdown()

    return LinkedController


class ConversationSync:
    def __init__(self, controller, reader, *, background=True):
        from PySide6.QtCore import QTimer
        self.controller, self.reader = controller, reader
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='bailong-history') if background else None
        self.future = None
        self.detail_futures = {}
        self._applied = {}
        self.closed = False
        self.available = None
        self.error_type = None
        self.timer = QTimer(controller)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.poll)
        if background:
            self.timer.start()
            QTimer.singleShot(0, self.poll)

    def request(self):
        if self.executor is not None and not self.closed:
            self.poll()

    def invalidate(self, chat):
        self._applied.pop(chat['id'], None)

    def poll(self):
        if self.closed:
            return
        if self.future is not None and self.future.done():
            future, self.future = self.future, None
            try:
                self.apply(future.result())
            except Exception as error:
                # Keep the last confirmed history. Do not convert a failed
                # read to deletion, nor persist transcript-bearing tracebacks.
                self.available = False
                self.error_type = type(error).__name__
        for token, (key, future) in list(self.detail_futures.items()):
            if future.done():
                self.detail_futures.pop(token, None)
                try:
                    result = future.result()
                except Exception:
                    result = {'available': False}
                self.controller.accept_tool_detail(token, key, result)
        if self.future is None and self.executor is not None:
            ids = tuple(chat.get('threadId') for chat in self.controller.store.conversations if valid_id(chat.get('threadId')))
            if ids:
                self.future = self.executor.submit(self.reader.read, ids)

    def request_tool_detail(self, token, key):
        if self.closed:
            return
        existing = self.detail_futures.get(token)
        if existing is not None and existing[0] == key:
            return
        if existing is not None:
            existing[1].cancel()
        if self.executor is None:
            self.controller.accept_tool_detail(token, key, self.reader.read_tool_detail(key[0], key[1]))
        else:
            self.detail_futures[token] = (key, self.executor.submit(self.reader.read_tool_detail, key[0], key[1]))

    def cancel_tool_detail(self, token):
        pending = self.detail_futures.pop(token, None)
        if pending:
            pending[1].cancel()

    def apply(self, snapshot):
        if self.closed or not snapshot.get('available'):
            self.available = False
            return
        self.available = True
        self.error_type = None
        controller = self.controller
        records = snapshot['threads']
        aliases = {key: record['threadId'] for key, record in records.items()}
        changed = controller._coalesce(aliases)
        previous = {} if changed else getattr(self, '_applied', {})
        applied = {}
        by_id = {record['threadId']: record for record in records.values()}
        for chat in controller.store.conversations:
            record = records.get(chat.get('threadId')) or by_id.get(chat.get('threadId'))
            if record is None:
                continue
            if chat.get('codexHistoryVersion') != 1:
                controller._backup_history()
            running = controller.running_turn if controller.running_chat is chat else None
            # A streaming turn may have changed in place on the GUI thread.
            # Always reconcile it and the first snapshot after it finishes.
            revision = record.get('historyRevision')
            if revision is not None and running is None and record.get('historyAvailable'):
                signature = (id(chat), record['threadId'], revision, record['title'], record['cwd'])
                applied[chat['id']] = signature
                if previous.get(chat['id']) == signature:
                    continue
            changed |= merge_thread(chat, record, running)
        self._applied = applied
        if changed:
            controller.dirty = True
            controller.refresh_list()

    def close(self):
        self.closed = True
        self.timer.stop()
        for token in list(self.detail_futures):
            self.cancel_tool_detail(token)
        if self.executor is not None:
            self.executor.shutdown(wait=False, cancel_futures=True)


def install_conversation_sync(original=None):
    ui = importlib.import_module('chat_ui')
    sync = importlib.import_module('desktop_task_sync')
    from chat_ui_style import install_chat_ui
    install_chat_ui(ui)
    if getattr(ui.ChatController, '_bailong_conversation_sync', False):
        return ui.ChatController
    ui.ChatController = make_controller_class(ui.ChatController)

    if not getattr(sync.DesktopTaskSync, '_background_reader', False):
        sync.DesktopTaskSync = task_sync_class(sync.DesktopTaskSync)
    sync.DesktopTaskSync.history = notification_history
    sync.DesktopTaskSync.excluded = excluded_thread_ids
    return ui.ChatController


def excluded_thread_ids(self):
    controller = getattr(self.pet, 'chat', None)
    chat = getattr(controller, 'running_chat', None)
    return {chat['threadId']} if chat and valid_id(chat.get('threadId')) and controller.running_turn is not None else set()

def notification_history(self, snapshot, record):
    controller = self.pet.chat_controller()
    if controller is None:
        return
    thread, turn_id = snapshot['thread'], snapshot['turn']
    chat = next((value for value in controller.store.conversations if value.get('threadId') == thread), None)
    if chat is None:
        chat = {'id': uuid.uuid4().hex, 'threadId': thread, 'title': 'Codex同步 · ' + snapshot['title'],
                'cwd': snapshot['cwd'], 'created': timestamp(snapshot['started']) or controller.store.now(),
                'turns': [], 'mode': 'work', 'desktopSync': True}
        controller.store.conversations.append(chat)
        if controller.active is None and not controller._active_removed:
            controller.active = chat
    turn = next((value for value in chat['turns'] if value.get('codexTurnId') == turn_id), None)
    if turn is None:
        turn = {'codexTurnId': turn_id, 'prompt': '', 'created': timestamp(snapshot['started']),
                'status': 'running', 'output': '', 'result': '', 'events': []}
        chat['turns'].append(turn)
    if not any(item.get('role') == 'assistant' for item in (turn.get('messages') or ())):
        if snapshot['final']:
            turn.update(output=snapshot['final'], result=snapshot['final'])
        turn['status'] = 'running' if snapshot['status'] in ACTIVE else snapshot['status']
    record.update(chat_id=chat['id'], chat=chat, turn=turn,
                  seen={tuple(value) for value in turn.get('syncNotices', [])},
                  repeat_times=turn.get('syncRepeatTimes', {}))
    controller.dirty = True
    controller.refresh_list()
    controller.conversation_sync.request()
