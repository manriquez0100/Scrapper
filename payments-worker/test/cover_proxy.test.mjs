import test from 'node:test';
import assert from 'node:assert/strict';
import {allowedCover,coverResponse} from '../src/cover_proxy.js';
test('cover proxy only accepts public provider images and never redirects to arbitrary hosts',async()=>{
 for(const url of ['http://m.media-amazon.com/image.jpg','https://localhost/a','https://127.0.0.1/a','https://evil.test/a','https://m.media-amazon.com.evil.test/a','https://user:pass@m.media-amazon.com/a'])assert.equal(allowedCover(url),null);
 const url='https://m.media-amazon.com/images/I/test.jpg';
 assert.ok(allowedCover(url));
 assert.ok(allowedCover('https://libreriavalhalla.com/wp-content/uploads/2026/12/portada.jpg'));
 assert.equal(allowedCover('https://libreriavalhalla.com/wp-admin/'),null);
 assert.equal((await coverResponse(url,async()=>new Response('<html/>',{headers:{'content-type':'text/html'}}))).status,422);
 assert.equal((await coverResponse(url,async()=>new Response(null,{status:302,headers:{location:'https://127.0.0.1/a'}}))).status,400);
 assert.equal((await coverResponse(url,async()=>new Response('too big',{headers:{'content-type':'image/png','content-length':'7000000'}}))).status,413);
 const result=await coverResponse(url,async(input,options)=>{assert.equal(options.redirect,'manual');assert.equal(options.headers,undefined);return new Response(new Uint8Array([1,2,3]),{headers:{'content-type':'image/png'}});});
 assert.equal(result.status,200);assert.equal(result.headers.get('content-type'),'image/png');assert.deepEqual([...new Uint8Array(await result.arrayBuffer())],[1,2,3]);
});
