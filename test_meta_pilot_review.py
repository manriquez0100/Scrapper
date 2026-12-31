"""Synthetic examples only. There is no Meta, database or service fixture."""
import unittest
from copy import deepcopy

from meta_pilot_review import PAGE_ID, review


def chat(*turns):
    return dict(thread_id='123', page_id=PAGE_ID, name='Ana',
                messages=[dict(id=f'mid.{i}', role=role, content=body)
                          for i, (role, body) in enumerate(turns)])


def ask(*lines):
    return chat(*[('user', line) for line in lines])


class PilotReviewTests(unittest.TestCase):
    def test_title_and_greeting_across_messages(self):
        result = review(ask('¡Hola! Buenas tardes.', 'Busco el libro La tregua'), {}, [])
        self.assertEqual(result['query'], 'La tregua')
        self.assertTrue(result['draft'])
        self.assertNotIn('$', result['draft'])

    def test_missing_title(self):
        for text in ('¡Hola!', 'Hola, buenas tardes', 'Busco este libro', 'Precio?', 'Más información'):
            with self.subTest(text=text):
                result = review(ask(text), {}, [])
                self.assertIn('título', result['draft'])
                self.assertFalse(result['query'])

    def test_last_outbound_and_unidentified_media(self):
        for role in ('assistant', 'attachment', 'unknown'):
            self.assertFalse(review(chat(('user', 'Busco La tregua'), (role, 'Foto')), {}, [])['draft'])

    def test_context_blocks(self):
        for profile in ({'automation_closed': True}, {'meta': {'status': 'sending'}},
                        {'meta': {'thread_id': '321'}}, {'meta': {'name': 'Alicia'}},
                        {'outbound': {'a': {'status': 'delivery_unknown'}}},
                        {'lifecycle': {'stage': 'Pago reportado por verificar'}},
                        {'meta': {'messages': [{'id': 'mid.0'}, {'id': 'mid.1'}]}}):
            with self.subTest(profile=profile):
                self.assertFalse(review(ask('Busco La tregua'), profile, [])['draft'])

    def test_closed_and_payment(self):
        for text in ('Gracias', 'Ya no lo quiero', 'Pagué ayer', 'Quiero cancelar', 'Ya lo compré', 'Mi pedido'):
            with self.subTest(text=text):
                self.assertFalse(review(ask(text), {}, [])['draft'])
        self.assertFalse(review(ask('Busco La tregua', 'Ya pagué'), {}, [])['draft'])

    def test_prior_quote_in_chat_or_request(self):
        history = chat(('assistant', 'La tregua $400'), ('user', '¿Lo tienen?'))
        self.assertFalse(review(history, {}, [])['draft'])
        for row in ({'state': 'sent'}, {'state': 'merged', 'proof': 'mid.123'},
                    {'state': 'published'}, {'state': 'notified', 'result': '{"price":499}'},
                    {'state': 'review'}, {'state': 'searching', 'customer': 'Otro'}):
            with self.subTest(row=row):
                self.assertFalse(review(ask('Busco La tregua'), {}, [row])['draft'])

    def test_tracking_existing_search_does_not_resubmit_or_reprice(self):
        rows = [dict(title='La tregua', state='searching', details='{"event":"367726907539324:123:mid.0"}')]
        history = chat(('user', 'La tregua'), ('assistant', 'Con gusto lo buscamos'), ('user', '¿Alguna novedad?'))
        original = deepcopy((rows, history))
        result = review(history, {}, rows)
        self.assertIn('registrada', result['draft'])
        self.assertFalse(result['query'])
        self.assertEqual((rows, history), original)
        history['messages'][-1]['content'] = 'Mejor busco otro título'
        self.assertFalse(review(history, {}, rows)['draft'])


if __name__ == '__main__':
    unittest.main()
