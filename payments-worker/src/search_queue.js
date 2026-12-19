import {PublicError,uuid} from './domain.js';
const active=['pendiente','iniciando','en_proceso'];
const DAILY_SEARCH_LIMIT=50;
export const queuePrefix=mode=>mode==='test'?'test_':'';
const hex=bytes=>Array.from(new Uint8Array(bytes),v=>v.toString(16).padStart(2,'0')).join('');
const digest=async value=>hex(await crypto.subtle.digest('SHA-256',new TextEncoder().encode(value)));
const normalize=value=>String(value||'').normalize('NFD').replace(/[\u0300-\u036f]/g,'').toLowerCase().trim().replace(/\s+/g,' ');
async function tokenFor(env,id,owner){
  if(!env.ADMIN_TOKEN||env.ADMIN_TOKEN.length<40)throw new PublicError('La cola de búsquedas aún no está configurada.',503);
  const key=await crypto.subtle.importKey('raw',new TextEncoder().encode(env.ADMIN_TOKEN),{name:'HMAC',hash:'SHA-256'},false,['sign']);
  return hex(await crypto.subtle.sign('HMAC',key,new TextEncoder().encode('search-status:'+id+':'+owner)));
}
async function savedToken(env,row){
  // Keep issued links valid after a routine admin-secret rotation.
  try{const token=new URLSearchParams(new URL(row.trackingUrl).hash.slice(1)).get('token');if(token&&/^[a-f0-9]{64}$/.test(token)&&await digest(token)===row.statusTokenHash)return token;}catch{/* Old records can use the deterministic fallback. */}
  return tokenFor(env,row.requestId,row.ownerId);
}
function publicStatus(row){
  return Object.fromEntries(['requestId','query','status','progress','message','resultIds','reviewRequired','outcome','createdAt','updatedAt','contactRegistered','notificationStatus'].filter(key=>row[key]!==undefined).map(key=>[key,row[key]]));
}
async function requestsAhead(db,row,mode){
  if(!['pendiente','iniciando'].includes(row.status))return null;
  const createdAt=row.createdAt instanceof Date?row.createdAt.toISOString():String(row.createdAt||'');
  if(!createdAt)return null;
  const result=await db.call(':runAggregationQuery',{structuredAggregationQuery:{
    structuredQuery:{from:[{collectionId:queuePrefix(mode)+'search_queue'}],where:{compositeFilter:{op:'AND',filters:[
      {fieldFilter:{field:{fieldPath:'status'},op:'IN',value:{arrayValue:{values:active.map(stringValue=>({stringValue}))}}}},
      {fieldFilter:{field:{fieldPath:'createdAt'},op:'GREATER_THAN',value:{timestampValue:createdAt}}},
    ]}}},aggregations:[{alias:'ahead',count:{}}],
  }});
  const count=Number(result?.find(item=>item.result)?.result?.aggregateFields?.ahead?.integerValue);
  return Number.isSafeInteger(count)&&count>=0?count:null;
}
export async function enqueueSearch(db,owner,data,env,clock=new Date()){
  const query=typeof data?.query==='string'?data.query.trim().replace(/\s+/g,' '):'';
  if(query.length<3||query.length>200||/[\u0000-\u001f\u007f]/.test(query)||!uuid(data?.attemptId))throw new PublicError('Escribe un título de entre 3 y 200 caracteres.');
  const p=queuePrefix(env.MP_MODE),key=await digest(owner+':'+normalize(query)),keyPath=p+'search_queue_keys/'+key;
  const requestId=data.attemptId,requestPath=p+'search_queue/'+requestId,limitPath=p+'search_queue_limits/'+owner;
  const existingKey=await db.get(keyPath);
  const existing=existingKey?.requestId?await db.get(p+'search_queue/'+existingKey.requestId):null;
  const ownAttempt=existing?.requestId===requestId?existing:await db.get(requestPath);
  if(ownAttempt?.ownerId===owner&&normalize(ownAttempt.query)!==normalize(query))throw new PublicError('Este intento corresponde a otro título.',409);
  const reuse=ownAttempt?.ownerId===owner?ownAttempt:existing&&existing.ownerId===owner&&(active.includes(existing.status)||clock.getTime()-Date.parse(existing.createdAt)<86400000)?existing:null;
  if(reuse)return {...publicStatus(reuse),token:await savedToken(env,reuse),reused:true};
  if(ownAttempt)throw new PublicError('Vuelve a intentar la solicitud.',409);
  const limit=await db.get(limitPath),same=limit&&clock.getTime()-Date.parse(limit.quotaAt)<86400000;
  if(same&&limit.count>=DAILY_SEARCH_LIMIT)throw new PublicError(`Agotaste tus ${DAILY_SEARCH_LIMIT} búsquedas de esta ventana de 24 horas. Tu catálogo sigue disponible.`,429);
  const token=await tokenFor(env,requestId,owner),tokenHash=await digest(token);
  const link=new URL('/mi-busqueda/',env.STORE_URL);link.hash=new URLSearchParams({id:requestId,token}).toString();
  const now=clock.toISOString(),row={schemaVersion:2,requestId,ownerId:owner,query,status:'pendiente',createdAt:clock,updatedAt:clock,cancelRequested:false,progress:0,sources:[],failures:{},resultIds:[],candidateIds:[],statusTokenHash:tokenHash,trackingUrl:link.href,whatsapp:'',whatsappConsent:false,contactRegistered:false,notificationStatus:'no_solicitado'};
  const condition=doc=>doc?{updateTime:doc._updateTime}:{exists:false};
  try{await db.call(':commit',{writes:[db.write(requestPath,row,{exists:false}),db.write(keyPath,{requestId},condition(existingKey)),db.write(limitPath,{quotaAt:same?limit.quotaAt:now,count:same?limit.count+1:1},condition(limit))]});}
  catch(error){if(error.status===409){const latest=await db.get(keyPath);if(latest?.requestId){const saved=await db.get(p+'search_queue/'+latest.requestId);if(saved?.ownerId===owner&&(saved.requestId===requestId||active.includes(saved.status)||clock.getTime()-Date.parse(saved.createdAt)<86400000))return {...publicStatus(saved),token:await savedToken(env,saved),reused:true};}throw new PublicError('La cola cambió durante el registro. Reintenta: conservaremos el mismo intento para no duplicarlo.',409);}throw error;}
  return {...publicStatus(row),token,reused:false};
}
async function authorize(db,data,mode){
  if(!uuid(data?.requestId)||typeof data?.token!=='string'||!/^[a-f0-9]{64}$/.test(data.token))throw new PublicError('El enlace de seguimiento no es válido.',404);
  const row=await db.get(queuePrefix(mode)+'search_queue/'+data.requestId);
  if(!row||await digest(data.token)!==row.statusTokenHash)throw new PublicError('El enlace de seguimiento no es válido.',404);
  return row;
}
export async function searchStatus(db,data,mode){
  const row=await authorize(db,data,mode),status=publicStatus(row);
  if(['pendiente','iniciando'].includes(row.status)){
    try{status.queueAhead=await requestsAhead(db,row,mode);}catch{/* If the index is building, keep the request readable. */}
  }
  return status;
}
export async function searchPush(db,data,mode,clock=new Date()){
  const row=await authorize(db,data,mode);
  const token=typeof data.pushToken==='string'?data.pushToken:'';
  if(!/^[A-Za-z0-9:_-]{80,4096}$/.test(token)||data.consent!==true)throw new PublicError('Autoriza las notificaciones para esta búsqueda.');
  if(row.pushToken===token)return publicStatus(row);
  const p=queuePrefix(mode),update={pushToken:token,pushConsent:true,pushConsentAt:clock,pushStatus:'pendiente',updatedAt:clock};
  const writes=[db.write(p+'search_queue/'+row.requestId,update,{updateTime:row._updateTime},true)];
  const outbox=row.status==='terminado'?await db.get(p+'search_push_outbox/'+row.requestId):null;
  if(row.status==='terminado'&&!outbox)writes.push(db.write(p+'search_push_outbox/'+row.requestId,{requestId:row.requestId,pushToken:token,trackingUrl:row.trackingUrl,outcome:row.outcome||'not_found',status:'pendiente',createdAt:clock},{exists:false}));
  if(outbox?.status==='pendiente')writes.push(db.write(p+'search_push_outbox/'+row.requestId,{pushToken:token},{updateTime:outbox._updateTime},true));
  try{await db.call(':commit',{writes});}catch(error){if(error.status!==409)throw error;const latest=await authorize(db,data,mode);return publicStatus(latest);}
  return publicStatus({...row,...update});
}
export async function searchBooks(db,data,mode){
  const row=await authorize(db,data,mode),ids=[...new Set(row.resultIds||[])].slice(0,20);
  const fields=['title','author','publisher','price','description','category','format','condition','edition','pages','isbn','stock','delivery','coverTone','imageUrl','imageUrls','source','sellerName','sellerReputation','sellerRating','sellerLocation','originCountry','shippingNotes','priceIncludesShipping','retailRegularPrice','retailOfferPrice','retailOfferStartedAt','retailOfferExpiresAt','promotionId','promotionPrice','promotionRegularPrice','promotionExpiresAt'];
  const books=await Promise.all(ids.map(async id=>{if(!/^[A-Za-z0-9_-]{1,128}$/.test(id))throw new PublicError('La ficha necesita revisión.',503);const book=await db.get(queuePrefix(mode)+'books/'+id);if(!book)throw new PublicError('La ficha necesita revisión.',503);return {id,...Object.fromEntries(fields.filter(field=>book[field]!==undefined).map(field=>[field,book[field]]))};}));
  return {books};
}
export async function searchContact(db,data,mode,clock=new Date()){
  const row=await authorize(db,data,mode),digits=typeof data.phone==='string'?data.phone.replace(/\D/g,''):'';
  const phone=digits.length===10?'+52'+digits:digits?'+'+digits:'';
  if(!/^\+\d{10,15}$/.test(phone)||data.consent!==true)throw new PublicError('Escribe tu WhatsApp y autoriza el aviso para esta búsqueda.');
  if(row.whatsappConsent&&row.whatsapp===phone)return publicStatus(row);
  const update={whatsapp:phone,whatsappConsent:true,contactRegistered:true,consentAt:clock,consentVersion:'search-result-only-v1',updatedAt:clock};
  const p=queuePrefix(mode),noticePath=p+'search_queue_notices/'+row.requestId+'_results',notice=await db.get(noticePath);
  const writes=[db.write(p+'search_queue/'+row.requestId,update,{updateTime:row._updateTime},true)];
  if(row.status==='terminado'&&!notice){
    writes.push(db.write(noticePath,{requestId:row.requestId,query:row.query,whatsapp:phone,trackingUrl:row.trackingUrl,status:'pendiente',createdAt:clock,consentVersion:update.consentVersion},{exists:false}));update.notificationStatus='pendiente';writes[0]=db.write(p+'search_queue/'+row.requestId,update,{updateTime:row._updateTime},true);
  }
  if(notice?.status==='pendiente'&&notice.whatsapp!==phone)writes.push(db.write(noticePath,{whatsapp:phone},{updateTime:notice._updateTime},true));
  try{await db.call(':commit',{writes});}catch(error){if(error.status===409){const latest=await authorize(db,data,mode);if(latest.whatsapp===phone&&latest.whatsappConsent)return publicStatus(latest);}throw error;}
  return publicStatus({...row,...update});
}
