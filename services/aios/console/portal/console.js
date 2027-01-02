// XAIOS-317：示範操控台（docs/specs/ops-console.md 第 5.14 節）。資料只來自 GET /demo/state（每 2 秒，前一次讀完才讀下一次）。
// 所有文字都以 textContent 或文字節點寫入；通行碼由 demo-session.js 交付；沒有通行碼或伺服器回 401、403、404 時，不顯示任何示範控制。
// 真實 Agent（XAIOS-345）：先顯示預估花費、已花金額與上限，按確認才送出畫面上這兩個數字；伺服器說數字不同時顯示新數字再問一次。
(function(){
const REFRESH_MS=2000;
const PROCESSES=[['o2c','訂單到收款'],['p2p','採購到付款']];
const MODES={script:['啟動（腳本）','啟動腳本'],agent:['真實 Agent','啟動真實 Agent']};
const STATES={running:'進行中',queued:'排隊中',waiting:'等待核准',done:'已完成',rejected:'已退回',expired:'核准逾期',failed:'執行失敗',stopped:'已停止'};
const DISPATCHER={not_started:'尚未啟動',checking:'預檢中',running:'執行中',stopped:'已停止'};
const SERVERS=[['tracker','工單'],['erp','ERP'],['gateway','閘道'],['evidence','證據']];
const $=id=>document.getElementById(id);
const el=(tag,cls,...kids)=>{const e=document.createElement(tag);if(cls)e.className=cls;for(const k of kids){if(k==null||k===false)continue;e.append(k.nodeType?k:document.createTextNode(String(k)))}return e};
let shown='',state=null,busy=null,message=null,asking=null,denied=false;

function notice(text){$('notice').textContent=text||'';$('notice').hidden=!text}
function deny(){
 denied=true;$('controls').hidden=true;$('reset').hidden=true;$('confirm').hidden=true;$('outcome').hidden=true;$('catalog').replaceChildren();$('opened').replaceChildren();$('agent').replaceChildren();
 notice('這個視窗沒有有效的示範通行碼。請從啟動捷徑重新開啟操控台。');
}
async function call(path,options){
 const response=await fetch(path,{...options,cache:'no-store',headers:{...window.DemoSession.headers()},signal:AbortSignal.timeout(options&&options.method=='POST'?180000:10000)});
 if([401,403,404].includes(response.status)){window.DemoSession.clear();deny();return null}
 return {ok:response.ok,data:await response.json()};
}

const amounts=(key,from)=>({key,estimate_usd:from.estimate_usd,spent_usd:from.spent_usd,cap_usd:from.cap_usd});

// ---- 重來（XAIOS-346）：先在本頁問一次，列出執行中的真實 Agent；確認後才送出 {confirm: true} ----
let resetting=false;
function outcome(text){$('outcome').textContent=text||'';$('outcome').hidden=!text}
function lockReset(value){resetting=value;$('reset').disabled=value;draw()}
function ask(){
 outcome('');
 const agents=state&&state.agents||[];
 const yes=el('button',null,'確定重來'),no=el('button','agent','取消');
 yes.type=no.type='button';yes.id='confirm-yes';no.id='confirm-no';
 yes.addEventListener('click',reset);no.addEventListener('click',()=>{$('confirm').hidden=true});
 $('confirm').textContent='';
 $('confirm').append(
  el('p',null,el('b',null,'要重來嗎？')),
  el('p',null,'本次示範的案件會從畫面清掉，回到起點；舊資料保留在 previous 資料夾，不刪除。通行碼、連接埠與花費帳本不變。'),
  el('p',null,agents.length?'正在執行的真實 Agent（會一併停止）：':'目前沒有正在執行的真實 Agent。'),
  el('ul',null,...agents.map(name=>el('li',null,name))),
  // 派工程式執行中時一律說明：按下確定之前或停止途中，還可能開始一次新的執行。
  ...(agents.length||state&&state.agent&&state.agent.dispatcher==='running'?[el('p',null,'停止時若有真實 Agent 正在執行，仍以該次執行的上限全額記帳（每次最多 '+state.agent.per_run_usd+' 美元）。')]:[]),
  el('div','buttons',yes,no));
 $('confirm').hidden=false;no.focus();
}
async function reset(){
 if(resetting||busy)return;
 $('confirm').hidden=true;lockReset(true);outcome('重來中，請稍候…');
 try{
  const answer=await call('/demo/reset',{method:'POST',body:JSON.stringify({confirm:true})});
  if(!answer)return;
  if(answer.ok){message=null;asking=null;outcome('已重來，回到起點。')}
  else outcome(answer.data.reason||'重來失敗（系統錯誤），請看下方狀態。');
 }catch(error){outcome('沒有收到系統的回應，請看下方狀態確認是否已重來。')}
 finally{shown='';lockReset(false)}
 await read();
}
$('reset').addEventListener('click',ask);

async function start(item,mode,confirm){
 if(busy||resetting)return;
 busy={key:item.case,mode};message=null;asking=null;draw();
 try{
  const answer=await call('/demo/cases',{method:'POST',body:JSON.stringify({case:item.case,mode,confirm})});
  if(!answer)return;
  if(!answer.ok&&answer.data.estimate_usd!==undefined)asking=amounts(item.case,answer.data);
  message=answer.ok?{key:item.case,text:'已開案，產品畫面稍後出現這筆交易。'}:{key:item.case,bad:true,text:answer.data.reason||'開案失敗（系統錯誤）'};
 }catch(error){message={key:item.case,bad:true,text:'沒有收到系統的回應，請看下方案件清單確認是否已開案。'}}
 finally{busy=null;draw()}
 await read();
}

function card(item){
 const buttons=el('div','buttons'),reasons=[];
 for(const [mode,status] of Object.entries(item.modes)){
  const button=el('button',mode,MODES[mode][0]);
  button.type='button';button.dataset.case=item.case;button.dataset.mode=mode;
  button.disabled=!!busy||resetting||!status.startable;
  button.setAttribute('aria-label',MODES[mode][1]+' '+item.name);
  button.addEventListener('click',()=>{
   if(mode!='agent')return start(item,mode);
   message=null;asking=amounts(item.case,{...state.agent,estimate_usd:status.estimate_usd});draw();
  });
  buttons.append(button);
  if(!status.startable&&!reasons.includes(status.reason))reasons.push(status.reason);
 }
 const box=el('article','card',el('h4',null,item.name),el('p','meta','終點：'+item.end),el('p','meta','要人核准：'+item.approvals),buttons);
 box.dataset.case=item.case;
 for(const reason of reasons)box.append(el('p','refused','不能啟動：'+reason));
 if(asking&&asking.key==item.case){
  const shownNow=asking;
  const yes=el('button','confirm','確認花費並啟動');
  yes.type='button';yes.disabled=!!busy||resetting||!item.modes.agent.startable;
  yes.addEventListener('click',()=>start(item,'agent',{estimate_usd:shownNow.estimate_usd,spent_usd:shownNow.spent_usd}));
  box.append(el('div','ask',
   el('p','note','預估花費約 '+shownNow.estimate_usd+' 美元'),
   el('p','meta','本次啟動已花 '+shownNow.spent_usd+' 美元，上限 '+shownNow.cap_usd+' 美元'),yes));
 }
 if(busy&&busy.key==item.case)box.append(el('p','note',busy.mode=='agent'?'正在檢查派工程式並開案（第一次可能要一兩分鐘）…':'正在開案…'));
 if(message&&message.key==item.case)box.append(el('p',message.bad?'refused':'note',message.text));
 return box;
}

function opened(item){
 const box=el('article','run '+item.state,
  el('div','head',el('b',null,item.name),el('span','badge',STATES[item.state]||'狀態未知')),
  el('p','meta',item.mode=='agent'?'真實 Agent':'腳本，第 '+item.stage+' 階段，共 '+item.stages+' 階段'),
  item.note&&el('p','note',item.note),
  item.reason&&el('p','note','退回原因：'+item.reason),
  item.state=='failed'&&el('p','refused','這個案件沒有跑完，請按重來。'),
  item.error&&el('details',null,el('summary',null,'技術訊息'),el('p','meta',item.error)),
  el('p','meta','案件編號 '+item.case_id));
 box.dataset.case=item.case;box.dataset.id=item.case_id;
 return box;
}

function agentStatus(agent){
 const links=agent.servers
  ?SERVERS.map(([key,name])=>name+(agent.servers[key]=='connected'?'正常':'異常')).join('、')
  :'尚未檢查';
 return [
  el('p','note','真實 Agent：本次啟動已花 '+agent.spent_usd+' 美元，上限 '+agent.cap_usd+' 美元'),
  el('p','meta','派工程式：'+(DISPATCHER[agent.dispatcher]||'狀態未知')+'；閘道與系統連線：'+links),
  ...(agent.reason?[el('p','refused',agent.reason)]:[])];
}

function draw(){
 if(!state||denied)return;
 $('agent').replaceChildren(...agentStatus(state.agent));
 const groups=PROCESSES.map(([pid,name])=>el('div','group',el('h3',null,name),el('div','cards',...state.catalog.filter(c=>c.process==pid).map(card))));
 $('catalog').replaceChildren(...groups);
 $('opened').replaceChildren(...(state.cases.length?[...state.cases].reverse().map(opened):[el('p','meta','還沒有開任何案件。')]));
 $('controls').hidden=false;$('reset').hidden=false;
}

let reading=null;
// 同一時間只讀一次：前一次讀完才開始下一次，較舊的回應不會蓋掉較新的。
async function read(){
 while(reading)await reading;
 reading=readOnce();
 try{await reading}finally{reading=null}
}
async function readOnce(){
 if(denied)return;
 try{
  const answer=await call('/demo/state');
  if(!answer)return;
  if(answer.data.error=='resetting'){notice('重來中，請稍候…');return}
  if(!answer.ok)throw new Error('state');
  notice(answer.data.problem);   // 上一次重來沒有完成時的說明
  const text=JSON.stringify(answer.data);
  if(text!=shown){shown=text;state=answer.data;draw()}   // 沒有變化就不重畫，按鈕不會在點擊時被換掉
 }catch(error){notice('暫時讀不到系統狀態，下面的內容可能不是最新的。')}
}

async function loop(){await read();if(!denied)setTimeout(loop,REFRESH_MS)}
$('reopen').addEventListener('click',()=>window.DemoSession.openProduct());
if(window.DemoSession.present())loop();else deny();
})();
