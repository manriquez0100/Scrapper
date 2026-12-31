"""Fake-data tests for the actual AREPO API. No Meta or Firebase requests."""
import unittest
from unittest.mock import patch, MagicMock
import json
import arepo_requests as a
import arepo_offers as offers
import arepo_publisher as worker
import test_arepo_requests as fixtures


class Validity(unittest.TestCase):
    setUp=fixtures.Pilot.setUp
    observed=fixtures.Pilot.observed
    published_chat=fixtures.Pilot.published_chat
    deliver_album=fixtures.Pilot.deliver_album
    linked_comment=fixtures.Pilot.linked_comment
    synthetic_comment=fixtures.Pilot.synthetic_comment

    def legacy_description(self,url,description):
        row=self.c.get(url).json()
        key=row['id']
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET result=json_set(result,'$.description',?) WHERE id=?",
                       (description,key))
            db.execute("UPDATE publication_outbox SET payload=json_set(payload,'$.description',?) WHERE book_id=?",
                       (description,row['book_id']))
        return self.c.get(url).json()['result']

    def test_bibliographic_dates_and_shipping_clauses(self):
        b=dict(delivery_from=11,delivery_to=16,delivery_unit='d\u00edas h\u00e1biles')
        for text in [
            'Primera edici\u00f3n, 1964. Libro de 150 p\u00e1ginas.',
            'Historia de la llegada de Col\u00f3n el 12 de octubre de 1492.',
            'Un viaje que dur\u00f3 15 d\u00edas.',
            'La historia ofrece un plazo de 15 d\u00edas para rescatar al protagonista.',
            'Publicaci\u00f3n del 10 al 15 de enero de 1970.',
        ]:
            self.assertEqual(offers.clean_description(text),text)
            self.assertTrue(offers.description_consistent(text,b))
        self.assertTrue(offers.description_consistent('Ejemplar nuevo. Entrega estimada: 11\u201316 d\u00edas h\u00e1biles.',b))
        self.assertFalse(offers.description_consistent('Ejemplar nuevo. Entrega estimada: 10\u201315 d\u00edas h\u00e1biles.',b))
        self.assertFalse(offers.description_consistent('Ejemplar nuevo. Entrega estimada del 8 al 28 de enero de 2027.',b))
        self.assertEqual(offers.clean_description('Ejemplar nuevo. Entrega estimada del 8 al 28 de enero de 2027.'),
                         'Ejemplar nuevo.')
        self.assertEqual(offers.clean_description('Ejemplar nuevo. Entrega en 10 a 15 d\u00edas h\u00e1biles.'),
                         'Ejemplar nuevo.')
        self.assertFalse(offers.description_consistent('Llegada estimada en 10 a 15 d\u00edas h\u00e1biles seg\u00fan zona.',b))

    def test_real_shape_stock_and_delivery_reference(self):
        legacy=('Edici\u00f3n de 2020, 392 p\u00e1ginas. Diez ejemplares disponibles. '
                'Costos de importaci\u00f3n y env\u00edo gratis a M\u00e9xico incluidos; plazo 10 a 15 d\u00edas h\u00e1biles (referencia Ciudad de M\u00e9xico).')
        self.assertEqual(offers.clean_description(legacy),'Edici\u00f3n de 2020, 392 p\u00e1ginas.')
        b=dict(delivery_from=10,delivery_to=15,delivery_unit='d\u00edas h\u00e1biles',stock=10)
        self.assertTrue(offers.description_consistent(legacy,b))
        self.assertFalse(offers.description_consistent(legacy,dict(b,stock=1)))
        self.assertFalse(offers.description_consistent(legacy,dict(b,delivery_from=11,delivery_to=16)))
        self.assertEqual(offers.clean_description('Relato con puntos suspensivos... Entrega: 5 d\u00edas h\u00e1biles.'),
                         'Relato con puntos suspensivos...')
        url,_=self.published_chat([])
        old=self.legacy_description(url,legacy)
        new=dict(old,delivery_from=11,delivery_to=16,delivery_unit='d\u00edas h\u00e1biles',stock=3,price=470)
        response=self.c.post(url+'/revalidate',json=self.observed(new))
        self.assertEqual(response.status_code,200,response.text)
        self.assertEqual(self.c.get(url).json()['result']['description'],'Edici\u00f3n de 2020, 392 p\u00e1ginas.')
        self.assertEqual(self.c.get(url).json()['result']['stock'],3)

    def test_inconsistent_description_requires_publication_before_delivery(self):
        url,ms=self.published_chat([])
        row=self.c.get(url).json()
        old=self.legacy_description(url,'Edici\u00f3n de 1975, 300 p\u00e1ginas. Plazo estimado: 10\u201315 d\u00edas h\u00e1biles.')
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['verification'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        new=dict(old,delivery_from=11,delivery_to=16,delivery_unit='d\u00edas h\u00e1biles',price=470)
        result=self.c.post(url+'/revalidate',json=self.observed(new))
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['state'],'pending_publication')
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        from copy import deepcopy
        published=[]
        with patch.object(worker,'publish',side_effect=lambda payload,bid:published.append(deepcopy(payload))),patch.object(worker,'verify',return_value=True):
            worker.tick('publication')
            payload=published[0]
            self.assertEqual(payload['description'],'Edici\u00f3n de 1975, 300 p\u00e1ginas.')
            self.assertIn('10\u201315',payload['_previous']['description'])
        claim=self.c.post(url+'/delivery-claim')
        self.assertEqual(claim.status_code,200,claim.text)
        plan=self.c.post(url+'/delivery-start',json={'token':claim.json()['token']}).json()
        self.assertIn('11 a 16 d\u00edas h\u00e1biles',plan['text'])
        self.assertIn('$470 MXN',plan['text'])
        self.assertNotIn('10 a 15',plan['text'])

    def test_verified_payload_must_match_real_price_stock_and_time(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        for field,value in [('price',401),('stock',0),('delivery_estimate','2 semanas')]:
            with a.transaction() as db:
                saved=db.execute('SELECT payload FROM publication_outbox WHERE book_id=?',(row['book_id'],)).fetchone()[0]
                db.execute("UPDATE publication_outbox SET payload=json_set(payload,?,?) WHERE book_id=?",
                           ('$.'+field,value,row['book_id']))
            response=self.c.post(url+'/delivery-claim')
            self.assertEqual(response.status_code,409,response.text)
            self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['verification'])
            with a.transaction() as db:
                db.execute('UPDATE publication_outbox SET payload=? WHERE book_id=?',(saved,row['book_id']))
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,200)

    def test_unavailable_never_reserves_and_can_revalidate_same_offer(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        book=row['result']
        data=dict(reason='unavailable',checked=a.time.time(),url=book['url'])
        self.assertEqual(self.c.post(url+'/invalidate-offer',json=data).status_code,200)
        self.assertIsNone(self.c.get(url).json()['found'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        response=self.c.post(url+'/revalidate',json=self.observed(book))
        self.assertEqual(response.status_code,200,response.text)
        with patch.object(worker,'publish') as publish,patch.object(worker,'verify',return_value=True):
            worker.tick('publication')
            publish.assert_not_called()
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,200)

    def test_public_invalidated_offer_cannot_reserve(self):
        import arepo_evidence as e
        url,_,_,_=self.synthetic_comment()
        a.load_profiles.return_value=dict(clients={})
        with a.transaction() as db:
            db.execute("INSERT INTO comment_routes VALUES('123',?,?)",(
                'https://www.facebook.com/permalink.php?story_fbid=112&id=100064161546206&comment_id=123',a.time.time()))
        row=self.c.get(url).json()
        # A mismatched verified price or expiry of verified stock each blocks the real endpoint.
        with a.transaction() as db:
            saved=db.execute('SELECT payload FROM publication_outbox WHERE book_id=?',(row['book_id'],)).fetchone()[0]
            db.execute("UPDATE publication_outbox SET payload=json_set(payload,'$.stock',0) WHERE book_id=?",(row['book_id'],))
        self.assertEqual(self.c.post(url+'/public-reply').status_code,409)
        with a.transaction() as db:
            db.execute('UPDATE publication_outbox SET payload=? WHERE book_id=?',(saved,row['book_id']))
        data=dict(reason='delivery_unconfirmed',checked=a.time.time(),url=row['result']['url'])
        self.assertEqual(self.c.post(url+'/invalidate-offer',json=data).status_code,200)
        self.assertEqual(self.c.post(url+'/public-reply').status_code,409)
        with a.transaction(read=True) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM public_claims').fetchone()[0],0)

    def test_photo_evidence_preserved_and_bibliography_immutable(self):
        url,ms=self.deliver_album(['https://example.org/photo.jpg'],['https://example.org/photo.jpg'])
        old=self.legacy_description(url,'Edici\u00f3n usada. Entrega el 10 de enero de 2027.')
        row=self.c.get(url).json()
        new=dict(old,price=450,delivery_from=11,delivery_to=16,delivery_unit='d\u00edas h\u00e1biles')
        for field,value in [('description','Otra edici\u00f3n.'),('image_urls',['https://example.org/other.jpg']),
                            ('format','Tapa blanda'),('condition','Usado')]:
            changed=dict(new,**{field:value})
            self.assertEqual(self.c.post(url+'/revalidate',json=self.observed(changed)).status_code,409)
        response=self.c.post(url+'/revalidate',json=self.observed(new))
        self.assertEqual(response.status_code,200,response.text)
        with patch.object(worker,'publish'),patch.object(worker,'verify',return_value=True):
            worker.tick('publication')
        self.assertEqual(self.c.get(url).json()['photos'],row['photos'])
        claim=self.c.post(url+'/delivery-claim')
        self.assertEqual(claim.status_code,200,claim.text)
        plan=self.c.post(url+'/delivery-start',json={'token':claim.json()['token']}).json()
        self.assertEqual(plan['step'],'quote')
        ms.append(dict(role='assistant',id='mid.quote',content=plan['text']))
        self.assertEqual(self.c.get(url+'/reply').json()['step'],'done')
        self.assertEqual(self.c.post(url+'/revalidate',json=self.observed(new)).status_code,409)

    def test_price_and_freight_update_requires_matching_observation(self):
        url,_=self.published_chat([])
        old=self.c.get(url).json()['result']
        book=dict(old,cost='230.00',shipping='20.00',price=450)
        value=self.observed(book)
        del value['observation']['cost']
        self.assertEqual(self.c.post(url+'/revalidate',json=value).status_code,422)
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,409)
        value=self.observed(book)
        value['observation']['shipping']='5.00'
        self.assertEqual(self.c.post(url+'/revalidate',json=value).status_code,422)
        self.assertEqual(self.c.post(url+'/revalidate',json=self.observed(book)).status_code,200)

    def test_shared_historical_quote_cannot_change_public_terms(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction() as db:
            db.execute("""INSERT INTO customer_requests(id,origin,conversation,customer,title,state,details,book_id,result,public_url)
                SELECT 'historical',origin,'99',customer,title,'sent',details,book_id,result,public_url FROM customer_requests WHERE id=?""",(row['id'],))
        new=dict(row['result'],price=480)
        response=self.c.post(url+'/revalidate',json=self.observed(new))
        self.assertEqual(response.status_code,409,response.text)
        self.assertIn('otro cliente',response.json()['detail'])
        self.assertEqual(self.c.get(url).json()['result']['price'],row['result']['price'])

    def test_duplicate_stale_result_must_supply_fresh_observation(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        expired=a.time.time()-86400
        with a.transaction() as db:
            db.execute("UPDATE customer_requests SET state='pending_publication',found=? WHERE id=?",(expired,row['id']))
        book=row['result']
        self.assertEqual(self.c.post(url+'/results',json=book).status_code,409)
        self.assertEqual(self.c.get(url).json()['found'],expired)
        self.assertEqual(self.c.post(url+'/results',json=self.observed(book)).status_code,200)
        self.assertGreater(self.c.get(url).json()['found'],expired)

    def test_publisher_reads_hydrated_public_description(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction(read=True) as db:
            book=json.loads(db.execute('SELECT payload FROM publication_outbox WHERE book_id=?',(row['book_id'],)).fetchone()[0])
        book.update(description='Primera edici\u00f3n de 1981.',_previous={'description':'Primera edici\u00f3n de 1981. Entrega estimada el 5 de enero.'})
        driver=MagicMock(current_url=row['public_url'])
        card=MagicMock()
        attrs={'data-delivery':book['delivery_estimate'],'data-stock':str(book['stock']),'data-images':json.dumps(book['image_urls'])}
        card.get_attribute.side_effect=attrs.get
        fields=[]
        for label,k in [('FORMATO','format'),('CONDICI\u00d3N','condition'),('EDICI\u00d3N','edition'),('ISBN','isbn')]:
            node=MagicMock()
            node.find_element.side_effect=lambda by,tag,l=label,v=book[k]:MagicMock(text=l if tag=='dt' else v)
            fields.append(node)
        card.find_elements.return_value=fields
        shown=MagicMock(text=book['_previous']['description'])
        card.find_element.return_value=shown
        def find(by,selector):
            if 'data-ready' in selector:
                return card
            return MagicMock(text={'.detail-copy h1':book['title'],'.detail-copy h2 a':book['author'],
                                   '.purchase-card .book-price strong':'$'+str(book['price'])}[selector])
        driver.find_element.side_effect=find
        with patch('selenium.webdriver.Edge') as edge,patch('selenium.webdriver.support.ui.WebDriverWait') as wait:
            edge.return_value.__enter__.return_value=driver
            wait.return_value.until.side_effect=lambda predicate:predicate(driver)
            self.assertFalse(worker.verify(row['public_url'],book))
            shown.text=book['description']
            self.assertTrue(worker.verify(row['public_url'],book))

    def test_old_but_consistent_quote_is_not_expired_by_age(self):
        url,_=self.published_chat([])
        row=self.c.get(url).json()
        with a.transaction() as db:
            db.execute('UPDATE customer_requests SET found=? WHERE id=?',(a.time.time()-8*86400,row['id']))
        self.assertIn(row['id'],self.c.get(self.path+'/queues/ready').json()['delivery'])
        self.assertEqual(self.c.post(url+'/delivery-claim').status_code,200)
