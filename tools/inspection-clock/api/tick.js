import {get,put,BlobPreconditionFailedError} from '@vercel/blob'
import {tick,client} from '../clock.js'
const key='clock.json'
const store={
 async read(){
   const r=await get(key,{access:'private',useCache:false})
   if(!r)return {value:{},etag:null}
   if(r.statusCode!==200 || !r.blob.etag)throw Error('invalid state')
   return {value:await new Response(r.stream).json(),etag:r.blob.etag}
 },
 async save(value,etag){
   try{
     const r=await put(key,JSON.stringify(value),{access:'private',addRandomSuffix:false,
       allowOverwrite:!!etag,...(etag?{ifMatch:etag}:{})})
     if(!r.etag)throw Error('missing etag')
     return r.etag
   }catch(e){if(e instanceof BlobPreconditionFailedError)return null;throw e}
 }
}
export default async function handler(req,res){
 res.setHeader('Cache-Control','private, no-store')
 const secret=process.env.CRON_SECRET
 if(req.method!=='GET'||!secret||req.headers.authorization!=='Bearer '+secret)return res.status(401).end()
 const now=Math.floor(Date.now()/1000),token=process.env.CDT_CLOCK_GITHUB_TOKEN
 try{
   const result=await tick(store,token?client(token,now):null,now)
   console.log(JSON.stringify({clock:result,at:now}))
   return res.status(200).json({result})
 }catch(e){
   console.error('clock failed',/^GitHub HTTP \d+$/.test(e.message)?e.message:e.name)
   return res.status(503).end()
 }
}
