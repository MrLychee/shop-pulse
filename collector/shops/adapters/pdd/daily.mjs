import {read,check,wait,clickText,nextPage,netTap} from './browser.mjs'
import {jobs,capture,metricsOCR,rows,hash,zip,segment,total} from './jobs.mjs'
export function dateAt(ms=Date.now(),offset=-1){return new Date(ms+28800000+86400000*offset).toISOString().slice(0,10)}
export const daily={}
function dayJob(k,fn){daily[k]=[jobs[k][0],jobs[k][1],fn]}
dayJob('首页',async(emit,warn,day)=>{
 const snap=await read(()=>{
 const full=document.body.innerText
 const t=full.split('实时数据更新时间').at(-1).split('累计趋势图')[0].replaceAll(',','').replace(/\s+/g,' ')
 const a={}
 for(const k of ['成交金额','成交订单数','推广花费','商品访客数','商品浏览量','商品评价数']){
 a[k]=t.match(new RegExp(k+' [0-9.]+ (?:趋势 )?昨日 ([0-9.]+)'))?.[1]??null
 }
 const scores={}
 for(const [k,re] of [
  ['综合体验星级',/综合体验星级[^\d]*([\d.]+)/],
  ['店铺评价分排名',/店铺评价分排名[^\d]*([\d.]+%)/],
  ['服务体验分',/服务体验分[^\d]*([\d.]+)/],
  ['商品体检分',/商品体检分[^\d]*([\d.]+)/],
 ]){
  const m=full.match(re)
  if(m)scores[k]=m[1]
 }
 return {date:t.match(/\d{4}-\d\d-\d\d/)?.[0],a,scores}
 })
 check(dateAt(Date.parse(snap.date+'T00:00:00+08:00'))===day,'首页更新日期不对应昨日')
 const coreKeys=['成交金额','成交订单数','商品访客数','商品浏览量','商品评价数']
 check(coreKeys.every(k=>Boolean(snap.a[k])),'昨日首页核心指标尚未显示')
 if(!snap.a['推广花费'])warn('当前子账号无推广权限，首页推广花费留空')
 emit('昨日经营',snap.a)
 if(Object.keys(snap.scores||{}).length)emit('评分快照',snap.scores)
})
dayJob('售后',async(emit,warn,day)=>{
 if(day!==dateAt()){
  await wait(1400)
  const list=netTap?.findLatest('saleQuality/querySaleQualityList',(j)=>j?.success&&Array.isArray(j?.result))?.json?.result
  const row=Array.isArray(list)?list.find(x=>x?.statDate===day):null
  check(row&&row.sucRfOrdrCnt1d!=null&&row.sucRfOrdrAmt1d!=null,'售后近30日明细中未找到 '+day)
  emit('退款',{成功退款订单数:String(row.sucRfOrdrCnt1d),成功退款金额:String(row.sucRfOrdrAmt1d)})
  return
 }
 const t=await segment('售后考核指标','成功退款率',280)
 check(t.includes('\n'+day.slice(5)+'\n')&&await read(d=>document.body.innerText.includes('统计时间：'+d),day),'退款数据尚未更新到昨日')
 const result=capture(t,['成功退款订单数','成功退款金额'])
 check(Object.values(result).every(Boolean),'昨日退款未显示')
 emit('退款',result)
})
dayJob('经营',async(emit,warn,day)=>{
 const s=await segment('进入客服数据','物流数据',700)
 check(s.includes('统计时间：'+day),'客服汇总未更新到昨日')
 const a=capture(s,['3分钟人工回复率','人工接待人数','平均人工响应时长','询单转化率','客服销售额'])
 check(Object.values(a).some(Boolean),'客服汇总缺失')
 emit('客服汇总',a)
})
dayJob('流量',async(emit,warn,day)=>{
 const s=await segment('进入流量数据','售后数据',650)
 check(s.includes('统计时间：'+day),'流量未更新到昨日')
 const a=capture(s,['店铺访客数','店铺浏览量'])
 check(Object.values(a).every(Boolean),'流量未显示');emit('店铺流量',a)
})
daily.流量[0]=jobs.经营[0];daily.流量[1]=jobs.经营[1]
dayJob('搜索',async(emit,warn,day)=>{
 const s=await segment('数据总览','如何优化搜索流量',480)
 check(s.includes('统计时间：'+day),'搜索日期不符')
 const a=capture(s,['整体商品搜索热度','整体搜索销售指数'])
 check(Object.values(a).every(Boolean),'搜索指数未显示');emit('搜索',a)
})
dayJob('评价',jobs.评价[2])
dayJob('推广',jobs.推广[2])
dayJob('商品经营',jobs.商品经营[2])
dayJob('交易',async(emit,warn,day)=>{
 // Network-first: capture plaintext yesData from PDD's own page XHR when collecting yesterday (zero OCR needed!)
 await wait(1800)
 if(day!==dateAt()){
  netTap?.clear()
  const clicked=await read(()=>{const e=[...document.querySelectorAll('div[class*=date-picker-item-inner]')].find(x=>x.innerText.trim()==='30日'&&x.getBoundingClientRect().width);if(!e)return false;e.click();return true})
  check(clicked,'未找到交易30日栏')
  await wait(2400)
  const tradeList=netTap?.findLatest('mallTrade/queryMallTradeList',(j)=>j?.success&&Array.isArray(j?.result?.dayList))?.json?.result?.dayList
  const row=Array.isArray(tradeList)?tradeList.find(x=>x?.stateDate===day):null
  check(row&&row.payOrdrAmt!=null&&row.payOrdrCnt!=null,'交易30日明细中未找到 '+day)
  const amt=Number(row.payOrdrAmt),buyers=Number(row.payOrdrUsrCnt||0),rto=Number(row.payUvRto||0),uvVal=Number(row.uvCfmVal||0)
  const estUv=rto>0&&buyers>0?Math.round(buyers/rto):(uvVal>0&&amt>0?Math.round(amt/uvVal):null)
  emit('页面识别',{
   成交金额:String(row.payOrdrAmt),
   成交订单数:String(row.payOrdrCnt),
   成交买家数:String(row.payOrdrUsrCnt??''),
   成交转化率:rto>0?(rto*100).toFixed(2)+'%':'',
   客单价:row.payOrdrAup!=null?Number(row.payOrdrAup).toFixed(2):(buyers>0?(amt/buyers).toFixed(2):null),
   平均访客价值:uvVal>0?uvVal.toFixed(2):null,
   估算访客数:estUv!=null?String(estUv):null,
   成功退款金额:row.sucRfOrdrAmt1d!=null?String(row.sucRfOrdrAmt1d):null,
   成功退款订单数:row.sucRfOrdrCnt1d!=null?String(row.sucRfOrdrCnt1d):null,
   来源方式:'CDP网络JSON明文(30日明细)',
  })
  return
 }
 const ov = day === dateAt() ? netTap?.findLatest('queryGoodsPageOverviewForMms', (j) => j?.success && j?.result?.yesData) : null
 const yd = ov?.json?.result?.yesData
 if (yd && yd.payOrdrAmt != null && yd.payOrdrUsrCnt != null) {
  const amt = Number(yd.payOrdrAmt), buyers = Number(yd.payOrdrUsrCnt), uv = Number(yd.guv || 0)
  emit('页面识别', {
   成交买家数: String(yd.payOrdrUsrCnt),
   成交转化率: String(yd.payUvRto ?? ''),
   客单价: buyers > 0 ? (amt / buyers).toFixed(2) : null,
   平均访客价值: uv > 0 ? (amt / uv).toFixed(2) : null,
   成交金额: String(yd.payOrdrAmt),
   成交订单数: String(yd.payOrdrCnt ?? ''),
   商品访客数: String(yd.guv ?? ''),
   商品浏览量: String(yd.gpv ?? ''),
   来源方式: 'CDP网络JSON明文',
  })
  return
 }
 // Fallback to original visual OCR if network payload not captured
 check(await read(()=>{const e=[...document.querySelectorAll('div[class*=date-picker-item-inner]')].find(x=>x.innerText==='昨日'&&x.getBoundingClientRect().width);if(!e)return false;e.click();return true}),'未找到交易昨日栏')
 await wait(2000)
 check(await read(d=>document.body.innerText.split('交易概况').at(-1).split('年度经营情况')[0].includes('统计时间：'+d+'\n'),day),'交易筛选日期不符')
 await metricsOCR(emit,warn,['成交买家数','成交转化率','客单价','成交老买家占比','平均访客价值'])
})
dayJob('活动',async(emit,warn,day)=>{
 const valid=()=>read(d=>{let dates=[...document.querySelectorAll("input")].map(x=>x.value.replaceAll('/','-')).filter(x=>/^20\d\d-/.test(x));return dates.length&&dates.every(x=>x===d)},day)
 check(await valid(),'活动日期不是昨日')
 await jobs.活动[2]((k,v,append)=>{
 if(k==='活动商品')for(const x of v)for(const key of Object.keys(x))if(typeof x[key]==='string')x[key]=x[key].split('\n')[0]
 emit(k,v,append)
 },warn)
 check(await valid(),'活动日期改变')
})
dayJob('进宝',async(emit,warn,day)=>{
 const a=(await rows()).filter(r=>r.length===5&&r[0]===day)
 emit('按成团日预估',a.map(r=>zip(['日期','成交笔数','成交金额','预估支付佣金','预估软件服务费'],r)))
 if(!a.length)warn('当前推广明细无昨日对应行，未按零填充')
})
dayJob('违规',async(emit,warn,day)=>{
 const out=new Map()
 let prev='9999-12-31',done=false
 for(let i=0;i<12;i++){
 const a=(await rows()).filter(r=>r.length===7)
 if(!a.length){check(await total()===0,'未核实通知时间');done=true;break}
 for(const r of a){
 const d=r[2].slice(0,10)
 check(/^\d{4}-\d\d-\d\d$/.test(d)&&d<=prev,'违规通知时间未按倒序排列')
 prev=d
 if(d===day)out.set(hash(r[0]),{违规引用:hash(r[0]),类型:r[1],通知时间:r[2]})
 }
 if(prev<day||!await nextPage()){done=true;break}
 }
 check(done,'超出单日翻页上限')
 emit('昨日通知',[...out.values()])
})
dayJob('粉丝',async(emit,warn,day)=>{
 const s=await segment('粉丝交易数据','近30天趋势图',450)
 check(s.includes('数据更新截止至：'+day)&&await read(()=>[...document.querySelectorAll('*')].some(e=>!e.children.length&&e.innerText==='昨天'&&/checked|selected|active/i.test([e,e.parentElement,e.parentElement.parentElement].map(x=>x.className).join(' ')))),'无法确认粉丝统计为昨天')
 emit('粉丝交易',capture(s,['粉丝订单量','粉丝订单占比','粉丝成交金额']))
})
daily['资金']=['/cashier/finance/balance','资金中心',async(emit,warn,day)=>{
 if(day!==dateAt()){
  warn('历史补采跳过实时资金快照')
  return
 }
 await wait(1200)
 const denied=await read(()=>/暂无权限访问|没有权限访问|权限缺失|无权访问/.test(document.body?.innerText||''))
 if(denied){
  emit('资金概况',{状态:'no_permission',账户类型:'货款账户',说明:'子账号未开通资金中心查看权限'})
  emit('提现记录',[])
  return
 }
 // Optionally expand recent withdrawal list in-place (never navigate away)
 await read(()=>{
  const more=[...document.querySelectorAll('a,button,span,div')].find(x=>!x.children.length&&(x.innerText||'').trim()==='展开更多'&&x.getBoundingClientRect().width>0)
  if(more && !more.closest('a[href]')) more.click()
 }).catch(()=>{})
 await wait(900)
 const snap=await read(()=>{
  const txt=document.body?.innerText||''
  const pickAmt=(re)=>{const m=txt.match(re);return m?m[1].replaceAll(',',''):null}
  const goodsTotal=pickAmt(/货款账户（元）[^\d\n]*\n\s*([\d,.]+)/)
  const goodsAvail=pickAmt(/含可用余额[：:]\s*([\d,.]+)/)
  const mktAvail=pickAmt(/营销账户（元）[\s\S]{0,120}?可提现余额[：:]\s*([\d,.]+)/)
  const shopDep=pickAmt(/店铺保证金（元）\s*\n+\s*([\d,.]+)/)
  const actDep=pickAmt(/活动保证金（元）\s*\n+\s*([\d,.]+)/)
  const restricted=/资金限制中/.test(txt)
  const records=[]
  for(const tr of document.querySelectorAll('table tbody tr')){
   const cells=[...tr.cells].map(c=>(c.innerText||'').replace(/\s+/g,' ').trim())
   if(cells.length>=5 && /^20\d\d-\d\d-\d\d/.test(cells[1])){
    const st=cells[3].replace(/提现进度$/,'').trim()
    records.push({
     资金账户:cells[0],
     创建时间:cells[1],
     提现金额:cells[2].replaceAll(',',''),
     提现状态:st,
     收款账户:cells[4],
    })
   }
  }
  return {goodsTotal,goodsAvail,mktAvail,shopDep,actDep,restricted,records}
 })
 check(snap.goodsTotal!==null||snap.goodsAvail!==null,'未能读取拼多多货款账户余额')
 const totalNum=snap.goodsTotal!=null?Number(snap.goodsTotal):null
 const availNum=snap.goodsAvail!=null?Number(snap.goodsAvail):null
 const frozenNum=(totalNum!=null&&availNum!=null)?Math.max(0,Number((totalNum-availNum).toFixed(2))):null
 const depNum=(snap.shopDep!=null||snap.actDep!=null)?Number(((Number(snap.shopDep||0))+(Number(snap.actDep||0))).toFixed(2)):null
 const noteParts=[]
 if(snap.restricted) noteParts.push('资金限制中')
 if(snap.shopDep!=null||snap.actDep!=null) noteParts.push(`店铺保证金${snap.shopDep||'0'}+活动保证金${snap.actDep||'0'}`)
 emit('资金概况',{
  状态:'ok',
  账户类型:'货款账户',
  可提现余额:availNum,
  账户余额:totalNum,
  冻结金额:frozenNum,
  提现中金额:0,
  保证金:depNum,
  营销可提现:snap.mktAvail!=null?Number(snap.mktAvail):null,
  说明:noteParts.join('；'),
  采集时间:new Date(Date.now()+28800000).toISOString().slice(0,19).replace('T',' '),
 })
 emit('提现记录',snap.records||[])
}]

