import test from 'node:test'
import assert from 'node:assert/strict'
import {base,issue,tick,client} from './clock.js'
const t=1796458200
function fixture(){
 let state={},tag=null
 const ctx={last:t-300,retry:0,ref:'refs/heads/main',id:26338480,queue:[],writes:0,body:'Avant\nDernier réveil demandé (UTC) : 2026-12-04T09:00:00.000Z.\nAprès',reads:0}
 ctx.store={async read(){return {etag:tag,value:structuredClone(state)}},async save(s,e){if(tag!==e)return null;state=structuredClone(s);return tag=(tag||0)+1}}
 ctx.gh=async(path,body)=>{
   if(path.includes('/caches')){
    if(++ctx.reads===2&&ctx.race)ctx.last=t
    return {total_count:1,actions_caches:[{key:'revue-curseur-v1-123-1-clock1-'+ctx.last+'-'+ctx.retry,ref:ctx.ref,size_in_bytes:50}]}
   }
   if(path==='/user')return {id:ctx.id}
   if(path===base)return {id:1483092486,owner:{id:26338480},default_branch:'main'}
   if(path===issue){
     if(body){ctx.writes++;if(ctx.lost)throw Error('timeout');ctx.body=body}
     return {id:6804947235,number:311,state:'open',body:ctx.body}
   }
   assert(path.includes('review-sweep.yml/runs'))
   return {total_count:ctx.queue.length,workflow_runs:ctx.queue}
 }
 ctx.at=(time=t)=>tick(ctx.store,ctx.gh,time)
 return ctx
}
test('299s then 300s, preserve body',async()=>{let f=fixture();assert.equal(await f.at(t-1),'fresh');assert.equal(await f.at(),'signalled');assert.equal(f.body,'Avant\nDernier réveil demandé (UTC) : '+new Date(t*1000).toISOString()+'.\nAprès')})
test('overlapping clocks and duplicate minute',async()=>{let f=fixture();await Promise.all([f.at(),f.at()]);assert.equal(await f.at(t+60),'pending');assert.equal(f.writes,1)})
test('lost response is not retried immediately',async()=>{let f=fixture();f.lost=true;await assert.rejects(f.at());await f.at(t+60);assert.equal(f.writes,1)})
test('running inspection blocks, relay alone cannot block',async()=>{let f=fixture();f.queue=[{event:'push'}];assert.equal(await f.at(),'pending');f.queue=[{event:'workflow_run'}];assert.equal(await f.at(),'signalled')})
test('recent traversal after concurrent event',async()=>{let f=fixture();f.race=true;assert.equal(await f.at(),'fresh');assert.equal(f.writes,0)})
test('quota checkpoint suppresses all calls until expiry',async()=>{let f=fixture();f.retry=t+620;assert.equal(await f.at(),'quota');assert.equal(await f.at(t+619),'deferred');assert.equal(f.reads,1);assert.equal(await f.at(t+620),'signalled')})
for(const status of [403,429])test('backoff persists for HTTP '+status,async()=>{let f=fixture(),calls=0;f.gh=client('fake',t,async()=>{calls++;return new Response(null,{status,headers:{'retry-after':'600','x-ratelimit-reset':String(t+800)}})});await assert.rejects(f.at());assert.equal(await f.at(t+799),'deferred');assert.equal(calls,1)})
for(const [field,value] of [['id',45],['ref','refs/pull/1/merge'],['body','modified']])test('reject wrong '+field,async()=>{let f=fixture();f[field]=value;await assert.rejects(f.at());assert.equal(f.writes,0)})
test('standby with no credential',async()=>{let f=fixture();f.gh=null;assert.equal(await f.at(),'standby');assert.equal(f.writes,0)})
test('10 minute incident clears only on recent checkpoint',async()=>{let f=fixture();f.last=t-600;await f.at();assert.equal((await f.store.read()).value.overdue,true);f.last=t;await f.at(t+30);assert.equal((await f.store.read()).value.overdue,false)})
