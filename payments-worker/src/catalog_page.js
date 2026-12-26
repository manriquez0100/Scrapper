import {PublicError} from './domain.js';
import {selectPage} from './catalog_engine.js';

const directories=new Map();
const inflight=new Map();
async function directory(db,project,clock) {
  const previous=directories.get(project);
  if(previous?.until>clock)return previous;
  if(inflight.has(project))return inflight.get(project);
  const loading=(async()=>{
    const path='catalog_public_index/';
    const manifest=await db.get(path+'manifest');
    if(!manifest?.revision||!Array.isArray(manifest.buckets)||!Number.isSafeInteger(manifest.total))
      throw new PublicError('Índice temporalmente inaccesible.',503);
    if(previous?.revision===manifest.revision){
      previous.until=clock+60000;
      return previous;
    }
    const buckets=Object.create(null);
    const load=async id=>{
      if(!/^[a-f0-9]+_[a-f0-9]{24}$/.test(id))throw new PublicError('Índice no válido.',503);
      if(previous?.buckets[id])return buckets[id]=previous.buckets[id];
      const cache=globalThis.caches?.default;
      const key='https://catalog-cache.invalid/'+encodeURIComponent(project)+'/'+id;
      const hit=await cache?.match(key);
      const entries=hit?await hit.json():(await db.get(path+id))?.entries;
      if(!entries || typeof entries!=='object')throw new PublicError('Índice en actualización.',503);
      buckets[id]=entries;
      if(cache&&!hit)await cache.put(key,new Response(JSON.stringify(entries),
        {headers:{'Cache-Control':'public, max-age=86400'}})).catch(()=>{});
    };
    for(let pos=0;pos<manifest.buckets.length;pos+=5)
      await Promise.all(manifest.buckets.slice(pos,pos+5).map(load));
    if(Object.values(buckets).reduce((n,group)=>n+Object.keys(group).length,0)!==manifest.total)
      throw new PublicError('Índice incompleto.',503);
    const next={buckets,revision:manifest.revision,total:manifest.total,categories:manifest.categories||[],until:clock+60000};
    directories.set(project,next);
    return next;
  })().finally(()=>inflight.delete(project));
  inflight.set(project,loading);
  return loading;
}

export async function catalogPage(db, project, args, clock=Date.now()){
  if(!project || !Number.isSafeInteger(args?.page) || args.page<1 || typeof args.query!=='string' || args.query.length>300 ||
    !Number.isFinite(args.selection) || !['relevance','price-asc','price-desc'].includes(args.order) ||
    !['all','specialist','rare','first-editions'].includes(args.shelf) || !Array.isArray(args.likedIds) ||
    args.likedIds.length>20 || args.likedIds.some(id=>typeof id!=='string'||!/^[\w-]{1,150}$/.test(id)) ||
    !args.filters || typeof args.filters!=='object'||Object.values(args.filters).some(v=>typeof v!=='string'&&typeof v!=='boolean'))
    throw new PublicError('Consulta de catálogo inválida.',400);
  const index=await directory(db,project,clock);
  return selectPage(index,args);
}
