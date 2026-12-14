"""Search Patrick's public product sitemap and verify stock on individual pages."""
import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from decimal import Decimal
from urllib.parse import urljoin

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import requests
from bs4 import BeautifulSoup
from catalog_formats import digital_reason
from catalog_pricing import RULE_VERSION
from international_shipping import apply_shipping
from scrappers.patricks_listing import available_products
from default_queries import DEFAULT_QUERIES
from scraper_checkpoint import ScanCheckpoint, pending_book_urls, skip_book_url
from scrappers.scrapperAbeBooks import exchange_rate
from scrappers.scrapperTobeiraDeOza import normalize

HOME = 'https://www.patricksrarebooks.com'

def next_catalog_page(soup, number):
    expected = f'{HOME}/books?page={number + 1}'
    for link in soup.select('a[data-hook="product-list-pagination-link-seo-link"][href]'):
        if urljoin(f'{HOME}/books', link['href']) == expected:
            return expected
    return None

def product(html, url, fx):
    soup = BeautifulSoup(html, 'html.parser')
    for related in soup.select('[data-hook="product-item-root"]'):
        related.decompose()
    if soup.find(string=re.compile(r'^\s*(sold(?: out)?|sale pending|out of stock)\s*$', re.I)):
        return None
    for node in soup.select('script[type="application/ld+json"]'):
        data = json.loads(node.get_text())
        if not isinstance(data, dict) or data.get('@type') != 'Product':
            continue
        offer = data.get('offers', {})
        if offer.get('availability','').split('/')[-1] != 'InStock' or offer.get('priceCurrency') != 'USD':
            return None
        title = data['name']
        if digital_reason(dict(title=title,url=url)) or re.match(r'autographed signed letter\b', title, re.I):
            return None
        usd = Decimal(str(offer['price']))
        if not usd.is_finite() or usd <= 0:
            return None
        cost = (usd * Decimal(str(fx['rate']))).quantize(Decimal('.01'))
        images = [i['contentUrl'] for i in data.get('image',[]) if isinstance(i,dict) and i.get('contentUrl')]
        return apply_shipping(dict(source='patricksrarebooks',url=url,title=title,description=data.get('description',''),
            price=float(cost+400),total_cost_mxn=float(cost),markup_mxn=400,currency='MXN',source_currency='USD',
            source_price=float(usd),exchange_rate=float(fx['rate']),exchange_rate_date=fx['date'],exchange_rate_source=fx['source'],
            pricingRuleVersion=RULE_VERSION,availability=True,stock=1,image_urls=images,image_url=next(iter(images),''),
            seller_name="Patrick's Rare Books",origin_country='Estados Unidos',delivery_estimate='Llegada por confirmar'))
    raise ValueError('La ficha no contiene información verificable del producto.')

def search_sync(query, max_results=15, on_result=None, fx=None, **kwargs):
    books = []
    try:
        tokens = set(re.findall(r'\w+',normalize(query)))
        if not tokens:
            return {'results': []}
        with requests.Session() as client:
            maximum = max(1, min(15, max_results))
            matches = []
            page = HOME + '/books'
            number = 1
            while page and len(matches) < maximum:
                listing = client.get(page, timeout=30)
                listing.raise_for_status()
                soup = BeautifulSoup(listing.content, 'html.parser')
                cards = soup.select('[data-hook="product-item-root"]')
                if not cards:
                    raise ValueError('Patrick’s no mostró el catálogo esperado.')
                available = set(available_products(soup))
                for card in cards:
                    name = card.select_one('[data-hook="product-item-name"]')
                    link = card.select_one('[data-hook="product-item-container"]')
                    if name and link and link.get('href') in available:
                        words = set(re.findall(r'\w+', normalize(name.get_text(' ', strip=True))))
                        if tokens <= words and link['href'] not in matches:
                            matches.append(link['href'])
                page = next_catalog_page(soup, number)
                number += 1
                if any(tokens == set(re.findall(r'\w+', normalize(n.get_text(' ', strip=True))))
                       for n in soup.select('[data-hook="product-item-name"]')) and matches:
                    break
            for url in pending_book_urls(matches[:maximum]):
                response = client.get(url,timeout=30)
                response.raise_for_status()
                fx = fx or exchange_rate()
                book = product(response.text,url,fx)
                if book is None:
                    skip_book_url(url,'Vendido o sin disponibilidad física verificable.')
                    continue
                if on_result:
                    on_result(book)
                books.append(book)
        return {'results':books}
    except Exception as exc:
        return {'results':books,'error':str(exc)}

async def search_patricks(query, **kwargs):
    return await asyncio.to_thread(search_sync,query,**kwargs)

def main():
    from firestore_catalog import persist_catalog_books
    parser = argparse.ArgumentParser()
    parser.add_argument('queries', nargs='*')
    parser.add_argument('--limit',type=int,default=20)
    parser.add_argument('--max-results',type=int,default=15)
    parser.add_argument('--dry-run',action='store_true')
    args = parser.parse_args()
    progress = ScanCheckpoint((args.queries or DEFAULT_QUERIES)[:args.limit])
    for index, query in progress.pending():
        saved = 0
        def save(book):
            nonlocal saved
            if not args.dry_run:
                count = persist_catalog_books([book],query)
                progress.record_book(index,book,count)
                saved += count
            print(book['title'],book['price'],flush=True)
        result = search_sync(query,args.max_results,save)
        progress.finish(index,error=result.get('error'),saved=saved)
        if result.get('error'):
            raise SystemExit(result['error'])

if __name__ == '__main__':
    main()
