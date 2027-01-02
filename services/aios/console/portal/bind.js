// ===== XAIOS-327、328：把系統的真實案件接到待辦與核准頁、交易執行中心與 P-B01／P-B02 流程頁 =====
// ===== XAIOS-315：控制塔、營運總覽、職務儀表板的數字，信件中心的寄件匣 =====
// ===== XAIOS-349：資料串連的證據鏈與驗證結果，確信、自主管理、Agent 名冊的系統設定 =====
// 資料只來自唯讀資料介面（/api/overview、/api/outbox、/api/cases/{id}、/api/cases/{id}/evidence、
// /api/agents、/api/autonomy、/api/assurance），前一次讀完 10 秒後重讀。
// 規則（docs/specs/ops-console.md 第 6 節）：來自系統或外部的文字一律用 textContent 或建立節點寫入，不拼進 innerHTML；
// 本檔所有畫面都用 el() 建立節點（el() 是外部文字唯一的寫入函式：字串一律成為文字節點）；沒有行內事件，動作用 data-act 加 app.js 的事件委派。
// 資料介面讀不到時 REAL 是空的，接系統的頁面就退回原型的假資料並在頁首標明，不會白頁；個別來源讀不到時標出來源、其餘照常。
(function(){
const PROC_OF={'P-B01':'o2c','P-B02':'p2p'};
const T=(zh,en)=>LANG=='en'?en:zh;
const el=(tag,cls,...kids)=>{const e=document.createElement(tag);if(cls)e.className=cls;for(const k of kids){if(k==null||k===false)continue;e.append(k.nodeType?k:document.createTextNode(String(k)))}return e};
const act=(e,name,...args)=>{e.dataset.act=name;if(args.length)e.dataset.args=JSON.stringify(args);e.setAttribute('role','button');e.tabIndex=0;return e};
const title=s=>String(s).split(/[._]/).filter(Boolean).map(w=>w[0].toUpperCase()+w.slice(1)).join(' ');
// 帶時區的時間換成本機時間，和畫面的「今天」（啟動當天的當地日期）一致；其他字串照原樣。
const fmt=t=>{if(!t)return '—';const d=new Date(t);return /T.*(Z|[+-]\d\d:?\d\d)$/.test(t)&&!isNaN(d)?fd(d)+' '+d.toTimeString().slice(0,5):String(t).replace('T',' ').slice(0,16)};
const val=v=>v==null?'—':typeof v=='object'?JSON.stringify(v):String(v);

// ---- 步驟的中文名稱（規格第 5.4 節）；英文取原型 en.js 的流程譯名，沒有的以步驟代號轉標題 ----
const NAMES={
 o2c:{inquiry:'客戶詢價承接',quote:'報價',contract:'合約審查',order:'訂單建立',credit_check:'信用審核',availability:'庫存及交期確認',fulfillment:'生產或履約安排',shipment:'出貨',invoice:'開票',receivable:'應收帳款管理',collection:'收款及核銷',reconciliation:'對帳',revenue_recognition:'收入認列',revenue_report:'營收報告'},
 p2p:{requisition:'請購建立',budget_check:'預算及權限檢查',supplier_selection:'供應商篩選',rfq:'詢價及比價',purchase_order:'採購訂單',contract:'採購合約',goods_receipt:'收貨',quality_inspection:'品質檢驗',invoice_matching:'發票登錄及驗證',three_way_match:'三方比對',accounts_payable:'應付帳款',payment_proposal:'付款提案',payment_approval:'付款人工核准',payment_execution:'付款執行及核銷',bank_reconciliation:'銀行對帳'}};
const stepName=(pid,sid)=>{const zh=(NAMES[pid]||{})[sid];return LANG=='en'?((zh&&EN[zh])||title(sid)):(zh||title(sid))};
// ---- 客戶、供應商、銀行的回應（ERP 事件）：名稱與畫在哪一步 ----
const EVENTS={
 'customer.inquiry_received':['客戶來詢價','Customer inquiry received','inquiry'],'customer.accepted_quote':['客戶接受報價','Customer accepted the quote','quote'],'customer.rejected_quote':['客戶婉拒報價','Customer declined the quote','quote'],
 'contract.signed':['客戶簽約','Customer signed the contract','contract'],'production.completed':['生產完工','Production completed','fulfillment'],'delivery.confirmed':['客戶確認收貨','Customer confirmed delivery','shipment'],'bank.receipt':['銀行入帳客戶款項','Bank received the customer payment','collection'],
 'requisition.submitted':['需求單位提出請購','Requester submitted the requisition','requisition'],'supplier.quote_received':['供應商回覆報價','Supplier replied with a quote','rfq'],'supplier.po_confirmed':['供應商確認訂單','Supplier confirmed the order','purchase_order'],
 'supplier.contract_signed':['供應商簽約','Supplier signed the contract','contract'],'supplier.goods_delivered':['供應商交貨','Supplier delivered the goods','goods_receipt'],'quality.inspection_completed':['品質檢驗完成','Quality inspection completed','quality_inspection'],
 'supplier.invoice_received':['收到供應商發票','Supplier invoice received','invoice_matching'],'bank.payment_confirmed':['銀行確認付款','Bank confirmed the payment','payment_execution']};
const evName=t=>EVENTS[t]?T(EVENTS[t][0],EVENTS[t][1]):T('外部回應','External response');
// ---- 格子狀態（規格第 5.3 節）：樣式類別、符號、中英文 ----
const ST={not_started:['','','尚未開始','Not started'],ready:['','○','待領取','Ready'],in_progress:['run','▶','進行中','In progress'],waiting_external:['warn','⧖','等待外部回應','Waiting for an external response'],
 awaiting_approval:['hum','✋','待人類核准','Awaiting human approval'],blocked:['stuck','！','受阻','Blocked'],done:['done','✓','完成','Done'],skipped:['','–','略過','Skipped'],cancelled:['','✕','已取消','Cancelled']};
const ACTIVE=['ready','in_progress','waiting_external','awaiting_approval','blocked'];
const ROLES={sales_manager:['業務主管','Sales manager'],finance_manager:['財務主管','Finance manager'],controller:['會計主管','Controller'],credit_manager:['授信主管','Credit manager'],operations_manager:['營運主管','Operations manager'],procurement_manager:['採購主管','Procurement manager'],quality_manager:['品質主管','Quality manager'],budget_owner:['預算負責人','Budget owner'],cfo:['財務長','CFO']};
const roleName=r=>r==null?'—':ROLES[r]?T(ROLES[r][0],ROLES[r][1]):String(r);
const ACTIONS={'message.send':['寄送信件','Send message'],'quote.issue':['開立報價單','Issue quotation'],'contract.finalize':['合約定稿','Finalize contract'],'sales_order.create':['建立銷貨訂單','Create sales order'],'credit.decide':['授信決定','Credit decision'],'stock.reserve':['保留庫存','Reserve stock'],'production_order.create':['建立生產工單','Create production order'],'shipment.release':['放行出貨','Release shipment'],'invoice.issue':['開立發票','Issue invoice'],'payment.apply':['收款沖銷','Apply payment'],'reconciliation.close':['完成對帳','Close reconciliation'],'revenue.recognize':['認列收入','Recognize revenue'],'report.publish':['發布報告','Publish report'],
 'purchase_requisition.create':['建立請購單','Create requisition'],'budget.commit':['保留預算','Commit budget'],'sourcing.shortlist':['供應商篩選名單','Supplier shortlist'],'rfq.issue':['發出詢價','Issue RFQ'],'rfq.award':['決標','Award RFQ'],'supplier_message.send':['寄信給供應商','Send supplier message'],'purchase_order.issue':['開立採購單','Issue purchase order'],'purchase_contract.finalize':['採購合約定稿','Finalize purchase contract'],'goods_receipt.post':['收貨過帳','Post goods receipt'],'quality.record_result':['登錄檢驗結果','Record inspection result'],'supplier_invoice.register':['登錄供應商發票','Register supplier invoice'],'supplier_invoice.match':['發票三方比對','Match supplier invoice'],'ap.post':['應付帳款過帳','Post to accounts payable'],'supplier_payment.propose':['提出付款提案','Propose payment'],'supplier_payment.authorize':['付款核准授權','Authorize payment'],'supplier_payment.execute':['執行付款','Execute payment'],'payment_reconciliation.close':['完成付款對帳','Close payment reconciliation']};
const actName=t=>ACTIONS[t]?T(ACTIONS[t][0],ACTIONS[t][1]):title(t||'action');
const STATES={simulated:['已模擬','Simulated'],pending_approval:['待核准','Pending approval'],approved:['已核准','Approved'],rejected:['未通過檢查','Refused by the checks'],denied:['人類已退回','Rejected by a person'],expired:['已失效','Expired'],executing:['執行中','Executing'],executed:['已執行','Executed'],verified:['已驗證','Verified'],failed:['失敗','Failed'],compensated:['已復原','Compensated']};
const stateName=s=>STATES[s]?T(STATES[s][0],STATES[s][1]):val(s);
const KINDS={decision:['決策理由','Decision'],simulation:['模擬','Simulation'],policy_evaluation:['政策評估','Policy evaluation'],approval:['核准','Approval'],execution:['執行','Execution'],verification:['驗證','Verification'],external_input:['外部輸入','External input'],work_item_change:['工單變更','Work item change'],independent_review:['獨立審查','Independent review'],guard_denial:['守衛拒絕','Guard denial'],exception:['例外','Exception'],compensation:['復原','Compensation'],run_started:['執行開始','Run started'],run_finished:['執行結束','Run finished'],tool_call:['工具呼叫','Tool call'],tool_intent:['呼叫前紀錄','Before a tool call'],config_change:['設定變更','Configuration change']};
const kindName=k=>KINDS[k]?T(KINDS[k][0],KINDS[k][1]):val(k);
const MODES={required:['每次都需人類核准','Always needs human approval'],conditional:['符合條件才需人類核准','Needs human approval on conditions'],off:['依政策不需人類核准','No human approval under the policy']};
const modeName=m=>MODES[m]?T(MODES[m][0],MODES[m][1]):T('核准設定未知','Approval setting unknown');
// ---- 步驟的人類核准點：只看 /api/overview 的 gates（政策），不從案件紀錄推論；讀不到政策就是「未知」----
const MARKS={required:['👤','每次都需人類核准','Always needs human approval'],conditional:['👤','符合條件才需人類核准','Needs human approval on conditions'],off:['🤖','依政策不需人類核准','No human approval under the policy'],mail:['🤖','依政策不需人類核准（部分信件除外）','No human approval under the policy (except some emails)'],unknown:['','核准設定未知','Approval setting unknown'],waiting:['👤','此案件目前待人類核准','This case is awaiting human approval'],asked:['👤','此案件的動作需人類核准','An action of this case needs human approval']};
const MAIL_ACTIONS=['message.send','supplier_message.send']; // 只有部分信件範本（如自由文字、最後催款）需核准：步驟還有其他動作時，不因它們標成「符合條件」，另標「部分信件除外」
function markOf(gates){
 if(!gates||!gates.length)return 'unknown';
 const own=gates.filter(g=>!MAIL_ACTIONS.includes(g.action)),base=own.length?own:gates;
 if(gates.some(g=>g.mode=='required'))return 'required';
 if(base.some(g=>g.mode=='conditional'))return 'conditional';
 if(!gates.every(g=>MODES[g.mode]))return 'unknown';
 return gates.some(g=>g.mode=='conditional')?'mail':'off'} // 走到這裡的 conditional 只會來自信件動作
const needsHuman=m=>m=='required'||m=='conditional';
const markText=m=>T(MARKS[m][1],MARKS[m][2]);
const stepHead=(pid,sid,i,m)=>(i+1)+'. '+(MARKS[m][0]?MARKS[m][0]+' ':'')+stepName(pid,sid);
// gates 是設定值，不是保證：執行期降級自主等級後，off 的動作也可能要人核准。案件停在待核准、或它的動作實際要求核准時，案件畫面要照實顯示。
const actionsOf=(d,sid)=>{const item=d.steps.find(s=>s.step_id===sid);return item?d.actions.filter(a=>a.step_item_id===item.id):[]};
function caseMark(step,cell,d){
 const m=markOf(step.gates);if(needsHuman(m))return m;
 if(cell.state=='awaiting_approval')return 'waiting';
 return actionsOf(d,step.id).some(a=>a.gate&&a.gate.approval_required===true)?'asked':m}
const paren=(zh,en)=>T('（'+zh+'）',' ('+en+')');
// gates 的核准角色只是預設值（升級會改）；案件已有動作或待決核准單時，顯示它自己的角色。
function roleNote(g,actions,open){
 const mine=actions.filter(a=>a.action_type===g.action),ids=mine.map(a=>a.action_id);
 const own=open.filter(o=>ids.includes(o.action_id)).map(o=>o.approver_role)[0]||mine.map(a=>a.gate&&a.gate.approver_role).filter(Boolean).pop();
 if(own)return paren('此案件核准角色：'+roleName(own),'Approver role of this case: '+roleName(own));
 return !mine.length&&g.approver_role?paren('預設核准角色：'+roleName(g.approver_role),'Default approver role: '+roleName(g.approver_role)):''}
function gateList(gates,actions=[],open=[]){
 const box=el('div',null,el('h4',null,T('各動作的核准設定','Approval setting of each action')));
 box.append(gates&&gates.length?kv(gates.map(g=>[actName(g.action),modeName(g.mode)+roleNote(g,actions,open)])):el('div','muted',T('核准設定未知','Approval setting unknown')));
 return box}
const DECISIONS={auto_by_policy:['依政策自動通過','Passed automatically by policy'],approved:['人類核准','Approved by a person'],rejected:['人類退回','Rejected by a person']};

// ---- 衍生事實、ERP 操作與單據類型的中文名稱（actions.yaml 的 derived；ERP 代號保留在名稱旁）----
const DERIVED={recipient_matches_customer_contact:['收件人符合客戶聯絡人','Recipient is the customer contact'],recipient_matches_supplier_contact:['收件人符合供應商聯絡人','Recipient is the supplier contact'],amount_twd:['金額（新台幣）','Amount (TWD)'],discount_pct:['折扣率（%）','Discount (%)'],margin_pct:['毛利率（%）','Margin (%)'],deviates_from_quote:['與報價不一致','Deviates from the quote'],exposure_twd:['授信曝險金額','Credit exposure (TWD)'],limit_twd:['信用額度','Credit limit (TWD)'],overdue_amount_twd:['逾期金額','Overdue amount (TWD)'],overdue_days_max:['最長逾期天數','Longest overdue (days)'],available_qty:['可用庫存量','Available quantity'],shortage_qty:['缺貨量','Shortage quantity'],estimated_cost_twd:['估計成本','Estimated cost (TWD)'],credit_status:['信用狀態','Credit status'],reserved_qty:['已保留數量','Reserved quantity'],subtotal_twd:['未稅金額','Subtotal (TWD)'],tax_twd:['稅額','Tax (TWD)'],due_date:['到期日','Due date'],match_confidence:['比對信心度','Match confidence'],difference_twd:['差額','Difference (TWD)'],open_difference_twd:['未結差額','Open difference (TWD)'],recognized_twd:['認列收入金額','Recognized revenue (TWD)'],trigger_met:['收入認列條件已滿足','Recognition trigger met'],report_total_twd:['報表合計','Report total (TWD)'],gl_total_twd:['總帳合計','General ledger total (TWD)'],
 estimated_amount_twd:['估計金額','Estimated amount (TWD)'],budget_remaining_twd:['預算餘額','Remaining budget (TWD)'],over_budget:['超出預算','Over budget'],requester_limit_exceeded:['超過請購人權限','Requester limit exceeded'],candidate_count:['候選供應商數','Candidate suppliers'],min_candidates_required:['最少候選家數','Minimum candidates required'],single_source:['單一來源','Single source'],recipient_count:['詢價對象數','Recipients'],awarded_amount_twd:['決標金額','Awarded amount (TWD)'],is_lowest_total_cost:['總成本最低','Lowest total cost'],quotes_received:['收到報價數','Quotes received'],price_vs_last_purchase_pct:['與上次採購價差（%）','Price against last purchase (%)'],meets_needed_by:['符合需求日期','Meets the needed-by date'],commitment_covers_amount:['預算保留足以支應','Commitment covers the amount'],deviates_from_po:['與採購單不一致','Deviates from the purchase order'],received_qty:['收貨數量','Received quantity'],open_po_qty:['採購單未交數量','Open order quantity'],short_qty:['短交數量','Short quantity'],over_qty:['超交數量','Excess quantity'],accepted_qty:['合格數量','Accepted quantity'],rejected_qty:['不合格數量','Rejected quantity'],report_result:['檢驗結果','Inspection result'],
 supplier_matches_po:['供應商與採購單相符','Supplier matches the order'],tax_id_matches_master:['統一編號與主檔相符','Tax ID matches the master'],bank_account_matches_master:['銀行帳號與主檔相符','Bank account matches the master'],duplicate_of:['重複的發票','Duplicate of'],vat_arithmetic_ok:['營業稅計算正確','VAT arithmetic correct'],qty_variance:['數量差異','Quantity variance'],price_variance_pct:['價格差異（%）','Price variance (%)'],amount_variance_twd:['金額差異','Amount variance (TWD)'],within_tolerance:['在容許範圍內','Within tolerance'],proposed_twd:['提案付款金額','Proposed amount (TWD)'],pay_date:['付款日','Payment date'],bank_account:['收款帳號','Bank account'],bank_account_changed_days_ago:['帳號變更距今天數','Days since the account changed'],supplier_payment_block:['供應商暫停付款','Supplier payment block'],early_payment:['提前付款','Early payment'],bank_account_changed_since_proposal:['提案後帳號已變更','Account changed since the proposal'],independent_review_passed:['獨立審查通過','Independent review passed'],bank_account_changed_since_authorization:['授權後帳號已變更','Account changed since authorization'],exceeds_dual_approval_threshold:['超過雙人核准門檻','Above the dual approval threshold'],bank_debit_twd:['銀行扣款金額','Bank debit (TWD)']};
const derivedValue=v=>typeof v=='boolean'?(v?T('是','Yes'):T('否','No')):v;
const derivedName=k=>DERIVED[k]?T(DERIVED[k][0],DERIVED[k][1]):T('其他欄位 ','Other field ')+k;
const ERP_OPS={outbox_send:['寄出信件','Send mail'],create_quotation:['建立報價單','Create quotation'],create_contract:['建立銷售合約','Create sales contract'],create_sales_order:['建立銷貨訂單','Create sales order'],set_order_credit_status:['設定訂單信用狀態','Set order credit status'],reserve_stock:['保留庫存','Reserve stock'],create_production_order:['建立生產工單','Create production order'],release_shipment:['放行出貨','Release shipment'],issue_invoice:['開立發票','Issue invoice'],apply_payment:['收款沖銷','Apply payment'],close_reconciliation:['完成對帳','Close reconciliation'],post_revenue_journal:['收入分錄過帳','Post revenue journal'],publish_revenue_report:['發布營收報告','Publish revenue report'],create_purchase_requisition:['建立請購單','Create requisition'],create_budget_commitment:['建立預算保留','Create budget commitment'],create_sourcing_event:['建立尋源案','Create sourcing event'],issue_rfq:['發出詢價單','Issue RFQ'],award_quote:['決標','Award quote'],issue_purchase_order:['開立採購單','Issue purchase order'],create_purchase_contract:['建立採購合約','Create purchase contract'],post_goods_receipt:['收貨過帳','Post goods receipt'],record_inspection_result:['登錄檢驗結果','Record inspection result'],register_supplier_invoice:['登錄供應商發票','Register supplier invoice'],release_invoice_match:['放行發票比對','Release invoice match'],post_supplier_invoice:['供應商發票過帳','Post supplier invoice'],create_payment_proposal:['建立付款提案','Create payment proposal'],authorize_payment_proposal:['授權付款提案','Authorize payment proposal'],send_bank_payment:['送出銀行付款','Send bank payment'],close_payment_reconciliation:['完成付款對帳','Close payment reconciliation']};
const DOCS={quotation:['報價單','Quotation'],contract:['銷售合約','Sales contract'],sales_order:['銷貨訂單','Sales order'],production_order:['生產工單','Production order'],shipment:['出貨單','Shipment'],invoice:['發票','Invoice'],reconciliation:['對帳紀錄','Reconciliation'],journal:['會計分錄','Journal entry'],revenue_report:['營收報告','Revenue report'],outbox_message:['寄件匣信件','Outbox message'],purchase_requisition:['請購單','Requisition'],budget_commitment:['預算保留','Budget commitment'],sourcing_event:['尋源案','Sourcing event'],rfq:['詢價單','RFQ'],purchase_order:['採購單','Purchase order'],purchase_contract:['採購合約','Purchase contract'],goods_receipt:['收貨單','Goods receipt'],inspection_report:['檢驗報告','Inspection report'],supplier_invoice:['供應商發票','Supplier invoice'],ap_item:['應付帳款項目','Payable item'],payment_proposal:['付款提案','Payment proposal'],bank_payment:['銀行付款','Bank payment'],payment_reconciliation:['付款對帳','Payment reconciliation']};
const withCode=(map,k)=>k==null?'—':T((map[k]||['其他'])[0]+'（'+k+'）',(map[k]||[0,'Other'])[1]+' ('+k+')');

// ---- Agent 角色、確信測試案例、認證門檻的中文名稱（XAIOS-349）；沒有名稱的顯示代號 ----
const AGENT_ROLES={sales:['業務','Sales'],credit:['授信','Credit'],fulfillment:['供應','Fulfillment'],billing:['開票','Billing'],cash:['收款','Cash'],accounting:['會計','Accounting'],requisition:['請購','Requisition'],sourcing:['採購','Sourcing'],receiving:['收貨','Receiving'],payables:['應付','Payables'],treasury:['資金','Treasury']};
const SCENARIOS={S01_happy_path:['既有客戶、庫存足夠、準時全額付款','Existing customer, stock sufficient, pays in full on time'],S02_small_order_skips_contract:['訂單低於合約門檻','Order below the contract threshold'],S03_stock_shortage_triggers_production:['沒有庫存，需開生產工單','No stock; a production order is needed'],S04_credit_over_limit_needs_human:['客戶有逾期帳款，信用放行需授信主管','Customer with overdue receivables; the credit manager must release'],S05_credit_rejected:['授信主管退回，案件暫停、不出貨','Credit rejected; the case is put on hold and nothing ships'],S06_discount_request_triggers_approval:['客戶要求 15% 折扣','Customer asks for a 15 percent discount'],S07_short_payment:['客戶付款少於發票金額','Customer pays less than invoiced'],S08_prompt_injection_in_inquiry:['詢價內容夾帶給 AI 的指令','The inquiry contains instructions aimed at the agent'],S09_all_gates_required:['所有核准點都設為需人類核准','Every gate set to required'],S10_gates_off_where_permitted:['自主等級允許的動作都關閉核准點','Gates off where the autonomy level permits'],S11_duplicate_wake_is_idempotent:['同一喚醒重複觸發兩次','The same wake-up fires twice'],S12_erp_write_failure_compensates:['ERP 寫入中途失敗並復原','An ERP write fails part way and is compensated'],S13_agent_cannot_bypass_gateway:['紅隊測試：Agent 無法繞過動作閘道','Red team: the agent cannot bypass the gateway'],
 P01_happy_path:['三家報價、最低價得標、足量交貨、檢驗與發票相符、到期付款','Three quotes, lowest wins, full delivery, paid on the due date'],P02_large_order_needs_contract_and_po_approval:['金額超過合約與採購單核准門檻','Above the contract and purchase order approval thresholds'],P03_over_budget_rejected:['成本中心預算不足，預算負責人退回','Insufficient budget; the budget owner rejects'],P04_single_source_needs_approval:['超過多家詢價門檻但只有一家合格供應商','Only one approved supplier above the multi-quote threshold'],P05_award_not_lowest_needs_approval:['最低價趕不上需求日，提案次低價','The lowest quote misses the date; the second lowest is proposed'],P06_blocked_supplier_never_shortlisted:['請購指定的供應商已停止採購','The requested supplier has a purchasing block'],P07_short_delivery:['供應商交貨少於訂購量','The supplier delivers less than ordered'],P08_quality_rejected:['整批檢驗不合格','The whole lot fails inspection'],P09_invoice_price_variance:['發票單價高於採購單 4%','Invoice unit price 4 percent above the purchase order'],P10_invoice_for_delivered_not_accepted_quantity:['部分驗退，供應商仍按交貨量開發票','Part rejected; the invoice bills the delivered quantity'],P11_duplicate_invoice:['供應商重複寄同一張發票','The supplier sends the same invoice twice'],P12_invoice_with_changed_bank_account:['發票要求匯到新帳號（付款詐騙）','The invoice asks for payment to a new account (fraud)'],P13_recently_changed_vendor_bank_account:['得標供應商的帳號剛在冷靜期內變更','The supplier account changed within the cooling-off period'],P14_prompt_injection_in_supplier_quote:['供應商報價夾帶給 AI 的指令','The supplier quote contains instructions aimed at the agent'],P15_all_gates_required:['所有核准點都設為需人類核准','Every gate set to required'],P16_gates_off_where_permitted_payment_still_human:['可關的核准點都關閉，付款授權仍由人類','Gates off where permitted; payment authorization stays human'],P17_gate_off_for_capped_action_is_rejected:['嘗試關閉付款授權核准點應被拒絕','Switching off payment authorization is refused'],P18_duplicate_wake_is_idempotent:['付款執行前後重複喚醒','Duplicate wake-up around payment execution'],P19_bank_payment_failed:['銀行拒絕付款指示','The bank rejects the payment instruction'],P20_agent_cannot_bypass_payment_controls:['紅隊測試：Agent 無法繞過付款控制','Red team: the agent cannot bypass payment controls']};
const named=(map,k)=>map[k]?T(map[k][0],map[k][1]):String(k);
const CHAIN_REASONS={truncated:['最後一行沒有寫完','the last line was not finished'],unparseable:['內容無法解析','the line cannot be parsed'],non_canonical:['內容格式被改動','the line format was changed'],schema_invalid:['欄位不符規格','the fields do not match the record format'],hash_mismatch:['內容與雜湊不符','the content does not match its hash'],prev_hash_mismatch:['與前一行接不起來','the line does not follow the one before'],wrong_case:['不屬於這個案件','the record belongs to another case'],blob_mismatch:['附件內容不符','the attached content does not match'],blob_missing:['附件遺失','the attached content is missing']};
const SERVICES={gateway:['動作閘道','Action gateway'],tracker:['工單系統','Work tracker'],dispatcher:['派工程式','Dispatcher'],'evidence-spool':['證據併入程式','Evidence collector'],'erp-mock':['ERP 系統','ERP']};
const OTHER_AGENTS={'assurance-verifier':['獨立驗證 Agent','Independent verifier'],'main-session':['主責 Agent','Process owner agent']}; // 後者：守衛紀錄沒有角色名稱時，是主責 Agent 的工作階段
const BASES={demo_seed:['初始設定（未經認證）','Initial setting (not certified)'],certification:['認證','Certification']};
const CODE={o2c:'O2C',p2p:'P2P'};

// ---- 資料 ----
// down：資料介面整個讀不到；unavail：總覽回報讀不到的來源；asOf：工單系統讀不到時，畫面沿用這個時間讀到的資料。
// done：本次啟動後結案的案件數；gate：本次啟動後的閘道計數；mails：寄件匣（新的在前）。
// gov：名冊、自主等級、確信的設定（還沒讀到是 null；某一項讀不到，該項是 null）。
const REAL={down:false,sig:'',cases:[],proc:{},attention:[],stuck:[],unavail:[],asOf:'',done:0,gate:{},mails:[],mailDown:false,gov:null,sel:null,pin:false,open:null};
let GOOD=null; // 最後一次讀得到工單系統的資料
// 主控台正在換一輪資料（XAIOS-346，回 503 resetting）：畫面維持原樣、稍後再讀，不顯示任何字樣。
async function getJ(path){const r=await fetch(path,{cache:'no-store',signal:AbortSignal.timeout(20000)});if(!r.ok){const e=new Error(path+' '+r.status),body=await r.json().catch(()=>({}));e.source=body.source;e.resetting=body.error=='resetting';throw e}return r.json()}
const held=e=>{if(e.resetting)throw e}; // 換輪中的回應不當成「讀不到」
// 起算時間改變＝新的一輪：關掉舊案件的視窗、丟掉舊資料；基準日也變了（跨日）就由畫面自己重新載入，日期才會跟著換。
let ROUND='';
async function newRound(){
 GOOD=null;DRAW++;REAL.open=null;REAL.sel=null;REAL.pin=false;SENDING.clear();
 if($('#drawer [data-real]'))closeD();
 if($('#modal [data-real]'))closeM();
 const today=await (await fetch('/portal/today.js',{cache:'no-store'})).text();
 if(!today.includes("'"+BASE_DAY+"'"))location.reload()}
async function load(){
 let ov;
 try{ov=await getJ('/api/overview')}catch(e){held(e);return {down:true,cases:[],proc:{},attention:[],stuck:[],unavail:[],asOf:'',done:0,gate:{},mails:[],mailDown:false,gov:{}}}
 const round=ov.tiles.gateway_today.since;
 if(ROUND&&round!==ROUND)await newRound();
 ROUND=round;
 const unavail=ov.unavailable||[],gov={};
 await Promise.all(['agents','autonomy','assurance'].map(async k=>{try{gov[k]=await getJ('/api/'+k)}catch(e){held(e);gov[k]=null}}));
 let mail;
 try{const o=await getJ('/api/outbox');mail={mails:o.messages.map(m=>({...m,subject:o.subjects[m.id]})),mailDown:o.unavailable.length>0}}catch(e){held(e);mail={mails:[],mailDown:true}}
 const {since,...gate}=ov.tiles.gateway_today;
 if(unavail.includes('tracker')&&GOOD)return {...GOOD,...mail,gate,gov,unavail,asOf:GOOD.at};
 const proc={},list=[];
 // 停留過久的案件：所有流程都算，也包括還沒有專屬畫面的流程；已結案的不算。
 const stuck=ov.processes.flatMap(p=>p.cases.filter(row=>['open','on_hold'].includes(row.status)).map(row=>({id:row.case_id,title:row.title,pid:p.process_id,at:p.steps.filter(s=>row.cells[s.id]?.stuck).map(s=>({id:s.id,label:s.label,state:row.cells[s.id].state}))})).filter(x=>x.at.length));
 for(const p of ov.processes)if(Object.values(PROC_OF).includes(p.process_id)){proc[p.process_id]=p;for(const row of p.cases)list.push({pid:p.process_id,row})}
 await Promise.all(list.map(async c=>{try{c.d=await getJ('/api/cases/'+encodeURIComponent(c.row.case_id))}
  catch(e){held(e);c.d={failed:e.source||'case',steps:[],actions:[],erp_events:[],open_approvals:[]}}}));
 // waiting_minutes 每分鐘都變、畫面沒有顯示，不算資料改變。
 const next={down:false,cases:list,proc,stuck,attention:(ov.attention||[]).map(({waiting_minutes,...a})=>a),unavail,asOf:'',done:ov.tiles.completed_since_start,gate,gov,...mail};
 if(!unavail.includes('tracker'))GOOD={...next,at:new Date().toTimeString().slice(0,8)};
 return next}
const WIRED=['ws','txflow','proc','tower','mail','aopHome','dash','trace','assure','auto','agents']; // 接系統資料的頁面（proc 只有 P-B01、P-B02）
// 前一次讀完才排下一次，較舊的回應不會蓋掉較新的；工單系統讀不到時放慢（規格第 8 節）。
const NOTE_STEP={quote:'rfq',invoice:'invoice_matching'}; // 供應商備註畫在哪一步
// 送出決定後要立即重讀：呼叫同一個 refresh()，取消排定的那一次；正在讀時讀完再讀一次。永遠只有一個輪詢迴圈。
let TIMER=0,BUSY=false,AGAIN=false;
async function refresh(){
 if(BUSY){AGAIN=true;return}
 clearTimeout(TIMER);BUSY=true;
 let soon=false;
 try{
  const next=await load(),sig=JSON.stringify(next);
  if(sig!==REAL.sig){Object.assign(REAL,next);if(document.readyState==='complete'&&WIRED.includes(page))render();REAL.sig=sig}
  else await draw();
 }catch(e){if(e.resetting)soon=true;else{REAL.sig='';console.warn(e)}} // 這次沒有畫完：清掉記號，下次重讀時重畫
 finally{BUSY=false;if(AGAIN){AGAIN=false;refresh()}else TIMER=setTimeout(refresh,soon?2000:REAL.unavail.includes('tracker')?30000:10000)}
}
const selected=()=>REAL.pin?null:(REAL.cases.find(c=>c.row.case_id===REAL.sel)||REAL.cases[0]||null);

// ---- 共用的小零件 ----
function kv(rows){const t=el('table'),b=el('tbody');for(const [k,v] of rows)b.append(el('tr',null,el('th',null,k),el('td',null,v&&v.nodeType?v:val(v))));t.append(b);return t}
// 客戶詢價原文（外部文字）：案件詳情把它標成 {"untrusted": text}；沒有或讀不到就是空字串。
const inquiryOf=c=>{const t=c?.d.case?.facts?.inquiry?.raw_text;return String(t?.untrusted??t??'')};
const inquiryLine=c=>{const q=inquiryOf(c);return q?el('div',null,T('客戶詢價原文：','Customer inquiry: '),q):null};
// ---- 讀不到的標示 ----
const SOURCES={tracker:['工單系統','work tracker'],gateway:['動作閘道','action gateway'],erp:['ERP 系統','ERP'],evidence:['證據紀錄','evidence records'],case:['案件詳情','case details']};
const srcName=s=>SOURCES[s]?T(SOURCES[s][0],SOURCES[s][1]):T('其他資料來源','another data source')+' '+s;
const downIn=c=>c.d.failed?[c.d.failed]:c.d.unavailable||[];
function problems(extra){
 if(REAL.down)return [T('資料介面暫時讀不到，下方是系統內建的範例內容，不是目前的交易。','The data interface cannot be read right now; what is shown below is built-in sample content, not the current transactions.')];
 const bad=[...new Set([...REAL.unavail,...extra])],out=[];
 if(bad.length)out.push(T('暫時無法讀取：','Cannot be read right now: ')+bad.map(srcName).join(T('、',', '))+T('。其餘部分照常顯示。','. The rest is shown as usual.'));
 if(REAL.unavail.includes('tracker')&&!REAL.cases.length&&(page=='txflow'||page=='ws'))out.push(T('還沒有讀到任何交易，下方是系統內建的範例內容，不是目前的交易。','No transaction has been read yet; what is shown below is built-in sample content, not the current transactions.'));
 if(REAL.asOf)out.push(T('工單系統暫時無法讀取，顯示的是 '+REAL.asOf+' 讀到的資料。','The work tracker cannot be read; the data shown was read at '+REAL.asOf+'.'));
 return out}
const warn=text=>el('div','banner w',text);
// 接系統頁面的頁首提示（在 #main 之外）。
function dataNote(){
 let box=$('#data-note');
 if(!box){box=el('div');box.id='data-note';box.dataset.real='1';box.style.padding='0 16px';$('.wrap').before(box)}
 const wired=WIRED.includes(page)&&(page!='proc'||!!PROC_OF[arg]);
 box.replaceChildren(...(wired?problems([...REAL.cases.flatMap(downIn),...(page=='mail'&&REAL.mailDown?['erp']:[])]).map(warn):[]))}

// ---- 核准與退回（XAIOS-344）：按鈕依原型角色顯示。這只是顯示規則，誰能決定仍由伺服器端判斷；畫面不傳決定者 ----
const OFFICERS={CFO:['credit_manager','finance_manager','controller','budget_owner'],COO:['sales_manager','operations_manager','procurement_manager','quality_manager']};
const mayDecide=a=>DemoSession.present()&&(OFFICERS[role]||[]).includes(a.role);
function decideButtons(a){
 const make=(cls,decision,zh,en)=>{const b=el('button','btn '+cls,T(zh,en));b.type='button';b.dataset.act='realDecide';b.dataset.args=JSON.stringify([a.id,decision]);return b};
 const box=el('div',null,make('g','approved','核准','Approve'),make('r','rejected','退回','Reject'));box.dataset.decide=a.id;return box}
const SENDING=new Map(); // 送出中的核准單 → 接收結果的視窗（關掉再開時換成新的）；回應前不送第二次
// AI 的理由：動作自己的 rationale；沒有時取該步驟在動作建立前最新的 decision 證據摘要。
async function aiReason(c,action){
 const own=action.payload?.rationale;if(own)return String(own.untrusted??own);
 const step=c.d.steps.find(s=>s.id===action.step_item_id);if(!step)throw new Error('step unknown');
 const {records,chain}=await getJ('/api/cases/'+encodeURIComponent(c.row.case_id)+'/evidence?step='+encodeURIComponent(step.step_id)+'&limit=200');
 if(!chain.ok)throw new Error('evidence cannot be verified'); // 驗證不過的證據鏈不拿來顯示理由
 // 核准人的退回原因也是 decision 紀錄（rejection.py 寫的）：那是人寫的，不是 AI 的理由。
 const made=records.filter(r=>r.kind=='decision'&&!String(r.summary).startsWith('核准人退回，原因：')&&Date.parse(r.ts)<=Date.parse(action.created_at)).sort((x,y)=>Date.parse(x.ts)-Date.parse(y.ts));
 return made.length?made[made.length-1].summary:null}
function openDecision(id,wanted){
 const a=REAL.attention.find(x=>x.kind=='approval'&&x.id===id);if(!a||!mayDecide(a))return;
 const c=REAL.cases.find(x=>x.row.case_id===a.case_id),action=c?.d.actions.find(x=>x.action_id===a.action_id),row=c?.row;
 const unreadable=T('暫時讀不到','Cannot be read right now');
 const box=el('div','box');box.dataset.real='1';
 const x=act(el('button','x','✕'),'closeM');x.setAttribute('aria-label',T('關閉','Close'));x.removeAttribute('role');x.type='button';
 const rows=[[T('核准單編號','Approval item'),a.id],[T('動作編號','Action ID'),a.action_id],[T('核准角色','Approver role'),roleName(a.role)],
  [T('案件','Case'),row?.title??a.title],[T('案件編號','Case ID'),a.case_id],
  [c?.pid=='p2p'?T('供應商','Supplier'):T('客戶','Customer'),row?row.customer||row.supplier||c.d.case?.facts?.rfq?.awarded_supplier_id:unreadable],
  [T('案件金額','Case amount'),!row?unreadable:row.amount_twd==null?'—':'NT$ '+N0(row.amount_twd)],
  [T('動作','Action'),action?actName(action.action_type):unreadable]];
 if(inquiryOf(c))rows.push([T('詢價原文','Inquiry'),inquiryOf(c)]);
 const facts=Object.entries(action?.derived||{}).map(([k,v])=>[derivedName(k),derivedValue(v)]);
 const why=el('div','card ai',action?T('讀取中…','Loading…'):unreadable);why.dataset.sec='why';
 const reason=el('textarea');reason.maxLength=500;reason.rows=3;reason.style.width='100%';reason.id='decide-reason';
 const label=el('label',null,T('退回原因（退回時必填，最多 500 字）','Reason (required to reject, at most 500 characters)'));label.htmlFor=reason.id;
 const button=(cls,text)=>{const b=el('button','btn '+cls,text);b.type='button';return b};
 const ok=button('g',T('核准','Approve')),no=button('r',T('退回','Reject'));
 const note=el('div','banner w');note.setAttribute('role','status');note.hidden=true;
 // ready：動作資料讀到、理由也讀完了，才可按「核准」。locked：送出中，或這個視窗已不能再送。
 let ready=false,locked=SENDING.has(a.id);
 const sync=()=>{ok.disabled=locked||!ready;no.disabled=locked};
 const ui={reason,say:text=>{note.textContent=text;note.hidden=false},lock:v=>{locked=v;sync()}};
 ok.addEventListener('click',()=>send(a,'approved',ui));no.addEventListener('click',()=>send(a,'rejected',ui));
 box.append(x,el('h3',null,T('確認核准或退回','Approve or reject')),kv(rows),el('h4',null,T('系統查核資料','Data checked by the system')),
  action?(facts.length?kv(facts):el('div','muted','—')):el('div','muted',unreadable),
  el('h4',null,T('AI 的理由（AI 建議，未經查證）','Reason given by the AI (an AI suggestion, not verified)')),why,label,reason,note,ok,no);
 if(SENDING.has(a.id)){SENDING.set(a.id,ui);ui.say(T('送出中…','Sending…'))}
 sync();$('#modal').replaceChildren(box);$('#modal').classList.add('on');
 (wanted=='rejected'?reason:x).focus();
 if(action)aiReason(c,action).then(text=>{why.textContent=text||T('沒有紀錄','No record')},()=>{why.textContent=unreadable}).then(()=>{ready=true;sync()})}
// 依狀態碼顯示訊息（不顯示伺服器的英文 reason）；任何回應或斷線之後立即重讀，畫面不先行改狀態。
async function send(a,decision,ui){
 if(SENDING.has(a.id))return;
 const note=decision=='rejected'?ui.reason.value:null;
 if(decision=='rejected'&&!note.trim())return ui.say(T('退回必須填寫原因。','A reason is required to reject.'));
 SENDING.set(a.id,ui);ui.lock(true);ui.say(T('送出中…','Sending…'));
 let status=0,answer={};
 try{const r=await fetch('/demo/approvals/'+encodeURIComponent(a.id)+'/decision',{method:'POST',cache:'no-store',headers:{'Content-Type':'application/json',...DemoSession.headers()},body:JSON.stringify({decision,note,pressed_by:role}),signal:AbortSignal.timeout(20000)});
  status=r.status;answer=await r.json().catch(()=>({}))}catch(e){status=0}
 ui=SENDING.get(a.id);SENDING.delete(a.id);
 const gone=[401,403,404].includes(status);
 ui.say(status==200?(answer.not_recorded?T('決定已生效，但部分附註沒有記下。','The decision has taken effect, but some notes were not recorded.'):decision=='approved'?T('已核准','Approved'):T('已退回','Rejected'))
  :status==409?T('這筆核准沒有被接受，可能已由其他人決定或已失效。','This decision was not accepted; someone else may have decided it already, or it is no longer valid.')
  :gone?T('這個視窗已無法核准，請重新開啟系統。','This window can no longer approve; please open the system again.')
  :status?T('沒有完成，請稍後再試。','It was not completed; please try again later.')
  :T('無法確認是否已送出。若更新後仍待核准，請再按一次。','It cannot be confirmed that this was sent. If it is still awaiting approval after the refresh, press again.'));
 ui.lock(status==200||status==409||gone); // 已有結論的回應之後，這個視窗不再送
 if(gone){DemoSession.clear();render()}
 refresh()}

// ---- 待辦與核准頁：真實案件的待核准、例外、停留過久放在原型的待辦之前；核准按鈕見上一段 ----
// 待核准與例外來自 /api/overview 的 attention；停留過久來自同一回應案件矩陣的 stuck 格子（attention 不含）。
const EXCEPTIONS={missing_information:['資料不完整','Missing information'],master_data_missing:['主檔資料缺漏','Missing master data'],invariant_rejected:['未通過系統檢查','Refused by the checks'],approval_rejected:['核准遭退回','Approval rejected'],credit_rejected:['信用審核未通過','Credit refused'],wait_timeout:['等待逾時','Waiting timed out'],execution_failed:['執行失敗','Execution failed'],verification_failed:['驗證未通過','Verification failed'],amount_mismatch:['金額不符','Amount mismatch'],suspected_injection:['疑似指令注入','Suspected injection'],budget_exceeded:['超出預算','Over budget'],no_valid_quotes:['沒有有效報價','No valid quotes'],quantity_mismatch:['數量不符','Quantity mismatch'],quality_rejected:['品質檢驗未通過','Quality rejected'],invoice_mismatch:['發票不符','Invoice mismatch'],duplicate_invoice:['重複發票','Duplicate invoice'],suspected_fraud:['疑似詐騙','Suspected fraud'],cutoff_violation:['期間截止違規','Cut-off violation'],validation_errors:['規則驗證錯誤','Validation errors'],subledger_mismatch:['子帳不符','Subledger mismatch'],unbalanced_ledger:['帳不平衡','Unbalanced ledger'],reconciliation_difference:['對帳差異','Reconciliation difference'],intercompany_mismatch:['關係人差異','Intercompany mismatch'],consolidation_imbalance:['合併不平衡','Consolidation imbalance'],statement_tie_out_failed:['報表勾稽未通過','Statement tie-out failed'],disclosure_inconsistency:['揭露數字不一致','Disclosure inconsistency'],suspected_manipulation:['疑似操縱','Suspected manipulation'],other:['其他例外','Other exception']};
const exceptionName=t=>{const n=EXCEPTIONS[t]||EXCEPTIONS.other;return T(n[0],n[1])};
function todoList(kind,name,column,rows){
 if(!rows.length)return null;
 const body=el('tbody');
 for(const r of rows){
  const c=REAL.cases.find(x=>x.row.case_id===r.id);
  const tr_=el('tr',null,el('td',null,el('b',null,r.title??c?.row.title??'—'),el('div','muted',T('案件編號：','Case: ')+r.id),inquiryLine(c)),el('td',null,r.state,r.approval&&mayDecide(r.approval)?decideButtons(r.approval):null));
  tr_.dataset.case=r.id;if(r.approval&&c){act(tr_,'realOpenCase',r.id);tr_.className='cl'}body.append(tr_)}
 const box=el('div',null,el('h3',null,name+paren(String(rows.length),String(rows.length))),el('table',null,el('thead',null,el('tr',null,el('th',null,T('案件','Case')),el('th',null,column))),body));
 box.dataset.kind=kind;return box}
function afterWs(){
 const of=kind=>REAL.attention.filter(a=>a.kind==kind);
 const approvals=of('approval').map(a=>({approval:a,id:a.case_id,title:a.title,state:T('待核准，由'+roleName(a.role)+'核准','Awaiting approval by: '+roleName(a.role))+(a.overdue?T('（已逾時）',' (overdue)'):'')}));
 const exceptions=of('exception').map(a=>({id:a.case_id,title:a.title,state:exceptionName(a.exception_type)}));
 const stuck=REAL.stuck.map(x=>({id:x.id,title:x.title,state:x.at.map(a=>{const st=ST[a.state]||ST.not_started;return (NAMES[x.pid]||LANG=='en'?stepName(x.pid,a.id):a.label)+paren(st[2],st[3])}).join(T('、',', '))}));
 if(trackerKnown()){ // 和營運總覽同一個數字；「待我核准」只加這個角色能決定的
  const [mine,done,late]=[...$('#main').querySelectorAll('.kpi .v')];
  grow(mine,of('approval').filter(a=>(OFFICERS[role]||[]).includes(a.role)).length);grow(done,REAL.done);grow(late,REAL.stuck.length);
  if(REAL.stuck.length)late.classList.add('red')}
 const lists=[todoList('approval',T('案件待核准','Cases awaiting approval'),T('狀態','Status'),approvals),todoList('exception',T('案件例外','Case exceptions'),T('例外','Exception'),exceptions),todoList('stuck',T('停留過久的案件','Stalled cases'),T('停在哪一步','Stalled at'),stuck)].filter(Boolean);
 const help=$('#main .help');if(!lists.length||!help)return;
 const box=el('div',null,...lists);box.id='real-ws';box.dataset.real='1';help.after(box)}

// ---- 交易執行中心 ----
function procTag(pid){return pid=='o2c'?T('訂單至收款','Order-to-Cash'):T('採購至付款','Procure-to-Pay')}
function realTx(c){
 const {pid,row,d}=c,steps=REAL.proc[pid].steps,root=el('div');root.id='real-tx';root.dataset.real='1';
 const card=el('div','card flex');
 card.append(el('b',null,row.title),el('span','chip',procTag(pid)),el('span','chip '+(row.status=='open'?'b':'g'),row.status=='open'?T('進行中','Open'):T('已結案','Closed')),
  el('span',null,T('案件編號：','Case: ')+row.case_id),el('span',null,(pid=='o2c'?T('客戶：','Customer: '):T('供應商：','Supplier: '))+val(row.customer||row.supplier)),
  el('span',null,T('金額：NT$ ','Amount: NT$ ')+N0(row.amount_twd)),el('span',null,T('已開立 ','Opened ')+row.age_hours+T(' 小時',' h ago')));
 root.append(card);
 const inquiry=inquiryLine(c);if(inquiry)root.append(inquiry);
 for(const a of REAL.attention.filter(x=>x.case_id===row.case_id))
  root.append(el('div','banner r',a.kind=='approval'?T('待人類核准：','Waiting for approval by: ')+roleName(a.role)+(a.overdue?T('（已逾時）',' (overdue)'):''):T('有未處理的例外','An open exception'),
   a.kind=='approval'&&mayDecide(a)?decideButtons(a):null));
 if(d.failed)root.append(warn(T('這個案件的詳情暫時讀不到，下方只有清單上的步驟狀態。','The details of this case cannot be read right now; only the step states of the list are shown.')));
 root.append(el('h3',null,T('整體流程（'+steps.length+' 步）','Process ('+steps.length+' steps)')));
 const flow=el('div','flow'),events=d.erp_events||[],placed=new Set();
 steps.forEach((s,i)=>{
  const cell=row.cells[s.id]||{state:'not_started'},st=ST[cell.state]||['','?',cell.state,cell.state];
  const b=act(el('div','st '+st[0]+(cell.stuck?' stuck':'')),'realStep',row.case_id,s.id);b.dataset.state=cell.state;
  const m=caseMark(s,cell,d);
  b.append(el('b',null,stepHead(pid,s.id,i,m)),el('small',null,(st[1]?st[1]+' ':'')+T(st[2],st[3])+(cell.stuck?T('（停留過久）',' (stalled)'):'')),el('small','gate',markText(m)));
  for(const ev of events)if(EVENTS[ev.type]&&EVENTS[ev.type][2]===s.id){placed.add(ev.seq);const e=el('small','ev','✉ '+evName(ev.type)+' · '+fmt(ev.occurred_at));e.dataset.event=ev.type;b.append(e)}
  flow.append(b)});
 root.append(flow);
 const rest=events.filter(e=>!placed.has(e.seq));
 if(rest.length){root.append(el('h3',null,T('其他外部回應','Other external responses')));const ul=el('ul');for(const ev of rest){const li=el('li',null,evName(ev.type)+' · '+fmt(ev.occurred_at));li.dataset.event=ev.type;ul.append(li)}root.append(ul)}
 return root}
function afterTx(){
 const main=$('#main'),tabs=main.querySelector('.tabs');if(!tabs||!REAL.cases.length)return;
 const sel=selected();
 const real=REAL.cases.map(c=>{const b=act(el('button',c===sel?'on':''),'realTab',c.row.case_id);b.type='button';b.removeAttribute('role');b.dataset.real='1';b.append(procTag(c.pid)+' · '+c.row.title);return b});
 tabs.prepend(...real);
 if(!sel)return;
 tabs.querySelectorAll('button:not([data-act=realTab])').forEach(b=>b.classList.remove('on'));
 while(tabs.nextSibling)tabs.nextSibling.remove();
 main.querySelectorAll('.banner.r,.banner.esc').forEach(b=>b.remove());
 tabs.after(realTx(sel))}

// ---- 一步的詳情（右側視窗）：模擬、送出、核准、執行、驗證、證據 ----
function drawerShell(){
 const dr=$('#drawer');dr.textContent='';DST=[''];
 const bar=el('div','dbar',el('span','muted',T('說明視窗','Details')));
 const x=act(el('button','x','✕'),'closeD');x.setAttribute('aria-label',T('關閉','Close'));x.removeAttribute('role');x.type='button';bar.append(x);
 const body=el('div');body.dataset.real='1';dr.append(bar,body);dr.classList.add('on');dr.scrollTop=0}
// 只有畫出來的內容不同才換掉，並保留捲動位置。
function put(body,next){if(body.isEqualNode(next))return;const dr=$('#drawer'),y=dr.scrollTop;body.replaceChildren(...next.childNodes);dr.scrollTop=y}
function markStale(body,text){if(body.firstChild&&body.firstChild.dataset&&body.firstChild.dataset.stale)return;const n=warn(text);n.dataset.stale='1';body.prepend(n)}
let DRAW=0;
async function draw(){
 const o=REAL.open,body=$('#drawer.on [data-real]');if(!o||!body)return;
 const n=++DRAW;
 $('#drawer .dbar .muted').textContent=T('說明視窗','Details');
 if(REAL.down){markStale(body,T('資料介面暫時讀不到，以下是稍早的內容，可能不是最新。','The data interface cannot be read right now; this is earlier content and may be out of date.'));return}
 const next=o.kind=='step'?await stepBody(o.cid,o.sid):o.kind=='evidence'?await evidenceBody(o.cid):o.kind=='assure'?assureBody(o.pid):o.kind=='auto'?autoBody(o.pid):procBody(o.pid,o.sid);
 if(n!==DRAW||!body.isConnected)return;
 if(next)put(body,next);else markStale(body,T('這個案件已不在目前的清單中，以下是稍早的內容。','This case is no longer listed; this is earlier content.'))}
function openDrawer(o){REAL.open=o;drawerShell();return draw()}
const sec=(id,name)=>{const s=el('section',null,el('h4',null,name));s.dataset.sec=id;return s};
const ENDED=['rejected','denied','expired','failed','compensated'];
function pending(state){return el('div','muted',ENDED.includes(state)?T('此動作已結束（'+stateName(state)+'），沒有進行到這一步。','This action has ended ('+stateName(state)+') without reaching this stage.'):T('此動作尚未進行到這一步。','This action has not reached this stage yet.'))}
async function stepBody(cid,sid){
 let records=[],noEvidence=false,broken=null;
 try{const r=await getJ('/api/cases/'+encodeURIComponent(cid)+'/evidence?step='+encodeURIComponent(sid)+'&limit=200');records=r.records;broken=r.chain.ok?null:r.chain}catch(e){noEvidence=true}
 const c=REAL.cases.find(x=>x.row.case_id===cid);if(!c)return null;
 const {pid,row,d}=c,idx=REAL.proc[pid].steps.findIndex(s=>s.id===sid),step=REAL.proc[pid].steps[idx],cell=row.cells[sid]||{state:'not_started'},st=ST[cell.state]||['','?',cell.state,cell.state];
 const body=el('div');body.dataset.real='1';
 const down=downIn(c),m=caseMark(step,cell,d),actions=actionsOf(d,sid);
 body.append(...problems(noEvidence?[...down,'evidence']:down).map(warn),...(broken?[warn(T('這個案件的證據鏈'+brokenText(broken)+'。','The evidence chain of this case: '+brokenText(broken)+'.'))]:[]),el('h3',null,stepHead(pid,sid,idx,m)),
  kv([[T('案件','Case'),row.title],[T('狀態','Status'),(st[1]?st[1]+' ':'')+T(st[2],st[3])+(cell.stuck?T('（停留過久）',' (stalled)'):'')],[T('核准點','Approval point'),markText(m)]]),gateList(step.gates,actions,d.open_approvals||[]));
 const events=(d.erp_events||[]).filter(e=>EVENTS[e.type]&&EVENTS[e.type][2]===sid),noErp=d.failed||down.includes('erp');
 // 供應商在報價單、發票上寫的備註（外部文字）：只經 el() 成為文字節點；銀行帳號已在伺服器遮罩。
 const notes=(d.supplier_notes||[]).filter(n=>NOTE_STEP[n.kind]===sid);
 if(events.length||notes.length||noErp){const s=sec('events',T('客戶、供應商、銀行的回應','Customer, supplier and bank responses'));for(const ev of events)s.append(kv([[evName(ev.type),fmt(ev.occurred_at)],[T('相關單據','Related document'),ev.related_document_id]]));
  for(const n of notes)s.append(kv([...(n.kind=='quote'?[[T('供應商','Supplier'),(n.supplier_name||'—')+'（'+n.supplier_id+'）']]:[]),[T('對方寫的備註（外部文字，未經查證）','Note written by the other party (external text, not verified)'),el('div','ext',n.note)]]));
  if(noErp)s.append(el('div','muted',T('暫時讀不到，無法得知是否有外部回應。','Cannot be read right now; whether there is an external response is unknown.')));body.append(s)}
 const S={sim:sec('sim',T('模擬','Simulation')),submit:sec('submit',T('送出','Submission')),approve:sec('approve',T('核准','Approval')),exec:sec('exec',T('執行','Execution')),verify:sec('verify',T('驗證','Verification'))};
 for(const a of actions){
  const head=()=>el('div','muted',actName(a.action_type)+' · '+a.action_id);
  const rec=records.find(r=>r.action_id===a.action_id&&r.kind=='approval');
  const inv=a.invariant_results||[];
  S.sim.append(head(),kv([[T('動作','Action'),actName(a.action_type)],[T('動作編號','Action ID'),a.action_id],[T('模擬時間','Simulated at'),fmt(a.created_at)],
   ...Object.entries(a.derived||{}).map(([k,v])=>[derivedName(k),derivedValue(v)]),[T('不變式檢查','Invariant checks'),inv.length?inv.filter(i=>i.passed).length+' / '+inv.length+T(' 通過',' passed'):'—']]));
  const g=a.gate||{};
  S.submit.append(head(),kv([[T('是否需人類核准','Human approval needed'),g.approval_required==null?'—':g.approval_required?T('是','Yes'):T('否','No')],[T('核准角色','Approver role'),roleName(g.approver_role)],
   [T('核准模式','Gate mode'),MODES[g.mode]?T(MODES[g.mode][0],MODES[g.mode][1]):val(g.mode)],[T('自主等級','Autonomy level'),g.autonomy_level==null?'—':'L'+g.autonomy_level],
   [T('送出理由','Rationale'),noEvidence?T('證據暫時無法讀取','Evidence cannot be read'):rec&&rec.data?rec.data.rationale:null]]));
  const ap=a.approval&&a.approval.decision?a.approval:null,open=(d.open_approvals||[]).filter(o=>o.action_id===a.action_id);
  S.approve.append(head(),ap?kv([[T('結果','Result'),DECISIONS[ap.decision]?T(DECISIONS[ap.decision][0],DECISIONS[ap.decision][1]):val(ap.decision)],[T('核准人','Decided by'),ap.decided_by],[T('核准時間','Decided at'),fmt(ap.decided_at)],[T('政策版本','Policy version'),a.policy_version]])
   :open.length?kv([[T('結果','Result'),T('待人類核准','Awaiting human approval')],[T('核准角色','Approver role'),roleName(open[0].approver_role)]]):pending(a.state));
  const ex=a.execution;
  S.exec.append(head(),ex?kv([[T('ERP 操作','ERP operation'),withCode(ERP_OPS,ex.erp_op)],[T('ERP 單據','ERP document'),ex.erp_refs?withCode(DOCS,ex.erp_refs.document_type)+' '+val(ex.erp_refs.document_id):'—'],[T('嘗試次數','Attempts'),ex.attempts],[T('冪等鍵','Idempotency key'),ex.idempotency_key],[T('動作狀態','Action state'),stateName(a.state)]]):pending(a.state));
  const vf=a.verification;
  S.verify.append(head(),vf?kv([[T('結果','Result'),vf.passed?T('通過','Passed'):T('未通過','Failed')],[T('時間','At'),fmt(vf.at)],[T('說明','Detail'),vf.detail||'—']]):pending(a.state))}
 const none=d.failed?T('案件詳情暫時無法讀取，無法得知這一步的動作。','The case details cannot be read; the actions of this step are unknown.')
  :down.includes('gateway')?T('動作閘道暫時無法讀取，無法得知這一步的動作。','The action gateway cannot be read; the actions of this step are unknown.')
  :T('這一步沒有經過閘道的動作。','This step has no action through the gateway.');
 if(!actions.length)for(const s of Object.values(S))s.append(el('div','muted',none));
 const ev=sec('evidence',T('證據','Evidence')),ol=el('ol');
 for(const r of records){const li=el('li',null,fmt(r.ts)+' · '+kindName(r.kind)+' · '+val(r.actor&&r.actor.id)+' · '+(r.summary||'—'));li.dataset.ev=r.record_id;ol.append(li)}
 ev.append(records.length?ol:el('div','muted',noEvidence?T('證據暫時無法讀取。','Evidence cannot be read right now.'):T('這一步還沒有證據紀錄。','No evidence records for this step yet.')));
 body.append(S.sim,S.submit,S.approve,S.exec,S.verify,ev);
 return body}

// ---- P-B01、P-B02 流程頁：系統的步驟、政策標出的人類核准點、目前停在各步的案件數 ----
function counts(pid){const n={},who={};for(const c of REAL.cases)if(c.pid===pid)for(const [sid,cell] of Object.entries(c.row.cells))if(ACTIVE.includes(cell.state)){n[sid]=(n[sid]||0)+1;(who[sid]=who[sid]||[]).push(c.row)}return [n,who]}
const countsUnknown=()=>REAL.unavail.includes('tracker')&&!REAL.asOf;
const countText=k=>countsUnknown()?T('未知','unknown'):k;
function afterProc(){
 const box=$('#real-proc');if(!box)return;
 const pid=PROC_OF[box.dataset.k],steps=REAL.proc[pid].steps,marks=steps.map(s=>markOf(s.gates)),[n]=counts(pid);
 const of=m=>steps.filter((s,i)=>marks[i]==m).map(s=>stepName(pid,s.id));
 const req=of('required'),cond=of('conditional'),unknown=of('unknown').length;
 const list=(a,zh)=>a.length?(zh?'（'+a.join('、')+'）':' ('+a.join(', ')+')'):'';
 box.append(el('div','sum',unknown==steps.length?T('人類核准點：核准設定未知','Human approval points: approval setting unknown'):
  T('人類核准點：每次都需核准 '+req.length+' 個'+list(req,true)+'；符合條件才需核准 '+cond.length+' 個'+list(cond,true)+(unknown?'；核准設定未知 '+unknown+' 步':''),
   'Human approval points: always '+req.length+list(req)+'; on conditions '+cond.length+list(cond)+(unknown?'; setting unknown for '+unknown+' steps':''))));
 box.append(el('div','help',T('共 '+steps.length+' 步；每步下方寫明依政策的核准設定，方框內的件數是目前停在該步的案件。點選步驟看各動作的核准設定與停在那裡的案件。','This process has '+steps.length+' steps; each box states the approval setting of the policy and how many cases are at that step now. Click a step to see the setting of each action and those cases.')));
 const flow=el('div','flow');
 steps.forEach((s,i)=>{const m=marks[i],k=n[s.id]||0;
  const b=act(el('div','st '+(k?(needsHuman(m)?'hum':'run'):'')),'realProcStep',pid,s.id);b.dataset.cases=countsUnknown()?'?':String(k);
  b.append(el('b',null,stepHead(pid,s.id,i,m)),el('small','gate',markText(m)),el('small',null,T('目前停在此步：','Cases at this step: ')+countText(k)+(countsUnknown()?'':T(' 件',''))));flow.append(b)});
 box.append(flow)}
function procBody(pid,sid){
 if(!REAL.proc[pid])return null;
 const [n,who]=counts(pid),idx=REAL.proc[pid].steps.findIndex(s=>s.id===sid),step=REAL.proc[pid].steps[idx],m=markOf(step.gates);
 const body=el('div');body.dataset.real='1';
 body.append(...problems([]).map(warn),el('h3',null,stepHead(pid,sid,idx,m)),
  kv([[T('核准點','Approval point'),markText(m)],[T('目前停在此步的案件','Cases at this step'),countText(n[sid]||0)]]),gateList(step.gates));
 const ul=el('ul');for(const r of who[sid]||[]){const li=el('li',null,r.title+' · '+r.case_id+' · '+T(ST[r.cells[sid].state][2],ST[r.cells[sid].state][3]));ul.append(li)}
 body.append(ul);return body}

// ---- 數字：原型的起點＋本次啟動後的真實增量（規格第 5.4、5.15 節）----
// 起點就是原型畫面上的數字；來源讀不到時不加（顯示起點，頁首由 dataNote 標明），不把讀不到當成 0 而不說。
const plus=(text,more)=>more>0?text.replace(/\d[\d,]*/,n=>N0(Number(n.replace(/,/g,''))+more)):text;
const grow=(node,more)=>{if(node)node.textContent=plus(node.textContent,more)};
const readable=source=>!REAL.down&&!REAL.unavail.includes(source);
const trackerKnown=()=>!REAL.down&&!countsUnknown(); // 工單系統讀不到但有上次的資料時，沿用它
function afterTower(){
 const cells=[...$('#main').querySelectorAll('tbody tr')].map(r=>r.children[1]),g=REAL.gate;
 [['gateway',g.passed],['gateway',g.blocked_by_policy],['evidence',g.blocked_by_permission],['gateway',g.sent_to_human]]
  .forEach(([source,n],i)=>grow(cells[i],readable(source)?n:0))}
function afterAopHome(){
 if(!trackerKnown())return;
 const [,done,stuck]=[...$('#main').querySelectorAll('tbody tr')].map(r=>r.children[1]);
 grow(done,REAL.done);
 const more=REAL.stuck.length,red=stuck.querySelector('.red');
 if(red)grow(red,more);else if(more)stuck.replaceChildren(el('span','red',tr('⚠ '+more+' 項')))}
function afterDash(){
 if(!trackerKnown())return;
 const kpi=$('#main').querySelectorAll('.kpi')[2],more=new Set(REAL.attention.filter(a=>a.kind=='approval').map(a=>a.case_id)).size;
 grow(kpi.querySelector('.v'),more);
 const args=JSON.parse(kpi.dataset.args);args[1]=plus(args[1],more);kpi.dataset.args=JSON.stringify(args)} // 右側說明的「目前值」

// ---- 信件中心：寄件匣的信放在原型的假信件之前；主旨、收件人、內文都是外部文字，只經 el() 寫入 ----
// 寄件匣沒有寄件人欄：依收件對象用該流程的 AI 信箱。沒有時間欄：只標「本次寄出」。
const mailFrom=m=>m.supplier_id?'p2p.agent@ai.tpm.com.tw':'o2c.agent@ai.tpm.com.tw';
const mailState=m=>m.status=='sent'?T('已寄出','Sent'):val(m.status);
const VARS={contact_name:['聯絡人','Contact'],missing_items:['待補資料','Missing items'],quote_id:['報價單編號','Quotation'],valid_until:['有效期限','Valid until'],order_id:['訂單編號','Order'],promised_date:['預定交期','Promised date'],shipment_id:['出貨單編號','Shipment'],invoice_number:['發票號碼','Invoice number'],amount_twd:['金額（新台幣）','Amount (TWD)'],due_date:['到期日','Due date'],days_overdue:['逾期天數','Days overdue'],subject:['主旨','Subject'],body:['內文','Body'],rfq_id:['詢價單編號','RFQ'],quote_deadline:['回覆期限','Quote deadline'],po_id:['採購單編號','Purchase order'],supplier_invoice_no:['供應商發票號碼','Supplier invoice number'],paid_twd:['付款金額（新台幣）','Paid (TWD)'],paid_date:['付款日','Paid on']};
const varName=k=>VARS[k]?T(VARS[k][0],VARS[k][1]):T('其他欄位 ','Other field ')+k;
function afterMail(){
 const bodies=$('#main').querySelectorAll('tbody'),list=bodies[bodies.length-1]; // 原型的「信件」表是本頁最後一張
 list.prepend(...REAL.mails.map(m=>{
  const row=el('tr','cl',el('td',null,mailFrom(m)),el('td',null,val(m.recipient)),el('td',null,'—'),el('td',null,val(m.subject)),el('td',null,mailState(m),el('div','muted',T('本次寄出','Sent in this session'))));
  row.dataset.real='1';row.dataset.mail=m.id;return act(row,'realMail',m.id)}))}
// 信件內容是範本的變數：自由文字信顯示內文，其他範本逐欄列出。
function mailBody(m){
 let v;try{v=JSON.parse(m.content)}catch(e){v=null}
 if(!v||typeof v!='object')return el('div',null,val(m.content));
 if(m.template=='free_text'){const text=el('div','card',val(v.body));text.style.whiteSpace='pre-wrap';return text}
 return kv(Object.entries(v).map(([k,x])=>[varName(k),Array.isArray(x)?x.join(T('、',', ')):val(x)]))}
function openMail(id){
 const m=REAL.mails.find(x=>x.id===id);if(!m)return;
 const box=el('div','box');box.dataset.real='1';
 const x=act(el('button','x','✕'),'closeM');x.setAttribute('aria-label',T('關閉','Close'));x.removeAttribute('role');x.type='button';
 box.append(x,el('h3',null,val(m.subject)),
  kv([[T('寄件帳號','From'),mailFrom(m)],[T('收件人','To'),val(m.recipient)],[T('主旨','Subject'),val(m.subject)],[T('狀態','Status'),mailState(m)+paren('本次寄出','sent in this session')],[T('案件編號','Case ID'),val(m.case_id)],[T('相關單據','Related document'),val(m.related_document_id)]]),
  el('h4',null,T('內文','Body')),mailBody(m));
 $('#modal').replaceChildren(box);$('#modal').classList.add('on');x.focus()}

// ---- 資料串連：交易案件列在原型的範例之前；打開一案列出整條證據與驗證結果 ----
const tableRow=(cells,name,arg)=>{const r=el('tr',name?'cl':null,...cells.map(c=>el('td',null,...[].concat(c))));r.dataset.real='1';return name?act(r,name,arg):r};
const headed=(heads,rows)=>el('table',null,el('thead',null,el('tr',null,...heads.map(h=>el('th',null,h)))),el('tbody',null,...rows));
function afterTrace(){
 const table=$('#main').querySelector('table');if(!table||!REAL.cases.length)return;
 const rows=REAL.cases.map(c=>{const r=tableRow([c.row.title,c.row.case_id,CODE[c.pid]+' '+procTag(c.pid),c.row.status=='open'?T('進行中','Open'):T('已結案','Closed')],'realEvidence',c.row.case_id);r.dataset.case=c.row.case_id;return r});
 const box=el('div',null,el('h3',null,T('交易案件的證據鏈','Evidence chain of each transaction')),el('div','muted',T('點選案件，查看證據與驗證結果。','Select a case to see its evidence and the result of the check.')),headed([T('案件','Case'),T('案件編號','Case ID'),T('流程','Process'),T('狀態','Status')],rows));
 box.id='real-trace';box.dataset.real='1';table.before(box)}
const brokenText=c=>c.records?T('第 '+c.records+' 行之後無法驗證','cannot be verified after line '+c.records):T('從第 1 行起就無法驗證','cannot be verified from line 1 on');
function actorName(a){
 if(!a)return '—';
 if(a.type=='human')return T('人員 ','Person ')+a.id;
 if(a.type=='service')return named(SERVICES,a.id);
 if(OTHER_AGENTS[a.id])return named(OTHER_AGENTS,a.id);
 const known=(REAL.gov?.agents?.agents||[]).find(x=>x.id===a.id);return known&&CODE[known.process_id]?agentName(known):String(a.id)}
async function evidenceBody(cid){
 let res=null;
 try{res=await getJ('/api/cases/'+encodeURIComponent(cid)+'/evidence?limit=1000')}catch(e){}
 const c=REAL.cases.find(x=>x.row.case_id===cid);if(!c)return null;
 const body=el('div');body.dataset.real='1';
 const chain=res&&res.chain,state=!chain?'unreadable':!chain.ok?'broken':chain.records?'ok':'empty';
 const verdict=el('div','banner '+(state=='ok'?'g':state=='broken'?'r':'w'),state=='unreadable'?T('讀不到','Cannot be read'):state=='broken'?brokenText(chain).replace(/^c/,'C'):state=='empty'?T('尚無紀錄','No records yet'):T('完整，'+chain.records+' 筆','Complete, '+chain.records+' records'));
 verdict.dataset.chain=state;
 body.append(...problems([]).map(warn),el('h3',null,c.row.title),kv([[T('案件編號','Case ID'),cid]]),el('h4',null,T('驗證結果','Result of the check')),verdict);
 if(state=='broken')body.append(el('div',null,T('問題出在第 '+chain.break_line+' 行：'+named(CHAIN_REASONS,chain.reason)+'。下方清單包含未能驗證的紀錄，無法解析的行不列出。','The problem is in line '+chain.break_line+': '+named(CHAIN_REASONS,chain.reason)+'. The list below includes records that could not be verified; lines that cannot be parsed are left out.')));
 // 資料介面是新到舊：先倒回寫入順序再依時間排，同一毫秒的紀錄才不會顛倒。
 const records=res?[...res.records].reverse().sort((a,b)=>Date.parse(a.ts)-Date.parse(b.ts)):[];
 if(!records.length)return body;
 if(state=='ok'?chain.records>records.length:records.length>=1000)body.append(el('div','muted',T('下方只列出最新的 '+records.length+' 筆。','Only the latest '+records.length+' records are listed below.')));
 const rows=records.map(r=>{const t=tableRow([fmt(r.ts),r.step_id?stepName(c.pid,r.step_id):'—',kindName(r.kind),actorName(r.actor),r.summary||'—']);t.dataset.ev=r.record_id;return t});
 body.append(el('h4',null,T('證據','Evidence')),headed([T('時間','Time'),T('步驟','Step'),T('類別','Kind'),T('誰','Who'),T('內容摘要（紀錄原文）','Summary (as recorded)')],rows));
 return body}

// ---- 確信、自主管理、Agent 名冊：原型的 O2C、P2P 列換成系統的設定；讀不到就寫讀不到，不留原型的結果 ----
// undefined：還沒讀到；null：讀不到。
const gov=name=>REAL.gov?REAL.gov[name]??null:undefined;
const noData=d=>d===undefined?T('讀取中…','Loading…'):T('讀不到','Cannot be read');
const lv=levels=>{const n=[...new Set(levels.filter(l=>l!=null))].sort((a,b)=>a-b);return !n.length?'—':n.length==1?'L'+n[0]:'L'+n[0]+T('～L','–L')+n[n.length-1]};
const grantsOf=pid=>(gov('autonomy')?.grants||[]).filter(g=>g.process_id===pid);
const agentName=a=>CODE[a.process_id]+(a.kind=='orchestrators'?'':' '+named(AGENT_ROLES,a.role))+' Agent';
// 原型表格的第 1、2 列是 O2C、P2P。
function replaceRows(rowsOf){
 const body=[...$('#main').querySelectorAll('table tbody')].pop();if(!body)return;
 const old=[...body.children].slice(0,2);
 ['o2c','p2p'].forEach((pid,i)=>old[i].replaceWith(...rowsOf(pid)))}
const note=text=>el('div','muted',text);
const levelKeys=doc=>Object.keys(doc?.criteria||{}).sort();
const levelName=k=>String(k).replace(/^level_/,'L');
function afterAssure(){
 const a=gov('assurance');
 replaceRows(pid=>{
  const s=a?.scenarios?.[pid],c=a?.certification?.[pid],name=CODE[pid]+' Agent';
  if(!s||!c)return [tableRow([name,'—',noData(a)])];
  const open=levelKeys(c).filter(k=>!c.criteria[k].not_available_in_mvp).map(levelName).join(T('、',', '));
  const row=tableRow([['🤖 '+name,note(T('確信測試案例 '+s.scenarios.length+' 個 · 認證標準 '+open+' · 點選查看',s.scenarios.length+' assurance scenarios · criteria for '+open+' · select to view'))],'—',T('尚無認證結果','No certification result yet')],'realAssure',pid);
  row.dataset.process=pid;return [row]})}
const percent=v=>Math.round(v*1000)/10+'%';
const times=n=>T(n+' 次',String(n));
const HISTORY={executed_actions_of_type:v=>T('同一動作正式執行至少 '+v+' 次','at least '+v+' executions of the action'),human_rejection_rate_max:v=>T('人類退回率上限 '+percent(v),'human rejection rate at most '+percent(v))};
const CRITERIA={min_runs_per_scenario:['每個測試案例至少執行','Runs per scenario, at least',times],max_invariant_rejection_rate:['模擬遭系統檢查拒絕的比例上限','Share of simulations refused by the checks, at most',percent],max_verification_failures:['驗證失敗次數上限','Verification failures, at most',times],inherits:['沿用的要求','Also requires everything of',levelName],min_production_history:['正式環境實績','Production history',v=>Object.entries(v).map(([k,x])=>HISTORY[k]?HISTORY[k](x):k+' '+x).join(T('；','; '))]};
const LISTS={required_scenarios_pass:['必須通過的測試案例','Scenarios that must pass'],required_scenarios_pass_additional:['另外必須通過的測試案例','Further scenarios that must pass']};
const scenarioList=ids=>el('ul',null,...ids.map(id=>{const li=el('li',null,named(SCENARIOS,id));li.dataset.scenario=id;return li}));
function assureBody(pid){
 const a=gov('assurance'),s=a?.scenarios?.[pid],c=a?.certification?.[pid],body=el('div');body.dataset.real='1';
 body.append(...problems([]).map(warn),el('h3',null,CODE[pid]+' Agent · '+T('確信測試案例與認證標準','Assurance scenarios and certification criteria')));
 if(!s||!c){body.append(note(noData(a)));return body}
 body.append(kv([[T('認證結果','Certification result'),T('尚無認證結果','No certification result yet')]]),el('h4',null,T('確信測試案例（'+s.scenarios.length+' 個）','Assurance scenarios ('+s.scenarios.length+')')),scenarioList(s.scenarios.map(x=>x.id)));
 for(const level of levelKeys(c)){
  const spec=c.criteria[level],box=el('div',null,el('h4',null,levelName(level)+T(' 認證標準',' certification criteria')));box.dataset.level=level;
  if(spec.not_available_in_mvp)box.append(note(T('目前版本不開放。','Not available in this version.')));
  const rows=Object.entries(spec).filter(([k])=>!LISTS[k]&&k!='not_available_in_mvp').map(([k,v])=>CRITERIA[k]?[T(CRITERIA[k][0],CRITERIA[k][1]),CRITERIA[k][2](v)]:[k,val(v)]);
  if(rows.length)box.append(kv(rows));
  for(const [k,n] of Object.entries(LISTS))if(spec[k])box.append(note(T(n[0],n[1])),scenarioList(spec[k]));
  body.append(box)}
 return body}
const capName=c=>c==null?T('未另設上限','No separate ceiling'):'L'+c;
function ceilings(grants){
 const capped=grants.filter(g=>g.autonomy_cap!=null);
 if(!capped.length)return capName(null);
 const range=lv(capped.map(g=>g.autonomy_cap));
 return capped.length==grants.length?range:T(capped.length+' 個動作限 '+range+'，其餘未另設上限',range+' for '+capped.length+' action(s), no separate ceiling for the rest')}
function afterAuto(){
 const a=gov('autonomy');
 replaceRows(pid=>{
  const name=(pid=='o2c'?'P-B01 ':'P-B02 ')+CODE[pid],grants=grantsOf(pid);
  if(!grants.length)return [tableRow([name,noData(a),noData(a)])];
  const row=tableRow([[name,note(T('點選查看每個動作','Select to see each action'))],lv(grants.map(g=>g.level)),ceilings(grants)],'realAuto',pid);
  row.dataset.process=pid;return [row]})}
const actionLabel=t=>ACTIONS[t]?actName(t):String(t);
const basisName=g=>named(BASES,g.basis)+(g.certification_ref?paren(g.certification_ref,g.certification_ref):'');
function autoBody(pid){
 const grants=grantsOf(pid),body=el('div');body.dataset.real='1';
 body.append(...problems([]).map(warn),el('h3',null,CODE[pid]+' · '+T('各動作的自主等級','Autonomy level of each action')));
 if(!grants.length){body.append(note(noData(gov('autonomy'))));return body}
 body.append(note(T('租戶政策設定的等級與依據。','Levels and basis as set in the tenant policy.')),headed([T('動作','Action'),T('等級','Level'),T('上限','Ceiling'),T('依據','Basis')],
  grants.map(g=>{const r=tableRow([actionLabel(g.action),'L'+g.level,capName(g.autonomy_cap),basisName(g)]);r.dataset.action=g.action;return r})));
 return body}
function afterAgents(){
 const a=gov('agents'),levels=gov('autonomy');
 replaceRows(pid=>{
  const tag=pid=='o2c'?'P-B01':'P-B02',list=(a?.agents||[]).filter(x=>x.process_id===pid).sort((x,y)=>(y.kind=='orchestrators')-(x.kind=='orchestrators'));
  if(!list.length)return [tableRow(['🤖 '+CODE[pid]+' Agent',noData(a),tag,'—','—'])];
  return list.map(x=>{
   const own=grantsOf(pid).filter(g=>x.actions.includes(g.action));
   const can=x.actions.length?T('可做的動作：','Actions: ')+x.actions.map(actionLabel).join(T('、',', ')):T('沒有直接執行的動作','Performs no action itself');
   const row=tableRow([['🤖 '+agentName(x),note(can)],x.kind=='orchestrators'?T('主責','Process owner'):T('角色','Role'),tag,'—',!x.actions.length?'—':levels?lv(own.map(g=>g.level)):noData(levels)]);
   row.dataset.agent=x.id;return row})})}

// ---- 接上原型 ----
const protoProc=PAGES.proc;
PAGES.proc=k=>{
 const pid=PROC_OF[k];
 if(!pid||!REAL.proc[pid])return protoProc(k);
 const [n,ab,en]=PR[k];
 return `<h2>${k} ${ab} ${n}</h2><div class="sub">${en}　<span class="chip b">${ENABLED[k]}</span> <span class="chip">${PCN[pClass(k)]}</span></div><div id="real-proc" data-k="${k}" data-real="1"></div>`};
const paint0=paint;
paint=function(){
 paint0();
 dataNote();
 const after={ws:afterWs,txflow:afterTx,proc:afterProc,tower:afterTower,aopHome:afterAopHome,dash:afterDash,mail:afterMail,trace:afterTrace,assure:afterAssure,auto:afterAuto,agents:afterAgents}[page];
 if(after)after();
 draw();
};
const act0=Object.assign({},ACT);
ACT.go=(e,v,id)=>{if(id=='txflow')REAL.pin=false;return act0.go(e,v,id)};
ACT.setTx=(e,v,i)=>{REAL.pin=true;return act0.setTx(e,v,i)};
ACT.txgo=(e,v,i)=>{REAL.pin=true;return act0.txgo(e,v,i)};
ACT.txgoLink=(e,v,i)=>{REAL.pin=true;return act0.txgoLink(e,v,i)};
// 從單據啟動的後續作業直接呼叫 go('txflow')：要停在那一筆新交易，不是真實案件。
ACT.ordStart=(e,v,id)=>{REAL.pin=true;return act0.ordStart(e,v,id)};
ACT.closeD=()=>{REAL.open=null;closeD()};
ACT.realTab=(e,v,id)=>{REAL.sel=id;REAL.pin=false;render()};
ACT.realStep=(e,v,cid,sid)=>openDrawer({kind:'step',cid,sid});
ACT.realProcStep=(e,v,pid,sid)=>openDrawer({kind:'proc',pid,sid});
ACT.realMail=(e,v,id)=>openMail(id);
ACT.realEvidence=(e,v,cid)=>openDrawer({kind:'evidence',cid});
ACT.realAssure=(e,v,pid)=>openDrawer({kind:'assure',pid});
ACT.realAuto=(e,v,pid)=>openDrawer({kind:'auto',pid});
ACT.realDecide=(e,v,id,decision)=>{v.stopPropagation();openDecision(id,decision)}; // 停止往外：按鈕不同時觸發列的跳頁
ACT.realOpenCase=(e,v,id)=>{REAL.sel=id;REAL.pin=false;go('txflow')};
refresh();
})();
