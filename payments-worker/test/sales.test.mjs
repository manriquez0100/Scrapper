import test from 'node:test';
import assert from 'node:assert/strict';
import { Sales, validateSale } from '../src/sales.js';
import { makeWorker } from '../src/index.js';

const id='11111111-1111-4111-8111-111111111111';
const form={customerName:'María del Carmen Pérez',bookTitle:'El héroe de las mil caras',cost:'700.25',salePrice:'1149.00',expenses:'50.15',soldOn:'2026-12-04',estimatedArrival:'2026-12-20',status:'preparando'};
class Memory {
  constructor(){this.rows=new Map();this.revision=0;this.conflict=false;}
  async get(path){return this.rows.get(path)||null;}
  write(path,body,condition){return {path,body,condition};}
  async call(path,{writes}){
    assert.equal(path,':commit');
    if(this.conflict){this.conflict=false;throw Object.assign(new Error('retry'),{status:409});}
    for(const w of writes){const current=this.rows.get(w.path);if(w.condition?.exists===false&&current||w.condition?.updateTime&&w.condition.updateTime!==current?._updateTime)throw Object.assign(new Error('conflict'),{status:409});}
    for(const w of writes)this.rows.set(w.path,{...w.body,_name:'projects/fixture/databases/(default)/documents/'+w.path,_updateTime:String(++this.revision)});
  }
  async query(collection,filter,orderBy,limit,cursor){
    let rows=[...this.rows].filter(([path])=>path.startsWith(collection+'/')).map(([path,row])=>({...row,id:path.split('/').at(-1)}));
    if(filter)rows=rows.filter(row=>row.searchKeys.includes(filter.fieldFilter.value.stringValue));
    if(orderBy)rows.sort((a,b)=>new Date(b.createdAt)-new Date(a.createdAt)||b.id.localeCompare(a.id));
    if(cursor){const index=rows.findIndex(row=>row._name===cursor.values[1].referenceValue);rows=rows.slice(index+1);}
    return rows.slice(0,limit);
  }
}
test('sales validate cent amounts, exact dates and the three delivery states',()=>{
  assert.equal(validateSale(form).profitCents,39860);
  assert.equal(validateSale({...form,cost:'0',expenses:'0'}).profitCents,114900);
  for(const value of ['NaN','-1','1.234',true])assert.throws(()=>validateSale({...form,cost:value}));
  assert.throws(()=>validateSale({...form,status:'en_envio',estimatedArrival:''}));
  assert.throws(()=>validateSale({...form,estimatedArrival:'2026-02-30'}));
  assert.throws(()=>validateSale({...form,status:'cancelado'}));
  for(const quantity of [0,-1,1.5,101,'five',null])assert.throws(()=>validateSale({...form,quantity}));
});
test('multiple copies use unit prices, maintain aggregate profit and publish only the quantity',async()=>{
  const db=new Memory(),sales=new Sales(db);
  await sales.save(id,{...form,quantity:5});
  const saved=await db.get('sales_ledger/'+id);
  assert.equal(saved.quantity,5);
  assert.equal(saved.unitCostCents,70025);
  assert.equal(saved.costCents,350125);
  assert.equal(saved.saleCents,574500);
  assert.equal(saved.expensesCents,25075);
  assert.equal(saved.profitCents,199300);
  let summary=await db.get('sales_ledger_stats/all');
  assert.equal(summary.count,1);assert.equal(summary.units,5);assert.equal(summary.profitCents,199300);
  const publicResult=await sales.search(form.bookTitle);
  assert.equal(publicResult.orders[0].quantity,5);
  for(const key of ['costCents','saleCents','unitCostCents','unitSaleCents','profitCents'])assert.ok(!JSON.stringify(publicResult).includes(key));
  await sales.save(id,{...form,quantity:3,version:saved._updateTime});
  summary=await db.get('sales_ledger_stats/all');
  assert.equal(summary.count,1);assert.equal(summary.units,3);assert.equal(summary.profitCents,119580);
});
test('atomic sale edits keep profit totals accurate and reject stale updates',async()=>{
  const db=new Memory(),sales=new Sales(db);db.conflict=true;
  await sales.save(id,form);
  let stats=await db.get('sales_ledger_stats/all');assert.equal(stats.count,1);assert.equal(stats.profitCents,39860);
  const old=await db.get('sales_ledger/'+id);
  await sales.save(id,{...form,cost:'800.25',status:'en_envio',version:old._updateTime});
  stats=await db.get('sales_ledger_stats/all');assert.equal(stats.count,1);assert.equal(stats.profitCents,29860);
  await assert.rejects(sales.save(id,{...form,version:old._updateTime}),e=>e.status===409);
  const current=await db.get('sales_ledger/'+id);
  await sales.save(id,{...form,status:'entregado',version:current._updateTime});
  assert.ok((await db.get('sales_ledger/'+id)).deliveredAt);
});
test('public tracking shows the recorded name but no financial or contact fields',async()=>{
  const db=new Memory(),sales=new Sales(db);await sales.save(id,form);
  const response=await sales.search('Maria del Carmen Perez');assert.equal(response.orders.length,1);
  assert.equal(response.orders[0].customerName,form.customerName);assert.equal(response.orders[0].customerLabel,'M. D. C. P.');assert.equal(response.orders[0].status,'preparando');
  assert.equal((await sales.search('heroe de las')).orders.length,1);
  assert.equal((await sales.search(response.orders[0].folio)).orders.length,1);
  assert.equal((await sales.search('no existe')).orders.length,0);
  await assert.rejects(sales.search('ab'));
  const raw=JSON.stringify(response);
  for(const value of ['costCents','saleCents','expensesCents','profitCents','searchKeys','phone','email','street','700.25'])assert.ok(!raw.includes(value));
});
test('sandbox sales stay separate; list pagination is bounded and the summary spans all pages',async()=>{
  const db=new Memory(),sales=new Sales(db,'test');
  for(let n=0;n<52;n++)await sales.save(n.toString(16).padStart(8,'0')+'-1111-4111-8111-111111111111',form);
  const first=await sales.list();assert.equal(first.sales.length,50);assert.equal(first.summary.count,52);assert.ok(first.nextCursor);
  const next=await sales.list(first.nextCursor);assert.equal(next.sales.length,2);assert.equal(next.nextCursor,'');
  assert.equal(new Set([...first.sales,...next.sales].map(s=>s.id)).size,52);
  assert.equal(await db.get('sales_ledger_stats/all'),null);
});
test('payment imports reject unpaid/test purchases and use one deterministic record per paid item',async()=>{
  const db=new Memory(),sales=new Sales(db),orderId='22222222-2222-4222-8222-222222222222',itemId='book';
  const digest=[...new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(orderId+':'+itemId)))].map(n=>n.toString(16).padStart(2,'0')).join('');
  const saleId=`${digest.slice(0,8)}-${digest.slice(8,12)}-${digest.slice(12,16)}-${digest.slice(16,20)}-${digest.slice(20,32)}`;
  const body={...form,paymentOrderId:orderId,paymentItemId:itemId,salePrice:'1'};
  db.rows.set('mp_orders/'+orderId,{mode:'live',paymentStatus:'pending',customer:{name:'Cliente del pago'},items:[{id:itemId,title:'Libro pagado',unitCents:114900,quantity:2,imageUrl:'https://images.example.test/paid.jpg'}]});
  await assert.rejects(sales.save(saleId,body),e=>e.status===409);
  db.rows.get('mp_orders/'+orderId).paymentStatus='approved';
  await sales.save(saleId,body);const stored=await db.get('sales_ledger/'+saleId);assert.equal(stored.quantity,2);assert.equal(stored.saleCents,229800);assert.equal(stored.costCents,140050);assert.equal(stored.bookTitle,'Libro pagado');assert.equal(stored.imageUrl,'https://images.example.test/paid.jpg');
  await assert.rejects(sales.save(saleId,body),e=>e.status===409);assert.equal((await db.get('sales_ledger_stats/all')).count,1);
});
test('HTTP sales administration requires its private secret; public search discloses only tracking',async()=>{
  const db=new Memory();await new Sales(db).save(id,form);
  const env={MP_MODE:'live',ADMIN_TOKEN:'a'.repeat(64),ALLOWED_ORIGINS:'https://shop.test'};
  const worker=makeWorker({serviceFactory:()=>({db})});
  assert.equal((await worker.fetch(new Request('https://worker.test/admin/sales'),env)).status,401);
  const admin=await worker.fetch(new Request('https://worker.test/admin/sales',{headers:{Authorization:'Bearer '+env.ADMIN_TOKEN}}),env);assert.equal(admin.status,200);assert.equal((await admin.json()).summary.count,1);
  const publicResponse=await worker.fetch(new Request('https://worker.test/tracking/search',{method:'POST',headers:{'Content-Type':'application/json',Origin:'https://shop.test'},body:JSON.stringify({query:'heroe'})}),env);
  assert.equal(publicResponse.status,200);assert.equal(publicResponse.headers.get('Access-Control-Allow-Origin'),'https://shop.test');assert.equal((await publicResponse.json()).orders[0].status,'preparando');
});

test('tracking carries manual covers, preserves them when editing and rejects unsafe URLs',async()=>{
  const db=new Memory(),sales=new Sales(db);const imageUrl='https://images.example.test/manual.jpg';
  await sales.save(id,{...form,imageUrl});
  assert.equal((await sales.search(form.bookTitle)).orders[0].imageUrl,imageUrl);
  const old=await db.get('sales_ledger/'+id);
  await sales.save(id,{...form,version:old._updateTime,status:'en_envio'});
  assert.equal((await db.get('sales_ledger/'+id)).imageUrl,imageUrl);
  for(const unsafe of ['javascript:alert(1)','data:image/png;base64,abc','https://user:secret@example.test/a.jpg'])assert.throws(()=>validateSale({...form,imageUrl:unsafe}));
});
test('catalog covers work for new and legacy tracking entries without catalog scans or public writes',async()=>{
  const db=new Memory(),sales=new Sales(db),title='Libro portada catálogo QA';
  const digest=[...new Uint8Array(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(title)))].map(n=>n.toString(16).padStart(2,'0')).join('');
  db.rows.set('books/'+digest.slice(0,24),{title,imageUrl:'https://images.example.test/catalog.jpg'});
  await sales.save(id,{...form,bookTitle:title});
  assert.equal((await db.get('sales_ledger/'+id)).imageUrl,'https://images.example.test/catalog.jpg');
  delete db.rows.get('sales_public/'+id).imageUrl;
  const revision=db.revision;
  assert.equal((await sales.search(title)).orders[0].imageUrl,'https://images.example.test/catalog.jpg');
  assert.equal(db.revision,revision,'public cover lookup must not write or change ledger totals');
  const missing=await sales.search('no existe');assert.equal(missing.orders.length,0);
});

test('purchase stores are validated, editable and private; legacy edits retain the selected store',async()=>{
  const db=new Memory(),sales=new Sales(db);
  for(const store of ['buscalibre','amazon','mercadolibre','abebooks','gandhi','tobeiradeoza','libreroenandanzas','valhalla'])assert.equal(validateSale({...form,store}).store,store);
  for(const store of ['','unknown',null,123])assert.throws(()=>validateSale({...form,store}));
  assert.equal(validateSale(form).store,'','legacy records have no fabricated purchase store');
  await sales.save(id,{...form,store:'buscalibre'});
  let old=await db.get('sales_ledger/'+id);assert.equal(old.store,'buscalibre');
  await sales.save(id,{...form,store:'gandhi',version:old._updateTime});
  old=await db.get('sales_ledger/'+id);assert.equal(old.store,'gandhi');
  await sales.save(id,{...form,version:old._updateTime});
  assert.equal((await db.get('sales_ledger/'+id)).store,'gandhi');
  assert.equal((await sales.list()).sales[0].store,'gandhi');
  assert.ok(!('store' in (await sales.search(form.bookTitle)).orders[0]));
  assert.ok(!('store' in await db.get('sales_public/'+id)));
  assert.equal((await db.get('sales_ledger_stats/all')).profitCents,39860);
});

test('existing tracking entries resolve the full name without writes or private data disclosure',async()=>{
  const db=new Memory(),sales=new Sales(db);await sales.save(id,form);
  delete db.rows.get('sales_public/'+id).customerName;
  Object.assign(db.rows.get('sales_ledger/'+id),{phone:'SECRET PHONE',email:'SECRET EMAIL',address:'SECRET ADDRESS'});
  const revision=db.revision;
  const response=await sales.search(form.bookTitle);
  assert.equal(response.orders[0].customerName,form.customerName);
  assert.equal(db.revision,revision);
  for(const secret of ['SECRET PHONE','SECRET EMAIL','SECRET ADDRESS','profitCents','costCents'])assert.ok(!JSON.stringify(response).includes(secret));
});

test('shipment monitor reads one current sale privately and updates public progress without financial or address disclosure',async()=>{
  const db=new Memory(),sales=new Sales(db);await sales.save(id,{...form,store:'mercadolibre'});
  Object.assign(db.rows.get('sales_ledger/'+id),{shippingAddress:'PRIVATE DELIVERY ADDRESS',supplierReference:'PRIVATE PURCHASE REFERENCE'});
  const env={MP_MODE:'live',ADMIN_TOKEN:'a'.repeat(64),ALLOWED_ORIGINS:'https://shop.test'};
  const worker=makeWorker({serviceFactory:()=>({db})}),url='https://worker.test/admin/sales/'+id;
  assert.equal((await worker.fetch(new Request(url),env)).status,401);
  const headers={Authorization:'Bearer '+env.ADMIN_TOKEN,'Content-Type':'application/json'};
  const response=await worker.fetch(new Request(url,{headers}),env);assert.equal(response.status,200);
  const current=await response.json();assert.equal(current.version,(await db.get('sales_ledger/'+id))._updateTime);
  assert.equal(current.shippingAddress,'PRIVATE DELIVERY ADDRESS');
  const updated=await worker.fetch(new Request(url,{method:'PUT',headers,body:JSON.stringify({...form,store:'mercadolibre',version:current.version,status:'en_envio',estimatedArrival:'2026-12-17'})}),env);
  assert.equal(updated.status,200);
  const result=await sales.search(form.bookTitle);assert.equal(result.orders[0].estimatedArrival,'2026-12-17');assert.equal(result.orders[0].status,'en_envio');
  for(const value of ['costCents','saleCents','profitCents','shippingAddress','supplierReference','PRIVATE','700.25','1149.00'])assert.ok(!JSON.stringify(result).includes(value));
  assert.equal((await db.get('sales_ledger_stats/all')).profitCents,39860);
});
