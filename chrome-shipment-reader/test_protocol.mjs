import test from 'node:test';
import assert from 'node:assert/strict';
import {validTask,validPurchaseUrl,capturePurchase,API} from './protocol.mjs';
const id='11111111-1111-4111-8111-111111111111';
const url='https://myaccount.mercadolibre.com.mx/post-purchase/my-purchases/111/status?packId=222&orderId=333';

test('Chrome tasks navigate only purchase lists/status; no financial or external URLs',()=>{
  assert.equal(API,'http://127.0.0.1:8000/sales/shipments/chrome');
  assert.ok(validTask({id,action:'navigate',url}));
  assert.ok(validTask({id,action:'navigate',url:'https://myaccount.mercadolibre.com.mx/my_purchases/list'}));
  for(const unsafe of [url.replace('/status','/cancel'),url.replace('https:','http:'),url.replace('.com.mx/','.com.mx.evil.test/'),url.replace('https://','https://user:pass@'),url+'&action=pay','https://www.mercadolibre.com.mx/gz/cart','https://myaccount.mercadolibre.com.mx:8080/my_purchases/list'])assert.ok(!validPurchaseUrl(unsafe));
  for(const action of ['click','purchase','execute','cancel','fetch'])assert.ok(!validTask({id,action,url}));
  assert.ok(validTask({id,action:'release',url:''}));
  assert.ok(validTask({id,action:'snapshot',url:'https://myaccount.mercadolibre.com.mx/login'}));
});

test('Chrome capture exports only shipment fields and escapes text; no page/payment HTML',()=>{
  const nodes={
    'h1[id^="typography-"]':{textContent:'El vendedor está preparando tu compra',parentElement:{querySelectorAll:()=>[{textContent:'Llega entre el 14 y 17 de diciembre'}]}},
    '[id^="tracking-steps-"] [aria-current="step"]':{textContent:'En preparación'},
    '#product-item img, [id^="thumbnail-overlay_"] img':{alt:'Libro <script> de prueba',getAttribute:()=> 'https://images.example.test/a.jpg'},
    '[id^="address-item-detail-info-item"]':{innerText:'DIRECCIÓN PRIVADA\nIndicaciones privadas'},
  };
  globalThis.location={href:url};globalThis.document={querySelector:selector=>nodes[selector]||null};
  const result=capturePurchase();
  assert.ok(result.html.includes('Libro &lt;script&gt; de prueba'));
  assert.ok(result.html.includes('aria-current="step">En preparación'));
  assert.ok(result.html.includes('DIRECCIÓN PRIVADA'));
  for(const forbidden of ['<script>','cookie','password','Visa','Total pagado','700.25'])assert.ok(!result.html.includes(forbidden));
  delete globalThis.location;delete globalThis.document;
});

test('Chrome list capture excludes purchase history and monetary text',()=>{
  globalThis.location={href:'https://myaccount.mercadolibre.com.mx/my_purchases/list'};
  globalThis.document={querySelector:selector=>selector==='#in-preparation-list'?{querySelectorAll:()=>[{href:url},{href:url}]}:selector==='#past-list'?{textContent:'PRIVATE PAYMENT $123'}:null};
  const result=capturePurchase();assert.equal((result.html.match(/Ver detalle/g)||[]).length,1);
  assert.ok(!result.html.includes('PRIVATE PAYMENT'));assert.ok(!result.html.includes('$123'));
  delete globalThis.location;delete globalThis.document;
});
