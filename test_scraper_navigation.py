import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mercadolibre_pacing import MercadoLibrePacing, MercadoLibreVerificationRequired
from scrappers import scrapperAmazon as amazon, scrapperMercadoLibre as meli
from mercadolibre import _detectar_captcha_o_login
from catalog_jobs import CatalogJobs


class PacingTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'pacing.json'
        self.clock = 1000.0
        self.sleeps = []
        self.time_patch = patch('mercadolibre_pacing.time.time', side_effect=lambda: self.clock)
        self.sleep_patch = patch('mercadolibre_pacing.time.sleep', side_effect=self.advance)
        self.env_patch = patch.dict(os.environ, {'MELI_MIN_PAGE_INTERVAL_SECONDS': '20',
            'MELI_MIN_SEARCH_INTERVAL_SECONDS': '90', 'MELI_BATCH_REST_SECONDS': '60',
            'MELI_REST_EVERY_PAGES': '8', 'MELI_INTERVAL_JITTER_SECONDS': '0',
            'MELI_VERIFICATION_COOLDOWN_SECONDS': '900', 'MELI_MAX_PAGES_PER_HOUR': '45'})
        for patcher in (self.time_patch, self.sleep_patch, self.env_patch):
            patcher.start()
            self.addCleanup(patcher.stop)

    def advance(self, seconds):
        self.sleeps.append(seconds)
        self.clock += seconds

    def test_page_and_search_intervals_survive_process_restart(self):
        with MercadoLibrePacing(self.path) as pacing:
            pacing.wait(search=True)
            pacing.wait()
        with MercadoLibrePacing(self.path) as restarted:
            restarted.wait(search=True)
        self.assertEqual(self.sleeps, [20, 70])

    def test_every_eight_pages_adds_a_longer_rest(self):
        with MercadoLibrePacing(self.path) as pacing:
            for _ in range(9):
                pacing.wait()
        self.assertEqual(self.sleeps, [20] * 7 + [60])

    def test_hourly_limit_survives_restart(self):
        with patch.dict(os.environ, {'MELI_MAX_PAGES_PER_HOUR': '5'}):
            with MercadoLibrePacing(self.path) as pacing:
                for _ in range(3):
                    pacing.wait()
            with MercadoLibrePacing(self.path) as restarted:
                for _ in range(3):
                    restarted.wait()
            self.assertEqual(self.clock, 4600)
            with MercadoLibrePacing(self.path) as next_window:
                self.assertEqual(next_window.state['pages_this_hour'], 1)

    def test_captcha_cooldown_prevents_navigation_after_restart(self):
        with MercadoLibrePacing(self.path) as pacing:
            pacing.block()
        with self.assertRaises(MercadoLibreVerificationRequired):
            with MercadoLibrePacing(self.path):
                self.fail('must not enter during cooldown')
        self.assertEqual(self.sleeps, [])
        self.clock += 901
        with MercadoLibrePacing(self.path):
            pass

    def test_two_processes_cannot_navigate_concurrently(self):
        with MercadoLibrePacing(self.path):
            with self.assertRaisesRegex(RuntimeError, 'otra consulta'):
                with MercadoLibrePacing(self.path):
                    self.fail('lock not enforced')


class NavigationTests(unittest.TestCase):
    def test_background_captcha_script_is_not_an_active_challenge(self):
        driver = SimpleNamespace(current_url='https://www.amazon.com.mx/s?k=libro',
            page_source='<script src="recaptcha.js"></script>', find_elements=lambda *args: [],
            find_element=lambda *args: SimpleNamespace(text='Libros disponibles'))
        self.assertFalse(amazon._is_blocked(driver))
        driver.current_url = 'https://www.mercadolibre.com.mx/'
        self.assertFalse(_detectar_captcha_o_login(driver))

    def test_visible_verification_is_detected(self):
        driver = SimpleNamespace(current_url='https://www.amazon.com.mx/errors/validateCaptcha',
                                  find_elements=lambda *args: [])
        self.assertTrue(amazon._is_blocked(driver))
        driver.current_url = 'https://www.mercadolibre.com.mx/account-verification'
        self.assertTrue(_detectar_captcha_o_login(driver))

    def test_amazon_api_job_uses_dedicated_profile_by_default(self):
        with patch.dict(os.environ, {'AMAZON_USE_EDGE_PROFILE': 'false'}):
            command = CatalogJobs.command(SimpleNamespace(backend=Path('.')),
                                           {'kind': 'amazon', 'query': 'libro', 'queries': ['libro']})
        self.assertNotIn('--usar-perfil-edge', command)

    def test_amazon_does_not_copy_locked_normal_edge_profile_by_default(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'AMAZON_BROWSER_USER_DATA_DIR': folder}), \
             patch.object(amazon, '_profile_copy', side_effect=AssertionError('must not copy normal profile')), \
             patch.object(amazon.webdriver, 'Edge') as edge:
            driver = MagicMock()
            edge.return_value = driver
            actual, temporary = amazon._setup_edge(None, 'Default', False)
            try:
                self.assertIs(actual, driver)
                self.assertIsNone(temporary)
                self.assertIn(f'--user-data-dir={folder}', edge.call_args.kwargs['options'].arguments)
            finally:
                actual._amazon_profile_lock.close()

    def test_amazon_startup_error_is_returned_and_can_be_checkpointed(self):
        with patch.object(amazon, '_setup_edge', side_effect=RuntimeError('Perfil bloqueado')):
            result = amazon.search_amazon_sync('libro')
        self.assertEqual(result['error'], 'Perfil bloqueado')
        self.assertTrue(result['stop_batch'])

    def test_amazon_requires_bibliographic_evidence_not_just_a_book_title(self):
        toy = SimpleNamespace(find_elements=lambda *args: [SimpleNamespace(text='Juguetes y juegos')])
        book = SimpleNamespace(find_elements=lambda *args: [SimpleNamespace(text='ISBN-13: 978-1234567890')])
        self.assertFalse(amazon._is_book_detail(toy))
        self.assertTrue(amazon._is_book_detail(book))

    def test_amazon_sets_books_department_before_submitting_query(self):
        driver, search_box = MagicMock(), MagicMock()
        with patch.object(amazon, '_is_blocked', return_value=False), \
             patch.object(amazon, '_find_search_box', return_value=search_box), \
             patch.object(amazon, 'Select') as select, patch.object(amazon.time, 'sleep'):
            self.assertTrue(amazon._search_like_a_person(driver, 'El principito'))
        select.return_value.select_by_value.assert_called_once_with('search-alias=stripbooks')
        search_box.submit.assert_called_once()

    def test_amazon_stops_after_challenge_and_keeps_already_read_books(self):
        driver = MagicMock()
        book = {'title': 'Libro', 'url': 'https://www.amazon.com.mx/dp/BOOK1'}
        with patch.object(amazon, '_setup_edge', return_value=(driver, None)), \
             patch.object(amazon, '_search_like_a_person', return_value=True), \
             patch.object(amazon, 'WebDriverWait'), patch.object(amazon, '_is_blocked', return_value=False), \
             patch.object(amazon, '_apply_prime_filter', return_value=False), \
             patch.object(amazon, '_prime_result_urls', return_value=['one', 'two', 'three']), \
             patch.object(amazon, '_read_prime_book', side_effect=[book, amazon.AmazonVerificationRequired('CAPTCHA')]) as read, \
             patch.object(amazon.time, 'sleep'):
            result = amazon.search_amazon_sync('libro')
        self.assertEqual(result['results'], [book])
        self.assertEqual(read.call_count, 2)
        self.assertTrue(result['verification_required'])
        driver.quit.assert_called_once()

    def test_meli_stops_after_challenge_and_keeps_already_read_books(self):
        driver, pacing = MagicMock(), MagicMock()
        book = {'title': 'Libro', 'url': 'https://www.mercadolibre.com.mx/up/BOOK1'}
        with patch.object(meli, '_setup_driver', return_value=driver), \
             patch.object(meli, '_find_search_box'), patch.object(meli, '_enter_search_query'), \
             patch.object(meli, 'WebDriverWait'), patch.object(meli, '_detectar_captcha_o_login', return_value=False), \
             patch.object(meli, '_result_urls', return_value=['one', 'two', 'three']), \
             patch.object(meli, '_read_product_page', side_effect=[book, MercadoLibreVerificationRequired('CAPTCHA')]) as read, \
             patch.object(meli, '_pause'):
            result = meli._search_with_pacing('libro', 15, 200, None, None, None, 'Default', False, 'edge', pacing)
        self.assertEqual(result['results'], [book])
        self.assertEqual(read.call_count, 2)
        self.assertTrue(result['verification_required'])
        pacing.block.assert_called_once()


if __name__ == '__main__':
    unittest.main()
