import unittest
from unittest.mock import Mock,patch
from tempfile import TemporaryDirectory
from pathlib import Path
from datetime import datetime,timedelta,timezone
from catalog_campaigns import CampaignConfig,register_retail_offer,retail_price,marketplace_cost,MARKETPLACE_BASIS

class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.now=datetime(2026,12,12,18,tzinfo=timezone.utc)
        self.config={'enabled':True,'days':7,'referenceExtra':200}
        self.book={'source':'buscalibre','url':'https://example.test/book','price':699,'supplierListPrice':1000,'supplierOfferPrice':699,'sourcePrice':500}
    def test_new_verified_offer_has_fixed_seven_days_and_own_regular_price(self):
        result=register_retail_offer(self.book,{},self.now,self.config)
        self.assertEqual(result['supplierListPrice'],1000)
        self.assertEqual(result['sourcePrice'],500)
        self.assertEqual(result['retailRegularPrice'],1200)
        self.assertEqual(datetime.fromisoformat(result['retailOfferExpiresAt']),self.now+timedelta(days=7))
        self.assertEqual(retail_price(result,self.now),699)
        self.assertEqual(retail_price(result,self.now+timedelta(days=7)),1200)
    def test_repeat_scans_never_renew_or_reprice_guaranteed_offer(self):
        first=register_retail_offer(self.book,{},self.now,self.config)
        second=register_retail_offer({**self.book,'price':799},first,self.now+timedelta(days=8),{**self.config,'days':14,'referenceExtra':900})
        self.assertEqual(second['retailOfferExpiresAt'],first['retailOfferExpiresAt'])
        self.assertEqual(second['retailRegularPrice'],1200)
        self.assertEqual(retail_price(second,self.now+timedelta(days=8)),1200)
    def test_no_offer_other_sources_and_existing_plain_books_do_not_get_promotions(self):
        for book,previous in [({**self.book,'supplierListPrice':0},{}),({**self.book,'source':'abebooks'},{}),(self.book,self.book)]:
            self.assertNotIn('retailOfferExpiresAt',register_retail_offer(book,previous,self.now,self.config))

    def test_marketplace_store_offer_preserves_payable_price_and_supplier_data(self):
        from promotions import promotional_price
        for source in ('amazon','mercadolibre','valhalla'):
            book={'source':source,'url':f'https://{source}.test/physical-book','title':'Libro físico','price':1149,
                  'sourcePrice':870,'totalCostMXN':900,'priceManuallySet':True}
            first=register_retail_offer(book,{},self.now,self.config)
            extra=first['retailRegularPrice']-book['totalCostMXN']
            self.assertGreaterEqual(extra,300);self.assertLessEqual(extra,340)
            self.assertEqual(first['retailReferenceExtra'],extra)
            self.assertEqual(first['sourcePrice'],870);self.assertEqual(first['totalCostMXN'],900)
            self.assertNotIn('supplierListPrice',first)
            end=self.now+timedelta(days=7)
            self.assertEqual(retail_price(first,end-timedelta(microseconds=1)),1149)
            self.assertEqual(promotional_price(first,end),900+extra)
            self.assertEqual(register_retail_offer(book,{},self.now,self.config),first)
            changed=register_retail_offer({**book,'price':999},first,end,{'days':14,'marketplaceExtraMin':500,'marketplaceExtraMax':600})
            self.assertEqual(changed['retailOfferExpiresAt'],first['retailOfferExpiresAt'])
            self.assertEqual(retail_price(changed,end),900+extra)

    def test_marketplace_range_and_disable_are_configurable(self):
        book={'source':'amazon','url':'https://amazon.test/book','price':899,'sourcePrice':700}
        fixed=register_retail_offer(book,{},self.now,{'marketplaceExtraMin':320,'marketplaceExtraMax':320,'days':3})
        self.assertEqual(fixed['retailRegularPrice'],1020)
        self.assertEqual(datetime.fromisoformat(fixed['retailOfferExpiresAt']),self.now+timedelta(days=3))
        self.assertTrue(register_retail_offer(book,{},self.now,{'enabled':False})['retailOfferDisabled'])
        from pydantic import ValidationError
        for values in ({'marketplaceExtraMin':341,'marketplaceExtraMax':340},{'marketplaceExtraMin':-1}):
            with self.assertRaises(ValidationError):CampaignConfig.model_validate(values)
        self.assertNotIn('retailOfferExpiresAt',register_retail_offer({**book,'price':0},{},self.now,self.config))

    def test_confirmed_example_uses_supplier_cost_without_adding_margin_twice(self):
        for source in ('amazon','mercadolibre','valhalla'):
            book={'source':source,'url':'https://example.test/book','price':700,'sourcePrice':500,'markupMXN':200}
            result=register_retail_offer(book,{},self.now,{'marketplaceExtraMin':300,'marketplaceExtraMax':300})
            self.assertEqual(result['retailRegularPrice'],800)
            self.assertEqual(retail_price(result,self.now),700)
            self.assertEqual(retail_price(result,self.now+timedelta(days=7)),800)
            self.assertEqual(result['markupMXN'],200)

    def test_missing_cost_or_margin_above_regular_does_not_invent_a_discount(self):
        for values in ({'price':699},{'price':999,'sourcePrice':500}):
            book={'source':'amazon','url':'https://example.test/book',**values}
            result=register_retail_offer(book,{},self.now,{'marketplaceExtraMin':300,'marketplaceExtraMax':300})
            self.assertNotIn('retailOfferExpiresAt',result)
            self.assertTrue(result['retailOfferDisabled'])
            self.assertEqual(retail_price(result,self.now+timedelta(days=8)),book['price'])
        self.assertEqual(marketplace_cost({'sourcePrice':500,'shippingCostMXN':50}),550)
        self.assertEqual(marketplace_cost({'priceOriginalValue':500}),500)
        self.assertEqual(marketplace_cost({'sourcePrice':10,'sourceCurrency':'USD'}),0)
        self.assertEqual(marketplace_cost({'sourcePrice':10,'sourceCurrency':'USD','totalCostMXN':200}),200)
        book={'source':'amazon','price':699,'sourcePrice':500.99}
        result=register_retail_offer(book,{},self.now,{'marketplaceExtraMin':300,'marketplaceExtraMax':300})
        self.assertEqual(result['retailRegularPrice'],801)
    def test_disabled_and_custom_terms(self):
        self.assertNotIn('retailOfferExpiresAt',register_retail_offer(self.book,{},self.now,{**self.config,'enabled':False}))
        custom=register_retail_offer(self.book,{},self.now,{'enabled':True,'days':3,'referenceExtra':50})
        self.assertEqual(custom['retailRegularPrice'],1050)
        self.assertEqual(datetime.fromisoformat(custom['retailOfferExpiresAt']),self.now+timedelta(days=3))

    def test_migration_renews_old_offers_from_now_once_and_keeps_supplier_cost(self):
        from catalog_campaigns import migrate_offers
        state={**self.book,'supplierOfferStartedAt':(self.now-timedelta(days=2)).isoformat(),'supplierOfferExpiresAt':(self.now+timedelta(days=3)).isoformat()}
        snapshot=Mock(id='book',update_time=self.now);snapshot.to_dict.side_effect=lambda:dict(state)
        snapshot.reference.update.side_effect=lambda patch,**kwargs:state.update(patch)
        client=Mock();client.collection.return_value.where.return_value.stream.side_effect=lambda **kwargs:iter([snapshot])
        with TemporaryDirectory() as folder,patch('catalog_campaigns.__file__',str(Path(folder)/'campaign.py')),patch('catalog_campaigns.campaign_config',return_value=self.config),patch('public_catalog_index.publish_public_index',return_value=2):
            first=migrate_offers(client,Mock(),apply=True,now=self.now)
            second=migrate_offers(client,Mock(),apply=True,now=self.now+timedelta(days=1))
        self.assertEqual(first['updated'],1);self.assertEqual(second['alreadyMigrated'],1)
        self.assertEqual(state['retailOfferStartedAt'],self.now.isoformat())
        self.assertEqual(state['retailOfferExpiresAt'],(self.now+timedelta(days=7)).isoformat())
        self.assertEqual(state['sourcePrice'],500)
        snapshot.reference.update.assert_called_once()

    def test_correction_uses_supplier_cost_and_does_not_renew_existing_deadline(self):
        from catalog_campaigns import migrate_offers
        original_end=(self.now+timedelta(days=6)).isoformat()
        state={'source':'amazon','url':'https://am.test/book','price':700,'sourcePrice':500,
               'retailRegularPrice':1000,'retailOfferPrice':700,'retailReferenceExtra':300,
               'retailOfferStartedAt':(self.now-timedelta(days=1)).isoformat(),'retailOfferExpiresAt':original_end,'retailOfferDays':7}
        snapshot=Mock(id='book',update_time=self.now);snapshot.to_dict.side_effect=lambda:dict(state)
        snapshot.reference.update.side_effect=lambda patch,**kwargs:state.update(patch)
        client=Mock();client.collection.return_value.where.return_value.stream.side_effect=lambda **kwargs:iter([snapshot])
        with TemporaryDirectory() as folder,patch('catalog_campaigns.__file__',str(Path(folder)/'campaign.py')),patch('catalog_campaigns.campaign_config',return_value=self.config),patch('public_catalog_index.publish_public_index',return_value=2):
            first=migrate_offers(client,Mock(),apply=True,now=self.now,sources=('amazon','mercadolibre'),correct_marketplace_base=True)
            second=migrate_offers(client,Mock(),apply=True,now=self.now+timedelta(days=1),sources=('amazon','mercadolibre'),correct_marketplace_base=True)
        self.assertEqual(first['updated'],1);self.assertEqual(second['alreadyMigrated'],1)
        self.assertEqual(state['price'],700);self.assertEqual(state['retailRegularPrice'],800)
        self.assertEqual(state['retailOfferExpiresAt'],original_end)
        self.assertEqual(state['retailPricingBasis'],MARKETPLACE_BASIS)
        snapshot.reference.update.assert_called_once()

    def test_marketplace_migration_preserves_supplier_fields_and_issued_terms(self):
        from catalog_campaigns import migrate_offers
        state={'source':'mercadolibre','url':'https://ml.test/book','price':499,'sourcePrice':250,
               'supplierListPrice':0,'supplierOfferPrice':0,'supplierOfferExpiresAt':'',
               'priceHistory':[{'source':'mercadolibre','url':'https://ml.test/book','price':499},
                               {'source':'abebooks','url':'https://abe.test/book','price':899}]}
        snapshot=Mock(id='book',update_time=self.now);snapshot.to_dict.side_effect=lambda:dict(state)
        snapshot.reference.update.side_effect=lambda patch,**kwargs:state.update(patch)
        client=Mock();client.collection.return_value.where.return_value.stream.side_effect=lambda **kwargs:iter([snapshot])
        with TemporaryDirectory() as folder,patch('catalog_campaigns.__file__',str(Path(folder)/'campaign.py')),patch('catalog_campaigns.campaign_config',return_value=self.config),patch('public_catalog_index.publish_public_index',return_value=2):
            first=migrate_offers(client,Mock(),apply=True,now=self.now,sources=('amazon','mercadolibre'))
            second=migrate_offers(client,Mock(),apply=True,now=self.now+timedelta(days=1),sources=('amazon','mercadolibre'))
        self.assertEqual(first['updated'],1);self.assertEqual(first['bySource'],{'mercadolibre':1})
        self.assertEqual(second['alreadyMigrated'],1);self.assertEqual(state['price'],499)
        self.assertEqual(state['sourcePrice'],250);self.assertEqual(state['supplierListPrice'],0)
        self.assertEqual(state['supplierOfferExpiresAt'],'')
        self.assertEqual(state['priceHistory'][0]['retailOfferExpiresAt'],state['retailOfferExpiresAt'])
        self.assertNotIn('retailOfferExpiresAt',state['priceHistory'][1])
        snapshot.reference.update.assert_called_once()

if __name__=='__main__':unittest.main()
