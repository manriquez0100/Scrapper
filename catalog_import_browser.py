"""Visible, session-preserving Chrome reader for operator-initiated book imports."""
import os
import time
from pathlib import Path
from urllib.parse import urlsplit
from selenium import webdriver
from selenium.common.exceptions import WebDriverException, TimeoutException
from mercadolibre import _detectar_captcha_o_login


class ChromeProductReader:
    def __init__(self, parse, validate, factory=None):
        self.parse,self.validate,self.factory=parse,validate,factory
        self.driver=None
        self.handle=None
        self.original=None
        self.attached=False

    def connect(self):
        if self.driver:
            try:
                if self.handle in self.driver.window_handles:
                    self.driver.switch_to.window(self.handle)
                    return self.driver
            except WebDriverException:
                self.driver=None
        if self.factory:
            self.driver=self.factory()
        else:
            address=os.getenv('CATALOG_IMPORT_CHROME_DEBUGGER_ADDRESS') or os.getenv('MELI_CHROME_DEBUGGER_ADDRESS')
            if address:
                parts=urlsplit('http://'+address.removeprefix('http://').rstrip('/'))
                if parts.hostname not in ('localhost','127.0.0.1') or not parts.port or parts.username:
                    raise ValueError('La conexión de Chrome debe apuntar a un puerto local.')
                options=webdriver.ChromeOptions();options.debugger_address=parts.netloc
                self.driver=webdriver.Chrome(options=options)
                self.attached=True
                self.original=self.driver.current_window_handle
                self.driver.switch_to.new_window('tab')
            else:
                profile=Path(__file__).parent/'.browser-profiles'/'catalog-import-chrome'
                profile.mkdir(parents=True,exist_ok=True)
                options=webdriver.ChromeOptions()
                options.add_argument(f'--user-data-dir={profile}')
                options.page_load_strategy='eager'
                self.driver=webdriver.Chrome(options=options)
        self.handle=self.driver.current_window_handle
        self.driver.set_page_load_timeout(35)
        return self.driver

    def read(self,url,margin,cancelled,progress):
        if cancelled.is_set():return None
        progress('opening_browser','Abriendo la publicación en Chrome…')
        driver=self.connect()
        if cancelled.is_set():return None
        try:driver.get(url)
        except TimeoutException:pass
        deadline=time.monotonic()+15*60
        waiting=False
        incomplete_since=None
        previous=None
        while not cancelled.is_set():
            if time.monotonic()>deadline:
                raise ValueError('La lectura quedó pendiente de verificación en Chrome. Resuélvela allí y pulsa Reintentar lectura.')
            current=driver.current_url
            if _detectar_captcha_o_login(driver):
                state=('waiting_verification','Chrome necesita que completes el inicio de sesión o la verificación. La ficha se extraerá automáticamente después.')
                waiting=True
            else:
                try:self.validate(current)
                except ValueError:
                    state=('waiting_verification','Completa la verificación en la ventana de Chrome y vuelve a la publicación. El lector continuará automáticamente.')
                    waiting=True
                else:
                    if waiting:
                        incomplete_since=None
                        waiting=False
                    result=self.parse(driver.page_source,current,margin)
                    if result:
                        progress('reading','Extrayendo título, precio, portada y detalles…')
                        return result
                    incomplete_since=incomplete_since or time.monotonic()
                    if time.monotonic()-incomplete_since>30:
                        raise ValueError('La publicación no mostró título y precio suficientes. Revisa que esté disponible en Chrome y pulsa Reintentar lectura.')
                    state=('reading','Esperando que Chrome termine de cargar los datos del libro…')
            if state!=previous:
                progress(*state);previous=state
            cancelled.wait(1)
        return None

    def close(self):
        if not self.driver:return
        try:
            if self.attached:
                if self.handle in self.driver.window_handles:
                    self.driver.switch_to.window(self.handle);self.driver.close()
                if self.original in self.driver.window_handles:self.driver.switch_to.window(self.original)
            else:self.driver.quit()
        except WebDriverException:pass
        self.driver=None
