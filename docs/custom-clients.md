# 專屬客戶端與能力核可（平台這一側）

2026-12-09，依 [ADR 0047](../../docs/adr/0047-hca-client-customization.md)（HCA 的客製化能力）。

## 白話

家人想要官方頁面沒有的功能時（例如讓手機捷徑把備忘錄交給家裡的 HCA），可以自己登記一個「專屬客戶端」：

- **馬上能用，但只有基本能力。** 登記不用等公司，登記完就能和官方頁面一樣發問、收回覆、回覆確認、回答代問、收主動訊息。
- **其他能力要送審。** 申報要用哪些能力、各做什麼用、資料會不會離開裝置、私鑰怎麼保管、程式的雜湊值（可以附上程式本體）。公司逐項核可、阻擋或要求補件。
- **核可單由公司簽章。** 每次審核或事後停用，都產生一份用營運端簽章金鑰簽過的核可單。家裡的 HCA 自己驗章，平台就算被入侵也替客戶端多開不了能力。
- **只對申報的版本有效。** 程式換版要重新送審；沒送審的新版本只有基本能力。被阻擋的能力不論哪個版本都擋。

平台看不到訊息內容，只擋得住看得到的部分；其他由家裡的 HCA 解密後照核可單擋（見最後一節）。

## 能力清單

能力清單是資料，在 `src/cloudyfami_portal/capabilities.json`，改這份檔就是改清單。任何客戶端都能用 `GET /v1/capabilities` 讀。

| 代號 | 說明 | 登記後 |
|---|---|---|
| `ask` | 發問與收回覆 | 有 |
| `confirm` | 回覆確認 | 有 |
| `answer_relay` | 回答代問 | 有 |
| `proactive` | 接收主動訊息 | 有 |
| `location` | 附上位置 | 要核可 |
| `import.notes`、`import.calendar`、`import.photos` | 匯入資料，每一類分開 | 要核可 |
| `files` | 傳檔（平台擋 `FILE`、`TRANSFER` 兩種訊息） | 要核可 |
| `read.own` | 讀回自己的記憶與對話歷史 | 要核可 |
| `read.family` | 讀回家族公開的記憶（風險最高） | 要核可 |
| `settings` | 修改客戶端設定 | 要核可 |

## 家人與專屬客戶端怎麼呼叫

都用平台原本的登入碼（`Authorization: Bearer …`）。Python 用 `cloudyfami_portal.http_link.PortalClient` 的同名方法。

| 做什麼 | 呼叫 | 誰可以 |
|---|---|---|
| 登記 | `POST /v1/custom-clients` `{"name": "王媽媽的捷徑"}` → `{"name", "token", "allowed"}`；`register_custom_client(name)` | 家族裡的人（不是 HCA、代理、平台服務或另一個專屬客戶端），要已分到戶；每人最多 5 個。名稱不能用 `hca-`、`@` 開頭或和別人重複 |
| 看自己登記的 | `GET /v1/custom-clients`；`custom_clients()` | 登記人 |
| 看一個 | `GET /v1/custom-clients/<名稱>`；`custom_client(name)` | 它自己、登記人、那一戶的 HCA |
| 報正在跑的版本 | `PUT /v1/custom-clients/<名稱>/version` `{"version": "<64 字 SHA-256>"}`；`report_version(version)` | 只有它自己 |
| 送審 | `POST /v1/custom-clients/<名稱>/submissions`；`submit_custom_client(name, declaration)` | 它自己或登記人；同時只能有一份在等審核 |

`token` 只在登記的回覆出現一次，交給那支程式當登入碼。之後它照一般客戶端的方式登記自己的金鑰、收送訊息。它在家族名冊（`GET /v1/family`）裡會多一個欄位 `custom_of`，寫是誰登記的；一般成員這個欄位是 `null`。

申報單：

```json
{
  "version": "<程式的 SHA-256，64 個小寫十六進位字元>",
  "program": "<程式本體的 base64，選填，最多 2 MB；有附就要和 version 對得上>",
  "capabilities": [{"code": "import.notes", "purpose": "把我挑的備忘錄交給家裡的 HCA"}],
  "data_leaves": "資料會不會離開裝置、去哪裡",
  "key_custody": "私鑰怎麼保管",
  "note": "選填"
}
```

登記後就有的能力不用列；只列了這些會被退回。

`GET /v1/custom-clients/<名稱>` 的回覆：

```json
{
  "name": "王媽媽的捷徑", "owner": "王媽媽", "running_version": "<它報的版本>",
  "approval": { "...": "最新一份核可單，還沒有就是 null" },
  "allowed": ["answer_relay", "ask", "confirm", "files", "import.notes", "proactive"],
  "submissions": [{"id": "...", "status": "decided", "decisions": {"location": {"result": "more", "reason": "..."}}}]
}
```

`allowed` 是平台算的「現在能用」，HCA 不要直接信它，要照下一節自己算。

## 核可單與 HCA 該怎麼驗

```json
{
  "type": "cloudyfami.custom-client.approval", "serial": 3,
  "client": "王媽媽的捷徑", "owner": "王媽媽", "version": "<核可的版本>",
  "approved": ["files", "import.notes"],
  "blocked": {"read.family": "資料會同步到開發者的伺服器"},
  "issued_at": 1765263000, "expires_at": 1796799000,
  "by": "Cloudyfami 營運端", "submission": "<申報單 id，事後停用時是 null>",
  "signature": "<base64 的 Ed25519 簽章>"
}
```

- 簽的內容：`b'cloudyfami-approval/v1\0'` 接上除了 `signature` 以外所有欄位的 JSON（鍵排序、不留空白、中文照原字）。
- 驗章：`cloudyfami_portal.custom_clients.verify(approval, operator_public)`。`operator_public` 要用 HCA 自己設定信任的營運端公鑰（和背書用的同一把，`keys trust-operator`），不要用平台隨核可單一起給的。
- 現在能用的能力：`custom_clients.allowed(catalogue, approval, running_version, now)`：基本能力，加上 `approved`（只在 `running_version` 等於 `version`、而且還沒過 `expires_at` 時），再扣掉 `blocked`。`blocked` 裡也可能有基本能力（例如 `ask`），一樣要扣。
- 同一個客戶端以 `serial` 最大的那份為準。事後停用或恢復也是發一份新的。

## 平台擋什麼

平台只看得到誰寄給誰、什麼種類的訊息，所以只擋這兩件事；**第一階段全開（ADR 0043）也照擋**（ADR 0047 決定十二：研究者家要全開，就把能力全部核可）。

| 情況 | 回應 |
|---|---|
| 專屬客戶端和自己那一戶的 HCA 以外的任何人互傳（雙向） | `403`，`code: not_permitted`，`reason: custom_client_not_hca` |
| 傳檔類訊息，但 `files` 還沒核可 | `403`，`reason: capability_not_approved` |
| 傳檔類訊息，但 `files` 被阻擋 | `403`，`reason: capability_blocked` |

另外，專屬客戶端不能替別人的金鑰背書、提出家族紐帶、提出加人申請、登記別的專屬客戶端（`403`），別人也不能找它建立紐帶。

## 營運主控台

「專屬客戶端送審」一區：看申報單、下載程式本體、逐項選核可／阻擋／要補件（阻擋與補件要寫理由，家人看得到），填核可天數後送出；已登記的專屬客戶端可以「停用一項」或「恢復一項」。對應的 API：

- `GET /api/custom-clients`：能力清單、待審的申報單、所有專屬客戶端。
- `GET /api/custom-clients/submissions/<id>`：一份申報單，含程式本體。
- `POST /api/custom-clients/submissions/<id>/decide` `{"decisions": {"<代號>": {"result": "approve|block|more", "reason": "..."}}, "days": 365}`：申報單列的每一項都要給結果。
- `POST /api/custom-clients/<名稱>/amend` `{"block": ["files"], "reason": "..."}` 或 `{"unblock": ["ask"]}`。

## 還沒做、要別的開發線接手的

- **家裡的 HCA 照核可單擋**（hca-agent）：辨認每則請求用到哪一項能力、驗核可單、拒絕時用固定句、記稽核紀錄、量不對時自動降回基本能力。平台只把核可單交出去。
- **哪一種請求算哪一項能力**：現在官方頁面用的 `cloudyfami.hca.*` 請求類型（發問、確認、代問回答）對得上基本能力；匯入、成批讀回、改設定還沒有請求類型。這要 HCA 那邊先定，平台的訊息與加密格式不用改。
- **住戶端頁面的登記畫面與記憶可見範圍切換**：這一張只做平台與營運台；`/home` 還沒有登記專屬客戶端的按鈕。記憶的公開／私有是 HCA 家族記憶那條線的事，平台看不到內容。
- **基地**：專屬客戶端只登記在雲端平台；基地的雲端名冊副本不帶「是不是專屬客戶端」，在基地上不會套用上面的限制。
