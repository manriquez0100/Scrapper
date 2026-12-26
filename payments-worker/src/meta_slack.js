import {Firestore} from './firestore.js';

function slackUrl(env){
  if(!env.SLACK_META_WEBHOOK_URL)return null;
  const url=new URL(env.SLACK_META_WEBHOOK_URL);
  if(url.protocol!=='https:'||url.hostname!=='hooks.slack.com'||!url.pathname.startsWith('/services/'))
    throw new Error('Invalid Slack webhook configuration');
  return url;
}

function metaLink(row){
  const page=encodeURIComponent(row.pageId),customer=encodeURIComponent(row.psid);
  return `https://business.facebook.com/latest/inbox/all/?asset_id=${page}&mailbox_id=${page}&selected_item_id=${customer}&thread_type=FB_MESSAGE`;
}

export async function deliverMetaSlack(env,db=new Firestore(env),http=fetch,clock=new Date()){
  const url=slackUrl(env);
  if(!url)return 0;
  const pending=await db.query('meta_webhook_events',{
    fieldFilter:{field:{fieldPath:'slackStatus'},op:'EQUAL',value:{stringValue:'pending'}}
  },null,20);
  const sending=await db.query('meta_webhook_events',{
    fieldFilter:{field:{fieldPath:'slackStatus'},op:'EQUAL',value:{stringValue:'sending'}}
  },null,20);
  let delivered=0;
  const rows=[...pending,...sending.filter(row=>Date.parse(row.slackLeaseUntil||'')<clock.getTime())]
    .sort((a,b)=>String(a.receivedAt).localeCompare(String(b.receivedAt))).slice(0,20);
  for(const row of rows){
    const path='meta_webhook_events/'+row.id;
    const claimId=crypto.randomUUID();
    try{
      const claimed=await db.change(path,current=>{
        if(current.slackStatus==='pending'||current.slackStatus==='sending'&&Date.parse(current.slackLeaseUntil||'')<clock.getTime())
          return {slackStatus:'sending',slackLeaseUntil:new Date(clock.getTime()+60000).toISOString(),slackClaimId:claimId};
        return null;
      });
      if(claimed.slackStatus!=='sending'||claimed.slackClaimId!==claimId)continue;
      const response=await http(url.href,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({text:`Nuevo mensaje de Meta para la librería. Evento: ${row.id}\nConversación: ${metaLink(row)}`}),
        signal:AbortSignal.timeout(15000)});
      if(!response.ok)throw new Error(`Slack HTTP ${response.status}`);
      await db.change(path,current=>current.slackStatus==='sending'&&current.slackClaimId===claimId?
        {slackStatus:'notified',slackNotifiedAt:new Date().toISOString()}:null);
      delivered++;
    }catch(error){
      console.warn('META_SLACK_DELIVERY_RETRY',{eventId:row.id,reason:error instanceof Error?error.message:'unknown'});
      try{await db.change(path,current=>current.slackStatus==='sending'&&current.slackClaimId===claimId?
        {slackStatus:'pending',slackLeaseUntil:'',slackClaimId:''}:null);}catch{}
    }
  }
  return delivered;
}
