import unittest
from datetime import datetime, timezone

from catalog_price_editor import price_patch
from catalog_campaigns import retail_price
from promotions import promotional_price, END

NOW=datetime(2026,12,16,tzinfo=timezone.utc)

class PriceEditorTests(unittest.TestCase):
    def test_active_retail_offer_keeps_discount_and_expiration(self):
        book={'price':499,'retailOfferPrice':499,'retailRegularPrice':899,
              'retailOfferStartedAt':'2026-12-15T00:00:00+00:00','retailOfferExpiresAt':'2026-12-20T00:00:00+00:00'}
        patch=price_patch(book,599,NOW)
        self.assertEqual(patch['retailOfferPrice'],599)
        self.assertGreater(patch['retailRegularPrice'],599)
        self.assertAlmostEqual(599/patch['retailRegularPrice'],499/899,places=4)
        self.assertEqual(retail_price({**book,**patch},NOW),599)
        self.assertNotIn('retailOfferExpiresAt',patch)

    def test_seasonal_offer_remains_chargeable(self):
        book={'price':699,'promotionId':'christmas-2026','promotionPrice':499,
              'promotionRegularPrice':699,'promotionExpiresAt':END}
        patch=price_patch(book,599,NOW)
        self.assertEqual(patch['promotionPrice'],599)
        self.assertGreater(patch['promotionRegularPrice'],599)
        self.assertEqual(float(promotional_price({**book,**patch},NOW)),599)
        with self.assertRaisesRegex(ValueError,'terminado en 99'):
            price_patch(book,600,NOW)

    def test_plain_price_updates_without_creating_discount(self):
        self.assertEqual(price_patch({'price':499},549,NOW)['price'],549)

if __name__=='__main__':unittest.main()
