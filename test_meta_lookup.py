"""Incremental lookup tests. All browser and delivery operations are simulated."""
import sqlite3
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

import arepo_dispatch as dispatch
import arepo_requests as jobs
import meta_incremental as queue
import meta_pilot_ten as pilot
import meta_turns as turns
from scrappers.meta_inbox import INBOX_URL, PAGE_ID, MetaInboxReader


def card(name='Lector', **changes):
    row = dict(id='', url='', name=name, surface='thread_list/thread_row/lib:thread_title',
               preview='Vista previa privada', unread='1', mid='mid.new')
    return row | changes


def snapshot(cid='42', mid='mid.new'):
    return dict(page_id=PAGE_ID, thread_id=cid, name='Lector',
                url=INBOX_URL + '&selected_item_id=' + cid,
                messages=[dict(id=mid, role='user', content='Texto del chat')])


class Lookup(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.enterContext(patch.object(jobs, 'transaction', return_value=self.db))
        queue.setup(self.db)
        self.now = 1_800_000_000
        clock = Mock()
        clock.time.side_effect = lambda: self.now
        for module in (turns, queue):
            self.enterContext(patch.object(module, 'time', clock))
        self.reader = MetaInboxReader()
        self.reader.owner = queue.acquire(self.db, self.now)
        self.reader.lookup_due = {}
        self.reader.list_position = Mock(return_value=dict(top=0, height=100, total=100))
        self.reader.stop_event.wait = Mock()
        self.rows = [card()]
        self.driver = Mock(current_url=snapshot()['url'])
        self.driver.get_log.return_value = []
        self.driver.execute_script.side_effect = lambda js, *args: [r.copy() for r in self.rows] if args else ''
        self.callback = Mock()
        self.select = self.enterContext(patch.object(pilot, 'select', return_value=snapshot()))
        self.delivery = self.enterContext(patch.object(dispatch, 'next_delivery', return_value='77'))
        self.enterContext(patch.object(dispatch, 'hold_unapproved'))
        self.enterContext(patch.object(dispatch, 'park_missing_routes'))
        self.send = self.enterContext(patch.object(dispatch, 'execute'))
        self.enterContext(patch('arepo_followups.next_followup', return_value=None))

    def task(self):
        return turns.task(self.db, queue.state(self.db), self.reader, self.now)

    def begin_lookup(self):
        turns.discover(self.reader, self.driver, False)
        kind, row = self.task()
        self.assertEqual(kind, 'lookup')
        token = queue.begin(self.db, self.reader.owner, kind, self.now)
        self.assertTrue(token)
        return dict(row, token=token)

    def test_only_unique_unlinked_cards_become_temporary_locators(self):
        self.reader.excluded_ids = {'88'}
        self.reader.discovered_names = {'88': 'Excluido'}
        self.rows += [card('Otra'), card('Otra'), card('Excluido'), card('Sin superficie', surface=''),
                      card('Mal ID', id='0'), card('Mal enlace', url='https://example.invalid/'),
                      card('Conflicto', id='31', url=snapshot()['url'])]
        turns.discover(self.reader, self.driver, True)
        self.assertEqual(list(self.reader.unlinked), ['Lector'])
        self.assertNotIn('preview', self.reader.unlinked['Lector'])
        self.assertIsNone(queue.next_chat(self.db, self.now))
        self.select.assert_not_called()
        self.delivery.assert_not_called()

    def test_lookup_records_verified_id_and_ignores_only_matching_badge_clear(self):
        target = self.begin_lookup()
        turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        self.callback.assert_called_once_with(dict(snapshot(), incremental=True, recent_inbox=True))
        self.assertEqual(target['resolved']['conversation_id'], '42')
        self.assertNotIn('Vista previa privada', str(target['resolved']))
        queue.finish(self.db, self.reader.owner, target['token'], self.now, target['resolved'])
        self.rows = [card(unread='0')]
        turns.discover(self.reader, self.driver, False)
        self.assertEqual(self.task(), (None, None))
        self.rows = [card(unread='0', mid='mid.other')]
        turns.discover(self.reader, self.driver, False)
        self.assertEqual(self.task()[0], 'lookup')
        self.send.assert_not_called()
        self.driver.switch_to.new_window.assert_not_called()

    def test_changed_card_is_not_opened_and_scroll_is_restored(self):
        target = dict(self.begin_lookup(), offset=80)
        self.rows = [card(preview='Otro texto')]
        with self.assertRaises(ValueError):
            turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        self.assertEqual([c.args[1] for c in self.reader.list_position.call_args_list], [80, 0])
        self.select.assert_not_called()
        self.callback.assert_not_called()
        self.assertEqual(self.task(), (None, None))

    def test_expired_cooldown_does_not_preempt_an_unseen_row(self):
        self.rows.append(card('Segundo', mid='mid.second'))
        target = self.begin_lookup()
        turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        queue.finish(self.db, self.reader.owner, target['token'], self.now, target['resolved'])
        self.now += 3601
        turns.discover(self.reader, self.driver, True)
        self.assertEqual(self.reader.lookup_due, {})
        self.assertEqual(self.task()[1]['name'], 'Segundo')
        self.rows[0]['mid'] = 'mid.changed'
        turns.discover(self.reader, self.driver, False)
        self.assertEqual(self.task()[1]['name'], 'Lector')

    def test_unverified_identity_or_messages_never_reach_intake(self):
        target = self.begin_lookup()
        for change in (dict(thread_id='17'), dict(page_id='17'), dict(name='Otra'),
                       dict(url=snapshot('17')['url']), dict(url='https://example.invalid/'),
                       dict(messages=[]), dict(messages=[dict(id='temp')]),
                       dict(messages=[dict(id='mid.other')]), dict(messages=[dict(id='mid.new')]*2)):
            with self.subTest(change=change), self.assertRaises((ValueError, HTTPException)):
                self.select.return_value = snapshot() | change
                turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        self.select.return_value = snapshot()
        self.reader.excluded_ids.add('42')
        with self.assertRaises(ValueError):
            turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        self.assertIsNone(queue.next_chat(self.db, self.now))
        self.callback.assert_not_called()

    def test_turn_checked_before_open_and_after_selection(self):
        target = self.begin_lookup()
        with self.assertRaises(ValueError):
            turns.visit(self.reader, self.driver, self.callback, 'lookup', dict(target, token='old'))
        self.select.assert_not_called()
        def cancel(*args):
            queue.halt(self.db, 'stopped')
            return snapshot()
        self.select.side_effect = cancel
        with self.assertRaises(ValueError):
            turns.visit(self.reader, self.driver, self.callback, 'lookup', target)
        self.callback.assert_not_called()
        self.assertIsNone(queue.next_chat(self.db, self.now))

    def test_both_sources_share_priority_and_alternate_on_ties(self):
        queue.discover(self.db, [card('Con ID', id='92', unread='1')], self.now)
        self.rows = [card('Leído', unread='0')]
        turns.discover(self.reader, self.driver, False)
        self.assertEqual(self.task()[0], 'chat')
        self.rows.append(card('Nuevo'))
        turns.discover(self.reader, self.driver, False)
        self.assertEqual(self.task()[1]['name'], 'Nuevo')
        self.reader.last_lookup = True
        self.assertEqual(self.task()[0], 'chat')
        self.db.execute('UPDATE meta_reader SET streak=2')
        self.assertEqual(self.task()[1]['name'], 'Leído')
        self.rows = [card('Nuevo')]
        turns.discover(self.reader, self.driver, False)
        queue.discover(self.db, [card('Normal', id='93', unread='0')], self.now)
        self.reader.last_lookup = False
        self.assertEqual(self.task()[1]['conversation_id'], '93')

    def test_ready_deliveries_alternate_with_lookup_and_backlog_on_one_clock(self):
        queue.discover(self.db, [card('Normal', id='93', unread=False)], self.now)
        self.db.execute('UPDATE meta_reader SET dispatch=1, min_seconds=180, max_seconds=180')
        self.reader.wake_event = Mock()
        def advance(seconds):
            self.now += seconds
            self.assertLess(self.reader.wake_event.wait.call_count, 100)
        self.reader.wake_event.wait.side_effect = advance
        visits = []
        real_visit = turns.visit
        def visit(reader, driver, callback, kind, data):
            visits.append((kind, self.now))
            if kind == 'lookup':
                real_visit(reader, driver, callback, kind, data)
                self.rows = [card('Otro sin leer', mid='mid.other')]
            if len(visits) == 4:
                reader.stop_event.set()
        with patch.object(turns, 'visit', side_effect=visit):
            turns.session(self.reader, self.driver, self.callback)
        self.assertEqual([kind for kind, _ in visits], ['delivery', 'lookup', 'delivery', 'chat'])
        self.assertEqual([t - visits[0][1] for _, t in visits], [0, 180, 360, 540])
        self.callback.assert_called_once()
        self.assertEqual(queue.state(self.db)['conversation_cursor'], '93')

    def test_failed_lookup_does_not_keep_preempting_deliveries(self):
        self.db.execute("UPDATE meta_reader SET dispatch=1, streak=2, last_kind='delivery'")
        target = self.begin_lookup()
        queue.finish(self.db, self.reader.owner, target['token'], self.now, ok=False)
        self.assertEqual(queue.state(self.db)['streak'], 0)
        self.assertEqual(self.task(), ('delivery', '77'))


class Selection(unittest.TestCase):
    def test_open_homonym_without_matching_mid_requires_a_new_selection(self):
        driver = Mock(current_url=snapshot('11')['url'])
        old = snapshot('11', 'mid.old')
        def script(js, *args):
            if 'dataset.messageId' in js:
                return ['mid.old']
            if '.click()' in js:
                driver.current_url = snapshot()['url']
            return True
        driver.execute_script.side_effect = script
        target = turns._locator(card(mid=None), 0)
        with patch.object(turns, 'guard'), patch.object(pilot, 'time'), \
                patch.object(pilot, 'WebDriverWait') as wait, \
                patch.object(pilot, 'parse_conversation', side_effect=lambda html, url: old if url == old['url'] else snapshot()):
            wait.return_value.until.side_effect = lambda ready: ready(driver)
            result = pilot.select(MetaInboxReader(), driver, target, set(), set())
        self.assertEqual(result, snapshot())
