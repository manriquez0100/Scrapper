import asyncio
import unittest
from unittest.mock import AsyncMock, Mock
from llm_provider import LMStudioProvider
from sales_router import SalesRouter, select_books

TITLE = 'Historia de la Educación Publica en Mexico'


def book(number, **updates):
    return {'title': TITLE, 'author': 'Autor verificado', 'price': f'$ {300 + number}',
            'currency': 'MXN', 'availability': True, 'url': f'https://example.com/libro/{number}', **updates}


class SelectionTests(unittest.TestCase):
    def test_keeps_three_relevant_available_distinct_offers(self):
        data = [book(1), book(1), book(2, title='Otra historia de amor'), book(3, availability=False),
                book(8, title='Las TIC en la educación superior pública estatal en México: el caso de las licenciaturas en historia'),
                book(4, price='No disponible'), book(5), book(6), book(7)]
        selected = select_books(data, {'query': TITLE})
        self.assertEqual([b['url'] for b in selected], [book(i)['url'] for i in (1, 5, 6)])


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_four_sources_partial_failure_and_factual_three_book_reply(self):
        llm = Mock(generate=AsyncMock(side_effect=[f'{{"action":"search","query":"{TITLE}"}}', 'Hola, Fili. Estas son las opciones que encontramos:']))
        sources = {name: AsyncMock(return_value={'results': [book(i)]}) for i, name in enumerate(['buscalibre', 'mercadolibre', 'abebooks', 'amazon'], 1)}
        sources['amazon'].return_value = {'results': [book(4)], 'error': 'Error después de leer la ficha'}
        persist, catalog = Mock(), Mock(return_value=['/catalogos/test.png'])
        router = SalesRouter(llm, sources, persist, catalog, AsyncMock(return_value={'ganancia_envio': 200}), lambda text: text)
        progress = AsyncMock()
        response, images, results = await router.run('Fili Pecina', [{'role': 'user', 'content': TITLE}], TITLE, progress)
        self.assertEqual(len(results), 3)
        for source in sources.values():
            source.assert_awaited_once()
        self.assertIn('1.', response)
        self.assertIn('3.', response)
        self.assertNotIn('4.', response)
        self.assertIn('$ 301', response)
        self.assertNotIn('Ficha:', response)
        self.assertNotIn('https://example.com', response)
        self.assertEqual(images, ['/catalogos/test.png'])
        persist.assert_called_once()

    async def test_model_paraphrase_does_not_replace_requested_title(self):
        router = SalesRouter(Mock(generate=AsyncMock(return_value='{"action":"search","query":"historia educativa mexicana"}')), {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        request = await router.interpret([{'role': 'user', 'content': TITLE}], TITLE)
        self.assertEqual(request['query'], TITLE)
        self.assertEqual(request['method'], 'fallback')

    async def test_thanks_does_not_search_old_title(self):
        router = SalesRouter(Mock(generate=AsyncMock(return_value=f'{{"action":"search","query":"{TITLE}"}}')), {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        result = await router.interpret([{'role': 'user', 'content': TITLE}, {'role': 'user', 'content': 'Ok gracias'}], 'Ok gracias')
        self.assertEqual(result['action'], 'reply')

    async def test_two_verified_options_are_not_padded_with_unrelated_titles(self):
        llm = Mock(generate=AsyncMock(side_effect=[f'{{"action":"search","query":"{TITLE}"}}', 'Hola, estas son las opciones encontradas.']))
        source = AsyncMock(return_value={'results': [book(1), book(2), book(3, title='Otra historia de amor')]})
        router = SalesRouter(llm, {'buscalibre': source}, Mock(), Mock(return_value=[]), AsyncMock(return_value={'ganancia_envio': 200}), lambda text: text)
        response, _, results = await router.run('Fili', [{'role': 'user', 'content': TITLE}], TITLE, AsyncMock())
        self.assertEqual(len(results), 2)
        self.assertIn('solo pudimos verificar 2', response)
        self.assertNotIn('Otra historia de amor', response)


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_fifo_serializes_inference_and_keeps_event_loop_responsive(self):
        provider = LMStudioProvider()
        release, started = asyncio.Event(), asyncio.Event()
        order = []
        async def infer(messages, **kwargs):
            value = messages[0]['content']
            order.append(value)
            if value == '1':
                started.set()
                await release.wait()
            return value
        provider._generate_now = infer
        tasks = [asyncio.create_task(provider.generate([{'role': 'user', 'content': str(i)}])) for i in (1, 2, 3)]
        try:
            await started.wait()
            self.assertEqual(provider.queue_status()['queued'], 2)
            self.assertEqual(order, ['1'])
            await asyncio.sleep(0)
            release.set()
            self.assertEqual(await asyncio.gather(*tasks), ['1', '2', '3'])
            self.assertEqual(order, ['1', '2', '3'])
        finally:
            await provider.close()

    async def test_cancelled_inference_does_not_block_next_request(self):
        provider = LMStudioProvider()
        started = asyncio.Event()
        async def infer(messages, **kwargs):
            if messages[0]['content'] == 'first':
                started.set()
                await asyncio.Event().wait()
            return 'next'
        provider._generate_now = infer
        first = asyncio.create_task(provider.generate([{'role': 'user', 'content': 'first'}]))
        await started.wait()
        second = asyncio.create_task(provider.generate([{'role': 'user', 'content': 'second'}]))
        first.cancel()
        try:
            await asyncio.gather(first, return_exceptions=True)
            self.assertEqual(await asyncio.wait_for(second, 1), 'next')
        finally:
            await provider.close()


if __name__ == '__main__':
    unittest.main()
