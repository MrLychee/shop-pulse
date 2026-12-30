import fs from 'node:fs'
import {setTimeout as wait} from 'node:timers/promises'
import {fileURLToPath} from 'node:url'
import {report} from './report.mjs'
import {openBitProfile, closeBitProfileIfOwned, readStdinCredentials, attemptPasswordLogin, createCdpInputDriver, EXIT_MANUAL_VERIFY, EXIT_AUTH_FAILED, EXIT_MANUAL_LOGIN} from '../../bit_login.mjs'
import {CdpNetworkTap, humanWait} from '../../cdp_network.mjs'
process.chdir(fileURLToPath(new URL('.',import.meta.url)))
process.umask(0o077)
const _cfg = JSON.parse(process.env.SHOP_CONFIG_JSON || '{}')
const _creds = readStdinCredentials()
const now=(offset=0)=>new Date(Date.now()+28800000+offset*86400000).toISOString().slice(0,19).replace('T',' ')
const runYesterday=now(-1).slice(0,10)
const day=process.env.BUSINESS_DAY||runYesterday,isHistorical=day!==runYesterday,name=_cfg.name||'',dir=process.env.OUTPUT_DIR||('日报/'+day)
const bitSeq=Number(_cfg.bit_seq||4),bitName=_cfg.bit_name||'淘宝',bitApiUrl=_cfg.bit_api_url||'http://127.0.0.1:54345',autoOpen=_cfg.auto_open_window!==false
const envLabel='比特'+bitSeq+'号'
const jobs={},assert=(v,msg)=>{if(!v)throw Error(msg)},stop=(msg,code=2)=>{throw Object.assign(Error(msg),{stop:true,code})}
const api=async(path,data={})=>{
 const apiKey=(process.env.BIT_API_KEY||process.env.BITBROWSER_MCP_API_KEY||'').trim()
 const headers=apiKey?{'Content-Type':'application/json','x-api-key':apiKey}:{'Content-Type':'application/json'}
 const r=await (await fetch(bitApiUrl+'/browser/'+path,{method:'POST',headers,body:JSON.stringify(data),signal:AbortSignal.timeout(30000)})).json()
 if(!r.success)stop('比特客户端未登录或本机接口不可用')
 return r.data
}
let base,tab,ws,n=0,route,netTap,openedProfile=null
const pendingCalls=new Map()
const execContexts=new Map()
const tabs=async()=>await (await fetch(base+'/json/list')).json()
function call(method,params={}){
 return new Promise((resolve,reject)=>{
 const id=++n,timeout=setTimeout(()=>{pendingCalls.delete(id);reject(Object.assign(Error('浏览器失联'),{stop:true}))},16000)
 pendingCalls.set(id,(r)=>{clearTimeout(timeout);if(r.error)reject(Error('页面不可用'));else resolve(r.result)})
 ws.send(JSON.stringify({id,method,params}))
 })
}
async function evaluateIn(ctxId,fn,...args){
 const params={expression:'('+fn.toString()+')(...'+JSON.stringify(args)+')',returnByValue:true}
 if(ctxId!=null)params.contextId=ctxId
 const r=await call('Runtime.evaluate',params)
 if(r.exceptionDetails)throw Error('页面结构变化，请核对')
 return r.result.value
}
async function evaluate(fn,...args){return evaluateIn(null,fn,...args)}
const LOGIN_URL_RE = /login\.|loginmyseller\.|havanalogin\.|passport\.|\/login\b/i
async function state(){
 const r=await evaluate(n=>{
 const s=document.body?.innerText||''
 return {url:location.origin+location.pathname,blocked:/login\.|loginmyseller\.|havanalogin\.|passport\.|captcha|punish/i.test(location.hostname+location.pathname)||/请完成验证|请拖动滑块|登录失效|访问过于频繁/.test(s.slice(0,500)),shop:s.split('\n').includes(n),title:document.title,size:s.length}
 },name)
 if(r.blocked)stop('需登录、验证或平台提示限流，已停止', EXIT_MANUAL_VERIFY)
 return r
}
async function guard(){
 const risk=netTap?.getRiskSignal()
 if(risk)stop('风控急停：'+risk.reason, EXIT_MANUAL_VERIFY)
 const r=await state()
 if(!r||r.url!==route||(!r.shop&&!r.url.startsWith('https://qn.taobao.com/microapp/voc-tmall/')&&!r.url.startsWith('https://myseller.taobao.com/home.htm/whale-accountant/')))stop('店铺或页面身份变化')
 if(now(-1).slice(0,10)!==runYesterday)stop('跨日停止')
}
async function read(fn,...args){await guard();return evaluate(fn,...args)}
const home='https://myseller.taobao.com/home.htm/QnworkbenchHome/'
const sy='https://sycm.taobao.com',qn='https://qn.taobao.com/microapp/voc-tmall/'
const capitalUrl='https://myseller.taobao.com/home.htm/whale-accountant/pay/capital/home'
async function go(url){
 if(route){await guard();await humanWait(1000, 2200)}
 await call('Page.navigate',{url})
 await humanWait(2300, 3600)
 const targetPath=url.split(/[?#]/)[0].replace(/\/$/,'')
 for(let i=0;i<15;i++){
 const r=await state()
 if(r.url.replace(/\/$/,'')===targetPath&&r.size>120){
 if(url.startsWith(qn)||url.startsWith('https://myseller.taobao.com/home.htm/whale-accountant/')||r.shop){route=r.url;await wait(650);return}
 }
 await wait(400)
 }
 stop('无法确认商家或目标页面，停止')
}
async function start(){
 const prof=await openBitProfile({bitApiUrl,bitSeq,bitName,autoOpen})
 openedProfile=prof
 base='http://127.0.0.1:'+Number(prof.port)
 tab=await (await fetch(base+'/json/new?about:blank',{method:'PUT'})).json()
 ws=new WebSocket(tab.webSocketDebuggerUrl)
 await new Promise((ok,no)=>{ws.onopen=ok;ws.onerror=no})
 ws.onmessage=e=>{const r=JSON.parse(e.data);if(r.id&&pendingCalls.has(r.id)){const fn=pendingCalls.get(r.id);pendingCalls.delete(r.id);fn(r)}else if(r.method){if(r.method==='Runtime.executionContextCreated'&&r.params?.context)execContexts.set(r.params.context.id,r.params.context);else if(r.method==='Runtime.executionContextDestroyed')execContexts.delete(r.params?.executionContextId);else if(r.method==='Runtime.executionContextsCleared')execContexts.clear();if(netTap)netTap.onEvent(r.method,r.params)}}
 await call('Runtime.enable')
 netTap=new CdpNetworkTap(call)
 await netTap.enable()
 try{
   await go(home)
 }catch(e){
   let recovered = false
   const cur0 = await evaluate(()=>({url:location.href})).catch(()=>({url:''}))
   if(!LOGIN_URL_RE.test(cur0?.url||'')){
     try{
       await call('Page.reload',{ignoreCache:true})
       await humanWait(2200, 3200)
       await go(home)
       recovered = true
     }catch{}
   }
   if(!recovered){
     const cur = await evaluate(()=>({url:location.href})).catch(()=>({url:''}))
     if(LOGIN_URL_RE.test(cur?.url||'')){
       for(let i=0;i<8;i++){
         const hasSub=[...execContexts.values()].some(c=>c.auxData?.isDefault!==false && /havanalogin|mini_login|login\.taobao|login\.tmall/i.test(String(c.origin||c.name||'')))
         if(hasSub)break
         await wait(400)
       }
       const evalLogin = async (fn,...args) => {
         const sub = [...execContexts.values()].reverse().find(c=>c.auxData?.isDefault!==false && /havanalogin|mini_login|login\.taobao|login\.tmall/i.test(String(c.origin||c.name||'')))
         if(sub){try{return await evaluateIn(sub.id,fn,...args)}catch{}}
         return await evaluate(fn,...args)
       }
       const inputDriver = createCdpInputDriver(call, {
         getFrameOffset: async () => {
           const hasSub = [...execContexts.values()].some(c=>c.auxData?.isDefault!==false && /havanalogin|mini_login|login\.taobao|login\.tmall/i.test(String(c.origin||c.name||'')))
           if (!hasSub) return { x: 0, y: 0 }
           return await evaluate(() => {
             const ifr = [...document.querySelectorAll('iframe')].find(f => /havanalogin|mini_login|login\.taobao|login\.tmall/i.test(f.src || ''))
             if (!ifr) return { x: 0, y: 0 }
             const r = ifr.getBoundingClientRect()
             return { x: r.x, y: r.y }
           })
         },
       })
       const lr = await attemptPasswordLogin(evalLogin, 'tmall', _creds, { inputDriver })
       if(lr.status==='ok'){ await go(home) }
       else if(lr.status==='auth_failed') stop(lr.message, EXIT_AUTH_FAILED)
       else if(lr.status==='needs_manual_login') stop(lr.message, EXIT_MANUAL_LOGIN)
       else stop(lr.message, EXIT_MANUAL_VERIFY)
     } else { throw e }
   }
 }
 const titleNow = (await state()).title
 const acceptTaobao = process.env.ALIBABA_ACCEPT_TAOBAO === '1'
 if(titleNow!=='天猫商家中心' && !(acceptTaobao && /淘宝|千牛/.test(titleNow)))stop('不是预期商家中心')
 console.log('已核对'+envLabel+'、天猫商家中心及店名',name)
}
async function setDay(){
 for(let n=0;n<14;n++){
 if(await read(()=>document.body.innerText.includes('统计时间')))break
 await wait(500)
 }
 if(!isHistorical){
 const selected=await read(d=>{
 let s=document.body.innerText
 if(s.match(/统计时间\s+([^\n]+)/)?.[1].trim()===d)return true
 const b=[...document.querySelectorAll('button')].find(x=>x.innerText==='日'&&x.parentElement.innerText.replace(/\s/g,'').includes('实时'))
 if(!b)return false;b.click();return true
 },day)
 assert(selected,'未找到单日选项')
 await wait(1800)
 for(let i=0;i<14;i++){
 if(await read(d=>document.body.innerText.match(/统计时间\s+([^\n]+)/)?.[1].trim()===d,day))break
 await wait(500)
 }
 await dayCheck()
 return
 }
 const pickerIdxs=await read(()=>[...document.querySelectorAll('.oui-date-picker')].map((p,i)=>([...p.querySelectorAll('button')].some(x=>x.innerText.trim()==='日')?i:-1)).filter(i=>i>=0))
 assert(pickerIdxs.length>0,'未找到生意参谋日期选择器')
 for(const idx of pickerIdxs){
 const already=await read((i,d)=>(document.querySelectorAll('.oui-date-picker')[i]?.innerText||'').includes('统计时间 '+d),idx,day)
 if(already)continue
 await read(i=>document.querySelectorAll('.oui-date-picker')[i]?.scrollIntoView({block:'center'}),idx)
 await wait(350)
 const pt=await read(i=>{
 const p=document.querySelectorAll('.oui-date-picker')[i]
 const b=[...p.querySelectorAll('button')].find(x=>x.innerText.trim()==='日')
 if(!b)return null
 b.click()
 const r=b.getBoundingClientRect()
 return {x:r.x+r.width/2,y:r.y+r.height/2}
 },idx)
 assert(pt,'未找到单日按钮')
 await wait(500)
 await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:pt.x,y:pt.y})
 await wait(700)
 let clicked=false
 for(let tries=0;tries<4;tries++){
 clicked=await read(d=>{
 const td=[...document.querySelectorAll('table.oui-dt-calendar-date td[data-role="date"][data-value="'+d+'"]')].find(x=>x.getBoundingClientRect().width>0)
 if(!td)return false
 td.click();return true
 },day)
 if(clicked)break
 const moved=await read(()=>{
 const prev=[...document.querySelectorAll('.oui-dt-calendar-prev-month-btn, .oui-dt-calendar-header a, .oui-dt-calendar-header button')].find(x=>x.getBoundingClientRect().width>0&&(/prev/i.test(x.className)||x.innerText.trim()==='<'))
 if(!prev)return false
 prev.click();return true
 })
 if(!moved)break
 await wait(450)
 }
 assert(clicked,'日历中未找到目标日期 '+day)
 await wait(1600)
 }
 for(let i=0;i<14;i++){
 if(await read(d=>document.body.innerText.match(/统计时间\s+([^\n]+)/)?.[1].trim()===d,day))break
 await wait(500)
 }
 await dayCheck()
}
async function dayCheck(){
 assert(await read(d=>document.body.innerText.match(/统计时间\s+([^\n]+)/)?.[1].trim()===d,day),'日期不符，跳过')
}
const overview=(day,shopName)=>{let s=document.body.innerText;if(!s.includes(shopName)||!s.includes('数据概览\n统计时间 '+day+'\n'))return null;let a=s.split('全部指标\n')[1].split('本店同行')[0].split('\n'),m={};for(let [i,k] of a.entries())if(/[\u4e00-\u9fff]/.test(k)&&!k.includes('较上周')&&/^[0-9,.\-%]+$/.test(a[i+1]||''))m[k]=a[i+1]==='-'?null:a[i+1].replaceAll(',','');let b=s.split('统计时间 '+day+'\n日周月\n增长因子')[1]?.split('广告投放详情')[0].split('\n')||[],g={};for(const k of ['广告引导成交金额','直播成交金额','新品成交金额','会员成交金额','总推广花费','点击量','总ROI'])if(b.includes(k))g[k]=b[b.indexOf(k)+1].replaceAll(',','');return {日期:day,数据概览:m,增长因子:g}}
jobs.千牛=[home,async()=>{
 for(let i=0;i<20;i++){
 if(await read(()=>[...document.links].filter(l=>l.hostname==='sycm.taobao.com'&&l.innerText.includes('昨日')).length>=8))break
 await wait(500)
 }
 const acceptTaobao = process.env.ALIBABA_ACCEPT_TAOBAO === '1'
 const data=await read((shopName, allowTb)=>{let s=document.body.innerText;const okTitle=document.title==="天猫商家中心"||(allowTb&&/淘宝|千牛/.test(document.title));if(!s.includes(shopName)||!okTitle)return null;return {店铺:shopName,商家中心:document.title,页面更新时间:s.match(/数据更新时间：([^\n]+)/)?.[1],昨日:Object.fromEntries([...document.links].filter(l=>l.hostname==='sycm.taobao.com'&&l.innerText.includes('昨日')).map(x=>[x.innerText.split('\n')[0],x.innerText.split('昨日').pop().replaceAll(',','')]))}},name,acceptTaobao)
 assert(data?.页面更新时间?.startsWith(now().slice(0,10))&&Object.keys(data.昨日).length>=8,'首页昨日栏缺失')
 return {昨日经营:data.昨日}
}]
jobs.生意参谋=[sy+'/portal/home.htm',async()=>{
 await setDay()
 const d=await read(overview,day,name)
 // Enrich with exact plaintext JSON from SYCM's own growth factor API when captured for this business day
 const gfJson = netTap?.findLatest('/portal/board/grow/factor/overview.json', (j) => {
  const ts = j?.content?.data?.self?.statDate?.value
  return typeof ts === 'number' && new Date(ts + 28800000).toISOString().slice(0, 10) === day
 })?.json?.content?.data?.self
 if (d && gfJson) {
  d.增长因子 = d.增长因子 || {}
  if (gfJson.totalPromoSpend?.value != null) d.增长因子.总推广花费 = Number(gfJson.totalPromoSpend.value).toFixed(2)
  if (gfJson.clicks?.value != null) d.增长因子.点击量 = String(Math.round(Number(gfJson.clicks.value)))
  if (gfJson.tROI?.value != null) d.增长因子.总ROI = Number(gfJson.tROI.value).toFixed(2)
  const adAmt = gfJson.newPortalAdPayAmt?.value ?? gfJson.portalAdPayAmt?.value
  if (adAmt != null) d.增长因子.广告引导成交金额 = Number(adAmt).toFixed(2)
  d.网络校验 = 'CDP网络JSON已复核'
 }
 assert(d?.数据概览?.支付金额&&d.增长因子.总推广花费,'未取到昨日经营或广告指标')
 return d
}]
jobs.商品排行=[sy+'/cc/item_rank',async()=>{
 await setDay()
 const items=[],seen=new Set()
 for(let page=1;page<=80;page++){
 await dayCheck()
 const a=await read(()=>{
 const t=[...document.querySelectorAll('table')].find(t=>t.querySelector('thead')?.innerText.includes('主商品ID'))
 if(!t)return null
 const labels=[...t.querySelectorAll('thead th')].map(x=>x.innerText.trim())
 const next=document.querySelector('li.ant-pagination-next')
 const current=document.querySelector('li.ant-pagination-item-active')
 return {labels,page:current?.innerText||'1',more:next?.getAttribute('aria-disabled')==='false',rows:[...t.querySelectorAll('tbody tr')].filter(t=>t.cells[0].innerText.includes('ID:')).map(r=>[...r.cells].map(c=>c.innerText.trim()))}
 })
 assert(a&&Number(a.page)===page&&a.rows.length>0&&a.labels.includes('支付金额'),'商品页码或列未确认')
 for(const r of a.rows){
 let id=r[0].match(/ID:\s*(\d+)/)?.[1];assert(id&&!seen.has(id),'商品ID缺失或重复')
 seen.add(id)
 const item={商品ID:id,商品:r[0].split('\n')[0]}
 for(let i=1;i<a.labels.length;i++){
 const k=a.labels[i];if(!k||k==='操作')continue
 const v=r[i]?.split('\n')[0].replaceAll(',','');item[k]=v&&v!=='-'?v:null
 }
 items.push(item)
 }
 if(!a.more)return {明细:items}
 await read(()=>document.querySelector('li.ant-pagination-next a').click());await humanWait(2000, 3400)
 }
 throw Error('超出单日页数上限')
}]
function selectMetrics(s,names){
 const a=s.split('\n').map(x=>x.trim())
 return Object.fromEntries(names.map(k=>{let i=a.indexOf(k);const v=i>=0?a[i+1]:null;return [k,v&&/^[0-9,.\-%]+$/.test(v)&&v!=='-'?v.replaceAll(',',''):null]}))
}
jobs.流量=[sy+'/flow/monitor/overview',async()=>{
 await setDay()
 const t=await read(()=>document.body.innerText.split('所有终端').at(-1).split('配置事件')[0])
 const m=selectMetrics(t,['访客数','浏览量','跳失率','人均浏览量','平均停留时长','老访客数','新访客数','关注店铺人数','直播间访客数','短视频访客数','图文访客数','店铺页访客数'])
 assert(m.访客数,'流量未显示');return {店铺:m}
}]
jobs.客户=[sy+'/cc/customer/overview',async()=>{
 await dayCheck()
 let s=await read(()=>document.body.innerText.split('店铺客户资产')[0])
 const a=['客户新访','未购客户回访','已购客户回访'].map((k,i)=>{
 let t=s.split('\n'+k+'\n')[1]||''
 const buyer=['新访成交','回访成交','老客复购'][i]
 return {人群:k,访问:t.split('\n')[0].replaceAll(',',''),成交:selectMetrics(t,[buyer])[buyer],...selectMetrics(t,['支付转化率','支付金额占比','客单价'])}
 })
 assert(a.every(x=>x.成交&&x.访问),'客户分组缺失')
 return {人群:a}
}]
jobs.客服=[sy+'/qos/service/core_monitor/new',async()=>{
 await dayCheck()
 const t=await read(()=>document.body.innerText.split('全店情况').at(-1).split('服务运营建议')[0])
 const a=selectMetrics(t,['咨询率','咨询人数','接待人数','客服销售额','客服销售人数','询单转化率','客户满意率','3分钟人工响应率','客服挽单成功率','客服挽单成功金额','售后3日FCR'])
 assert(a.咨询人数,'客服汇总缺失')
 return {全店汇总:a,延迟统计:[...t.matchAll(/([^\n]+)\n延迟统计/g)].map(m=>m[1])}
}]


jobs.体验=[qn+'serverReport',async()=>{
 await wait(1400)
 const a=await read(d=>{
 const t=document.body.innerText
 if(![...document.querySelectorAll('input')].some(x=>x.value===d)||!t.includes('指标表现\n更新时间：\n'+d))return null
 return {更新日:d,真实体验分:t.match(/真实体验分\n([\d.]+)\n/)?.[1],分项:[...t.matchAll(/([^\n]{2,26})\n（权重([\d.]+%)）\n([^\n]+)/g)].map(m=>({名称:m[1],权重:m[2],值:m[3]}))}
 },day)
 assert(a?.真实体验分&&a.分项.length>=3,'体验分无对应更新日');return a
}]
jobs.DSR=[qn+'evaluation',async()=>{
 await wait(1200)
 const d=await read(day=>{
 const s=document.body.innerText.split('店铺新增 DSR').at(-1).split('商品新增 DSR')[0]
 const r=s.split(day)[1]?.match(/[\d.]+\([^)]*\)/g)?.slice(0,3)
 if(!s.includes(day)||r?.length!==3)return null
 return {描述:r[0],物流:r[1],服务:r[2]}
 },day)
 assert(d,'昨日新增DSR无有效记录');return {当日新增:d}
}]
jobs.主评=[qn+'evaluation/evaluationManagement',async()=>{
 await wait(1100)
 await read(()=>{let x=document.querySelector('input[placeholder="Start date"]');x.focus();for(const type of ['mousedown','mouseup','click'])x.dispatchEvent(new MouseEvent(type,{bubbles:true}))})
 for(let i=0;i<2;i++){
 await wait(500)
 let ok=false
 for(let tries=0;tries<4;tries++){
 ok=await read(d=>{const e=document.querySelector('td.ant-picker-cell-in-view[title="'+d+'"] .ant-picker-cell-inner');if(!e)return false;e.click();return true},day)
 if(ok)break
 const moved=await read(()=>{const b=document.querySelector('.ant-picker-header-prev-btn');if(!b)return false;b.click();return true})
 if(!moved)break
 await wait(350)
 }
 assert(ok,'评价日期不可用')
 }
 await wait(1300)
 await read(()=>[...document.querySelectorAll('label')].find(x=>x.innerText==='有内容'&&x.querySelector('input')?.checked)?.click())
 await wait(1800)
 const items=[]
 for(let i=0;i<50;i++){
 const d=await read(d=>{
 const t=document.body.innerText
 const dates=['Start date','End date'].map(k=>document.querySelector('input[placeholder="'+k+'"]')?.value)
 const box=[...document.querySelectorAll('label')].find(x=>x.innerText==='有内容')
 if(!dates.every(x=>x===d)||!box||box.querySelector('input')?.checked)return null
 const items=[...document.querySelectorAll('td.evaluation')].map(e=>{
 const line=e.innerText,product=e.parentElement.querySelector('td.product').innerText.split('\n').filter(Boolean)
 const dt=line.match(/【主评】(20\d\d-\d\d-\d\d \d\d:\d\d:\d\d)/)?.[1]
 const msg=line.split('\n').slice(1).join(' ').replace(/(?:\d[ -]?){7,}|[\w.+-]+@[\w.-]+/g,'[隐去]').slice(0,400)
 const rowText=e.parentElement?.innerText||''
 const stars=e.parentElement?.querySelectorAll('.ant-rate-star-full,[class*="star-full"]').length||0
 const level=stars>0?stars:(/差评|负面/.test(rowText)?1:/中评/.test(rowText)?3:/好评/.test(rowText)?5:null)
 return {时间:dt,商品ID:product.find(x=>x.includes('ID'))?.match(/\d{5,}/)?.[0],商品:product[0],规格:product.slice(2).join(' '),评价:msg.includes('没有填写评论')?null:msg,星级:level}
 })
 return {items,count:Number(t.match(/共\s*(\d+)\s*条/)?.[1]??(t.includes('没有找到相关内容')?0:-1)),pending:t.match(/昨日待处理负面主评\((\d+)\)/)?.[1]??null}
 },day)
 assert(d&&d.items.every(x=>x.时间?.startsWith(day)&&x.商品ID),'评价日期或商品未确认')
 items.push(...d.items)
 if(items.length===d.count)return {昨日待处理负面主评:d.pending,明细:items}
 assert(await read(()=>{let a=document.querySelector('li.ant-pagination-next:not(.ant-pagination-disabled)');if(!a)return false;a.click();return true}),'主评数未核对')
 await wait(1800)
 }
 throw Error('主评超出翻页上限')
}]
jobs.资金=[capitalUrl,async()=>{
 if(isHistorical)return {状态:'unavailable',说明:'历史补采跳过实时资金快照',提现记录:[]}
 for(let i=0;i<12;i++){
  const ready=await read(()=>/聚合结算账户|权限申请|无该页面的查看权限|资金账户/.test(document.body?.innerText||''))
  if(ready)break
  await wait(450)
 }
 const snap=await read(()=>{
  const txt=document.body?.innerText||''
  if(/权限申请|无该页面的查看权限|您无该页面的查看权限|没有权限/.test(txt)){
   return {denied:true}
  }
  const pickAfter=(label,scope)=>{
   const re=new RegExp(label+'\\s*\\n+\\s*([\\d,.]+)')
   const m=(scope||txt).match(re)
   return m?m[1].replaceAll(',',''):null
  }
  const aggSec=txt.split('聚合结算账户')[1]?.split('保证金账户')[0]||txt
  const depSec=txt.split('保证金账户')[1]?.split('推广业务账户')[0]||''
  return {
   denied:false,
   accountBalance:pickAfter('账户余额\\(元\\)',aggSec),
   withdrawable:pickAfter('可提现余额\\(元\\)',aggSec),
   withdrawing:pickAfter('提现中\\(元\\)',aggSec),
   frozen:pickAfter('冻结金额\\(元\\)',aggSec),
   deposit:pickAfter('可用余额\\(元\\)',depSec)||pickAfter('总金额\\(元\\)',depSec),
  }
 })
 if(snap.denied){
  return {状态:'no_permission',账户类型:'聚合结算账户',说明:'子账号未开通财务-资金管理查看权限',采集时间:now(),提现记录:[]}
 }
 assert(snap.withdrawable!==null||snap.accountBalance!==null,'未能读取千牛聚合结算账户余额')
 let records=[]
 try{
  const clicked=await read(()=>{
   const btn=[...document.querySelectorAll('button,a,span')].find(x=>(x.innerText||'').trim()==='提现记录'&&x.getBoundingClientRect().width>0)
   if(!btn)return false
   btn.click()
   return true
  })
  if(clicked){
   await wait(2400)
   records=await read(()=>{
    const out=[]
    for(const tr of document.querySelectorAll('table tbody tr')){
     const cells=[...tr.cells].map(c=>(c.innerText||'').replace(/\s+/g,' ').trim())
     if(cells.length>=5 && /^20\d\d-\d\d-\d\d/.test(cells[0])){
      out.push({
       提现请求时间:cells[0],
       提现请求单号:cells[1],
       提现金额:cells[2].replaceAll(',',''),
       提现状态:cells[3],
       提现成功时间:cells[4]&&cells[4]!=='-'&&cells[4]!=='_'?cells[4]:'',
       收款账户:cells[7]||cells[cells.length-1]||'',
       备注:cells[5]&&cells[5]!=='_'?cells[5]:'',
      })
     }
    }
    return out
   })
  }
 }catch{}
 return {
  状态:'ok',
  账户类型:'聚合结算账户',
  可提现余额:snap.withdrawable!=null?Number(snap.withdrawable):null,
  账户余额:snap.accountBalance!=null?Number(snap.accountBalance):null,
  冻结金额:snap.frozen!=null?Number(snap.frozen):null,
  提现中金额:snap.withdrawing!=null?Number(snap.withdrawing):null,
  保证金:snap.deposit!=null?Number(snap.deposit):null,
  说明:'千牛聚合结算账户（不含支付宝余额）',
  采集时间:now(),
  提现记录:records,
 }
}]
const args=process.argv.slice(2)
const keys=args.length?args:(isHistorical?['生意参谋','商品排行','流量','主评']:Object.keys(jobs))
assert(keys.every(k=>Object.hasOwn(jobs,k)),'未知模块')
fs.mkdirSync(dir,{recursive:true})
const file=k=>dir+'/'+k+'.json'
const load=k=>JSON.parse(fs.readFileSync(file(k)))
function save(k,d){fs.writeFileSync(file(k)+'.tmp',JSON.stringify(d,null,2)+'\n');fs.renameSync(file(k)+'.tmp',file(k))}
const index=fs.existsSync(file('任务'))?load('任务'):{店铺:name,浏览器环境:envLabel,官方店号:null,平台:'tmall',业务日:day,开始时间:now(),任务:{}}
assert(index.业务日===day&&index.店铺===name,'归档日期或店铺不符')
const forceCollect=process.env.FORCE_COLLECT==='1'||process.env.FORCE_COLLECT==='true'
const todo=keys.filter(k=>forceCollect||!index.任务[k]?.完成||!fs.existsSync(file(k)))
if(!todo.length){console.log('昨日已采，不再访问商家后台');report(dir);process.exit()}
const lockFile=dir+'/.running'
fs.writeFileSync(lockFile,String(process.pid),{flag:'wx'})
process.on('exit',()=>fs.rmSync(lockFile,{force:true}))
process.on('SIGINT',()=>process.exit(130))
try{
 delete index.中止
 await start()
 for(const k of todo){
 const [url,fn]=jobs[k]
 const t={入口:url,开始:now(),说明:[],记录:{}}
 try{
 if(route!==url)await go(url)
 const data=await fn()
 await guard()
 if(k==='客服'&&data.延迟统计.length)t.说明.push('延迟统计的项目留空')
 if(k==='体验')t.说明.push('以昨日更新的滚动考核分快照为准，与当日新增DSR分开')
 if(k==='主评')t.说明.push('负面主评为待处理数量，不代表昨日全部差评')
 t.记录=Object.fromEntries(Object.entries(data).map(([k,v])=>[k,Array.isArray(v)?v.length:1]))
 t.状态=t.说明.length?'有待核项':'已读取'
 save(k,{店铺:name,浏览器环境:envLabel,官方店号:null,业务日:day,来源:url,采集时间:now(),数据:data})
 t.完成=true
 }catch(e){t.说明.push(e.message);t.状态='待补采';if(e.stop && k!=='资金')throw e}
 finally{t.结束=now();index.任务[k]=t;save('任务',index);console.log(k,t.状态,t.记录,t.说明.join(' '))}
 await wait(700)
 }
}catch(e){index.中止=e.message;console.error(e.message);process.exitCode=e.code||2}
finally{
 ws?.close()
 if(tab&&route)try{const u=(await tabs()).find(x=>x.id===tab.id)?.url;if(u?.split(/[?#]/)[0]===route)await fetch(base+'/json/close/'+tab.id)}catch{}
 await closeBitProfileIfOwned({bitApiUrl,profile:openedProfile})
 index.结束时间=now();save('任务',index);report(dir)
}

