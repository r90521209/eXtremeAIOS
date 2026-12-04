# 04 — 專案實例化指引

> 本框架是技術棧無關的**元框架**。本文件定義把它套用到一個具體專案的完整程序。
> 實例化可由人類執行，也可由 orchestrator 在人類監督下執行（每步產出讓人類確認）。

## 核心機制：project-profile.yaml

技術棧無關的關鍵：**框架文件與 agent 永不寫死任何具體指令**（如 `npm test`、`pytest`）。
所有專案特定資訊集中在專案 repo 根目錄的 `project-profile.yaml`（模板：`config/project-profile.template.yaml`）。
Agent 執行任何 build/test/lint 動作前，一律先讀 profile 取得指令。

Profile 涵蓋：專案身分（Jira 站台與專案 key、共用的 GitHub 帳號、gate 核准者 `supervisors`）、技術棧宣告、指令集（build/test/lint/coverage）、品質門檻、程式碼慣例、目錄結構說明、部署資訊（模組用）。
**你的 Jira 站台、GitHub 帳號、人員只寫在 profile（與 `config/agents.yaml`）**，框架其他檔案一律不出現具體值。

## 實例化程序

### Phase A — 基礎設施（人類執行或確認，一次性）

```
A1. 建立 GitHub repo
    - 初始化 main 分支
    - 所有機器共用同一個 GitHub 帳號（記入 profile 的 github.account），每台機器各自 `gh auth login`
    - branch protection：GitHub Free 的私有 repo 沒有此功能（API 回 403）。有 Pro／組織方案或公開 repo 時才設定
      「main 需 PR + status checks」。沒有時，v3 以規則＋每台機器的 deny 規則替代，風險已在 docs/09 §6 明寫
    - 準備 repo 權限的 token（供 gh CLI 使用）

A2. 建立 Jira 專案
    - 依 config/jira-workflow.yaml 設定：
      * 工單類型：Epic / Story / Sub-task / HUMAN-INPUT(可用 Task+label 代替) / BUG
        （名稱若本地化，記入 profile 的 jira.issue_types）
      * 狀態機：Backlog / Refining / Designing（啟用 architecture 模組時）/ Awaiting Gate /
                Ready / In Progress / Testing / In Review / Done / Blocked
      * 自訂欄位（選填，僅供人類在看板上看，框架判斷不依賴它們）：
                  Agent Lock (text)、Lock Timestamp (datetime)、Reopen Count (number)、
                  Human Touch Count (number)、Stage Entered At (datetime)
        欄位須加到專案的 create/edit screen，agent 才寫得進去；不建也能運作。
    - 取得 supervisors 的 accountId（人類各自 `jira.py whoami`，或 `jira.py assign` 用的使用者搜尋）填入 profile
    - Jira 一律走 jira-skill（不使用 Atlassian MCP）：
        每台機器 git clone jira-skill → ~/.ai-skills/jira，版本須 ≥ 1.2.2
        每台機器用「自己的 Jira 帳號」與「自己的 API token」執行
          jira.py config init <name> --site https://<site>.atlassian.net --email <該機器帳號> --project <KEY> --set-default

A3. 建立 CI（GitHub Actions）
    - 依 profile 的指令改 .github/workflows/ci.yml 範本：lint → test → coverage 門檻檢查
    - CI 綠燈是 G2 的硬條件；多機時請留意 Actions 分鐘預算（config/limits.yaml ci_budget）

A4. 複製框架到專案 repo
    - 將本框架 repo 的 .claude/、config/、templates/、docs/、scripts/、tests/（可選）、metrics/ 複製進專案 repo
      （或以 git submodule / subtree 引用框架 repo，便於框架升級）
    - 複製 config/project-profile.template.yaml → 專案根目錄 project-profile.yaml
    - 複製 .claude/settings.local.example.json → .claude/settings.local.json（不進版控，每台機器各自一份）
```

### Phase B — Profile 填寫（orchestrator 可協助草擬，人類確認）

```
B1. 填寫 project-profile.yaml 全部必填欄位（含 jira.site、github.account、supervisors）
B2. 驗證每條指令可實際執行（在空專案骨架上跑通 build/test/lint）
B3. 人類確認 profile → commit
B4.（建議）在專案根目錄建立 CONSTITUTION.md，記錄跨故事都適用、
    不該每次重新判斷的工程原則（失敗處理哲學、安全預設、測試哲學、
    範圍紀律、程式碼風格等）。requirements-analyst / architect /
    reviewer 三個 agent 會在存在時自動讀取並套用，用來收斂判斷
    call，而非取代揭露義務。非必填——沒有這份文件時 agent 照常
    運作，只是每次都要從零判斷。
```

### Phase C — 冒煙驗證（正式啟用前必做）

```
C1. 在 Jira Backlog 建一張刻意簡單的 Story（例如「加入 /health 端點回傳 200」）
C2. gates.yaml 全部設 manual
C3. /sdlc:start，讓框架完整走一遍：需求 → G1 → 開發 → 測試 → review → G2 → 合併
C4. 檢查驗證清單：
    [ ] 需求規格格式正確、G1 報告有產出
    [ ] 分支/commit/PR 命名符合規範、PR 關聯到 Jira
    [ ] 測試對照表存在、CI 綠燈
    [ ] review checklist 完整、G2 報告有產出
    [ ] 指標事件有記錄（metrics/events/<KEY>.<machine>.jsonl，經 housekeeping PR 合併進 main）
    [ ] 合併後工單自動到 Done
C5. 冒煙通過 → 專案正式啟用；未通過 → 修正後重跑 C1-C4
```

**單機即可啟用**：沒有 `config/agents.yaml` 就是單機模式（v2 行為），做完上面就能用。

### Phase D — 多機啟用（需要第二台以上機器時才做）

```
D1. 每台機器：安裝 Claude Code、gh（登入共用的 GitHub 帳號）、jira-skill ≥ 1.2.2（用自己的 Jira 帳號與 token）
D2. 每台機器在本機跑 `jira.py whoami`，把 accountId 記下來
D3. 人類建立 config/agents.yaml（範本 config/agents.yaml.template）：每台一筆 id＋jira_account_id（＋claude_account）。
    agent 帳號不可放進 profile 的 supervisors
D4. 檢查 config/topology.yaml（wip_per_session、wip_global、過期時間）與 gates.yaml 的 approvers／min_approvals
D5. 每台機器：git pull、設定 `git config user.name sdlc-agent-<machine>`、設定 .claude/settings.local.json
D6. 每台機器先單獨跑 `python scripts/identity_check.py --machine <id>`，必須 exit 0（用錯帳號會在這裡被擋下）
D7. 雙機冒煙：開兩張簡單且互不相關的 Story，兩台機器同時 /sdlc:start；驗證
    [ ] 兩台各認領不同的票、沒有人處理同一張（claim.py list）
    [ ] 一台是 lead、一台是 worker；G2 由 lead 合併
    [ ] 把 lead 的 session 關掉，15 分鐘後 worker 自動成為新 lead
    [ ] 一張票的 claim 停止心跳 60 分鐘後可被接手，舊 session 再心跳得到 exit 4
D8. 再加第三台：重複 D1–D6，然後三機冒煙一次
```

### 新增一台機器（檢查清單）

D1–D3 的單台版本：新機器做 D1、D2 → 人類在 `agents.yaml` 加一筆 → 新機器 D5、D6。**不要**直接共用別台機器的
Jira 帳號或 token；如果真的要共用，必須兩台都標 `shared_jira_account: true`（會有警告，且留言只能靠
`[<agent-id>]` 前綴區分）。新增機器後視需要調高 `wip_global`。

## 已知環境陷阱：`.claude/settings.local.json` 的權限規則綁死絕對路徑

`settings.local.json` 是每台機器各自的 Claude Code 權限清單（v3 起**不進版控**，範本是
`.claude/settings.local.example.json`）。其中涉及 Bash 指令的 `permissions.allow` 規則，實測會**綁死當下的專案
絕對路徑**：Claude Code 執行 Bash 指令時，常自動補上 `cd "<專案根目錄的絕對路徑>" &&` 前綴，不是你在委派指令裡
打的單純指令本身。這代表：

- **專案資料夾搬移、改名、換一台機器 clone 到不同路徑**，含 `cd "舊路徑" && ...` 前綴的規則會全部失效，
  對應動作會重新跳出確認提示。這不是 bug，是這份清單本來就按路徑與機器走。

**踩到時怎麼處理**：不要憑印象重寫指令字串。跳出確認提示時，**直接複製提示框裡逐字顯示的完整指令文字**
（含 `cd "..." &&` 前綴）貼進 `allow` 陣列。
範本裡的 `git push … main` deny 規則是 Free 方案下對 main 唯一的機械防線，每台機器都要保留。

v3 的腳本（`scripts/*.py`）接收簡單參數、不需要在指令列放 JSON，所以一條 `Bash(python scripts/<name>.py *)` 規則即可穩定涵蓋，
不再有 v2 事件寫入的反覆確認問題。

## 多專案共用

- 框架 repo 作為上游；各專案 repo 引用之（submodule/subtree/複製）。
- 專案差異**只允許**存在於:project-profile.yaml、gates.yaml（各專案可有不同關卡策略）、模組啟用清單。
- 框架本體文件與 agent 定義若需專案特化 → 那是框架的缺陷，應回饋修改上游框架而非分叉。

## 既有專案（非綠地）套用補充

1. Phase A 心態調整：GitHub repo 可能已存在，不必重建，只需補
   CI（有 branch protection 可用時再補）；Jira 專案一律全新建立（框架永遠假設 Jira
   是唯一事實來源，即使程式碼不是從 0 開始，工單追蹤也要從 0 開始）；
   框架檔案（`.claude/`、`config/`、`templates/`、`docs/`）是**疊加**
   進既有 repo，不觸碰任何既有程式碼。
2. Phase B 額外產出「現況盤點」：既有測試狀態、lint 基線、目錄結構 →
   寫入 profile 的 `conventions` 與 `notes`。**但只把慣例宣告寫進
   profile 還不夠**——這只是文字描述，不代表 agent 真的讀懂了既有程式碼
   在做什麼。建議額外做一輪「既有程式碼慣例掃描」（人類或 orchestrator
   協助皆可），把實際觀察到的 pattern（命名風格、錯誤處理形狀、目錄
   結構潛規則）寫成 `CONSTITUTION.md` 初稿——既有專案的判斷基準應該是
   **這個 repo 已經在用的做法**，不是 agent 憑空發明的一套新規範。
3. **既有功能沒有 `docs/design/<KEY>.md`**：architecture 模組（若啟用）
   的 architect/reviewer 平常會讀之前的設計文件維持跨故事一致性，既有
   功能完全沒有這些文件可讀，這一步永遠會落空。要在 profile 的
   `notes` 明確寫一句「舊功能無設計文件，一致性請直接讀對應原始碼」，
   否則 agent 可能誤判為「沒有先例」而自行重新發明一套設計，跟既有
   實作互相矛盾。
4. 若既有測試不綠：先開一個「基線修復」Epic 把測試修綠，再啟用框架
   （框架假設 main 永遠是綠的）。
5. 覆蓋率門檻從現況值起步，於 profile 註記逐步提高的計畫。
6. **Phase C 冒煙驗證不能因為「已經有程式碼」而省略。** 開一張刻意
   簡單的 Story（不要挑真正要開發的功能），先驗證 agent 能不能在這個
   既有目錄結構裡正確導航、遵守既有慣例、走完整個 G1→開發→測試→
   review→G2 流程，再放心把真正的新功能交給它——既有專案的複雜度通常
   遠高於空骨架，冒煙測試在這種情境下更容易也更需要抓出 agent 誤解
   既有架構的狀況。
