import unittest

from mercadolibre_shipping import product_shipping, shipping_allowance
from scrappers.scrapperMercadoLibre import _delivery_from_page, _sale_price


class MercadoLibreShippingTests(unittest.TestCase):
    def test_paid_delivery_ignores_free_shipping_on_related_books(self):
        html = '''<div class="poly-component__shipping">Envío gratis</div>
          <ul><li class="xprod-lib-shipping-promises__promise">
          Llega el sábado 26 de diciembre <button>Más detalles y formas de entrega</button></li></ul>'''
        delivery, free = product_shipping(html)
        self.assertIn('Llega el sábado', delivery)
        self.assertFalse(free)
        self.assertEqual(shipping_allowance(free), 100)
        self.assertEqual(_sale_price(300 + shipping_allowance(free), 200), 600)

    def test_free_home_delivery_has_no_surcharge(self):
        html = '<div class="ui-pdp-shipping__container">Envío gratis. Llega mañana a tu domicilio.</div>'
        delivery, free = product_shipping(html)
        self.assertIn('Envío gratis', delivery)
        self.assertTrue(free)
        self.assertEqual(shipping_allowance(free), 0)

    def test_pickup_promise_never_counts_as_free_home_delivery(self):
        html = '<li class="xprod-lib-shipping-promises__promise">Retira gratis en un punto de entrega</li>'
        self.assertEqual(product_shipping(html), ('', False))
        self.assertEqual(_delivery_from_page(html, 'Envío gratis en otro producto'),
                         ('Fecha de entrega por confirmar', False))

    def test_first_order_shipping_does_not_remove_allowance(self):
        html = '<div class="ui-pdp-shipping">Llega gratis mañana por ser tu primera compra</div>'
        self.assertFalse(product_shipping(html)[1])


if __name__ == '__main__':
    unittest.main()
