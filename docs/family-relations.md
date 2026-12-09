# 查「這個人跟我是什麼關係、他是誰」：`GET /v1/relations`

2026-12-09，依 [ADR 0045](../../docs/adr/0045-cloudyfami-family-structure.md)（家族結構），給 [ADR 0049](../../docs/adr/0049-hca-to-hca-relay-authorization-and-memory.md)（HCA 對 HCA 往來）用。

## 白話

HCA 收到另一戶轉來的話時，要先知道兩件事：

- 寄來的那台 HCA，或原本說話的那個人，跟自己是不是同一戶、同一家族、紐帶家族，還是外人。
- 如果是自己人，他是誰：住哪一戶、家族怎麼稱呼他。

這個介面一次回答這兩件事。它只說**關係**，不說 HCA 可以給什麼資料；那是每一戶自己的權限（ADR 0044）。

## 怎麼呼叫

```
GET /v1/relations?with=<名稱>&with=<名稱>…
Authorization: Bearer <這台裝置的登入碼>
```

- 一次問 1～50 個名稱，每個用一個 `with=`，名稱要做網址編碼。沒有名稱或超過 50 個回 `400`。
- 任何客戶端都能問：人、HCA、家用代理、平台服務。基地與營運者回 `403`。
- 關係是從**問的人**看出去的。HCA 問的就是「這個人跟我這一戶、我這個家族是什麼關係」。
- 第一階段全開（ADR 0043）不影響結果：這裡回的是實際的家族關係，不是放不放行。

Python（`cloudyfami_portal.http_link.PortalClient`）：

```python
client.relations('hca-王家', '王阿公')
# → [{"name": "hca-王家", "relation": "family", ...}, {"name": "王阿公", "relation": "household", ...}]
```

## 回傳

```json
{
  "me": {"name": "hca-王老家", "family": "王家族", "household": "王老家"},
  "relations": [
    {"name": "hca-王家", "relation": "family", "hca": true,
     "family": "王家族", "household": "王家", "title": null, "external": false},
    {"name": "王阿公", "relation": "household", "hca": false,
     "family": "王家族", "household": "王老家", "title": "爸", "external": false},
    {"name": "陳一", "relation": "other", "hca": false},
    {"name": "mrc", "relation": "service", "hca": false},
    {"name": "沒有這個人", "relation": "unknown"}
  ]
}
```

`relations` 的順序和問的順序一樣。`relation` 有七種：

| `relation` | 意思 | 多帶的欄位 |
|---|---|---|
| `self` | 就是自己 | `hca`、`family`、`household`、`title`、`external` |
| `household` | 和自己住同一戶 | 同上 |
| `family` | 同一家族、不同戶 | 同上 |
| `bonded` | 在和自己家族有紐帶的家族裡 | 同上 |
| `other` | 有登記，但不是上面幾種 | 只有 `hca` |
| `service` | 平台服務，例如 MRC，不屬於任何家族 | 只有 `hca`（一律 `false`） |
| `unknown` | 沒有這個客戶端，或已停用；兩種不分 | 沒有 |

欄位：

- `hca`：這個名稱是不是一戶的 HCA。
- `family`：家族代號。`household`：住哪一戶（平台上的 `customer`）。
- `title`：家族怎麼稱呼他，沒設是 `null`。
- `external`：是不是外部代理（ADR 0039 決定二第七條），外部代理只限自己那一戶。

外人（`other`）只回是不是 HCA，不回住哪一戶、屬於哪個家族：那是他家族自己的資料。同一家族與紐帶家族本來就在 `GET /v1/family` 的名冊上看得到這些，所以這裡照樣給。

## 常見的用法

- **這兩戶是不是同家族？** HCA 問對方那台 HCA 的名稱：`family`、`household` 是同家族，`bonded` 是紐帶家族，`other` 是外人。
- **原本說話的人是誰？** 問轉問裡 `origin` 的那個名稱：自己人會拿到他住哪一戶與稱呼，可以核對「他是不是住在寄件 HCA 那一戶」。
- **一次核對寄件 HCA 與原本說話的人：** `?with=<寄件 HCA>&with=<原本說話的人>`。
- 要整份名冊（例如每 5 分鐘更新一次的對照表），照舊用 `GET /v1/family` 或 `GET /v1/me`；這個介面適合收到訊息時當場核對。

## 還沒有的

- **謝絕往來**（ADR 0049 第六節）：平台還沒有謝絕名單，這裡也還不回。等平台做了，會在名冊與這裡一起加上。
- 在基地上問：基地只認得自己登記的客戶端，雲端的客戶端會回 `unknown`。HCA 請問雲端平台。
