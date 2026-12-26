"""Regression tests for Spanish book-request routing."""

import asyncio
import unittest
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import main


class NoBookQueryLLM:
    """Forces the deterministic fallback path used when the model misses a query."""

    async def generate(self, messages, **kwargs):
        return "NO_BOOK_QUERY"


class BookQueryRoutingTests(unittest.TestCase):
    def test_manual_ready_indicator_persists_and_rejects_stale_sent_mark(self):
        async def run_test():
            with tempfile.TemporaryDirectory() as folder, patch.object(main, 'CONVERSATIONS_FILE', Path(folder) / 'conversations.json'):
                await main.add_message_to_conversation('test', 'user', 'Busco un libro', client_name='Fili')
                await main.add_message_to_conversation('test', 'assistant', 'Respuesta lista')
                self.assertTrue((await main.list_conversations())[0].pending_response)
                conversation = await main.get_conversation('test')
                timestamp = conversation.messages[-1]['timestamp']
                with self.assertRaises(main.HTTPException) as error:
                    await main.mark_manual_sent('test', main.ManualSentInput(timestamp='anterior'))
                self.assertEqual(error.exception.status_code, 409)
                await main.mark_manual_sent('test', main.ManualSentInput(timestamp=timestamp))
                self.assertFalse((await main.list_conversations())[0].pending_response)
        asyncio.run(run_test())

    def test_manual_requests_use_the_same_sales_router_as_meta(self):
        async def run_test():
            messages = [{'role': 'user', 'content': 'Fili dice: Historia de la educación pública en México'}]
            data = {'conversations': [{'id': 'manual-test', 'client_name': 'Fili', 'messages': messages}]}
            books = [{'title': 'Libro verificado'}] * 3
            with patch('main.load_conversations', new=AsyncMock(return_value=data)), patch('main.generate_meta_draft', new=AsyncMock(return_value=('Tres opciones', [], books))) as route:
                response, _, name, results = await main.route_sales_message(messages[0]['content'], 'manual-test')
            self.assertEqual(len(results), 3)
            self.assertEqual(name, 'Fili')
            self.assertEqual(response, 'Tres opciones')
            self.assertEqual(route.await_args.args[2], 'Historia de la educación pública en México')
        asyncio.run(run_test())

    def test_amazon_shipping_is_read_as_part_of_total_cost(self):
        from scrappers.scrapperAmazon import shipping_cost
        self.assertEqual(shipping_cost('Entrega por $242.57 desde Alemania entre el 9 - 10 de junio'), 242.57)
        self.assertEqual(shipping_cost('Envío de $1,200.50'), 1200.50)
        self.assertEqual(shipping_cost('Entrega GRATIS mañana'), 0)

    def test_extracts_title_and_author_after_estoy_buscando(self):
        query = main.extract_query_fallback(
            "Estoy buscando el hombre en busca de sentido, de viktor frank. lo tendrás?"
        )
        self.assertEqual(query, "el hombre en busca de sentido, de viktor frank")

    def test_removes_sender_prefix_and_extracts_search_request(self):
        query = main.extract_query_fallback(
            "Jesus dice: estoy buscando el evangelio de judas."
        )
        self.assertEqual(query, "el evangelio de judas")

    def test_routes_availability_and_bare_title_requests(self):
        self.assertEqual(main.extract_query_fallback('Quiero el de el secreto de Dios'),
                         'el secreto de Dios')
        self.assertEqual(
            main.extract_query_fallback("Tiene historia del violín?"),
            "historia del violín",
        )
        self.assertEqual(main.extract_query_fallback("El evangelio de Judas"), "El evangelio de Judas")

    def test_purchase_response_explains_payment_and_delivery_steps(self):
        behavior = main.load_behavior_config()
        response = main.purchase_selected_result_response(
            {
                "title": "Segunda Fundación",
                "author": "Isaac Asimov",
                "price": "$ 289",
                "delivery_estimate": "Envío Rápido",
            },
            behavior["purchase_and_shipping_response"],
        )
        self.assertIn("nombre completo, teléfono, domicilio, código postal", response)
        self.assertIn("transferencia, PayPal o depósito en OXXO o banco", response)
        self.assertIn("envíenos su comprobante", response)

    def test_missed_llm_extraction_still_searches_buscalibre(self):
        async def run_test():
            agent = main.Agent(NoBookQueryLLM(), behavior=main.load_behavior_config())
            result = {
                "results": [{
                    "title": "El evangelio de Judas",
                    "author": "Rodolfo Gil",
                    "price": "$ 399",
                    "availability": True,
                }]
            }
            with patch("main.search_buscalibre", new=AsyncMock(return_value=result)) as buscalibre, \
                 patch("main.search_mercadolibre", new=AsyncMock(return_value={"results": []})), \
                 patch("main.persist_catalog_books", return_value=1), \
                 patch.object(main.Agent, "generate_response", new=AsyncMock(return_value="Encontré esta opción:")), \
                 patch("main.generate_catalog_images", return_value=[]):
                response, _, _, results = await agent.handle_message(
                    "Jesus dice: estoy buscando el evangelio de judas."
                )

            buscalibre.assert_awaited_once()
            self.assertEqual(
                buscalibre.await_args.args[0],
                "el evangelio de judas",
            )
            self.assertEqual(
                buscalibre.await_args.kwargs["max_results"], 15,
            )
            self.assertEqual(response, "Encontré esta opción:")
            self.assertEqual(results[0]["title"], "El evangelio de Judas")
            self.assertEqual(results[0]["author"], "Rodolfo Gil")

        asyncio.run(run_test())

    def test_meta_language_followup_keeps_title_author_and_language(self):
        async def run_test():
            messages = [
                {"role": "user", "content": "Tienen el libro En el corazón del mar? De Nathaniel Philbrick?"},
                {"role": "assistant", "content": "¿En inglés o español?"},
                {"role": "user", "content": "Español"},
            ]
            with patch.object(main.sales_router.llm, "generate", new=AsyncMock(side_effect=RuntimeError('Modelo no disponible'))):
                request = await main.sales_router.interpret(messages, "Español")
            query = request['query']
            self.assertIn("corazón del mar", query)
            self.assertIn("Nathaniel Philbrick", query)
            self.assertEqual(request['language'], "Español")
        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
