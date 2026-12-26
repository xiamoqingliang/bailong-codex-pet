"""Synthetic Codex history rotation tests. Do not open any real chat or endpoint."""
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import activity_source
from activity_runtime import ActivityReducer, ActivityRuntime
from conversation_index import ConversationReader
from desktop_chat_window import DesktopChatWindow, DesktopWindowRejected
import test_activity_source as activity_fixture
from test_conversation_sync import DatabaseFixture
from thread_identity import rollout_key


def uid(number):
    return '12345678-1234-1234-1234-' + f'{number:012x}'


ROOT, MIDDLE, CURRENT, OTHER = (uid(i) for i in range(1, 5))


def filename(owner, segment, compressed=False):
    return f'rollout-2026-12-01T12-30-00-{owner}_{segment}.jsonl' + ('.zst' if compressed else '')


class CardIdentityTests(unittest.TestCase):
    def setUp(self):
        self.fx = activity_fixture.ActivitySourceTests()
        self.fx.setUp()
        self.addCleanup(self.fx.tearDown)

    def pointers(self, *pairs):
        self.fx.state.execute('ALTER TABLE threads ADD COLUMN rollout_path TEXT')
        for logical, name in pairs:
            self.fx.state.execute('UPDATE threads SET rollout_path=? WHERE id=?', (name, logical))

    def test_new_activity_is_keyed_and_opened_by_the_original_thread(self):
        fx = self.fx
        fx.thread(ROOT)
        fx.turn(ROOT, 'old', 903, 'interrupted', started=1100, completed=1110)
        fx.turn(CURRENT, 'current', 23607, started=1920)
        fx.receipt(ROOT, 'old', 'current')
        self.pointers((ROOT, 'private-directory/' + filename(ROOT, CURRENT)))
        result = fx.snapshot()
        self.assertTrue(result['available'])
        self.assertEqual(len(result['sessions']), 1)
        task = result['sessions'][0]
        self.assertEqual((task['state'], task['turn_id']), ('running', 'current'))
        self.assertEqual((task['key'], task['thread_id']), ('local:' + ROOT, ROOT))
        self.assertTrue(task['unread'])
        self.assertNotIn('private-directory', json.dumps(result))
        self.assertNotIn(CURRENT, json.dumps(result))
        runtime = ActivityRuntime.__new__(ActivityRuntime)
        runtime.active = runtime.available = True
        runtime.routes = {task['key']: task['routeUri']}
        launched = []
        runtime.opener = lambda uri: launched.append(uri) or True
        self.assertTrue(runtime.activate(task['key']))
        self.assertEqual(launched, ['codex://threads/' + ROOT])
        reducer = ActivityReducer()
        self.assertEqual(reducer.accept([task], 0), [task])
        fx.history.execute("UPDATE thread_turns SET status='completed',completed_at=1998 WHERE thread_id=?", (CURRENT,))
        self.assertEqual(reducer.accept(fx.snapshot()['sessions'], 1)[0]['state'], 'completed')

    def test_segment_without_old_turns_including_external_and_compressed(self):
        self.fx.thread(ROOT, originator='codex-tui')
        self.fx.turn(CURRENT, started=1700)
        self.pointers((ROOT, filename(ROOT, CURRENT, True)))
        task = self.fx.snapshot()['sessions'][0]
        self.assertTrue(task['external'])
        self.assertEqual((task['thread_id'], task['state']), (ROOT, 'running'))

    def test_fresh_direct_record_beats_outdated_alias(self):
        self.fx.thread(ROOT)
        self.fx.turn(ROOT, 'new', 1, 'completed', started=1950, completed=1960)
        self.fx.turn(CURRENT, 'stale', 999, started=1850)
        self.pointers((ROOT, filename(ROOT, CURRENT)))
        task = self.fx.snapshot()['sessions'][0]
        self.assertEqual((task['turn_id'], task['state']), ('new', 'completed'))

    def test_alias_cannot_bypass_archive_or_child_filter(self):
        fx = self.fx
        fx.thread(ROOT)
        fx.thread(CURRENT, archived=1)
        fx.thread(OTHER)
        fx.thread(MIDDLE, session_source='subagent')
        fx.turn(CURRENT)
        fx.turn(MIDDLE)
        self.pointers((ROOT, filename(ROOT, CURRENT)), (OTHER, filename(OTHER, MIDDLE)))
        self.assertEqual(fx.snapshot()['sessions'], [])

    def test_alias_shared_with_a_root_outside_the_query_limit_is_not_used(self):
        fx = self.fx
        fx.thread(ROOT, updated=1999)
        fx.thread(OTHER, updated=1970)
        fx.turn(CURRENT)
        self.pointers((ROOT, filename(ROOT, CURRENT)), (OTHER, filename(OTHER, CURRENT)))
        result = fx.snapshot(limit=1)
        self.assertTrue(result['truncated'])
        self.assertEqual(result['sessions'], [])

    def test_lookup_never_grants_access_to_raw_paths(self):
        self.fx.thread(ROOT)
        self.pointers((ROOT, filename(ROOT, CURRENT)))
        self.fx.state.commit()
        db = activity_source.open_index(self.fx.state_path, activity_source.STATE_COLUMNS)
        self.addCleanup(db.close)
        for phase in ('before', 'after'):
            if phase == 'after':
                self.assertEqual(activity_source._segments(db), {ROOT: CURRENT})
            for sql in ('SELECT rollout_path FROM threads', 'SELECT title FROM threads',
                        'SELECT substr(rollout_path,1) FROM threads'):
                with self.assertRaises(sqlite3.DatabaseError):
                    db.execute(sql)

    def test_linked_activity_checks_the_parent_segment_for_existing_turns(self):
        fx = self.fx
        fx.thread(ROOT)
        fx.thread(OTHER)
        fx.turn(CURRENT, 'earlier', 1, 'completed', started=1800, completed=1810)
        fx.turn(CURRENT, 'last', 2, 'completed', started=1820, completed=1830)
        fx.turn(MIDDLE, 'child', started=1900, root_turn_id='earlier')
        fx.state.execute("INSERT INTO thread_spawn_edges VALUES(?, ?, 'open')", (ROOT, OTHER))
        self.pointers((ROOT, filename(ROOT, CURRENT)), (OTHER, filename(OTHER, MIDDLE)))
        self.assertEqual(fx.snapshot()['sessions'][0]['state'], 'completed')
        fx.history.execute("UPDATE thread_turns SET root_turn_id='unindexed' WHERE thread_id=?", (MIDDLE,))
        self.assertEqual(fx.snapshot()['sessions'][0]['stateEvidence'], 'linked-turn-index')


class ConversationIdentityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.fx = DatabaseFixture(self.home)
        self.reader = ConversationReader(self.home)
        self.fx.thread(ROOT)
        self.fx.write(self.fx.state, 'UPDATE threads SET rollout_path=? WHERE id=?',
                      (filename(ROOT, CURRENT), ROOT))
        self.folder = self.home / 'sessions/2026/12/01'
        self.folder.mkdir(parents=True)
        (self.folder / filename(ROOT, MIDDLE, True)).touch()
        for i, segment in enumerate((ROOT, MIDDLE, CURRENT), 1):
            self.fx.turn(f'turn-{i}', 'inProgress' if i == 3 else 'completed', i*10, segment)
            self.fx.agent(f'msg-{i}', f'reply-{i}', i, turn=f'turn-{i}', thread=segment)
            self.fx.item(f'cmd-{i}', {'type':'commandExecution', 'aggregatedOutput':f'output-{i}'},
                         10+i, turn=f'turn-{i}', thread=segment)

    def test_chat_history_and_old_aliases_resolve_all_parts_in_order(self):
        with patch('pathlib.Path.open', side_effect=AssertionError('No transcript access')):
            data = self.reader.read([ROOT, MIDDLE, CURRENT])
        self.assertTrue(data['available'])
        for key in (ROOT, MIDDLE, CURRENT):
            record = data['threads'][key]
            self.assertEqual((record['threadId'], record['actualThreadId']), (ROOT, CURRENT))
            self.assertEqual([turn['output'] for turn in record['turns']], ['reply-1','reply-2','reply-3'])
            self.assertEqual(record['turns'][-1]['status'], 'running')
        for i in range(1, 4):
            detail = self.reader.read_tool_detail(ROOT, 'cmd-' + str(i))
            self.assertEqual(detail['output'], 'output-' + str(i))

    def test_window_checks_current_segment_but_never_sends_to_an_alias(self):
        from threading import Event
        window = DesktopChatWindow(Event(), lambda thread: None, reader=self.reader)
        window.follow(ROOT)
        self.assertEqual(window._turns()[-1]['codexTurnId'], 'turn-3')
        def reject_before_delivery(op, before_commit, **kwargs):
            before_commit()
            self.fail('Must not submit while working')
        window._invoke = reject_before_delivery
        with self.assertRaises(DesktopWindowRejected):
            window.start_turn(ROOT,'fixture',timeout=0)
        window.follow(MIDDLE)
        with self.assertRaises(DesktopWindowRejected):
            window._turns()

    def test_rotation_deduplicates_turn_and_never_guesses_duplicate_details(self):
        self.fx.turn('turn-2', 'completed', 20, CURRENT)
        self.fx.agent('replacement', 'new copy', 3, turn='turn-2', thread=CURRENT)
        self.fx.item('cmd-2', {'type':'commandExecution', 'aggregatedOutput':'ambiguous'},
                     33, turn='turn-2', thread=CURRENT)
        turns = self.reader.read([ROOT])['threads'][ROOT]['turns']
        self.assertEqual([row['output'] for row in turns], ['reply-1','new copy','reply-3'])
        self.assertFalse(self.reader.read_tool_detail(ROOT,'cmd-2')['available'])

    def test_new_real_owner_invalidates_cached_file_link(self):
        self.assertTrue(self.reader.read_tool_detail(ROOT,'cmd-2')['available'])
        self.fx.thread(MIDDLE)
        self.fx.write(self.fx.state,'UPDATE threads SET archived=1 WHERE id=?',(MIDDLE,))
        records = self.reader.read([ROOT,MIDDLE])['threads']
        self.assertFalse(records[MIDDLE]['visible'])
        self.assertEqual([turn['output'] for turn in records[ROOT]['turns']], ['reply-1','reply-3'])
        self.assertFalse(self.reader.read_tool_detail(ROOT,'cmd-2')['available'])

    def test_no_directory_id_or_invalid_extension_is_used(self):
        self.assertIsNone(rollout_key(f'{ROOT}/unknown.jsonl'))
        self.assertIsNone(rollout_key(f'rollout-{ROOT}.jsonl.bak'))
        self.assertEqual(rollout_key(filename(ROOT, CURRENT, True)),CURRENT)
