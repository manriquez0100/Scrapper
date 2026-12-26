import unittest
from datetime import date
from delivery_normalization import normalize_delivery

class DeliveryNormalizationTests(unittest.TestCase):
    def test_provider_range_rolls_with_lookup_day(self):
        raw='Llega gratis entre el 4 y el 6/ene'
        self.assertEqual(normalize_delivery(raw,date(2026,12,16)),'19 a 21 días')
        self.assertEqual(normalize_delivery(raw,date(2026,12,17)),'18 a 20 días')
        self.assertEqual(normalize_delivery(raw,date(2027,1,7)),'Fecha de llegada por confirmar')

    def test_cross_year_and_unknown(self):
        self.assertEqual(normalize_delivery('Del 30 de diciembre al 4 de enero',date(2026,12,16)),'14 a 19 días')
        self.assertEqual(normalize_delivery('No disponible',date(2026,12,16)),'Fecha de llegada por confirmar')
        self.assertEqual(normalize_delivery('17 to 48 business days',date(2026,12,16)),'17 to 48 business days')

if __name__=='__main__':unittest.main()
