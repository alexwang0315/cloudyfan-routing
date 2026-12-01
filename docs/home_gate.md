# 家中權限閘（給 HCA 開發線）

HCA 要把任何東西送出家門，都先經過這道門（#100，ADR 0039 決定二第二、四、六、七、十條）。它在家中執行，不依賴平台：平台斷線時照樣判斷，平台也看不到它的授權表。程式在 `src/cloudyfami_portal/home_gate.py`，HCA 替身（`examples/hca_stub.py`）是完整的接法範例。

## 三件事分清楚

- **HCA 的模型只提出意圖。** 模型說「我想把這則回給某人」，就到此為止。資料類別由產生這份資料的確定性程式決定（摘要產生器、設備監看），不能從模型的輸出讀出來。
- **放不放行由權限閘決定。** 它對照分享授權表，檢查收件者、類別、用途、期限，以及這則資料涉及的成員是否都同意了。每次判斷都寫進稽核紀錄，不論放行或拒絕。
- **進來的訊息只是資料。** 處理外來訊息的程式只拿得到 `Inbound`，上面只有四件事可做：另存、問本人、經權限閘回覆、處理撤銷時的刪除要求。它碰不到設備、通知、生活基準或授權，所以任何訊息都不可能讓 HCA 做這些事。

## 資料與授權

| 東西 | 內容 |
|---|---|
| 成員（`set_member`） | 這一戶已記錄的成員，以及他能不能自己同意。長輩無法自己同意時記成「不能自己同意」；代為同意的規則訂定前，任何授權都不能涵蓋他 |
| 分享授權（`grant`） | 一個收件客戶端、一個資料類別、一個用途、一個到期時間，以及它涵蓋哪些成員（`subjects`）、由誰當場同意（`consented_by`）。涵蓋的每一位都要在同意的人裡面，也都要能自己同意 |
| 意圖（`Intent`） | 收件者、類別、用途、涉及哪些成員（`about`）、內容、來源（感測、人的陳述、HCA 推測）。`about` 是空集合表示與任何人無關（例如設備狀態）；`None` 表示無法歸屬到人，算涉及全戶 |
| 稽核紀錄（`audit`） | 每一筆：時間、事件（`granted`、`allowed`、`refused`、`sent`、`revoked`、`recall_requested`、`recall_honoured`、`recall_confirmed`、`cannot_recall`、`recall_pending`）、收件者、類別、用途、涉及的成員、拒絕原因、授權編號、訊息代號。不記內容 |
| 外來訊息（`foreign_messages`） | 別的客戶端傳來的內容，另存一處，不併入本戶的手冊、生活基準或長期記憶 |
| 給本人的提問（`owner_questions`） | HCA 不能自己處理的請求。同一件事（同一個寄件者、同一種請求）只問一次 |

## 放行規則

`decide(intent, grants, members, now)` 是整套規則，是純函式。它依序篩選授權，第一個沒有任何授權通過的條件就是拒絕原因：

1. 收件者相同，否則 `no_grant`。
2. 類別相同，否則 `category_not_granted`。
3. 用途相同，否則 `purpose_not_granted`。
4. 沒有撤銷，否則 `revoked`。
5. 還沒到期，否則 `expired`。
6. 意圖涉及的成員都在授權涵蓋範圍內，而且涵蓋的每一位現在仍能自己同意，否則 `not_everyone_consented`。成員事後被改成「不能自己同意」，涵蓋他的授權從那一刻起失效。

HCA 送出的任何類別都要有授權，包括「一般訊息」。這是 Claude 依「技術決定自己做」定的最嚴讀法：規則要求 HCA 對外只送有授權的內容，一般訊息也可能透露作息。

## 接法

```python
from cloudyfami_portal.home_gate import HomeGate, Intent
from cloudyfami_portal.envelope import Category, Source

gate = HomeGate('home-gate.sqlite3', version='hca/0.3')   # version 會寫進每則訊息的來源標示

# 送出：只經過權限閘
decision, sent = gate.send(client, Intent('hca-李家', Category.EVENT_SUMMARY, '家人關心', None, text, Source.INFERRED))

# 收件：處理程式只拿得到 inbound
inbound = gate.inbound(client)
def handle(envelope):
    if inbound.handle_recall(envelope):
        return
    inbound.store(envelope)
    ...  # 決定要不要回答：inbound.answer(envelope, intent)；不能做的事：inbound.ask_owner(key, sender, text)

# 定期：把撤銷後的刪除要求送出去
gate.send_recalls(client)
```

放行時，權限閘用意圖的類別與來源、送出當下的時間與 `version` 組成標示（#99），和內容一起加密送出。

## 撤銷

- `revoke(grant_id)` 之後立刻不再放行。
- 下一次 `send_recalls` 時：收件者在公鑰目錄上是 HCA，就送一則刪除要求（`cloudyfami.recall.request`，類別一般訊息、來源人的陳述）。對方的 `Inbound.handle_recall` 刪掉從這一戶收到、這個類別的外來訊息，回報刪了幾則（`cloudyfami.recall.report`，來源記成感測，表示是系統自己記錄到的事實）。回報到了，授權的 `recall` 變成 `confirmed`。
- 收件者不是 HCA（外部代理、家人的手機）：只記一筆 `cannot_recall`，因為送出的資料收不回來。建立這類授權時，要先讓本人知道這一點。
- 連不上平台時記 `recall_pending`，下一次再試。
- 刪除要求只會刪「這個寄件者送來的」外來訊息，所以別人無法藉此刪掉第三方的資料。

## 本人怎麼管理

```bash
cloudyfami-portal home member 王一 --db home-gate.sqlite3
cloudyfami-portal home member 王奶奶 --cannot-consent --db home-gate.sqlite3
cloudyfami-portal home grant hca-李家 --category event_summary --purpose 家人關心 --days 30 --consent 王一 --db home-gate.sqlite3
cloudyfami-portal home grants --db home-gate.sqlite3
cloudyfami-portal home revoke 1 --db home-gate.sqlite3
cloudyfami-portal home audit --db home-gate.sqlite3
cloudyfami-portal home questions --db home-gate.sqlite3
```

`--consent` 列出這次當場同意的成員；`--subject` 列出授權涵蓋的成員，預設就是同意的人。命令列只是研究階段的管理方式，真正的「本人當次同意」畫面由 HCA 線另外做。

## 還沒做的

- 長輩無法自己同意時由誰代為同意：規則未定，程式一律不讓授權涵蓋這樣的成員。
- 外來訊息與稽核紀錄的保存期限：#101。
- 替身判斷「要求動作」與「要 Q46 資料」用的是關鍵字表，只是範例；真正的 HCA 要自己判斷，但無論怎麼判斷，能做的事都只有 `Inbound` 上那四件。
