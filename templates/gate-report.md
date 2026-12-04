[GATE REPORT <G1|G1b|G2>] <JIRA-KEY>
[<machine>/<session>] 發出人：lead

# Gate 審查報告 — <G1|G1b|G2> — <JIRA-KEY>

**Gate**：<名稱>　**模式**：manual　**日期**：<ISO>
**產出物**：<需求規格連結 / 設計文件連結 / PR 連結>

## 誰可以放行
- 核准者：<姓名（accountId 前 8 碼）…>（來源：gates.yaml approvers 或 profile supervisors）
- 需要 <min_approvals> 位**不同**核准者留言 `GATE APPROVED`；任一核准者留言 `GATE REJECTED` 即駁回
- 只有本報告**之後**的留言算數

## 自動條件驗證結果
| 條件 | 結果 | 證據 |
|------|------|------|
| <criteria id> | PASS/FAIL | <怎麼驗的、輸出摘要> |

## 產出摘要（給人類 30 秒掌握）
<3-5 行：這張工單做了什麼、關鍵決策>

## Agent 風險提示（誠實揭露不確定處）
<例：「AC3 的邊界行為規格未明說，我採用 X 解讀」；無則寫「無」>

---
請在本工單留言，**第一行**寫 `GATE APPROVED` 或 `GATE REJECTED: <理由>`
