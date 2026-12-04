# HUMAN-INPUT — <一句話問題>

**關聯工單**：<JIRA-KEY>（已轉 Blocked）
**提出者**：<agent id>　**日期**：<ISO>
**指派給**：<supervisors 之一的人類帳號——建立時就要設定 assignee（`jira.py assign <KEY> <accountId>`），否則不會出現在任何人的待辦與通知裡>

## 情境
<2-4 行：什麼工作進行到哪裡遇到什麼>

## 具體問題
<一個明確、可回答的問題。多個問題 → 多張工單>

## 已考慮的選項
1. <選項 A>：<優缺點>
2. <選項 B>：<優缺點>

## Agent 建議
<建議選項 + 理由>

---
請直接在本工單留言回答；orchestrator 下個 session 會讀取並解除關聯工單的 Blocked。
