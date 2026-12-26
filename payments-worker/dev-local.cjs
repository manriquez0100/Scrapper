// Minimal local transport for the Vite search proxy. No payment or admin routes.
const fs=require('node:fs');
const http=require('node:http');
process.chdir(__dirname);
const settings=fs.readFileSync('wrangler.toml','utf8').split('[env.sandbox.vars]')[1].split('[env.sandbox.triggers]')[0];
const env=Object.fromEntries([...settings.matchAll(/^([A-Z_]+)\s*=\s*"([^"]*)"/gm)].map(([,k,v])=>[k,v]));
const {FIREBASE_SERVICE_ACCOUNT,ADMIN_TOKEN}=JSON.parse(fs.readFileSync('.secrets-test.json','utf8'));
Object.assign(env,{FIREBASE_SERVICE_ACCOUNT,ADMIN_TOKEN,MP_MODE:'test',MP_ENABLED:'false'});
import('./src/index.js').then(({default:worker})=>{
  http.createServer(async(req,res)=>{
    try{
      const url=new URL(req.url,'http://127.0.0.1:8787');
      if(!/^(localhost|127\.0\.0\.1):(?:8787|5174)$/.test(req.headers.host||'') ||
         !/^\/(?:health$|storefront\/(?:catalog|stats)$|catalog\/(?:events|activity)$|testimonials\/likes(?:\/|$)|search\/)/.test(url.pathname)){
        res.writeHead(404);return res.end();
      }
      let size=0;
      const chunks=[];
      for await(const chunk of req){
        if((size+=chunk.length)>16384){res.writeHead(413);return res.end();}
        chunks.push(chunk);
      }
      const response=await worker.fetch(new Request(url,{method:req.method,headers:req.headers,
        body:chunks.length?Buffer.concat(chunks):undefined}),env,{waitUntil:promise=>promise.catch(()=>{})});
      res.writeHead(response.status,Object.fromEntries(response.headers));
      res.end(Buffer.from(await response.arrayBuffer()));
    }catch{res.writeHead(503);res.end();}
  }).listen(8787,'127.0.0.1',()=>console.log('Sandbox local en 127.0.0.1:8787'));
});
