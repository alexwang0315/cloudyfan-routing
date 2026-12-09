# Cloudyfami 平台客戶端 API

給要自己寫「專屬客戶端」的人看：一個家庭，或他們委託的開發者，想用自己的網頁、捷徑或程式跟這一戶的 HCA 對話。看完這份，不讀平台原始碼也能做出一個會發問、收得到回覆的客戶端。

**狀態：第 1 版草稿（2026-12-06）。** 依 [ADR 0047](../../docs/adr/0047-hca-client-customization.md) 決定四「平台把客戶端介面正式開放」的第一步，把**現在已經有**的介面寫成文件。內容逐項對過平台程式（`cloudyfami-portal` main `7c3e41e`；客戶端相關的檔案自 `3e3affc` 起沒變）與 HCA 程式（`hca-agent` `f78abcd`）。第 6 節兩個範例 2026-12-07 在本機測試平台上照原樣跑過。ADR 0047 核定、但還沒做出來的部分集中在第 8 節，標明還不能用。程式和文件對不上、或介面本身有疑問的地方列在第 9 節「待釐清」。

營運者的操作說明另有：[使用說明](usage.md)、[算力請求](compute.md)、[基地](base.md)、[家中權限閘](home_gate.md)、[MCP](mcp.md)、[對外通道](cloud-tunnel.md)。這份只寫客戶端要用的部分，需要時引用它們。

## 白話說明

- **平台是郵差。** 每個參與者（家人的手機、HCA、你的程式）都是平台上的一個「客戶端」，各自用自己的登入碼連到平台，把訊息交給平台轉送。平台只看得到誰寄給誰、什麼時候、多大；內容在你的裝置上就加密了，只有收件人打得開。
- **你的程式要做三件事：** 拿到身分（名稱與登入碼）、在裝置上產生金鑰並登記公鑰、照格式收發加密訊息。
- **跟 HCA 對話**就是寄一則文字訊息給這一戶的 HCA（名稱是 `hca-<戶名>`），內容是一小段 JSON；HCA 用一則或幾則加密的文字訊息回你。
- **最省事的做法**是直接用平台現成的客戶端程式：瀏覽器用 `client.js`，Python 用 `cloudyfami_portal` 套件裡的 `PortalClient`。第 6 節各有一個完整範例。

## 目錄

1. 概念
2. 取得身分
3. HTTP 端點
4. 訊息封裝
5. 跟 HCA 對話的訊息格式
6. 最小可用範例
7. 版本與相容
8. ADR 0047 核定但還沒實作的部分
9. 待釐清

---

## 1. 概念

| 名詞 | 意思 | 在程式裡 |
|---|---|---|
| 客戶端 | 平台上的一個參與者：家人、HCA、你的程式、平台服務。用名稱識別 | `Principal`，角色 `client` |
| 名稱 | 客戶端在平台上的名字，1～32 位元組的 UTF-8，不能有控制字元與 `/`。寄件人、收件人都用它 | `envelope.check_name` |
| 戶 | 一個住家。同一戶的客戶端隨時能互傳 | `customer`（`/v1/contacts` 回的 `household`） |
| 家族 | 好幾戶組成的一家人（ADR 0045）。由營運端建立與分配 | `family` |
| 裝置 | 同一個名稱可以在幾台裝置上登入（最多 5 台）。每台有自己的登入碼，但共用同一組金鑰 | `devices.py`，`MAX_DEVICES = 5` |
| 登入碼（憑證） | `cfp_` 開頭的字串，每個請求都要帶。平台只存它的雜湊值 | `Authorization: Bearer cfp_…` |
| 加密金鑰 | 每個名稱一把 X25519 金鑰。私鑰只在裝置上，公鑰登記在平台 | `keys.py`、`sealing.py` |
| 簽章金鑰 | 每個名稱一把 Ed25519 金鑰，用來替自己或家人的新金鑰背書（ADR 0045） | `keys.py`、`endorsement.py` |
| 確認碼（指紋） | 公鑰 sha256 的前 16 位元組，以十六進位四個一組顯示，給人當面或電話核對 | `sealing.display_fingerprint` |
| 這一戶的 HCA | 名稱是 `hca-<戶名>`（家中紀錄），家人一律問它。另有 `hca-<戶名>-assistant`（一般助理），由 HCA 自己決定要不要交給它 | `hca-agent` |
| 平台服務 | Cloudyfami 自己營運的服務，例如 MRC（名稱 `mrc`）。家人不直接問 MRC，HCA 才用它當算力 | `--service` |

**平台只轉密文。** 平台與沿途的基地看得到：誰寄給誰、時間、訊息種類、密文大小與雜湊值、投遞狀態。看不到：內容、資料類別與來源標示、檔名。詳見平台 [README](../README.md) 的「端對端加密」。

**研究環境目前全開。** 依 ADR 0043，平台現在是「第一階段全開」：已登記的客戶端之間不檢查跨戶同意、HCA 的訊息不強制附標示。登入碼、端對端加密、擋未登記的客戶端照舊。`GET /v1/keys/{名稱}` 與 `GET /v1/contacts/{名稱}` 的回覆會多一個 `"phase_one_open": true` 讓你知道。

## 2. 取得身分

### 2.1 登記名稱（目前由營運者做）

客戶端不能自己註冊。現在由營運者在營運主控台或用 `admin add` 登記，並發出第一個登入碼或邀請碼（見 [使用說明](usage.md) 的「身分與憑證」「營運主控台」）。ADR 0047 規劃的「家庭自助登記專屬客戶端」還沒做（第 8 節）。

你的程式要用哪個名稱，有兩條路，差別很大：

| 做法 | 怎麼做 | HCA 怎麼看你 | 現況 |
|---|---|---|---|
| **成員名下的另一台裝置** | 用成員本人的名稱，以邀請碼或配對登入一台新裝置 | 就是那位成員：有家族記憶、稱呼、「還在查」提示、代問 | 能用。和成員的手機共用同一組金鑰，金鑰要用配對交接（2.4） |
| **另一個獨立的名稱** | 營運者另外登記一個客戶端（例如 `爸爸-捷徑`），放在同一戶 | HCA 照樣回答，但不把它當成家族成員：不記進家族記憶、不加稱呼、不送「還在查」、不能代問 | 能用，但功能比官方客戶端少。ADR 0047 要的是這一種，見第 9 節第 1 項 |

### 2.2 怎麼帶登入碼

除了下面幾個不需要登入的路徑，每個請求都要帶：

```
Authorization: Bearer cfp_xxxxxxxx…
```

沒帶、帶錯、已換掉或已停用，回 `401`，`code` 是 `unauthorized`。

不需要登入碼的：`GET /health`、`GET /`、`GET /console`、`GET /home`、`POST /v1/pairings`、`POST /v1/pairings/{id}/follow`、`POST /v1/pairings/{id}/reveal`、`POST /v1/invites/redeem`。

**登入碼要當密碼保管。** 不要寫進網址、不要放在程式碼裡、不要經通訊軟體傳。命令列與 Python 從環境變數 `CLOUDYFAMI_PORTAL_TOKEN` 或 `--token-file` 讀（[使用說明](usage.md) 的「設定檔」）。

### 2.3 用邀請碼登入一台裝置

營運者發給某個名稱一組邀請碼：8 個字元（不含 0、O、1、I），用一次，15 分鐘內有效（家族申請加人時是 72 小時）。

```
POST /v1/invites/redeem
{"code": "ABCD2345", "label": "爸爸的捷徑"}
```

回覆：

```json
{"name": "爸爸", "token": "cfp_…", "device": {"id": "…", "label": "爸爸的捷徑", "how": "invite",
 "created_at": 1797000000.0, "last_seen": null, "removed": false}}
```

`label` 是這台裝置的稱呼，1～40 個字。登入碼只在這次回覆出現一次。同一個來源位址每分鐘最多 10 次（`PAIRING_PER_MINUTE`），超過回 `429`。

拿到登入碼之後：

- 這個名稱**第一次**用：在這台裝置產生金鑰並登記（2.5）。
- 這個名稱**已經在別台裝置用過**：不要產生新金鑰，改用配對（2.4）從那台交接，否則家人和 HCA 會看到「換了手機」，要重新確認。

Python：`cloudyfami_portal.joining.redeem(url, code, label)` 回 `(name, token)`；命令列：`cloudyfami-portal redeem <邀請碼> --url https://<平台網址> --label <裝置稱呼>`。

### 2.4 跟自己的另一台裝置配對（交接金鑰）

新裝置向已登入的那台要金鑰。平台只轉送，打不開金鑰包；兩邊畫面各顯示 6 位數字，人核對一致才交接。完整步驟、每一方必須檢查的事與位元組排法寫在 `src/cloudyfami_portal/pairing.py` 開頭，**請照它做，或直接用 `client.js` 與 `joining.py` 的實作**；自己重寫時漏一項檢查，平台就能換掉金鑰。

| 步驟 | 誰 | 請求 | 回覆 |
|---|---|---|---|
| 1 | 新裝置（不需登入） | `POST /v1/pairings` `{"name", "label", "pairing_key": base64 32 位元組, "commitment": base64 32 位元組}` | `{"id", "code": 6 位數字, "secret", "expires_at"}` |
| 2 | 已登入的那台（同一個名稱） | `GET /v1/pairings/{code}` | `{"label", "pairing_key", "commitment", "approver_key", "new_random", "expires_at"}` |
| 3 | 已登入的那台 | `POST /v1/pairings/{code}/join` `{"approver_key", "approver_random": base64 16 位元組}` | `{"joined": true}` |
| 4 | 新裝置 | `POST /v1/pairings/{id}/follow` `{"secret"}` | 還沒核准：`{"name", "approver_key", "approver_random", "waiting": true}` |
| 5 | 新裝置 | `POST /v1/pairings/{id}/reveal` `{"secret", "new_random": base64 16 位元組}` | `{"revealed": true}` |
| 6 | 已登入的那台，人核對 6 位數字一致後 | `POST /v1/pairings/{code}/approve` `{"bundle": base64}` | `{"label"}` |
| 7 | 新裝置，人核對一致後 | `POST /v1/pairings/{id}/follow` `{"secret"}` | `{"name", "token", "device", "bundle"}`，只給一次 |

配對 10 分鐘內有效、用一次。查配對碼每個名稱每分鐘最多 60 次（`LOOKUPS_PER_MINUTE`）；開始配對每個來源位址每分鐘最多 10 次。

### 2.5 金鑰：產生、登記、核對

**產生。** 每個名稱一組：

- 加密金鑰：X25519，私鑰 32 位元組。
- 簽章金鑰：Ed25519（瀏覽器不支援 Ed25519 時可以沒有，仍能收發，只是不能替別人背書）。

私鑰只留在裝置上：Python 版存在 `<狀態資料夾>/keys/<名稱>.key`（權限 600），瀏覽器版存在這個網站的 IndexedDB，不可匯出。

**登記公鑰。**

```
PUT /v1/keys/{名稱}
{"public_key": "<base64，32 位元組 X25519 公鑰>", "sign_key": "<base64，32 位元組 Ed25519 公鑰，可省略>"}
```

只能替自己（或基地替住在它那裡的客戶端）登記，回覆是登記後的紀錄：

```json
{"name": "爸爸", "public_key": "…", "fingerprint": "1a2b 3c4d …", "updated_at": 1797000000.0, "sign_key": "…"}
```

同一把加密金鑰的簽章金鑰以第一次登記的為準，別台裝置蓋不掉；回覆裡的 `sign_key` 和你送的不一樣，表示這個名稱的另一台裝置先登記了別的簽章金鑰，請改用配對重新交接。

**查別人的公鑰。** `GET /v1/keys/{名稱}`，任何登入的客戶端都能查：

```json
{"name": "hca-王家", "public_key": "…", "fingerprint": "…", "updated_at": 1797000000.0, "sign_key": "…",
 "hca": true, "endorsements": [], "phase_one_open": true}
```

`hca` 表示對方是某一戶的 HCA；`phase_one_open` 只在平台全開時出現。對方還沒登記過金鑰回 `404`。

**第一次相信平台，之後就盯住。** 第一次用到對方的公鑰時，把整把公鑰記在裝置上。之後平台給的不一樣，就不再寄給對方、也不收對方的訊息，直到使用者核對對方唸的確認碼再接受（或有可信的背書，見 ADR 0045 與 `keys.py` 開頭的說明）。**你的客戶端也要這樣做**，否則平台可以換掉 HCA 的公鑰讀你的訊息。`PortalClient` 與 `client.js` 都已經這樣做。

**換了裝置會怎樣。** 名稱的公鑰一換，所有和它聯絡過的人（包括 HCA）都會擋下它的訊息，直到核對或背書。所以同一個人的多台裝置要共用金鑰（配對），不要各產生一把。

## 3. HTTP 端點

### 3.1 共通規則

- **網址：** `https://<平台網址>`，路徑以 `/v1/` 開頭。路徑裡的名稱要 URL 編碼。
- **格式：** 請求與回覆都是 JSON（`Content-Type: application/json`），檔案分塊除外（`application/octet-stream`）。不支援 chunked 請求，要帶 `Content-Length`。
- **請求大小：** JSON 內容最多 8 MiB（`MAX_REQUEST_BYTES`）；單塊檔案最多 8 MiB 加 16 位元組（`SEALED_CHUNK_MAX`）。
- **等待：** 收件匣與查狀態可以帶 `wait=秒`，最多 30 秒（`MAX_WAIT_SECONDS`），沒東西時平台等到有或時間到才回。
- **錯誤：** 一律回 `{"error": "<白話原因>", "code": "<代碼>"}`，通訊許可擋下時多一個 `reason`。

| HTTP 狀態 | `code` | 意思 | 要不要重試 |
|---|---|---|---|
| 400 | `bad_request` | 請求格式錯，例如 JSON 壞了、代號不是 32 個十六進位字元、信封的大小或雜湊值和內容不符、信封帶了明文 `label` | 不要，先修請求 |
| 400 | `device` | 裝置、邀請碼、配對、家族加人或紐帶的請求被拒；`error` 說明原因 | 依原因 |
| 401 | `unauthorized` | 沒帶、帶錯、已換掉或已停用的登入碼 | 不要，向營運者要新的 |
| 403 | `forbidden` | 平台認得你，但這個身分不能做這件事，例如領別人的收件匣、客戶端讀營運者的紀錄 | 不要 |
| 403 | `not_permitted` | 你和對方之間沒有通訊許可；`reason` 見下表 | 不要，等許可改變 |
| 404 | `not_found` | 沒有這個訊息、檔案、金鑰或路徑 | 依情況 |
| 409 | `conflict` | 同一個訊息代號，平台已經收過內容不同的一則 | 不要，用新代號 |
| 409 | `chunk_unavailable` | 檔案的某一塊現在不在平台上，寄件人要重新上傳 | 寄件人重傳那一塊 |
| 413 | `too_large` | 單則超過上限（預設 1 MiB，加密後的大小）；大檔請用檔案傳輸 | 不要 |
| 413 | `over_quota` | 你還在路上的檔案超過暫存空間上限（預設 512 MiB） | 等檔案送達或過期 |
| 429 | `rate_limited` | 這一分鐘送太多（預設 60 則）；邀請與配對每個來源位址每分鐘 10 次 | 等一分鐘 |
| 507 | `storage_full` | 平台整體的檔案暫存滿了 | 晚點再試 |
| 5xx 或連不上 | — | 平台那邊出錯或連不上 | 可以，用**同一個訊息代號**重送 |

`not_permitted` 的 `reason`：`no_consent`（不同戶，還沒雙方同意）、`external`（外部代理不能跨戶）、`unknown`（平台不認得收件人）、`hca_file`（HCA 不能送檔案）、`research_boundary`（研究模式與一般客戶端之間）、`disabled`（對方已停用）。平台全開時，已登記客戶端之間不會出現這個錯誤。

**用量上限（每個寄件人，營運者可調，#105）：** 每分鐘 60 則（含登記檔案傳輸）、單則 1 MiB、暫存 512 MiB。回條與「同一則因為回應遺失而重送」不計。

**跨網站呼叫（CORS）：** 只有 `http://127.0.0.1`、`http://localhost`、`http://[::1]`（任何埠）與營運者用 `serve --console-origin` 加進來的網址，能從瀏覽器跨網站呼叫平台。別的網站上的頁面呼叫會被瀏覽器擋下，見第 9 節第 3 項。

### 3.2 自己與裝置

| 方法與路徑 | 作用 | 回覆 |
|---|---|---|
| `GET /health` | 平台是否在線，不需登入 | `{"ok": true}` |
| `GET /v1/me` | 這台裝置登入的是誰 | `{"name", "family", "household", "title", "device", "devices": [裝置…], "members": [家族成員…], "bonded": [紐帶家族…]}` |
| `GET /v1/devices` | 這個名稱的所有裝置 | `{"devices": [{"id", "label", "how", "created_at", "last_seen", "removed"}…], "current": "<這台的 id>"}` |
| `DELETE /v1/devices/{id}` | 移除一台裝置，它的登入碼立刻失效 | `{"removed": "<id>"}` |
| `GET /v1/family` | 家族成員與紐帶家族 | `{"family", "members": [{"name", "household", "title", "hca", "external"}…], "bonded": [{"family", "members": […]}…]}` |
| `GET /v1/operator-key` | Cloudyfami 營運端的簽章公鑰，用來驗營運端背書 | `{"sign_key": "<base64>" 或 null}` |

`/v1/me`、`/v1/devices`、`/v1/family` 只有客戶端能用，基地或營運者呼叫回 `403`。

### 3.3 訊息

| 方法與路徑 | 作用 | 誰可以 | 回覆 |
|---|---|---|---|
| `POST /v1/messages` | 送出一則（已加密的）訊息，內容是信封 JSON（4.1） | 寄件人是自己 | `{"state": "queued"}` 等 |
| `GET /v1/inbox/{名稱}?wait=秒&limit=則數&only=代號,…` | 領取寄給自己的訊息。`limit` 1～100，預設 10；`only` 最多 100 個代號，只領這些，其他照樣排隊 | 自己 | `{"messages": [信封…]}` |
| `POST /v1/inbox/{名稱}/{代號}/ack` | 回條：確認收到這一則 | 自己 | `{"state": "acked"}` |
| `GET /v1/messages/{代號}?until=狀態&wait=秒` | 查一則訊息的狀態與歷程；可以等到指定狀態 | 寄件人、收件人、營運者 | 見下 |

查狀態的回覆：

```json
{"id": "…", "sender": "爸爸", "recipient": "hca-王家", "size": 120, "sha256": "…", "state": "acked",
 "attempts": 1, "kind": "text",
 "history": [{"at": 1797000000.0, "state": "queued", "link": "http"}, {"at": …, "state": "delivered", "link": "http"},
             {"at": …, "state": "acked", "link": "http"}]}
```

同一個名稱的每台裝置各收一份；任何一台回條就算這個名稱收到了（ADR 0045）。

### 3.4 金鑰與背書

| 方法與路徑 | 作用 | 誰可以 |
|---|---|---|
| `PUT /v1/keys/{名稱}` | 登記自己的公鑰（2.5） | 自己 |
| `GET /v1/keys/{名稱}` | 查一個名稱的公鑰、簽章公鑰、是不是 HCA、背書 | 任何登入的身分 |
| `POST /v1/keys/{名稱}/endorsements` | 替自己或同家族成員的新金鑰背書，內容是 `endorsement.py` 的背書 JSON | 本人，或同家族成員 |

背書的格式與檢查規則寫在 `src/cloudyfami_portal/endorsement.py` 與 `keys.py` 開頭；一般專屬客戶端用不到，交給官方客戶端或命令列 `keys endorse` 做即可。

### 3.5 通訊對象

| 方法與路徑 | 作用 | 回覆 |
|---|---|---|
| `GET /v1/contacts/{名稱}` | 你能和誰互傳、原因，以及等雙方同意的 | `{"client", "household", "contacts": [{"name", "reason"}…], "asked_me": […], "i_asked": […]}`，全開時多 `"phase_one_open": true` |
| `PUT /v1/contacts/{名稱}/{對象}` | 同意和對象互傳 | `{"client", "peer", "consented": true, "relation", "note"}` |
| `DELETE /v1/contacts/{名稱}/{對象}` | 收回同意 | 同上，`consented` 為 false |

`reason`（互傳的原因）：`same_household` 同一戶、`same_family` 同一家族、`bonded` 紐帶家族、`mutual` 雙方都同意、`service` 平台服務、`research` 研究模式、`phase_one_open` 第一階段全開。

**找這一戶的 HCA：** 用 `household` 組出 `hca-<household>`，並確認它在 `contacts` 裡。官方客戶端就是這樣找的。

### 3.6 家族（ADR 0045）

| 方法與路徑 | 作用 |
|---|---|
| `POST /v1/member-requests` `{"name", "title", "household", "note"}` | 家族成員申請加一位新成員，由營運端核准 |
| `GET /v1/member-requests` | 自己家族的加人申請 |
| `POST /v1/bonds` `{"with": "<對方家族的一位成員>"}` | 向另一個家族提出紐帶 |
| `GET /v1/bonds` | 自己家族的紐帶與每一步紀錄 |
| `POST /v1/bonds/{id}/accept`、`POST /v1/bonds/{id}/decline` | 同意或拒絕紐帶 |
| `DELETE /v1/bonds/{id}` | 斷開紐帶 |

被拒時回 `400`，`code` 是 `device`（第 9 節第 7 項）。一般專屬客戶端用不到這一組。

### 3.7 檔案傳輸

大於單則上限的內容用分塊傳。平台看到的是加密後的檔案清單與每塊的密文雜湊值，檔名與原檔雜湊封在清單的 `sealed` 欄裡。

| 方法與路徑 | 作用 |
|---|---|
| `POST /v1/transfers` | 登記一個檔案傳輸（清單 JSON：`id`、`sender`、`recipient`、`created_at`、`size`、`sha256`、`chunk_size`、`chunks`、`sealed`），回覆裡的 `missing` 是還要上傳的塊；再登記一次會回報還缺哪些塊 |
| `PUT /v1/transfers/{id}/chunks/{序號}` | 上傳一塊（`application/octet-stream`） |
| `GET /v1/transfers/{id}` | 傳輸狀態、缺少的塊 |
| `GET /v1/transfers/{id}/chunks/{序號}` | 下載一塊 |

收齊後，平台把清單當成一則 `transfer` 種類的訊息交給收件人。加密與位元組排法見 `transfer.py` 與 `client.js` 的 `sendFileBytes`、`fetchTransfer`。每塊原文 64 KiB～8 MiB，預設 1 MiB；瀏覽器版一次最多 200 MB。**HCA 目前不讀檔案：傳給 HCA 的檔案它會回條但不處理**，寄件人會看到「已收到」（第 9 節第 9 項）。檔案傳輸是給家人之間用的。

### 3.8 客戶端用不到的

下面這些只給營運者、基地或平台服務，客戶端呼叫回 `403`：`GET /v1/clients`、`GET /v1/transmissions`、`GET /v1/keys`（整份目錄）、`GET /v1/directory`、`GET /v1/clients/{名稱}/affiliation`（平台服務用）。

## 4. 訊息封裝

### 4.1 信封

`POST /v1/messages` 送的、`GET /v1/inbox` 領到的，都是這個 JSON：

```json
{"id": "9f0c…（32 個十六進位字元）",
 "sender": "爸爸",
 "recipient": "hca-王家",
 "created_at": 1797000000,
 "kind": "text",
 "body": "<base64，加密後的內容>",
 "size": 87,
 "sha256": "<body 解 base64 後的 sha256，十六進位>"}
```

| 欄位 | 規則 |
|---|---|
| `id` | 16 個隨機位元組的十六進位。同一個代號重送，平台只留一份；內容不同就回 `409 conflict` |
| `sender`、`recipient` | 名稱，1～32 位元組，不能有控制字元與 `/`。`sender` 必須是你自己 |
| `created_at` | 整數秒 |
| `kind` | `text` 文字、`signal` 短訊號、`file` 小檔案、`transfer` 檔案清單（只能經 `POST /v1/transfers`）、`receipt` 回條（只有基地能送） |
| `body` | 加密後的內容，base64 |
| `size`、`sha256` | 必須和 `body` 解開後的位元組一致，否則 `400` |

**信封上沒有標示欄。** 資料類別與來源標示只能封在加密內容裡（4.3）；JSON 多了 `label` 欄位會被拒收。

### 4.2 加密（第 2 版）

每一則訊息有自己的金鑰，只有寄件人與收件人算得出來：

```
共享值 = X25519(我的私鑰, 對方公鑰)
金鑰   = HKDF-SHA256(ikm = 共享值, salt = 訊息代號 16 位元組,
                     info = "cloudyfami-portal/v1/" + "msg" + 寄件人指紋 + 收件人指紋)
指紋   = sha256(公鑰) 的前 8 位元組
```

加密後的 `body`：

```
版本（1 位元組，目前是 2）| nonce（12 位元組，隨機）| AES-256-GCM 密文與 tag（16 位元組）
```

- **附加資料（AAD）**是信封標頭：`版本(1) | 代號(16) | created_at(4，大端) | kind 代碼(1) | 寄件人長度(1) | 寄件人 | 收件人長度(1) | 收件人`。kind 代碼：text 1、signal 2、file 3、transfer 4、receipt 5。所以把密文搬到別的信封下會打不開。
- **原文**是「標示的位元組（4.3）」接著「訊息內容」。沒有標示時，前面是一個 0 位元組。
- **回條不加密**，也沒有內容。
- 打得開就代表是署名的寄件人封的；打不開、版本不是 2、或寄件人金鑰和你盯住的不一樣，一律拒收、不回條（4.5）。
- 位元組排法以 `src/cloudyfami_portal/sealing.py` 為準，`client.js` 用 WebCrypto 做同一套，`tests/test_sealing.py` 用一組固定結果把兩者釘住。

### 4.3 資料類別與來源標示

封在原文最前面（`envelope.Label.to_bytes`）：

```
類別代碼(1，0＝沒有標示) | 來源代碼(1，0＝沒有來源) | 產生時間(4，大端整數秒) | 版本長度(1) | 版本(1～32 位元組 UTF-8)
```

每一段只在前一段不是 0 時才有。

| 類別 | 代碼 | | 來源 | 代碼 |
|---|---|---|---|---|
| `general` 一般訊息 | 1 | | `sensed` 感測 | 1 |
| `device_status` 設備狀態 | 2 | | `stated` 人的陳述 | 2 |
| `event_summary` 事件摘要 | 3 | | `inferred` HCA 推測 | 3 |
| `manual_entry` 手冊條目 | 4 | | | |
| `short_signal` 結構化短訊號 | 5 | | | |

- **家人與專屬客戶端送出的訊息不用附標示**（寫一個 0 位元組即可），官方客戶端也不附。
- **HCA 送出的每一則都附完整標示**；收件端不可以把 `inferred`（HCA 推測）當成事實。平台沒全開時，收件端要拒收 HCA 不附完整標示或送檔案的訊息（`envelope.hca_defect`）；`PortalClient` 與 `client.js` 會自動處理。

### 4.4 回覆的代號

回覆某一則訊息時，代號由原訊息決定，所以重送只會留一份：

```
回覆代號 = sha256("cloudyfami-reply" 0x00 原代號(16 位元組) 0x00 回覆人名稱 0x00 原寄件人名稱) 的前 16 位元組
```

（`Envelope.reply_to`；`client.js` 的 `replyId`。）HCA 對你一則發問送出的**第一則**回應就是用這個代號，所以你可以先算出它、用 `only=` 只等這一則（第 5 節）。

### 4.5 投遞狀態與回條

```
queued 已排隊 ──► delivered 對方裝置已領走 ──► acked 對方已回條
   └────────────► expired 過期 / failed 失敗 ◄────┘
```

- 收件端領走後 60 秒沒回條，平台重新投遞；最多 5 次，用完標為 `failed`。訊息從排隊起保存 7 天，過了標為 `expired`。
- **你的客戶端打開並處理完一則，就要回條**（`POST /v1/inbox/{名稱}/{代號}/ack`）。打不開、不能用的不要回條，平台會再投遞幾次後讓寄件人看到 `failed`。
- 回條在路上遺失時平台會再交一次，所以要記得自己回條過哪些代號，重複的直接再回條、不要再處理一次（Python 版記最近 10,000 筆，瀏覽器版 500 筆）。
- 「已送達」只代表對方的裝置領走了，不代表打開或看過；以 `acked` 為準。
- 內容在收件人回條（或過期、失敗）後就從平台刪掉；誰寄給誰、時間、大小等中繼資料保存 365 天。

## 5. 跟 HCA 對話的訊息格式

所有 HCA 訊息都是 `kind` 為 `text` 的一般訊息，照第 4 節加密。發問與回答的內容是 UTF-8 JSON；HCA 給你的回覆**大多是純文字**。以下格式對過 `hca-agent` 的 `home_record.py`、`assistant.py`。

### 5.1 發問

寄給 `hca-<戶名>`：

```json
{"type": "cloudyfami.hca.request", "v": 1, "text": "今天幾點要去看牙醫？"}
```

- HCA 只看 `text`；純文字（不是 JSON）的訊息也當成發問。
- 說「幫我記下來…」這類話，HCA 會先回一句固定句確認已經記下。
- 不必附標示。

### 5.2 回覆

HCA 回你的是**純文字**訊息，標示是完整的（類別多半是 `general`，來源 `stated` 或 `inferred`，版本例如 `hca-agent/0.1`）。一個發問可能收到不只一則：

| 順序 | 內容 | 說明 |
|---|---|---|
| 第一則 | 答案；或回合超過 20 秒時的固定句「（稱呼，）還在查，請稍等一下。」 | 代號是 4.4 的回覆代號，算得出來 |
| 之後 | 真正的答案（見下面的格式） | 新的代號，和發問沒有直接關聯 |
| 系統太忙時 | 「現在系統比較忙，這一題我先記著，等不忙了會自動再處理一次，不用重問。」，之後再送答案 | 不用重問 |
| 交給助理時 | 「這件事已交給家裡的助理處理，有結果會再告訴你。」，之後另一則以「家裡的助理：」開頭 | 一般助理查完才到，可能要幾分鐘 |
| 代問時 | 「紀錄裡沒有答案，已經代你去問<家人>，有回答會再告訴你。」，之後另一則「<家人>回答你問的「…」：…」 | 見 5.5 |

**答案的格式**（`home_record.py` 的 `reply_body`）：先是固定句，引用紀錄時接一行標題與每筆紀錄的原文，每筆一行、後面括號註明來源：

```
淑惠，家中紀錄查到：
・奶奶（奶奶的手機） 2026/12/05 20:40 交代記下：「今年過年我不想煮了。」（人的陳述）
・志明（志明的手機） 2026/12/14 15:10 回答「志明他們除夕那天幾點能到？」：「傍晚到。」（人的陳述）
```

家人說過的話寫成「稱呼（客戶端名稱） 時間 說／交代記下／回答「原本的問題」：「原話」」；家事手冊的條目在括號裡多註明哪一天記入手冊。這是給人讀的文字，不是固定欄位，**不要拿來解析**；要結構化的資料請等第 9 節第 2 項。

目前除了第一則，**回覆裡沒有欄位說明它屬於哪一個發問**，官方客戶端是比對固定句猜的（第 9 節第 2 項）。最簡單的做法：一次只問一題，把這段時間 `hca-<戶名>` 送來的訊息都當成這題的回覆。

上面的「稱呼」與「還在查」只給家族成員（2.1 表格）。

### 5.3 進度

HCA 自己查的時候，進度就是 5.2 的固定句「還在查，請稍等一下。」。交給一般助理時，助理的進度不會轉給你，只會在完成時收到「家裡的助理：…」。

如果你直接寄給一般助理 `hca-<戶名>-assistant`（官方客戶端只在這一戶沒有家中紀錄時才這樣做），回覆是 JSON：

```json
{"type": "cloudyfami.hca.reply", "v": 1, "request": "<你那則發問的代號>",
 "status": "ok", "text": "查到了：…", "progress": ["正在找說明書…"],
 "confirm": {"id": "a1b2c3d4", "action": "送出預約表單", "details": "…"}}
```

`status` 是 `ok`、`error` 或 `busy`（系統太忙，回「現在系統比較忙，沒辦法處理這一題，晚一點請再問一次。」，要你自己晚點重問）；`progress` 是這一回合回報過的進度；有 `confirm` 表示要你確認（5.4）。

### 5.4 確認

一般助理要做有實際後果的事（送出表單、購買、登入、代發訊息）之前，會先請本人確認。經家中紀錄轉來時，你收到的文字是：

```
家裡的助理：<說明>
要執行「送出預約表單」嗎？<細節>
要執行請回覆「確認 a1b2c3d4」，不要請回覆「取消 a1b2c3d4」。
```

回答方式，兩種都可以，寄給 `hca-<戶名>`：

```json
{"type": "cloudyfami.hca.confirmed", "v": 1, "confirm": "a1b2c3d4", "approved": true}
```

或純文字 `確認 a1b2c3d4`／`取消 a1b2c3d4`。只有當初發問的人能回答，而且只算一次；同意後助理才開新的一回合去做，做完再回報。

### 5.5 代問

**別的家人想問你。** HCA 在紀錄裡找不到答案時，會代發問的人去問知道的家人。被問的人收到：

```json
{"type": "cloudyfami.hca.ask", "v": 1, "question": "42",
 "layer1": "弟弟想問：「備用鑰匙放哪？」你知道的話，請在下面寫答案，再按「我知道（寫在下面）」。",
 "options": ["我知道（寫在下面）", "不知道", "不是我"], "reasons": [],
 "expires_at": "2026-12-07T09:00:00+0800",
 "relay": {"from": "弟弟", "words": "備用鑰匙放哪？", "answer": "text"}}
```

有 `relay` 表示這是家人之間的代問：顯示「<from> 想問」與原話，讓人寫答案。回答寄給 `hca-<戶名>`：

```json
{"type": "cloudyfami.hca.answer", "v": 1, "question": "42", "text": "在鞋櫃第二層的盒子裡"}
```

不知道時送 `{"type": "cloudyfami.hca.answer", "v": 1, "question": "42", "option": "不知道"}`。只有被問的那個名稱能回答、在 `expires_at` 之前、一次；只按「我知道」卻沒寫字，HCA 會回「要回答這個問題，請把答案寫出來再送出。」

**HCA 自己問本人。** 格式相同但沒有 `relay`，`options` 是幾個選項加上「不知道」「不是我」，`reasons` 是理由（取自紀錄原文）。回答時送 `{"type": "cloudyfami.hca.answer", "v": 1, "question": "…", "option": "<其中一個選項>", "note": "補充，可省略"}`。

**發問的人收到的結果**是純文字：「<家人>回答你問的「…」：…」、「<家人>也不知道你問的「…」。」，或時間到了沒人回答時「<家人>還沒有回答你問的「…」，這題請你直接問<家人>。」

### 5.6 主動訊息

HCA 會主動送提醒（家人請它提醒的事）、早上的當日清單、代問的催促。都是純文字，和任何發問無關。

### 5.7 客戶端用不到的 HCA 訊息

`cloudyfami.hca.permissions.get`／`set`／`state`／`error` 是營運主控台開關每戶權限用的（ADR 0044），只有權限檔列出的寄件人能用，其他人送的會被拒。`cloudyfami.compute.*` 是 HCA 與 MRC 之間的算力請求（[compute.md](compute.md)），家人不直接問 MRC。

## 6. 最小可用範例

兩個範例做同一件事：找到這一戶的 HCA、問一題、印出回覆。實測方式與結果見各節最後。

### 6.1 Python：用平台的 `PortalClient`

需要 Python 3.12 以上與 `cryptography` 套件，`cloudyfami-portal` 的 `src` 放在 `PYTHONPATH`。

```python
"""問這一戶的 HCA 一題，印出它的回覆。

登入碼從檔案讀，不寫在程式裡：
    CLOUDYFAMI_PORTAL_URL=https://<平台網址> CLOUDYFAMI_PORTAL_NAME=<你的名稱> \
    CLOUDYFAMI_TOKEN_FILE=<存登入碼的檔案> python3 ask_hca.py "今天幾點要去看牙醫？"
"""
import json
import os
import sys
import time
from pathlib import Path

from cloudyfami_portal.http_link import PortalClient
from cloudyfami_portal.keys import KeyStore

URL = os.environ['CLOUDYFAMI_PORTAL_URL']
NAME = os.environ['CLOUDYFAMI_PORTAL_NAME']
TOKEN = Path(os.environ['CLOUDYFAMI_TOKEN_FILE']).expanduser().read_text().strip()
STATE = Path(os.environ.get('MY_CLIENT_STATE', '~/.local/state/my-hca-client')).expanduser()

keys = KeyStore(STATE, NAME)       # 私鑰與盯住的對方公鑰都存在這裡；同一個名稱請一直用同一個資料夾
keys.create()                      # 已經有就不動
client = PortalClient(URL, NAME, token=TOKEN, keys=keys, acked_file=STATE / f'acked-{NAME}.txt')

household = client.contacts()['household']
hca = f'hca-{household}'
question = sys.argv[1] if len(sys.argv) > 1 else '今天家裡有什麼事要記得？'
client.send(hca, json.dumps({'type': 'cloudyfami.hca.request', 'v': 1, 'text': question}, ensure_ascii=False))
print(f'已問 {hca}：{question}')

deadline = time.monotonic() + 300                  # HCA 交給助理時可能要幾分鐘
while time.monotonic() < deadline:
    for message in client.receive(wait=20):         # 打開並核對過的訊息；打不開的不會出現在這裡
        if message.sender == hca:
            source = message.label.provenance.source.name.lower() if message.label and message.label.provenance else '-'
            print(f'[{source}] {message.body.decode("utf-8")}')
        client.ack(message)                          # 處理完就回條
```

**實測（2026-12-07，照上面的程式原樣跑）：** 本機測試平台（不是正式環境），一個加了 `--hca` 的 HCA 替身（照 HCA 的格式回話：第一則用回覆代號，第二則是新代號，兩則都附完整標示；不跑模型），客戶端用測試身分。結果：

```
已問 hca-測試家：今天幾點要去看牙醫？
[stated] （替身）還在查，請稍等一下。
[stated] （替身）你問的是「今天幾點要去看牙醫？」。
・這是測試用的紀錄原文（人的陳述）
```

三則訊息在平台上都是 `acked`、各投遞一次。程式會等滿 5 分鐘才結束（中間可能還有回覆），實測時 60 秒後由外部計時器停掉。**沒有對真正的 HCA 跑過**：真正的 HCA 會花模型費用，回覆內容以第 5 節為準。

### 6.2 瀏覽器：用 `client.js`

`client.js` 是 `src/cloudyfami_portal/client.js`，官方的住戶端頁面與主控台都用它。它不是模組，是一般的 `<script>`；用之前要：

1. **複製這個檔案**放在你的頁面旁邊（平台沒有單獨提供它的網址，見第 9 節第 3 項）。
2. 在 `<head>` 放 `<meta name="cloudyfami-platform" content="https://<平台網址>">`，**放在載入 `client.js` 之前**。
3. 在你的程式裡定義兩個它會呼叫的函式：`myToken()`（回傳登入碼）、`setConnection(ok)`（連線狀態改變時被呼叫）。
4. 頁面要從 `http://127.0.0.1` 或 `http://localhost` 打開，或請營運者把你的網址加進 `--console-origin`，否則瀏覽器會擋下跨網站呼叫（3.1）。
5. 瀏覽器要支援 X25519：Chrome 133、Safari 17、Firefox 130 或更新，而且頁面要是安全連線（`https://` 或本機）。可以先呼叫 `checkSealing()` 檢查。

```html
<!doctype html>
<html lang="zh-Hant">
<head>
<meta charset="utf-8">
<meta name="cloudyfami-platform" content="https://<平台網址>">
<title>問家裡的 HCA</title>
</head>
<body>
<p><input id="name" placeholder="你的名稱"> <input id="token" type="password" placeholder="登入碼"></p>
<p><input id="question" size="40" value="今天家裡有什麼事要記得？"> <button id="ask">問</button></p>
<pre id="out"></pre>
<script src="client.js"></script>
<script>
let token = '';
function myToken() { return token; }                 // client.js 每個請求都會帶它
function setConnection(ok) { if (!ok) show('連不上平台'); }
const show = (line) => { document.getElementById('out').textContent += line + '\n'; };

document.getElementById('ask').onclick = async () => {
  const problem = await checkSealing();
  if (problem) { show(problem); return; }
  const me = document.getElementById('name').value.trim();
  token = document.getElementById('token').value.trim();
  await publishedIdentity(me);                       // 第一次會在這個網站產生金鑰並登記公鑰
  const { household } = await api('GET', `/v1/contacts/${path(me)}`);
  const hca = `hca-${household}`;
  const text = document.getElementById('question').value;
  const id = randomId();
  const body = encoder.encode(JSON.stringify({ type: 'cloudyfami.hca.request', v: 1, text }));
  await api('POST', '/v1/messages', await sealedEnvelope(id, me, hca, 'text', body));
  show(`已問 ${hca}：${text}`);
  const until = Date.now() + 300 * 1000;
  while (Date.now() < until) {
    const { messages } = await api('GET', `/v1/inbox/${path(me)}?wait=20`);
    for (const message of messages) {
      if (message.kind === 'receipt' || ackedSet(me).has(message.id)) { await acknowledge(me, message.id); continue; }
      const opened = await openIncoming(me, message);  // 解密、核對寄件人與標示
      if (opened.waiting) continue;                    // 寄件人的公鑰還查不到，等下次投遞
      if (opened.refused) { show(`拒收：${opened.refused}`); continue; }   // 不回條
      if (message.sender === hca && opened.plain) show(new TextDecoder().decode(opened.plain));
      await acknowledge(me, message.id);
    }
  }
};
</script>
</body>
</html>
```

`client.js` 裡可以直接用的函式：`api(method, path, body)` 呼叫平台並帶登入碼；`publishedIdentity(name)` 取得或產生這台裝置的金鑰並登記；`sealedEnvelope(id, sender, recipient, kind, bytes)` 封好一則信封；`openIncoming(name, message)` 打開收到的信封，回 `{message, plain, label}`、`{message, waiting}` 或 `{message, refused}`；`acknowledge(name, id)` 回條並記住；`ackedSet(name)` 回條過的代號；`replyId(id, sender, recipient)` 算回覆代號；`randomId()`、`path(name)`、`encoder`。金鑰存在這個網站的 IndexedDB，**換網址等於換一台裝置**（金鑰不同，HCA 會擋下，要重新確認或配對）。

**實測（2026-12-07，照上面的頁面原樣跑）：** 頁面放在 `http://127.0.0.1:8797`，`cloudyfami-platform` 指向本機測試平台 `http://127.0.0.1:8796`（跨網址，靠 3.1 的本機例外放行），`client.js` 是平台 `7c3e41e` 那一份的複本，瀏覽器是 Claude 桌面 App 內建的 Chromium，HCA 是 6.1 的替身。結果：

```
已問 hca-測試家：這週末誰會回家吃飯？
（替身）還在查，請稍等一下。
（替身）你問的是「這週末誰會回家吃飯？」。
・這是測試用的紀錄原文（人的陳述）
```

三則訊息都是 `acked`、各投遞一次，瀏覽器主控台沒有錯誤。沒有在 Safari、iPhone 上試，也沒有試過放在別的網址（3.1 說會被擋）。

## 7. 版本與相容

### 7.1 現在的版本

| 東西 | 版本 | 在哪裡 |
|---|---|---|
| 加密格式 | **2**（2026-12-01 起；第 1 版沒有標示欄） | `sealing.VERSION`，`body` 第一個位元組 |
| 金鑰衍生 | `cloudyfami-portal/v1/` | `sealing._INFO` |
| 信封 JSON | 沒有版本欄位；精簡形式（LoRa）是第 1 版 | `envelope.COMPACT_VERSION` |
| 配對 | `cloudyfami-pairing/v1` | `pairing.INFO` |
| 背書 | `cloudyfami-endorse/v2` | `endorsement.py` |
| HCA 訊息 | 各型別 `"v": 1` | `hca-agent` |
| 算力請求 | `"v": 1` | [compute.md](compute.md) |

### 7.2 加密格式升版時，客戶端要做什麼

上一次升版（第 1 版到第 2 版，#99）的做法：新舊版互相打不開對方的訊息，**明確拒收、不會讀錯**；平台、MRC、HCA 與所有客戶端在同一次換版，換版前送出、還沒收的訊息換版後打不開，用完投遞次數變成 `failed`。

所以你的客戶端要：

- 開封時檢查 `body` 第一個位元組；不認得的版本當成「打不開」，不回條，並提示使用者更新。
- 收到平台的換版通知後跟著換；`client.js` 與 `PortalClient` 換成新版即可。

### 7.3 相容承諾（**草案，還沒定案**）

以下是給公司決定的提案，現在**不能**當成承諾：

1. 加密格式與信封升版前，至少提前 [待定] 天通知已登記的專屬客戶端，並公布新舊格式的差異。
2. 已公布的 `/v1/` 端點只增加欄位、不改既有欄位的意思；要改就開 `/v2/`，舊版保留 [待定] 個月。
3. 回覆 JSON 可能多出新欄位，客戶端要忽略不認得的欄位。
4. HCA 訊息的 `type` 與 `v` 一起決定格式；格式不相容時升 `v`，舊的 `v` 保留 [待定] 個月。
5. 錯誤代碼（`code`）只增不改。

## 8. ADR 0047 核定但還沒實作的部分

下面都是 2026-12-06 核定的規劃，**目前都還不能用**：

- **自助登記專屬客戶端。** 家庭自己在官方客戶端替專屬客戶端申請登入碼，不用等公司；登記後只有和官方客戶端一樣的基本能力。現在只能請營運者登記（2.1）。
- **客戶端能力與代號。** 每一項能力（例如發問與收回覆、回覆確認、回答代問、附上位置、匯入某類資料、傳檔、讀回自己的記憶、讀回家族公開的記憶、修改客戶端設定、接收主動訊息）有自己的代號；HCA 的請求格式要帶能力代號。代號清單還沒定。
- **送審。** 送一份申報單（要用哪些能力、各做什麼、資料會不會離開裝置、私鑰怎麼保管、程式的雜湊值）與程式本體給公司驗證。
- **核可單。** 公司用營運簽章金鑰簽一份紀錄，寫明哪個客戶端、哪個版本、核可哪些能力、到期日；平台與 HCA 以最新一張為準，HCA 自己驗簽章。被擋的請求會得到固定的錯誤代碼。
- **客戶端設定。** 官方客戶端的快捷按鈕、預設問句、顯示哪些區塊等，做成每戶設定資料，HCA 可以依家人要求替這一戶改。
- **記憶可見範圍。** 每筆記憶可以是家族內公開或私有，本人可以切換；成批匯入的資料預設私有。私有記憶只在回答本人時使用。

## 9. 待釐清

寫文件時發現、程式和文件或 ADR 對不上的地方。都只記錄，沒有改程式。

1. **獨立名稱的專屬客戶端，HCA 不當成家族成員。** HCA 依每戶設定檔的 `members`（稱呼 → 客戶端名稱，一位成員一個名稱）認人（`home_record.py` 的 `called`）。另外登記一個名稱的專屬客戶端，HCA 照樣回答，但不記進家族記憶、不加稱呼、不送「還在查」、不能當代問的發問人。ADR 0047 決定四說專屬客戶端「有自己的憑證與金鑰」、「是某位家族成員的另一個入口」，現在的程式做不到「另一個名稱、同一位成員」。要嘛設定檔允許一位成員對應多個客戶端名稱，要嘛專屬客戶端改成成員名下的一台裝置（共用金鑰，和 ADR 的「自己的金鑰」不同）。
2. **HCA 的回覆沒有說明屬於哪一個發問。** 除了第一則（回覆代號），其他回覆是新代號的純文字，客戶端只能比對固定句猜。「HCA 客戶端」對話串 12-06 已提議新型別 `cloudyfami.hca.say`（帶 `request` 與 `state`），`home.html` 已經認得，`hca-agent` 還沒改送。改送之後這份文件 5.2、5.3 要跟著改。
3. **`client.js` 不容易給第三方網頁用。** 它是要被平台嵌進頁面的一般 script，沒有單獨的網址，依賴頁面先定義 `myToken()`、`setConnection()`，所有函式都放在全域。平台的跨網站呼叫只開放本機網址與營運者加的 `--console-origin`，所以放在別的網站上的專屬客戶端頁面，要營運者逐一加網址才能用。若要正式開放（ADR 0047 決定四「可以直接用的客戶端程式庫」），需要一個可以單獨載入的版本與開放跨網站的規則。
4. **網頁版不能附標示。** `client.js` 的 `sealedEnvelope` 一律寫 0 位元組（沒有標示）。ADR 0047 決定七要求匯入的資料標明來源；匯入功能做出來時要能附標示，或改用 HCA 訊息內的欄位。
5. **沒有自助登記的介面。** 平台沒有讓客戶端替自己家庭登記新客戶端的端點，只有營運主控台與 `admin add`（ADR 0047 決定五還沒做）。
6. **家人可以直接寄給 `mrc`。** 平台服務誰都能找，`/v1/contacts` 也會列出 `mrc`。記憶與設計紀錄說家人只問 HCA、不直接問 MRC，但平台沒有擋。專屬客戶端要不要被擋，待決定。
7. **錯誤代碼 `device` 用得太廣。** 家族加人申請與紐帶被拒也回 `code: "device"`（`http_link.py` 把 `RequestError`、`BondError` 和裝置錯誤歸在一起），客戶端分不出是哪一類。
8. **`NotPermitted` 的說明少列了原因。** `http_link.py` 的 `NotPermitted` 說明只列 `no_consent`、`external`、`unknown`、`hca_file`、`research_boundary`，程式另有 `disabled`（`permission.py`）。
9. **傳給 HCA 的檔案會被回條但不處理。** `home_record.py` 的 `_handle` 遇到 `text` 以外的種類直接結束，`inbox.py` 照樣回條，所以寄件人看到 `acked`（「已收到」），其實 HCA 沒讀。平台全開時 HCA 也收得到檔案。要嘛 HCA 拒收（不回條，或回一句固定句），要嘛文件與官方客戶端明說不要傳檔給 HCA。
