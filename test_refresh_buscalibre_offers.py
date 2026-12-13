import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from refresh_buscalibre_offers import price_patch, manual_price, read_supplier, save_book, SupplierBlocked


class ExistingOffersTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 11, 18, tzinfo=timezone.utc)
        self.book = {'id':'existing','source':'buscalibre','url':'https://www.buscalibre.com.mx/libro-ejemplo/123/p/456',
                     'price':999,'priceOriginalValue':700,'imageUrl':'keep-cover','description':'Keep full description',
                     'promotionId':'christmas-2026','promotionPrice':899,'priceHistory':[
                         {'source':'amazon','url':'other','price':1119},
                         {'source':'buscalibre','url':'https://www.buscalibre.com.mx/libro-ejemplo/123/p/456','price':999}]}

    def test_updates_only_price_metadata_and_retains_history_separation(self):
        prices={'source_price':500,'supplier_list_price':1000}
        patch=price_patch(self.book,prices,150,self.now)
        self.assertEqual(patch['price'],649)
        self.assertEqual(patch['priceOriginalValue'],500)
        self.assertEqual(patch['supplierListPrice'],1000)
        self.assertEqual(patch['supplierOfferPrice'],649)
        self.assertNotIn('promotionPrice',patch)
        self.assertNotIn('description',patch)
        self.assertNotIn('imageUrl',patch)
        self.assertEqual(patch['priceHistory'][0],self.book['priceHistory'][0])
        self.assertEqual(patch['priceHistory'][1]['price'],649)
        saved={**self.book,**patch}
        self.assertEqual(price_patch(saved,prices,150,self.now),{})

    def test_no_offer_clears_old_offer_and_prices_regular_cost(self):
        book={**self.book,'supplierListPrice':1500,'supplierOfferPrice':999,'supplierOfferExpiresAt':'old'}
        patch=price_patch(book,{'source_price':1000,'supplier_list_price':0},150,self.now)
        self.assertEqual(patch['price'],1149)
        self.assertEqual(patch['supplierListPrice'],0)
        self.assertEqual(patch['supplierOfferExpiresAt'],'')

    def test_owner_price_and_later_manual_edits_are_preserved(self):
        book={**self.book,'id':'2c21554e42442109c02f93df','price':1499}
        patch=price_patch(book,{'source_price':1000,'supplier_list_price':1600},150,self.now)
        self.assertEqual(patch['price'],1499)
        self.assertTrue(manual_price(book))
        for flag in ['priceManuallySet','priceLocked']:
            self.assertEqual(price_patch({**self.book,flag:True},{'source_price':500},150,self.now)['price'],999)
        book={**self.book,'price':799,'priceBeforeMarketing':1000,'pricingRuleVersion':'ending-nine-00-29-v1'}
        self.assertTrue(manual_price(book))

    def test_cannot_introduce_losses_or_modify_other_sources(self):
        with self.assertRaises(ValueError):
            price_patch({**self.book,'priceLocked':True},{'source_price':1200},150,self.now)
        with self.assertRaises(ValueError):
            price_patch({**self.book,'source':'amazon'},{'source_price':500},150,self.now)

    def test_supplier_read_handles_a_real_offer_and_captcha(self):
        url=self.book['url']
        response=SimpleNamespace(status_code=200,url=url,raise_for_status=lambda:None,text='''
          <div class="opcionPrecio selected"><strong class="diferenciador">Libro Nuevo</strong>
          <span class="pvp">$1,000</span><span class="ped">$500</span></div>''')
        self.assertEqual(read_supplier(url,SimpleNamespace(get=lambda *a,**kw:response)),{'source_price':500,'supplier_list_price':1000})
        response.url=url.replace('libro-ejemplo','libro-nombre-actualizado')
        self.assertEqual(read_supplier(url,SimpleNamespace(get=lambda *a,**kw:response))['source_price'],500)
        response.url=url.replace('/p/456','/p/789')
        with self.assertRaises(ValueError):read_supplier(url,SimpleNamespace(get=lambda *a,**kw:response))
        response.url=url
        response.text='JavaScript is disabled. Verify that you are not a robot.'
        with self.assertRaises(SupplierBlocked):read_supplier(url,SimpleNamespace(get=lambda *a,**kw:response))

    def test_resumed_committed_document_repairs_local_index_without_another_write(self):
        prices={'source_price':500,'supplier_list_price':1000}
        saved={**self.book,**price_patch(self.book,prices,150,self.now)}
        client,cache=Mock(),Mock()
        result,written=save_book(client,cache,'existing',saved,'unused-version',prices,150)
        self.assertFalse(written)
        self.assertEqual(result,saved)
        cache.record.assert_called_once_with('existing',saved)
        client.collection.return_value.document.return_value.update.assert_not_called()

    def test_concurrent_switch_to_another_store_is_never_overwritten(self):
        from google.api_core.exceptions import FailedPrecondition
        client,cache=Mock(),Mock()
        ref=client.collection.return_value.document.return_value
        ref.update.side_effect=FailedPrecondition('changed')
        ref.get.return_value=SimpleNamespace(to_dict=lambda:{**self.book,'source':'amazon'})
        prices={'source_price':500,'supplier_list_price':1000,'verified_url':self.book['url']}
        with self.assertRaisesRegex(ValueError,'cambi'):
            save_book(client,cache,'existing',self.book,'2026-12-11T18:00:00Z',prices,150)
        self.assertEqual(ref.update.call_count,1)
        cache.record.assert_not_called()

    def test_digital_supplier_edition_is_excluded(self):
        url=self.book['url']
        response=SimpleNamespace(status_code=200,url=url,raise_for_status=lambda:None,text='''
          <div class="opcionPrecio selected"><strong class="diferenciador">eBook</strong>
          <span class="ped">$100</span></div>''')
        with self.assertRaisesRegex(ValueError,'digital'):
            read_supplier(url,SimpleNamespace(get=lambda *a,**kw:response))


if __name__=='__main__':unittest.main()
