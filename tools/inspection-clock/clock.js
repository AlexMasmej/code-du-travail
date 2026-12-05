export const base = '/repos/AlexMasmej/code-du-travail'
export const issue = base + '/issues/311'
const caches = base + '/actions/caches?ref=refs%2Fheads%2Fmain&key=revue-curseur-v1-&sort=created_at&direction=desc&per_page=1'
const runs = base + '/actions/workflows/review-sweep.yml/runs?branch=main&per_page=100'
const line = /^(Dernier réveil demandé \(UTC\) : )(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?Z)\.$/gm

export function delay(headers, now) {
  const retry=headers.get('retry-after'), reset=headers.get('x-ratelimit-reset')
  return Math.max(now+60, retry ? (/^\d+$/.test(retry) ? now+Number(retry) : Date.parse(retry)/1000||0) : now+300,
    reset && /^\d+$/.test(reset) ? Number(reset) : 0)
}
export function client(token, now, send=fetch) {
  const signal=AbortSignal.timeout(30000)
  return async (path, body) => {
    if (body && path!==issue) throw Error('unexpected write')
    const resp=await send('https://api.github.com'+path,{signal,redirect:'error',
      method:body?'PATCH':'GET', headers:{Authorization:'Bearer '+token,Accept:'application/vnd.github+json','Content-Type':'application/json','User-Agent':'cdt-inspection-clock'},
      body:body?JSON.stringify({body}):undefined})
    if(!resp.ok) throw Object.assign(Error('GitHub HTTP '+resp.status), {
      until:[403,429].includes(resp.status)?delay(resp.headers,now):now+300})
    return resp.json()
  }
}
export async function inspect(gh, now) {
  const data=await gh(caches), c=data.actions_caches?.[0]
  if(data.total_count===0 && data.actions_caches?.length===0) return [0,0]
  const m=/^revue-curseur-v1-\d+-\d+-clock1-(\d{1,10})-(\d{1,10})$/.exec(c?.key)
  if(!m || c.ref!=='refs/heads/main' || !(c.size_in_bytes>0) || Number(m[1])>now+60) throw Error('invalid checkpoint')
  return [Number(m[1]),Number(m[2])]
}
export async function tick(store, gh, now) {
  const prior=await store.read(), state={...prior.value}
  if(state.until>now||state.lock>now)return 'deferred'
  // 50 s function limit. No later invocation can write using this lease.
  let owner=await store.save({...state,lock:now+55}, prior.etag)
  if(!owner)return 'busy'
  let result='unknown'
  const record=async (s)=>{const id=await store.save(s,owner);if(!id)throw Error('lease lost');owner=id}
  try {
    if(!gh) return result='standby'
    const recent=async()=>{
      const [last,retry]=await inspect(gh,now)
      state.last=last
      if(retry>now){state.until=retry;return 'quota'}
      if(last>0 && now-last<300) return 'fresh'
      return null
    }
    let skip=await recent()
    if(skip)return result=skip
    if(state.requested && now-state.requested<300)return result='pending'
    const account=await gh('/user'), repo=await gh(base)
    if(account.id!==26338480 || repo.id!==1483092486 || repo.owner?.id!==account.id || repo.default_branch!=='main')throw Error('invalid binding')
    const i=await gh(issue), matches=[...(i.body||'').matchAll(line)]
    if(i.id!==6804947235||i.number!==311||i.state!=='open'||matches.length!==1)throw Error('invalid issue')
    const ts=Date.parse(matches[0][2])/1000
    if(!Number.isFinite(ts)||ts>now+60)throw Error('invalid timestamp')
    if(now-ts<300)return result='pending'
    for(const status of ['queued','in_progress','waiting','pending','requested']){
      const q=await gh(runs+'&status='+status)
      if(!Array.isArray(q.workflow_runs)||!Number.isInteger(q.total_count))throw Error('invalid runs')
      if(q.total_count>q.workflow_runs.length||q.workflow_runs.some(r=>r.event!=='workflow_run'))return result='pending'
    }
    skip=await recent()
    if(skip)return result=skip
    if((await gh(issue)).body!==i.body)return result='changed'
    state.requested=now
    await record({...state,lock:now+55}) // persist before PATCH even if HTTP outcome is ambiguous
    const body=i.body.replace(line,(_,prefix)=>prefix+new Date(now*1000).toISOString()+'.')
    if((await gh(issue,body)).body!==body)throw Error('unconfirmed')
    return result='signalled'
  } catch(e) {
    state.until=e.until||now+300
    result='failed'
    throw e
  } finally {
    const overdue=!!gh && (state.last===0 || now-state.last>=600)
    if(overdue!==!!state.overdue) console.warn(JSON.stringify({incident:overdue?'overdue':'recovered',last:state.last}))
    await record({...state,overdue,lock:0,at:now,result})
  }
}
