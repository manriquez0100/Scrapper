const summaries=new Map(),readsInProgress=new Map();
const nonnegative=value=>Number.isSafeInteger(value)&&value>=0;
export async function storefrontStats(db,mode,project,clock=Date.now()){
  const p=mode==='test'?'test_':'',key=project+':'+p;
  const old=summaries.get(key);if(old&&old.until>clock)return old.value;
  if(readsInProgress.has(key))return readsInProgress.get(key);
  const reading=(async()=>{
    const read = fn => Promise.resolve().then(fn);
    const [settings,sales,catalog,shipped]=await Promise.allSettled([
      read(()=>db.get(p+'storefront_metrics/public')),
      read(()=>db.get(p+'sales_ledger_stats/all')),
      read(()=>db.get(p?'test_search_catalog_index/manifest':'catalog_public_index/manifest')),
      read(()=>db.shippedBookUnits?.(p+'sales_ledger')),
    ]);
    const config=settings.status==='fulfilled'?settings.value:null;
    const ledger=sales.status==='fulfilled'?sales.value:null;
    const index=catalog.status==='fulfilled'?catalog.value:null;
    const found=config&&ledger&&nonnegative(config.historicalTitlesFound)&&nonnegative(ledger.count)?config.historicalTitlesFound+ledger.count:null;
    // Owner-requested projection; no fixed catalog total in the application.
    const reviewed=index&&nonnegative(index.total)?index.total*103:null;
    const sellers=index&&nonnegative(index.sellerCount)?index.sellerCount:null;
    const available=index&&nonnegative(index.availableTitleCount)?index.availableTitleCount:null;
    const base=config?.historicalBooksShipped;
    const shipmentUnits=shipped.status==='fulfilled'?shipped.value:null;
    const sent=nonnegative(shipmentUnits)
      ? shipmentUnits+(nonnegative(base)?base:0)
      : null;
    const value={titlesFound:nonnegative(found)?found:null,booksReviewed:nonnegative(reviewed)?reviewed:null,
      sellersConsulted:sellers,availableTitles:available,booksShipped:nonnegative(sent)?sent:null};
    if(summaries.size>=16&&!summaries.has(key))summaries.delete(summaries.keys().next().value);
    summaries.set(key,{value,until:clock+15*60_000});return value;
  })().finally(()=>readsInProgress.delete(key));readsInProgress.set(key,reading);return reading;
}
