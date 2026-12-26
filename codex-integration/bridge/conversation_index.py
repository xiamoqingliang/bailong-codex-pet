"""Read-only projection of the local Codex index, independent of Qt.

Expose public messages and tool metadata. Query outputs and file changes only
on explicit detail requests. Do not open rollout files or read private reasoning.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import hashlib
from itertools import count
import json
import os
from pathlib import Path
import re
import sqlite3
from thread_identity import HistorySegments, UUID, rollout_key

IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z')
ACTIVE = {'inProgress', 'running', 'pending', 'waitingForApproval', 'waitingForInput'}
ITEM_TYPES = "('userMessage','agentMessage','reasoning','commandExecution','fileChange')"
MAX_DETAIL_CHARS = 1024 * 1024


def _readonly(*args, **kwargs):
    raise TypeError('Replace the whole indexed message batch instead of mutating it')


class _MessageFields(dict):
    __slots__ = ()
    __setitem__ = __delitem__ = clear = pop = popitem = update = setdefault = __ior__ = _readonly

    def __deepcopy__(self, memo):
        return self


class IndexedMessages(list):
    """A JSON-compatible, immutable projection shared across the reader, GUI and saver."""
    __slots__ = ()
    __setitem__ = __delitem__ = __iadd__ = __imul__ = append = insert = extend = _readonly
    clear = pop = remove = reverse = sort = _readonly

    def __deepcopy__(self, memo):
        return self


def freeze_messages(value):
    if isinstance(value, list):
        return IndexedMessages(map(freeze_messages, value))
    if isinstance(value, dict):
        return _MessageFields((key, freeze_messages(field)) for key, field in value.items())
    return value


def valid_id(value):
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def text(value):
    return value if isinstance(value, str) else ''


def timestamp(value, milliseconds=False):
    if not isinstance(value, (int, float)):
        return ''
    try:
        return datetime.fromtimestamp(value / 1000 if milliseconds else value).isoformat(timespec='seconds')
    except (ValueError, OverflowError, OSError):
        return ''


def open_readonly(path):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=0.15)
    connection.execute('PRAGMA query_only=ON')
    connection.row_factory = sqlite3.Row
    connection.execute('BEGIN')
    return connection


def _thread_rows(state, keys):
    rows = {}
    keys = list(keys)
    for start in range(0, len(keys), 500):
        batch = keys[start:start + 500]
        placeholders = ','.join('?' for _ in batch)
        for row in state.execute(f'''SELECT id,rollout_path,name,title,cwd,archived
                                    FROM threads WHERE id IN ({placeholders})''', batch):
            rows[row['id']] = row
    return rows


def _resolve_threads(state, requested, catalog):
    """Use logical IDs for the desktop. Only a unique owner can supply segments."""
    rows = _thread_rows(state, requested)
    missing = {key for key in requested if key not in rows and UUID.fullmatch(key)}
    groups, owners = {}, {}
    if missing or any(rollout_key(row['rollout_path']) not in (None, key) for key, row in rows.items()):
        groups, owners = catalog.resolve(state)
        targets = {owners[key] for key in missing if owners.get(key) is not None}
        rows.update(_thread_rows(state, targets - rows.keys()))
    result = {}
    for key in requested:
        logical = key if key in rows else owners.get(key, key)
        if logical is None:
            continue  # Ambiguous alias. Do not infer deletion or expose history.
        result[key] = rows.get(logical), (logical, *groups.get(logical, ()))
    return result


def _turn_revisions(history, thread_id):
    # Retain item identity when Codex replaces a row with the same ordinal.
    rows = history.execute(f'''SELECT turn_id, json_group_array(json_array(
        item_id,item_type,created_at_ms,rollout_ordinal,updated_at_ordinal))
        FROM thread_items WHERE thread_id=? AND item_type IN {ITEM_TYPES}
        GROUP BY turn_id''', (thread_id,))
    return {key: hashlib.sha256(value.encode('utf-8')).digest() for key, value in rows}


_versions = count(1)


@dataclass
class _Segment:
    signatures: dict
    turns: dict
    version: int


class ConversationReader:
    def __init__(self, home=None):
        self.home = Path(home or os.environ.get('CODEX_HOME') or Path.home() / '.codex')
        self.catalog = HistorySegments(self.home)
        self.cache = {}

    def read(self, thread_ids):
        requested = {value for value in thread_ids if valid_id(value)}
        result = {'available': False, 'threads': {}}
        if not requested:
            self.cache.clear()
            return {'available': True, 'threads': {}}
        state = history = None
        try:
            state = open_readonly(self.home / 'state_5.sqlite')
            history = open_readonly(self.home / 'thread_history_1.sqlite')
            active_cache = {}
            for key, (row, segments) in _resolve_threads(state, requested, self.catalog).items():
                if row is None:
                    result['threads'][key] = {'threadId': key, 'visible': False, 'reason': 'deleted'}
                    continue
                metadata = {'threadId': row['id'], 'visible': not bool(row['archived']),
                            'title': text(row['name']) or text(row['title']) or '未命名对话',
                            'cwd': text(row['cwd']), 'reason': 'archived' if row['archived'] else None}
                if row['archived']:
                    result['threads'][key] = metadata
                    continue
                combined = {}
                incomplete = False
                for segment in segments:
                    turns = self._read_segment(history, segment, active_cache)
                    if turns is None:
                        incomplete = True
                        break
                    for turn in turns:
                        combined[turn['codexTurnId']] = (segment, turn)
                if incomplete:
                    metadata.update(historyAvailable=False, historyIncomplete=True, turns=[])
                else:
                    ordered = sorted(combined.values(), key=lambda pair: (
                        pair[1]['codexOrdinal'], pair[1]['created'], pair[1]['codexTurnId']))
                    # Local revision tokens never enter the stored transcript.
                    revision = tuple(active_cache[k].version for k in segments if k in active_cache)
                    metadata.update(actualThreadId=ordered[-1][0] if ordered else row['id'],
                                    historyRevision=revision,
                                    turns=[turn for _, turn in ordered], historyAvailable=bool(ordered))
                result['threads'][key] = metadata
            # Release archived and deleted histories only after a successful read.
            self.cache = active_cache
            result['available'] = True
        except (OSError, sqlite3.Error, ValueError, TypeError):
            result = {'available': False, 'threads': {}}
        finally:
            if state is not None:
                state.close()
            if history is not None:
                history.close()
        return result

    def _read_segment(self, history, segment, active_cache):
        """Read only changed turns. Rebuild membership from this transaction."""
        if segment in active_cache:
            return active_cache[segment].turns.values()
        turns = history.execute('''SELECT turn_id,status,error_json,started_at,completed_at,rollout_ordinal
            FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal,started_at,turn_id''',
            (segment,)).fetchall()
        if not turns:
            return []
        if any(not valid_id(turn['turn_id']) for turn in turns):
            return None
        revisions = _turn_revisions(history, segment)
        signatures = {t['turn_id']: (tuple(t), revisions.get(t['turn_id'])) for t in turns}
        cached = self.cache.get(segment)
        if cached is not None and cached.signatures == signatures:
            active_cache[segment] = cached
            return cached.turns.values()
        changed = [t for t in turns if cached is None or
                   cached.signatures.get(t['turn_id']) != signatures[t['turn_id']]]
        public = {} if cached is None else {
            key: cached.turns[key] for key, sig in signatures.items()
            if sig == cached.signatures.get(key)}
        try:
            for start in range(0, len(changed), 400):
                batch = self._read_turns(history, segment, changed[start:start+400])
                public.update((row['codexTurnId'], row) for row in batch)
        except sqlite3.OperationalError as error:
            if 'malformed JSON' not in str(error):
                raise
            return None
        active_cache[segment] = _Segment(signatures, public, next(_versions))
        return public.values()

    def _read_turns(self, connection, thread_id, turns):
        # Large output/diffs stay in Codex until the user expands that item.
        # reasoning.content and image payloads are never selected.
        keys = [turn['turn_id'] for turn in turns]
        placeholders = ','.join('?' for _ in keys)
        rows = connection.execute(f'''SELECT turn_id,item_id,item_type,created_at_ms,rollout_ordinal,updated_at_ordinal,
            CASE WHEN item_type='userMessage' THEN (
              SELECT json_group_array(json_extract(part.value,'$.text'))
              FROM json_each(item_json,'$.content') part
              WHERE part.type='object' AND json_extract(part.value,'$.type')
                IN ('text','inputText','input_text')) END AS user_texts,
            CASE WHEN item_type='agentMessage' THEN json_extract(item_json,'$.text') END AS assistant_text,
            CASE WHEN item_type='agentMessage' THEN json_extract(item_json,'$.phase') END AS phase,
            CASE WHEN item_type='reasoning' THEN json_extract(item_json,'$.summary') END AS public_summary,
            CASE WHEN item_type='commandExecution' THEN substr(json_extract(item_json,'$.command'),1,16000) END AS command,
            CASE WHEN item_type='commandExecution' THEN json_extract(item_json,'$.cwd') END AS cwd,
            CASE WHEN item_type IN ('commandExecution','fileChange') THEN json_extract(item_json,'$.status') END AS tool_status,
            CASE WHEN item_type='commandExecution' THEN json_extract(item_json,'$.exitCode') END AS exit_code,
            CASE WHEN item_type='commandExecution' THEN json_extract(item_json,'$.durationMs') END AS duration_ms,
            CASE WHEN item_type='commandExecution' THEN length(json_extract(item_json,'$.aggregatedOutput')) END AS output_length,
            CASE WHEN item_type='fileChange' THEN (
              SELECT json_group_array(json_object('path',json_extract(change.value,'$.path'),
                'kind',json_extract(change.value,'$.kind.type'),'movePath',json_extract(change.value,'$.kind.move_path')))
              FROM json_each(item_json,'$.changes') change WHERE change.type='object') END AS changes
            FROM thread_items WHERE thread_id=? AND item_type IN {ITEM_TYPES}
            AND turn_id IN ({placeholders})
            ORDER BY rollout_ordinal,item_id''', (thread_id, *keys)).fetchall()
        by_turn = {}
        for item in rows:
            by_turn.setdefault(item['turn_id'], []).append(item)
        result = []
        for row in turns:
            messages, summaries = [], []
            for item in by_turn.get(row['turn_id'], []):
                role, body = None, ''
                if item['item_type'] == 'userMessage':
                    values = json.loads(item['user_texts'] or '[]')
                    body = '\n'.join(value for value in values if isinstance(value, str))
                    role = 'user'
                elif item['item_type'] == 'agentMessage' and item['phase'] in ('commentary', 'final_answer', 'final', None):
                    body, role = text(item['assistant_text']), 'assistant'
                elif item['item_type'] == 'reasoning' and item['public_summary']:
                    value = item['public_summary']
                    try:
                        value = json.loads(value)
                    except (ValueError, TypeError):
                        pass
                    values = value if isinstance(value, list) else [value]
                    public = [text(part.get('text')) if isinstance(part, dict) else text(part) for part in values]
                    summaries.extend(part for part in public if part)
                    body, role = '\n\n'.join(part for part in public if part), 'summary'
                elif item['item_type'] in ('commandExecution', 'fileChange'):
                    changes = json.loads(item['changes'] or '[]')
                    messages.append({'id': item['item_id'], 'role': 'tool', 'toolType': item['item_type'],
                        'text': text(item['command']) if item['item_type'] == 'commandExecution' else
                                '\n'.join(text(change.get('path')) for change in changes),
                        'command': text(item['command']), 'cwd': text(item['cwd']),
                        'status': item['tool_status'], 'exitCode': item['exit_code'],
                        'durationMs': item['duration_ms'], 'outputLength': item['output_length'] or 0,
                        'changes': changes, 'revision': item['updated_at_ordinal'],
                        'created': timestamp(item['created_at_ms'], True), 'ordinal': item['rollout_ordinal']})
                if body and role:
                    messages.append({'id': item['item_id'], 'role': role, 'text': body,
                                     'phase': item['phase'] if role == 'assistant' else None,
                                     'created': timestamp(item['created_at_ms'], True),
                                     'ordinal': item['rollout_ordinal']})
            answers = [item['text'] for item in messages if item['role'] == 'assistant']
            finals = [item['text'] for item in messages if item['role'] == 'assistant' and item['phase'] in ('final_answer', 'final')]
            error = ''
            if row['error_json']:
                try:
                    value = json.loads(row['error_json'])
                    error = text(value.get('message')) if isinstance(value, dict) else text(value)
                except (ValueError, TypeError):
                    error = text(row['error_json'])
            result.append({'codexTurnId': row['turn_id'], 'codexOrdinal': row['rollout_ordinal'],
                           'created': timestamp(row['started_at']),
                           'status': 'running' if row['status'] in ACTIVE else row['status'],
                           'prompt': '\n\n'.join(item['text'] for item in messages if item['role'] == 'user'),
                           'messages': freeze_messages(messages),
                           'summary': '\n\n'.join(part for part in summaries if part),
                           'output': '\n\n'.join(answers),
                           'result': '\n\n'.join(finals) or (answers[-1] if answers and row['status'] == 'completed' else ''),
                           'error': error if row['status'] in ('failed', 'interrupted') else ''})
        return result

    def read_tool_detail(self, thread_id, item_id):
        if not valid_id(thread_id) or not isinstance(item_id, str):
            return {'available': False}
        connection = None
        try:
            # Recheck visibility without loading the whole timeline or disturbing
            # the polling cache. Resolve the alias in the same history snapshot.
            with closing(open_readonly(self.home / 'state_5.sqlite')) as state:
                record, segments = _resolve_threads(state, [thread_id], self.catalog).get(thread_id, (None, None))
                if record is None or record['archived']:
                    return {'available': False}
                connection = open_readonly(self.home / 'thread_history_1.sqlite')
                # Reused item IDs must not return content from a different segment.
                placeholders = ','.join('?' for _ in segments)
                matches = connection.execute(f'''SELECT thread_id FROM thread_items
                    WHERE thread_id IN ({placeholders}) AND item_id=?
                    AND item_type IN ('commandExecution','fileChange') LIMIT 2''',
                    (*segments, item_id)).fetchall()
                if len(matches) != 1:
                    return {'available': False}
                actual = matches[0][0]
            row = connection.execute('''SELECT item_type,
                substr(json_extract(item_json,'$.command'),1,?),
                substr(json_extract(item_json,'$.aggregatedOutput'),1,?),
                substr(json_extract(item_json,'$.aggregatedOutput'),-?),
                length(json_extract(item_json,'$.aggregatedOutput'))
                FROM thread_items WHERE thread_id=? AND item_id=?
                  AND item_type IN ('commandExecution','fileChange')''',
                (MAX_DETAIL_CHARS, MAX_DETAIL_CHARS, MAX_DETAIL_CHARS // 2, actual, item_id)).fetchone()
            if row is None:
                return {'available': False}
            if row[0] == 'commandExecution':
                output = text(row[2])
                truncated = (row[4] or 0) > MAX_DETAIL_CHARS
                if truncated:
                    output = output[:MAX_DETAIL_CHARS // 2] + '\n\n…（输出较长，已省略中间部分）…\n\n' + text(row[3])
                return {'available': True, 'command': text(row[1]), 'output': output, 'truncated': truncated}
            changes = connection.execute('''SELECT json_extract(change.value,'$.path'),
                json_extract(change.value,'$.kind.type'),json_extract(change.value,'$.kind.move_path'),
                json_extract(change.value,'$.diff')
                FROM thread_items item,json_each(item.item_json,'$.changes') change
                WHERE item.thread_id=? AND item.item_id=? AND item.item_type='fileChange' AND change.type='object' ''',
                (actual, item_id))
            result = []
            for change in changes:
                diff = text(change[3])
                result.append({'path': text(change[0]), 'kind': change[1], 'movePath': text(change[2]) or None,
                               'diff': diff})
            return {'available': True, 'changes': result, 'truncated': False}
        except (OSError, sqlite3.Error, ValueError, TypeError):
            return {'available': False}
        finally:
            if connection is not None:
                connection.close()
