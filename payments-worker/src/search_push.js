import {accessToken,Firestore} from './firestore.js';

export async function deliverSearchPush(env,db=new Firestore(env),http=fetch){
  const prefix=env.MP_MODE==='test'?'test_':'';
  const rows=await db.query(prefix+'search_push_outbox',{
    fieldFilter:{field:{fieldPath:'status'},op:'EQUAL',value:{stringValue:'pendiente'}}
  },null,20);
  if(!rows.length)return;
  const auth=await accessToken(env,http,'https://www.googleapis.com/auth/firebase.messaging');
  for(const row of rows){
    try{
      const url=new URL(row.trackingUrl);
      if(url.origin!==new URL(env.STORE_URL).origin)throw new Error('Invalid tracking origin');
      const response=await http(`https://fcm.googleapis.com/v1/projects/${env.FIREBASE_PROJECT_ID}/messages:send`,{
        method:'POST',headers:{Authorization:'Bearer '+auth,'Content-Type':'application/json'},
        body:JSON.stringify({message:{token:row.pushToken,data:{link:url.href,requestId:row.requestId,body:row.outcome==='found'?'Encontramos ejemplares de tu libro. Consulta los resultados.':'Concluimos la búsqueda. Consulta el resultado.'},webpush:{headers:{TTL:'86400'}}}}),
        signal:AbortSignal.timeout(15000),
      });
      if(response.ok)await db.change(prefix+'search_push_outbox/'+row.id,current=>current.status==='pendiente'?{status:'enviado',sentAt:new Date()}:null);
      else if(response.status===404)await db.change(prefix+'search_push_outbox/'+row.id,current=>current.status==='pendiente'?{status:'token_invalido',updatedAt:new Date()}:null);
      else console.warn('SEARCH_PUSH_DELIVERY_FAILED',{requestId:row.requestId,httpStatus:response.status});
    }catch(error){console.warn('SEARCH_PUSH_RETRY',{requestId:row.requestId,reason:error instanceof Error?error.name:'unknown'});}
  }
}
