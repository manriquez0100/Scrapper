import {PublicError} from './domain.js';

const encoder=new TextEncoder();
const hex=bytes=>Array.from(new Uint8Array(bytes),v=>v.toString(16).padStart(2,'0')).join('');

export function verifyMetaSubscription(url,env){
  const params=url.searchParams;
  if(!env.META_VERIFY_TOKEN||params.get('hub.mode')!=='subscribe'||params.get('hub.verify_token')!==env.META_VERIFY_TOKEN)
    throw new PublicError('Verificación de Meta inválida.',403);
  const challenge=params.get('hub.challenge')||'';
  if(!/^\d{1,32}$/.test(challenge))throw new PublicError('Desafío de Meta inválido.',400);
  return new Response(challenge,{status:200,headers:{'Content-Type':'text/plain; charset=utf-8','Cache-Control':'no-store'}});
}

async function signedPayload(request,env){
  if(!env.META_APP_SECRET||!env.META_PAGE_ID)throw new PublicError('El webhook de Meta no está configurado.',503);
  const declared=Number(request.headers.get('content-length')||0);
  if(declared>1048576)throw new PublicError('Notificación demasiado grande.',413);
  const raw=await request.arrayBuffer();
  if(raw.byteLength>1048576)throw new PublicError('Notificación demasiado grande.',413);
  const signature=request.headers.get('x-hub-signature-256')||'';
  if(!/^sha256=[0-9a-f]{64}$/.test(signature))throw new PublicError('Firma de Meta inválida.',403);
  const key=await crypto.subtle.importKey('raw',encoder.encode(env.META_APP_SECRET),{name:'HMAC',hash:'SHA-256'},false,['verify']);
  const bytes=Uint8Array.from(signature.slice(7).match(/../g),pair=>parseInt(pair,16));
  if(!await crypto.subtle.verify('HMAC',key,bytes,raw))throw new PublicError('Firma de Meta inválida.',403);
  try{return JSON.parse(new TextDecoder().decode(raw));}catch{throw new PublicError('Notificación de Meta inválida.',400);}
}

async function messageRows(payload,page,clock){
  if(payload?.object!=='page'||!Array.isArray(payload.entry))return [];
  const rows=new Map();
  for(const entry of payload.entry){
    if(String(entry?.id)!==page||!Array.isArray(entry.messaging))continue;
    for(const event of entry.messaging){
      const sender=String(event?.sender?.id||''),recipient=String(event?.recipient?.id||''),message=event?.message;
      if(!/^\d{1,30}$/.test(sender)||recipient!==page||message?.is_echo||typeof message?.mid!=='string'||!message.mid)continue;
      const id=hex(await crypto.subtle.digest('SHA-256',encoder.encode(page+':'+sender+':'+message.mid)));
      const text=typeof message.text==='string'?message.text.trim().slice(0,10000):'';
      const at=Number.isFinite(event.timestamp)&&event.timestamp>0?new Date(event.timestamp).toISOString():clock.toISOString();
      rows.set(id,{id,pageId:page,psid:sender,messageId:message.mid,text:text||'[Adjunto: revisar en Meta]',
        hasAttachment:!text&&Array.isArray(message.attachments),sentAt:at,receivedAt:clock.toISOString(),status:'pending',
        slackStatus:'pending'});
    }
  }
  return [...rows.values()];
}

async function createRows(db,rows){
  let created=0;
  async function commit(part){
    if(!part.length)return;
    try{await db.call(':commit',{writes:part.map(row=>db.write('meta_webhook_events/'+row.id,row,{exists:false}))});created+=part.length;}
    catch(error){
      if(error.status!==409)throw error;
      if(part.length===1)return;
      const middle=Math.floor(part.length/2);
      await commit(part.slice(0,middle));await commit(part.slice(middle));
    }
  }
  for(let index=0;index<rows.length;index+=100)await commit(rows.slice(index,index+100));
  return created;
}

export async function receiveMetaWebhook(request,env,db,clock=new Date()){
  const payload=await signedPayload(request,env);
  const rows=await messageRows(payload,String(env.META_PAGE_ID),clock);
  const created=await createRows(db,rows);
  return {ok:true,received:rows.length,created};
}
