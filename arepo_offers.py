"""Seller-confirmed exact offers and durable delivery reservations."""
import json
import math
import re
import statistics
import time
import uuid

from fastapi import HTTPException
from pydantic import BaseModel, Field
from manual_catalog import ManualBook


def migrate(db):
    db.execute("""CREATE TABLE IF NOT EXISTS replacements(
        original TEXT PRIMARY KEY, alternative TEXT UNIQUE)""")


class Observation(BaseModel):
    variant: str = Field(min_length=1, max_length=300)
    checked: float
    url: str
    condition: str
    isbn: str
    format: str
    image_urls: list[str]
    stock: int
    price: int
    delivery_from: int
    delivery_to: int
    delivery_unit: str


def is_amazon(url,seller):
    return bool(re.search(r'amazon|amzn\.|a\.co/',url+' '+seller,re.I))


class Offer(ManualBook):
    observation: Observation | None = Field(default=None,exclude=True)

    def validated(self):
        from product_images import image_urls
        book = self.model_copy(update={'observation':None})
        photos = image_urls(book.image_urls)
        if photos != list(dict.fromkeys(book.image_urls)):
            raise HTTPException(422, 'Revisa las fotos de la variante exacta')
        evidence = self.observation
        if not evidence and is_amazon(self.url,self.seller_name):
            raise HTTPException(422, 'Falta la variante y condición exacta de Amazon')
        if evidence:
            if not evidence.variant.strip() or not 0 <= time.time()-evidence.checked <= 900:
                raise HTTPException(422, 'Comprueba la variante en el proveedor de nuevo')
            if any(getattr(book,k)!=v for k,v in evidence.model_dump(exclude={'variant','checked'}).items()):
                raise HTTPException(422, 'La oferta no coincide con el ejemplar comprobado')
        return book.model_copy(update={'image_urls': photos})


def has_offer_timestamp(found, now=None):
    # La antiguedad por si sola no invalida una oferta ya publicada.
    # El operador verifica vigencia real y mantiene todas las guardas de entrega.
    return bool(found and 0 < found <= (time.time() if now is None else now))


def available(db,row):
    if not has_offer_timestamp(row['found']):
        raise HTTPException(409,'Falta una verificacion de oferta valida antes de enviar')
    book=json.loads(row['result'])
    if is_amazon(book.get('url',''),book.get('seller_name','')) and not json.loads(row['details']).get('variant'):
        raise HTTPException(409,'Comprueba la condición de la variante exacta')
    if not db.execute("SELECT 1 FROM publication_outbox WHERE book_id=? AND state='verified'",
                      (row['book_id'],)).fetchone():
        raise HTTPException(409,'Ficha pendiente de verificación')


def weekly(db):
    now=time.time()
    rows=db.execute("""SELECT * FROM customer_requests WHERE state='sent'
        AND responded BETWEEN ? AND ? AND (proof IS NOT NULL OR EXISTS
        (SELECT 1 FROM delivery_links WHERE request=id))""",(now-7*86400,now)).fetchall()
    phases={}
    for left,right in [('received','started'),('started','found'),('found','published'),
                       ('published','responded'),('received','responded')]:
        times=sorted(r[right]-r[left] for r in rows if r[left] and r[right] and r[right]>=r[left])
        if times:
            phases[left+'_'+right]=dict(n=len(times),median=statistics.median(times),
                                         p95=times[math.ceil(.95*len(times))-1])
    counts=db.execute('''SELECT count(*) AS requests,
        count(*) FILTER (WHERE error!='' OR EXISTS(SELECT 1 FROM reconciliation WHERE request=id)) AS errors,
        count(*) FILTER (WHERE state='superseded') AS rejected
        FROM customer_requests WHERE received BETWEEN ? AND ?''',(now-7*86400,now)).fetchone()
    return dict(delivered=len(rows),per_calendar_hour=len(rows)/168,seconds=phases,**dict(counts))
