import {PublicError,uuid} from './domain.js';
const attempts=new Map();
export function analyticsLimit(owner,now=Date.now()){
  const old=attempts.get(owner),next=old&&now-old.start<60000?{start:old.start,count:old.count+1}:{start:now,count:1};
  if(next.count>60)throw new PublicError('Espera un momento antes de registrar más consultas.',429);
  if(attempts.size>=1024&&!attempts.has(owner))attempts.delete(attempts.keys().next().value);
  attempts.set(owner,next);
}
export async function recordCatalogEvent(db,owner,data,clock=new Date(),mode='live'){
  if(!data||typeof data!=='object'||Array.isArray(data))throw new PublicError('Consulta inválida.');
  if(!uuid(data.eventId)||!['view','search'].includes(data.kind))throw new PublicError('Consulta inválida.');
  let target,metadata,query;
  if(data.kind==='view'){
    if(typeof data.bookId!=='string'||!/^[A-Za-z0-9_-]{1,128}$/.test(data.bookId))throw new PublicError('Libro inválido.');
    const book=await db.get('books/'+data.bookId);
    if(!book)throw new PublicError('Libro no encontrado.',404);
    target=(mode==='test'?'test_catalog_book_views/':'books/')+data.bookId;
    metadata=mode==='test'?{title:book.title||'',source:book.source||''}:{};
  }else{
    query=typeof data.query==='string'?data.query.trim().replace(/\s+/g,' '):'';
    if(!query||query.length>200||/[\u0000-\u001f\u007f]/.test(query))throw new PublicError('Búsqueda inválida.');
    const normalized=query.normalize('NFKC').toLocaleLowerCase('es-MX');
    const digest=await crypto.subtle.digest('SHA-256',new TextEncoder().encode(normalized));
    const key=Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,'0')).join('');
    target=(mode==='test'?'test_catalog_searches/':'catalog_searches/')+key;metadata={query,normalized};
  }
  const eventPath=(mode==='test'?'test_catalog_events/':'catalog_events/')+owner+'_'+data.eventId;
  const origin=data.origin==='deep'?'deep':'catalog';
  const outcome=data.outcome==='rejected'?'rejected':'accepted';
  const event={kind:data.kind,target,...(query?{query,origin,outcome}:{}),createdAt:clock.toISOString()};
  const counter=data.kind==='view'?'viewCount':'count';
  const last=data.kind==='view'?'lastViewedAt':'lastSearchedAt';
  const update=db.write(target,metadata,data.kind==='view'&&mode!=='test'?{exists:true}:undefined,true);
  update.updateTransforms=[{fieldPath:counter,increment:{integerValue:'1'}},{fieldPath:last,setToServerValue:'REQUEST_TIME'}];
  if(query){
    update.updateTransforms.push({fieldPath:origin+'Count',increment:{integerValue:'1'}});
    if(origin==='deep'){
      update.updateTransforms.push({fieldPath:outcome==='accepted'?'deepAcceptedCount':'deepRejectedCount',increment:{integerValue:'1'}},{fieldPath:'lastDeepSearchedAt',setToServerValue:'REQUEST_TIME'});
    }
  }
  try{
    await db.call(':commit',{writes:[db.write(eventPath,event,{exists:false}),update]});
  }catch(error){
    if(error.status!==409||!await db.get(eventPath))throw error;
    return {ok:true,duplicate:true};
  }
  return {ok:true,duplicate:false};
}
export async function catalogAnalytics(db,mode='live'){
  const [books,searches,deepSearches]=await Promise.all([
    db.query(mode==='test'?'test_catalog_book_views':'books',null,[{field:{fieldPath:'viewCount'},direction:'DESCENDING'}],50),
    db.query(mode==='test'?'test_catalog_searches':'catalog_searches',null,[{field:{fieldPath:'count'},direction:'DESCENDING'}],50),
    db.query(mode==='test'?'test_catalog_searches':'catalog_searches',null,[{field:{fieldPath:'lastDeepSearchedAt'},direction:'DESCENDING'}],50),
  ]);
  return {books:books.filter(b=>b.viewCount>0).map(b=>({id:b.id,title:b.title||b.titulo||'Libro',source:b.source||'',views:b.viewCount,lastViewedAt:b.lastViewedAt})),
    searches:searches.map(q=>({query:q.query,count:q.count,catalogCount:q.catalogCount||0,deepCount:q.deepCount||0,lastSearchedAt:q.lastSearchedAt})),
    deepSearches:deepSearches.filter(q=>q.deepCount>0).map(q=>({query:q.query,count:q.deepCount,accepted:q.deepAcceptedCount||0,rejected:q.deepRejectedCount||0,lastSearchedAt:q.lastDeepSearchedAt})),limit:50};
}
