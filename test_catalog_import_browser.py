import threading
import unittest
from unittest.mock import Mock,patch
from catalog_import_browser import ChromeProductReader
from catalog_import import product_url,preview_product

URL='https://www.mercadolibre.com.mx/libro/p/MLM12345678'
HTML='<script type="application/ld+json">{"@type":"Product","name":"Un libro","offers":{"price":"500","priceCurrency":"MXN"}}</script>'


class BrowserImportTests(unittest.TestCase):
    def reader(self):
        driver=Mock(current_window_handle='owned',current_url=URL,page_source=HTML,window_handles=['owned'])
        factory=Mock(return_value=driver)
        return ChromeProductReader(preview_product,product_url,factory),factory,driver

    def test_verification_resumes_automatically_without_manual_fields(self):
        reader,factory,driver=self.reader()
        event=threading.Event();event.wait=Mock()
        progress=Mock()
        with patch('catalog_import_browser._detectar_captcha_o_login',side_effect=[True,False]):
            result=reader.read(URL,150,event,progress)
        self.assertEqual(result['mode'],'automatic')
        self.assertEqual(result['book']['title'],'Un libro')
        self.assertEqual(result['book']['price'],649)
        self.assertTrue(any(c.args[0]=='waiting_verification' for c in progress.call_args_list))
        event.wait.assert_called_once()

    def test_two_urls_reuse_one_browser_session(self):
        reader,factory,driver=self.reader()
        with patch('catalog_import_browser._detectar_captcha_o_login',return_value=False):
            reader.read(URL,150,threading.Event(),Mock())
            reader.read(URL+'?variation=1',150,threading.Event(),Mock())
        factory.assert_called_once()
        self.assertEqual(driver.get.call_count,2)
        driver.quit.assert_not_called()

    def test_cancelled_request_does_not_open_a_browser(self):
        reader,factory,driver=self.reader();event=threading.Event();event.set()
        self.assertIsNone(reader.read(URL,150,event,Mock()))
        factory.assert_not_called()

    def test_cleanup_never_quits_a_user_owned_browser(self):
        reader,factory,driver=self.reader()
        reader.driver=driver;reader.attached=True;reader.handle='owned';reader.original='user'
        driver.window_handles=['owned','user']
        reader.close()
        driver.close.assert_called_once()
        driver.quit.assert_not_called()


if __name__=='__main__':unittest.main()
