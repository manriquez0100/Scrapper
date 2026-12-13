"""Store-owned promotion terms; supplier references and costs stay untouched."""
import asyncio
import hashlib
import math
from datetime import datetime,timedelta,timezone
from pathlib import Path
from fastapi import APIRouter
from pydantic import BaseModel,Field,model_validator
from scraper_checkpoint import atomic_json,read_checkpoint
from catalog_pricing import amount

CONFIG=Path(__file__).with_name('catalog_campaign_config.json')
MARKETPLACE_BASIS='supplier-cost-plus-extra-v1'
STORE_PROMOTION_SOURCES=('amazon','mercadolibre','valhalla')
RETAIL_FIELDS=('retailRegularPrice','retailOfferPrice','retailOfferStartedAt','retailOfferExpiresAt','retailOfferDays','retailReferenceExtra','retailOfferDisabled','retailPricingBasis')

def marketplace_cost(book):
    """Payable supplier cost, including known shipping, never our selling margin."""
    total=amount(book.get('totalCostMXN'))
    if total:return float(total)
    if str(book.get('sourceCurrency') or 'MXN').upper()!='MXN':return 0
    cost=amount(book.get('sourcePrice')) or amount(book.get('priceOriginalValue'))
    return float(cost+amount(book.get('shippingCostMXN'))) if cost else 0

def empty_retail_fields():
    return {key:False if key=='retailOfferDisabled' else '' if key.endswith('At') or key=='retailPricingBasis' else 0 for key in RETAIL_FIELDS}
class CampaignConfig(BaseModel):
    enabled:bool=True
    days:int=Field(default=7,ge=1,le=90)
    referenceExtra:float=Field(default=200,ge=0,le=10000)
    marketplaceExtraMin:int=Field(default=300,ge=1,le=10000)
    marketplaceExtraMax:int=Field(default=340,ge=1,le=10000)

    @model_validator(mode='after')
    def valid_range(self):
        if self.marketplaceExtraMax<self.marketplaceExtraMin:
            raise ValueError('El importe máximo debe ser mayor o igual al mínimo.')
        return self

def campaign_config():
    return CampaignConfig.model_validate(read_checkpoint(CONFIG) or {}).model_dump()

def register_retail_offer(document,previous,now=None,config=None):
    result=dict(document)
    if previous.get('retailOfferExpiresAt') and previous.get('url')==document.get('url') and previous.get('source')==document.get('source'):
        result.update({key:previous[key] for key in RETAIL_FIELDS if key in previous})
        result.update(price=previous['price'],priceText=previous.get('priceText',f"$ {previous['price']:,.0f}"))
        return result
    # A settings change affects new registrations only; migration is explicit.
    if previous:return result
    config=CampaignConfig.model_validate(config or campaign_config()).model_dump()
    sale=float(result.get('price') or 0)
    marketplace=result.get('source') in STORE_PROMOTION_SOURCES
    eligible=marketplace or (result.get('source')=='buscalibre' and result.get('supplierListPrice',0)>0 and result.get('supplierOfferPrice')==sale)
    if not eligible or not math.isfinite(sale) or sale<=0:return result
    if not config['enabled']:
        result['retailOfferDisabled']=True
        return result
    extra=config['referenceExtra']
    if marketplace:
        # A store-owned introductory offer, independent of supplier discounts.
        # The stable per-publication amount is persisted with its fixed deadline.
        identity=f"{result.get('source')}:{result.get('url') or result.get('id') or result.get('title')}"
        seed=int.from_bytes(hashlib.sha256(identity.encode()).digest()[:8],'big')
        extra=config['marketplaceExtraMin']+seed%(config['marketplaceExtraMax']-config['marketplaceExtraMin']+1)
        result['retailPricingBasis']=MARKETPLACE_BASIS
        cost=marketplace_cost(result)
        if not cost:
            result['retailOfferDisabled']=True
            return result
    regular=math.ceil(cost+extra) if marketplace else int(float(result.get('supplierListPrice') or sale)+extra)
    if regular<=sale:
        result['retailOfferDisabled']=True
        return result
    now=now or datetime.now(timezone.utc)
    result.update(retailOfferDisabled=False,retailRegularPrice=regular,retailOfferPrice=sale,retailOfferStartedAt=now.isoformat(),
        retailOfferExpiresAt=(now+timedelta(days=config['days'])).isoformat(),retailOfferDays=config['days'],retailReferenceExtra=extra)
    return result

def retail_price(book,now=None):
    if not book.get('retailOfferExpiresAt'):return float(book.get('price') or book.get('precio') or 0)
    try:
        now=now or datetime.now(timezone.utc)
        start=datetime.fromisoformat(book['retailOfferStartedAt']);end=datetime.fromisoformat(book['retailOfferExpiresAt'])
        regular=float(book['retailRegularPrice']);sale=float(book['retailOfferPrice'])
        if 0<sale<regular and start<=now<end:return sale
        return regular
    except (ValueError,KeyError,TypeError):return float(book.get('price') or 0)

def campaign_router():
    router=APIRouter(prefix='/catalog/campaign',tags=['Promociones del catálogo'])
    @router.get('')
    async def get():return await asyncio.to_thread(campaign_config)
    @router.put('')
    async def save(config:CampaignConfig):
        await asyncio.to_thread(atomic_json,CONFIG,config.model_dump())
        return config.model_dump()
    return router

def migrate_offers(client,cache,*,apply=False,now=None,sources=('buscalibre',),correct_marketplace_base=False):
    """One-time renewal authorized by the owner, never by a customer visit."""
    import json
    from google.cloud.firestore_v1.base_query import FieldFilter
    from google.api_core.exceptions import FailedPrecondition,Aborted
    sources=tuple(dict.fromkeys(sources))
    if not sources or any(source not in ('buscalibre',*STORE_PROMOTION_SOURCES) for source in sources):raise ValueError('Tiendas de promoción no válidas.')
    settings=campaign_config();now=now or datetime.now(timezone.utc)
    audit_dir=Path(__file__).parent/'data'/'retail-offer-migration';audit_dir.mkdir(parents=True,exist_ok=True)
    report={'eligible':0,'updated':0,'alreadyMigrated':0,'conflicts':0,'withoutOffer':0,'bySource':{},'sources':sources,'startedAt':now.isoformat(),**settings}
    audit=(audit_dir/(now.strftime('%Y%m%dT%H%M%S')+'-'+'-'.join(sources)+'.jsonl')).open('a',encoding='utf-8') if apply else None
    try:
        query=FieldFilter('supplierOfferPrice','>',0) if sources==('buscalibre',) else FieldFilter('source','in',list(sources))
        docs=list(client.collection('books').where(filter=query).stream(timeout=60))
        for snap in docs:
            book=snap.to_dict()
            if book.get('source') not in sources:continue
            if book.get('source')=='buscalibre' and (book.get('supplierListPrice',0)<=0 or book.get('supplierOfferPrice')!=book.get('price')):continue
            correction=correct_marketplace_base and book.get('source') in STORE_PROMOTION_SOURCES and book.get('retailPricingBasis')!=MARKETPLACE_BASIS
            if book.get('retailPricingBasis')==MARKETPLACE_BASIS or (book.get('retailOfferExpiresAt') and not correction):
                report['alreadyMigrated']+=1;continue
            report['eligible']+=1
            terms=dict(settings)
            if correction and book.get('retailReferenceExtra'):
                terms.update(marketplaceExtraMin=int(book['retailReferenceExtra']),marketplaceExtraMax=int(book['retailReferenceExtra']))
            raw={key:value for key,value in book.items() if key not in RETAIL_FIELDS}
            patched=register_retail_offer(raw,{},now,terms)
            patch={**(empty_retail_fields() if correction else {}),**{key:patched[key] for key in RETAIL_FIELDS if key in patched}}
            if correction:patch['retailPricingBasis']=MARKETPLACE_BASIS
            if not patch.get('retailOfferExpiresAt'):
                report['withoutOffer']+=1
                if not correction:continue
                patch['retailOfferDisabled']=True
            elif correction and book.get('retailOfferExpiresAt'):
                # Correct the basis without renewing the issued seven days.
                patch.update({key:book[key] for key in ('retailOfferStartedAt','retailOfferExpiresAt','retailOfferDays') if key in book})
            patch['updatedAt']=now
            if book.get('source')=='buscalibre':
                patch.update(supplierOfferStartedAt=patched['retailOfferStartedAt'],supplierOfferExpiresAt=patched['retailOfferExpiresAt'])
            history=book.get('priceHistory') or []
            if history:patch['priceHistory']=[{**row,**{k:v for k,v in patch.items() if k!='updatedAt'}} if row.get('source')==book['source'] and row.get('url')==book.get('url') else row for row in history]
            if apply:
                audit.write(json.dumps({'id':snap.id,'before':book,'patch':patch},ensure_ascii=False,default=str)+'\n');audit.flush()
                try:snap.reference.update(patch,option=client.write_option(last_update_time=snap.update_time),timeout=20)
                except (FailedPrecondition,Aborted):report['conflicts']+=1;continue
                cache.record(snap.id,{**book,**patch});report['updated']+=1
                source=book['source'];report['bySource'][source]=report['bySource'].get(source,0)+1
                if report['updated']%50==0:
                    atomic_json(audit_dir/'progress.json',report)
                    print(json.dumps({'updated':report['updated'],'remainingMaximum':len(docs)-report['updated']}),flush=True)
        if apply:
            from public_catalog_index import publish_public_index
            report['indexWrites']=publish_public_index(client,cache,force=True)
            atomic_json(audit_dir/'report.json',report)
        return report
    finally:
        if audit:audit.close()
