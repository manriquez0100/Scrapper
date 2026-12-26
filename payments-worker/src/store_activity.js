import {PublicError,uuid} from './domain.js';

export const ACTIONS=['page_view','layout_exposure','ui_click','book_open','catalog_search','search_results','search_empty','deep_search_open','deep_search_requested','deep_search_blocked','deep_search_results','deep_search_cancel','cart_add','cart_remove','cart_view','checkout_open','checkout_requested','checkout_ready','checkout_error','mp_continue','oxxo_ticket_open','ticket_copy','ticket_download','book_card_copy','book_card_download','whatsapp_open','order_tracking_open','affiliate_open','gallery_next','gallery_previous','sort_change','pagination','shelf_change','scroll_depth'];
const PAGES=['home','search','book','cart','offers'];
const AREAS=['header','catalog','book','cart','deep_search','payment','ticket','affiliate','tracking','footer','other'];
const CONTROLS=[...ACTIONS,'other_button','other_link','theme_toggle','address_detect','close_dialog','continue_shopping'];
const text=(value,max)=>typeof value==='string'?value.trim().replace(/\s+/g,' ').slice(0,max):'';
const bookId=value=>typeof value==='string'&&/^[A-Za-z0-9_-]{1,128}$/.test(value)?value:'';
const prefix=mode=>mode==='test'?'test_':mode==='developer'?'developer_':'';
function cleanEvent(raw,clock){
  if(!raw||!ACTIONS.includes(raw.action)||!PAGES.includes(raw.page))throw new PublicError('Acción de navegación inválida.');
  const at=Date.parse(raw.at),now=clock.getTime();
  const event={action:raw.action,page:raw.page,at:Number.isFinite(at)&&at<=now+300000&&at>=now-86400000?new Date(at).toISOString():clock.toISOString()};
  if(AREAS.includes(raw.area))event.area=raw.area;
  if(CONTROLS.includes(raw.control))event.control=raw.control;
  if(bookId(raw.bookId)){event.bookId=raw.bookId;const title=text(raw.bookTitle,200);if(title)event.bookTitle=title;}
  if(['catalog_search','deep_search_requested','deep_search_blocked','book_open','cart_add'].includes(raw.action)){
    const query=text(raw.query,200);if(query&&!/[\u0000-\u001f\u007f]/.test(query))event.query=query;
  }
  if(['checkout_requested','checkout_ready','mp_continue'].includes(raw.action)&&uuid(raw.orderId))event.orderId=raw.orderId;
  for(const key of ['count','resultCount'])if(Number.isSafeInteger(raw[key])&&raw[key]>=0&&raw[key]<=100000)event[key]=raw[key];
  if([25,50,75,100].includes(raw.depth))event.depth=raw.depth;
  if(['mercadopago','oxxo_transfer'].includes(raw.method))event.method=raw.method;
  if(['price-asc','price-desc','relevance'].includes(raw.sort))event.sort=raw.sort;
  if(['quota','cooldown','validation','network','busy','unknown'].includes(raw.reason))event.reason=raw.reason;
  return event;
}

export async function recordStoreActivity(db,owner,data,clock=new Date(),mode='live'){
  if(!data||!uuid(data.batchId)||!uuid(data.sessionId)||!Array.isArray(data.events)||!data.events.length||data.events.length>20)throw new PublicError('Lote de navegación inválido.');
  const events=data.events.map(event=>cleanEvent(event,clock)),p=prefix(mode);
  const path=p+'store_activity_batches/'+owner+'_'+data.batchId;
  const start=Date.parse(data.startedAt),now=clock.getTime();
  const session={ownerId:owner,sessionId:data.sessionId,startedAt:Number.isFinite(start)&&start<=now+300000&&start>=now-86400000?new Date(start).toISOString():clock.toISOString(),lastAt:clock.toISOString(),lastPage:events.at(-1).page,
    device:['mobile','tablet','desktop'].includes(data.device)?data.device:'desktop',referral:['facebook','instagram','google','direct','other'].includes(data.referral)?data.referral:'other',variant:['dense','editorial'].includes(data.variant)?data.variant:'unknown'};
  const increment={};
  for(const event of events){increment['counts.'+event.action]=(increment['counts.'+event.action]||0)+1;if(event.action==='ui_click'&&event.control)increment['controls.'+event.control]=(increment['controls.'+event.control]||0)+1;}
  const summary=db.write(p+'store_activity_sessions/'+owner+'_'+data.sessionId,session,undefined,true);
  summary.updateTransforms=Object.entries(increment).map(([fieldPath,n])=>({fieldPath,increment:{integerValue:String(n)}}));
  const orders=[...new Set(events.map(event=>event.orderId).filter(Boolean))];
  if(orders.length)summary.updateTransforms.push({fieldPath:'orderIds',appendMissingElements:{values:orders.map(stringValue=>({stringValue}))}});
  try{await db.call(':commit',{writes:[db.write(path,{sessionId:data.sessionId,createdAt:clock.toISOString(),events},{exists:false}),summary]});}
  catch(error){if(error.status!==409||!await db.get(path))throw error;return {ok:true,duplicate:true};}
  return {ok:true,duplicate:false};
}

export async function storeActivityReport(db,mode='live'){
  const p=prefix(mode),[rows,batches]=await Promise.all([
    db.query(p+'store_activity_sessions',null,[{field:{fieldPath:'lastAt'},direction:'DESCENDING'}],100),
    db.query(p+'store_activity_batches',null,[{field:{fieldPath:'createdAt'},direction:'DESCENDING'}],30),
  ]);
  // Most browsing sessions have no order; avoid reading purchases just to count clicks.
  const orders=rows.some(row=>row.orderIds?.length)?await db.query('mp_orders',null,[{field:{fieldPath:'createdAt'},direction:'DESCENDING'}],100):[];
  const sessions=rows.map(row=>{
    const matched=orders.filter(order=>order.ownerId===row.ownerId&&order.mode===mode&&(row.orderIds||[]).includes(order.id)&&Date.parse(order.createdAt)>=Date.parse(row.startedAt)-120000);
    const paid=matched.some(order=>order.paymentStatus==='approved'&&!order.paymentReview);
    const counts=Object.fromEntries(ACTIONS.map(action=>[action,Number.isSafeInteger(row.counts?.[action])?Math.max(0,row.counts[action]):0]));
    return {id:row.sessionId,startedAt:row.startedAt,lastAt:row.lastAt,lastPage:row.lastPage,device:row.device,referral:row.referral,variant:row.variant||'unknown',clicks:counts.ui_click,counts,
      paid,paymentStatus:paid?'approved':matched.length?'not_approved':row.orderIds?.length?'not_in_sample':'none'};
  });
  const known=new Set(sessions.map(session=>session.id));
  const events=batches.flatMap(batch=>(batch.events||[]).filter(event=>ACTIONS.includes(event.action)).map((event,index)=>{
    const safe=Object.fromEntries(['action','page','at','control','area','bookId','bookTitle','query','count','resultCount','depth','method','sort','reason'].filter(key=>event[key]!==undefined).map(key=>[key,event[key]]));
    return {...safe,id:batch.id+':'+index,sessionId:batch.sessionId};
  })).filter(event=>known.has(event.sessionId)).sort((a,b)=>String(b.at).localeCompare(String(a.at))).slice(0,200);
  const reached=(session,action)=>session.counts[action]>0;
  const funnel=[['sessions',sessions.length],['book',sessions.filter(s=>reached(s,'book_open')).length],['cart',sessions.filter(s=>reached(s,'cart_add')).length],['checkout',sessions.filter(s=>reached(s,'checkout_open')).length],['oxxo',sessions.filter(s=>reached(s,'oxxo_ticket_open')).length],['mp_ready',sessions.filter(s=>reached(s,'checkout_ready')).length],['mp_continue',sessions.filter(s=>reached(s,'mp_continue')).length],['paid',sessions.filter(s=>s.paid).length]].map(([stage,count])=>({stage,count,percent:sessions.length?Math.round(count/sessions.length*1000)/10:0}));
  const clicks={};for(const row of rows)for(const [control,count] of Object.entries(row.controls||{}))if(CONTROLS.includes(control)&&Number.isSafeInteger(count))clicks[control]=(clicks[control]||0)+Math.max(0,count);
  const variants=['dense','editorial'].map(variant=>{
    const cohort=sessions.filter(session=>session.variant===variant);
    const rate=action=>cohort.length?Math.round(cohort.filter(session=>reached(session,action)).length/cohort.length*1000)/10:0;
    return {variant,sessions:cohort.length,bookOpenRate:rate('book_open'),cartRate:rate('cart_add'),paidRate:cohort.length?Math.round(cohort.filter(session=>session.paid).length/cohort.length*1000)/10:0};
  });
  const demand=new Map();
  for(const event of events.filter(event=>event.query)){
    const key=event.query.toLocaleLowerCase('es-MX');const row=demand.get(key)||{query:event.query,searches:0,bookOpens:0,cartAdds:0};
    if(event.action==='catalog_search')row.searches++;
    if(event.action==='book_open')row.bookOpens++;
    if(event.action==='cart_add')row.cartAdds++;
    demand.set(key,row);
  }
  return {sessions,events,funnel,variants,searchJourneys:[...demand.values()].sort((a,b)=>b.searches-a.searches).slice(0,30),clicks:Object.entries(clicks).map(([control,count])=>({control,count})).sort((a,b)=>b.count-a.count),limits:{sessions:100,batches:30,events:200,orders:100},generatedAt:new Date().toISOString()};
}
