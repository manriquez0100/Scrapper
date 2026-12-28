import asyncio
import unittest
from unittest.mock import AsyncMock, Mock
from llm_provider import LMStudioProvider
from sales_router import SalesRouter, catalog_search_url, select_books, welcome_message

TITLE = 'Historia de la Educación Publica en Mexico'


def book(number, **updates):
    return {'title': TITLE, 'author': 'Autor verificado', 'price': f'$ {300 + number}',
            'currency': 'MXN', 'availability': True, 'price_includes_shipping': True,
            'url': f'https://example.com/libro/{number}', **updates}


class SelectionTests(unittest.TestCase):
    def test_excludes_quotes_without_confirmed_shipping(self):
        selected = select_books([book(1, price_includes_shipping=False), book(2)], {'query': TITLE})
        self.assertEqual([b['url'] for b in selected], [book(2)['url']])

    def test_keeps_three_relevant_available_distinct_offers(self):
        data = [book(1), book(1), book(2, title='Otra historia de amor'), book(3, availability=False),
                book(8, title='Las TIC en la educación superior pública estatal en México: el caso de las licenciaturas en historia'),
                book(4, price='No disponible'), book(5), book(6), book(7)]
        selected = select_books(data, {'query': TITLE})
        self.assertEqual([b['url'] for b in selected], [book(i)['url'] for i in (1, 5, 6)])

    def test_author_request_returns_different_titles_by_that_author(self):
        options = [book(1, title='Rayuela', author='Julio Cortázar'),
                   book(2, title='Bestiario', author='Julio Cortázar'),
                   book(3, title='Otro libro', author='Otro autor')]
        chosen = select_books(options, {'query':'Cortázar','target':'author'})
        self.assertEqual([item['title'] for item in chosen], ['Rayuela','Bestiario'])


class RouterTests(unittest.IsolatedAsyncioTestCase):
    async def test_clean_author_reaches_every_source(self):
        for response in ('{"action":"search","query":"busco el libro de wilian atkinson"}', 'sin JSON'):
            sources = {key: AsyncMock(return_value={'results': []}) for key in ('buscalibre', 'amazon', 'abebooks')}
            model = Mock(generate=AsyncMock(return_value=response))
            router = SalesRouter(model, sources, Mock(), Mock(), AsyncMock(return_value={'ganancia_envio':200}), str)
            await router.run('Prueba', [], 'busco el libro de wilian atkinson', AsyncMock())
            model.generate.assert_awaited_once()
            for source in sources.values():
                self.assertEqual(source.await_args.args[0], 'william atkinson')
            self.assertEqual(sources['abebooks'].await_args.kwargs['author'], 'william atkinson')

    async def test_missing_or_ambiguous_reference_never_runs_scrapers(self):
        source, store = AsyncMock(), Mock()
        model = Mock(generate=AsyncMock(return_value='{"action":"search","query":"Rayuela"}'))
        router = SalesRouter(model, {'amazon':source}, Mock(), Mock(), AsyncMock(), str, catalog_lookup=store)
        for history in ([], [('assistant','Rayuela')], [('user','Rayuela'),('user','Pedro Páramo')],
                        [('user','Rayuela'),('user','Gracias')]):
            messages = [dict(role=r,content=c) for r,c in history]
            draft, _, _ = await router.run('Prueba', messages, 'Busco este libro', AsyncMock())
            self.assertIn('ISBN', draft)
        source.assert_not_awaited()
        store.assert_not_called()

    async def test_last_customer_title_resolves_reference(self):
        router = SalesRouter(Mock(generate=AsyncMock(return_value='{"action":"search","query":"Pedro Páramo"}')),
                             {}, Mock(), Mock(), AsyncMock(), str)
        history = [dict(role='user',content=m) for m in ('Pedro Páramo','Busco este libro')]
        self.assertEqual((await router.interpret(history, history[-1]['content']))['query'], 'Pedro Páramo')

    async def test_no_fallback_for_reply_and_preserve_title(self):
        router = SalesRouter(Mock(generate=AsyncMock(side_effect=['{"action":"reply"}','{"action":"search","query":"El libro de la selva"}'])),
                             {}, Mock(), Mock(), AsyncMock(), str)
        self.assertEqual((await router.interpret([], 'Ya sé que cuento con ustedes'))['action'], 'reply')
        request = await router.interpret([], 'Busco El libro de la selva')
        self.assertEqual((request['query'], request['target']), ('El libro de la selva','title'))

    async def test_initial_and_surname_do_not_pollute_title(self):
        source=AsyncMock(return_value={'results':[book(1,title='Elogio a la Locura',author='Erasmo De Rotterdam'),
                                                  book(2,title='Elogio a la locura',author='Otra persona')]})
        router=SalesRouter(Mock(),{'buscalibre':source},Mock(),Mock(),AsyncMock(return_value={'ganancia_envio':200}),str)
        report=AsyncMock()
        _,_,found=await router.run('Prueba',[],'Elogio a la locura,  E. Rotterdam .',report)
        self.assertEqual(source.await_args.args[0],'Elogio a la locura')
        self.assertEqual([b['author'] for b in found],['Erasmo De Rotterdam'])
        sources=[c.kwargs['sources'] for c in report.await_args_list if 'sources' in c.kwargs][-1]
        self.assertEqual(sources['buscalibre']['rejected'],{'title_or_author':1})

    async def test_series_checks_store_even_when_direct_search_fails(self):
        source=AsyncMock(return_value={'results':[],'error':'timeout'})
        store=Mock(return_value=[book(1,title='Exilio / Los gatos guerreros. El poder de los tres',author='Erin Hunter',catalog_id='id')])
        persist=Mock()
        router=SalesRouter(Mock(),{'buscalibre':source},persist,Mock(),AsyncMock(return_value={'ganancia_envio':200}),str,catalog_lookup=store)
        text='busco la saga completa de los gatos guerreros de Erin Hunter, desde la season 2 a la 6'
        draft,_,found=await router.run('Prueba',[],text,AsyncMock())
        self.assertEqual(source.await_args.args[0],'los gatos guerreros')
        self.assertEqual(store.call_args.args[0]['scope'],'desde la season 2 a la 6')
        self.assertIn('tomos individuales',draft)
        self.assertEqual(len(found),1)
        persist.assert_not_called()

    async def test_failed_source_or_shipping_review_never_becomes_no_results(self):
        source=AsyncMock(return_value={'error':'timeout'})
        router=SalesRouter(Mock(),{'buscalibre':source},Mock(),Mock(),AsyncMock(return_value={'ganancia_envio':200}),str,
                           catalog_lookup=lambda request:[book(1,price_includes_shipping=False)])
        report=AsyncMock()
        draft,_,found=await router.run('Prueba',[],'Elogio a la locura, E. Rotterdam',report)
        self.assertTrue(report.await_args.kwargs['review_required'])
        self.assertNotIn('no pude verificar',draft)
        self.assertFalse(found)

    async def test_shareable_catalog_link_encodes_the_requested_title(self):
        self.assertEqual(catalog_search_url('el secreto de Dios'),
                         'https://los-libros-de-la-buena-memoria-edks.onrender.com/?buscar=el+secreto+de+Dios')

    async def test_website_question_uses_current_store_link_without_searching(self):
        llm = Mock(generate=AsyncMock())
        router = SalesRouter(llm, {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        response, images, books = await router.run('Fili Pecina',
            [{'role': 'user', 'content': '¿Tienen catálogo en la página web?'}],
            '¿Tienen catálogo en la página web?', AsyncMock())
        self.assertIn('https://los-libros-de-la-buena-memoria-edks.onrender.com/#ofertas', response)
        self.assertEqual((images, books), ([], []))
        llm.generate.assert_not_awaited()

    async def test_welcome_is_brief_and_gives_response_deadline(self):
        text = welcome_message('Fili Pecina', TITLE)
        self.assertIn('Fili', text)
        self.assertIn(TITLE, text)
        self.assertIn('un plazo máximo de un día', text)
        self.assertNotIn('difíciles de conseguir', text)

    async def test_catalog_mention_with_book_title_still_searches(self):
        llm = Mock(generate=AsyncMock(return_value=f'{{"action":"search","query":"{TITLE}"}}'))
        router = SalesRouter(llm, {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        message = f'¿Tienen el libro {TITLE} en su catálogo?'
        request = await router.interpret([{'role': 'user', 'content': message}], message)
        self.assertEqual(request['action'], 'search')

    async def test_max_parallel_books(self):
        active=set()
        peak=0
        async def lookup(provider,query,**kwargs):
            nonlocal peak
            self.assertNotIn(provider,active)
            active.add(provider)
            peak=max(peak,len(active))
            await asyncio.sleep(.06)
            active.remove(provider)
            return {'results':[book(1,title=query,edition='Primera',delivery_estimate='5 dias')]}
        from functools import partial
        sources={k:partial(lookup,k) for k in ('buscalibre','amazon','gandhi','porrua')}
        router=SalesRouter(Mock(),sources,Mock(),Mock(),AsyncMock(return_value={'ganancia_envio':200}),str,fast_quotes=True)
        replies=await asyncio.gather(*(router.find_quote(dict(query='Libro especial '+word,author='',language='',target='title'))
                                       for word in ('uno','dos','tres','cuatro','cinco','seis')))
        self.assertEqual(peak,3)
        self.assertTrue(all(r['books'] for r in replies))

    async def test_shared_first_verified(self):
        item=book(1,edition='Primera',delivery_estimate='5 dias')
        async def source(*args,**kwargs):
            await asyncio.sleep(.05)
            return dict(results=[item])
        first=AsyncMock(side_effect=source)
        slow=AsyncMock()
        router=SalesRouter(Mock(),{'buscalibre':first,'amazon':slow},Mock(),Mock(return_value=[]),
            AsyncMock(return_value={'ganancia_envio':200}),str,catalog_lookup=lambda req:[],fast_quotes=True)
        router.interpret=AsyncMock(return_value=dict(action='search',query=TITLE,language='',author='',target='title'))
        async def run():
            return await router.run('Test',[],TITLE,AsyncMock())
        replies=await asyncio.gather(run(),run())
        self.assertTrue(all(len(r[2])==1 for r in replies))
        router.catalog_lookup=lambda req:[dict(item,catalog_id='abc')]
        self.assertEqual(len((await run())[2]),1)
        first.assert_awaited_once()
        slow.assert_not_awaited()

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
        self.assertIn('https://los-libros-de-la-buena-memoria-edks.onrender.com/#ofertas', response)
        self.assertIn('?buscar=Historia+de+la+Educaci%C3%B3n+Publica+en+Mexico', response)
        self.assertEqual(images, ['/catalogos/test.png'])
        persist.assert_called_once()

    async def test_model_paraphrase_does_not_replace_requested_title(self):
        router = SalesRouter(Mock(generate=AsyncMock(return_value='{"action":"search","query":"historia educativa mexicana"}')), {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        request = await router.interpret([{'role': 'user', 'content': TITLE}], TITLE)
        self.assertEqual(request['query'], TITLE)
        self.assertEqual(request['method'], 'fallback')

    async def test_messy_childhood_memory_extracts_corrected_title(self):
        message = 'hola esyoy buscando un libro de que leía de niña se llama jarri potter creo hace mucho que no lo encuentro. lo tendrán'
        model = Mock(generate=AsyncMock(return_value='{"action":"search","raw_span":"jarri potter","query":"harry potter","author":"","language":""}'))
        router = SalesRouter(model, {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        request = await router.interpret([{'role':'user','content':message}], message)
        self.assertEqual(request['query'], 'harry potter')
        self.assertEqual(request['method'], 'lm_studio')

    async def test_cortazar_message_routes_as_author_search(self):
        router = SalesRouter(Mock(generate=AsyncMock()), {}, Mock(), Mock(), AsyncMock(), lambda text: 'Cortázar')
        message = 'Hola, busco algo de Cortázar.'
        request = await router.interpret([{'role':'user','content':message}], message)
        self.assertEqual(request['query'], 'Cortázar')
        self.assertEqual(request['target'], 'author')

    async def test_correction_without_literal_support_is_rejected(self):
        message = 'Busco un libro que leía de niña, se llama jarri potter creo.'
        model = Mock(generate=AsyncMock(return_value='{"action":"search","raw_span":"obra inexistente","query":"otro libro","author":"","language":""}'))
        router = SalesRouter(model, {}, Mock(), Mock(), AsyncMock(), lambda text: text)
        request = await router.interpret([{'role':'user','content':message}], message)
        self.assertEqual(request['query'], 'harry potter')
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

    async def test_stops_searching_after_three_verified_options(self):
        first = AsyncMock(return_value={'results': [book(1), book(2)]})
        second = AsyncMock(return_value={'results': [book(3)]})
        unnecessary = AsyncMock(return_value={'results': [book(4)]})
        router = SalesRouter(Mock(generate=AsyncMock(return_value=f'{{"action":"search","query":"{TITLE}"}}')),
            {'buscalibre': first, 'amazon': second, 'mercadolibre': unnecessary},
            Mock(), Mock(return_value=[]), AsyncMock(return_value={'ganancia_envio': 200}), lambda text: text)
        _, _, results = await router.run('Fili', [{'role': 'user', 'content': TITLE}], TITLE, AsyncMock())
        self.assertEqual(len(results), 3)
        unnecessary.assert_not_awaited()
        self.assertEqual(first.await_args.kwargs['max_results'], 5)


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
