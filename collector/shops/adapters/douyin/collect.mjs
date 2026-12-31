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
const day=process.env.BUSINESS_DAY||runYesterday,isHistorical=day!==runYesterday,name=_cfg.name||'',shopId=_cfg.shop_id!==undefined?String(_cfg.shop_id):'',dir=process.env.OUTPUT_DIR||('日报/'+day)
const bitSeq=Number(_cfg.bit_seq||5),bitName=_cfg.bit_name||'抖音',bitApiUrl=_cfg.bit_api_url||'http://127.0.0.1:54345',autoOpen=_cfg.auto_open_window!==false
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
const tabs=async()=>await (await fetch(base+'/json/list')).json()
function call(method,params={}){
 return new Promise((resolve,reject)=>{
 const id=++n,timeout=setTimeout(()=>{pendingCalls.delete(id);reject(Object.assign(Error('浏览器失联'),{stop:true}))},16000)
 pendingCalls.set(id,(r)=>{clearTimeout(timeout);if(r.error)reject(Error('页面不可用'));else resolve(r.result)})
 ws.send(JSON.stringify({id,method,params}))
 })
}
async function evaluate(fn,...args){
 const r=await call('Runtime.evaluate',{expression:'('+fn.toString()+')(...'+JSON.stringify(args)+')',returnByValue:true})
 if(r.exceptionDetails)throw Error('页面结构变化，请核对')
 return r.result.value
}
async function state(){
 const r=await evaluate(n=>{
 const s=document.body?.innerText||''
 return {url:location.origin+location.pathname,blocked:/login\.|\/login\b|passport\.|captcha|punish/.test(location.hostname+location.pathname)||/请完成验证|请拖动滑块|登录失效|访问过于频繁/.test(s.slice(0,500)),shop:s.split('\n').includes(n),title:document.title,size:s.length}
 },name)
 if(r.blocked)stop('需登录、验证或平台提示限流，已停止', EXIT_MANUAL_VERIFY)
 return r
}
async function guard(){
 const risk=netTap?.getRiskSignal()
 if(risk)stop('风控急停：'+risk.reason, EXIT_MANUAL_VERIFY)
 const r=await state()
 if(!r||r.url!==route||!r.shop)stop('店铺或页面身份变化')
 if(now(-1).slice(0,10)!==runYesterday)stop('跨日停止')
}
async function read(fn,...args){await guard();return evaluate(fn,...args)}
const fx='https://fxg.jinritemai.com/ffa/',home=fx+'mshop/homepage/index',compass='https://compass.jinritemai.com/shop'
async function go(url){
 if(route){await guard();await humanWait(1000, 2200)}
 await call('Page.navigate',{url})
 await humanWait(2300, 3600)
 for(let i=0;i<30;i++){
 const r=await state()
 if(r.url.replace(/\/$/,'')===url.replace(/\/$/,'')&&r.size>120){
 if(r.shop){route=r.url;await wait(650);return}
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
 ws.onmessage=e=>{const r=JSON.parse(e.data);if(r.id&&pendingCalls.has(r.id)){const fn=pendingCalls.get(r.id);pendingCalls.delete(r.id);fn(r)}else if(r.method&&netTap){netTap.onEvent(r.method,r.params)}}
 netTap=new CdpNetworkTap(call)
 await netTap.enable()
 try{
   await go(fx+'grs-new/qualification/common-tools')
 }catch(e){
   // First try a single reload in case overnight SPA token expired while browser cookies remain valid
   let recovered = false
   try{
     await call('Page.reload',{ignoreCache:true})
     await humanWait(2200, 3200)
     await go(fx+'grs-new/qualification/common-tools')
     recovered = true
   }catch{}
   if(!recovered){
     let cur = await evaluate(()=>({url:location.href,text:(document.body?.innerText||'').slice(0,500)}))
     if(!/login\.|passport\.|\/login\b/i.test(cur?.url||'') && !/请选择店铺/.test(cur?.text||'')){
       // Currently logged into another Douyin shop under the same multi-shop email; open login/common to switch shop
       await call('Page.navigate',{url:'https://fxg.jinritemai.com/login/common'})
       await humanWait(2200, 3200)
       cur = await evaluate(()=>({url:location.href,text:(document.body?.innerText||'').slice(0,500)}))
     }
     if(/login\.|passport\.|\/login\b/i.test(cur?.url||'') || /请选择店铺/.test(cur?.text||'')){
       const lr = await attemptPasswordLogin(evaluate, 'douyin', _creds, {
         targetShopName: name,
         inputDriver: createCdpInputDriver(call),
       })
       if(lr.status==='ok'){ await go(fx+'grs-new/qualification/common-tools') }
       else if(lr.status==='auth_failed') stop(lr.message, EXIT_AUTH_FAILED)
       else if(lr.status==='needs_manual_login') stop(lr.message, EXIT_MANUAL_LOGIN)
       else stop(lr.message, EXIT_MANUAL_VERIFY)
     } else { throw e }
   }
 }
 if(!shopId){console.log('已核实'+envLabel+' 抖店',name);return}
 for(let i=0;i<16;i++){
 if(await read((sid)=>new RegExp('店铺ID\\s*'+sid+'(?:\\s|$)').test(document.body.innerText), shopId)){console.log('已核实'+envLabel+' 抖店',shopId,name);return}
 await wait(400)
 }
 stop('未核实店铺ID')
}
const slash=day.replaceAll('-','/')
async function ready(fn,msg){
 for(let i=0;i<28;i++){if(await read(fn))return;await wait(500)}
 throw Error(msg)
}
async function pickDay(mode='compass'){
 if(!isHistorical){
  await read(()=>{
   const anchor=[...document.querySelectorAll('*')].find(x=>!x.children.length&&x.innerText?.trim()==='经营数据')
   anchor?.scrollIntoView({block:'center'})
  }).catch(()=>{})
  await ready(()=>[...document.querySelectorAll('*')].some(x=>!x.children.length&&x.innerText?.trim()==='近1天'&&x.getBoundingClientRect().width),'未找到单日筛选')
  netTap?.clear()
  await read(()=>[...document.querySelectorAll('*')].find(x=>!x.children.length&&x.innerText?.trim()==='近1天'&&x.getBoundingClientRect().width).click())
  await wait(2600)
  return
 }
 await ready(()=>Boolean(document.querySelector('.aurora-dorami-date-picker-wrapper')),'未找到罗盘日期选择器')
 netTap?.clear()
 // Trigger aurora-dorami-date-picker onChange for exact single historical day
 const [yy,mm,dd]=day.split('-').map(Number)
 const fired=await read((y,m,d,preferType)=>{
  const w=document.querySelector('.aurora-dorami-date-picker-wrapper')
  if(!w)return null
  const fk=Object.keys(w).find(k=>k.startsWith('__reactFiber'))
  let cur=fk?w[fk]:null
  for(let i=0;i<10&&cur;i++){
   const mp=cur.memoizedProps||{}
   if(mp.onChange&&mp.value?.date?.[0]){
    const dt=mp.value.date[0].year(y).month(m-1).date(d).startOf('day')
    mp.onChange({type:preferType,date:[dt,dt]})
    return dt.format('YYYY-MM-DD')
   }
   cur=cur.return
  }
  return null
 },yy,mm,dd,mode==='product'?'day':'custom')
 assert(fired===day,'未能切换罗盘日期至 '+day)
 await wait(2800)
}
const fix=v=>/^-?$/.test(v??'')?null:v.replace(/[¥,\s]/g,'')
jobs.抖店=[home,async()=>{
 await read(()=>{
  for(const txt of ['我知道了','暂不开启','跳过','取消']){
   const b=[...document.querySelectorAll('button,span,a')].find(x=>!x.children.length&&x.innerText.trim()===txt&&x.getBoundingClientRect().width)
   if(b)b.click()
  }
 }).catch(()=>{})
 await wait(600)
 await pickDay('compass')
 const o=await read(d=>{
 if(!document.body.innerText.includes(d+'-'+d))return null
 return (()=>Object.fromEntries([...document.querySelectorAll('div[class*="compassCard-"]')].map(x=>[x.querySelector('[class*=compassTitle-]')?.innerText.replace(/\n…$/,'').replace(/\n/g,'·').replace('时…','时间'),x.querySelector('[class*=compassVal-]')?.innerText.replace(/[\n¥, ]/g,'')]).filter(r=>r[0])))()
 },slash)
 assert(o&&o.成交金额&&o.结算金额,'昨日经营日期或字段未确认')
 return {经营:Object.fromEntries(Object.entries(o).map(([k,v])=>[k,fix(v.replace('构成',''))]))}
}]
jobs.罗盘=[compass,async()=>{
 await pickDay('compass')
 const txtTop=await read(()=>document.body.innerText)
 const secTop=txtTop.split('查看更多数据')[1]?.split('数据趋势')[0]||''
 await read(()=>[...document.querySelectorAll('*')].find(x=>!x.children.length&&x.innerText==='收支概况')?.scrollIntoView({block:'center'}))
 await wait(2600)
 const txt=await read(()=>document.body.innerText)
 const sec=txt.split('查看更多数据')[1]?.split('数据趋势')[0]||''
 const metrics={
  ...Object.fromEntries([...secTop.matchAll(/(?:^|\n)([^\n]+)\n(?:¥\n)?([\d,.]+万?%?)\n较上周期/g)].map(m=>[m[1],fix(m[2])])),
  ...Object.fromEntries([...sec.matchAll(/(?:^|\n)([^\n]+)\n(?:¥\n)?([\d,.]+万?%?)\n较上周期/g)].map(m=>[m[1],fix(m[2])])),
 }
 // Strictly verify summary_core_index_v3 matches target business day (both T-1 and historical)
 // Prevents 08:00 AM stale "近1天" responses from mislabeling day-before-yesterday as yesterday!
 const netHit=netTap?.findLatest('summary_core_index_v3',(j,entry)=>{
  const u=decodeURIComponent(entry?.url||'')
  return u.includes('begin_date='+slash)&&u.includes('end_date='+slash)
 })
 const anySummaryHit=netTap?.findLatest('summary_core_index_v3')
 if(!netHit&&anySummaryHit){
  const seenDate=decodeURIComponent(anySummaryHit.url||'').match(/begin_date=(\d{4}\/\d\d\/\d\d)/)?.[1]||'未知日期'
  assert(false,'抖音罗盘尚未更新至 '+day+'（当前近1天仍为 '+seenDate+'），待稍后补采')
 }
 const netRow=netHit?.json?.data?.module_data?.homepage_core_index?.compass_general_multi_index_card_value?.data?.[0]
 const fenToYuan=(obj)=>{const v=obj?.index_value?.value;return (v&&v.unit===3&&typeof v.value==='number')?(v.value/100).toFixed(2):null}
 const intVal=(obj)=>{const v=obj?.index_value?.value;return (v&&typeof v.value==='number')?String(Math.round(v.value)):null}
 const c=txt.split('载体分布')[1]?.split('收支概况')[0]||'',b=txt.split('收支概况')[1]?.split('商家体验分')[0]||''
 const split=[...c.matchAll(/(商品卡|直播|短视频|图文)\n\(([\d.]+%)\)\n¥([\d,.]+)/g)].map(m=>({载体:m[1],占比:m[2],金额:fix(m[3])}))
 const other=c.match(/其他成交金额¥([\d,.]+)，占比([\d.]+%)/)
 if(other)split.push({载体:'其他',金额:fix(other[1]),占比:other[2]})
 const fees=Object.fromEntries([...b.matchAll(/([^\n]+)\n¥\n([\d,]+)\n\.\n(\d+)/g)].map(m=>[m[1],fix(m[2]+'.'+m[3])]))
 let netVerified=false
 if(netRow){
  const map={
   支出金额:fenToYuan(netRow.cost_amt),
   '投放消耗（店铺被投）':fenToYuan(netRow.ad_costed_amt),
   '达人佣金（预估口径）':fenToYuan(netRow.real_commission),
   '平台佣金（预估口径）':fenToYuan(netRow.shop_serv_amt),
   成交金额:fenToYuan(netRow.income_amt),
   用户支付金额:fenToYuan(netRow.pay_amt),
   结算金额:fenToYuan(netRow.settlement_amt_pay_time),
   退款金额:fenToYuan(netRow.refund_amt_pay_time),
  }
  for(const [k,v] of Object.entries(map)){if(v!==null){fees[k]=v;netVerified=true}}
  // Backfill core metrics from exact CDP JSON when DOM omits or abbreviates with 万
  if(map.成交金额!==null)metrics.成交金额=map.成交金额
  if(map.用户支付金额!==null)metrics.用户支付金额=map.用户支付金额
  if(map.结算金额!==null)metrics.结算金额=map.结算金额
  if(map.退款金额!==null&&metrics['退款金额（支付时间）']==null)metrics['退款金额（支付时间）']=map.退款金额
  if(metrics.成交订单数==null){const v=intVal(netRow.pay_cnt||netRow.pay_order_cnt);if(v!==null)metrics.成交订单数=v}
  if(metrics.成交人数==null){const v=intVal(netRow.pay_ucnt||netRow.pay_user_cnt);if(v!==null)metrics.成交人数=v}
  if(metrics.商品点击人数==null){const v=intVal(netRow.product_click_ucnt||netRow.click_ucnt);if(v!==null)metrics.商品点击人数=v}
 }
 const ref=fs.existsSync(file('抖店'))?load('抖店').数据.经营:null
 const numVal=(v)=>{if(v==null)return NaN;const s=String(v).replace(/[¥,\s]/g,'');return s.endsWith('万')?Number(s.slice(0,-1))*10000:Number(s)}
 const approxEq=(a,b,rawB)=>{if(!Number.isFinite(a)||!Number.isFinite(b))return false;if(String(rawB||'').includes('万'))return Math.abs(a-b)<=Math.max(100,Math.abs(b)*0.02);return Math.abs(a-b)<0.02}
 if(isHistorical){
  assert(netVerified,'未捕获到目标日 '+day+' 的罗盘网络明细')
 }else if(ref){
  // Once netVerified confirmed exact begin_date/end_date URL match, compare immutable T-1 totals (成交金额/用户支付金额);
  // 结算金额 can shift mid-morning as buyers refund yesterday's orders, and 成交订单数 may be unpinned on custom cards.
  const checkKeys=netVerified?['成交金额','用户支付金额']:['成交订单数','成交金额','用户支付金额','结算金额']
  assert((netVerified||txt.includes('较上周期'))&&checkKeys.every(k=>metrics[k]!=null&&(ref[k]==null||approxEq(numVal(metrics[k]),numVal(ref[k]),ref[k]))),'近1天数据与抖店昨日不符')
 }else{
  assert(netVerified||(txt.includes('较上周期')&&metrics.成交金额!=null),'罗盘近1天核心指标未显示')
 }
 assert(netVerified||(split.length&&fees.支出金额!=null),'收支明细未显示')
 return {经营:metrics,成交载体:split,收支:fees,...(netVerified?{网络校验:'CDP网络JSON已复核'}:{})}
}]
jobs.商品=[compass+'/commodity/product-list',async()=>{
 await pickDay('product')
 let list=[],seen=new Set(),total=-1
 for(let i=0;i<70;i++){
 const a=await read((d,iso,hist)=>{
 const t=document.body.innerText
 const pickerText=document.querySelector('.aurora-dorami-date-picker-wrapper')?.innerText||''
 const dateOk=t.replace(/\s/g,'').includes(d+'-'+d)||(hist&&(pickerText.includes(iso)||pickerText.includes(d)))
 if(!dateOk)return null
 const table=[...document.querySelectorAll('table')].find(x=>x.querySelector('thead')?.innerText.includes('商品信息'))
 if(!table)return null
 const cols=[...table.querySelector('thead tr').cells].map(c=>c.innerText.trim())
 return {cols,rows:[...table.querySelectorAll('tbody tr')].filter(r=>/ID\s*\d{8,}/.test(r.cells[1]?.innerText)).map(r=>[...r.cells].map(c=>c.innerText.trim())),total:Number(t.match(/共\s*(\d+)\s*条/)?.[1])}
 },slash,day,isHistorical)
 assert(a&&a.rows.length&&a.cols.includes('成交金额'),'商品日期、栏目或明细未核实')
 if(i===0)total=a.total
 for(const r of a.rows){
 const id=r[1].match(/ID\s*(\d{8,})/)[1];assert(!seen.has(id),'分页重复，需补采')
 seen.add(id)
 const row={商品ID:id,商品:r[1].split('\n')[0]}
 for(let j=2;j<a.cols.length;j++)if(!['波动拆解','操作',''].includes(a.cols[j]))row[a.cols[j]]=fix(r[j].split('\n')[0])
 list.push(row)
 }
 if(list.length===total)return {明细:list}
 assert(await read(()=>{let e=document.querySelector('li.aurora-pagination-next[aria-disabled=false] button');if(!e)return false;e.click();return true}),'商品数量未对齐')
 await humanWait(2100, 3500)
 }
 throw Error('超出单日翻页上限')
}]
jobs.体验=[fx+'eco/experience-score',async()=>{
 await ready(()=>document.body.innerText.includes('我的总分'),'等待体验分更新')
 const t=await read(()=>document.body.innerText.split('收起导航').at(-1))
 const date=t.match(/更新时间：([\d-]+ [\d:]+)/)?.[1]
 assert(date?.startsWith(day),'体验分无昨日更新快照')
 const a=t.split('体验分诊断')[0]
 const s=Object.fromEntries([...a.matchAll(/(我的总分|商品体验|服务体验|物流体验|加分项|扣分项)\n(?:[\d.]+%权重\n|单独计算[加扣]分\n)?([\d.]+)\n分/g)].map(m=>[m[1],m[2]]))
 const fields=[...t.matchAll(/(商品综合评分|商品品质退货率|平均揽收时长|运单配送时效达成率|商品\/包装破损退货订单率|飞鸽人工会话平响时长|售后平均审核时长|飞鸽人工会话不满意率|平台求助率)\n([\d.]+)\n(分|%|小时|秒)/g)].map(m=>({指标:m[1],数值:m[2],单位:m[3]}))
 assert(s.我的总分,'无总分')
 return {更新时间:date,口径:'近30天滚动考核',评分:s,分项:fields,诊断:t.split('\n').filter(x=>/集中在/.test(x)&&x.length<65)}
}]
jobs.评价=[fx+'maftersale/comment/review-details',async()=>{
 await ready(()=>[...document.querySelectorAll('input[placeholder=开始日期]')].some(x=>x.getBoundingClientRect().width),'未找到日期')
 await read(()=>(()=>{const x=[...document.querySelectorAll('input[placeholder=开始日期]')].find(x=>x.getBoundingClientRect().width);x.focus();for(const t of ['mousedown','mouseup','click'])x.dispatchEvent(new MouseEvent(t,{bubbles:true}))})())
 await wait(500)
 for(let j=0;j<2;j++){
 let ok=false
 for(let tries=0;tries<4;tries++){
  ok=await read(d=>{let e=[...document.querySelectorAll('td.aurora-picker-cell-in-view[title="'+d+'"] .aurora-picker-cell-inner')].find(x=>x.getBoundingClientRect().width);if(!e)return false;e.click();return true},day)
  if(ok)break
  const moved=await read(()=>{const b=[...document.querySelectorAll('.aurora-picker-header-prev-btn')].find(x=>x.getBoundingClientRect().width);if(!b)return false;b.click();return true})
  if(!moved)break
  await wait(350)
 }
 assert(ok,'未找到目标日期 '+day)
 await wait(500)
 }
 for(let i=0;i<2;i++){
 await read(i=>[...document.querySelectorAll('.aurora-picker-input input')].filter(x=>/^\d\d:/.test(x.value))[i].click(),i)
 await wait(480)
 for(let k=0;k<3;k++){
 await read((i,k)=>{const c=[...document.querySelectorAll('ul.aurora-picker-time-panel-column')].filter(x=>x.getBoundingClientRect().width);let a=(i?c.at(k-3):c[k]).querySelectorAll('li');a[i?a.length-1:0].querySelector('div').click()},i,k)
 await wait(300)
 }
 }
 await read(()=>document.querySelector('button.aurora-picker-range-join-ok-btn')?.click());await wait(600)
 const valid=()=>read(d=>[...document.querySelectorAll('input[placeholder*="日期"]')].filter(x=>x.getBoundingClientRect().width).map(x=>x.value).join()===d+' 00:00:00,'+d+' 23:59:59',slash)
 assert(await valid(),'未能确认起止时间，跳过')
 await read(()=>[...document.querySelectorAll('button')].find(x=>x.innerText==='查询').click());await wait(2100)
 assert(await valid(),'评价时间改变')
 const items=[]
 for(let i=0;i<50;i++){
 const a=await read(d=>{
 const s=document.body.innerText.split('导出明细').at(-1)
 const n=s.match(/共(\d+)条/)?.[1]
 const rows=s.split(/订单ID:\s*\d+/).slice(1).map(t=>{
 const m=t.match(/\n(好评|中评|差评)\n(\d{4}\/\d\d\/\d\d \d\d:\d\d:\d\d)/)
 return {时间:m?.[2],等级:m?.[1],商品ID:t.match(/商品ID:\s*(\d+)/)?.[1],规格ID:t.match(/规格ID:\s*(\d+)/)?.[1]}
 })
 return {n,rows,empty:s.includes('暂无数据')}
 },slash)
 assert(a.n!=null&&a.rows.every(r=>r.时间?.startsWith(slash)&&r.商品ID)&&(+a.n||a.empty),'评价结果未确认')
 items.push(...a.rows)
 if(items.length===Number(a.n))return {评价时间:day+' 00:00:00 至 23:59:59',总数:items.length,明细:items}
 assert(await read(()=>{let b=document.querySelector('li.aurora-pagination-next[aria-disabled=false] button');if(!b)return false;b.click();return true}),'评价分页待核')
 await wait(1950)
 }
 throw Error('超出评价翻页上限')
}]
jobs.资金=[home,async()=>{
 if(isHistorical)return {状态:'unavailable',说明:'历史补采跳过实时资金快照',提现记录:[]}
 const info=await read(()=>{
  const el=[...document.querySelectorAll('*')].find(x=>!x.children.length&&(x.innerText||'').trim()==='资金'&&x.getBoundingClientRect().width>0)
  if(!el)return {disabled:true}
  let cur=el
  for(let i=0;i<5&&cur;i++){
   if(/headerDisabled|disabled/i.test(String(cur.className||'')))return {disabled:true}
   cur=cur.parentElement
  }
  return {disabled:false}
 })
 if(info?.disabled){
  return {状态:'no_permission',账户类型:'抖店资金账户',说明:'抖店子账号未开通资金查看权限（需主账号开通只读权限）',采集时间:now(),提现记录:[]}
 }
 // Navigate to Douyin Account Center (non-fatal if restricted or unverified)
 const accUrl='https://fxg.jinritemai.com/ffa/fund-control/account-center'
 await call('Page.navigate',{url:accUrl})
 await humanWait(3200,4500)
 const snap=await evaluate((shopName)=>{
  const full=document.body?.innerText||''
  const txt=full.split('收起导航').pop()||full
  if(/需要实名认证后访问|未进行实名认证/.test(txt)) return {status:'no_permission',note:'抖店子账号未实名认证，被限制访问账户中心'}
  if(/无权限|没有权限|权限不足/.test(txt)) return {status:'no_permission',note:'抖店子账号无账户中心查看权限'}
  if(shopName && !full.includes(shopName)) return {status:'unavailable',note:'账户中心店铺身份未确认'}
  const pick=(re)=>{const m=txt.match(re);return m?Number(m[1].replaceAll(',','')):null}
  const avail=pick(/可提现(?:金额|余额)[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const total=pick(/(?:账户总余额|总金额|账户余额)[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const reserve=pick(/售后预留(?:金额)?[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const frozenRaw=pick(/(?:已冻结金额|冻结金额|冻结款|不可提现)[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const frozen=(reserve!==null||frozenRaw!==null)?Math.round(((reserve||0)+(frozenRaw||0))*100)/100:null
  const pendingSettle=pick(/待结算(?:金额)?[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const baseDep=pick(/基础保证金[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const expDep=pick(/体验保证金[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  const deposit=(baseDep!==null||expDep!==null)?Math.round(((baseDep||0)+(expDep||0))*100)/100:pick(/保证金[^\d\n]{0,12}\n?\s*¥?\s*([\d,.]+)/)
  if(avail===null&&total===null) return {status:'unavailable',note:'抖店账户中心已打开，暂未匹配到余额字段'}
  return {status:'ok',avail,total,frozen,reserve,frozenRaw,pendingSettle,deposit}
 },name)
 route=null
 if(snap.status==='no_permission'){
  return {状态:'no_permission',账户类型:'抖店资金账户',说明:snap.note,采集时间:now(),提现记录:[]}
 }
 if(snap.status!=='ok'){
  return {状态:'unavailable',账户类型:'抖店资金账户',说明:snap.note||'抖店资金暂不可用',采集时间:now(),提现记录:[]}
 }
 // Also collect withdrawal history from /ffa/fund-control/withdraw-record (non-fatal if empty or inaccessible)
 let withdrawals=[]
 try{
  await humanWait(1200,2000)
  await call('Page.navigate',{url:'https://fxg.jinritemai.com/ffa/fund-control/withdraw-record'})
  await humanWait(3200,4500)
  withdrawals=await evaluate(()=>{
   const rows=[]
   const trs=[...document.querySelectorAll('table tbody tr')]
   for(const tr of trs){
    const cells=[...tr.querySelectorAll('td')].map(td=>(td.innerText||'').replace(/\s+/g,' ').trim())
    if(cells.length<5)continue
    const reqAt=cells[0]||''
    const compAt=cells[1]||''
    const refNo=cells[2]||''
    const amt=(cells[3]||'').replace(/[^\d.,-]/g,'')
    const status=cells[4]||''
    const bank=cells[5]||''
    const way=cells[6]||''
    const outBank=cells[8]||''
    if(!/^\d{4}-\d{2}-\d{2}/.test(reqAt)) continue
    rows.push({
     提现请求时间:reqAt,
     提现成功时间:compAt,
     提现请求单号:refNo,
     提现金额:amt,
     提现状态:status,
     资金账户:'聚合支付账户',
     收款账户:bank,
     备注:[way,outBank].filter(Boolean).join(' · '),
    })
   }
   return rows.slice(0,50)
  })
  if(!Array.isArray(withdrawals)) withdrawals=[]
 }catch{withdrawals=[]}
 const noteParts=['抖店账户中心快照']
 if(snap.pendingSettle!=null) noteParts.push('待结算 ¥'+snap.pendingSettle.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}))
 if(snap.reserve!=null&&snap.reserve>0) noteParts.push('售后预留 ¥'+snap.reserve.toLocaleString('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}))
 return {
  状态:'ok',
  账户类型:'抖店资金账户',
  可提现余额:snap.avail,
  账户余额:snap.total,
  冻结金额:snap.frozen,
  提现中金额:0,
  保证金:snap.deposit,
  说明:noteParts.join(' · '),
  采集时间:now(),
  提现记录:withdrawals,
 }
}]


const args=process.argv.slice(2)
const keys=args.length?args:(isHistorical?['罗盘','商品','评价']:Object.keys(jobs))
assert(keys.every(k=>Object.hasOwn(jobs,k)),'未知模块')
fs.mkdirSync(dir,{recursive:true})
const file=k=>dir+'/'+k+'.json'
const load=k=>JSON.parse(fs.readFileSync(file(k)))
function save(k,d){fs.writeFileSync(file(k)+'.tmp',JSON.stringify(d,null,2)+'\n');fs.renameSync(file(k)+'.tmp',file(k))}
const index=fs.existsSync(file('任务'))?load('任务'):{店铺:name,浏览器环境:envLabel,官方店号:shopId,平台:'douyin',业务日:day,开始时间:now(),任务:{}}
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
 if(k!=='资金') await guard()
 if(k==="体验")t.说明.push('按更新日期记录的滚动考核快照，与单日经营分开')
 t.记录=Object.fromEntries(Object.entries(data).map(([k,v])=>[k,Array.isArray(v)?v.length:1]))
 t.状态=t.说明.length?'有待核项':'已读取'
 save(k,{店铺:name,浏览器环境:envLabel,官方店号:shopId,业务日:day,来源:url,采集时间:now(),数据:data})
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

