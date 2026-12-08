# MRC 經 Cloudyfami 平台提供算力（ADR 0039、0040）

## 白話說明

Mac、Scout、HCA 等平台客戶端要用模型時，把問題用平台訊息傳給 `mrc`；MRC 依規則挑一個模型算，
再用回覆送回去。可挑的模型有兩種：

- **本機算力端**：在家裡跑的模型，例如 Scout 上 Ollama 介面的 `qwen3:4b`。它在平台上是另一個客戶端
  （例如 `scout-compute`），MRC 把題目轉過去，不收費。照護資料只能交給它。
- **雲端模型**：照 ADR 0037 的「廠商:模型」寫法（`anthropic:claude-haiku-5-5`、`openrouter:作者/模型`），
  經既有的收據與記帳送出。以**角色**為單位設定（#119），見下一節。

兩段都走平台，所以 Mac、Scout、MRC 在不同網路也能用。訊息格式由平台定義：
`cloudyfami-portal/docs/compute.md`（`cloudyfami.compute.request`／`.reply` v1）。

程式：`src/cloudyfan_jev/portal_compute.py`。

## 雲端模型的角色與路徑（#119，2026-12-03）

白話：雲端模型分五格，每一格放一個模型；MRC 依「路徑」決定先問哪一格。

| 角色 | `role` | 用途 |
|---|---|---|
| 開源先答 | `open_first` | 路徑一第一個作答。原本該放開源模型；暫時放別家模型（例如 Anthropic）時自動標「暫代」 |
| 顧問先答 | `advisor` | 路徑二先答：能答就自己答；判斷該交給別人時，才看各池的模型與牌價排出派哪一池（ADR 0034 作答／改派模式） |
| 低池／中池／高池 | `low`／`mid`／`high` | 作答的模型 |
| 分流顧問 | `triage` | 只在路徑設成「顧問先分流」時用：每題先判斷走路徑一或路徑二，不作答（ADR 0038；2026-11-26 實測用 Haiku 5.5 xhigh） |

| 路徑 | `route` | 怎麼選 |
|---|---|---|
| 路徑一：開源先答 | `open_first`（預設） | 依開源先答→低池→中池→高池，派第一個符合下表規則的模型 |
| 路徑二：顧問先答 | `advisor_first` | 先問顧問：它自己作答就直接用（一題只付一次）；它選擇改派時，派它建議的第一個符合規則的池；顧問回覆不能用（不是 JSON、建議不在池內、呼叫失敗）時依 ADR 0038 改派中池，中池關了再找高池、低池。顧問沒設定、沒有池可派，或「顧問＋最便宜的池」的最壞花費超過這題上限時，不呼叫顧問、改走路徑一 |
| 顧問先分流 | `advisor_triage`（明示選用，預設關） | 每題先問分流顧問走哪條路徑，再照上面兩列的規則作答，見下方「顧問先分流」 |

路徑二一題最多兩次付費呼叫（顧問一次，改派時再加作答一次），回覆的 `cost_usd` 是合計；2026-12-03 前顧問只分派、每題都付兩次，使用者指正後改成顧問先答。兩者的最壞花費合計不得超過
提問者的 `max_cost_usd`。回覆的 `reason` 開頭是派工紀錄，例如「路徑一：開源先答，開源先答（暫代：
anthropic:claude-haiku-5-5）作答」或「路徑二：顧問先答，顧問 anthropic:claude-haiku-5-5 建議派中池，中池
anthropic:claude-sonnet-5-5 作答」；`mrc` 的記錄檔也有同一行。

同一個模型可以擔任好幾個角色（例如 Haiku 同時是開源先答的暫代與低池）；收據的呼叫代號含角色，不會撞號。
本機算力端（Scout）不屬於任何角色，照下表規則在雲端之前或之後問。

## 每一題的派工覆寫（#130，ADR 0038）

提問者可以在算力請求帶選填的 `overrides`（平台 `cloudyfami.compute.request` 的欄位），只影響這一題，不改主控台的設定：

| 欄位 | 值 | 作用 |
|---|---|---|
| `route` | `path1`／`path2` | 這一題走路徑一（開源先答）或路徑二（顧問先答） |
| `setting` | `open_first`／`low`／`mid`／`high` | 只由這一格作答一次，不經顧問；顧問先答不能單獨指定 |
| `risk` | `normal`／`high` | 高風險：路徑二的顧問改派時，第一順位換成高池（ADR 0038）。顧問自己作答時不受影響 |
| `escalation` | `auto`／`off` | 平台算力本來就只作答一次，兩者效果相同；但 `setting` 配 `auto` 是衝突 |
| `max_usd` | 字串金額 | 這一題的上限改成 `max_cost_usd` 與它兩者取低 |

照護題（或 `prefer` 為 `local`）帶 `route`／`setting` 一律拒絕，覆寫不能讓它出家門。不合規在任何模型呼叫前就回覆，
錯誤碼放在回覆的 `code`（平台 #130 之後的欄位；舊版平台看 `reason` 結尾括號）：

| 錯誤碼 | 狀態 | 情況 |
|---|---|---|
| `overrides_not_object`／`overrides_empty` | `error` | 不是物件／是空的 |
| `unsupported_override_field` | `error` | 不認得的欄位 |
| `invalid_override_value` | `error` | 值不在允許範圍（含 `max_usd` 不是 0 以上金額、`setting` 不是可指定的角色） |
| `setting_not_in_pool` | `error` | 指定的角色沒有模型、已關閉，或雲端總開關關了 |
| `override_conflict` | `error` | `setting` 又要 `escalation: auto` |
| `care_stays_home` | `refused` | 照護題（或只用本機）要改路徑或指定雲端角色 |

派工紀錄（`reason`）會寫「指定模型：中池」或「（高風險，高池優先）」。

## 帶工具的對話請求（`cloudyfami.compute.chat`，#130、#122）

格式見平台 `docs/compute.md`。HCA 的 Hermes 這類 agent 送整段對話加工具清單，MRC 回模型的下一個回合；工具呼叫原樣交回，
由提問端執行，MRC 不記狀態。規則與單題相同：

- 照護題（或 `prefer` 為 `local`）只派本機算力端；沒有就回 `refused`、`code` 為 `no_home_worker`。
- 雲端只走路徑一（開源先答→低→中→高，或覆寫指定的那一格）；`route: path2` 回 `override_not_allowed`，因為顧問先答
  要把回答包在 JSON 裡，不支援工具。
- 費用上限、付費總額度、付費只送一次、品質檢查都照單題的規則；重送同一題讀回收據，不重付。
- 本機算力端要支援對話（平台 `serve(..., chat=...)`）；不支援的回 `chat_not_supported`，MRC 當成本機算力端不能用。

程式：`ComputeService.handle_chat`；轉換在 `chat_to_openai`／`openai_to_turn`。

### 對話裡的圖片（ADR 0050 附照片第二段，2026-12-08）

格式與錯誤代碼見平台 `docs/compute.md`；MRC 這邊的做法（程式 `chat_images.py`）：

- **檢查**：收到對話先檢查圖片（只在 `user` 訊息、JPEG／PNG／WebP 且檔頭對得上、base64 能解碼、最多 4 張、
  每張解碼後 ≤ 2 MiB）；不合格回 `image_unsupported`／`image_too_many`／`image_too_large`，不呼叫模型、記 0 元。
- **送出**：只走 Anthropic API，轉成 Messages API 的 `{"type": "image", "source": {"type": "base64", ...}}`。
  不走 Anthropic 的雲端模型（OpenRouter）不送圖片；本機算力端要在設定檔標 `"images": true` 才會收到帶圖的對話
  （代測算力端背後是 Anthropic，可以標；Scout 本機小模型的斷線備援只收文字，不標）。都沒有就回 `image_unsupported`。
- **估價**：依 Anthropic 官方 Vision 文件，Claude 4.7 以後的模型（Haiku 5.5、Sonnet 5.5、Fable 5.2）屬高解析度一級，
  長邊最多 2,576 像素、每張最多 4,784 個視覺 token，更大的圖會先縮小。所以送出前每張一律以 4,784 個輸入 token 計入上限
  （不必解碼量尺寸），base64 本身不計入；其他內容照舊以位元組計。費用上限與付費總額度照現有規則擋。
- **帳本與日誌**：帳本的意向檔存去圖後的訊息，每張圖只留媒體類型、位元組數與 SHA-256；帳本每列有 `images`（張數）；
  日誌只記張數與總位元組數。圖片內容不寫進任何日誌、帳本或稽核紀錄。費用不明的呼叫用去圖後的意向檔算上限，
  結果與送出前相同（圖片照樣每張 4,784 token）。

## 代測算力端（`proxy_compute.py`，ADR 0042、#130）

機房強主機到位前的替身：在平台上是另一個客戶端（預設 `proxy-compute`），登記進 MRC 設定的 `local`，所以照護題照正式路徑
派給它；它把題目交給 OpenRouter 的開源模型。強主機到位後只換它背後的模型。

- 它就是只有開源先答一格的 `ComputeService`（`ProxyService`），收到的題目一律改成自己的雲端題：MRC 轉來的是
  `prefer=local`、`max_cost_usd=0`，它改用自己的每題上限（`--per-request-max`，預設 US$0.05）。
- 自己的收據、帳本、付費總額度（`--spend-cap`）與品質檢查，在自己的 `--root`，不和 MRC 共用。
- 花費照實寫在回覆；MRC 那邊對提問者記 0，派工紀錄註明「本機算力端 proxy-compute 自己記帳的花費 US$…」。
- 研究模式專用（ADR 0042 決定四）：題目會送到 OpenRouter。啟動要加 `--confirm-paid`。

```bash
PYTHONPATH=<平台>/src .venv/bin/python -m cloudyfan_jev.proxy_compute --portal <平台網址> --token-file <憑證> \
  --config <設定檔，cloud 要有 open_first> --root <自己的資料夾> --spend-cap 10 --confirm-paid \
  --openrouter-env-file <金鑰檔> --openrouter-env-name OPENROUTER_API_KEY
```

MRC 設定檔的 `local` 加一筆 `{"address": "proxy:anthropic/claude-haiku-5-5", "worker": "proxy-compute", "timeout": 120, "care_only": true}`。`care_only` 讓它只接照護題與指定只用本機的題；沒有這個選項時，一般題在 `prefer=auto` 也會先問本機算力端，花的是代測算力端的額度。2026-12-03 使用者決定代測算力端背後先用 Anthropic Haiku 5.5（總額度 US$10、每題 US$0.05）。

## 作答須知與記錄（2026-12-04）

- 設定檔可選 `"answer_note": "<文字>"`：單題請求（`cloudyfami.compute.request`）送給模型前，加在系統提示最前面，例如告訴模型
  「你沒有上網能力，需要即時資料（天氣、新聞、時刻表）的題目明說查不到，建議改問會上網的一般助理」。對話請求不加，
  由提問端（agent）自己帶系統提示。轉給本機算力端的單題也帶著它。
- 記錄：MRC 內部的呼叫都寫成 OpenRouter 的網址，再由 `VendorTransport` 轉給實際廠商，所以 httpx 自己的記錄會多一行
  `openrouter.ai`（其實沒有連過去）。現在關掉 httpx 的記錄，改記「呼叫 <代號>：<廠商:模型>（<角色>）<狀態>，US$…」，
  照實際廠商。要確認有沒有真的連 OpenRouter，看收據（`--root/calls/*/intent.json` 的 `payload.model`）最準。

## 下架模型的記帳用牌價（2026-12-04）

設定檔可選 `"ledger_prices": {"<廠商:模型>": {"input_per_mtok": ..., "output_per_mtok": ...}}`：模型從角色與 `catalog` 拿掉後，
帳本裡它費用不明的舊收據仍要算最壞花費（#112），否則付費派工會全停。這裡的模型不能派工，也不需要金鑰。
2026-12-04 正式設定拿掉 OpenRouter 時，把 `openrouter:openai/gpt-oss-120b` 的牌價放在這裡。

## 同時處理多題（2026-12-04）

白話：以前 MRC 一題做完才收下一題，HCA 一題要問 MRC 4～7 次，題目常在 MRC 排隊（12-04 有一題排了約 4 分鐘）。
現在同時處理好幾題。

- **數量**：主控台設定 `max_concurrent`（1～8，預設 3），存在 `settings.json`。機器負載（1 分鐘平均 ÷ CPU 數）超過
  設定檔的 `max_load_per_cpu`（預設 16，4 核心＝負載 64）時，一次只做一題，只當失控時的最後防線（12-03 負載 310 事故）。
  12-06 從 4 調高：MRC 同時處理的題目多半在等網路回覆、自己幾乎不吃 CPU，負載高通常是同一台機器上的開發測試，
  這時降成一次一題不會讓機器變輕，只會讓家人的題目排隊。
- **收訊**：只有主迴圈向平台收訊；題目交給執行緒池，處理完才回條。處理中的題目被平台重交時不重做；超過可同時處理數量的
  題目排進 MRC 自己的佇列（還沒回條），前一題做完立刻接著做（12-04 實測：先不收會等平台 60 秒重交）。問本機算力端的執行緒在等的回覆，由主迴圈轉交（`_SharedClient`）。
- **額度**：送出付費呼叫前，在同一把鎖裡「檢查並預扣」這一筆的最壞花費（已花費＋其他同時進行中的預扣＋這一筆不得超過總額度），
  送完放開，所以同時進行的題目不會一起超過總額度。
- **收據**：`Client(concurrent=True)`（只有平台算力服務打開）：檔案鎖只在寫意向與寫結果時握，送出期間放開；
  「有未完成的呼叫就擋新付費」跳過本程序正在進行的呼叫。上一個程序當掉留下的未完成呼叫照樣擋。研究引擎照舊一次一筆。
- **品質檢查**：每題照樣記錄（紀錄加鎖）；探測改在執行緒池裡跑，一次一輪，不擋住收訊。

## 派工規則

| 情況 | MRC 怎麼做 |
|---|---|
| `data_class` 為 `care` | 只派本機算力端（ADR 0003）。沒有本機算力端、或它逾時／出錯，回 `refused` 並說明，**絕不改送雲端** |
| `prefer` 為 `local` | 同上，只用本機 |
| `prefer` 為 `auto` | 先問本機算力端；沒回應再照路徑問雲端 |
| `prefer` 為 `cloud` | 先試雲端；都不行再問本機 |
| `max_cost_usd` 為 0（預設） | 只用不花錢的模型（本機，或牌價為 0 的雲端模型） |
| 付費模型 | 這一題的最壞花費（牌價 × token 上限，`pilot_bounds` 的算法）不得超過提問者的 `max_cost_usd` |
| MRC 付費總額度 `--spend-cap` | 帳本已花費＋這一題最壞花費不得超過；預設 0＝完全不用付費模型。費用不明的呼叫（例如連線在回應途中斷掉，#112）以它的最壞花費（牌價 × 送出的訊息與輸出上限）計入已花費，照常派工；算不出上限的（模型已不在清單、收據不完整）才停止付費派工、等人核帳。設定回覆的 `unknown_worst_usd` 是不明部分以上限計的金額 |
| 付費呼叫失敗 | 不自動換另一個付費模型重試，直接回 `error`，附上實際花費 |

沒有驗證器可判斷開放題的答案對錯，所以兩條路徑都只作答一次、不做逐層升級。

### 顧問先分流（ADR 0038，2026-12-09 接上，預設關）

白話：以前整台 MRC 只能固定走一條路徑。打開「顧問先分流」後，每一題先花一次很便宜的呼叫，請分流顧問看題目
判斷：答案能用明確規則檢查的題走路徑一（開源先答，比較省），要推理、建議或判斷的開放題走路徑二（顧問先答）。

- **怎麼打開**：設定檔或主控台把 `route` 設成 `advisor_triage`，並在 `cloud` 指定 `role: triage` 的模型（建議
  `anthropic:claude-haiku-5-5`、`effort: xhigh`）。沒改設定時行為和以前完全一樣。
- **分流顧問看到什麼**：只有題目本身（`prompt`），系統提示用核心程式的 `ROUTE_SYSTEM_V3`（2026-11-26 v3 提示，
  72 題幾乎全對的那一版），輸出上限 2048 token。
- **格式錯就重問一次**：回覆不是 `{"route": "path1"|"path2", "reason": ...}` 時用同一提示再問一次；仍不能用、
  分流顧問沒設定或已關閉、呼叫結果不明、額度不夠，一律走路徑二（ADR 0038 第 3 點）。
- **錢**：分流一次加重問一次的最壞花費（兩倍）要先放得進這題的 `max_cost_usd`，放不下就不分流、直接走路徑二；
  分流實際花的錢從這題上限扣掉、加進回覆的 `cost_usd`。分流已經花了錢但後面沒有模型能答時，照實回 `error`
  並附上分流的花費。
- **派工紀錄**：回覆的 `reason` 開頭寫判斷結果與分流顧問的理由（最多 200 字），例如「顧問先分流：路徑一：
  開源先答（states expected outputs）；路徑一：開源先答，…作答」；重問過的寫「顧問先分流（重問一次後）」，
  走備案的寫「…依規則走路徑二」。`mrc` 記錄檔每題記一行判斷。
- **提問者覆寫優先**：這題帶 `overrides.route` 或 `overrides.setting` 時不經分流顧問（`reason` 寫「提問者指定…，
  不經分流顧問」）；`overrides.risk: high` 照舊在路徑二改派時把高池排第一。
- **不分流的請求**：照護題與只用本機的題目（不上雲端）、對話請求（`cloudyfami.compute.chat`，只走路徑一）。
- **已測**：`tests/test_portal_triage.py`（假的 Anthropic，不花錢）：預設不分流、路徑一與路徑二各一、
  格式錯重問、兩次都錯走路徑二、覆寫跳過分流（兩條路徑）、沒有分流顧問、上限放不下分流、對話請求不分流、
  主控台切換後重啟仍在。**沒有用真模型跑過**；分流顧問在真實家人題目上的準確度與延遲還不知道。

回覆的 `model` 是實際作答的「廠商:模型」；`cost_usd` 是實際花費（本機一律 0；雲端費用未知時先以上限計並在
`reason` 註明）。平台重交同一題時，雲端呼叫用同一個呼叫代號，直接讀回收據，不會再付一次。

## 主控台的 MRC 設定（2026-12-01）

白話：付費額度、雲端開關、等 Scout 幾秒、個別模型開關，都可以從主控台改，不用改指令或找人重開。
改了立即生效，存在 `--root` 資料夾的 `settings.json`，重開後沿用（啟動參數 `--spend-cap` 只在第一次、
還沒有這個檔案時當初始值）。金鑰與模型清單（設定檔）不經主控台：主控台只能從設定檔已有的模型
（各角色的模型加上 `catalog`）挑一個換上某個角色。

訊息（kind `text`，UTF-8 JSON，送給 `mrc`；回覆用 `client.reply`，代號是
`Envelope.reply_to(請求代號, 'mrc', 提問者)`，主控台可用 `only=` 只領這則）：

```json
{"type": "cloudyfami.mrc.settings.request", "v": 1, "action": "get"}
{"type": "cloudyfami.mrc.settings.request", "v": 1, "action": "set",
 "changes": {"spend_cap_usd": 50, "cloud_enabled": true, "local_timeout_s": 60, "route": "advisor_first",
             "roles": {"open_first": {"address": "openrouter:openai/gpt-oss-120b"}, "high": {"enabled": false}}}}
```

`changes` 只放要改的欄位：`spend_cap_usd`（0 以上）、`cloud_enabled`（true／false）、`local_timeout_s`（5～900 秒）、
`route`（`open_first`／`advisor_first`／`advisor_triage`）、`roles`（`{角色: {"address": 位址, "enabled": true/false}}`，位址要在
`catalog` 清單裡；還沒指定模型的角色不能開啟）。舊版主控台的 `models`（`{模型位址: 開關}`）仍可用：本機模型照
位址開關，雲端模型開關它擔任的所有角色。任何一項不合規則就整筆不改、回 `error`。

回覆：

```json
{"type": "cloudyfami.mrc.settings", "v": 1, "request": "<請求代號>", "status": "ok", "reason": "",
 "can_edit": true,
 "settings": {"spend_cap_usd": 50.0, "cloud_enabled": true, "local_timeout_s": 60,
              "route": "open_first", "route_label": "路徑一：開源先答",
              "routes": [{"route": "open_first", "label": "路徑一：開源先答"},
                         {"route": "advisor_first", "label": "路徑二：顧問先答"}],
              "roles": [{"role": "open_first", "label": "開源先答", "address": "anthropic:claude-haiku-5-5",
                         "enabled": true, "stand_in": true, "effort": "low",
                         "input_per_mtok": "0.10", "output_per_mtok": "0.50"},
                        {"role": "high", "label": "高池", "address": null, "enabled": false, "stand_in": false}],
              "catalog": ["anthropic:claude-haiku-5-5", "openrouter:openai/gpt-oss-120b"],
              "models": [{"address": "scout:qwen2.5:3b", "kind": "local", "enabled": true},
                         {"address": "anthropic:claude-haiku-5-5", "kind": "cloud", "tier": "open_first",
                          "role": "open_first", "enabled": true, "stand_in": true,
                          "input_per_mtok": "0.10", "output_per_mtok": "0.50"}]},
 "spent_usd": "0.0000775", "unknown_calls": 0, "updated_at": "2026-12-01T05:30:00+00:00", "updated_by": "家人"}
```

`roles` 固定列出五個角色（依開源先答、顧問先答、低、中、高的順序），沒指定模型的 `address` 是 null。
`models` 是給舊版主控台的清單，新畫面請用 `roles`。

誰都可以讀；只有管理者名單（預設 `營運`、`家人`，啟動參數 `--admin` 可改）能改，其他人回 `refused`。

## 平台的端對端加密（#97）

平台主線加上端對端加密後，客戶端要用自己的金鑰封裝送出、拆封收到的訊息。`mrc` 兩種平台都能用：
平台程式有加密（`cloudyfami_portal.cli.connect` 存在）就用帶金鑰的客戶端，金鑰放在 `--root/portal-state/keys`，
第一次啟動時產生並把公鑰登記到平台；平台是加密之前的版本（例如正式平台目前固定的 `app/9bb5194`）就用一般客戶端。
本機算力端還沒登記金鑰或換了金鑰時，題目送不出去，`mrc` 會回白話原因（照護題回 `refused`），不會卡住重試。
MRC 的開發環境因此多裝 `cryptography`（平台加密用；只在 dev 相依）。

## 開機自動啟動（launchd）

`~/Library/LaunchAgents/com.cloudyfan.mrc-portal.plist`：開機或登入後自動啟動、當掉 30 秒後重開；
記錄在 `~/.local/state/mrc-portal/`。資料在 `~/.local/share/cloudyfami-portal/mrc/`
（`config.json` 模型清單、`root/` 收據、帳本與 `settings.json`）。

```bash
launchctl kickstart -k gui/$(id -u)/com.cloudyfan.mrc-portal
```

```bash
launchctl bootout gui/$(id -u)/com.cloudyfan.mrc-portal
```

平台程式的路徑由平台那條線管理（目前固定在 `~/.local/share/cloudyfami-portal/app/9bb5194`），
正式平台換版時一起改 `PYTHONPATH`。第一行是重開、第二行是停用（要恢復就 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.cloudyfan.mrc-portal.plist`）。
第一次啟動約要 1 分鐘。程式取自主工作目錄 `/Volumes/MacData/CloudyFan/cloudyfan-mrc`（`main`），MRC 更新後在那裡快轉再重開即可。
平台（8790）與 Cloudflare 通道本身不是 launchd，Mac 重開後要它們先起來，`mrc` 才連得上（`mrc` 會自己重試）。

## 本機算力端廠商（`PortalWorkerVendor`）

同一個本機算力端也可以掛在 `VendorTransport` 上，讓 MRC 既有的路由用 `scout:<模型>` 定址派工：

```python
from cloudyfan_jev.portal_compute import PortalWorkerVendor
scout = PortalWorkerVendor(portal_client, {'qwen3:4b': 'scout-compute'})
http = httpx.Client(transport=VendorTransport(openrouter_transport, {'scout': scout}))
```

只接受「系統提示＋一則使用者訊息」，不支援工具；費用記 0（`cost_basis: home_compute_no_charge`）；
逾時回 504。這條路經過 `Client`，題目會寫進收據，所以**照護資料不要走這條路**，一律走上面的平台客戶端 `mrc`
（它把照護題直接轉給本機算力端，不在 MRC 留收據）。

## 啟動 `mrc` 客戶端

`cloudyfami_portal` 不是 MRC 的套件相依，要把平台的 `src` 放進 `PYTHONPATH`：

```bash
PYTHONPATH=/Volumes/MacData/CloudyFan/cloudyfami-portal/src .venv/bin/python -m cloudyfan_jev.portal_compute \
  --portal <平台網址> --token-file <mrc 的憑證檔> --config examples/portal-compute.json --root runtime/portal-compute
```

- 平台要憑證（#96）：營運者先用平台的 `admin add` 登記 `mrc`（以及 `scout-compute` 等算力端）並發憑證；
  憑證用 `--token-file` 或環境變數 `CLOUDYFAMI_PORTAL_TOKEN` 給，不接受寫在指令列上（會出現在 `ps`）。
- 平台有通訊許可（#98）之後，不同戶的客戶端要雙方同意才能互傳。`mrc` 要登記成平台服務（`admin add mrc --service`，
  已登記的用 `admin set mrc --service`），誰都能問它、它也能轉給任何一戶的本機算力端；沒標成服務時，
  提問者和算力端都會被平台擋下。`scout-compute` 算住戶自己那一戶（`--customer <戶名>`），不標成服務。

- 預設 `--spend-cap 0`：設定檔裡的付費模型永遠不會被選上，不花錢；但設定檔有 Anthropic／OpenRouter 模型時，
  啟動仍要給金鑰（`--anthropic-key-file`、`--anthropic-env-file`＋`--anthropic-env-name`，OpenRouter 同理）。
  只想用本機算力端時，用只有 `local` 的設定檔，就不需要任何金鑰。
- 要用付費模型：`--spend-cap <美元> --confirm-paid`，必須有使用者當次同意與金額上限。
- `--root` 放收據、帳本與已回條的訊息代號，不要進版本控制。

設定檔格式見 `examples/portal-compute.json`：`local` 列本機模型位址與平台上的算力端名稱、逾時秒數；
`cloud` 每一筆是一個角色的模型：位址、`role`（`open_first`／`advisor`／`low`／`mid`／`high`／`triage`，一個角色只能一筆）、
每百萬 token 牌價，可加 `effort`、OpenRouter 的 `provider`（固定供應商）與 `accepted_models`（OpenRouter 回報
不含前綴的名稱，要列進來）；`catalog` 格式相同但不寫角色，是備著讓主控台換上去的模型；`route` 是預設路徑
（主控台改過就以 `settings.json` 為準）。舊設定檔用 `tier` 也可以，`open_source` 當成開源先答。

## 模型品質檢查（#111，2026-12-02）

白話：MRC 隨時檢查自己用的每個模型（本機算力端、Anthropic、OpenRouter）能不能維持正常品質。連續出問題就先不派題給它，
題目交給下一個還健康的模型；它恢復後自動解除。這一層只做「封鎖」，**上面的派工規則與先後順序完全沒變**：被封鎖的模型
只是從候選名單裡拿掉。

| 項目 | 做法 |
|---|---|
| 一筆結果算成功 | 狀態 ok、有答案文字、回報的模型與派工的一致、在時限內（雲端預設 30 秒；本機用它自己的等候秒數）。超時但有答案也算失敗 |
| 結果從哪來 | 被動：每次真實派工；主動：MRC 自己出的探測題（固定 3 題、可程式判斷、輪流用；答案先去掉 `<think>` 推理區塊、全形轉半形再比對） |
| 正常 → 封鎖 | 最近 4 筆結果有 2 筆失敗 |
| 封鎖 → 正常 | 封鎖期間連續 2 次探測答對（答錯就從頭算） |
| 探測頻率 | 健康模型超過 60 分鐘沒有任何結果才探一次；被封鎖的每 10 分鐘探一次 |
| 探測的花費 | 走既有的付費總額度（`spend_cap_usd`）與收據帳本，呼叫代號 `probe-<時間>-<摘要>`；另有每日探測上限（預設 US$0.20，以最壞花費累計，隔天歸零），超過就不探測付費模型。探測題輸出上限預設 512 token，推理模型才答得完 |
| 不算品質結果 | 付費呼叫結果不明（帳務問題，已有別的防線）、呼叫根本沒送出（`not_dispatched`）；管理者在主控台關掉的模型也不探測 |
| 被擋時 | `refused` 理由寫「<模型> 品質檢查未過，暫停派工：<最後失敗原因>」；與管理者的模型開關是兩回事 |
| 看得到 | 設定回覆每個模型（`models`）與每個角色（`roles`）多一個 `quality`：`state`（`ok`／`blocked`）、`reason`、`since`；同一個模型擔任好幾個角色時共用同一份紀錄 |
| 存檔 | `--root` 下的 `quality.json`，重開沿用；設定檔已移除的模型略過 |

探測在 `serve` 的同一個執行緒做：每 30 秒收訊一輪，輪與輪之間跑到期的探測，沒有背景執行緒。所以探測進行時
（本機算力端可能要等到逾時秒數）不會同時收新題。

設定檔可選 `"quality"` 覆寫門檻，沒給就用預設：

```json
"quality": {"window": 4, "max_failures": 2, "recover_probes": 2, "idle_probe_minutes": 60,
            "blocked_probe_minutes": 10, "cloud_timeout_s": 30, "daily_probe_cap_usd": "0.20",
            "probe_max_output_tokens": 512}
```

與 `scores/health.py` 的 `HealthStore` 無關：那個是研究用、只看 OpenRouter 供應商外部觀測、不做付費探測、要人明確核可才恢復。

## 已測（`tests/test_portal_compute.py`，53 項，全部離線）

平台用 `Relay`＋`HttpLink` 在本機起（只放行 127.0.0.1 連線，每個客戶端先在身分登記拿憑證），本機算力端是假的 worker，雲端廠商是
`MockTransport`。測到：照護資料即使提問者偏好雲端也只到本機；沒有本機算力端時拒絕；本機算力端逾時時拒絕且雲端
一次都沒被呼叫；`prefer=local` 只用本機；`auto` 先本機；上限 0 時本機逾時只退到免費模型；上限 0 且沒有免費模型
時不呼叫付費模型；最壞花費超過提問者上限的模型被跳過；MRC 付費總額度為 0 或已用完時擋下；付費呼叫失敗不換模型
重試；同一題處理兩次只付一次；本機算力端廠商經 `VendorTransport` 回答、形狀不符回 400、逾時回 504 且不收費。
設定：經平台讀寫、非管理者被拒、不合規則整筆不改、關雲端後偏好雲端的題也不出去、關單一模型改派下一個、
等候秒數照設定、存檔重開沿用。本機算力端沒登記金鑰時照護題回 `refused`、不重試。
角色（#119）：五個角色都列出、暫代有標示；路徑一由開源先答（暫代）作答並寫進派工紀錄，開源先答關掉改由低池；
路徑二照顧問建議派池、費用是顧問加作答，顧問回覆不能用改派中池，顧問＋池超過上限改走路徑一；同一個模型擔任
兩個角色時收據分開；主控台換路徑與角色模型、重開沿用；不合規則整筆不改；舊存檔的模型開關換成角色；新舊設定檔
都讀得懂。

測試從 `CLOUDYFAMI_PORTAL_SRC`，或往上層資料夾找 `cloudyfami-portal/src` 取得平台程式；找不到就整個略過
（例如 CI 沒有簽出平台時）。

## 未做／未知

- **沒有接過真的平台、真的 Scout 或真的付費模型**；全部是本機假平台與假廠商。
- 依題目分流（ADR 0038 顧問先分流）已在 2026-12-09 接上，但預設關、正式環境還沒換版，也沒有用真模型跑過。
- 費用不明的呼叫（#112）以上限計入已花費、照常付費派工；實際費用仍待事後核帳。
- MRC 一次處理一題；本機模型慢的時候，後面的題目要排隊。
- 平台的算力請求沒有「指定模型」欄位，所以一個算力端只服務一個模型；要用 Scout 上好幾個模型，就要起好幾個
  算力端（名稱不同），各自寫進 `local`。
