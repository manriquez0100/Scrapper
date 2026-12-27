import unittest
from unittest.mock import patch
from datetime import datetime,timezone
from delivery import delivery_estimate,mexico_date
from mercado_pago import quote_books
class DeliveryDateTests(unittest.TestCase):
    def test_business_ranges_weekends_month_end_and_timezone(self):
        self.assertEqual(delivery_estimate('17 to 48 business days','2026-12-10'),'Del 6 de enero de 2027 al 19 de febrero de 2027')
        self.assertEqual(delivery_estimate('1 día hábil','2026-12-11'),'Del 16 de diciembre de 2026 al 17 de diciembre de 2026')
        self.assertEqual(delivery_estimate('1 mes','2027-01-31'),'Del 2 de marzo de 2027 al 3 de marzo de 2027')
        self.assertEqual(mexico_date(datetime(2026,12,11,2,tzinfo=timezone.utc)),'2026-12-10')
    def test_handling_once(self):
        for lead in ('5 a 8 días naturales','5 a 8 días hábiles','Llega gratis entre el 4 y el 7/ene'):
            expected = 'Del 6 de enero de 2027 al 10 de enero de 2027'
            if 'hábiles' in lead:expected='Del 8 de enero de 2027 al 14 de enero de 2027'
            self.assertEqual(delivery_estimate(lead,'2026-12-30'),expected)
            self.assertEqual(delivery_estimate(expected,'2027-01-02'),expected)

    def test_checkout_records_the_quote_base_and_absolute_dates(self):
        with patch('mercado_pago.mexico_date',return_value='2026-12-10'):
            items,total=quote_books(['book'],{'book':{'title':'Libro','price':899,'delivery':'17 to 48 business days'}},89900)
        self.assertEqual(items[0]['deliveryBaseDate'],'2026-12-10')
        self.assertEqual(items[0]['delivery'],'Del 6 de enero de 2027 al 19 de febrero de 2027')
        self.assertEqual(total,89900)
if __name__=='__main__':unittest.main()
