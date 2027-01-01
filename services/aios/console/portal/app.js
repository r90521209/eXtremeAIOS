// ===== 共用核心（兩端一致）=====
// ---- 事件委派（XAIOS-314）：頁面 CSP 禁止行內指令碼，所以標籤上不寫 onclick／onchange 等屬性。----
// 標籤只帶 data-act（click）或 data-act-<事件>（change、dragover、dragleave、drop）加 data-args（JSON 陣列）；
// 檔案最後的一個監聽器依 ACT 表執行。新頁面加動作時：在 ACT 登記函式，標籤用 A('名稱',參數…) 產生屬性。
const AE=s=>String(s).replace(/&/g,'&amp;').replace(/"/g,'&quot;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
function AC(ev,name,...a){return `data-act${ev=='click'?'':'-'+ev}="${name}"${a.length?` data-args="${AE(JSON.stringify(a))}"`:''}`}
function A(name,...a){return AC('click',name,...a)}
const $=s=>document.querySelector(s);const pad=(n,w=4)=>String(n).padStart(w,'0');
const N0=v=>v==null||isNaN(v)?'—':Math.round(v).toLocaleString('en-US');
const ts=()=>{const d=new Date();return d.getFullYear()+'-'+pad(d.getMonth()+1,2)+'-'+pad(d.getDate(),2)+' '+d.toTimeString().slice(0,8)};
const TODAY=new Date(BASE_DAY+'T00:00:00'); // 基準日由 /portal/today.js 提供（主控台本次啟動的當地日期）
// ---- 原型的日期一律由基準日推算。原型的「今天」是 2026-12-27：PD／MD 保持和它相差的天數；PM／ME 是帳務用的月份與月底。----
const PD=s=>{const [y,m,d]=s.split('-');return fd(addD(TODAY,Math.round((Date.UTC(y,m-1,d)-Date.UTC(2026,11,27))/864e5)))};
const MD=s=>PD('2026-'+s).slice(5);
const PM=n=>fd(new Date(TODAY.getFullYear(),TODAY.getMonth()+n,1)).slice(0,7);
const ME=n=>fd(new Date(TODAY.getFullYear(),TODAY.getMonth()+n+1,0));
const DSPAN=(a,b)=>{const x=PD(a),y=PD(b);return x+'～'+(x.slice(0,7)==y.slice(0,7)?y.slice(8):y)};
const fd=d=>d.getFullYear()+'-'+pad(d.getMonth()+1,2)+'-'+pad(d.getDate(),2);const addM=(d,m)=>{const x=new Date(d);x.setMonth(x.getMonth()+m);return x};const addD=(d,n)=>{const x=new Date(d);x.setDate(x.getDate()+n);return x};
// ---- 語言：中文全中文、英文全英文（畫面、資訊框、提示訊息一律翻譯）----
let LANG='zh',EN_KEYS=null;
function enKeys(){if(!EN_KEYS)EN_KEYS=Object.keys(EN).filter(k=>/[\u3400-\u9fff\uff00-\uffef（）、，：；「」【】○～→←×・…]/.test(k)).sort((a,b)=>b.length-a.length);return EN_KEYS}
function tr(s){if(LANG!='en'||!s||!/[\u3400-\u9fff\uff00-\uffef]/.test(s))return s;const t=s.trim();if(EN[t]!=null)return s.replace(t,EN[t]);let o=s;for(const [re,rep] of ENRX)o=o.replace(re,rep);for(const k of enKeys())if(o.includes(k))o=o.split(k).join(EN[k]);return o.replace(/　/g,' ').replace(/[（]/g,' (').replace(/[）]/g,') ').replace(/[，、]/g,', ').replace(/[：]/g,': ').replace(/[；]/g,'; ').replace(/[。]/g,'. ').replace(/[「」]/g,'"').replace(/～/g,'–').replace(/＋/g,' + ').replace(/｜/g,' | ').replace(/＝/g,' = ').replace(/／/g,' / ').replace(/  +/g,' ')}
function trDom(root){if(LANG!='en'||!root)return;const w=document.createTreeWalker(root,NodeFilter.SHOW_TEXT);let n;while(n=w.nextNode()){if(n.parentNode&&(/SCRIPT|STYLE/.test(n.parentNode.nodeName)||n.parentNode.closest('[data-real]')))continue;const v=tr(n.nodeValue);if(v!==n.nodeValue)n.nodeValue=v}root.querySelectorAll('[title],[placeholder],[aria-label],input[value],option').forEach(e=>{if(e.closest('[data-real]'))return;for(const a of ['title','placeholder','aria-label'])if(e.getAttribute(a))e.setAttribute(a,tr(e.getAttribute(a)));if(e.type=='button'||e.type=='submit'||((e.type=='text'||!e.getAttribute('type'))&&e.tagName=='INPUT'))e.value=tr(e.value)})}
const _alert=window.alert.bind(window),_confirm=window.confirm.bind(window);window.alert=m=>_alert(tr(String(m)));window.confirm=m=>_confirm(tr(String(m)));
function toggleLang(){LANG=LANG=='zh'?'en':'zh';document.documentElement.lang=LANG=='zh'?'zh-Hant':'en';$('#lb').textContent=LANG=='zh'?'English':'中文';fillRoles();$('#role').value=role;render();trDom($('#drawer'));trDom($('#modal'))}
function paint(){trDom($('header'));trDom($('#nav'));trDom($('#main'));trDom($('#side'))}
const TITLES={};function langTitle(id){document.title=tr(SIDE_NAME+'｜'+(TITLES[id]||''))}
// ---- 資訊框（彈窗）與右側說明視窗（可返回、點中間畫面即關閉）----
function info(k){return `<span class="ii" role="button" tabindex="0" title="說明" ${A('showInfoStop',k)}>i</span>`}
function showInfo(k){openM(`<button class="x" ${A('closeM')} aria-label="關閉">✕</button><h3>${k}</h3><div>${INFO[k]||GLOSS[k]||'—'}</div>`)}
const RO_TAG='<span class="chip">唯讀</span>';
let DST=[];
function drawShow(){const h=DST[DST.length-1];$('#drawer').innerHTML=`<div class="dbar"><span>${DST.length>1?'<button class="btn s" '+A('dBack')+'>← 返回</button>':''}<span class="muted">說明視窗${DST.length>1?'｜第 '+DST.length+' 層':''}</span></span><button class="x" ${A('closeD')} aria-label="關閉">✕</button></div>`+h;$('#drawer').classList.add('on');trDom($('#drawer'))}
function drawer(h){DST=[h];drawShow()}
function dPush(h){DST.push(h);drawShow()}
function dBack(){if(DST.length>1){DST.pop();drawShow()}}
function closeD(){$('#drawer').classList.remove('on');DST=[]}
function openM(h){$('#modal').innerHTML='<div class="box">'+h+'</div>';$('#modal').classList.add('on');trDom($('#modal'))}
function closeM(){$('#modal').classList.remove('on')}
// 說明視窗內的欄位表格：點選欄位進入次頁細部說明
function dtbl(rows){return `<table><thead><tr><th>欄位</th><th>內容</th></tr></thead><tbody>${rows.map(r=>`<tr class="dr" ${A('dField')} title="點選看細部說明"><td>${r[0]}</td><td>${r[1]}</td></tr>`).join('')}</tbody></table><div class="muted">點選任一欄位可看細部說明。</div>`}
function glossOf(k){k=String(k).replace(/<[^>]+>/g,'').trim();if(GLOSS[k])return GLOSS[k];for(const g of Object.keys(GLOSS).sort((a,b)=>b.length-a.length))if(k.includes(g))return GLOSS[g];return null}
function dField(tr_){const f=tr_.children[0].innerHTML,v=tr_.children[1].innerHTML,fk=tr_.children[0].textContent,vk=tr_.children[1].textContent;const g=glossOf(fk),gv=glossOf(vk);
 dPush(`<h3>${f}</h3><div class="card"><b>目前內容：</b>${v}</div><h4>欄位說明</h4><div class="gl">${g||'此欄位記錄本筆資料的「'+fk+'」，由系統依來源資料與規則自動帶入，異動皆寫入稽核軌跡。'}</div>${gv&&gv!==g?`<h4>內容說明</h4><div class="gl">${gv}</div>`:''}<h4>資料治理</h4><ul><li>資料來源：系統自動帶入或由權責人員維護，留存來源與時間戳。</li><li>可見範圍：依角色權限顯示；敏感資料（例如個別薪酬、完整銀行帳號）不顯示或限時顯示。</li><li>異動軌跡：任何變更都記錄操作人、時間、原值與新值。</li></ul>`)}
function viewRow(tr_){if(event&&event.target.closest('button,input,select,a,label,.red,.ii'))return;const tb=tr_.closest('table'),ths=[...tb.querySelectorAll('th')].map(t=>t.innerHTML),ctx=tb.dataset.ctx;
 drawer(`<h3>明細 ${RO_TAG}</h3>`+dtbl([...tr_.children].map((td,i)=>[ths[i]||'',td.innerHTML]))+(ctx&&CTX[ctx]?`<h4>這張表的用途</h4><div class="gl">${CTX[ctx]}</div>`:'')+`<h4>欄位定義</h4><ul>${ths.map(h=>{const g=glossOf(h.replace(/<[^>]+>/g,''));return g?`<li><b>${h}</b>：${g}</li>`:''}).join('')}</ul>`)}
function help(a,b){return `<div class="help"><b>用途：</b>${a}${b?`<br><b>操作：</b>${b}`:''}</div>`}
function tbl(h,rows,click,numCols,ctx){numCols=numCols||[];const R=rows.length?rows:[['<span class="muted">無資料</span>',...h.slice(1).map(()=>'')]];
 return `<table${ctx?` data-ctx="${ctx}"`:''}><thead><tr>${h.map((x,i)=>`<th${numCols.includes(i)?' class="n"':''}>${x}</th>`).join('')}</tr></thead><tbody>${R.map((r,i)=>`<tr class="cl${r.tot?' tot':''}" ${click&&rows.length&&click(i)?click(i):A('viewRow')}>${r.map((c,j)=>`<td${numCols.includes(j)?' class="n"':''}>${c}</td>`).join('')}</tr>`).join('')}</tbody></table>`}
// ---- 流程方框：點選開啟詳細說明 ----
const HRE=/核准|簽署|簽認|決議|審議|人工|客戶確認|驗收|獨立驗證|董事長|審核/;
function flowHTML(names,cur,o={}){const all=names.map(x=>Array.isArray(x)?x[0]:x);return `<div class="flow">${names.map((x,i)=>{const [n,who,h]=Array.isArray(x)?x:[x,'',HRE.test(x)?'H':'A'];const H=h=='H';let cls='',st;
 if(i<cur||o.done){cls='done';st='✔ 已執行'}else if(i==cur){if(o.stuck){cls=o.esc?'esc':'stuck';st='⚠ '+(o.esc?'已升級':'卡住／逾時')+' <u>處理 ›</u>'}else if(o.warn){cls='warn';st='◔ 即將逾時'}else if(o.hum===i||H){cls='hum';st='👤 待人類核准'}else{cls='run';st='⏳ 執行中'}}else st='○ 尚未開始';
 const clk=i==cur&&o.stuck?A('stkOpen',o.stuck):A('viewStep',n,st.replace(/<[^>]+>/g,''),H?1:0,who||'',all[i+1]||'（流程結束）',all[i-1]||'（流程開始）',i+1,names.length);
 return `<div class="st ${cls}" role="button" tabindex="0" ${clk}><b>${i+1}. ${H?'👤':'🤖'} ${n}</b>${who?`<small>${who}</small>`:''}<small>${st}</small></div>`}).join('')}</div>`}
function stepDesc(n,H){if(STEPD[n])return STEPD[n];const k=Object.keys(STEPK).find(r=>new RegExp(r).test(n));return (k?STEPK[k]:'')+(H?'本步驟屬人類確認點：AI 已完成資料準備與檢核並附上建議，核准人檢視證據後決定核准或退回；未核准不會執行下一步。':'本步驟由負責的 AI Agent 依企業規則與政策自動執行，執行前經 AI Control Tower 檢核身分、權限與風險，執行結果與證據自動留存。')}
function viewStep(n,st,H,who,nx,pv,i,tot){drawer(`<h3>${i}. ${H?'👤':'🤖'} ${n} ${RO_TAG}</h3>`+dtbl([['步驟',i+' / '+tot+'：'+n],['執行者',H?'👤 人類確認／核准'+(who?'（'+who+'）':''):'🤖 AI Agent 自動執行'+(who?'（'+who+'）':'')],['目前狀態',st],['前一步',pv],['下一步',nx],['控制',H?'核准與執行分開；核准紀錄含核准人、時間、理由':'經 AI Control Tower 授權（身分、政策、風險、權限）'],['證據','Trace & Evidence 自動留存，依版本保存（最低 5 年）'],['逾時處理','超過 SLA 轉紅色；1×、2×、3× SLA 逐級提醒、通知主管、升級高階主管']])+`<h4>作業說明</h4><div class="gl">${stepDesc(n,H)}</div><h4>本步驟的 L4 任務標準欄位</h4><div class="muted">${L4F.join('、')}；另含 ${L4T.slice(0,6).join('、')} 等技術欄位。</div>`)}
function viewStage(n,s,d){drawer(`<h3>${n} ${RO_TAG}</h3>`+dtbl([['項目',n],['目前值',s||'—'],['說明',d||'—'],['資料來源','系統即時彙總（含 AI 監控）'],['證據','Trace／Evidence 已留存（Evidence Manager）']])+`<h4>指標說明</h4><div class="gl">${glossOf(n)||'本指標由系統依即時資料自動彙總；點選相關頁面可下鑽到明細與來源。'}</div>`)}
// ---- 延遲警示與逐級升級 ----
function escLv(r){return r>=3?3:r>=2?2:r>=1?1:0}
const ESCN=['—','第 1 級：提醒負責人','第 2 級：通知直屬主管','第 3 級：升級高階主管'];
function stkGet(id){return stkList().find(x=>x.id==id)}
function red(id,txt){const s=stkGet(id);if(!s)return txt||'';return `<span class="red" role="button" tabindex="0" ${A('stkOpenStop',id)}>⚠ ${txt||s.m}</span>${s.esc?' <span class="chip e">已升級</span>':''}`}
function stkOpen(id){const s=stkGet(id);if(!s)return;openM(`<button class="x" ${A('closeM')} aria-label="關閉">✕</button><h3 class="red">⚠ 延遲警示：${s.k}</h3>`+tbl(['項目','內容'],[['狀況',s.m],['卡住的人員／AI',s.who],['處理介面',s.fix],['升級狀態',s.lv?ESCN[s.lv]:'—'],['通知','已同步通知負責人'+(s.lv>=2?'及其主管':'')+'（Mail Agent＋系統待辦）']])+(s.can?`<button class="btn" ${A('closeThen',...s.go)}>前往處理介面 →</button>`:`<div class="banner w">您沒有處理權限；已可檢視，請通知負責人。</div>`)+`<button class="btn s" ${A('nudge',id)}>提醒負責人</button><button class="btn s" ${A('closeM')}>關閉</button>`)}
function nudge(id){alert('已以 Mail Agent 寄出提醒，並寫入軌跡。');closeM()}
function stkBanner(list){const l=list||stkList().filter(x=>x.can!==false);if(!l.length)return '';return `<div class="banner r"><b>⚠ 延遲警示（${l.length}）</b>${l.map(x=>`<div>${red(x.id,x.k+'：'+x.m)}</div>`).join('')}</div>`}
function fixBox(id,btn){const s=stkGet(id);if(!s)return '';return `<div class="banner ${s.esc?'esc':'r'}"><b>⚠ ${s.k}</b>：${s.m}<br>卡住：${s.who}${s.lv?'｜'+ESCN[s.lv]:''}<br>${btn||''}</div>`}
// ---- 導覽 ----
let NC={},NAVCACHE=[];function navOpenFor(p){for(const s of NAVCACHE)if(s.items.some(it=>it[0]==p))NC[s.key]=1}
function navRender(secs,cur){NAVCACHE=secs;$('#nav').innerHTML=`<div class="navall"><button type="button" class="btn s" ${A('navAll')}>全部展開</button><button type="button" class="btn s" ${A('navNone')}>全部收合</button></div>`+secs.map(s=>`<div class="sec"><div class="sh" role="button" tabindex="0" ${A('navToggle',s.key)}><span>${NC[s.key]?'▾':'▸'} ${s.t}</span>${s.alert?`<span class="alert">⚠${s.alert}</span>`:''}</div>${NC[s.key]?(s.d?`<div class="sd">${s.d}</div>`:'')+s.items.map(it=>it[0]=='sg'?`<div class="sg">${it[1]}</div>`:`<div class="it ${it[0]==cur?'on':''}" role="button" tabindex="0" ${A('go',it[0])}>${it[1]}${it[2]||''}</div>`).join(''):''}</div>`).join('');
 for(const s of secs)for(const it of s.items)if(it[0]!='sg')TITLES[it[0]]=String(it[1]).replace(/<[^>]+>/g,'')}
document.addEventListener('keydown',e=>{if(e.key=='Enter'&&e.target.matches('[role=button]'))e.target.click();if(e.key=='Escape'){closeM();closeD()}});
// 點中間畫面即關閉右側說明視窗（若點的是可開啟說明的項目，會改開新的說明）
document.addEventListener('DOMContentLoaded',()=>{$('#main').addEventListener('click',()=>{if($('#drawer').classList.contains('on'))closeD()},true)});
// ---- AI Control Tower、Assurance、Autonomy ----
const CHAIN=['Request Intake','Identity Verification','Context Assembly','Policy Evaluation','Risk Assessment',['Decision & Approval','','H'],'Execution Planning','Action Gateway','Execution Verification','Trace & Evidence','Monitoring & Exception','Recovery & Improvement'];
const ASM=['AI Evaluation','AI Testing','AI Risk Assessment','AI Impact Assessment','AI Simulation',['AI Certification','','H'],'AI Evidence','AI Monitoring'];
const AUTOF=['Autonomy Assessment','Assurance Result','Risk Assessment','Policy Check',['Authority Approval','','H'],'Capability Grant','Monitoring'];
// ---- 角色合併 ----
let MERGE={},MPEND=null,MHIST=[];
const mergedTo=r=>Object.keys(MERGE).find(h=>MERGE[h].includes(r));
const effRoles=r=>[r,...(MERGE[r]||[])];
function mergePage(){const cand=MCAND.filter(r=>!NOMERGE.includes(r));
 return `<h2>角色合併設定 ${info('角色合併')}</h2>`+help('預設全部專任。合併為高風險，需經 AI 職務分離檢核及核准；合併後兼任者自動取得被合併角色的頁面、待辦與核准。','選擇兼任者與被合併角色 → AI 檢核 → 提出申請 → 核准 → 生效；可撤銷。')+
 (MADMIN.includes(role)?`<div class="card"><label>兼任者 <select id="mh">${cand.map(r=>`<option value="${r}">${RN0[r]}</option>`).join('')}</select></label> <label>被合併角色 <select id="mm">${cand.filter(r=>!HELDNO.includes(r)).map(r=>`<option value="${r}">${RN0[r]}</option>`).join('')}</select></label> <button class="btn" ${A('mPropose')}>AI 檢核並提出</button></div>`:`<div class="banner w">僅限 ${MADMIN.map(r=>RN0[r]).join('、')} 可設定</div>`)+
 (MPEND?`<div class="card ai"><b>待核准：</b>${RN0[MPEND.h]} 兼 ${RN0[MPEND.m]}<br>🤖 AI 檢核（AI 建議）：${MPEND.chk}<br>${flowHTML(['提出申請','AI 職務分離檢核',['核准','','H'],'生效','寫入軌跡'],2)}${MADMIN.includes(role)?`<button class="btn" ${A('mApply')}>👤 核准並生效</button><button class="btn s" ${A('mReject')}>駁回</button>`:''}</div>`:'')+
 tbl(['兼任者','被合併角色','風險','操作'],Object.entries(MERGE).flatMap(([h,ms])=>ms.map(m=>[RN0[h],RN0[m],'<span class="chip r">高風險（兼任）</span>',MADMIN.includes(role)?`<button class="btn s" ${A('mUndo',h,m)}>撤銷</button>`:'—'])))+
 `<h3>合併規則</h3>`+tbl(['規則','內容'],MRULES)+`<h3>合併紀錄</h3>`+tbl(['時間','操作人','事件'],MHIST)}
function mPropose(){const h=$('#mh').value,m=$('#mm').value;if(h==m)return alert('兼任者與被合併角色不可相同');if(mergedTo(h))return alert(RN0[h]+' 已被合併，不可再兼任他人');if(mergedTo(m))return alert(RN0[m]+' 已被合併');
 const w=SODW.filter(([a,b])=>(effRoles(h).includes(a)&&b==m)||(effRoles(h).includes(b)&&a==m));MPEND={h,m,chk:w.length?'⚠ 職務分離衝突：'+w.map(x=>RN0[x[0]]+'／'+RN0[x[1]]).join('、')+'，如仍合併須補償控制（獨立覆核）':'未發現職務分離衝突；仍列為高風險兼任'};render()}
function mApply(){const {h,m}=MPEND;(MERGE[h]=MERGE[h]||[]).push(m);MHIST.unshift([ts(),RN0[role],'核准 '+RN0[h]+' 兼 '+RN0[m]]);MPEND=null;render()}
function mUndo(h,m){MERGE[h]=MERGE[h].filter(x=>x!=m);if(!MERGE[h].length)delete MERGE[h];MHIST.unshift([ts(),RN0[role],'撤銷 '+RN0[h]+' 兼 '+RN0[m]]);render()}
function indep(chain,excl){const bad=new Set();for(const r of excl){bad.add(r);(MERGE[r]||[]).forEach(x=>bad.add(x));const t=mergedTo(r);if(t)bad.add(t)}for(const r of chain){const holder=mergedTo(r)||r;if(!bad.has(r)&&!bad.has(holder)&&!(MERGE[holder]||[]).some(x=>bad.has(x)))return {role:holder,via:'順位 '+RN0[r]}}return null}

// ===== 共用資料：33 項企業流程、分級、L4 欄位、欄位與步驟說明 =====
const GROUPS={A:'A. 企業策略與市場管理',B:'B. 企業核心營運',C:'C. 企業資源與管理',D:'D. 企業治理、風險與永續',E:'E. 企業創新與持續改善'};
const PR={
'P-A01':['企業策略管理','ESM','Enterprise Strategy Management','A',['蒐集內外部環境資料','分析市場及競爭環境','確認企業願景及策略','設定年度目標及 KPI','制定資源與預算','策略核准','分解部門目標','執行追蹤','績效檢討及策略調整']],
'P-A02':['市場與商業開發','MBD','Market & Business Development','A',['市場資料蒐集','市場區隔','競爭分析','商機辨識','商機評估','客戶接觸','商機建檔','商機追蹤','商機轉換']],
'P-A03':['行銷與銷售管理','M&S','Marketing & Sales Management','A',['行銷策略','行銷活動','潛在客戶取得','Lead 評分','商機建立','需求確認','方案及報價準備','銷售預測','訂單移交 O2C']],
'P-A04':['產品與服務生命週期管理','PLM','Product & Service Lifecycle Management','A',['市場需求分析','產品構想','產品評估','產品規格','商業模式及定價','開發與驗證','產品上市','產品績效監控','改版或退市']],
'P-A05':['客戶關係管理','CRM','Customer Relationship Management','A',['客戶建檔','客戶資料驗證','客戶分級','客戶需求分析','客戶互動','客戶滿意度評估','客戶風險分析','客戶維繫','客戶價值分析']],
'P-B01':['訂單至收款','O2C','Order-to-Cash','B',['客戶詢問及報價承接','合約審查','訂單接收','訂單驗證','信用及價格審核','訂單核准','庫存及產能檢查','履約安排（生產或服務）','出貨或服務交付','交付確認','開票','收入認列','應收帳款管理','收款及核銷','對帳','營收報告']],
'P-B02':['採購至付款','P2P','Procure-to-Pay','B',['需求提出','請購建立','預算及權限檢查','請購核准','詢價及比價','供應商決選','採購合約（需要時）','採購訂單','採購核准','收貨','品質檢驗','發票驗證','三方比對','應付帳款','付款提案','付款人工核准','付款執行及核銷','銀行對帳']],
'P-B03':['供應鏈管理（含需求與供應計畫）','SCM','Supply Chain Management','B',['供應鏈策略及資料建立','供應商評估','需求資料蒐集及需求預測','需求計畫','供應計畫','供應能力及產能評估','供需平衡與計畫協調','採購及供應執行監控','供應鏈風險及績效分析']],
'P-B05':['生產計畫與製造','PPM','Production Planning & Manufacturing','B',['生產需求接收','生產計畫','物料需求計算','產能及設備檢查','生產排程','工單建立及核准','領料及備料','製造執行','製程監控','品質檢驗','完工入庫','成本及績效分析']],
'P-B06':['庫存管理','INV','Inventory Management','B',['庫存主檔','庫存需求計畫','收貨入庫','庫存異動','庫存調撥','安全庫存監控','批號及效期管理','循環盤點','差異調整核准','呆滯及報廢管理']],
'P-B07':['倉儲管理','WHM','Warehouse Management','B',['收貨通知','到貨確認','收貨檢驗','上架及儲位分配','庫存定位','揀貨','包裝','出庫覆核','出庫交接','倉儲績效分析']],
'P-B08':['物流與配送管理','LDM','Logistics & Distribution Management','B',['配送需求接收','運輸計畫','承運商選擇','路線及成本計算','車輛及人員調度','裝載及出車','運輸追蹤','異常處理','交貨確認','運費核對']],
'P-B09':['品質管理','QM','Quality Management','B',['品質政策及標準','品質計畫','進料檢驗','製程或服務品質檢驗','成品或交付驗收','不合格品處理','原因分析','矯正及預防措施','品質績效監控']],
'P-B10':['客戶服務與售後管理','CSA','Customer Service & After-sales','B',['服務請求接收','案件分類','優先級評估','責任指派','問題診斷','處理及解決','客戶確認','案件結案','滿意度調查','服務改善']],
'P-B11':['退貨與逆向物流','RRL','Returns & Reverse Logistics','B',['退貨申請','退貨資格驗證','退貨核准','退貨運輸安排','退貨收貨','品質檢查','退款／換貨／維修／回收或報廢決策','庫存及財務調整','案件結案']],
'P-C01':['財務與永續資訊整合報導','R2R','Record-to-Report','C',['F 線 財務報導（19 步）','S 線 永續報導（11 步）','I 線 整合報導（7 步）','R 線 法定報告編製（8 步）']],
'P-C02':['人力資源全生命週期','H2R','Hire-to-Retire','C',['人力需求','招募計畫','人才招募','面試及評估','任用核准','到職及權限設定','薪酬及考勤','績效管理','訓練發展','異動管理','離職及權限撤銷']],
'P-C03':['資產全生命週期管理','A2R','Asset Lifecycle Management','C',['資產需求','資產採購','資產驗收','資產建檔','資產編碼及配置','使用與維護','折舊及減損','資產盤點','資產移轉','資產處分']],
'P-C04':['專案管理','PJM','Project Management','C',['專案構想','專案評估','專案立案','範圍及目標設定','預算及資源配置','排程','執行','進度及成本監控','變更管理','驗收','結案及效益評估']],
'P-C05':['資訊科技服務管理','ITSM','IT Service Management','C',['服務需求','服務分類','服務請求及事件受理','優先級判斷','事件處理','問題根因分析','變更管理','發布及部署','服務驗證','服務績效及改善']],
'P-C06':['數據與資訊管理','D2D','Data & Information Management','C',['資料來源盤點','資料取得','資料分類','資料品質檢查','資料標準化','主檔管理','資料整合','資料權限管理','資料分析','決策資訊提供','資料生命週期管理']],
'P-C07':['營運設施管理','F2O','Facilities & Operations Management','C',['設施建檔','設施需求','設施規劃及配置','日常巡檢','維護保養','故障報修','能源及空間管理','安全檢查','設施改善或汰換']],
'P-D01':['公司治理','CG','Corporate Governance','D',['治理架構建立','董事會及委員會規劃','議案徵集','資料準備','會議審議及決議','決議事項分派','執行追蹤','治理績效評估','法定資訊揭露']],
'P-D02':['企業風險管理','ERM','Enterprise Risk Management','D',['企業目標辨識','風險辨識','風險分類','風險評估','風險排序','風險應對','控制措施設定','風險監控','風險報告','風險檢討']],
'P-D03':['法律與法規遵循','LRC','Legal & Regulatory Compliance','D',['法規蒐集','法規辨識','適用性判斷','法遵義務建檔','責任分派','差距評估','改善措施','持續監控','法遵報告及證據保存']],
'P-D04':['內部控制與內部稽核','ICA','Internal Control & Internal Audit','D',['流程盤點','風險辨識','控制設計','控制規則建立','控制執行','持續監控','控制測試','稽核計畫','稽核執行','缺失改善','追蹤及結案']],
'P-D05':['資訊安全與資安治理','CSG','Cybersecurity Governance','D',['資訊資產盤點','資產分類','威脅及弱點評估','安全政策','身分及存取管理','防護與監控','異常偵測','資安事件應變','復原','稽核及改善']],
'P-D06':['永續與 ESG 管理','ESG','Sustainability & ESG Management','D',['永續策略','重大議題分析','永續目標','資料來源及責任人設定','溫室氣體盤查','能源、水、廢棄物及社會數據蒐集','供應鏈 ESG 評估','績效計算','資料驗證','移交 R2R S 線揭露','改善追蹤']],
'P-D07':['營運持續與企業韌性','BCR','Business Continuity & Resilience','D',['關鍵營運辨識','營運衝擊分析','風險情境評估','復原目標設定','持續營運計畫','備援資源配置','演練及測試','事件啟動','應變及復原','復原驗證及改善']],
'P-E01':['研發管理','R&D','Research & Development','E',['研發需求','研發立案','可行性評估','設計及規格','原型及開發','測試','驗證','核准發布','移交生產或服務交付','上市後追蹤']],
'P-E02':['工程變更管理','ECM','Engineering Change Management','E',['變更需求','變更申請','影響分析','成本及風險評估','變更核准','設計及規格更新','測試及驗證','版本發布','舊版管制','變更結案']],
'P-E03':['知識與組織學習管理','K2L','Knowledge & Organizational Learning','E',['知識來源蒐集','知識分類','知識審核','知識建檔','權限設定','知識發布','檢索及應用','經驗回饋','知識更新及淘汰']],
'P-E04':['營運流程改善','P2E','Process Excellence & Continuous Improvement','E',['績效監測','改善機會辨識','問題分析','改善方案設計','效益及風險評估','改善核准','執行','效果驗證','標準化','持續監控']]};
const PCLASS={'P-C01':'XL','P-B01':'CX','P-B02':'CX','P-B03':'CX','P-B05':'CX','P-C02':'CX','P-D04':'CX','P-D06':'CX'};
const pClass=k=>PCLASS[k]||'GN';const PCN={XL:'特大型',CX:'複雜',GN:'一般'};
const PIND={'P-B03':'MFG／WHL／RET／LOG／AGR','P-B05':'MFG／AGR','P-B06':'MFG／WHL／RET／LOG／AGR／HOS','P-B07':'MFG／WHL／RET／LOG／AGR','P-B08':'MFG／WHL／RET／LOG／AGR','P-B09':'MFG／CON／HLT／HOS／AGR','P-B11':'MFG／WHL／RET／LOG','P-C07':'MFG／LOG／CON／HLT／HOS／AGR','P-E01':'MFG／TEC／HLT／AGR','P-E02':'MFG／CON／TEC'};
const pInd=k=>PIND[k]?'產業專屬（'+PIND[k]+'）':'共通';
const L4F=['任務識別碼','觸發條件','輸入資料','前置條件','執行邏輯','業務規則','輸出結果','責任 Agent','控制規則','例外處理','執行證據','完成條件'];
const L4T=['Task Version','Parent Process ID','Process Instance ID','Correlation ID','Idempotency Key','SLA','Retry Policy','Timeout','Dependency ID','Data Classification','Policy Version','Approval Reference','Autonomy Level','Human Approval Point','Evidence Retention'];
// 欄位說明（點選欄位時在右側視窗顯示）
const GLOSS={
'狀態':'目前處理階段。綠＝已完成、藍＝執行中、紫＝待人類核准、黃＝即將逾時、紅＝卡住或逾時、深紅＝已升級、灰＝尚未開始。狀態由系統依事件自動更新，不可手動改寫。',
'流程':'企業流程代碼與簡稱，例如 P-B01 O2C。流程代碼為永久編號，整併後的舊編號（如 P-B04）保留不再使用，避免工程文件與資料庫重新編號。',
'名稱':'項目的正式中文名稱，與流程架構、合約附表及工程規格一致。',
'分級':'流程的複雜度等級：一般、複雜（12 步以上、涉及資金收付、個人敏感資料、多個子流程或法定申報任一項）、特大型（R2R 四條工作線）。分級影響導入工作量與 AI 控制深度。',
'產業適用':'「共通」表示各產業皆適用；「產業專屬」表示主要適用括號內的產業代碼（MFG 製造、WHL 批發、RET 零售、LOG 物流、CON 營建、TEC 科技、PRO 專業服務、HLT 醫療、HOS 旅宿餐飲、AGR 農業食品）。',
'版本':'精簡、標準、完整三個版本功能相同，差別在控制深度、AI 自主上限、證據保存年限、備援與支援時段。平台核心的版本為其他項目版本的上限。',
'租戶':'客戶在平台上的獨立執行環境代碼（TEN-xxx）。不同租戶的資料、知識、Agent、權限、政策與執行環境完全隔離。',
'客戶':'簽約或洽談中的客戶企業；客戶編號 CUS-xxx 於建檔時配發。',
'等級':'事件或項目的等級。支援事件分 P1 重大、P2 嚴重、P3 一般、P4 諮詢，決定回應時間與通知方式。',
'嚴重度':'整合錯誤的影響程度（High／Medium／Low），決定通知對象與處理優先順序。',
'來源':'資料或案件的來源，例如客戶通報、AI 監控主動建案、Mail Agent 自動收件或系統產生。',
'內容':'本筆資料的摘要內容；完整內容可由相關頁面下鑽檢視。',
'回應時間':'依事件等級的合約回應時間：P1 30 分鐘、P2 2 小時、P3 1 個工作天、P4 2 個工作天。瑞智內部以 50% 為目標。',
'時間用量':'已用掉的回應時間比例。50% 提醒負責工程師、75% 提醒技術主管、100% 通知服務經理並標示紅色。',
'工程師':'受指派處理本案件的瑞智工程師；指派、轉派與回應時間都寫入軌跡。',
'責任歸屬':'事件原因判定：平台本身造成者由瑞智依 SLA 負責；客戶端原因（客戶 ERP、資料或設定）依支援方案處理。',
'時間':'事件發生或紀錄寫入的時間戳（系統時間），不可修改。',
'操作人':'執行本動作的人員或 AI；兼任時顯示當職角色。',
'事件':'寫入稽核軌跡的動作內容。',
'Agent':'執行任務的 AI Agent。每個 Agent 有身分、角色、能力、工具、權限與版本，所有動作受 AI Control Tower 控制。',
'類型':'項目的分類，用於篩選與統計。',
'認證':'AI Assurance 8 模組（評估、測試、風險、影響、模擬、認證、證據、監控）的結果；未通過不得推送到客戶環境。',
'回歸測試':'新版本上線前，對客戶的客製設定重新測試，確認既有功能不受影響。',
'項目':'本列所描述的對象或指標。',
'結果':'檢核或測試的結論；未通過者會阻擋後續動作。',
'範圍':'授權或處理的資料範圍；採最小必要原則，不含業務資料與憑證。',
'轉接程式':'把特定 ERP 的 API 轉換成 MINDNEX 共用資料標準的程式；新增轉接程式不需修改核心流程。',
'連接器':'Universal ERP Connector 的版本；負責連線、驗證、對應、同步與錯誤處理。',
'錯誤碼':'ERP 或連接器回傳的標準錯誤代碼，用於自動分類與根因分析。',
'Idempotency Key':'冪等鍵：每筆同步交易的唯一鍵值。重試或重放時 ERP 以同一鍵值辨識，不會重複建立付款、發票或分錄。',
'Correlation':'資料串連編號：把單據、交易、ERP 同步、分錄與證據串在一起，可前後追溯。',
'發票':'瑞智開立給客戶的發票號碼；每次開票都有結算截止時點，兩端資料一致。',
'開票日':'發票開立日期，即本期費用的結算截止日。',
'到期日':'付款期限（發票日起 30 日）。到期前 2 天系統自動寄送付款提醒。',
'收款日':'實際收到款項並完成核銷的日期。',
'金額':'系統依合約與實際用量自動計算的金額（新台幣元）。',
'文件編號':'文件中心配發的唯一編號；與原始作業單號（報價單、合約、發票等）連結。',
'文件類別':'文件中心的分類：報價單、合約與附表、驗收與交付文件、發票與帳務、通知函、授權與核准、其他。',
'歸檔狀態':'追蹤中＝已送出待取得正本；已上傳正本＝正本掃描檔已放入待歸檔；已歸檔＝鎖定不可變更；已開啟＝經文件中心主管核准暫時開啟更正。',
'核准人':'負責核准的角色；核准與執行分開，核准紀錄含核准人、時間與理由。',
'確認事項':'需要人類確認或核准的事項；AI 已先準備資料與建議。',
'流程步驟':'核准發生在流程的哪一步；核准依步驟發生時才送出，例如交付確認在出貨後才核准。',
'核准點':'流程中需人類確認或核准的位置。',
'通知方式':'核准請求的通知管道：Mail Agent 草稿信與系統待辦同步送達。',
'操作':'可對本筆資料執行的動作；依角色權限顯示。',
'AI 建議人類確認與核准數':'AI 依流程風險建議設定的人類確認點數量；企業可於授權設定調整。',
'主責 Agent':'負責該流程日常執行的主要 AI Agent。',
'英文名稱':'流程的英文正式名稱。',
'計價基礎':'本服務的計費方式（例如一次性、每月、每項流程、每人日）；實際金額於勾選需求後試算才顯示。',
'截止時點':'本次費用統計或開票結算的截止時間；瑞智端與客戶端以同一時點計算，確保金額一致。',
'本期累計':'自本計費期間開始至截止時點的累計金額。',
'AI 使用額度':'平台核心每月內含的 AI 使用額度；合約年度內未用完可累積，年度結束歸零。',
'超額使用':'超過內含額度與累積額度的 AI 使用部分，依合約規則計費。',
'上限':'客戶自訂的每月 AI 使用上限；達 80%、100% 由 AI Mail Agent 通知，超過須客戶 AI CFO 核准。',
'使用率':'本月已使用量占客戶自訂上限的比例。',
'比對結果':'客戶端計算與瑞智發票是否一致；以同一截止時點比對，差異會列出明細。',
'提醒':'系統自動寄送的付款提醒紀錄（到期前 2 天）。',
'里程碑':'合約約定的交付節點；驗收完成觸發對應的收款期別。',
'條件':'達成里程碑或規則生效所需的條件。',
'比例':'該期款占一次性費用的比例。',
'WBS':'導入專案的工作分解結構項目。',
'工作':'WBS 項目的工作內容。',
'負責':'WBS 項目的負責人或團隊。',
'申請':'例外存取或其他申請的編號。',
'憑證':'連線用的憑證代碼；實際內容存於密鑰管理服務，不在畫面或日誌出現。',
'儲存':'憑證或敏感資料的存放位置。',
'到期':'憑證或服務的到期日；7 日內到期以黃色提醒。',
'指標':'監控項目名稱。','數值':'監控項目的目前數值。','類別':'分類。',
'核心元件':'Universal ERP Connector 的核心模組。',
'設定':'連接器或平台的設定項目；正式環境變更須客戶授權並保留版本歷程。','值':'設定的目前值。',
'訊息':'錯誤或同步的詳細訊息。','物件':'同步的資料物件類型（例如供應商、銷售訂單、應收帳款）。',
'帳戶':'銀行帳戶主檔編號；完整帳號只能限時查看並留存紀錄。','帳號':'銀行帳號（遮罩顯示）；完整帳號限時 60 秒顯示並記錄查看人。',
'供應商':'供應商主檔；建檔須重複檢核、制裁名單比對與 AI 風險分級。','制裁名單':'與國際制裁名單比對的結果；命中須人工排除才可繼續。',
'AI 風險':'AI 依國別、名單、交易模式評估的風險等級；高風險須獨立核准人。','核准進度':'各核准關卡的完成情形。',
'統一編號':'公司統一編號（8 碼）；重複者系統擋下不可重複建檔。',
'收件時間':'單據進入收件匣的時間。','單據':'外部單據名稱。','辨識信心度':'AI 辨識欄位的信心度；低於 80% 的欄位須人類確認。',
'AI 檢視':'AI 是否已完成單據內容擷取與主檔比對。','後續作業':'啟動後建立的交易編號，可前往交易執行中心。',
'流程編號':'流程代碼。','門檻':'分級門檻；由 AI 依貴公司歷史資料建議，經權責主管核定後生效。'};
// 流程步驟說明（點選流程方框時顯示）
const STEPD={'Request Intake':'接收來自使用者、Agent 或系統的作業請求，標記來源、優先順序與 Correlation ID。','Identity Verification':'驗證請求者（人或 Agent）的身分與有效憑證。','Context Assembly':'組合執行所需的企業脈絡：主檔、政策、歷史交易與權限。','Policy Evaluation':'依企業政策與業務規則判斷是否允許。','Risk Assessment':'評估金額、對象、異常程度等風險並給分。','Decision & Approval':'依權限矩陣決定自動執行或送人類核准；核准與執行分開。','Execution Planning':'規劃執行步驟與回復方案。','Action Gateway':'唯一的對外執行閘道；所有 ERP、API 動作都經此執行。','Execution Verification':'核對執行結果與預期是否一致（例如 ERP 回應、金額、筆數）。','Trace & Evidence':'寫入完整軌跡與證據，供稽核與查核。','Monitoring & Exception':'持續監控並在異常時建立例外案件。','Recovery & Improvement':'失敗時依冪等規則回復，並回饋改善規則。',
'AI Evaluation':'以標準資料集評估 Agent 的正確性與一致性。','AI Testing':'執行功能、邊界與負面測試案例。','AI Risk Assessment':'評估 Agent 可能造成的業務與控制風險。','AI Impact Assessment':'評估對客戶營運、資料與人員的影響。','AI Simulation':'在模擬環境以實際情境試跑。','AI Certification':'權責人員依測試證據核准上線。','AI Evidence':'彙整測試與核准證據。','AI Monitoring':'上線後持續監控表現與偏差。',
'Autonomy Assessment':'評估流程是否具備提高自主等級的條件。','Assurance Result':'引用 AI Assurance 的最新結果。','Policy Check':'確認政策允許的自主上限（依版本）。','Authority Approval':'由權責主管核准自主等級調整。','Capability Grant':'授予 Agent 對應的執行權限。','Monitoring':'調整後持續監控，必要時自動降級或暫停。'};
const STEPK={'核准|簽署|審核|決議':'本步驟為正式核准關卡。','驗證|檢核|比對|核對|對帳':'本步驟以規則與資料比對確認正確性，不一致時建立例外並通知負責人。','同步|ERP|寫回':'本步驟經 AI UTCE 與 Universal ERP Connector 寫入企業系統，使用冪等鍵避免重複。','收件|辨識|接收':'本步驟接收外部資料並以 AI 辨識欄位，低信心欄位交人類確認。','付款|收款|開票|發票':'本步驟涉及資金，須符合職務分離與付款核准規則。','分析|評估|預測':'本步驟由 AI 進行分析並產出建議，結果標示「AI 建議」。','監控|追蹤':'本步驟持續監控執行狀況，逾時或異常自動提醒。','歸檔|保存|證據':'本步驟留存正式證據，歸檔後鎖定不可變更。'};
// 表格用途說明
const CTX={};

// ===== 兩端共用：TEN-001 費用與用量（同一截止時點計算，兩端一致）=====
const BILL={ten:'TEN-001',cust:'台北精密工業股份有限公司',period:PM(0),start:PM(0)+'-01 00:00:00',asof:fd(TODAY)+' 18:00:00',
 quota:200000,carry:120000,used:365000,cap:400000,
 lines:[['M','A 平台核心與 AI Control Tower（完整版）','每月',PM(0),1200000],['M','B AI 營運流程模組 15 項＋產業 Agent 1 項（已含數量折扣）','每月',PM(0),1187500],['M','C AI Executive Intelligence（完整版）','每月',PM(0),550000],['M','D AI Assurance 進階（完整版）','每月',PM(0),300000],['M','E ERP 連線 × 2','每月',PM(0),120000],['M','H 支援升級 7×24','每月',PM(0),250000],['M','H 加購 P1～P2','每月',PM(0),100000],
  ['U','F AI 使用超額（已用 365,000；內含 200,000＋累積 120,000）','依用量','截至截止時點',45000],['S','G-12 稽核與會計師查核支援 2 人日','依實際',DSPAN('2026-12-18','2026-12-19'),40000],['S','緊急超時服務 3 小時','依實際',PD('2026-12-22'),15000]],
 hist:[{inv:'INV-2026-1186',item:PM(-1)+' 月費與用量',cutoff:ME(-1)+' 23:59:59',date:ME(-1),due:fd(addD(new Date(ME(-1)+'T00:00:00'),30)),untax:3707500,paid:null},
  {inv:'INV-2026-1187',item:'一次性第二期 30%（UAT 完成、正式上線）',cutoff:PD('2026-11-14')+' 23:59:59',date:PD('2026-11-15'),due:PD('2026-12-15'),untax:10632000,paid:PD('2026-12-10')}],
 func:[['O2C','84,000'],['單據辨識（OCR）','60,000'],['情境模擬','70,000'],['Executive Intelligence 查詢','51,000'],['R2R 結帳與報導','62,000'],['其他','38,000']]};
const bSum=ls=>ls.reduce((s,l)=>s+l[4],0);
const tax5=v=>Math.round(v*.05);


// ===== 客戶端 v20.4：設定、角色、資料 =====
const SIDE_NAME='MINDNEX 客戶端 v20.4';
const RN0={BOD:'董事會（唯讀）',Chairman:'董事長',CEO:'AI CEO 執行長',CSO:'AI CSO 策略長',CFO:'AI CFO 財務長',COO:'AI COO 營運長',CHRO:'AI CHRO 人資長',CSuO:'AI CSuO 永續長',CIO:'AI CIO 資訊長',CTO:'AI CTO 技術長',CISO:'AI CISO 資安長',CRO:'AI CRO 風險長',CCO:'AI CCO 法遵長',CLO:'AI CLO 法務長',CGO:'AI CGO 治理長',CAO:'AI CAO 稽核長',REV:'覆核人員 李○○',OPR:'AI Operator（AI 經辦人員）陳○○',ADM:'系統管理員'};
const RN=new Proxy({},{get:(o,r)=>RN0[r]+((MERGE[r]||[]).length?'（兼 '+MERGE[r].map(x=>RN0[x]).join('、')+'）':'')});
const EXEC=['Chairman','CEO','CSO','CFO','COO','CHRO','CSuO','CIO','CTO','CISO','CRO','CCO','CLO','CGO','CAO'];
const MADMIN=['Chairman'],MCAND=EXEC,NOMERGE=['CAO'],HELDNO=['Chairman'];
const SODW=[['CFO','CRO'],['CFO','CCO'],['COO','CFO'],['CIO','CISO'],['CEO','CRO']];
const MRULES=[['預設','全部專任（依公司治理規範）；合併屬高風險，報告路徑依兼任當職角色'],['AI CAO 稽核長','不可合併'],['董事長','不得被他人兼任'],['職務分離','CFO／CRO、CFO／CCO、COO／CFO、CIO／CISO、CEO／CRO 合併須補償控制'],['薪酬','任何人（含董事長）均不可查看個別薪酬']];
const ALL=['ws','gov','aop','afe','mdm','int','svc'];
const SEC={BOD:['gov'],Chairman:['ws','gov','aop','svc','mg','agc','auth','fee'],CEO:['ws','gov','aop','afe','mdm','svc','agc','auth','fee'],CSO:['ws','gov','aop'],CFO:[...ALL,'auth','agc','fee'],COO:['ws','gov','aop','afe','mdm','svc'],CHRO:['ws','gov','aop'],CSuO:['ws','gov','aop'],CIO:[...ALL,'agc'],CTO:['ws','gov','aop','afe','agc'],CISO:['ws','gov','aop','afe','int','agc'],CRO:['ws','gov','aop','afe','mdm','agc','auth'],CCO:['ws','gov','aop','afe','mdm'],CLO:['ws','gov','aop'],CGO:['ws','gov','aop','mg'],CAO:[...ALL,'agc','fee'],REV:['ws','aop','mdm'],OPR:['ws','aop','mdm'],ADM:['ws','afe','int','svc']};
const RO={BOD:'董事會為唯讀檢視；決議請於 P-D01 公司治理流程辦理。',CAO:'AI CAO 稽核長為獨立唯讀檢視（不可合併、不可核准營運交易）。'};
const NEVER_APPROVE=['CAO','BOD'];const CHAIN_BANK=['CRO','CCO','CEO'],CHAIN_SUP=['CRO','CCO','CEO'];
const keyOf=s=>Object.keys(RN0).find(k=>RN0[k]==s||String(s).startsWith(RN0[k]));
const dispName=s=>{const k=keyOf(s);if(!k)return s;const h=mergedTo(k);return h?RN0[k]+'（由 '+RN0[h]+' 兼任）':s};
const AREA={ws:['我的工作台',''],gov:['AI 企業治理','治理總覽、治理流程、AI Governance & Control、組織角色與授權'],aop:['AI 營運平台','外部單據、交易執行、企業流程與營運支援'],afe:['AI 基礎設施','主檔治理（MDM）、身分存取、ERP 整合（INT）'],svc:['服務與帳務','訂閱服務、導入驗收、支援與 SLA、費用與用量、電子通知']};
const INFO={
'AI Control Tower':'所有 Agent、工具、API、企業系統操作及交易執行均須經 AI Control Tower 授權及控制（12 步）。',
'AI Assurance':'AI Evaluation、Testing、Risk Assessment、Impact Assessment、Simulation、Certification、Evidence、Monitoring 8 模組。',
'AI CEO 預審':'AI CEO 彙整控制層與確信結果並預審，再分派給高階 AI 功能；屬 AI 建議，不構成正式決策。',
'人類確認與核准':'依流程步驟在該步驟發生時才送核（例如 O2C #10 交付確認於出貨後才核准）；核准與執行分開，未核准不執行。',
'延遲警示':'超過 SLA 以紅色顯示並標明卡住的人員或 AI；1×SLA 提醒負責人、2×SLA 通知直屬主管、3×SLA 升級高階主管（深紅「已升級」）；可指定代理人。',
'顏色':'綠＝已執行；藍＝執行中；紫＝待人類核准；黃＝即將逾時；紅＝卡住／逾時；深紅＝已升級；灰＝尚未開始。採低飽和柔和色。',
'執行者圖示':'🤖 AI Agent 自動執行；👤 人類確認或核准。',
'角色合併':'預設全部專任；兼任列為高風險，報告路徑依兼任當職角色。AI CAO 不可合併；董事長不得被兼任。',
'外部單據收件與存放':'單一入口：收件匣接收所有外部單據（上傳、拖曳、存入信件、Mail Agent 自動收件），辨識後存放到 O2C 或 P2P；低信心欄位交人類確認或由 Mail Agent 向對方確認。',
'單據辨識':'OCR＋AI 擷取欄位並與主檔、合約、價格表比對；信心度低於 80% 的欄位須人類確認。',
'資料串連':'Correlation ID 串起單據、交易、分錄與證據，可前後追溯。',
'Mail Agent':'每個流程有 AI 專屬信箱；先寄草稿信給核准人，核准後寄出正式信件並副本核准人；全數留存為證據。',
'人力調整規劃':'比較 AI 建議的人類確認與核准數與導入前作業人數，供人力規劃參考；不構成人事決定。',
'銀行帳戶異動':'新增或變更銀行帳戶：暫停付款資格 → AI 風險評估 → 以既有可信管道回撥獨立驗證 → 獨立核准（無利益衝突）→ AI UTCE 授權與職務分離檢核 → ERP 同步 → 啟用。完整帳號限時查看並留紀錄。',
'供應商分級核准':'低／中風險：覆核人員核准；高風險：另需獨立核准人（無利益衝突，依順位）。統編重複不可建檔；制裁名單比對必做。',
'門檻建議器':'只使用貴公司自己的歷史資料（不提供同業匿名基準）；結果標示「AI 建議，待企業核定」，保存核定人、版本及理由，每季重新檢視。',
'R2R 四線':'R2R 為一項流程、四條工作線：F 財務報導 19 步、S 永續報導 11 步、I 整合報導 7 步、R 法定報告編製 8 步，共 45 步。',
'L4 任務':'每個 L4 可執行任務須有 12 項標準定義及共用技術欄位（含自主等級、人類核准點、證據保存）。',
'支援':'技術服務支援：系統故障、無法登入、效能異常、AI Agent 錯誤、流程卡住、ERP 同步失敗、功能操作、權限帳號設定、資安事件通報與協助應變。流程重新設計、新 Agent、新報表、管理諮詢、教育訓練、查核支援屬專業服務。',
'事件分級':'P1 重大 30 分鐘內；P2 嚴重 2 小時內；P3 一般 1 個工作天內；P4 諮詢 2 個工作天內。因瑞智平台本身造成的 P1、P2 屬瑞智責任。',
'費用與用量':'與瑞智端同一資料、同一截止時點計算：截至目前產生的月費、AI 使用額度與超額、專業服務與其他服務。瑞智開票時，可用發票號碼與本頁同步比對；每次開票都有軌跡。',
'電子通知':'瑞智以 AI Mail Agent 寄送電子郵件並附 PDF 正式文件（具文件編號及瑞智電子簽章）；寄達貴公司登錄的收件人信箱即視為送達。收件人名單由貴公司維護，至少包括 AI CFO 及管理單位。',
'版本更新':'所有客戶一律使用最新版本；流程等級調整時，瑞智於續約日前至少 60 日電子通知。',
'ERP 寫入':'所有寫回 ERP 的動作一律經 AI UTCE 與 Universal ERP Connector；冪等鍵防止重複建立付款、發票或分錄。',
'例外存取':'瑞智技術支援存取須經貴公司 AI CIO 授權、最小範圍、限時、全程記錄，結束後自動撤銷。'};
const ENABLED={'P-B01':'完整版','P-B02':'完整版','P-C01':'完整版','P-B03':'標準版','P-B05':'標準版','P-B06':'標準版','P-B09':'標準版','P-C02':'完整版','P-C05':'標準版','P-D01':'完整版','P-D02':'標準版','P-D03':'完整版','P-D04':'完整版','P-D05':'完整版','P-D06':'標準版'};
const HUMAN={'P-B01':[[5,'信用超限核准','AI CFO 財務長'],[6,'訂單核准','AI COO 營運長'],[10,'交付確認','AI COO 營運長']],'P-B02':[[4,'請購核准','AI COO 營運長'],[9,'採購核准','AI CFO 財務長'],[16,'付款人工核准','AI CFO 財務長']],
 'P-C01':[[5,'F05 分錄覆核及核准','AI CFO 財務長'],[17,'F17 報表審查及核准','AI CFO 財務長'],[30,'S10～S11 永續揭露審核及核准','AI CSuO 永續長'],[35,'I05 管理階層審查及核准','AI CEO 執行長'],[43,'R06 審計委員會及董事會議案','AI CGO 治理長']],
 'P-B03':[[7,'供需平衡與計畫協調核准','AI COO 營運長']],'P-B05':[[6,'工單建立及核准','AI COO 營運長']],'P-B06':[[9,'差異調整核准','AI COO 營運長']],'P-B09':[[6,'不合格品處理核准','AI COO 營運長']],'P-C02':[[5,'任用核准','AI CHRO 人資長'],[11,'離職及權限撤銷確認','AI CHRO 人資長']],'P-C05':[[7,'變更管理核准','AI CIO 資訊長']],
 'P-D01':[[5,'會議審議及決議','董事會（唯讀）']],'P-D02':[[6,'風險應對核准','AI CRO 風險長']],'P-D03':[[7,'改善措施核准','AI CCO 法遵長']],'P-D04':[[10,'缺失改善確認','AI CAO 稽核長']],'P-D05':[[8,'資安事件應變啟動','AI CISO 資安長']],'P-D06':[[3,'永續目標核准','AI CSuO 永續長']]};
const PRECUT={'P-B01':6,'P-B02':9};
const BEFORE={'P-B01':9,'P-B02':8,'P-C01':14,'P-B03':4,'P-B05':6,'P-B06':4,'P-B09':3,'P-C02':5,'P-C05':4,'P-D01':2,'P-D02':2,'P-D03':2,'P-D04':4,'P-D05':3,'P-D06':3};
let PSTUCK={'P-B06':{m:'循環盤點差異 NT$ 380,000 調整等待 AI COO 營運長核准，已逾 SLA 2 天（門檻尚未核定）',who:'AI COO 營運長',lv:2}};
const STAGES=['外部單據辨識','AI Control Tower','AI Assurance','AI CEO 預審',['人類確認與核准','','H'],'AI UTCE 執行（寫回 ERP）','執行驗證（含後續步驟核准）','Mail Agent 正式寄出與歸檔'];
let TX=[{id:'TXN-O2C-26-0091',p:'P-B01',party:'台灣精機股份有限公司（外部客戶）',doc:'客戶採購單 PO-TJ-77812',amt:'NT$ 12,000,000',stage:4,appr:[0,0,0],late:{0:[3,9]},exec:'AI COO 營運長（交期）'},
 {id:'TXN-P2P-26-0412',p:'P-B02',party:'鴻達材料有限公司（外部供應商）',doc:'對供應商採購單 PO-P-0412',amt:'NT$ 3,600,000',stage:2,asm:1,appr:[0,0,0],late:{},stuck:'bank',exec:'AI CFO 財務長（付款）'},
 {id:'TXN-P2P-26-0410',p:'P-B02',party:'長興化學股份有限公司（外部供應商）',doc:'對供應商採購單 PO-P-0410',amt:'NT$ 860,000',stage:8,appr:[1,1,1],late:{},exec:'AI CFO 財務長（付款）'}];
let SEQT={O2C:92,P2P:413},SEQD={O2C:14,P2P:9};
let INBOX=[{id:'IB1',t:MD('12-27')+' 07:40',src:'Mail Agent 自動收件：o2c.agent@ai.tpm.com.tw',doc:'PO-TJ-77812（PDF）',proc:'P-B01 O2C',conf:'97%',st:'已辨識，已存放至 O2C'},
 {id:'IB2',t:MD('12-27')+' 07:52',src:'Mail Agent 自動收件：p2p.agent@ai.tpm.com.tw',doc:'鴻達材料 報價回覆（PDF）',proc:'P-B02 P2P',conf:'95%',st:'已辨識，已存放至 P2P'},
 {id:'IB3',t:MD('12-27')+' 08:15',src:'掃描上傳：PO-HC-5530.jpg',doc:'PO-HC-5530（掃描檔）',proc:'P-B01 O2C',conf:'41%',st:'',stuck:'交期欄位辨識信心度 41%，等待人類確認，已逾 SLA 2 小時'}];
let ORD=[{id:'DOC-O2C-0013',k:'O2C',f:'PO-TJ-77812.pdf',party:'台灣精機股份有限公司',src:'收件匣：Mail Agent',at:MD('12-27')+' 07:41',ai:'已檢視',tx:'TXN-O2C-26-0091'},{id:'DOC-O2C-0014',k:'O2C',f:'PO-YM-2207.pdf',party:'（待 AI 檢視擷取）',src:'收件匣：上傳',at:MD('12-27')+' 09:05',ai:'待 AI 檢視',tx:null},
 {id:'DOC-P2P-0008',k:'P2P',f:'PO-P-0412.pdf',party:'鴻達材料有限公司',src:'系統產生',at:MD('12-26')+' 15:30',ai:'已檢視',tx:'TXN-P2P-26-0412'},{id:'DOC-P2P-0009',k:'P2P',f:'PO-P-0415.pdf',party:'長興化學股份有限公司',src:'系統產生',at:MD('12-27')+' 09:10',ai:'已檢視',tx:null}];
let MAIL=[{f:'o2c.agent@ai.tpm.com.tw',to:'AI CFO 財務長',cc:'—',s:'[草稿待核准] TXN-O2C-26-0091 信用超限核准',st:'草稿已送核准人'},{f:'p2p.agent@ai.tpm.com.tw',to:'長興化學股份有限公司',cc:'核准人 3 位',s:'採購確認函 PO-P-0410',st:'已寄出'}];
let SUP=[{id:'SUP-0001',n:'長興化學股份有限公司',tax:'11223344',risk:'低',st:'Active',sanc:'無命中',appr:[]},{id:'SUP-0002',n:'鴻達材料有限公司',tax:'22334455',risk:'中',st:'Active',sanc:'無命中',appr:[]},
 {id:'SUP-0007',n:'大洋國際貿易有限公司',tax:'55667788',risk:'高',st:'Pending Approval',sanc:'名稱近似（已人工排除）',req:'OPR',appr:[{k:'REV',who:'覆核人員 李○○',ok:1},{k:'IND',who:'獨立核准人',ok:0}]}];
let BANK=[{id:'BA-0001',sup:'SUP-0001 長興化學股份有限公司',bank:'臺灣銀行 004',acct:'012345678901',st:'Verified',at:PD('2026-03-02')},{id:'BA-0002',sup:'SUP-0002 鴻達材料有限公司',bank:'第一銀行 007',acct:'556677889900',st:'Inactive（供應商通知停用）',at:PD('2025-08-15')}];
const BCRF=['供應商提出異動','系統建立異動申請','暫停新帳戶付款資格','AI 風險評估',['獨立驗證','以既有可信聯絡管道回撥','H'],['獨立核准','依獨立核准人順位','H'],'AI UTCE 授權與職務分離檢核','Universal ERP Connector 同步','ERP 回應驗證','帳戶啟用（可付款）'];
let BCR=null,BKVIEW=[],BKSHOW=null;
let ERP={st:'timeout',retry:0,last:PD('2026-12-27')+' 08:02'};
let CONN=[{id:'CON-01',sys:'SAP S/4HANA（正式）',prod:'SAP S/4HANA',ver:'2023 FPS02',dep:'On-Premise',env:'Production',ep:'https://erp.tpm.local/sap/opu/odata4/…',auth:'OAuth 2.0 Client Credentials（存於密鑰管理服務）',prof:'PRD-STD-01',cert:PD('2027-06-30')},
 {id:'CON-02',sys:'SAP S/4HANA（測試）',prod:'SAP S/4HANA',ver:'2023 FPS02',dep:'On-Premise',env:'Test (QAS)',ep:'https://erp-qas.tpm.local/…',auth:'OAuth 2.0 Client Credentials（存於密鑰管理服務）',prof:'QAS-STD-01',cert:PD('2027-06-30')},
 {id:'CON-03',sys:'HRM 人資系統',prod:'Other ERP Systems',ver:'v8',dep:'SaaS',env:'Production',ep:'https://hrm.vendor.com/api/…',auth:'API Key（存於密鑰管理服務）',prof:'HRM-01',cert:PD('2027-01-03')}];
const conSt=c=>c.id=='CON-01'?(ERP.st=='ok'?'Connected':ERP.st=='incident'?'Error（瑞智處理中）':ERP.st=='fixed'?'已修復，待重試與對帳':'Connection Error（逾時）'):'Connected';
let SYNC=[{id:'TRX-26122701',cor:'COR-0412',idem:'IDK-P2P-0412-PO',src:'MINDNEX',dst:'SAP S/4HANA',obj:'Purchase Order',at:MD('12-27')+' 07:58',st:'Success',code:'—',msg:'—'},
 {id:'TRX-26122702',cor:'COR-0091',idem:'IDK-O2C-0091-SO',src:'MINDNEX',dst:'SAP S/4HANA',obj:'Sales Order',at:MD('12-27')+' 08:02',st:'Failed',code:'ERP-TIMEOUT-504',msg:'Gateway timeout after 30s（SAP OData）'},
 {id:'TRX-26122703',cor:'COR-0090',idem:'IDK-O2C-0090-AR',src:'SAP S/4HANA',dst:'MINDNEX',obj:'Accounts Receivable',at:MD('12-27')+' 06:00',st:'Reconciled',code:'—',msg:'—'},
 {id:'TRX-26122704',cor:'COR-MD-0002',idem:'IDK-SUP-0002-V5',src:'MINDNEX',dst:'SAP S/4HANA',obj:'Supplier Master',at:MD('12-26')+' 17:20',st:'Success',code:'—',msg:'—'}];
let LOG=[];let ESC={r1:1,r2:2,r3:3,dlg:{CFO:'CEO',COO:'CEO',CIO:'CTO'}};
let role='CFO',page='ws',arg=null,sim=false,curTx=0,rtab='F',otab='inbox',mtab='cus';
const can=s=>effRoles(role).some(r=>(SEC[r]||[]).includes(s));
const ro=()=>effRoles(role).every(r=>RO[r]);
let BOVR='',SOVR='';
const bankApprover=()=>indep(CHAIN_BANK,['CFO','REV','OPR',...NEVER_APPROVE])||(BOVR?{role:BOVR,via:'企業指定'}:null);
const supApprover=s=>indep(CHAIN_SUP,[s.req||'REV','REV','CFO','OPR',...NEVER_APPROVE])||(SOVR?{role:SOVR,via:'企業指定'}:null);
function bankWho(){if(!BCR)return 'AI Operator（AI 經辦人員）陳○○（尚未建立異動申請）';if(BCR.i==4)return 'AI Operator（AI 經辦人員）陳○○（獨立驗證）';if(BCR.i==5){const a=bankApprover();return a?RN0[a.role]+'（獨立核准）':'缺少獨立核准人'}if(BCR.i==7)return 'Universal ERP Connector（等待 ERP 連線恢復）';return 'AI UTCE（AI）'}
function bankMsg(){if(!BCR)return '鴻達材料無已驗證銀行帳戶，付款資格暫停；Validation Agent（AI）已退回，等待建立銀行帳戶異動申請，已逾 SLA 3 小時';if(BCR.i==5&&!bankApprover())return '銀行帳戶異動缺少獨立核准人：順位內角色皆有利益衝突，系統已擋下，請於授權設定指定核准人';if(BCR.i==7&&ERP.st!='ok')return 'ERP 同步暫停：ERP 連接器逾時，銀行帳戶尚未啟用';return '銀行帳戶異動處理中（'+(Array.isArray(BCRF[BCR.i])?BCRF[BCR.i][0]:BCRF[BCR.i])+'），付款資格暫停中'}
function erpMsg(){return {timeout:'CON-01 SAP S/4HANA 連線逾時（ERP-TIMEOUT-504），TRX-26122702 寫回失敗；已自動重試 '+ERP.retry+' 次',incident:'已轉瑞智事件 INC-INT-0031（P2），等待瑞智工程師修正轉接程式',fixed:'瑞智已修正轉接程式 v2.3.1，等待貴公司重試並對帳'}[ERP.st]}
function erpWho(){return {timeout:'AI CIO 資訊長（重試或轉瑞智事件）',incident:'瑞智工程師 李○○（外部）',fixed:'AI CIO 資訊長（重試並對帳）'}[ERP.st]}
const escTxt=(sla,el)=>'已逾 SLA '+(el-sla)+' 小時（SLA '+sla+' 小時）';
function stkList(){const Lx=[];TX.forEach((t,i)=>{const s=txStuck(t);if(!s)return;if(t.stuck=='bank'){const noA=BCR&&BCR.i==5&&!bankApprover(),erpB=BCR&&BCR.i==7&&ERP.st!='ok';Lx.push({id:'bank',k:t.id+'（鴻達材料 銀行帳戶）',m:bankMsg(),who:bankWho(),lv:2,fix:noA?'授權設定（指定獨立核准人）':erpB?'整合監控與異常（ERP 連線）':'銀行帳戶主檔（MDM-02）',go:noA?['go','authset']:erpB?['go','mon']:['go','bank'],can:noA?can('auth'):erpB?can('int'):can('mdm')})}
  else{const k=Object.keys(t.late).find(j=>!t.appr[j]);const [sla,el]=t.late[k],lv=escLv(el/sla),hk=keyOf(HUMAN[t.p][k][2]);Lx.push({id:'tx'+t.id,k:t.id+'（'+t.party+'）',m:s,who:dispName(HUMAN[t.p][k][2])+(lv>=2&&ESC.dlg[hk]?'；代理人 '+RN0[ESC.dlg[hk]]:''),lv,esc:lv>=3,fix:'交易執行中心（人類確認與核准）',go:['txgo',i],can:can('aop')})}});
 INBOX.forEach(x=>{if(x.stuck)Lx.push({id:'ib'+x.id,k:x.doc,m:x.stuck,who:'AI Operator（AI 經辦人員）陳○○',lv:1,fix:'外部單據收件與存放（確認欄位）',go:['inboxDoc',x.id],can:can('aop')})});
 for(const k in PSTUCK)Lx.push({id:'ps'+k,k:k+' '+PR[k][1]+' '+PR[k][0],m:PSTUCK[k].m,who:dispName(PSTUCK[k].who),lv:PSTUCK[k].lv,fix:k+' 流程頁面（核准）／門檻建議器',go:['go','proc:'+k],can:can('aop')});
 if(ERP.st!='ok')Lx.push({id:'erp',k:'ERP 連接器 CON-01（SAP S/4HANA 正式）',m:erpMsg(),who:erpWho(),lv:1,fix:'整合監控與異常（INT-03）',go:['go','mon'],can:can('int')});
 const sp=SUP.find(s=>s.st=='Pending Approval'&&s.appr.some(a=>a.k=='IND'&&!a.ok));if(sp&&!supApprover(sp))Lx.push({id:'sup',k:sp.id+' '+sp.n,m:'高風險供應商缺少獨立核准人，系統已擋下',who:'企業（待指定核准人）',lv:1,fix:'授權設定',go:['go','authset'],can:can('auth')});
 return Lx}
function txStuck(t){if(t.stuck=='bank')return bankMsg();if(t.stuck)return t.stuck;if(t.stage==4){const k=Object.keys(t.late).find(i=>!t.appr[i]);if(k!==undefined){const [sla,el]=t.late[k];return '等待 '+dispName(HUMAN[t.p][k][2])+' 核准「'+HUMAN[t.p][k][1]+'」，'+escTxt(sla,el)+'；'+ESCN[escLv(el/sla)]}}return null}
const stuckCount=()=>stkList().length;
const mask=a=>'•••• •••• '+a.slice(-4);

// ===== 客戶端 v20.4：導覽（只顯示已導入的服務）、工作台、治理、營運 =====
function nav(){const PS={"P-A01": "企業策略", "P-A02": "商業開發", "P-A03": "行銷銷售", "P-A04": "產品生命週期", "P-A05": "客戶關係", "P-B01": "訂單至收款", "P-B02": "採購至付款", "P-B03": "供應鏈管理", "P-B05": "生產製造", "P-B06": "庫存管理", "P-B07": "倉儲管理", "P-B08": "物流配送", "P-B09": "品質管理", "P-B10": "客服售後", "P-B11": "退貨逆物流", "P-C01": "整合報導", "P-C02": "人力資源", "P-C03": "資產管理", "P-C04": "專案管理", "P-C05": "IT 服務管理", "P-C06": "數據管理", "P-C07": "設施管理", "P-D01": "公司治理", "P-D02": "風險管理", "P-D03": "法規遵循", "P-D04": "內控稽核", "P-D05": "資安治理", "P-D06": "永續 ESG", "P-D07": "營運韌性", "P-E01": "研發管理", "P-E02": "工程變更", "P-E03": "知識管理", "P-E04": "流程改善"};const P=g=>Object.keys(PR).filter(k=>PR[k][3]==g&&ENABLED[k]).map(k=>['proc:'+k,k+' '+(PS[k]||PR[k][0])]);const rs=effRoles(role);
 const procOK=k=>!(rs.every(r=>['REV','OPR'].includes(r))&&!['P-B01','P-B02'].includes(k))&&!(rs.every(r=>r=='BOD')&&k!='P-D01');
 const deco=it=>{const id=it[0];if(id.startsWith('proc:')){const k=id.slice(5);return [id,it[1],(PSTUCK[k]||(k=='P-C05'&&ERP.st!='ok')?' <span class="alert">⚠</span>':'')]}const al={ws:stuckCount(),txflow:TX.filter(txStuck).length,bank:stkList().some(x=>x.id=='bank')?1:0,mon:ERP.st!='ok'?1:0,erp:ERP.st!='ok'?1:0,authset:stkList().some(x=>x.fix.startsWith('授權'))?1:0,intake:INBOX.filter(x=>x.stuck).length,thr:PSTUCK['P-B06']?1:0}[id];return [id,it[1],al?` <span class="alert">⚠${al}</span>`:'']};
 const clean=items=>{const o=items.filter(it=>it[0]=='sg'||(!it[0].startsWith('proc:')||procOK(it[0].slice(5)))&&(!it.p||can(it.p))).map(it=>it[0]=='sg'?it:deco(it));return o.filter((it,i)=>it[0]!='sg'||(o[i+1]&&o[i+1][0]!='sg'))};
 const I=(id,t,p)=>Object.assign([id,t],{p});const secs=[];const A=k=>AREA[k];const GS={A:'策略與市場',B:'核心營運',C:'資源管理',E:'創新與改善'};const G=g=>P(g).length?[['sg',GS[g]],...P(g)]:[];
 if(can('ws'))secs.push({key:'ws',t:A('ws')[0],items:clean([I('ws','待辦與核准')]),alert:stuckCount()});
 if(can('gov'))secs.push({key:'gov',t:A('gov')[0],d:A('gov')[1],items:clean([['sg','治理總覽'],I('dash','職務儀表板'),I('exec','AI 高階職能'),I('thr','門檻建議器'),I('actions','行動追蹤'),...(P('D').length?[['sg','治理流程'],...P('D')]:[]),['sg','AI 治理控制'],I('tower','AI 控制塔','agc'),I('assure','AI 確信管理','agc'),I('auto','AI 自主管理','agc'),I('aipol','AI 政策合規','agc'),['sg','組織與授權'],I('merge','角色合併','mg'),I('authset','授權與核准','auth'),I('sod','職務分離','auth')])});
 if(can('aop'))secs.push({key:'aop',t:A('aop')[0],d:A('aop')[1],items:clean([I('aopHome','營運總覽'),I('intake','單據收件'),I('txflow','交易執行'),I('mail','信件中心'),...G('A'),...G('B'),...G('C'),...G('E'),['sg','營運支援'],I('trace','資料串連'),I('human','人力配置'),I('agents','Agent 名冊'),I('factory','AI 營運廠房')]),alert:TX.filter(txStuck).length+INBOX.filter(x=>x.stuck).length+Object.keys(PSTUCK).length});
 if(can('afe')||can('mdm')||can('int'))secs.push({key:'afe',t:A('afe')[0],d:A('afe')[1],items:clean([I('afeHome','基礎總覽','afe'),['sg','主檔與身分'],I('sup','MDM-01 供應商','mdm'),I('bank','MDM-02 銀行帳戶','mdm'),I('omd','MDM-03 其他主檔','mdm'),I('idm','身分存取','afe'),I('bgauth','例外存取','afe'),I('export','資料保存','afe'),['sg','系統整合'],I('erp','INT-01 ERP 連線','int'),I('map','INT-02 資料同步','int'),I('mon','INT-03 整合監控','int')]),alert:(ERP.st!='ok'?1:0)+(stkList().some(x=>x.id=='bank')?1:0)});
 if(can('svc')||can('fee'))secs.push({key:'svc',t:A('svc')[0],d:A('svc')[1],items:clean([I('plan','已訂服務','svc'),I('accept','導入驗收','svc'),I('sla','支援與 SLA','svc'),I('fees','費用用量','fee'),I('notice','通知收件人','svc')])});
 navRender(secs,page=='proc'?'proc:'+arg:page)}
function ALLIDS(){return NAVCACHE.flatMap(s=>s.items.filter(i=>i[0]!='sg').map(i=>i[0]))}
function go(id){if(id.startsWith('proc:')){const k=id.slice(5);if(!ENABLED[k])return alert('本服務尚未導入');page='proc';arg=k}else{page=id;arg=null}navOpenFor(id);closeD();closeM();render();window.scrollTo(0,0)}
function setRole(r){role=r;NC={};if($('#role'))$('#role').value=r;go({REV:'txflow',OPR:'intake',BOD:'dash',ADM:'erp'}[r]||'ws')}
function render(){nav();const pg=(PAGES[page]||PAGES.ws)(arg);$('#main').innerHTML=`<div class="banner g">⚙ 原則：AI Digital Company 輔助實體企業有效運作；由系統自主執行，只在需人類設定或核准之處由人類介入，並依確信結果逐步提高自主等級。所有作業可點選檢視（唯讀）。</div>`+(ro()?`<div class="banner w">🔒 ${RO[role]}</div>`:'')+((MERGE[role]||[]).length?`<div class="banner w">⚠ 兼任（高風險）：${RN[role]}；已含被合併角色的頁面、待辦與核准。${info('角色合併')}</div>`:'')+pg;langTitle(page=='proc'?'proc:'+arg:page);side();paint();document.body.style.outline=sim?'5px dashed #d9a441':''}
function side(){const n=stuckCount();$('#side').innerHTML=`<h4>安全情境 ${info('AI Control Tower')}</h4><span class="chip d">租戶：台北精密工業股份有限公司</span><span class="chip">TEN-001</span><span class="chip">上市櫃</span><span class="chip">MFG</span><span class="chip">完整版</span><span class="chip ${sim?'y':'g'}">${sim?'模擬環境':'正式環境'}</span><span class="chip b">${RN[role]}</span><br><button class="btn s" ${A('simToggle')}>${sim?'切回正式環境':'切換模擬環境'}</button>
 <h4>顏色說明 ${info('顏色')}</h4><div class="legend muted"><span style="background:#7cc39a"></span>已執行<span style="background:#8db7e6"></span>執行中<span style="background:#b8a4e3"></span>待核准<br><span style="background:#ecd08a"></span>即將逾時<span style="background:#e9a79e"></span>卡住／逾時<span style="background:#c76a60"></span>已升級<br><span style="background:#d3d9e2"></span>尚未開始</div>
 <h4>執行者圖示 ${info('執行者圖示')}</h4><div class="muted">🤖 AI Agent　👤 人類確認／核准</div>
 <h4>延遲警示 ${info('延遲警示')}</h4>${n?stkList().map(x=>`<div style="margin-bottom:4px">${red(x.id,x.k)}</div>`).join(''):'<div class="muted">無</div>'}
 <h4>ERP 連線</h4><div>${ERP.st=='ok'?'<span class="chip g">Connected</span>':red('erp',conSt(CONN[0]))}</div>
 <h4>角色合併 ${info('角色合併')}</h4><div class="muted">${Object.keys(MERGE).length?Object.entries(MERGE).map(([h,ms])=>RN0[h]+' 兼 '+ms.map(m=>RN0[m]).join('、')).join('<br>'):'無（全部專任，原貌）'}</div>
 <h4>說明視窗</h4><div class="muted">點選任何欄位或流程方框，右側開啟說明；說明內可再點欄位看細部說明並可返回；點中間畫面即可關閉。</div>`}
const PAGES={};PAGES.merge=()=>mergePage();
function areaHome(k,mods,extra){const a=AREA[k];return `<h2>${a[0]}</h2>`+help(a[1],'點選下方模組卡片進入；所有內容可點選唯讀檢視；紅字可前往處理。')+`<div class="mods">${mods.map(m=>`<div class="mod" role="button" tabindex="0" ${A('go',m[0])}><b>${m[1]}</b><span class="muted">${m[2]}</span></div>`).join('')}</div>`+(extra||'')}
PAGES.aopHome=()=>areaHome('aop',[['intake','外部單據收件與存放','單一入口收件；依 O2C／P2P 存放；AI 檢視後啟動作業'],['txflow','交易執行中心','外部單據 → AI Control Tower → AI Assurance → AI CEO 預審 → 人類核准 → AI UTCE 執行'],['mail','Mail Agent 信件','AI 信箱、草稿信與正式寄出'],['proc:P-B01','企業流程','已導入流程的步驟及人類確認點'],['trace','跨流程資料串連','Correlation ID 前後追溯'],['human','人力規劃','AI 建議核准數與導入前人數比較'],['agents','AI Agent 作業名冊','各流程主責及支援 Agent'],['factory','AI 營運廠房','建模、組裝、模擬及部署']],stkBanner(stkList().filter(x=>x.can))+`<h3>目前狀態</h3>`+tbl(['項目','狀態'],[['已導入流程',Object.keys(ENABLED).length+' 項'],['今日 AI 自主完成作業','128 件'],['卡住警示',stuckCount()?`<span class="red">⚠ ${stuckCount()} 項</span>`:'0']]));
function myApprovals(){const L2=[];TX.filter(t=>t.stage==4||t.stage==6).forEach(t=>{const need=needIdx(t);if(need.length)L2.push(['交易核准',t.id,t.party,txStuck(t)?red('tx'+t.id):'待人類核准（'+need.map(i=>HUMAN[t.p][i][1]).join('、')+'）',A('txgo',TX.indexOf(t))])});
 if(BCR&&BCR.i==4)L2.push(['銀行帳戶獨立驗證',BCR.id,'鴻達材料有限公司','👤 AI Operator',A('go','bank')]);if(BCR&&BCR.i==5){const a=bankApprover();L2.push(['銀行帳戶獨立核准',BCR.id,'鴻達材料有限公司',a?'👤 '+RN0[a.role]:red('bank','缺少獨立核准人'),A('go','bank')])}
 SUP.filter(s=>s.st=='Pending Approval').forEach(s=>L2.push(['供應商建檔核准',s.id,s.n,s.risk=='高'?'高風險：需獨立核准':'一般',A('go','sup')]));
 if(PSTUCK['P-B06'])L2.push(['庫存差異調整核准','INV-ADJ-2612-07','循環盤點差異 NT$ 380,000',red('psP-B06','已逾 SLA 2 天'),A('go','proc:P-B06')]);
 if(THR.st=='待核定')L2.push(['門檻核定（AI 建議）','THR-INV-01','庫存差異分級門檻 v'+THR.ver,'待 AI CFO／AI COO 核定',A('go','thr')]);return L2}
PAGES.ws=()=>{const ap=myApprovals();return `<h2>我的工作台（My Workspace）</h2>`+help('彙整需要您處理的事項、待我核准與卡住警示；大部分作業已由 AI 自主完成。兼任角色會一併看到被合併角色的待辦。','點選紅字開啟資訊框 → 「前往處理介面」；點選待核准列直接前往核准頁面。')+stkBanner()+`<div class="grid">${[['待我核准',String(ap.length),'ws'],['AI 已自主完成（今日）','128','txflow'],['卡住警示',String(stuckCount()),'ws'],['收件待確認',String(INBOX.filter(x=>x.stuck).length),'intake'],['待 AI 檢視單據',String(ORD.filter(x=>x.ai=='待 AI 檢視').length),'intake']].map(x=>`<div class="kpi" role="button" tabindex="0" ${A('go',x[2])}><div class="l">${x[0]}</div><div class="v ${x[0]=='卡住警示'&&stuckCount()?'red':''}">${x[1]}</div></div>`).join('')}</div><h3>待我核准</h3>`+tbl(['類型','編號','對象','狀態'],ap.map(a=>a.slice(0,4)),i=>ap[i][4],null,'appr')};
PAGES.intake=()=>`<h2>外部單據收件與存放（O2C／P2P） ${info('外部單據收件與存放')}</h2>`+help('單一入口：收件匣接收所有外部單據（上傳、拖曳、存入信件、Mail Agent 自動收件）；辨識後存放到 O2C 或 P2P 存放區。','加入或拖曳檔案 → 辨識 → 低信心欄位交人類確認或由 Mail Agent 向對方確認 → 存放 → 「🤖 AI 檢視」→ 「▶ 啟動後續作業」。')+
 `<div class="tabs">${[['inbox','收件匣（全部）'],['O2C','O2C 客戶訂單（客戶採購單）'],['P2P','P2P 對供應商採購單']].map(([k,v])=>`<button class="${otab==k?'on':''}" ${A('setOtab',k)}>${v}</button>`).join('')}</div>`+
 (otab=='inbox'?stkBanner(stkList().filter(x=>x.id.startsWith('ib')))+(ro()?'':dropZone('inbox'))+tbl(['收件時間','來源','單據','流程','辨識信心度','狀態'],INBOX.map(x=>[x.t,x.src,x.doc,x.proc,x.conf,x.stuck?red('ib'+x.id):x.st]),i=>A('showDoc',INBOX[i].id)):ordBlock(otab));
const dropZone=w=>`<div class="drop" id="drop" data-act-dragover="dragOver" data-act-dragleave="dragLeave" ${AC('drop','dropF',w)}>📥 將單據檔案（PDF／圖片／Excel）或信件（.eml／.msg）拖曳到此處存入<br><br><label class="btn">加入檔案<input type="file" multiple style="display:none" ${AC('change','addFiles','檔案上傳',w)}></label><label class="btn s">加入信件<input type="file" accept=".eml,.msg" multiple style="display:none" ${AC('change','addFiles','信件存入',w)}></label></div>`;
function dropF(e,w){e.preventDefault();$('#drop').classList.remove('over');addF(e.dataTransfer.files,'拖曳存入',w)}
function addF(files,src,w){let n=0;for(const f of files){n++;const t=new Date().toTimeString().slice(0,5),isMail=/\.(eml|msg)$/i.test(f.name),kb=Math.max(1,Math.round(f.size/1024));
 if(w=='inbox'){const k=/供應商|supplier|vendor/i.test(f.name)?'P2P':'O2C';const row={id:'IB'+Date.now()+n,t:MD('12-27')+' '+t,src:src+'：'+f.name+'（'+kb+' KB）',doc:isMail?'信件（含附件）':'單據檔案',proc:k=='O2C'?'P-B01 O2C':'P-B02 P2P',conf:'辨識中…',st:'⏳ 辨識中'};INBOX.unshift(row);
  setTimeout(()=>{row.conf='93%';row.st='已辨識，已存放至 '+k;ORD.unshift({id:`DOC-${k}-${pad(++SEQD[k])}`,k,f:f.name,party:'（待 AI 檢視擷取）',src:'收件匣：'+src,at:MD('12-27')+' '+t,ai:'待 AI 檢視',tx:null});if(page=='intake')render()},1200)}
 else ORD.unshift({id:`DOC-${w}-${pad(++SEQD[w])}`,k:w,f:f.name+'（'+kb+' KB）',party:'（待 AI 檢視擷取）',src:src,at:MD('12-27')+' '+t,ai:'待 AI 檢視',tx:null})}render()}
function showDoc(id){const x=INBOX.find(r=>r.id==id)||INBOX[0];const isS=!!x.stuck,due=PD('2027-02-15'),vague=PD('2027-03-15').replace(/^(.{6})./,'$1?');drawer(`<h3>單據辨識結果 ${info('單據辨識')} ${RO_TAG}</h3><div class="muted">${x.src}</div><div class="doc">PURCHASE ORDER  No. ${x.doc.includes('HC-5530')?'PO-HC-5530':'PO-TJ-77812'}
Buyer: ${x.doc.includes('HC-5530')?'Hsinchu Opto Co., Ltd.':'Taiwan Precision Machinery Co., Ltd.'}
1  RZ-AX200  2,000  NT$ 4,800  9,600,000
2  RZ-CB15     800  NT$ 3,000  2,400,000
Total NT$ 12,000,000   Delivery: ${isS?vague:due}   Payment: Net 60</div>`+dtbl([['客戶','已比對客戶主檔 ✔（99%）'],['總額','NT$ 12,000,000（99%）'],['交期',isS?'<span class="red">'+vague+'（模糊，信心度 41%）</span>':due+'（95%）'],['付款條件','月結 60 天；與合約不符（45 天）（96%）']])+
 (isS&&!ro()?`<div class="banner w">低信心欄位需人類確認；或由 Mail Agent 向客戶確認（AI 先擬草稿，經您核准後寄出）。</div><label>確認交期：<input id="dd" value="${PD('2027-03-15')}"></label> <button class="btn" ${A('ibFix',x.id)}>👤 確認並存放</button> <button class="btn s" ${A('ibAsk',x.id)}>🤖 Mail Agent 向客戶確認交期</button>${x.ask?'<div class="chip b">已寄出詢問（'+x.ask+'），等待客戶回覆；回覆後仍由人類確認</div>':''}`:''))}
function ibAsk(id){const x=INBOX.find(r=>r.id==id);x.ask=new Date().toTimeString().slice(0,5);MAIL.unshift({f:'o2c.agent@ai.tpm.com.tw',to:'新竹光電股份有限公司（採購窗口）',cc:'AI Operator 陳○○',s:'請確認 PO-HC-5530 交期（原單據模糊）',st:'已寄出（經 AI Operator 核准草稿）'});LOG.unshift([ts(),RN0[role],'Mail Agent 詢問 PO-HC-5530 交期']);showDoc(id)}
function ibFix(id){const x=INBOX.find(r=>r.id==id);x.stuck=null;x.conf='100%（人類確認）';x.st='已確認，已存放至 O2C';ORD.unshift({id:`DOC-O2C-${pad(++SEQD.O2C)}`,k:'O2C',f:'PO-HC-5530（掃描檔）',party:'新竹光電股份有限公司',src:'收件匣（人類確認交期）',at:MD('12-27')+' '+new Date().toTimeString().slice(0,5),ai:'已檢視',tx:null});LOG.unshift([ts(),RN0[role],'確認 PO-HC-5530 交期欄位']);closeD();render()}
function ordBlock(k){const Lr=ORD.filter(x=>x.k==k);return `<div class="sum">${k=='O2C'?'客戶訂單':'對供應商採購單'}共 ${Lr.length} 份：待 AI 檢視 ${Lr.filter(x=>x.ai=='待 AI 檢視').length} 份、已檢視待啟動 ${Lr.filter(x=>x.ai=='已檢視'&&!x.tx).length} 份、已啟動作業 ${Lr.filter(x=>x.tx).length} 份</div>`+(ro()?'':dropZone(k))+
 tbl(['文件編號','檔案',k=='O2C'?'外部客戶':'供應商','來源','存入時間','AI 檢視','後續作業'],Lr.map(x=>[x.id,x.f,x.party,x.src,x.at,x.ai=='待 AI 檢視'?`<span class="chip y">待 AI 檢視</span>${ro()?'':` <button class="btn" ${A('aiView',x.id)}>🤖 AI 檢視</button>`}`:x.ai=='AI 檢視中'?'⏳ AI 檢視中':`<span class="chip g">已檢視</span> <button class="btn s" ${A('ordShow',x.id)}>檢視內容</button>`,x.tx?`<a href="#" ${A('txgoLink',TX.findIndex(t=>t.id==x.tx))}>${x.tx}</a>`:x.ai=='已檢視'&&!ro()?`<button class="btn g" ${A('ordStart',x.id)}>▶ 啟動後續作業</button>`:'—']),i=>'')}
function aiView(id){const x=ORD.find(r=>r.id==id);x.ai='AI 檢視中';render();setTimeout(()=>{x.ai='已檢視';if(x.party.startsWith('（'))x.party=x.k=='O2C'?'裕民電機股份有限公司':'長興化學股份有限公司';render();ordShow(id)},900)}
function ordShow(id){const x=ORD.find(r=>r.id==id);const sp=SUP.find(s=>s.n==x.party);drawer(`<h3>AI 檢視結果：${x.id} ${RO_TAG}</h3><div class="muted">${x.f}｜${x.party}</div>`+dtbl(x.k=='O2C'?[['單據類型','客戶採購單（等同本公司訂單）'],['客戶',x.party+'｜客戶主檔 ✔（98%）'],['品項／數量','RZ-AX200 × 500｜產品主檔 ✔'],['金額','NT$ 2,400,000｜價格表 ✔'],['交期',PD('2027-02-28')+'｜產能檢查待執行']]:[['單據類型','本公司對供應商採購單'],['供應商',x.party+'｜'+(sp?'供應商主檔 '+sp.id+'（'+sp.st+'）':'⚠ 主檔不存在')],['品項／數量','原料 CH-220 × 3 噸｜請購單 PR-26-0601 ✔'],['金額','NT$ 860,000｜預算檢查 ✔']])+`<div class="card ai"><h4>🤖 AI 檢視摘要（AI 建議）</h4>主檔比對通過，可啟動後續作業。啟動後依序經 AI Control Tower、AI Assurance、AI CEO 預審，再依步驟送人類確認與核准。</div>`)}
function ordStart(id){const x=ORD.find(r=>r.id==id),p=x.k=='O2C'?'P-B01':'P-B02';const t={id:`TXN-${x.k}-26-${pad(SEQT[x.k]++)}`,p,party:x.party+(x.k=='O2C'?'（外部客戶）':'（外部供應商）'),doc:(x.k=='O2C'?'客戶採購單 ':'對供應商採購單 ')+x.f,amt:x.k=='O2C'?'NT$ 2,400,000':'NT$ 860,000',stage:1,appr:HUMAN[p].map(()=>0),late:{},exec:x.k=='O2C'?'AI COO 營運長（交期）':'AI CFO 財務長（付款）'};TX.push(t);x.tx=t.id;curTx=TX.length-1;go('txflow')}
const preIdx=t=>HUMAN[t.p].map((h,i)=>i).filter(i=>HUMAN[t.p][i][0]<=(PRECUT[t.p]||99));
const postIdx=t=>HUMAN[t.p].map((h,i)=>i).filter(i=>HUMAN[t.p][i][0]>(PRECUT[t.p]||99));
const needIdx=t=>(t.stage==4?preIdx(t):t.stage==6?postIdx(t):[]).filter(i=>!t.appr[i]);
PAGES.txflow=()=>{const t=TX[curTx]||TX[0],hs=HUMAN[t.p]||[],sk=txStuck(t),sid=t.stuck=='bank'?'bank':'tx'+t.id,st=stkGet(sid);
 let h=`<h2>交易執行中心</h2>`+help('每筆外部交易從單據辨識到完成的完整流程；寫回 ERP 一律經 AI UTCE。核准依流程步驟發生時才送出（例如 O2C #10 交付確認於出貨後）。','點選任一方框開啟右側說明；紅色卡住點選後可前往處理介面。')+(sk?`<div class="banner ${st&&st.esc?'esc':'r'}">${red(sid)}</div>`:'')+`<div class="tabs">${TX.map((x,i)=>`<button class="${x===t?'on':''}" ${A('setTx',i)}>${x.id}${txStuck(x)?' ⚠':''}</button>`).join('')}</div>
 <div class="card flex"><b>${t.party}</b><span>單據：${t.doc}</span><span>金額：${t.amt}</span><span class="chip">${t.p} ${PR[t.p][1]}</span><span>資料串連 ${info('資料串連')}：<a href="#" ${A('goLink','trace')}>COR-${t.id.slice(-4)}</a></span></div>
 <h3>整體流程</h3>${flowHTML(STAGES,t.stage,{hum:[4,6].includes(t.stage)&&needIdx(t).length?t.stage:undefined,stuck:sk?sid:null,esc:st&&st.esc})}`;
 h+=`<h3>AI Control Tower ${info('AI Control Tower')}</h3>${flowHTML(CHAIN,t.stage>=2?12:t.stage==1?4:0)}`;
 h+=`<h3>AI Assurance ${info('AI Assurance')}</h3>${flowHTML(ASM,t.stage>2?8:t.stage==2?(t.asm||0):0,{stuck:t.stage==2&&t.stuck?sid:null})}`;
 h+=`<h3>AI CEO 預審與高階功能分派 ${info('AI CEO 預審')}</h3><div class="card ai">${t.stage>=4?`🤖 AI CEO 判斷（AI 建議）：控制層檢查通過，確信驗證通過，<b>建議送人類核准</b>。分派：${dispName(t.exec)}。`:'尚未到達此階段'}</div>`;
 h+=`<h3>人類確認與核准 ${info('人類確認與核准')}</h3><div class="sum">AI 建議設定人類確認與核准數：${hs.length} 位（執行前 ${preIdx(t).length} 位、後續步驟 ${postIdx(t).length} 位）</div>`+tbl(['#','流程步驟','確認事項','核准人','通知方式','狀態','操作'],hs.map((x,i)=>{const pre=preIdx(t).includes(i),active=(pre&&t.stage==4)||(!pre&&t.stage==6),lt=t.late[i];return [i+1,'第 '+x[0]+' 步',x[1],'👤 '+dispName(x[2]),'Mail Agent 草稿信＋系統待辦',t.appr[i]?'<span class="chip g">已核准</span>':active?(lt?red('tx'+t.id,'待核准，'+escTxt(lt[0],lt[1])):'<span class="chip p">待核准</span>'):`<span class="chip">${pre?'未到':'未到（第 '+x[0]+' 步發生時才送核）'}</span>`,active&&!t.appr[i]&&!ro()?`<button class="btn" ${A('approve',i)}>核准</button><button class="btn s" ${A('alertMsg','已退回並記錄原因')}>退回</button>${lt?`<button class="btn s" ${A('delegate',i)}>轉代理人</button>`:''}`:'']}),i=>'',null,'txappr');
 return h};
function approve(i){const t=TX[curTx];t.appr[i]=1;delete t.late[i];MAIL.unshift({f:t.p=='P-B01'?'o2c.agent@ai.tpm.com.tw':'p2p.agent@ai.tpm.com.tw',to:HUMAN[t.p][i][2],cc:'—',s:'[已核准] '+t.id+' '+HUMAN[t.p][i][1],st:'核准已記錄'});LOG.unshift([ts(),RN0[role],'核准 '+t.id+' '+HUMAN[t.p][i][1]]);if(t.stage==4&&!needIdx(t).length)t.stage=5;render()}
function delegate(i){const t=TX[curTx],k=keyOf(HUMAN[t.p][i][2]),d=ESC.dlg[k];if(!d)return alert('未設定代理人，請至「授權、核准與升級設定」設定');alert('已轉交代理人 '+RN0[d]+'（原核准人保留紀錄）');LOG.unshift([ts(),RN0[role],t.id+' 轉代理人 '+RN0[d]]);t.late[i]=[t.late[i][0],t.late[i][0]];render()}
PAGES.mail=()=>`<h2>Mail Agent 信件 ${info('Mail Agent')}</h2>`+help('每個流程有 AI 專屬信箱；先寄草稿信給核准人，核准後寄出正式信件給外部對象並副本核准人。','信件全數留存為證據；點選可檢視。')+tbl(['AI 帳號','流程','狀態'],[['o2c.agent@ai.tpm.com.tw','P-B01 O2C','啟用'],['p2p.agent@ai.tpm.com.tw','P-B02 P2P','啟用'],['r2r.agent@ai.tpm.com.tw','P-C01 R2R','啟用']])+`<h3>信件</h3>`+tbl(['寄件 AI 帳號','收件人','副本','主旨','狀態'],MAIL.map(m=>[m.f,dispName(m.to),m.cc,m.s,m.st]));
PAGES.human=()=>{let a=0,b=0;const rows=Object.keys(ENABLED).map(k=>{const n=(HUMAN[k]||[]).length,x=BEFORE[k]||0;a+=n;b+=x;return [k+' '+PR[k][1],PR[k][0],ENABLED[k],(HUMAN[k]||[]).map(h=>`#${h[0]} ${h[1]}：👤 ${dispName(h[2])}`).join('<br>'),n,x,x-n>0?`<span class="chip y">${x-n} 人</span>`:'0']});
 return `<h2>人力規劃（人類確認配置檢視） ${info('人力調整規劃')}</h2>`+help('比較 AI 建議設定人類確認與核准數與導入前作業人數，提早規劃人員調整。','本頁只供檢視；設定在「授權、核准與升級設定」。')+`<div class="sum">AI 建議設定人類確認與核准數合計：${a} 位（${Object.keys(ENABLED).length} 項流程）；導入前作業人數 ${b} 人；可規劃調整 ${b-a} 人。</div>`+(can('auth')?`<button class="btn s" ${A('go','authset')}>前往授權與核准設定 →</button>`:'')+tbl(['流程','名稱','版本','確認／核准節點','AI 建議人數','導入前人數','可調整人力'],rows)};
PAGES.exec=()=>`<h2>AI CEO 與高階功能（16 角色）</h2>`+help('AI CEO 彙整全公司 AI 執行結果並預審送核事項，再依性質分派給各高階 AI 功能（AI CRO 與 AI CCO 分開）。','AI CEO 預審屬 AI 建議；正式核准由人類負責。')+tbl(['高階 AI 功能','分派中事項','今日自主完成'],[['董事會（唯讀）','議案 2 案（P-D01）','—'],['董事長','董事會議程確認 1 項','—'],['AI CEO 執行長','跨部門 2 項','—'],['AI CSO 策略長','年度策略追蹤 1 項','2'],['AI CFO 財務長','TXN-O2C-26-0091、付款暫停 1 筆、門檻核定 1 項','46'],['AI COO 營運長','交期／產能 3 項、庫存差異 1 筆','38'],['AI CHRO 人資長','人力調整規劃 1 項（不含個別薪酬）','4'],['AI CSuO 永續長','I02 勾稽差異','5'],['AI CIO 資訊長','ERP 連接器逾時 1 項','6'],['AI CTO 技術長','工程變更 1 項','2'],['AI CISO 資安長','異常登入 1 項','3'],['AI CRO 風險長','銀行帳戶異動、高風險供應商','4'],['AI CCO 法遵長','制裁名單複核 1 項','3'],['AI CLO 法務長','對外訴訟 1 案','1'],['AI CGO 治理長','議案 4 案','—'],['AI CAO 稽核長','控制測試 2 項（獨立）','—']].map(r=>['🤖 '+dispName(r[0]),r[1],r[2]]));
PAGES.dash=()=>`<h2>${RN[role]} Dashboard</h2>`+help('依職務呈現指標與 AI CEO 分派事項；兼任者合併呈現。','點選指標開啟說明與下鑽；紅字可前往處理。')+(['BOD','Chairman','CEO','CFO','COO'].includes(role)?stkBanner():'')+`<div class="grid">${[['營收（YTD）','NT$ 12,860,000,000'],['營業利益率','11.4%'],['待決事項','6 項'],['AI 自主完成率','87%']].map(k=>`<div class="kpi" role="button" tabindex="0" ${A('viewStage',k[0],k[1],'組成明細 → 分錄 → 來源單據')}><div class="l">${k[0]}</div><div class="v">${k[1]}</div></div>`).join('')}</div>`+(role=='CHRO'?'<div class="banner i">個別薪酬資料任何人（含董事長）均不可查看；僅提供彙總指標。</div>':'');
PAGES.actions=()=>`<h2>行動追蹤</h2>`+help('追蹤決議與改善行動。','逾期以紅色標示並逐級升級。')+tbl(['行動','負責人','狀態'],[['廠區 B 節能改善',dispName('AI COO 營運長'),'進行中'],['存貨盤點缺失改善',dispName('AI COO 營運長'),'<span class="red">⚠ 逾期 12 天</span> <span class="chip e">已升級</span>']]);
let THR={ver:1,st:'待核定',by:null,reason:'',tiers:[['A 級（自動調整）','≤ NT$ 50,000','🤖 AI 自動調整並記錄'],['B 級','NT$ 50,001～300,000','👤 AI COO 營運長核准'],['C 級','NT$ 300,001～1,000,000','👤 AI COO 營運長＋AI CFO 財務長核准'],['D 級','> NT$ 1,000,000','👤 AI CEO 執行長核准，並通報 AI CAO 稽核長']]};
PAGES.thr=()=>`<h2>門檻建議器（AI 建議，待企業核定） ${info('門檻建議器')}</h2>`+help('依貴公司自己的歷史資料建議分級門檻（例：庫存差異依金額分級），提供判斷與決策的參考數據。','檢視 AI 分析 → 模擬 → 👤 核定（記錄核定人、版本、理由）→ 生效 → 每季重新檢視。')+
 `<h3>庫存差異調整分級（THR-INV-01 v${THR.ver}）<span class="chip ${THR.st=='已核定'?'g':'y'}">${THR.st}</span></h3>`+tbl(['等級','差異金額','處理方式'],THR.tiers)+
 `<div class="card ai"><h4>🤖 AI 分析依據（AI 建議）</h4>${tbl(['項目','值'],[['資料期間','過去 24 個月循環盤點'],['差異筆數','1,842 筆'],['金額分布','P80：NT$ 42,000；P95：NT$ 265,000；P99：NT$ 910,000'],['A 級自動調整影響','約 80% 筆數免人工，金額占比約 9%'],['異常集中','倉別 W03、料號群 RZ-CB 占 C／D 級 61%（建議納入稽核抽查）']])}</div>`+
 `<h3>門檻模擬</h3><label>A 級上限（元）<input id="thrA" type="number" value="50000" style="width:120px"></label> <button class="btn s" ${A('thrSim')}>模擬</button>`+
 (THR.st!='已核定'&&effRoles(role).some(r=>['CFO','COO','CEO'].includes(r))?`<div class="card"><label>核定理由 <input id="thrR" style="width:60%" value="依 24 個月分布，P80 作為自動調整上限"></label><br><button class="btn" ${A('thrApprove')}>👤 核定並生效</button></div>`:THR.st=='已核定'?`<div class="banner g">已由 ${THR.by} 核定（v${THR.ver}）：${THR.reason}；每季重新檢視。</div>`:'');
PAGES.tower=()=>`<h2>AI Control Tower 控制塔 ${info('AI Control Tower')}</h2>`+help('所有 AI 作業、工具、API 與 ERP 寫入均經 12 步控制。','點選步驟開啟右側說明。')+flowHTML(CHAIN,5,{hum:5})+tbl(['控制','今日'],[['通過','1,284'],['擋下（政策）','3'],['擋下（權限）','1'],['送人類核准','17']]);
PAGES.assure=()=>`<h2>AI Assurance 確信 ${info('AI Assurance')}</h2>`+help('8 模組確信；Agent 新版本或自主等級升級前須通過。','點選步驟開啟右側說明。')+flowHTML(ASM,8)+tbl(['Agent','版本','結果'],[['O2C Agent','v3.2','通過'],['P2P Agent','v2.9','瑞智測試中（未推送）'],['IA-MFG-02 品質追溯與召回（進階產業 Agent）','v1.0','通過（含產業驗證資料集）']]);
PAGES.auto=()=>`<h2>AI Autonomy 自主管理</h2>`+help('L1 輔助、L2 協作、L3 受控、L4 條件自主、L5 自適應；本租戶上限 L4（L5 須董事會核准）。','升級須 AI Assurance 結果與權責核准。')+flowHTML(AUTOF,4,{hum:4})+tbl(['流程','目前等級','上限'],[['P-B01 O2C','L3','L4'],['P-B02 P2P','L3','L4'],['P-C01 R2R','L2','L4']]);
PAGES.aipol=()=>`<h2>AI 政策與合規（ISO/IEC 42001）</h2>`+help('AI 政策、風險、透明度與證據保存。','認證狀態以實際有效證書為準。')+tbl(['項目','狀態'],[['AI 政策','v1.3（'+PM(-2)+' 核准）'],['AI 輸出標示','全部標示「AI 建議」'],['證據保存','10 年'],['ISO/IEC 42001','導入中（未取得前不得宣稱）']]);
PAGES.sod=()=>`<h2>職務分離規則</h2>`+help('AI UTCE 於執行前檢核職務分離；合併角色時另行檢核。','違反時擋下並通知 AI CAO。')+tbl(['規則','內容'],[['請購／核准','同一人不得請購又核准'],['付款','付款人工核准者不得維護銀行帳戶'],['銀行帳戶','獨立驗證者與獨立核准者不得同一人'],['角色合併',SODW.map(x=>RN0[x[0]]+'／'+RN0[x[1]]).join('、')+' 合併須補償控制']]);
PAGES.authset=()=>`<h2>授權、核准與升級設定</h2>`+help('設定各流程人類核准點、獨立核准人順位與企業指定、逐級升級倍數及代理人。','修改 → 寫入軌跡 → 生效。')+
 `<h3>流程核准點</h3>`+tbl(['流程','流程步驟','確認事項','核准人'],Object.keys(HUMAN).filter(k=>ENABLED[k]).flatMap(k=>HUMAN[k].map(h=>[k+' '+PR[k][1],'#'+h[0],h[1],dispName(h[2])])))+
 `<h3>獨立核准人（銀行帳戶／高風險供應商）</h3>`+tbl(['類型','順位','目前解析','企業指定'],[['銀行帳戶異動',CHAIN_BANK.map(r=>RN0[r]).join(' → '),bankApprover()?RN0[bankApprover().role]+'（'+bankApprover().via+'）':'<span class="red">缺少獨立核准人</span>',`<select ${AC('change','setBovr')}><option value="">（不指定）</option>${EXEC.filter(r=>!NEVER_APPROVE.includes(r)&&r!='CFO').map(r=>`<option value="${r}" ${BOVR==r?'selected':''}>${RN0[r]}</option>`).join('')}</select>`],['高風險供應商',CHAIN_SUP.map(r=>RN0[r]).join(' → '),(()=>{const s=SUP.find(x=>x.st=='Pending Approval');const a=s&&supApprover(s);return a?RN0[a.role]+'（'+a.via+'）':'—'})(),`<select ${AC('change','setSovr')}><option value="">（不指定）</option>${EXEC.filter(r=>!NEVER_APPROVE.includes(r)&&r!='CFO').map(r=>`<option value="${r}" ${SOVR==r?'selected':''}>${RN0[r]}</option>`).join('')}</select>`]],i=>'')+
 `<h3>逐級升級與代理人 ${info('延遲警示')}</h3>`+tbl(['級別','觸發','動作'],[['第 1 級',ESC.r1+' × SLA','提醒負責人（Mail Agent＋系統待辦）'],['第 2 級',ESC.r2+' × SLA','通知直屬主管；可轉代理人'],['第 3 級',ESC.r3+' × SLA','升級高階主管，標示深紅「已升級」']])+tbl(['核准人','代理人'],Object.entries(ESC.dlg).map(([k,v])=>[RN0[k],`<select ${AC('change','setDlg',k)}>${EXEC.filter(r=>r!=k&&!NEVER_APPROVE.includes(r)).map(r=>`<option value="${r}" ${v==r?'selected':''}>${RN0[r]}</option>`).join('')}</select>`]),i=>'');
function task(k,i){const st=PR[k][4][i],H=(HUMAN[k]||[]).some(h=>h[0]==i+1);drawer(`<h3>L4 任務定義：${st} ${RO_TAG} ${info('L4 任務')}</h3>`+dtbl([['任務識別碼','T-'+k.slice(2).replace('-','')+'-'+pad(i+1,2)+'-01'],['觸發條件','前一步完成事件或排程'],['輸入資料','流程實例資料、主檔、政策'],['前置條件','前一步完成條件已滿足'],['執行邏輯','🤖 '+PR[k][1]+' Agent 依規則執行'],['業務規則','依企業業務規則與門檻'],['輸出結果','結果資料與證據'],['責任 Agent','🤖 '+PR[k][1]+' Agent'],['控制規則','權限、核准、風險（經 AI Control Tower）'],['例外處理','例外轉人類或 Exception Manager'],['執行證據','Trace & Evidence（保存 10 年）'],['完成條件','輸出通過驗證並移交下一任務'],['自主等級','L3'],['人類核准點',H?'是':'否'],['SLA','依流程設定；逾時逐級升級']])+`<h4>作業說明</h4><div class="gl">${stepDesc(st,H)}</div>`)}
PAGES.proc=k=>{if(!ENABLED[k])return '<div class="banner w">本服務尚未導入。</div>';const [n,ab,en,g,steps]=PR[k],ver=ENABLED[k];
 if(k=='P-C01')return r2r();
 const cur=Math.floor(steps.length*.55),hs=HUMAN[k]||[],isH=i=>hs.some(x=>x[0]==i+1),sk=PSTUCK[k],erpS=k=='P-C05'&&ERP.st!='ok';
 let h=`<h2>${k} ${ab} ${n}</h2><div class="sub">${en}　<span class="chip b">${ver}</span> <span class="chip">${PCN[pClass(k)]}</span></div><div class="sum">AI 建議設定人類確認與核准數：${hs.length} 位（${hs.map(x=>'#'+x[0]+' '+x[1]).join('、')||'—'}）</div>`+help(`${n}共 ${steps.length} 步，由 ${ab} Agent 自主執行（🤖）；紫框為人類確認點（👤）。`,'點選步驟開啟 L4 任務定義；紅色卡住點選後可前往處理。')+
 (sk?fixBox('ps'+k,ro()?'<span class="muted">唯讀角色無法核准</span>':`<button class="btn" ${A('psFix',k)}>👤 核准（${dispName(PSTUCK[k].who)}）</button>`+(k=='P-B06'?` <button class="btn s" ${A('go','thr')}>查看門檻建議器（AI 建議）→</button>`:'')):'')+(erpS?`<div class="banner r">${red('erp')}</div>`:'')+(k=='P-D06'?`<div class="tabs"><button class="on">流程作業</button><button ${A('go','transform')}>永續轉型管理循環</button></div>`:'')+
 `<div class="flow">${steps.map((s,i)=>{let cls=i<cur?'done':i==cur?(isH(i)?'hum':'run'):'';let st=i<cur?'✔ 已執行':i==cur?(isH(i)?'👤 待人類核准':'⏳ 執行中'):'○ 尚未開始';let clk=A('task',k,i);const sid=sk?'ps'+k:erpS?'erp':null;if(i==cur&&sid){const S=stkGet(sid);cls=S&&S.lv>=3?'esc':'stuck';st='⚠ '+S.m+' <u>處理 ›</u>';clk=A('stkOpen',sid)}
  return `<div class="st ${cls}" role="button" tabindex="0" ${clk}><b>${i+1}. ${isH(i)?'👤':'🤖'} ${s}</b><small>${st}</small></div>`}).join('')}</div>`+(k=='P-D06'?'<div class="muted">邊界：本流程至第 9 步資料驗證止，第 10 步移交 R2R S 線揭露。</div>':'')+(k=='P-C05'?'<div class="muted">邊界：資安事件由 P-D05 負責，一般服務事件由 P-C05 負責，兩者設移交機制。</div>':'');return h};
function psFix(k){if(k=='P-B06'&&THR.st!='已核定'&&!confirm('門檻尚未核定：本筆將以個案核准處理，並建議盡快核定門檻。確定核准？'))return;delete PSTUCK[k];LOG.unshift([ts(),RN0[role],k+' 核准']);render()}
const R2R={F:['F01 原始交易取得','F02 資料蒐集及驗證','F03 會計科目及規則判斷','F04 分錄產生','F05 分錄覆核及核准','F06 子帳處理','F07 總帳過帳','F08 子帳與總帳核對','F09 科目對帳','F10 關係人交易對帳','F11 應計及調整分錄','F12 期間結帳','F13 合併報表','F14 財務報表編製','F15 財務分析','F16 揭露資料準備','F17 報表審查及核准','F18 稽核證據彙整','F19 財務報導發布'],S:['S01 準則及法規適用性判斷','S02 永續資料蒐集','S03 資料品質檢核','S04 財務重大性評估','S05 永續風險與機會分析','S06 永續指標衡量及計算','S07 永續財務影響分析','S08 目標與績效比較','S09 永續揭露編製','S10 審核','S11 核准及對外報導'],I:['I01 財務與永續資訊連結','I02 財務與永續資訊勾稽','I03 整合績效分析','I04 整合揭露編製','I05 管理階層審查及核准','I06 稽核證據及外部確信支援','I07 整合報導發布'],R:['R01 報告義務判定','R02 報導行事曆','R03 內容來源組裝','R04 會計師查核或核閱協作','R05 跨報告一致性檢查','R06 審計委員會及董事會議案','R07 定稿及申報','R08 歸檔及證據']};
const RN2={F:'F 線 財務報導（IFRS Accounting Standards）',S:'S 線 永續報導（IFRS S1／S2）',I:'I 線 整合報導',R:'R 線 法定報告編製'};
function r2r(){const s=R2R[rtab],cur={F:11,S:6,I:1,R:2}[rtab];return `<h2>P-C01 R2R 財務與永續資訊整合報導 ${info('R2R 四線')}</h2><div class="sub">Record-to-Report　<span class="chip b">${ENABLED['P-C01']}</span> <span class="chip">特大型（一項流程、四條工作線、共 45 步）</span></div>`+help('O2C、P2P 傳入會計資料；R2R 負責會計記錄、財務、永續、整合與法定報導。','切換工作線；點選步驟開啟說明。')+`<div class="tabs">${Object.keys(R2R).map(k=>`<button class="${rtab==k?'on':''}" ${A('setRtab',k)}>${RN2[k]}（${R2R[k].length} 步）</button>`).join('')}</div>`+flowHTML(s.map(x=>[x,'',/核准|審核|董事會/.test(x)?'H':'A']),cur)+(rtab=='I'?'<div class="banner w">I02 勾稽差異：永續範疇二排放與能源費用分錄不一致（AI CSuO 處理中）</div>':'')}
PAGES.transform=()=>`<h2>永續轉型管理循環（P-D06）</h2>`+help('獨立於 ESG 作業流程的轉型循環。','點選步驟開啟說明。')+flowHTML(['風險及機會辨識','評估','因應對策規劃',['核准及資源配置','','H'],'落實到營運','監控','報導及揭露','回饋及重新評估'],4)+`<button class="btn s" ${A('go','proc:P-D06')}>← 回 ESG 流程</button>`;
PAGES.trace=()=>`<h2>跨流程資料串連 ${info('資料串連')}</h2>`+help('以 Correlation ID 前後追溯：單據 → 交易 → ERP → 分錄 → 報表 → 證據。','點選列開啟說明。')+tbl(['Correlation','來源單據','交易','ERP 同步','R2R 分錄','證據'],[['COR-0091','PO-TJ-77812','TXN-O2C-26-0091','TRX-26122702（'+(ERP.st=='ok'?'Success':'Failed')+'）','待產生','EV-0091'],['COR-0412','PO-P-0412','TXN-P2P-26-0412','TRX-26122701 Success','待付款','EV-0412'],['COR-0090','PO-TJ-77650','TXN-O2C-26-0090','TRX-26122703 Reconciled','JE-26-12-0331','EV-0090']]);
PAGES.agents=()=>`<h2>AI Agent 作業名冊</h2>`+help('各流程主責及支援 Agent（瑞智統一更新為最新版本）。','點選列開啟說明。')+tbl(['Agent','類型','負責流程','版本','自主等級'],[['🤖 O2C Agent','Process','P-B01','v3.2','L3'],['🤖 P2P Agent','Process','P-B02','v2.8（v2.9 瑞智測試中）','L3'],['🤖 R2R Agent','Process','P-C01','v2.1','L2'],['🤖 Validation Agent','Control','全部','v1.4','—'],['🤖 Mail Agent','Integration','O2C／P2P／R2R','v1.1','—'],['🤖 Master Data Agent','Specialist','MDM-01～03','v1.0','—'],['🤖 IA-MFG-02 品質追溯與召回','產業（進階）','P-B09／P-B05','v1.0','L3'],['🤖 AI CEO','Executive','高階功能','v1.0','—']]);
PAGES.factory=()=>`<h2>AI 營運廠房（建模／組裝／部署）</h2>`+help('Business Objective → Process Discovery → Process Modeling → AI Process Design → Agent Assembly → Assurance → Deployment → Operation → Optimization → Continuous Improvement。','客製化需求請洽瑞智專業服務。')+flowHTML(['Business Objective','Process Discovery','Process Modeling','AI Process Design','Agent Assembly',['Assurance','','H'],['Deployment','','H'],'Operation','Optimization','Continuous Improvement'],7);

// ===== 客戶端 v20.4：主檔、整合、服務與費用 =====
PAGES.afeHome=()=>areaHome('afe',[['sup','MDM-01 供應商主檔','建檔、分級核准、制裁名單比對'],['bank','MDM-02 銀行帳戶主檔','異動 10 步、獨立驗證與核准'],['omd','MDM-03 其他主檔','客戶、料號、會計科目'],['idm','身分與存取','SSO／MFA／帳號'],['bgauth','瑞智例外存取授權','最小範圍、限時、全程記錄'],['erp','INT-01 ERP 連線管理','連接器設定與憑證'],['map','INT-02 資料對應與同步','欄位對應、同步紀錄'],['mon','INT-03 整合監控與異常','失敗、重試、對帳']]);
PAGES.sup=()=>`<h2>MDM-01 供應商主檔 ${info('供應商分級核准')}</h2>`+help('供應商建檔、分級與核准；統編重複不可建檔，制裁名單比對必做。','點選列檢視；高風險供應商需獨立核准人。')+stkBanner(stkList().filter(x=>x.id=='sup'))+
 tbl(['編號','名稱','統一編號','風險','制裁名單','狀態','操作'],SUP.map((s,i)=>[s.id,s.n,s.tax,s.risk,s.sanc,s.st=='Active'?'<span class="chip g">啟用</span>':'<span class="chip p">待核准</span>',s.st=='Pending Approval'&&!ro()&&can('mdm')?`<button class="btn" ${A('supOK',i)}>👤 獨立核准</button>`:'']),i=>'')+(ro()?'':`<h3>新增供應商</h3><label>名稱 <input id="sn" value="宏遠精密有限公司"></label> <label>統一編號 <input id="stx" value="99887766" style="width:110px"></label> <button class="btn s" ${A('supAdd')}>建立（送核）</button>`);
function supOK(i){const s=SUP[i],a=supApprover(s);if(!a)return stkOpen('sup');if(effRoles(role).includes(s.req)||effRoles(role).includes('REV'))return alert('職務分離：申請人或覆核人不得擔任獨立核准人');s.appr.forEach(x=>x.ok=1);s.st='Active';LOG.unshift([ts(),RN0[role],'獨立核准 '+s.id]);render()}
function supAdd(){const n=$('#sn').value.trim(),t=$('#stx').value.trim();if(!/^\d{8}$/.test(t))return alert('統一編號須為 8 碼數字');if(SUP.some(s=>s.tax==t))return alert('統一編號重複，不可建檔');SUP.push({id:'SUP-'+pad(SUP.length+8),n,tax:t,risk:'低',st:'Pending Approval',sanc:'無命中',req:role,appr:[{k:'REV',who:'覆核人員',ok:0}]});render()}
PAGES.bank=()=>{const bs=stkGet('bank');return `<h2>MDM-02 銀行帳戶主檔 ${info('銀行帳戶異動')}</h2>`+help('新增或變更銀行帳戶須完成 10 步；帳號遮罩顯示，完整帳號限時查看並留紀錄。','建立異動申請 → AI 風險評估 → 👤 獨立驗證 → 👤 獨立核准 → AI UTCE → ERP 同步 → 啟用。')+(bs?fixBox('bank'):'')+
 tbl(['編號','供應商','銀行','帳號','狀態','建立日'],BANK.map(b=>[b.id,b.sup,b.bank,BKSHOW==b.id?b.acct+' <span class="chip y">限時顯示</span>':mask(b.acct)+(can('mdm')?` <button class="btn s" ${A('bkRevealStop',b.id)}>查看完整帳號</button>`:''),b.st,b.at]),i=>'')+
 `<h3>異動流程：鴻達材料有限公司</h3>`+flowHTML(BCRF,BCR?BCR.i:0,{hum:BCR&&[4,5].includes(BCR.i)?BCR.i:undefined,stuck:bs?'bank':null})+
 (ro()?'':!BCR?`<button class="btn" ${A('bcrCreate')}>建立銀行帳戶異動申請</button>`:BCR.i<10?`<button class="btn" ${A('bkNext')}>${BCR.i==4?'👤 完成獨立驗證（已回撥）':BCR.i==5?'👤 獨立核准':'▶ 推進下一步'}</button>`:'<div class="banner g">帳戶已啟用，可付款。</div>')+(BKVIEW.length?`<h3>完整帳號查看紀錄</h3>`+tbl(['時間','人員','帳戶'],BKVIEW):'')};
function bkReveal(id){BKSHOW=id;BKVIEW.unshift([ts(),RN0[role],id]);render();setTimeout(()=>{BKSHOW=null;if(page=='bank')render()},15000)}
function bkNext(){if(BCR.i==5){const a=bankApprover();if(!a)return stkOpen('bank');if(!effRoles(role).includes(a.role))return alert('本步驟須由 '+RN0[a.role]+' 獨立核准')}if(BCR.i==4&&effRoles(role).includes('CFO'))return alert('職務分離：AI CFO 不得擔任銀行帳戶獨立驗證');if(BCR.i==7&&ERP.st!='ok')return stkOpen('erp');BCR.i++;LOG.unshift([ts(),RN0[role],'BCR-26-0031 → '+(Array.isArray(BCRF[BCR.i])?BCRF[BCR.i][0]:BCRF[BCR.i]||'完成')]);if(BCR.i>=10){BANK.push({id:'BA-0003',sup:'SUP-0002 鴻達材料有限公司',bank:'合作金庫 006',acct:'778899001122',st:'Verified',at:fd(TODAY)});const t=TX.find(x=>x.stuck=='bank');if(t){t.stuck=null;t.stage=3}}render()}
PAGES.omd=()=>`<h2>MDM-03 其他主檔</h2>`+help('客戶、料號、會計科目等主檔；由 Master Data Agent 檢核品質。','點選列檢視。')+tbl(['主檔','筆數','品質分數','最近同步'],[['客戶主檔','2,184','98.6%',MD('12-27')+' 06:00'],['料號主檔','18,420','97.9%',MD('12-27')+' 06:00'],['會計科目','1,036','100%',MD('12-26')+' 22:00'],['員工主檔（不含個別薪酬）','1,512','99.2%',MD('12-27')+' 05:00']]);
PAGES.idm=()=>`<h2>身分與存取（SSO／MFA／帳號）</h2>`+help('企業單一登入、多因子驗證與帳號生命週期；H2R 離職時自動撤銷權限。','點選列檢視。')+tbl(['項目','設定'],[['SSO','Microsoft Entra ID（SAML 2.0）'],['MFA','全員強制'],['帳號數','1,512 人類帳號；42 AI Agent 身分'],['離職撤銷','P-C02 第 11 步觸發，即時撤銷'],['特權帳號','每季審查']]);
let BGA=[{id:'BGA-26-014',who:'瑞智工程師 李○○',scope:'CON-01 連接器日誌（唯讀）',from:MD('12-27')+' 09:00',to:MD('12-27')+' 13:00',st:'已授權（限時）',inc:'INC-INT-0031'}];
PAGES.bgauth=()=>`<h2>瑞智例外存取授權 ${info('例外存取')}</h2>`+help('瑞智技術支援存取貴公司環境須經 AI CIO 授權；最小範圍、限時、全程記錄，結束自動撤銷。','檢視申請 → 👤 授權／拒絕。')+tbl(['編號','申請人','範圍','期間','事件','狀態','操作'],BGA.map((b,i)=>[b.id,b.who,b.scope,b.from+'～'+b.to,b.inc,b.st,b.st=='待授權'&&effRoles(role).includes('CIO')?`<button class="btn" ${A('bgaSet',i,'已授權（限時）')}>👤 授權</button><button class="btn s" ${A('bgaSet',i,'已拒絕')}>拒絕</button>`:'']),i=>'')+(ro()?'':`<button class="btn s" ${A('bgaAdd')}>模擬瑞智提出申請</button>`);
PAGES.export=()=>`<h2>資料下載與保存</h2>`+help('貴公司資料可依權限匯出；證據保存最低 5 年（本租戶 10 年）。','申請匯出 → 核准 → 加浮水印下載並留紀錄。')+tbl(['項目','內容'],[['證據保存','10 年（WORM）'],['匯出格式','CSV／JSON／PDF'],['匯出核准','AI CIO 資訊長'],['終止合約','提供完整資料匯出後刪除並出具刪除證明']]);
PAGES.erp=()=>`<h2>INT-01 ERP 連線管理 ${info('ERP 寫入')}</h2>`+help('管理 ERP 連接器、驗證方式與憑證到期。','點選列檢視；憑證 30 天內到期以黃色提醒。')+(ERP.st!='ok'?`<div class="banner r">${red('erp')}</div>`:'')+tbl(['編號','系統','產品','版本','部署','環境','驗證','憑證到期','狀態'],CONN.map(c=>[c.id,c.sys,c.prod,c.ver,c.dep,c.env,c.auth,c.cert<PD('2027-01-27')?`<span class="chip y">${c.cert}</span>`:c.cert,c.id=='CON-01'&&ERP.st!='ok'?red('erp',conSt(c)):'<span class="chip g">'+conSt(c)+'</span>']),i=>'');
PAGES.map=()=>`<h2>INT-02 資料對應與同步</h2>`+help('MINDNEX 物件與 ERP 欄位對應；冪等鍵防止重複建立。','點選列檢視細部。')+tbl(['物件','MINDNEX 欄位','ERP 欄位','轉換'],[['Sales Order','order.customerId','SoldToParty','主檔對照'],['Sales Order','order.amount','TotalNetAmount','幣別 TWD'],['Purchase Order','po.supplierId','Supplier','主檔對照'],['Supplier Master','supplier.taxId','TaxNumber1','8 碼檢核']])+`<h3>同步紀錄</h3>`+tbl(['交易','Correlation','冪等鍵','來源','目的','物件','時間','狀態'],SYNC.map(s=>[s.id,s.cor,s.idem,s.src,s.dst,s.obj,s.at,s.st=='Failed'?red('erp',s.st):s.st]));
PAGES.mon=()=>{const f=SYNC.filter(s=>s.st=='Failed');return `<h2>INT-03 整合監控與異常</h2>`+help('監控同步失敗、重試與對帳；無法自行排除時轉瑞智事件。','重試 → 轉瑞智事件 → 瑞智修正 → 重試並對帳。')+(ERP.st!='ok'?fixBox('erp',ro()?'':ERP.st=='timeout'?`<button class="btn" ${A('erpRetry')}>重試（${ERP.retry}）</button> <button class="btn s" ${A('erpSet','incident')}>轉瑞智事件（P2）</button>`:ERP.st=='incident'?`<button class="btn s" ${A('erpSet','fixed')}>模擬：瑞智已修正</button>`:`<button class="btn" ${A('erpOk')}>重試並對帳</button>`):'<div class="banner g">全部連線正常。</div>')+tbl(['交易','物件','錯誤碼','訊息','狀態'],f.map(s=>[s.id,s.obj,s.code,s.msg,red('erp',s.st)]))};
// ---- 服務與費用 ----
const SVC=[['A 平台核心與 AI Control Tower','完整版'],['B AI 營運流程模組',Object.keys(ENABLED).length+' 項流程（見下表）'],['C AI Executive Intelligence（16 角色）','完整版'],['D AI Assurance 進階','完整版'],['E ERP 連線','2 條（SAP S/4HANA 正式、HRM）'],['產業 Agent','IA-MFG-02 品質追溯與召回（進階）'],['H 支援','7×12（隨 A 附送）＋升級 7×24＋加購 P1～P2']];
PAGES.plan=()=>`<h2>已導入的服務與版本</h2>`+help('僅顯示貴公司已導入的服務；未導入項目不顯示。所有客戶一律使用最新版本。','點選列檢視說明。')+tbl(['服務','版本／範圍'],SVC)+`<h3>已導入流程</h3>`+tbl(['流程','名稱','分級','版本'],Object.keys(ENABLED).map(k=>[k+' '+PR[k][1],PR[k][0],PCN[pClass(k)],ENABLED[k]]))+`<div class="banner i">${INFO['版本更新']}</div>`;
PAGES.accept=()=>`<h2>導入驗收</h2>`+help('導入里程碑與驗收紀錄。','由貴公司指定驗收人簽認。')+tbl(['里程碑','內容','狀態'],[['M1 簽約','啟動導入','已完成'],['M2 UAT 完成、正式上線','15 項流程上線','已驗收（'+PD('2026-11-14')+'）'],['M3 穩定運行 30 天','穩定運行與 SLA 達成','進行中（預計 '+PD('2026-12-31')+'）']]);
let TKT=[{id:'INC-INT-0031',lv:'P2',t:'CON-01 ERP 連線逾時',at:MD('12-27')+' 08:20',st:'瑞智處理中',resp:'2 小時內',who:'瑞智工程師 李○○'},{id:'REQ-0288',lv:'P4',t:'報表欄位操作諮詢',at:MD('12-26')+' 10:05',st:'已結案',resp:'2 個工作天內',who:'瑞智支援 王○○'}];
PAGES.sla=()=>`<h2>支援、事件與 SLA ${info('支援')}</h2>`+help('提報事件、追蹤回應時間；事件分級 '+INFO['事件分級'],'選擇等級與說明 → 提報 → 瑞智工程師接收提醒後處理。')+tbl(['項目','內容'],[['支援方案','7×12（08:30～21:30，P3～P4）隨 A 附送；升級 7×24；加購 P1～P2'],['P1 重大','30 分鐘內回應'],['P2 嚴重','2 小時內回應'],['P3 一般','1 個工作天內'],['P4 諮詢','2 個工作天內']])+`<h3>事件與服務請求</h3>`+tbl(['編號','等級','主旨','提報時間','回應時限','處理人','狀態'],TKT.map(x=>[x.id,x.lv,x.t,x.at,x.resp,x.who,x.st]))+(ro()?'':`<h3>提報事件</h3><select id="tl"><option>P1</option><option>P2</option><option selected>P3</option><option>P4</option></select> <input id="tt" style="width:50%" value="AI Agent 回覆內容異常"> <button class="btn" ${A('tktAdd')}>提報</button>`);
let FCHK={};
PAGES.fees=()=>{const s=bSum(BILL.lines),over=Math.max(0,BILL.used-BILL.quota-BILL.carry);return `<h2>費用與用量 ${info('費用與用量')}</h2>`+help(INFO['費用與用量'],'檢視截至截止時點的費用 → 收到瑞智發票後，以發票號碼比對。')+
 `<div class="card flex"><span>計費期間：${BILL.period}</span><span>起算：${BILL.start}</span><span>截止時點：<b>${BILL.asof}</b></span><span class="chip g">與瑞智端同一資料來源</span></div>`+
 `<div class="grid">${[['本期累計（未稅）','NT$ '+N0(s)],['營業稅 5%','NT$ '+N0(tax5(s))],['含稅合計','NT$ '+N0(s+tax5(s))],['AI 使用額度已用','NT$ '+N0(BILL.used)+' ／ '+N0(BILL.quota+BILL.carry)],['超額（依用量）','NT$ '+N0(over)]].map(k=>`<div class="kpi" role="button" tabindex="0" ${A('viewStage',k[0],k[1],'截至 '+BILL.asof)}><div class="l">${k[0]}</div><div class="v">${k[1]}</div></div>`).join('')}</div>`+
 `<h3>費用明細</h3>`+tbl(['類別','項目','計價基礎','期間','金額（未稅）'],[...BILL.lines.map(l=>[{M:'月費',U:'用量',S:'服務'}[l[0]],l[1],l[2],l[3],N0(l[4])]),Object.assign(['合計','','','',N0(s)],{tot:1})],null,[4])+
 `<h3>AI 使用額度（依功能）</h3>`+tbl(['功能','已用（元）'],BILL.func)+`<div class="muted">內含額度 ${N0(BILL.quota)}／月；上月未用累積 ${N0(BILL.carry)}；月上限保護 ${N0(BILL.cap)}（達 80% 時通知 AI CFO）。</div>`+
 `<h3>瑞智發票與同步比對</h3>`+tbl(['發票號碼','項目','截止時點','開票日','到期日','未稅','付款日','比對'],BILL.hist.map(h=>[h.inv,h.item,h.cutoff,h.date,h.due,N0(h.untax),h.paid||'<span class="chip y">未付款</span>',FCHK[h.inv]?'<span class="chip g">✔ 一致</span>':`<button class="btn s" ${A('fchk',h.inv)}>比對</button>`]),i=>'',[5])};
let NRC=[['AI CFO 財務長','cfo@tpm.com.tw','必要'],['管理單位（總管理處）','admin@tpm.com.tw','必要'],['AI COO 營運長','coo@tpm.com.tw','選填']];
PAGES.notice=()=>`<h2>電子通知收件人 ${info('電子通知')}</h2>`+help(INFO['電子通知'],'新增或移除收件人；必要收件人不可移除。')+tbl(['角色／單位','電子郵件','類型','操作'],NRC.map((r,i)=>[r[0],r[1],r[2],r[2]=='必要'||ro()?'':`<button class="btn s" ${A('nrcDel',i)}>移除</button>`]),i=>'')+(ro()?'':`<label>角色 <input id="nr" value="AI CRO 風險長"></label> <label>Email <input id="ne" value="cro@tpm.com.tw"></label> <button class="btn s" ${A('nrcAdd')}>新增</button>`);
function fillRoles(){$('#role').innerHTML=Object.keys(RN0).map(r=>`<option value="${r}">${tr(RN0[r])}</option>`).join('')}
// ---- 動作表與事件委派：每個 data-act 名稱對應一個函式 (元素, 事件, ...參數)；回傳 false 等同行內的 return false ----
const ACT={
 go:(e,v,id)=>go(id),
 goLink:(e,v,id)=>{go(id);return false},
 txgo:(e,v,i)=>{curTx=i;go('txflow')},
 txgoLink:(e,v,i)=>{curTx=i;go('txflow');return false},
 setTx:(e,v,i)=>{curTx=i;render()},
 inboxDoc:(e,v,id)=>{otab='inbox';go('intake');showDoc(id)},
 closeM:()=>closeM(),closeD:()=>closeD(),dBack:()=>dBack(),
 closeThen:(e,v,name,...a)=>{closeM();return ACT[name](e,v,...a)},
 modalBg:(e,v)=>{if(v.target===e)closeM()},
 showInfoStop:(e,v,k)=>{v.stopPropagation();showInfo(k)},
 stkOpen:(e,v,id)=>stkOpen(id),
 stkOpenStop:(e,v,id)=>{v.stopPropagation();stkOpen(id)},
 nudge:(e,v,id)=>nudge(id),
 dField:e=>dField(e),viewRow:e=>viewRow(e),
 viewStage:(e,v,...a)=>viewStage(...a),viewStep:(e,v,...a)=>viewStep(...a),task:(e,v,k,i)=>task(k,i),
 navAll:()=>{NAVCACHE.forEach(s=>NC[s.key]=1);nav();trDom($('#nav'))},
 navNone:()=>{NC={};nav();trDom($('#nav'))},
 navToggle:(e,v,key)=>{NC[key]=!NC[key];nav();trDom($('#nav'))},
 toggleLang:()=>toggleLang(),
 setRoleSel:e=>setRole(e.value),
 mPropose:()=>mPropose(),mApply:()=>mApply(),mReject:()=>{MPEND=null;render()},mUndo:(e,v,h,m)=>mUndo(h,m),
 simToggle:()=>{sim=!sim;render()},
 setOtab:(e,v,k)=>{otab=k;render()},setRtab:(e,v,k)=>{rtab=k;render()},
 dragOver:(e,v)=>{v.preventDefault();e.classList.add('over')},
 dragLeave:e=>e.classList.remove('over'),
 dropF:(e,v,w)=>dropF(v,w),
 addFiles:(e,v,src,w)=>addF(e.files,src,w),
 showDoc:(e,v,id)=>showDoc(id),ibFix:(e,v,id)=>ibFix(id),ibAsk:(e,v,id)=>ibAsk(id),aiView:(e,v,id)=>aiView(id),
 ordShow:(e,v,id)=>ordShow(id),ordStart:(e,v,id)=>ordStart(id),
 approve:(e,v,i)=>approve(i),delegate:(e,v,i)=>delegate(i),alertMsg:(e,v,m)=>alert(m),
 thrSim:()=>{const x=+$('#thrA').value||0;alert('🤖 模擬（AI 建議）：A 級上限 '+x.toLocaleString('en-US')+' 元 → 免人工比例約 '+Math.min(99,Math.round(60+x/2500))+'%，自動調整金額占比約 '+Math.min(40,Math.round(x/5500))+'%')},
 thrApprove:()=>{THR.st='已核定';THR.by=RN0[role];THR.reason=$('#thrR').value;LOG.unshift([ts(),RN0[role],'核定 THR-INV-01 v'+THR.ver]);render()},
 setBovr:e=>{BOVR=e.value;render()},setSovr:e=>{SOVR=e.value;render()},setDlg:(e,v,k)=>{ESC.dlg[k]=e.value;render()},
 psFix:(e,v,k)=>psFix(k),supOK:(e,v,i)=>supOK(i),supAdd:()=>supAdd(),
 bkRevealStop:(e,v,id)=>{v.stopPropagation();bkReveal(id)},
 bcrCreate:()=>{BCR={id:'BCR-26-0031',i:3};LOG.unshift([ts(),RN0[role],'建立 BCR-26-0031']);render()},
 bkNext:()=>bkNext(),
 bgaSet:(e,v,i,st)=>{BGA[i].st=st;render()},
 bgaAdd:()=>{BGA.unshift({id:'BGA-26-0'+(15+BGA.length),who:'瑞智工程師 王○○',scope:'AI Agent 執行紀錄（唯讀）',from:MD('12-28')+' 09:00',to:MD('12-28')+' 12:00',st:'待授權',inc:'INC-AGT-0040'});render()},
 erpRetry:()=>{ERP.retry++;if(ERP.retry>=3){alert('已重試 3 次仍失敗，建議轉瑞智事件')}render()},
 erpSet:(e,v,st)=>{ERP.st=st;render()},
 erpOk:()=>{ERP.st='ok';SYNC.forEach(s=>{if(s.st=='Failed'){s.st='Reconciled'}});render()},
 tktAdd:()=>{TKT.unshift({id:'INC-'+pad(TKT.length+41),lv:$('#tl').value,t:$('#tt').value,at:MD('12-27')+' '+new Date().toTimeString().slice(0,5),st:'已受理',resp:{P1:'30 分鐘內',P2:'2 小時內',P3:'1 個工作天內',P4:'2 個工作天內'}[$('#tl').value],who:'瑞智值班工程師'});render()},
 fchk:(e,v,inv)=>{FCHK[inv]=1;LOG.unshift([ts(),RN0[role],'比對 '+inv+' 一致']);render()},
 nrcDel:(e,v,i)=>{NRC.splice(i,1);render()},
 nrcAdd:()=>{const m=$('#ne').value;if(!/^[^@\s]+@[^@\s]+$/.test(m))return alert('Email 格式錯誤');NRC.push([$('#nr').value,m,'選填']);render()}
};
// 一個監聽器處理所有事件；沿著事件路徑由內往外執行，行為與行內屬性的冒泡相同（stopPropagation 會停止往外）。
['click','change','dragover','dragleave','drop'].forEach(type=>{
 const attr=type=='click'?'act':'act'+type[0].toUpperCase()+type.slice(1);
 document.addEventListener(type,ev=>{
  let stopped=false;const sp=ev.stopPropagation.bind(ev);ev.stopPropagation=()=>{stopped=true;sp()};
  for(const el of ev.composedPath()){
   if(stopped)break;
   const name=el.dataset&&el.dataset[attr];if(!name||!ACT[name])continue;
   try{const args=el.dataset.args?JSON.parse(el.dataset.args):[];if(ACT[name](el,ev,...args)===false)ev.preventDefault()}
   catch(err){queueMicrotask(()=>{throw err})}
  }
 })});
window.onload=()=>{fillRoles();$('#role').value=role;setRole(role)};
