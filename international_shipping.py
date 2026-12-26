from pathlib import Path
from decimal import Decimal
import json
from fastapi import APIRouter
from pydantic import BaseModel, Field
from scraper_checkpoint import atomic_json

FILE = Path(__file__).parent / 'data' / 'international-shipping.json'
router = APIRouter(prefix='/pricing')

class Shipping(BaseModel):
    patricksrarebooks: float | None = Field(..., ge=0, le=100000, allow_inf_nan=False)
    tobeiradeoza: float | None = Field(..., ge=0, le=100000, allow_inf_nan=False)

@router.get('/shipping', response_model=Shipping)
def read_shipping():
    if not FILE.exists():
        return dict(patricksrarebooks=None, tobeiradeoza=None)
    return Shipping.model_validate_json(FILE.read_text(encoding='utf-8')).model_dump()

@router.put('/shipping', response_model=Shipping)
async def save_shipping(config: Shipping):
    atomic_json(FILE, config.model_dump())
    return config

def apply_shipping(book):
    fee = read_shipping()[book['source']]
    if fee is None:
        book['price_includes_shipping'] = False
        book['shipping_notes'] = 'Envío a México pendiente de cotización.'
    else:
        base = Decimal(str(book['total_cost_mxn']))
        cost = base + Decimal(str(fee))
        book.update(shipping_cost_mxn=fee, total_cost_mxn=float(cost),
                    price=float(cost + Decimal(str(book['markup_mxn']))),
                    price_includes_shipping=True, shipping_notes='Envío a México incluido.')
    return book
