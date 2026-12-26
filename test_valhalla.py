import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock,patch
from scrappers import scrapperValhalla as source
from firestore_catalog import prepare_catalog_book_document
from scraper_checkpoint import ScanCheckpoint,pending_book_urls

URL='https://libreriavalhalla.com/product/libro/'

def detail(*,stock=True,currency='MXN',price=500,variants=None,description='Libro en pasta dura. Ejemplar usado.'):
    offer={'priceCurrency':currency,'availability':'https://schema.org/'+('InStock' if stock else 'OutOfStock'),'url':URL}
    if variants is None:offer.update(price=str(price))
    else:offer.update(lowPrice='300',highPrice='600')
    product={'@type':'Product','url':URL,'offers':offer,'category':'Literatura',
             'image':[{'url':'https://libreriavalhalla.com/wp-content/uploads/cover.jpg'}]}
    if variants is None:
        form='<form class="cart"><button name="add-to-cart" value="1">Añadir</button></form>'
        stock_html='<p class="stock '+('in-stock' if stock else 'out-of-stock')+'">Disponible</p>'
    else:
        form='<form class="cart variations_form" data-product_variations="'+json.dumps(variants).replace('"','&quot;')+'"></form>'
        stock_html=''
    return '<script type="application/ld+json">'+json.dumps({'@graph':[product]})+'</script>'+f'''
      <div id="product-1" class="product"><div class="summary"><h1 class="product_title">Libro de prueba</h1>
      <p class="price"><span class="woocommerce-Price-amount">${price}</span></p>{stock_html}{form}</div>
      <div class="woocommerce-product-gallery"><div class="woocommerce-product-gallery__image"><a href="/wp-content/uploads/cover.jpg">Portada</a></div>
      <div class="woocommerce-product-gallery__image"><a href="/wp-content/uploads/back.jpg">Contraportada</a></div></div>
      <div id="tab-description">{description}</div><table class="woocommerce-product-attributes"><tr><th>Autor</th><td>Autora</td></tr></table>
      <section class="related"><img src="/wp-content/uploads/other.jpg"></section></div>'''

def variant(price=350,identifier=2,**changes):
    return {'display_price':price,'variation_id':identifier,'is_in_stock':True,'is_purchasable':True,
            'variation_is_active':True,'variation_is_visible':True,'is_virtual':False,'is_downloadable':False,
            'backorders_allowed':False,'attributes':{'attribute_encuadernacion':'Pasta blanda'},**changes}

class ValhallaTests(unittest.TestCase):
    def test_simple_book_price_shipping_margin_images_and_persistence_schema(self):
        book=source.parse_product(detail(),URL)
        self.assertEqual(book['source_price'],500)
        self.assertEqual(book['shipping_cost_mxn'],80)
        self.assertEqual(book['total_cost_mxn'],580)
        self.assertEqual(book['price'],780)
        self.assertEqual(book['markup_mxn'],200)
        self.assertEqual(book['condition'],'Usado')
        self.assertEqual(book['author'],'Autora')
        self.assertEqual(len(book['image_urls']),2)
        self.assertNotIn('other.jpg',' '.join(book['image_urls']))
        doc=prepare_catalog_book_document(book,'libro')
        self.assertEqual(doc['price'],779)
        self.assertEqual(doc['source'],'valhalla')
        self.assertEqual(doc['totalCostMXN'],580)
        self.assertTrue(doc['priceIncludesShipping'])
        self.assertEqual(doc['delivery'],'Fecha de llegada por confirmar')
        from catalog_campaigns import register_retail_offer,retail_price
        from datetime import datetime,timedelta,timezone
        now=datetime(2026,12,12,20,tzinfo=timezone.utc)
        offer=register_retail_offer(doc,{},now,{'marketplaceExtraMin':300,'marketplaceExtraMax':300})
        self.assertEqual(offer['retailRegularPrice'],880)  # 500 supplier + 80 shipping + 300.
        self.assertEqual(retail_price(offer,now),779)  # Existing margin + marketing rounding.
        self.assertEqual(retail_price(offer,now+timedelta(days=7)),880)

    def test_rejects_stock_currency_price_mismatch_digital_and_unknown_physical_format(self):
        self.assertIsNone(source.parse_product(detail(stock=False),URL))
        self.assertIsNone(source.parse_product(detail(currency='USD'),URL))
        self.assertIsNone(source.parse_product(detail(price=0),URL))
        self.assertIsNone(source.parse_product(detail().replace('"price": "500"','"price": "600"'),URL))
        self.assertIsNone(source.parse_product(detail().replace('Libro de prueba','Libro (Edición Kindle)'),URL))
        self.assertIsNone(source.parse_product(detail(description='Solo una reseña sin formato verificable.'),URL))
        self.assertIsNone(source.parse_product(detail().replace('class="stock in-stock"','class="stock available-on-backorder"'),URL))

    def test_variants_keep_the_selected_physical_edition_and_payable_price(self):
        variants=[variant(350,is_downloadable=True),variant(400,3,is_in_stock=False),variant(550,4,attributes={'attribute_encuadernacion':'Pasta dura'})]
        book=source.parse_product(detail(variants=variants),URL)
        self.assertEqual(book['source_price'],550)
        self.assertEqual(book['price'],830)
        self.assertEqual(book['format'],'Pasta dura')
        self.assertIn('variation_id=4',book['url'])
        self.assertIn('attribute_encuadernacion=Pasta+dura',book['url'])
        for field in ('is_virtual','is_downloadable','backorders_allowed'):
            self.assertIsNone(source.parse_product(detail(variants=[variant(**{field:True})]),URL))
        self.assertIsNone(source.parse_product(detail(variants=[variant(700)]),URL))
        self.assertIsNone(source.parse_product(detail(variants=[variant(attributes={'attribute_formato':'Ebook'})]),URL))

    def test_in_stock_book_without_visible_stock_label_is_imported(self):
        # Diccionario infernal: WooCommerce omits the stock quantity label while
        # exposing an InStock offer, physical binding and enabled purchase button.
        html=detail(price=1200).replace('<p class="stock in-stock">Disponible</p>','')
        book=source.parse_product(html,URL)
        self.assertEqual(book['source_price'],1200)
        self.assertEqual(book['price'],1480)
        self.assertEqual(book['total_cost_mxn'],1280)
        self.assertIsNone(source.parse_product(html.replace('https://schema.org/InStock','https://schema.org/OutOfStock'),URL))
        self.assertIsNone(source.parse_product(html.replace('<button name=', '<button disabled name='),URL))
        self.assertIsNone(source.parse_product(html.replace('<button name=', '<button aria-disabled="true" name='),URL))
        self.assertIsNone(source.parse_product(html.replace('class="product"','class="product outofstock"'),URL))
        self.assertIsNone(source.parse_product(html.replace('class="product"','class="product onbackorder"'),URL))

    def test_shipping_evidence_accepts_unspecified_binding_and_rejects_virtual_flags(self):
        html=detail(description='Una miscelánea de relatos, poemas y ensayos.')
        physical=html.replace('class="product"','class="product product-type-simple shipping-taxable"')
        book=source.parse_product(physical,URL)
        self.assertEqual(book['format'],'Libro físico')
        for flag in ('virtual','downloadable'):
            self.assertIsNone(source.parse_product(physical.replace('shipping-taxable','shipping-taxable '+flag),URL))
            self.assertIsNone(source.parse_product(detail().replace('class="product"','class="product '+flag+'"'),URL))

    def test_search_excludes_other_marketplaces_and_unsafe_links(self):
        data={'total':5,'items':[{'fuente':'web','url':URL},{'fuente':'web','url':URL+'?ref=2'},
             {'fuente':'ml','url':'https://www.mercadolibre.com.mx/book'},
             {'fuente':'web','url':'https://evil.test/product/book/'},
             {'fuente':'web','url':'https://user:pass@libreriavalhalla.com/product/book/'}]}
        self.assertEqual(source.listing_urls(data),[URL])
        self.assertEqual(source.listing_urls({'total':0,'items':[]}),[])
        with self.assertRaises(ValueError):source.listing_urls({'message':'bloqueado'})
        with self.assertRaises(ValueError):source.safe_url('https://libreriavalhalla.com:444/product/book/')

    def test_search_revalidates_detail_and_does_not_claim_unsaved_results(self):
        with patch.object(source,'CatalogClient') as cls,patch.object(source,'acquire_checkpoint_lock',return_value=MagicMock()):
            cls.return_value.get.side_effect=[MagicMock(json=lambda:{'total':1,'items':[{'fuente':'web','url':URL}]}),MagicMock(text=detail())]
            callback=MagicMock(side_effect=RuntimeError('Firestore quota'))
            result=source.search_valhalla_sync('libro',on_result=callback)
            self.assertEqual(result['results'],[])
            self.assertIn('Firestore quota',result['error'])
            self.assertEqual(cls.return_value.get.call_count,2)
            self.assertEqual(cls.return_value.get.call_args_list[0].kwargs['params']['fuente'],'web')
            cls.return_value.close.assert_called_once()

    def test_variant_checkpoint_resumes_without_revisiting_the_product(self):
        with tempfile.TemporaryDirectory() as folder,patch.dict('os.environ',{'SCRAPER_PROGRESS_FILE':str(Path(folder)/'progress.json')}):
            scan=ScanCheckpoint(['libro']);iterator=scan.pending();index,_=next(iterator)
            self.assertEqual(pending_book_urls([URL]),[URL])
            book=source.parse_product(detail(variants=[variant()]),URL)
            scan.record_book(index,book)
            self.assertEqual(pending_book_urls([URL]),[])
            scan.finish(index,saved=1);iterator.close()

    def test_redirects_cannot_leave_the_store(self):
        with patch.object(source.requests,'Session') as session,patch.object(source.time,'sleep'):
            session.return_value.get.return_value=MagicMock(is_redirect=True,headers={'Location':'https://127.0.0.1/private'})
            client=source.CatalogClient()
            with self.assertRaises(ValueError):client.get(URL)
            self.assertEqual(session.return_value.get.call_count,1)

if __name__=='__main__':unittest.main()
