"""Seller-entered physical books. No scraper or browser session is required."""
import asyncio
import logging
from decimal import Decimal
from typing import Literal
from urllib.parse import urljoin

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter, ValidationError, field_validator

from catalog_formats import digital_reason
from catalog_pricing import RULE_VERSION
from product_images import image_urls
from sales_router import meta_store_url


class ManualBook(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    title: str = Field(min_length=2, max_length=500)
    author: str = Field(default='', max_length=250)
    editorial: str = Field(default='', max_length=250)
    edition: str = Field(default='', max_length=150)
    year: str = Field(default='', pattern=r'^(?:[0-9]{4})?$')
    isbn: str = Field(default='', max_length=30)
    description: str = Field(default='', max_length=15000)
    format: Literal['Libro físico', 'Tapa blanda', 'Tapa dura', 'Rústica', 'Pasta española']
    condition: Literal['Nuevo', 'Usado', 'Como nuevo']
    stock: int = Field(ge=1, le=100000)
    seller_name: str = Field(default='', max_length=200)
    url: str = ''
    image_urls: list[str] = Field(default_factory=list, max_length=20)
    actual_photo: bool = False
    cost: Decimal = Field(ge=0, le=1000000, decimal_places=2)
    shipping: Decimal = Field(default=Decimal('0'), ge=0, le=100000, decimal_places=2)
    price: int = Field(gt=0, le=1000000)
    delivery_from: int = Field(ge=1, le=365)
    delivery_to: int = Field(ge=1, le=365)
    delivery_unit: Literal['días hábiles','días naturales','semanas','meses']
    confirmed: bool

    @field_validator('url', 'image_urls')
    @classmethod
    def check_links(cls, value):
        for link in value if isinstance(value, list) else [value]:
            if not link and isinstance(value, str):
                continue
            try:
                parsed = TypeAdapter(HttpUrl).validate_python(link)
            except ValidationError:
                raise ValueError('Usa enlaces HTTPS válidos.')
            if parsed.scheme != 'https' or parsed.username or parsed.password:
                raise ValueError('Usa enlaces HTTPS sin credenciales.')
        return value

    def catalog_payload(self):
        if not self.confirmed:
            raise HTTPException(422, 'Confirma que el libro es físico, está disponible y el precio incluye el envío.')
        total = self.cost + self.shipping
        if self.price <= total:
            raise HTTPException(422, 'El precio final debe superar el costo del libro y el envío.')
        if self.delivery_to < self.delivery_from:
            raise HTTPException(422, 'El plazo máximo debe ser igual o mayor al mínimo.')
        period = str(self.delivery_from)
        if self.delivery_to != self.delivery_from:
            period += f' a {self.delivery_to}'
        photos = image_urls(self.image_urls)
        if self.image_urls and (not photos or photos[0] != self.image_urls[0]):
            raise HTTPException(422, 'Revisa el primer enlace de la portada.')
        if self.actual_photo and not photos:
            raise HTTPException(422, 'Agrega la fotografía del ejemplar antes de marcarla como verificada.')
        book = self.model_dump(exclude={'cost','shipping','delivery_from','delivery_to','delivery_unit','confirmed'})
        if digital_reason(book):
            raise HTTPException(422, 'Solo puedes agregar libros físicos.')
        book.update(source='manual', currency='MXN', availability=True, price_includes_shipping=True,
                    source_currency='MXN', source_price=float(self.cost), price_original=f'$ {self.cost:,.2f}',
                    shipping_cost_mxn=float(self.shipping), total_cost_mxn=float(total),
                    markup_mxn=float(self.price-total), price_manually_set=True,
                    pricingRuleVersion=RULE_VERSION, priceBeforeMarketing=self.price,
                    delivery_estimate=f'{period} {self.delivery_unit}',
                    shipping_notes='Envío a domicilio incluido en el precio publicado.',
                    image_url=photos[0] if photos else '', image_urls=photos)
        return book


def manual_catalog_router(persist, *, queue_index=False):
    from firestore_catalog import ManualBookConflict, catalog_document_id, get_catalog_cache
    router = APIRouter(prefix='/catalog/import', tags=['Importar libros'])

    @router.get('/manual/publication')
    def publication():
        return get_catalog_cache().publication_status()

    @router.post('/manual', status_code=201)
    async def create(body: ManualBook):
        book = body.catalog_payload()
        identifier = catalog_document_id(book)
        store_link = urljoin(meta_store_url(), f'/libro/{identifier}/')
        book['url'] = book['url'] or store_link
        try:
            options = {'queue_index': True} if queue_index else {}
            saved = await asyncio.to_thread(persist, [book], book['title'], **options)
        except ManualBookConflict as error:
            raise HTTPException(409, str(error)) from error
        except Exception as error:
            logging.getLogger(__name__).exception('Error al registrar la ficha manual %s', identifier)
            from google.api_core.exceptions import ResourceExhausted, TooManyRequests
            if isinstance(error, (ResourceExhausted, TooManyRequests)):
                raise HTTPException(429, 'Firebase alcanzó su cuota. Conserva esta ficha y vuelve a intentar más tarde.') from error
            raise HTTPException(503, 'No pudimos confirmar el guardado en Firebase. Conserva esta ficha y vuelve a intentar sin cambiar los datos.') from error
        if not saved:
            raise HTTPException(422, 'La ficha no se guardó. Revisa el título y el formato físico.')
        status = await asyncio.to_thread(publication)
        return {'id':identifier, 'title':body.title, 'price':body.price, 'store_url':store_link,
                'index_pending':status['pending'], 'index_version':status['requested']}

    return router
