# MINDNEX 客戶端（客戶企業） 介面原型 v20.4：前端交接包

## 1. 交接包內容

| 路徑 | 說明 |
|---|---|
| `prototype/MINDNEX_客戶端_v20.4.html` | 原型單一檔案，可直接用瀏覽器開啟，作為視覺與互動的驗收基準 |
| `src/index.html` | 拆分後的頁面骨架（header、左側選單、主畫面、右側資訊欄、說明視窗、彈窗） |
| `src/styles.css` | 全部樣式，含淺色／深色主題變數 |
| `src/app.js` | 全部互動邏輯與模擬資料 |
| `src/i18n/en.js` | 英文對照字典 |
| `docs/nav_inventory.json` | 各角色可見的選單與頁面 ID（以程式自動擷取） |
| `docs/README.md` | 本文件 |

`src/` 與 `prototype/` 內容相同，只是拆成多個檔案，方便放進版控與套用框架。

## 2. 執行方式

不需安裝套件。直接用 Chrome／Edge 開啟 `src/index.html` 或 `prototype/` 內的單檔即可。右上角可切換角色及中文／English。

## 3. 原型架構（建議改寫對照）

| 原型機制 | 位置 | 正式版建議 |
|---|---|---|
| 全域狀態 `role`、`page`、`arg`、`LANG` | app.js | 改為 Store（Pinia／Redux／Zustand 等） |
| 路由 `go(id)` → `render()` | app.js | 改為 Router；頁面 ID 可直接作為路由名稱 |
| 頁面 `PAGES[id]()` 回傳 HTML 字串 | app.js | 每個頁面 ID 對應一個頁面元件 |
| 左側選單 `nav()` → `navRender()` | app.js | 選單元件；資料依角色權限從後端取得 |
| 全部展開／收合 `NC` 物件 | app.js | 選單展開狀態 |
| 右側說明視窗 `drawer()`／`dPush()`／`dBack()`／`closeD()` | app.js | Drawer 元件，具堆疊（次頁＋返回）；點主畫面即關閉；Esc 關閉 |
| 彈窗 `openM()`／`closeM()` | app.js | Modal 元件 |
| 表格 `tbl()`、說明表 `dtbl()`、流程方框 `flowHTML()` | app.js | 共用元件：DataTable、FieldDetail、ProcessFlow |
| 延遲警示 `stkList()`／`red()`／`stkOpen()` | app.js | 由後端 SLA 引擎提供；前端顯示紅字並可前往處理頁 |
| 欄位說明 `GLOSS`、步驟說明 `STEPD`／`STEPK`、資訊 `INFO` | app.js | 建議移到 CMS 或後端設定檔 |
| 多語 `tr()`／`trDom()` + `EN` 字典 | app.js + i18n/en.js | 改為標準 i18n（i18next／vue-i18n），以 key 管理；原型是以中文字串比對翻譯，**不建議沿用** |

## 4. 角色清單

| 角色代碼 | 名稱 |
|---|---|
| `BOD` | 董事會（唯讀） |
| `Chairman` | 董事長 |
| `CEO` | AI CEO 執行長 |
| `CSO` | AI CSO 策略長 |
| `CFO` | AI CFO 財務長 |
| `COO` | AI COO 營運長 |
| `CHRO` | AI CHRO 人資長 |
| `CSuO` | AI CSuO 永續長 |
| `CIO` | AI CIO 資訊長 |
| `CTO` | AI CTO 技術長 |
| `CISO` | AI CISO 資安長 |
| `CRO` | AI CRO 風險長 |
| `CCO` | AI CCO 法遵長 |
| `CLO` | AI CLO 法務長 |
| `CGO` | AI CGO 治理長 |
| `CAO` | AI CAO 稽核長 |
| `REV` | 覆核人員 李○○ |
| `OPR` | AI Operator（AI 經辦人員）陳○○ |
| `ADM` | 系統管理員 |

權限規則以 `docs/nav_inventory.json` 為準；正式版的權限必須由後端判斷，前端只負責顯示。

## 5. 選單與頁面清單

### AI 企業治理

| 頁面 ID | 選單名稱 | 可見角色 |
|---|---|---|
| `dash` | 職務儀表板 | BOD, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `exec` | AI 高階職能 | BOD, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `thr` | 門檻建議器 | BOD, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `actions` | 行動追蹤 | BOD, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D01` | P-D01 公司治理 | BOD, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D02` | P-D02 風險管理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D03` | P-D03 法規遵循 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D04` | P-D04 內控稽核 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D05` | P-D05 資安治理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-D06` | P-D06 永續 ESG | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `tower` | AI 控制塔 | CAO, CEO, CFO, CIO, CISO, CRO, CTO, Chairman |
| `assure` | AI 確信管理 | CAO, CEO, CFO, CIO, CISO, CRO, CTO, Chairman |
| `auto` | AI 自主管理 | CAO, CEO, CFO, CIO, CISO, CRO, CTO, Chairman |
| `aipol` | AI 政策合規 | CAO, CEO, CFO, CIO, CISO, CRO, CTO, Chairman |
| `merge` | 角色合併 | CGO, Chairman |
| `authset` | 授權與核准 | CEO, CFO, CRO, Chairman |
| `sod` | 職務分離 | CEO, CFO, CRO, Chairman |

### 我的工作台

| 頁面 ID | 選單名稱 | 可見角色 |
|---|---|---|
| `ws` | 待辦與核准 | ADM, CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |

### AI 營運平台

| 頁面 ID | 選單名稱 | 可見角色 |
|---|---|---|
| `aopHome` | 營運總覽 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `intake` | 單據收件 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `txflow` | 交易執行 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `mail` | 信件中心 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `proc:P-B01` | P-B01 訂單至收款 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `proc:P-B02` | P-B02 採購至付款 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `proc:P-B03` | P-B03 供應鏈管理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-B05` | P-B05 生產製造 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-B06` | P-B06 庫存管理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-B09` | P-B09 品質管理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-C01` | P-C01 整合報導 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-C02` | P-C02 人力資源 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `proc:P-C05` | P-C05 IT 服務管理 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman |
| `trace` | 資料串連 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `human` | 人力配置 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `agents` | Agent 名冊 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |
| `factory` | AI 營運廠房 | CAO, CCO, CEO, CFO, CGO, CHRO, CIO, CISO, CLO, COO, CRO, CSO, CSuO, CTO, Chairman, OPR, REV |

### 服務與帳務

| 頁面 ID | 選單名稱 | 可見角色 |
|---|---|---|
| `plan` | 已訂服務 | ADM, CAO, CEO, CFO, CIO, COO, Chairman |
| `accept` | 導入驗收 | ADM, CAO, CEO, CFO, CIO, COO, Chairman |
| `sla` | 支援與 SLA | ADM, CAO, CEO, CFO, CIO, COO, Chairman |
| `fees` | 費用用量 | CAO, CEO, CFO, Chairman |
| `notice` | 通知收件人 | ADM, CAO, CEO, CFO, CIO, COO, Chairman |

### AI 基礎設施

| 頁面 ID | 選單名稱 | 可見角色 |
|---|---|---|
| `afeHome` | 基礎總覽 | ADM, CAO, CCO, CEO, CFO, CIO, CISO, COO, CRO, CTO |
| `sup` | MDM-01 供應商 | CAO, CCO, CEO, CFO, CIO, COO, CRO, OPR, REV |
| `bank` | MDM-02 銀行帳戶 | CAO, CCO, CEO, CFO, CIO, COO, CRO, OPR, REV |
| `omd` | MDM-03 其他主檔 | CAO, CCO, CEO, CFO, CIO, COO, CRO, OPR, REV |
| `idm` | 身分存取 | ADM, CAO, CCO, CEO, CFO, CIO, CISO, COO, CRO, CTO |
| `bgauth` | 例外存取 | ADM, CAO, CCO, CEO, CFO, CIO, CISO, COO, CRO, CTO |
| `export` | 資料保存 | ADM, CAO, CCO, CEO, CFO, CIO, CISO, COO, CRO, CTO |
| `erp` | INT-01 ERP 連線 | ADM, CAO, CFO, CIO, CISO |
| `map` | INT-02 資料同步 | ADM, CAO, CFO, CIO, CISO |
| `mon` | INT-03 整合監控 | ADM, CAO, CFO, CIO, CISO |

## 6. 狀態顏色（低飽和、護眼）

| 狀態 | 顏色 | CSS 變數 |
|---|---|---|
| 已執行 | 柔綠 | --done / --doneb |
| 執行中 | 柔藍 | --run / --runb |
| 待人類核准 | 柔紫 | --hum / --humb |
| 即將逾時 | 柔黃 | --warn / --warnb |
| 卡住／逾時 | 柔紅 | --red / --redb |
| 已升級 | 深紅 | --esc / --escb |
| 尚未開始 | 灰 | --gray / --grayb |

## 7. 必須遵守的介面規則

1. 一般營運頁面不顯示產品價格或計價基礎；金額只出現在指定頁面（訂價中心、服務產品中心試算結果、費用與用量、帳款）。
2. 點選任何欄位、表格列或流程方框，右側開啟說明視窗；視窗內點欄位進入次頁並可返回；點主畫面或按 ✕／Esc 即關閉。
3. 中文介面全中文、英文介面全英文（產品名如 AI Control Tower、代碼如 P-B01、INT-01 除外）。
4. 🤖 代表 AI Agent 執行、👤 代表人類確認／核准；核准與執行分開，未核准不執行。
5. 逾 SLA 以紅色標示並寫明卡住的人員或 AI，可直接前往處理介面；1×／2×／3× SLA 逐級升級。
6. 個別薪酬任何人（含董事長）均不可查看；完整銀行帳號僅能限時顯示並記錄查看人。
7. 所有動作都要寫入稽核軌跡（時間、人員、原值、新值）。
8. 左側選單只顯示客戶已導入的服務與流程，未導入者不顯示。
9. 費用與用量必須與瑞智端使用同一截止時點與同一資料來源，並可用發票號碼比對。
10. 董事會、AI CAO 稽核長為唯讀；AI CAO 不可合併、不可核准營運交易。

## 8. 原型限制（正式版需由後端實作）

- 所有資料（客戶、交易、發票、金額、人員）均為**模擬資料**，需改接 API。
- 密碼、二次驗證碼是原型示範值，**不可**用於正式環境；正式版須接身分驗證服務（SSO／MFA）。
- 浮水印下載、Mail Agent 寄信、ERP 同步、正本 WORM 保存在原型中只是畫面模擬。
- 原型使用 inline `onclick` 與 HTML 字串組裝，正式版請改為元件事件綁定，並避免 XSS（不要直接插入未過濾的資料）。
- 表情符號圖示（🤖、👤）在部分環境可能缺字，正式版建議改用 SVG 圖示。
