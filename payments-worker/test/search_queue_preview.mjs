// Local-only fixture for browser QA. All storage stays in memory; no messages or payments.
import http from 'node:http';
import {makeWorker} from '../src/index.js';
class MemoryDB{
  constructor(){this.rows=new Map();this.version=0;}
  async get(path){return structuredClone(this.rows.get(path)||null);}
  write(path,data,condition,merge=false){return {path,data,condition,merge};}
  async query(){return [];}
  async call(_,body){for(const w of body.writes){const old=this.rows.get(w.path);if(w.condition?.exists===false&&old||w.condition?.updateTime&&old?._updateTime!==w.condition.updateTime)throw Object.assign(new Error('conflict'),{status:409});}for(const w of body.writes)this.rows.set(w.path,{...(w.merge?this.rows.get(w.path):{}),...structuredClone(w.data),_updateTime:String(++this.version)});}
}
const db=new MemoryDB();db.rows.set('test_storefront_metrics/public',{historicalTitlesFound:750});db.rows.set('test_sales_ledger_stats/all',{count:7});db.rows.set('catalog_public_index/manifest',{total:5493});
const env={MP_MODE:'test',ADMIN_TOKEN:'local-fixture-no-real-credentials'.repeat(3),FIREBASE_PROJECT_ID:'local-preview-0',STORE_URL:'http://localhost:5176',ALLOWED_ORIGINS:'http://localhost:5174,http://localhost:5176,http://localhost:5177'};
const worker=makeWorker({serviceFactory:()=>({db}),http:async()=>Response.json({users:[{localId:'local-preview-owner'}]})});
http.createServer(async(req,res)=>{
 try{
  const body=await new Promise(resolve=>{let text='';req.on('data',chunk=>text+=chunk);req.on('end',()=>resolve(text));});
  if(req.url==='/__qa'){
   const change=body?JSON.parse(body):{};
   if(change.action==='counters'){db.rows.set('test_sales_ledger_stats/all',{count:8});db.rows.set('catalog_public_index/manifest',{total:5494});env.FIREBASE_PROJECT_ID='local-preview-1';}
   if(change.action==='complete')for(const [path,row] of db.rows)if(path.startsWith('test_search_queue/'))db.rows.set(path,{...row,status:'terminado',progress:100,outcome:'not_found',message:'Concluimos la búsqueda sin coincidencias verificadas.'});
   const result={requests:[...db.rows.keys()].filter(p=>p.startsWith('test_search_queue/')).length,notices:[...db.rows.keys()].filter(p=>p.startsWith('test_search_queue_notices/')).length};res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(result));return;
  }
  if(req.url.startsWith('/payments/')){res.writeHead(403);res.end('Payments disabled in preview');return;}
  const request=new Request('http://localhost:8787'+req.url,{method:req.method,headers:req.headers,...(!['GET','HEAD'].includes(req.method)?{body}:{} )});
  const response=await worker.fetch(request,env);res.writeHead(response.status,Object.fromEntries(response.headers));res.end(await response.text());
 }catch{res.writeHead(500);res.end('Preview fixture error');}
}).listen(8787,'localhost',()=>console.log('Local QA fixture on localhost:8787; memory only.'));
