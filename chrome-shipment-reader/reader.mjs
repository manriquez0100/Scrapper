import {API,validPurchaseUrl,validTask,capturePurchase} from './protocol.mjs';
const form=document.querySelector('#pair'),code=document.querySelector('#code'),status=document.querySelector('#status'),disconnect=document.querySelector('#disconnect');
let running=false,generation=0,controller=null,ownedTab=null,token='';
const message=value=>{status.textContent=value;};
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));

async function request(path,body) {
  const response=await fetch(API+path,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+token,...(body?{'Content-Type':'application/json'}:{})},body:body?JSON.stringify(body):undefined,signal:controller.signal,cache:'no-store'});
  if(!response.ok)throw new Error('Local connection unavailable');
  return response.json();
}

async function releaseTab() {
  const id=ownedTab;ownedTab=null;
  if(id!==null)try{await chrome.tabs.remove(id);}catch{}
}

async function read(task) {
  if(task.action==='release'){await releaseTab();return null;}
  if(task.action==='navigate') {
    if(ownedTab!==null){try{await chrome.tabs.get(ownedTab);}catch{ownedTab=null;}}
    if(ownedTab===null)ownedTab=(await chrome.tabs.create({url:task.url,active:false})).id;
    else await chrome.tabs.update(ownedTab,{url:task.url});
    const deadline=Date.now()+35000;
    while(running&&Date.now()<deadline){const tab=await chrome.tabs.get(ownedTab);if(tab.status==='complete')break;await sleep(250);}
  }
  if(ownedTab===null)throw new Error('Reader tab was closed');
  const tab=await chrome.tabs.get(ownedTab);
  // Sign-in may redirect to a different Mercado Libre host, outside our read permission.
  if(!validPurchaseUrl(tab.url,false))return {url:'https://myaccount.mercadolibre.com.mx/login',html:'<input name="user_id">'};
  try {
    const result=await chrome.scripting.executeScript({target:{tabId:ownedTab},func:capturePurchase});
    return result[0].result;
  }catch{return {url:'https://myaccount.mercadolibre.com.mx/login',html:'<input name="user_id">'};}
}

async function connect(value) {
  if(running)return;
  token=value.trim();if(!/^[A-Za-z0-9_-]{40,100}$/.test(token)){message('Revisa el código de conexión del panel vendedor.');return;}
  await chrome.storage.local.set({pairingToken:token});
  running=true;const epoch=++generation;controller=new AbortController();disconnect.disabled=false;
  message('Conectado a tu backend local. Inicia el escaneo desde el panel vendedor.');
  while(running&&epoch===generation) {
    try {
      const {task}=await request('/next');
      if(!task)continue;
      if(!validTask(task))throw new Error('Invalid reader task');
      let result;
      try{result=await read(task);}catch{result={url:validPurchaseUrl(task.url,false)?task.url:'https://myaccount.mercadolibre.com.mx/login',html:'',error:true};}
      if(task.action==='release'){message('Lectura detenida. Tus otras pestañas siguen abiertas.');continue;}
      if(running&&epoch===generation) {
        await request('/result/'+task.id,result);
        message(result.html.includes('name="user_id"')?'Completa el acceso en la pestaña de compras del lector.':'Conectado. El avance de la lectura se muestra en el panel vendedor.');
      }
    }catch{
      if(!running||epoch!==generation)break;
      message('Esperando al backend local en 127.0.0.1:8000. Revisa que esté encendido y que el código coincida.');await sleep(3000);
    }
  }
}

form.addEventListener('submit',event=>{event.preventDefault();void connect(code.value);});
disconnect.addEventListener('click',async()=>{running=false;generation++;controller?.abort();disconnect.disabled=true;await releaseTab();message('Desconectado. Puedes cerrar esta pestaña.');});
const saved=await chrome.storage.local.get('pairingToken');
if(saved.pairingToken){code.value=saved.pairingToken;void connect(saved.pairingToken);}
