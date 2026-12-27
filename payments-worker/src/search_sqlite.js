// Public mailbox. The seller receives only changes, never the customer's access hash or push token.
import {PublicError,uuid} from './domain.js';
import {Firestore} from './firestore.js';
import {enqueueSearch,searchStatus,searchContact,searchPush,searchBooks,queuePrefix} from './search_queue.js';
import {deliverSearchPush} from './search_push.js';

const active=['pendiente','iniciando','en_proceso'];
const allowed=['status','progress','message','resultIds','outcome','reviewRequired','sellerArchivedAt'];
const select=(row,keys)=>Object.fromEntries(keys.filter(k=>row[k]!==undefined).map(k=>[k,row[k]]));

export class Mailbox {
  constructor(storage,mode){
    this.storage=storage;
    this.p=queuePrefix(mode);
    this.exec=(query,...args)=>Array.from(storage.sql.exec(query,...args));
    this.exec('CREATE TABLE IF NOT EXISTS records(seq INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE, kind TEXT, status TEXT, created TEXT, data TEXT)');
    this.exec('CREATE INDEX IF NOT EXISTS pending ON records(kind,status,created)');
    this.exec('CREATE INDEX IF NOT EXISTS feed ON records(kind,seq)');
  }
  get(path){
    const row=this.exec('SELECT seq,data FROM records WHERE path=?',path)[0];
    return row?{...JSON.parse(row.data),_updateTime:row.seq}:null;
  }
  put(path,data){
    const {_updateTime,_name,...value}=data;
    const kind=path.split('/')[0];
    this.exec('INSERT OR REPLACE INTO records(path,kind,status,created,data) VALUES(?,?,?,?,?)',
      path,kind,value.status||'',value.createdAt?new Date(value.createdAt).toISOString():'',JSON.stringify(value));
  }
  write(path,data,condition,merge=false){return {path,data,condition,merge};}
  call(method,{writes}){
    if(method!==':commit')throw new Error('Operación no permitida');
    this.storage.transactionSync(()=>{
      for(const {path,data,condition,merge} of writes){
        const old=this.get(path);
        if(condition.exists===false?old:old?._updateTime!==condition.updateTime)throw new PublicError('La solicitud cambió.',409);
        this.put(path,merge?{...old,...data}:data);
      }
    });
  }
  ahead(created){
    return this.exec("SELECT count(*) AS n FROM records WHERE kind=? AND status IN ('pendiente','iniciando','en_proceso') AND created<?",this.p+'search_queue',created)[0].n;
  }
  changes(after){
    const rows=this.exec('SELECT seq,data FROM records WHERE kind=? AND seq>? ORDER BY seq LIMIT 50',this.p+'search_queue',after);
    return {cursor:rows.at(-1)?.seq??after,rows:rows.map(({data})=>select(JSON.parse(data),[
      'requestId','query','createdAt','updatedAt','whatsapp','whatsappConsent','trackingUrl','notificationStatus','candidateIds',...allowed]))};
  }
  importRows(records){
    const collections=['search_queue','search_queue_keys','search_queue_limits','search_push_outbox','search_queue_notices'];
    this.storage.transactionSync(()=>{
      for(const {kind,id,data} of records){
        if(!collections.includes(kind)||!id||id.includes('/')||!data||(kind==='search_queue'&&(!uuid(id)||data.requestId!==id)))throw new PublicError('Registro inválido.');
        const path=this.p+kind+'/'+id;
        if(!this.get(path))this.put(path,data);
      }
    });
    return {ok:true};
  }
  update({requestId,patch}){
    if(!uuid(requestId)||!patch)throw new PublicError('Solicitud inválida.');
    return this.storage.transactionSync(()=>{
      const path=this.p+'search_queue/'+requestId,row=this.get(path);
      if(!row)throw new PublicError('Solicitud desconocida.',404);
      const notice=this.p+'search_queue_notices/'+requestId+'_results',push=this.p+'search_push_outbox/'+requestId;
      if(patch.notificationStatus==='avisado'){
        if(row.notificationStatus==='avisado')return {ok:true};
        if(row.notificationStatus!=='pendiente')return {ok:false};
        row.notificationStatus='avisado';
        this.put(notice,{requestId,status:'avisado'});
      }else{
        if(!active.includes(row.status)&&row.status!=='revision'){
          if(row.status===patch.status&&JSON.stringify(row.resultIds)===JSON.stringify(patch.resultIds??row.resultIds))return {ok:true};
          return {closed:true}; // Never reopen an already cancelled or completed request.
        }
        if(![...active,'terminado','cancelado','revision','error'].includes(patch.status))throw new PublicError('Estado inválido.');
        Object.assign(row,select(patch,allowed));
        if(row.status==='terminado'){
          if(row.whatsappConsent&&row.whatsapp&&!this.get(notice)){
            row.notificationStatus='pendiente';
            this.put(notice,{requestId,status:'pendiente'});
          }
          if(row.pushConsent&&row.pushToken&&!this.get(push)){
            this.put(push,{...select(row,['requestId','trackingUrl','pushToken','outcome']),status:'pendiente',createdAt:new Date()});
          }
        }
      }
      row.updatedAt=new Date();
      this.put(path,row);
      return {ok:true};
    });
  }
  query(kind){
    return this.exec("SELECT data FROM records WHERE kind=? AND status='pendiente' ORDER BY created LIMIT 20",kind)
      .map(({data})=>{const row=JSON.parse(data);return {...row,id:row.requestId};});
  }
  change(path,fn){
    this.storage.transactionSync(()=>{
      const current=this.get(path),update=current&&fn(current);
      if(update)this.put(path,{...current,...update});
    });
  }
}

// fetch is reachable only through the Worker binding. Administrative actions are authenticated there.
export class SearchMailbox {
  constructor(ctx,env){this.env=env;this.db=new Mailbox(ctx.storage,env.MP_MODE);}
  async fetch(req){
    const {action,data,owner}=await req.json(),env=this.env,db=this.db,mode=env.MP_MODE;
    try{
      let result;
      switch(action){
        case 'requests': result=await enqueueSearch(db,owner,data,env);break;
        case 'status': result=await searchStatus(db,data,mode);break;
        case 'cancel': {
          const current=await searchStatus(db,data,mode);
          if(active.includes(current.status))db.update({requestId:current.requestId,patch:{status:'cancelado',message:'Búsqueda cancelada.'}});
          result=await searchStatus(db,data,mode);
          break;
        }
        case 'contact': result=await searchContact(db,data,mode);break;
        case 'push': result=await searchPush(db,data,mode);break;
        case 'results': result=await searchBooks(db,data,mode,new Firestore(env));break;
        case 'sync':
          if(data.mode!==mode)throw new PublicError('Entorno incorrecto.',409);
          if(!Array.isArray(data.updates)||data.updates.length>30)throw new PublicError('Lote inválido.');
          for(const update of data.updates)db.update(update);
          result=db.changes(data.after||0); break;
        case 'import':
          if(data.mode!==mode)throw new PublicError('Entorno incorrecto.',409);
          result=db.importRows(data.records);break;
        case 'notify': await deliverSearchPush(env,db);result={ok:true};break;
        default: throw new PublicError('Ruta desconocida.',404);
      }
      return Response.json(result);
    }catch(error){
      if(!(error instanceof PublicError))throw error;
      return Response.json({detail:error.message},{status:error.status});
    }
  }
}

export async function mailbox(env,action,data={},owner){
  const binding=env.SEARCH_MAILBOX;
  if(!binding)throw new PublicError('Falta configurar el buzón SQLite.',503);
  const stub=binding.get(binding.idFromName(env.MP_MODE));
  const response=await stub.fetch('https://internal/mailbox',{method:'POST',body:JSON.stringify({action,data,owner})});
  const result=await response.json();
  if(!response.ok)throw new PublicError(result.detail,response.status);
  return result;
}
