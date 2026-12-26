"""Read-only projection of the local Codex index, independent of Qt.

Expose public messages and tool metadata. Query outputs and file changes only
on explicit detail requests. Do not open rollout files or read private reasoning.
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z')
UUID = re.compile(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}')
ACTIVE = {'inProgress', 'running', 'pending', 'waitingForApproval', 'waitingForInput'}
ITEM_TYPES = "('userMessage','agentMessage','reasoning','commandExecution','fileChange')"
MAX_DETAIL_CHARS = 1024 * 1024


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


def _rollout_id(row):
    ids = UUID.findall(text(row['rollout_path']))
    return ids[-1] if ids else None


def _resolve_threads(state, requested):
    """Use the primary key first. Only legacy rollout UUIDs need a path scan."""
    keys = list(requested)
    columns = 'id, rollout_path, name, title, cwd, archived'
    rows = {}
    for start in range(0, len(keys), 500):
        batch = keys[start:start + 500]
        placeholders = ','.join('?' for _ in batch)
        for row in state.execute(f'SELECT {columns} FROM threads WHERE id IN ({placeholders})', batch):
            rows[row['id']] = row
    candidates = {key for key in keys if key not in rows and UUID.fullmatch(key)}
    for key, row in rows.items():
        alias = _rollout_id(row)
        if alias and alias != key:
            candidates.add(alias)
    owners, real_ids = {}, set()
    if candidates:
        for row in state.execute(f'SELECT {columns} FROM threads'):
            if row['id'] in candidates:
                real_ids.add(row['id'])
            alias = _rollout_id(row)
            if alias in candidates:
                owners[alias] = row if alias not in owners else None
    result = {}
    for key in keys:
        row = rows.get(key)
        if row is None and key in owners:
            row = owners[key]
            if row is None:
                continue  # Ambiguous rollout alias. No deletion inferred.
        alias = _rollout_id(row) if row is not None else None
        # A rollout must never expose a different thread, even if archived.
        fallback = alias if alias not in real_ids and owners.get(alias) is not None else None
        result[key] = row, fallback
    return result


def _history_id(history, row, fallback):
    if fallback:
        for key in (row['id'], fallback):
            if history.execute('SELECT 1 FROM thread_turns WHERE thread_id=? LIMIT 1', (key,)).fetchone():
                return key
    return row['id']


def _item_revision(history, thread_id):
    # Ordinal totals alone collide when a re-index replaces an earlier item.
    # Hash only version metadata, never the message or command payloads.
    revisions = history.execute(f'''SELECT json_group_array(json_array(
        turn_id,item_id,item_type,rollout_ordinal,updated_at_ordinal))
        FROM thread_items WHERE thread_id=? AND item_type IN {ITEM_TYPES}''', (thread_id,)).fetchone()[0]
    return hashlib.sha256(revisions.encode('utf-8')).digest()


class ConversationReader:
    def __init__(self, home=None):
        self.home = Path(home or os.environ.get('CODEX_HOME') or Path.home() / '.codex')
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
            for key, (row, fallback) in _resolve_threads(state, requested).items():
                if row is None:
                    result['threads'][key] = {'threadId': key, 'visible': False, 'reason': 'deleted'}
                    continue
                metadata = {'threadId': row['id'], 'visible': not bool(row['archived']),
                            'title': text(row['name']) or text(row['title']) or '未命名对话',
                            'cwd': text(row['cwd']), 'reason': 'archived' if row['archived'] else None}
                if row['archived']:
                    result['threads'][key] = metadata
                    continue
                actual = _history_id(history, row, fallback)
                turns = history.execute('''SELECT turn_id,status,error_json,started_at,completed_at,rollout_ordinal
                    FROM thread_turns WHERE thread_id=? ORDER BY rollout_ordinal,started_at,turn_id''', (actual,)).fetchall()
                fingerprint = (tuple(tuple(turn) for turn in turns), _item_revision(history, actual))
                cached = active_cache.get(actual) or self.cache.get(actual)
                if any(not valid_id(turn['turn_id']) for turn in turns):
                    public_turns = None
                elif cached is not None and cached[0] == fingerprint:
                    public_turns = cached[1]
                else:
                    try:
                        public_turns = self._read_turns(history, actual, turns)
                    except sqlite3.OperationalError as error:
                        if 'malformed JSON' not in str(error):
                            raise
                        public_turns = None
                if public_turns is None:
                    # A partial projection must not replace confirmed local turns.
                    metadata.update(historyAvailable=False, historyIncomplete=True, turns=[])
                    result['threads'][key] = metadata
                    continue
                active_cache[actual] = (fingerprint, public_turns)
                metadata.update(actualThreadId=actual, turns=public_turns, historyAvailable=bool(turns))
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

    def _read_turns(self, connection, thread_id, turns):
        # Large output/diffs stay in Codex until the user expands that item.
        # reasoning.content and image payloads are never selected.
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
            ORDER BY rollout_ordinal,item_id''', (thread_id,)).fetchall()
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
                           'messages': messages, 'summary': '\n\n'.join(part for part in summaries if part),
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
                record, fallback = _resolve_threads(state, [thread_id]).get(thread_id, (None, None))
                if record is None or record['archived']:
                    return {'available': False}
                connection = open_readonly(self.home / 'thread_history_1.sqlite')
                actual = _history_id(connection, record, fallback)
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
