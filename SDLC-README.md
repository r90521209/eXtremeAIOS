# SDLC Agent Framework v3（多代理軟體開發生命週期框架）

> 技術棧無關的元框架：以 Claude Code 多代理 + Jira 看板為協調中樞，
> 自動執行「需求 → 設計 → 開發 → 測試 → Review」流程，並可插拔擴充其餘 SDLC 階段。
>
> **v3 新增**：2～3 台機器、每台一個手動啟動的 Claude Code session，可平行處理**同一個** GitHub repo 與 Jira 專案；
> 只有一台機器時行為與 v2 相同。
>
> **執行者**：任何 Claude Code 可用模型（設計基準：Sonnet 級）
> **監督者**：一位或多位人類（gate 核准者可多人）

---

## 這是什麼

這個 repo 是一套**流程框架本體**，不是某個專案的程式碼。它定義了：

1. **協調模型** — 多個 agent（甚至多台機器上的多個 session）如何透過 Jira 工單與 git 分支協作而不互相干擾（docs/01、docs/09）
2. **SDLC 狀態機** — 工單如何在各階段流轉、每個階段的進入/退出條件、gate 的核准規則（docs/02）
3. **代理目錄** — 每個 agent 的職責、工具權限、模型層級（docs/03 + `.claude/agents/`）
4. **實例化方法** — 如何把這套元框架套用到任何具體專案，單機或多機（docs/04）
5. **模組系統** — 如何增刪 SDLC 階段模組（架構設計、調研、部署…）（docs/05 + `modules/`）
6. **監督與控管** — 人類如何放行、介入、排錯、看指標（docs/06、07）
7. **確定性腳本** — 認領／租約、身分檢查、gate 判定、事件寫入、housekeeping 都是有測試的腳本（`scripts/`、`tests/`）

框架**不寫死**任何 Jira 站台、GitHub 帳號、專案 key 或人員：這些只存在於你專案的
`project-profile.yaml` 與 `config/agents.yaml`。

## 核心設計原則（所有決策的依據）

| # | 原則 | 意涵 |
|---|------|------|
| P1 | **Jira 是工單事實來源；git 是「誰持有哪張票」的事實來源** | Agent 之間不直接對話。狀態、決策、產出連結寫在工單上；claim 是 git 分支（原子互斥）。任何 session 掛掉都能從看板與 repo 恢復。 |
| P2 | **判斷外化** | 執行模型是 Sonnet 級。品質不靠模型自覺，靠機器可判定的規則：測試門檻、CI 綠燈、checklist，以及 `scripts/` 的確定性實作。 |
| P3 | **關卡可切換** | 每個階段轉換點是一個 gate，`config/gates.yaml` 決定 `manual`（核准者放行）或 `auto`（機器可驗證的條件達成自動放行）。 |
| P4 | **模型分層** | 貴模型只做關鍵決策（每台機器每週有額度），Sonnet 跑主流程，Haiku 跑例行工作。見 `config/models.yaml`。 |
| P5 | **模組化** | 核心流程最小化；其他能力以模組插拔，介面定義在 docs/05。 |
| P6 | **可觀測** | 每張工單記錄指標事件；無 silent failure——卡住的工單一定會浮上報告。 |

## 快速啟動（給人類）

```
1. 讀 docs/06-operations.md 的「首次啟動」章節
2. 依 docs/04-project-instantiation.md 建立你的專案（Jira 專案 + GitHub repo + 填 project-profile.yaml）
3. 在專案 repo 開 Claude Code，輸入 /sdlc:start
4. 需要第二台以上機器時，做 docs/04 的 Phase D（建立 config/agents.yaml 即切換成多機模式）
```

從 v2 升級：見 [MIGRATION-v2-to-v3.md](MIGRATION-v2-to-v3.md)。變更紀錄：[CHANGELOG.md](CHANGELOG.md)。

## 快速啟動（給接手的 AI 模型）

**先讀 `docs/00-handover.md`，那是寫給你的。** 依其中的 bootstrap 順序（含身分檢查與角色判定）讀完必要文件後再行動。

## Repo 結構

```
├── README.md                    ← 你在這裡
├── CHANGELOG.md / MIGRATION-v2-to-v3.md
├── CONSTITUTION.md              ← 專案工程原則骨架（實例化時改成你專案的）
├── project-profile.yaml         ← 專案設定範例（含 jira／github／supervisors）
├── modules-enabled.yaml         ← 已啟用的模組
├── docs/
│   ├── 00-handover.md           ← 交接文件（接手模型第一份必讀）
│   ├── 01-architecture.md       ← 框架架構與協調模型
│   ├── 02-sdlc-workflow.md      ← 狀態機與 gate 定義（含多核准者規則）
│   ├── 03-agent-catalog.md      ← 代理目錄
│   ├── 04-project-instantiation.md ← 專案實例化指引（單機 Phase A–C、多機 Phase D）
│   ├── 05-module-registry.md    ← 可插拔模組規格
│   ├── 06-operations.md         ← 監督者手冊
│   ├── 07-metrics-retrospective.md ← 指標與回顧
│   ├── 08-flow-diagrams.md      ← 流程圖（含多 session 疊加圖）
│   ├── 09-multi-session.md      ← v3：多機多 session 協議完整規格
│   └── design-system.md         ← 視覺規範骨架（無 UI 的專案可刪）
├── config/
│   ├── gates.yaml               ← 關卡開關、核准者、門檻、hold
│   ├── topology.yaml            ← claim 過期時間、WIP 上限（扁平 key: value）
│   ├── agents.yaml.template     ← 機器登記表範本（建立 agents.yaml = 啟用多機模式）
│   ├── models.yaml              ← 模型分層路由
│   ├── jira-workflow.yaml       ← Jira 工單類型/狀態機/顯示用欄位
│   ├── limits.yaml              ← Token / rate limit / CI 預算
│   └── project-profile.template.yaml ← 專案設定模板
├── scripts/                     ← 確定性腳本（stdlib only）：claim / identity_check / gate_decision /
│                                   emit_event / housekeeping / merge_pr / audit / sync_main / miniyaml
├── tests/                       ← 腳本的離線測試（python -I -m unittest discover -s tests）
├── .claude/
│   ├── CLAUDE.md                ← orchestrator 共通規則
│   ├── roles/{lead,worker}.md   ← 兩種角色的專屬規則
│   ├── agents/                  ← 子代理定義
│   ├── commands/                ← /sdlc:* 指令
│   └── settings.local.example.json ← 每台機器的權限範本（settings.local.json 不進版控）
├── templates/                   ← 工單、需求文件、review checklist、報告模板
├── modules/                     ← 可插拔模組（目前實作：architecture）
├── metrics/                     ← events/<KEY>.<machine>.jsonl 指標事件、回顧報告
└── .github/workflows/ci.yml     ← CI 範本（需依 profile 改成你的指令）
```

## 版本與相容性

- 框架版本：`3.0.0`
- Jira 整合：**jira-skill ≥ 1.2.2**（`jira.py`，不使用 Atlassian MCP）
- Git 平台：GitHub（PR + GitHub Actions）。Free 私有 repo 沒有 branch protection，v3 以規則與機器端 deny 規則補位（docs/09 §6）
- Python：腳本需要 Python ≥ 3.8（只用標準函式庫；PyYAML 非必要）
- Claude Code subagent 格式：`.claude/agents/*.md`，YAML frontmatter（`name/description/tools/model`）
