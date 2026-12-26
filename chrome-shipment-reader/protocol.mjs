export const API='http://127.0.0.1:8000/sales/shipments/chrome';

export function validPurchaseUrl(value, navigation=true) {
  try {
    const url=new URL(value);
    if(url.protocol!=='https:'||url.hostname!=='myaccount.mercadolibre.com.mx'||url.port||url.username||url.password)return false;
    if(!navigation)return true;
    if(!/^\/(?:my_purchases\/list|post-purchase\/my-purchases\/\d+\/status)\/?$/.test(url.pathname))return false;
    return [...url.searchParams].every(([key,value])=>['packId','orderId'].includes(key)&&/^\d+$/.test(value));
  }catch{return false;}
}

export function validTask(task) {
  return task&&/^[a-f0-9-]{36}$/.test(task.id)&&(
    task.action==='release'||['navigate','snapshot'].includes(task.action)&&validPurchaseUrl(task.url,task.action==='navigate'));
}

// Serialized by chrome.scripting: keep this function self-contained.
export function capturePurchase() {
  const escape=value=>String(value||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const text=node=>node?.textContent?.trim()||'';
  const current=new URL(location.href);
  if(current.hostname!=='myaccount.mercadolibre.com.mx')throw new Error('Unsupported page');
  if(!/^\/(?:my_purchases\/list|post-purchase\/my-purchases\/\d+\/status)\/?$/.test(current.pathname))
    return {url:current.href,html:'<input name="user_id">'};
  if(current.pathname.includes('/my_purchases/list')) {
    const upcoming=document.querySelector('#in-preparation-list'),past=document.querySelector('#past-list');
    const links=[...new Set([...upcoming?.querySelectorAll('a[href]')||[]].map(a=>a.href))].slice(0,500);
    // Never collect purchase history titles, payment amounts, scripts or hidden state.
    return {url:current.href,html:(upcoming?`<ul id="in-preparation-list">${links.map(href=>`<li><a href="${escape(href)}">Ver detalle</a></li>`).join('')}</ul>`:'')+(past?'<ul id="past-list"></ul>':'')};
  }
  const headline=document.querySelector('h1[id^="typography-"]');
  const active=document.querySelector('[id^="tracking-steps-"] [aria-current="step"]');
  const product=document.querySelector('#product-item img, [id^="thumbnail-overlay_"] img');
  const title=product?.alt||document.querySelector('[id^="product-item-detail-info-item"]')?.firstElementChild?.textContent||'';
  const arrival=[...headline?.parentElement?.querySelectorAll('p')||[]].map(text).find(t=>/\b(llega|llegará|recib)/i.test(t))||'';
  const address=document.querySelector('[id^="address-item-detail-info-item"]');
  // Rebuild a small allowlisted DOM. No complete page HTML or payment section leaves Chrome.
  return {url:current.href,html:`<main><div><p>${escape(arrival.slice(0,300))}</p><h1 id="typography-chrome">${escape(text(headline).slice(0,400))}</h1></div>
    <a id="thumbnail-overlay_chrome"><img alt="${escape(title.slice(0,300))}" src="${escape(product?.getAttribute('src')||'')}"></a>
    <div id="tracking-steps-chrome">${active?`<div aria-current="step">${escape(text(active).slice(0,100))}</div>`:''}</div>
    <div id="address-item-detail-info-item--0">${escape((address?.innerText||'').slice(0,2000)).replace(/\n/g,'<br>')}</div></main>`};
}
