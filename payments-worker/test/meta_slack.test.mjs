import test from 'node:test';
import assert from 'node:assert/strict';
import {deliverMetaSlack} from '../src/meta_slack.js';

const env={SLACK_META_WEBHOOK_URL:'https://hooks.slack.com/services/T123/B456/secret'};
const event={id:'a'.repeat(64),pageId:'367726907539324',psid:'1000123456789',
  receivedAt:'2026-12-12T00:00:00.000Z',slackStatus:'pending'};

class DB{
  constructor(){this.rows=new Map([[event.id,{...event}]]);}
  async query(_,filter){return [...this.rows.values()].filter(row=>row.slackStatus===filter.fieldFilter.value.stringValue);}
  async change(path,update){
    const id=path.split('/').at(-1),current=this.rows.get(id),change=update(current);
    if(change)this.rows.set(id,{...current,...change});
    return this.rows.get(id);
  }
}

test('new Meta event notifies Slack once with a private conversation link',async()=>{
  const db=new DB(),posts=[];
  const http=async(url,options)=>{posts.push({url,body:JSON.parse(options.body)});return new Response('ok');};
  assert.equal(await deliverMetaSlack(env,db,http),1);
  assert.equal(await deliverMetaSlack(env,db,http),0);
  assert.equal(posts.length,1);
  assert.match(posts[0].body.text,/selected_item_id=1000123456789/);
  assert.doesNotMatch(posts[0].body.text,/Busco|precio|teléfono/i);
  assert.equal(db.rows.get(event.id).slackStatus,'notified');
});

test('Slack error leaves the event pending for the next attempt',async()=>{
  const db=new DB();let calls=0;
  const http=async()=>{calls++;return new Response('error',{status:calls===1?503:200});};
  assert.equal(await deliverMetaSlack(env,db,http),0);
  assert.equal(db.rows.get(event.id).slackStatus,'pending');
  assert.equal(await deliverMetaSlack(env,db,http),1);
  assert.equal(calls,2);
});

test('delivery stays disabled without a configured Slack endpoint',async()=>{
  const db=new DB();
  assert.equal(await deliverMetaSlack({},db,async()=>{throw new Error('unexpected network call');}),0);
  assert.equal(db.rows.get(event.id).slackStatus,'pending');
});
