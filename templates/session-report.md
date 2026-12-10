**lead_miss：<n> 次；凍結：<無 / 已凍結（等待使用者解除）/ 曾凍結已解除>**（必填第一行；來源 `python scripts/audit.py --session <本 session id>` 的 `checked.lead_miss`，0 次也要寫「0 次」。缺這一行視為審計失敗；每筆列出票號、種類、遲到分鐘數）

# Session 報告 — <日期> <agent-id：machine/session>

**模式**：solo / multi　**角色**：lead / worker / lead+worker　**機器**：<machine>
**身分檢查**：通過 / 警告：<identity_check 的 warnings，例如共用 Jira 帳號；無則「無」>

## 本次進度
| 工單 | 起始狀態 → 結束狀態 | 備註 |
|------|----------------------|------|

## 目前持有與全域狀況（`claim.py list`）
- 本機持有的 claim：<清單，應為空（已釋放）或註明原因>
- 全域 WIP：<n> / <wip_global 或「不限」>；lead：<machine/session 或「無」>
- 過期（stale）的 claim：<清單；無則「無」>

## 等待你的動作 ⚠️
- **待放行 gate**：<工單 + gate + 報告位置 + 已有幾位核准／還需幾位；無則「無」>
- **HUMAN-INPUT 待回答**：<工單清單；無則「無」>
- **待你合併的 housekeeping PR**：<清單；無則「無」>

## 紅色區 🔴
- Blocked > 3 天：<清單；無則「無」>
- Reopen ≥ 3（已 escalation）：<清單；無則「無」>
- Silent failure 檢查：<必須為 0；否則列出>
- claim_lost / claim_reaped / 設定不一致（gates.yaml 雜湊不同的 session）：<清單；無則「無」>

## 資源使用
- Token 用量估計：<粗估>
- 高階模型使用（本機）：<次數> / 週上限 <cap>
- Rate limit 事件：<無 / 描述>

## 下個 session 建議起點
<1-2 行>
