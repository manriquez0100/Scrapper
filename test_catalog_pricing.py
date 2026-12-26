import unittest
from catalog_pricing import marketing_price, pricing_fields, RULE_VERSION

class CatalogPricingTests(unittest.TestCase):
    def test_confirmed_threshold_and_decimal_removal(self):
        for before,after in [(440,439),(434,429),(519,499),(400,399),(429,399),(430,429),(499,499),(999.9,999),(530,529),(1234.56,1229)]:
            self.assertEqual(marketing_price(before),after)
    def test_version_prevents_repeated_discount(self):
        first=pricing_fields({'price':434})
        self.assertEqual(first['price'],429)
        second=pricing_fields(first)
        self.assertEqual(second['price'],429)
        self.assertEqual(first['pricingRuleVersion'],RULE_VERSION)
    def test_costs_are_not_discounted_and_positive_margin_survives(self):
        self.assertEqual(marketing_price(519,510),519)
        self.assertEqual(marketing_price(519,480),499)
        book={'price':519,'totalCostMXN':510,'sourcePrice':400}
        patch=pricing_fields(book)
        self.assertNotIn('sourcePrice',patch);self.assertNotIn('totalCostMXN',patch)
    def test_invalid_prices_and_small_values(self):
        for value in [None,'invalid','NaN',True,0,-10]:self.assertEqual(marketing_price(value),0)
        self.assertEqual(marketing_price(5),5)

if __name__=='__main__':unittest.main()
