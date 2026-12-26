"""Read only Codex thread-index metadata for the companion's activity cards.

Only the segment ID suffix is projected from rollout metadata. No transcript
files, message/title fallbacks, previews, tool items, error payloads or logs
are read. SQLite authorizers enforce column-level allowlists.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
import unicodedata
from urllib.parse import quote

from thread_identity import current_segments

SCHEMA_VERSION = 1
MAX_ROOTS = 128
RECENT_SECONDS = 600
DESKTOP_ORIGINATOR = 'Codex Desktop'
STATE_COLUMNS = {
    'threads': frozenset(('id', 'name', 'archived', 'originator', 'source', 'project_id', 'updated_at_ms')),
    'projects': frozenset(('id', 'name')),
    'thread_spawn_edges': frozenset(('parent_thread_id', 'child_thread_id', 'status')),
    'thread_read_receipts': frozenset(('thread_id', 'first_unread_turn', 'last_published_turn')),
}
HISTORY_COLUMNS = {
    'thread_turns': frozenset(('thread_id', 'turn_id', 'rollout_ordinal', 'status',
                             'started_at', 'completed_at', 'duration_ms', 'root_turn_id')),
}
_IDENTIFIER = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}\Z')
ROOT_WHERE = """t.archived = 0
    AND NOT coalesce(t.source IN ('subagent', 'internal')
                    OR t.source GLOB '{"subagent":*' OR t.source GLOB '{"internal":*', 0)
    AND NOT EXISTS (SELECT 1 FROM thread_spawn_edges edge
                    WHERE edge.child_thread_id = t.id)"""


class UnsupportedSchema(Exception):
    pass


def _authorizer(columns, *, segment_lookup=False):
    allowed_functions = {'count', 'max', 'coalesce', 'glob'}
    def authorize(action, first, second, database, trigger):
        if segment_lookup and trigger == 'history_keys':
            if action == sqlite3.SQLITE_READ and first == 'threads' and second == 'rollout_path':
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and second == 'substr':
                return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            return (sqlite3.SQLITE_OK if first in columns
                    and (second in columns[first] or second == '') else sqlite3.SQLITE_DENY)
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_OK if second in allowed_functions else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            return sqlite3.SQLITE_OK if first == 'table_info' and second in columns else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY
    return authorize


def open_index(path: Path, columns):
    connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                                 timeout=0.1, isolation_level=None)
    connection.execute('PRAGMA query_only=ON')
    # Keep the per-database snapshot stable across the count, root, receipt
    # and linked-turn queries. The read-only connection closes after each poll.
    connection.execute('BEGIN')
    connection.row_factory = sqlite3.Row
    connection.set_authorizer(_authorizer(columns))
    return connection


def _check_schema(connection, tables):
    available = {}
    for table, required in tables.items():
        present = {row['name'] for row in connection.execute(f'PRAGMA table_info("{table}")')}
        if not required <= present:
            raise UnsupportedSchema(table)
        available[table] = present
    return available


def _segments(state):
    # Permit the fixed suffix projection only for this query. The normal
    # task reader cannot select the rollout_path column, even afterwards.
    state.set_authorizer(_authorizer(STATE_COLUMNS, segment_lookup=True))
    try:
        return current_segments(state)
    finally:
        state.set_authorizer(_authorizer(STATE_COLUMNS))


def plain_label(value, fallback=''):
    if not isinstance(value, str):
        return fallback
    value = unicodedata.normalize('NFC', value)
    value = ''.join(' ' if character.isspace() else character
                    for character in value
                    if character.isspace() or not unicodedata.category(character).startswith('C'))
    value = ' '.join(value.split())[:160].strip()
    return value or fallback


def _timestamp(value, *, milliseconds=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    seconds = value / 1000 if milliseconds else value
    return float(seconds) if 0 <= seconds <= 253402300799 else None


def _identifier(value):
    return isinstance(value, str) and bool(_IDENTIFIER.fullmatch(value))


def _base(now):
    return {'schemaVersion': SCHEMA_VERSION, 'source': 'local-thread-index',
            'observedAt': datetime.fromtimestamp(now, timezone.utc).isoformat(timespec='milliseconds'),
            'available': False, 'reason': None, 'sessions': [], 'truncated': False}


def _latest_turns(history, thread_ids):
    placeholders = ','.join('?' for _ in thread_ids)
    return history.execute(f"""
        SELECT turn.thread_id, turn.turn_id, turn.rollout_ordinal, turn.status,
               turn.started_at, turn.completed_at, turn.duration_ms, turn.root_turn_id
        FROM (SELECT thread_id, max(rollout_ordinal) AS latest
              FROM thread_turns WHERE thread_id IN ({placeholders})
              GROUP BY thread_id) last
        JOIN thread_turns turn ON turn.thread_id = last.thread_id
                               AND turn.rollout_ordinal = last.latest
        ORDER BY turn.rollout_ordinal DESC, turn.turn_id ASC
    """, tuple(thread_ids)).fetchall()


def _latest_by_owner(history, roots, segments):
    """Compare recency across segments, but keep ordinal ordering within each."""
    if not roots:
        return {}
    owners = {logical: logical for logical in roots}
    owners.update({segments[key]: key for key in roots if key in segments})
    latest = {}
    for turn in _latest_turns(history, owners):
        logical = owners[turn['thread_id']]
        if not _identifier(turn['turn_id']):
            continue
        current = latest.get(logical)
        if current is None or (_timestamp(turn['started_at']) or 0, turn['thread_id'] == segments.get(logical)) > (
                _timestamp(current['started_at']) or 0, current['thread_id'] == segments.get(logical)):
            latest[logical] = turn
    return latest


def _unread_ordinals(history, roots, segments):
    receipts = [(key, segment, row['first_unread_turn']) for key, row in roots.items()
                if _identifier(row['first_unread_turn'])
                for segment in (key, segments.get(key)) if segment is not None]
    if not receipts:
        return {}
    placeholders = ','.join('(?,?,?)' for _ in receipts)
    rows = history.execute(f"""
        WITH unread(logical_id, thread_id, turn_id) AS (VALUES {placeholders})
        SELECT unread.logical_id, turn.rollout_ordinal FROM unread
        JOIN thread_turns turn ON turn.thread_id = unread.thread_id
                               AND turn.turn_id = unread.turn_id
    """, [field for pair in receipts for field in pair])
    return {row['logical_id']: row['rollout_ordinal'] for row in rows}


def _restore_linked_activity(state, history, sessions, app_start, now, segments):
    """Use a confirmed new turn in a linked task when its root projection lags."""
    roots = {row['thread_id']: row for row in sessions if not row['external'] and row['state'] != 'running'}
    if not roots or app_start is None:
        return
    placeholders = ','.join('?' for _ in roots)
    children = state.execute(f"""
        SELECT child.id, edge.parent_thread_id
        FROM thread_spawn_edges edge
        JOIN threads child ON child.id = edge.child_thread_id
        WHERE edge.parent_thread_id IN ({placeholders}) AND edge.status = 'open'
          AND child.archived = 0 AND child.originator = 'Codex Desktop'
          AND child.updated_at_ms BETWEEN ? AND ?
        ORDER BY child.updated_at_ms DESC, child.id ASC LIMIT ?
    """, (*roots, int((now - RECENT_SECONDS) * 1000), int(now * 1000), MAX_ROOTS)).fetchall()
    parents = {row['id']: row['parent_thread_id'] for row in children if _identifier(row['id'])}
    if not parents:
        return
    newest = {}
    for child_id, turn in _latest_by_owner(history, parents, segments).items():
        parent = roots[parents[child_id]]
        started = _timestamp(turn['started_at'])
        root_turn = turn['root_turn_id']
        indexed_at = parent['completed_at']
        if indexed_at is None:
            indexed_at = parent['started_at']
        if (turn['status'] != 'inProgress' or turn['completed_at'] is not None
                or started is None or not math.floor(app_start) <= started <= now
                or indexed_at is None or started < indexed_at
                or not _identifier(root_turn) or root_turn in (turn['turn_id'], parent['turn_id'])):
            continue
        if history.execute('SELECT 1 FROM thread_turns WHERE thread_id IN (?,?) AND turn_id = ? LIMIT 1',
                           (parent['thread_id'], segments.get(parent['thread_id']), root_turn)).fetchone() is not None:
            continue
        previous = newest.get(parent['thread_id'])
        if previous is None or started > previous[0]:
            newest[parent['thread_id']] = (started, root_turn)
    for thread_id, (_, root_turn) in newest.items():
        roots[thread_id].update(state='running', stateEvidence='linked-turn-index',
                                activity_token='linked-turn:' + root_turn)


def snapshot(codex_home: Path | str | None = None, *, app_started_at=None,
             now=None, limit=MAX_ROOTS):
    now = time.time() if now is None else float(now)
    result = _base(now)
    limit = min(MAX_ROOTS, max(1, int(limit)))
    home = Path(codex_home or os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    app_start = _timestamp(app_started_at)
    result['appStartedAt'] = app_start
    state = history = None
    try:
        state = open_index(home / 'state_5.sqlite', STATE_COLUMNS)
        history = open_index(home / 'thread_history_1.sqlite', HISTORY_COLUMNS)
        columns = _check_schema(state, STATE_COLUMNS)
        _check_schema(history, HISTORY_COLUMNS)
        total = state.execute(f'SELECT count(*) FROM threads t WHERE {ROOT_WHERE}').fetchone()[0]
        roots = state.execute(f"""
            SELECT t.id, t.name, t.originator, t.updated_at_ms, p.name AS project_name,
                   receipt.thread_id AS receipt_thread_id,
                   receipt.first_unread_turn, receipt.last_published_turn
            FROM threads t
            LEFT JOIN projects p ON p.id = t.project_id
            LEFT JOIN thread_read_receipts receipt ON receipt.thread_id = t.id
            WHERE {ROOT_WHERE}
            ORDER BY t.updated_at_ms DESC, t.id ASC LIMIT ?
        """, (limit,)).fetchall()
        result['truncated'] = total > limit
        result['rootCount'] = total
        if not roots:
            result.update(available=True)
            return result
        by_id = {row['id']: row for row in roots if _identifier(row['id'])}
        if not by_id:
            result.update(available=True)
            return result
        segments = _segments(state) if 'rollout_path' in columns['threads'] else {}
        latest = _latest_by_owner(history, by_id, segments)
        earliest_unread = _unread_ordinals(history, by_id, segments)
        sessions = []
        for thread_id, turn in latest.items():
            turn_id = turn['turn_id']
            root = by_id[thread_id]
            started = _timestamp(turn['started_at'])
            completed = _timestamp(turn['completed_at'])
            updated = _timestamp(root['updated_at_ms'], milliseconds=True)
            external = root['originator'] != DESKTOP_ORIGINATOR
            raw_status = turn['status']
            mapped = {'inProgress': 'running', 'completed': 'completed',
                      'failed': 'failed', 'interrupted': 'idle'}.get(raw_status, 'unknown')
            stale_runtime = False
            unknown_reason = None
            if mapped == 'running' and not external and app_start is not None:
                # The source records whole seconds; do not reject a turn that
                # began during the same second as the GUI process.
                if started is None or started < math.floor(app_start):
                    mapped = 'unknown'
                    stale_runtime = True
                    unknown_reason = 'before-current-app' if started is not None else 'missing-start-time'
            if mapped == 'unknown' and unknown_reason is None:
                unknown_reason = 'unsupported-index-state'
            unread = None
            if root['receipt_thread_id'] is not None:
                first = root['first_unread_turn']
                if first is None:
                    unread = False
                elif first == turn_id:
                    unread = True
                elif thread_id in earliest_unread:
                    unread = earliest_unread[thread_id] <= turn['rollout_ordinal']
            terminal_time = completed if completed is not None else updated
            recent_unread = (mapped in ('completed', 'failed') and unread is True
                             and terminal_time is not None and 0 <= now - terminal_time <= RECENT_SECONDS)
            sessions.append({
                'key': 'local:' + thread_id, 'thread_id': thread_id, 'turn_id': turn_id,
                'external': external,
                'title': plain_label(root['name'], '未命名任务'),
                'project': plain_label(root['project_name']),
                'state': mapped, 'started_at': started, 'completed_at': completed,
                'updated_at': updated, 'duration_ms': turn['duration_ms'],
                'unread': unread, 'stale_runtime': stale_runtime,
                'unknown_reason': unknown_reason,
                'initial_visible': mapped == 'running' or recent_unread,
                'routeUri': 'codex://threads/' + quote(thread_id, safe=''),
            })
        _restore_linked_activity(state, history, sessions, app_start, now, segments)
        priority = {'running': 0, 'failed': 1, 'completed': 2, 'unknown': 3, 'idle': 4}
        sessions.sort(key=lambda row: (priority[row['state']], -(row['updated_at'] or 0), row['key']))
        result.update(available=True, sessions=sessions)
        return result
    except UnsupportedSchema:
        result['reason'] = 'unsupported-index-schema'
    except sqlite3.Error as error:
        code = getattr(error, 'sqlite_errorcode', None)
        result['reason'] = ('database-busy' if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                            else 'index-unavailable')
    except (OSError, ValueError, TypeError, OverflowError):
        result['reason'] = 'index-unavailable'
    finally:
        if history is not None:
            history.close()
        if state is not None:
            state.close()
    return result


def parse_app_time(value):
    if value is None:
        return None
    try:
        number = float(value)
    except ValueError:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            raise ValueError('An ISO application start time must include a timezone')
        number = stamp.timestamp()
    if _timestamp(number) is None:
        raise ValueError('Invalid application start time')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', action='store_true', required=True)
    parser.add_argument('--codex-home', type=Path)
    parser.add_argument('--app-started-at')
    args = parser.parse_args(argv)
    try:
        app_start = parse_app_time(args.app_started_at)
    except (ValueError, OverflowError):
        parser.error('Invalid --app-started-at; use epoch seconds or timezone-aware ISO 8601')
    print(json.dumps(snapshot(args.codex_home, app_started_at=app_start), ensure_ascii=True,
                     separators=(',', ':'), allow_nan=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
