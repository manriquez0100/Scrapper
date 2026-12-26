// Public cover bytes only: no cookies, arbitrary hosts, HTML or private network URLs.
export function allowedCover(value) {
  try {
    const u=new URL(value);
    const allowed=['m.media-amazon.com','images-na.ssl-images-amazon.com','http2.mlstatic.com','pictures.abebooks.com','images.cdn1.buscalibre.com','images.cdn2.buscalibre.com','gandhi.vteximg.com.br','gandhi.vtexassets.com','libreriasgandhi.vtexassets.com','cdn.shopify.com','tobeiradeoza.gal','www.tobeiradeoza.gal','libreroenandanzas.com','www.libreroenandanzas.com','firebasestorage.googleapis.com'];
    if(['libreriavalhalla.com','www.libreriavalhalla.com'].includes(u.hostname)&&u.pathname.startsWith('/wp-content/uploads/'))allowed.push(u.hostname);
    if(u.hostname==='static.wixstatic.com'&&u.pathname.startsWith('/media/'))allowed.push(u.hostname);
    return u.protocol==='https:'&&!u.username&&!u.password&&!u.port&&allowed.includes(u.hostname)&&value.length<2000?u:null;
  }catch{return null;}
}
export async function coverResponse(value,http=fetch){
  let url=allowedCover(value);if(!url)return new Response('Portada no permitida.',{status:400});
  for(let n=0;n<3;n++){
    const r=await http(url.href,{redirect:'manual',signal:AbortSignal.timeout(10000)});
    if(r.status>=300&&r.status<400){url=allowedCover(new URL(r.headers.get('location')||'',url).href);if(!url)return new Response('Redirección no permitida.',{status:400});continue;}
    const type=r.headers.get('content-type')?.split(';')[0]||'';
    if(!r.ok||!['image/jpeg','image/png','image/webp','image/avif','image/gif'].includes(type))return new Response('Portada no disponible.',{status:422});
    if(Number(r.headers.get('content-length')||0)>6*1024*1024)return new Response('Portada demasiado grande.',{status:413});
    const reader=r.body.getReader(),chunks=[];let size=0;
    while(true){const {done,value}=await reader.read();if(done)break;size+=value.length;if(size>6*1024*1024){await reader.cancel();return new Response('Portada demasiado grande.',{status:413});}chunks.push(value);}
    return new Response(new Blob(chunks,{type}),{headers:{'Content-Type':type,'Cache-Control':'public, max-age=3600','X-Content-Type-Options':'nosniff'}});
  }
  return new Response('Portada no disponible.',{status:422});
}
