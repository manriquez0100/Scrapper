import inspect
import json
from decimal import Decimal
import unittest
from product_images import gallery_from_html, image_urls
from mercadolibre import extraer_desde_html
from scrappers.scrapperAbeBooks import parse_listings


class GalleryTests(unittest.TestCase):
    def test_meli_slug_sizes_are_one_photo_and_payment_logos_are_excluded(self):
        zoom='https://http2.mlstatic.com/D_NQ_NP_2X_927070-MLM113946965374_072026-F-antologia-del-psicoanalisis.webp'
        thumb='https://http2.mlstatic.com/D_Q_NP_2X_927070-MLM113946965374_072026-R-antologia-del-psicoanalisis.webp'
        original='https://http2.mlstatic.com/D_NQ_NP_927070-MLM113946965374_072026-O.webp'
        logo='https://http2.mlstatic.com/storage/logos-api-admin/payment.svg'
        html=f'<div class="ui-pdp-gallery"><img data-zoom="{zoom}" src="{thumb}"><img src="{original}"><img src="{logo}"></div>'
        self.assertEqual(gallery_from_html(html,'https://www.mercadolibre.com.mx/libro/up/MLMU4449272723','mercadolibre'),[zoom])

    def test_mercadolibre_keeps_full_gallery_and_ignores_recommendations(self):
        first='https://http2.mlstatic.com/D_NQ_NP_2X_123456-MLM123456789_012026-F.webp'
        thumb='https://http2.mlstatic.com/D_Q_NP_123456-MLM123456789_012026-R.webp'
        second='https://http2.mlstatic.com/D_NQ_NP_2X_654321-MLM123456789_012026-F.webp'
        third='https://http2.mlstatic.com/D_NQ_NP_2X_654322-MLM123456789_012026-F.webp'
        product={'@type':'Product','name':'Libro usado','image':[first,{'contentUrl':second},third],'offers':{'price':'100','priceCurrency':'MXN'}}
        html=f'''<script type="application/ld+json">{json.dumps(product)}</script>
        <div class="ui-pdp-gallery"><figure class="ui-pdp-gallery__figure"><img src="{thumb}" data-zoom="{first}"></figure>
        <div class="ui-pdp-gallery__thumbnail"><img data-src="{second}" src="data:image/gif;base64,x"></div></div>
        <aside class="recommendations"><img src="https://example.test/otro-libro.jpg"></aside>'''
        result=extraer_desde_html(html,'https://articulo.mercadolibre.com.mx/MLM-123-libro')
        self.assertEqual(result['image_urls'],[first,second,third])
        self.assertEqual(result['url_imagen'],first)

    def test_abebooks_uses_enlarged_images_and_excludes_seller_icons(self):
        root='https://pictures.abebooks.com/inventory/12345678901'
        first=root+'._SL1600_.jpg'
        second=root+'_2._SL1600_.jpg'
        html=f'''<section data-test-id="listing-images"><figure data-test-id="listing-image">
        <div data-test-id="listing-image-thumbnail-image-0"><img src="{root}._SL300_.jpg"></div>
        <div data-test-id="listing-image-thumbnail-image-1"><img data-src="{root}_2._SL300_.jpg"></div></figure></section>
        <div id="ldp-lightbox-dialog"><div data-test-id="lightbox-image-0"><img src="{first}"></div>
        <div data-test-id="lightbox-image-1"><img src="{second}"></div></div>
        <img src="https://example.test/logo.png"><aside><img src="https://example.test/recommended.jpg"></aside>'''
        self.assertEqual(gallery_from_html(html,'https://www.abebooks.com/servlet/BookDetailsPL?bi=12345678901','abebooks'),[first,second])

    def test_abebooks_listing_passes_gallery_with_the_offer(self):
        html='''<h1 data-test-id="listing-title">Libro de prueba</h1><span data-test-id="listing-price">US$ 10.00</span>
        <div data-test-id="shipping-rates-popover">Ships from Spain to Mexico 15 days</div>
        <span data-test-id="buybox-item-shipping-price">US$ 5.00</span>
        <figure data-test-id="listing-image"><img src="https://pictures.abebooks.com/inventory/123.jpg"><img src="https://pictures.abebooks.com/inventory/123_2.jpg"></figure>'''
        fx={'rate':Decimal('20'),'date':'2026-11-27','source':'test'}
        result=parse_listings(html,fx,detail_url='https://www.abebooks.com/servlet/BookDetailsPL?bi=123')
        self.assertEqual(len(result),1)
        self.assertEqual(len(result[0]['image_urls']),2)
        self.assertEqual(result[0]['image_url'],result[0]['image_urls'][0])

    def test_urls_are_deduplicated_and_non_image_schemes_rejected(self):
        self.assertEqual(image_urls(['','data:image/png;x','javascript:alert(1)','/foto.jpg','https://example.test/foto.jpg'], 'https://example.test/libro'),['https://example.test/foto.jpg'])

    def test_all_search_defaults_are_fifteen(self):
        from buscalibre_tool import search_buscalibre, search_buscalibre_sync
        from scrappers.scrapperMercadoLibre import search_mercadolibre, search_mercadolibre_sync
        from scrappers.scrapperAmazon import search_amazon_sync
        from scrappers.scrapperAbeBooks import search_abebooks_sync
        from scrappers.scrapperTobeiraDeOza import search_tobeiradeoza_sync
        from scrappers.scrapperGandhi import search_gandhi_sync
        from scrappers.scrapperLibreroEnAndanzas import search_libreroenandanzas_sync
        from scrappers.scrapperValhalla import search_valhalla_sync
        for function in (search_buscalibre,search_buscalibre_sync,search_mercadolibre,search_mercadolibre_sync,search_amazon_sync,search_abebooks_sync,search_tobeiradeoza_sync,search_gandhi_sync,search_libreroenandanzas_sync,search_valhalla_sync):
            with self.subTest(function=function.__name__):
                self.assertEqual(inspect.signature(function).parameters['max_results'].default,15)


if __name__=='__main__': unittest.main()
