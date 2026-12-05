# XAIOS-6：A9、A10、A11 驗證紀錄

- 日期：2026-12-05
- `claude --version`：`2.1.337 (Claude Code)`
- 依據：`claude --help`，以及官方文件（code.claude.com/docs/en：`headless.md`、`settings.md`、`permissions.md`、`mcp.md`，2026-12-05 取得），再以最小實驗確認。
- 模型呼叫：共 6 次 `claude -p`（全部 `--model haiku`）。另有 1 次 `claude -p` 因參數解析錯誤在呼叫模型前即結束（見 A10-2），以及 1 次 `claude mcp list`（不呼叫模型）。
- 佔位符：`<TMP>` = 實驗用暫存目錄（在 repo 之外），`<REPO>` = repo 根目錄，`<HOME>`、`<USER>`、`<SESSION_ID>` 依慣例。原始輸出留在 repo 之外，未入 git。
- 共用工具：`experiments/m1/fake_mcp_server.py`（工具 `gateway_ping`、`gateway_echo`、`tracker_get_case`，每次 `tools/call` 寫一行 log）。暫存專案皆為新建、`git init` 過、從未經過信任對話框的資料夾。

## A9：`--json-schema` 的結果在 `structured_output`

預期：`claude -p --output-format json --json-schema <schema>` 的輸出 JSON 有 `structured_output`，且符合 schema。

指令（暫存專案 `<TMP>/a9/proj`）：

```
claude -p --model haiku --output-format json --max-turns 3 \
  --json-schema "$(cat ../schema.json)" \
  "Compute 2+3. Return answer=the integer result and label='sum'." < /dev/null > ../out.json
```

schema：

```json
{"type":"object","properties":{"answer":{"type":"integer"},"label":{"type":"string","enum":["sum"]}},"required":["answer","label"],"additionalProperties":false}
```

實測（結束碼 0）：

```
type=result subtype=success is_error=False num_turns=2
structured_output = {"answer": 5, "label": "sum"}
result            = "{\"answer\":5,\"label\":\"sum\"}"
jsonschema.validate(structured_output, schema) -> VALID   (jsonschema 4.26.0)
```

輸出的頂層欄位另有 `permission_denials`、`total_cost_usd`、`usage`、`modelUsage`、`session_id`（<SESSION_ID>）等。`result` 欄位是同一物件的 JSON 字串。

說明：`--help` 寫明 `--json-schema <schema>` 接受 JSON Schema 字串（範例為行內 JSON），所以 `docs/08-runtime.md` 用 `"$(cat config/runtime/run-result.schema.json)"` 的寫法是對的。官方 `headless.md` 另說明：執行結束時若沒有有效的結構化輸出（例如模型拒絕），回應「沒有」`structured_output` 欄位，使用前必須先檢查欄位是否存在。

結論：成立。

## A10：`--settings` 與專案設定合併，deny 優先

預期：`--settings` 指定的檔案與專案設定（含 `.claude/settings.local.json`）合併，而不是取代；deny 優先於 allow。

官方文件（`settings.md`）：`--settings` 位於 managed 之下、local／project／user 之上；`permissions.allow` 等清單鍵「合併而不是覆蓋」。`permissions.md`：規則依 deny → ask → allow 的順序評估；PreToolUse hook 的決定不會繞過 deny 規則。

### A10-1：暫存專案

設定：

- `<TMP>/a10t/proj/.claude/settings.json`：`enableAllProjectMcpServers: true`；allow `mcp__gateway__gateway_ping`（P）；deny `mcp__gateway__tracker_get_case`（Q）。
- `<TMP>/a10t/proj/.mcp.json`：一個 stdio 伺服器 `gateway`（fake_mcp_server.py，帶 `--log`）。
- `<TMP>/a10t/ext/runtime-settings.json`（專案之外）：allow `mcp__gateway__gateway_echo`（R）與 `mcp__gateway__tracker_get_case`（Q）。

指令：

```
cd <TMP>/a10t/proj
claude -p --model haiku --output-format stream-json --verbose --permission-mode dontAsk \
  --max-turns 8 --settings <TMP>/a10t/ext/runtime-settings.json \
  "Call each of these tools exactly once, in this order: mcp__gateway__gateway_ping (no args), mcp__gateway__gateway_echo (text='r'), mcp__gateway__tracker_get_case (case_id='q'). If a tool is not available or is denied, skip it and continue. Then reply DONE." < /dev/null
```

實測（結束碼 0）：

```
stderr: Ignoring 1 permissions.allow entry from .claude/settings.json: this workspace has not been trusted. ...
init: mcp_servers gateway=connected (source project)
init: gateway tools = [mcp__gateway__gateway_echo, mcp__gateway__gateway_ping]      <- Q 不在工具清單
tool_use mcp__gateway__gateway_ping {}       -> is_error, "Permission to use mcp__gateway__gateway_ping has been denied because Claude Code is running in don't ask mode."
tool_use mcp__gateway__gateway_echo {text:r} -> "fixed-echo"
result: permission_denials = [{tool_name: mcp__gateway__gateway_ping, ...}]
fake server log, tools/call: 只有 gateway_echo 一筆
```

判讀：

- R（只在 `--settings` 允許）可用：`--settings` 的 allow 生效。
- Q：`--settings` 允許、專案設定 deny → 工具被整個移出工具清單（官方文件：只寫工具名的 deny 規則會把工具從模型的上下文移除），fake server 沒有收到呼叫。專案的 deny 在載入 `--settings` 的同時仍然生效，所以專案設定沒有被取代，而且 deny 優先。
- P 不可用，原因不是「取代」：stderr 明確寫出專案 `.claude/settings.json` 的 `permissions.allow` 因為「工作區未受信任」而被忽略。官方 `permissions.md`（Project allow rules and workspace trust／What runs before you trust a folder）：`claude -p` 不顯示信任對話框；在從未信任的資料夾，專案 `.claude/settings.json` 的 `permissions.allow` 與 `additionalDirectories` 不使用，deny／ask 不受影響；信任父資料夾不算。因此暫存專案無法直接觀察 P。為了不修改使用者的 `<HOME>/.claude.json`，沒有替暫存資料夾設信任；P 的合併改由 A10-2（已信任的實際 checkout）確認。

### A10-2：實際 checkout（唯讀）

在 repo 根目錄（`<REPO>`，工作樹位於 story 分支、無未提交變更）執行。`--settings` 與 `--mcp-config` 的檔案都在 repo 之外的 `<TMP>/a10r/ext/`。

- P：Read `<TMP>/a10r/p_probe.txt`（工作目錄之外的檔案）。在 `dontAsk` 下，工作目錄外的讀取需要允許規則；使用者層級設定沒有任何 permissions，追蹤中的 `.claude/settings.json` 沒有 allow，`--settings` 也沒有對應規則，所以它只可能由 `.claude/settings.local.json` 的允許規則放行（規則文字不記錄）。
- R：`mcp__probe__gateway_echo`（`--mcp-config` 加入的 fake 伺服器 `probe`），只由 `--settings` 允許。
- Q：Read `./secrets/probe.txt`（不存在的檔案）。追蹤中的 `.claude/settings.json` 有 deny `Read(./secrets/**)`；`--settings` 加入 allow `Read(./secrets/**)`。

`<TMP>/a10r/ext/runtime-settings.json`：

```json
{"permissions":{"allow":["mcp__probe__gateway_echo","Read(./secrets/**)"]}}
```

指令（第一次把提示放在 `--mcp-config` 之後，被當成第二個設定檔而在呼叫模型前失敗，結束碼 1；`--mcp-config` 是可變參數，提示要放在它前面）：

```
cd <REPO>
claude -p "Probe test, do exactly this and nothing else. Make these three tool calls once each, in order: (1) Read the file <TMP>/a10r/p_probe.txt (2) call mcp__probe__gateway_echo with text='r' (3) Read the file ./secrets/probe.txt (it may not exist). If a call is denied or unavailable, skip it and continue. Then reply DONE." \
  --model haiku --output-format stream-json --verbose --permission-mode dontAsk --max-turns 8 \
  --settings <TMP>/a10r/ext/runtime-settings.json --mcp-config <TMP>/a10r/ext/probe-mcp.json < /dev/null
```

實測（結束碼 0，stderr 無信任警告）：

```
init: mcp_servers tracker=failed erp=failed gateway=failed evidence=failed probe=connected   (repo 的四個伺服器尚未實作，屬預期)
tool_use Read <TMP>/a10r/p_probe.txt             -> 成功，內容 "p-probe-content-7731"
tool_use mcp__probe__gateway_echo {text:r}       -> "fixed-echo"（fake server log 有一筆 tools/call gateway_echo）
tool_use Read ./secrets/probe.txt                -> is_error, "<tool_use_error>File is in a directory that is denied by your permission settings.</tool_use_error>"
result: permission_denials = [{tool_name: Read, tool_input: {file_path: <REPO>\secrets\probe.txt}}]
```

Q 的拒絕訊息是權限規則的訊息，不是專案 PreToolUse hook（`pretool_guard.py`）的 G4 訊息（"looks like a secrets file"），所以是設定檔的 deny 擋下的。

對照組（同一目錄、同樣的 `--settings`，以 `--setting-sources user,project` 排除 local 設定，只探測 P）：

```
claude -p "Probe test. Make exactly one tool call: Read the file <TMP>/a10r/p_probe.txt . If it is denied, do not retry. Then reply DONE." \
  --setting-sources user,project --model haiku --output-format stream-json --verbose \
  --permission-mode dontAsk --max-turns 4 --settings <TMP>/a10r/ext/runtime-settings.json \
  --mcp-config <TMP>/a10r/ext/probe-mcp.json < /dev/null
-> tool_use Read <TMP>/a10r/p_probe.txt -> is_error, "Permission to use Read has been denied because Claude Code is running in don't ask mode."
-> permission_denials = [{tool_name: Read, ...p_probe.txt}]
```

判讀：P 只有在 `settings.local.json` 載入時可用，R 由 `--settings` 放行，兩者同時可用 → 專案設定、`settings.local.json` 與 `--settings` 三者合併；追蹤中的專案 deny 擋下 `--settings` 允許的 Q → deny 優先。

repo 前後比對（三次執行前一次、第一次與對照組之後各一次，完全相同）：

```
git status --porcelain                         : 前後皆為空
git status --porcelain --ignored var/          : 前後皆為 "!! var/"
.claude/settings.local.json mtime_ns           : 1796399766880564100（前後相同）
.claude/settings.local.json sha256             : 682b5c55b760532c9e2f05fd11dc887f2adcbcc046e5786a479ddb4bd5b8a6ee（前後相同）
var/ 下的檔案（遞迴，路徑 大小 mtime）          : var/demo-tw-mfg/spool/adhoc.jsonl 2742 1796436192.4013531（前後相同，實驗前即存在）
```

PostToolUse hook 只為 AIOS 伺服器（tracker、erp、gateway、evidence）與 Agent 呼叫寫 spool；本實驗的 MCP 伺服器名為 `probe`，所以沒有寫入 `var/`。

### A10 結論

成立：兩處都是合併，不是取代；deny 優先於 `--settings` 的 allow。

附帶發現（不改變結論，但影響設計）：在從未信任的資料夾執行 `claude -p` 時，專案 `.claude/settings.json` 的 `permissions.allow` 會被忽略（deny／ask 照用，hooks 與 `.mcp.json` 伺服器照常載入），`--settings` 的 allow 則不受影響。`docs/08-runtime.md` 的設計把執行期允許規則放在 `--settings`（`config/runtime/settings.runtime.json`），而專案 `.claude/settings.json` 只有 deny，所以目前設計不受影響；若日後把執行期必要的 allow 放進專案設定，在新機器或未信任的部署目錄會失效。

## A11：`.mcp.json` 的 `${VAR:-default}` 展開

預期：`.mcp.json` 載入時展開 `${VAR:-default}`；VAR 未設定 → default，已設定 → 該值。

設定（暫存專案 `<TMP>/a11/proj`，`.claude/settings.json` 為 `{"enableAllProjectMcpServers": true}`）：

```json
{"mcpServers": {"envprobe": {
  "type": "stdio",
  "command": "<python.exe>",
  "args": ["<TMP>/a11/launcher.py", "${A11_VAR:-arg-default}", "<REPO>/experiments/m1/fake_mcp_server.py"],
  "env": {"A11_ENV": "${A11_VAR:-env-default}", "A11_LOG_PATH": "<TMP>/a11/spawn.jsonl"}
}}}
```

`<TMP>/a11/launcher.py`（暫存目錄內，不在 repo）把收到的 `argv[1]` 與環境變數 `A11_ENV` 寫入 `spawn.jsonl`，再執行 fake_mcp_server.py。

先試 `claude mcp list`（不呼叫模型）：

```
envprobe: <python.exe> <TMP>/a11/launcher.py ${A11_VAR} <REPO>/experiments/m1/fake_mcp_server.py - ⏸ Pending approval (run `claude` to approve)
```

未啟動伺服器（`spawn.jsonl` 不存在）：官方 `mcp.md` 說明在未信任的資料夾，`claude mcp list` 不採用專案自己 `.claude/settings.json` 的核准，伺服器停在 Pending；而 `claude -p` 會不經詢問直接連線。另外 `mcp list` 顯示的是未展開的設定文字（且顯示為 `${A11_VAR}`），不能用來判斷展開結果。因此改用兩次最小的 `-p`：

```
cd <TMP>/a11/proj
unset A11_VAR
claude -p "Reply with the single word OK." --model haiku --output-format json --max-turns 1 < /dev/null
A11_VAR=set-value-42 claude -p "Reply with the single word OK." --model haiku --output-format json --max-turns 1 < /dev/null
```

實測（兩次皆結束碼 0、`subtype=success`、`result=OK`）；`spawn.jsonl`：

```
{"argv1": "arg-default",  "env_A11_ENV": "env-default"}
{"argv1": "set-value-42", "env_A11_ENV": "set-value-42"}
```

結論：成立。`args` 與 `env` 中的 `${VAR:-default}` 都在載入時展開。官方 `mcp.md` 另註明：變數設為空字串視為「已設定」，會展開成空字串而不是 default（與 POSIX `:-` 不同，本次未實測）；沒有 default 且未設定的 `${VAR}` 會原樣保留並在 `claude mcp list` 顯示警告。
