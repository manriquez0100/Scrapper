import unittest
from datetime import datetime, timedelta, timezone
from buscalibre_prices import extract_prices, offer_fields, register_offer
from firestore_catalog import prepare_catalog_book_document


class BuscaLibrePricesTests(unittest.TestCase):
    def test_discount_uses_payable_cost_and_real_reference(self):
        html = '''<div id="detallePrecio"><div class="opcionPrecio selected">
          <span class="pvp">$ 1,000.00</span><span class="ped">$ 500.00</span>
          <span>-50%</span></div><strong class="precio">$ 500.00</strong></div>'''
        prices = extract_prices(html)
        self.assertEqual(prices, {'source_price': 500, 'supplier_list_price': 1000})
        doc = prepare_catalog_book_document({**prices, 'source': 'buscalibre',
            'title': 'Ejemplo', 'price': 700, 'price_original': '$500'}, 'ejemplo')
        self.assertEqual(doc['price'], 699)
        self.assertEqual(doc['priceOriginalValue'], 500)  # Protect the cost floor.
        self.assertEqual(doc['supplierListPrice'], 1000)
        self.assertEqual(doc['supplierOfferPrice'], 699)

    def test_no_offer_means_regular_cost_plus_markup_and_no_offer_fields(self):
        html = '''<div id="detallePrecio"><div class="opcionPrecio selected">
            <strong class="precio">$ 1,000.00</strong></div></div>
            <div class="recommendations"><del>$2,000</del><span>50%</span></div>'''
        prices = extract_prices(html)
        self.assertEqual(prices, {'source_price': 1000, 'supplier_list_price': 0})
        from catalog_pricing import marketing_price
        sale = marketing_price(prices['source_price'] + 200, prices['source_price'])
        self.assertEqual(sale, 1199)
        self.assertFalse(offer_fields(prices, sale)['supplierOfferPrice'])
        # A percentage badge alone must not fabricate a crossed reference.
        self.assertEqual(extract_prices(html.replace('$ 1,000.00', '$ 500.00'))['supplier_list_price'], 0)

    def test_equal_prices_and_json_regular_price_are_not_discounts(self):
        self.assertEqual(extract_prices('''<div class="opcionPrecio selected">
          <span class="pvp">$500</span><span class="ped">$500</span></div>''')['supplier_list_price'], 0)
        self.assertEqual(extract_prices('''<script type="application/ld+json">
          {"@type":["Product","Book"],"offers":[{"price":"641.00","priceCurrency":"MXN"}]}
          </script>'''), {'source_price': 641, 'supplier_list_price': 0})

    def test_fixed_seven_days_survives_repeat_scans_and_expiry(self):
        now = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
        raw = dict(source='buscalibre', url='https://example.test/book', sourcePrice=500,
                   **offer_fields({'source_price': 500, 'supplier_list_price': 1000}, 699))
        registered = register_offer(raw, {}, now)
        self.assertEqual(datetime.fromisoformat(registered['supplierOfferExpiresAt']), now+timedelta(days=7))
        for offset in (1, 6):
            self.assertEqual(register_offer(raw, registered, now+timedelta(days=offset)), registered)
        changed = register_offer({**raw, 'sourcePrice': 480}, registered, now+timedelta(days=1))
        self.assertNotEqual(changed['supplierOfferExpiresAt'], registered['supplierOfferExpiresAt'])


if __name__ == '__main__':
    unittest.main()
