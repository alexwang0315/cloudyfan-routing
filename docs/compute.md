# 經平台要算力：算力請求與回覆

客戶端把問題傳給一個「算力端」，算力端算完用回覆送回來。Mac、Scout、AI 代理都用同一套格式。

## 角色

| 名稱（平台上的客戶端名稱） | 做什麼 |
|---|---|
| `mrc` | MRC。客戶端預設問它；它依規則挑模型：雲端廠商，或再把題目轉給某個本機算力端 |
| `<基地>-compute`，例如 `scout-compute` | 跑在基地上的本機模型（Ollama 介面）。只做 MRC 或客戶端交給它的題目，不收費 |

客戶端也可以直接問 `scout-compute`，不經 MRC；這時不會有挑模型與記帳。

```
客戶端 ──算力請求──► mrc ──（需要本機模型時）算力請求──► scout-compute
       ◄──算力回覆──      ◄──────────────算力回覆───────────
```

兩段都走平台，所以 Mac、Scout、MRC 在哪個網路都可以，只要連得到平台。

## 訊息格式

都是一般的文字訊息（kind `text`），內容是 UTF-8 JSON。

**算力請求**

```json
{"type": "cloudyfami.compute.request", "v": 1,
 "prompt": "今天適合出門散步嗎？",
 "system": "",
 "data_class": "general",
 "prefer": "auto",
 "max_cost_usd": 0.0,
 "max_output_tokens": 1024}
```

| 欄位 | 意思 | 預設 |
|---|---|---|
| `prompt` | 問題，不能空白 | 必填 |
| `system` | 給模型的系統提示 | 空 |
| `data_class` | `general` 一般內容；`care` 照護資料，**只交給 MRC 登記的本機算力端**（Cloudyfami 機房的強主機；研究模式下是代測算力端；ADR 0042） | `general` |
| `prefer` | `auto` 由 MRC 決定；`local` 只用本機模型；`cloud` 偏好雲端 | `auto` |
| `max_cost_usd` | 這一題最多願意花多少美元。**0 表示只能用不花錢的模型**；要用付費模型必須給正數 | `0` |
| `max_output_tokens` | 回答長度上限，1～32768 | `1024` |
| `overrides` | 選填（#130）：提問者對這一題的派工覆寫，照 ADR 0038 的形狀：`risk`（`normal`／`high`）、`route`（`path1`／`path2`）、`setting`（指定由哪一格作答）、`escalation`（`auto`／`off`）、`max_usd`（字串金額）。平台只檢查它是非空的物件，內容由 MRC 逐項檢查，不合規回 `error` 並附 `code`。沒帶時請求本文不含這個欄位，與 #130 之前完全一樣 | 不帶 |

**算力回覆**

```json
{"type": "cloudyfami.compute.reply", "v": 1,
 "request": "<請求的訊息代號>",
 "status": "ok",
 "text": "回答內容",
 "model": "scout:qwen3:4b",
 "cost_usd": 0.0,
 "reason": ""}
```

| 欄位 | 意思 |
|---|---|
| `status` | `ok` 有答案；`refused` 依規則不能答（例如照護資料卻只有雲端模型可用、費用上限不夠）；`error` 出錯 |
| `code` | 選填（#130）：`refused`／`error` 的機器可讀原因，例如 `unsupported_override_field`、`invalid_override_value`、`setting_not_in_pool`、`override_conflict`、`care_stays_home`；沒有時為空字串。舊版回覆沒有這個欄位，讀成空字串 |
| `model` | 實際回答的模型，用 MRC 的「廠商:模型」寫法（ADR 0037） |
| `cost_usd` | 這一題實際花費 |
| `reason` | `refused` 或 `error` 時的原因，用白話寫 |

## 規則

- **回覆一定用「回覆」送。** 回覆的訊息代號由請求代號、算力端名稱、提問者名稱算出來（`Envelope.reply_to`）。算力端重跑同一題，平台也只留第一份回覆。
- **提問者只領自己那則回覆。** 收件匣介面多了 `only=<代號>`，只交出指定的訊息，其他訊息照樣留著排隊。
- **算力端處理失敗時不回條。** 平台會在逾時後再交一次，回覆代號不變。
- **看不懂的請求回 `error`，不是算力請求的訊息直接回條略過。**
- **付費一律要有上限。** `max_cost_usd` 預設 0；MRC 不得超過提問者給的上限。

## 用法

Python：

```python
from cloudyfami_portal.compute import ComputeRequest, ComputeReply, ask, serve

reply = ask(client, 'mrc', ComputeRequest('今天適合出門散步嗎？'), timeout=120)

def handle(request, envelope):
    return ComputeReply(envelope.id, 'ok', text='…', model='scout:qwen3:4b')

serve(client, handle)      # 算力端：一直收題、一直回覆
```

命令列：

```bash
python3 -m cloudyfami_portal ask "今天適合出門散步嗎？" --to scout-compute --wait 120
# 帶派工覆寫（#130）：這一題走路徑二、當高風險
python3 -m cloudyfami_portal ask "長輩夜裡跌倒要注意什麼？" --max-cost 0.05 --override route=path2 --override risk=high
```

本機模型算力端範例：`examples/ollama_worker.py`，把題目轉給 Ollama 介面（Scout 的 AI HAT 服務在 `127.0.0.1:8000`，CPU 服務在 `127.0.0.1:11434`）。

請求與回答都和一般訊息一樣端對端加密（#97）：`ask`、`serve` 用的客戶端在送出前加密、收到後解密，所以 MRC 與算力端看得到題目，平台與沿途的基地看不到。`ollama_worker.py` 與命令列 `ask` 第一次執行時會產生自己的金鑰（放在 `CLOUDYFAMI_PORTAL_STATE_DIR`），並把公鑰登記到平台。

提問端與算力端都要有自己的憑證（#96）：營運者先登記算力端：`mrc` 是 Cloudyfami 營運的平台服務，用 `admin add mrc --role client --service --db ...`，任何一戶都能問它、它也能回任何人；`scout-compute` 這類跑在住戶自己設備上的算力端，登記成那一戶的客戶端（`--customer <戶>`），同戶成員可以直接問它，`mrc` 也能把題目轉給它，別戶則不行（#98，見 README 的「通訊許可」）。命令列 `ask` 與 `ollama_worker.py` 都從 `CLOUDYFAMI_PORTAL_TOKEN` 或 `--token-file` 讀憑證，見[使用說明](usage.md)的「身分與憑證」。

## 帶工具、多輪的對話（`cloudyfami.compute.chat`，#130／#122）

白話：HCA 的 Hermes 這類 agent 要一整段對話加上工具清單，換模型的下一步回答（可能是要它去跑某個工具）。
跟上面的單題請求並列，單題請求照用。

```json
{"type": "cloudyfami.compute.chat", "v": 1,
 "messages": [{"role": "system", "content": "…"}, {"role": "user", "content": "玄關有人嗎？"}],
 "tools": [{"name": "sensing_presence", "description": "…", "parameters": {"type": "object", "properties": {}}}],
 "data_class": "care", "prefer": "local", "max_cost_usd": 0.0, "max_output_tokens": 1024}
```

```json
{"type": "cloudyfami.compute.chat.reply", "v": 1, "request": "<請求的訊息代號>", "status": "ok",
 "message": {"role": "assistant", "content": "",
             "tool_calls": [{"id": "c2", "name": "sensing_presence", "arguments": {"place": "玄關鞋櫃"}}]},
 "model": "<廠商:模型>", "cost_usd": 0.0, "reason": "", "code": ""}
```

- `messages` 的角色是 `system`／`user`／`assistant`／`tool`。`assistant` 可帶 `tool_calls`（`id`、`name`、`arguments` 物件）；
  `tool` 要帶它回答的 `tool_call_id`。`tools` 每個要有不重複的 `name`，可有 `description` 與 `parameters`（JSON schema）。
- 每次都帶完整對話，算力端不記狀態；工具只由提問端執行，回覆的 `tool_calls` 原樣交回。
- `data_class`、`prefer`、`max_cost_usd`、`max_output_tokens`、`overrides` 的意思與單題請求相同。
- 回覆代號照舊由請求代號算出，重送只留一份。不支援對話的算力端回 `error`、`code` 為 `chat_not_supported`。
- 程式：`ChatRequest`、`ChatReply`、`ask_chat`；`serve(..., chat=處理函式)` 讓算力端同時收兩種請求。

### 對話裡的圖片（ADR 0050 附照片第二段，2026-12-08）

白話：家人主動附給 HCA 的照片，在那一戶的開關打開時，可以放進對話交給模型看（例如一桌菜、沒有字的照片）。

- `content` 可以是字串（照舊），或一串內容：`{"type": "text", "text": "…"}` 與
  `{"type": "image", "media_type": "image/jpeg|image/png|image/webp", "data": "<base64>"}`。
- 平台只檢查形狀（區塊種類與欄位）。下面這些規則由算力端（MRC）檢查，不合格回 `status` 為 `error`、`cost_usd` 為 0，
  不呼叫模型：圖片只能在 `user` 訊息、格式只收上面三種且內容要對得上、base64 要能解碼（`image_unsupported`）；
  一次最多 4 張（`image_too_many`）；每張解碼後不超過 2 MiB（`image_too_large`）。
  沒有收得下圖片的模型時（例如只收文字的本機算力端）也回 `image_unsupported`，不會丟掉圖片照樣回答。
- 整則訊息照舊受平台單則訊息上限管（客戶端預設 1 MiB，管理員可改）。base64 與加密封裝會讓大小變成約 1.33 倍，
  所以預設上限下，一則對話裡所有圖片原始大小合計要在約 750 KB 以內；提問端應先把照片縮小（長邊 1,568 像素、JPEG）。
