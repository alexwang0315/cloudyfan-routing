# 家中權限閘（給 HCA 開發線）

HCA 要把任何東西送出家門，都先經過這道門（#100，ADR 0039 決定二第二、四、六、七、十條）。它在家中執行，不依賴平台：平台斷線時照樣判斷，平台也看不到它的授權表。程式在 `src/cloudyfami_portal/home_gate.py`，HCA 替身（`examples/hca_stub.py`）是完整的接法範例。

## 三件事分清楚

- **HCA 的模型只提出意圖。** 模型說「我想把這則回給某人」，就到此為止。資料類別由產生這份資料的確定性程式決定（摘要產生器、設備監看），不能從模型的輸出讀出來。
- **放不放行由權限閘決定。** 它對照分享授權表，檢查收件者、類別、用途、期限，以及這則資料涉及的成員是否都同意了。每次判斷都寫進稽核紀錄，不論放行或拒絕。
- **進來的訊息只是資料。** 處理外來訊息的程式只拿得到 `Inbound`，上面只有四件事可做：另存、問本人、經權限閘回覆、處理撤銷時的刪除要求。

## 三個物件，各拿各的

| 物件 | 誰拿 | 能做什麼 |
|---|---|---|
| `HomeGate` | 只有本人用的工具（`cloudyfami-portal home`，日後 HCA 的同意畫面） | 記錄成員、建立與撤銷授權、看稽核紀錄、外來訊息與提問 |
| `HcaGate`（`HcaGate.open(path, client, version=…)`） | HCA 程式 | 把意圖交給權限閘送出、送撤銷後的刪除要求、把進來的訊息交給 `inbound`。**沒有**建立授權、撤銷或改成員的方法 |
| `Inbound`（`HcaGate.inbound`） | 處理外來訊息的那段程式 | 另存、問本人、經權限閘回覆、處理刪除要求。碰不到設備、通知、生活基準或授權 |

所以接法是：HCA 程式啟動時用 `HcaGate.open` 只開出 `HcaGate`，從頭到尾不建立 `HomeGate`；處理外來訊息的函式只收 `inbound`（替身的 `handle(inbound, envelope)` 就是這樣）。HCA 給模型用的工具也只能包裝 `HcaGate` 上的方法。

**這條界線管的是程式裡有哪些路，不是作業系統權限。** HCA 程式和本人的工具開的是同一個資料庫檔；寫壞的 HCA 程式仍可能自己開一個 `HomeGate`。要做到連 HCA 程式都改不了授權，得讓授權表由另一個系統帳號擁有、HCA 只能讀，這留給 HCA 線部署時處理。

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

**唯一的例外是撤銷用的兩種協定訊息：** 刪除要求與刪除回報不經分享授權就送出。它們的內容固定（類別、要求編號、刪了幾則），不帶照護資料，每一則都寫進稽核紀錄。

**要知道的副作用：**
- 某位成員被改成「不能自己同意」後，所有涵蓋他的授權都失效，連與任何人無關的設備狀態也一起停。方向是安全的；要恢復，得建立不涵蓋他的新授權。
- 授權建立後才記錄的新成員，不在舊授權的涵蓋範圍內，所以無法歸屬到人的資料（算涉及全戶）會被擋，直到有涵蓋全戶的新授權。
- 授權期限最長 3650 天，不能設成永不到期。到期用系統時鐘判斷。

## 接法

```python
from cloudyfami_portal.home_gate import HcaGate, Intent, quote   # version 會寫進每則訊息的來源標示
from cloudyfami_portal.envelope import Category, Source

hca = HcaGate.open('home-gate.sqlite3', client, version='hca/0.3')   # HCA 程式只開這個

# 送出：只經過權限閘。用途要和授權上寫的一字不差
decision, sent = hca.send(Intent('hca-李家', Category.EVENT_SUMMARY, '家人關心', None, text, Source.INFERRED))

# 收件：處理程式只拿得到 inbound
def handle(inbound, envelope):
    if inbound.handle_recall(envelope):
        return
    inbound.store(envelope)
    ...  # 決定要不要回答：inbound.answer(envelope, intent)；不能做的事：inbound.ask_owner(key, sender, text)

# 定期：把撤銷後的刪除要求送出去（替身每一輪收件後做一次）
hca.send_recalls()
```

放行時，權限閘用意圖的類別與來源、送出當下的時間與 `version` 組成標示（#99），和內容一起加密送出。

## 第一階段全開（ADR 0043）

第一階段是技術驗證，研究環境裡不需要分享授權。HCA 程式開權限閘時加 `phase_one_open=True`（`HcaGate.open(..., phase_one_open=True)` 或 `HomeGate.for_hca(client, phase_one_open=True)`），每個意圖都放行，稽核照記一筆 `allowed`，細節寫「第一階段全開，不需要分享授權（ADR 0043）」。撤銷與刪除要求照舊運作。

- 預設是關的；關著時規則照下文。
- 這個設定在家中、由 HCA 程式啟動時決定，不看平台的第一階段全開（#129）：權限閘斷網時也要能判斷。
- 平台的憑證與加密照舊，見 ADR 0043。

## 撤銷

- `revoke(grant_id)` 之後立刻不再放行，授權的 `recall` 變成 `pending`。
- 下一次 `send_recalls` 時：收件者在公鑰目錄上是 HCA，就送一則刪除要求（`cloudyfami.recall.request`，類別一般訊息、來源人的陳述），`recall` 變成 `requested`。
- 對方的 `Inbound.handle_recall` 刪掉從這一戶收到、這個類別的外來訊息，並記下這則要求的編號與刪除數量（同一個交易），再回報（`cloudyfami.recall.report`，帶要求編號與刪了幾則；來源記成感測，表示是系統自己記錄到的事實）。同一則要求重送，回報的是第一次的數量。
- 回報要對得上當初那則要求的編號、寄件者與類別，`recall` 才變成 `confirmed`；不請自來或欄位不合格的回報一律不理。
- 撤銷前送出、但在刪除之後才到的訊息，對方不會再存，稽核記一筆 `foreign_dropped`。比對的是寄件者自己寫上的時間：寫的時間不晚於刪除要求的（同一秒也算），一律不存。寄件端時鐘若往回調，之後的新訊息也可能被丟，稽核看得到。處理程式要看 `store` 的回傳值，沒存下來的就不要再用。
- 收件者不是 HCA（外部代理、家人的手機）：只記一筆 `cannot_recall`，因為送出的資料收不回來。建立這類授權時，要先讓本人知道這一點。
- 送不出去時：
  - 連不上平台，記一次 `recall_pending`，這一輪先停，下一輪再試。
  - 兩戶已經不能互傳（通訊許可收回了）：記一次 `recall_not_permitted`，並問本人一次。狀態維持 `pending`，恢復互傳後下一輪會自動送出。
  - 其他錯誤（例如對方換了金鑰還沒確認、平台回了看不懂的內容），每一筆授權每種錯誤只記一次 `recall_pending`，接著處理下一筆，下一輪再試。HCA 替身不會因此停下來。
- **要和某戶斷絕往來時，順序很重要：** 先撤銷授權，等 `home grants` 裡這筆的 `recall` 變成 `requested` 或 `confirmed`，再用 `contacts remove` 收回通訊許可。先收回許可，刪除要求就送不出去；送出後、對方回報前收回，回報也回不來，狀態會停在 `requested`。
- 刪除範圍是「這個寄件者送來、這個類別」的全部外來訊息，不分用途：同一個收件者、同一個類別若還有別的用途的授權，那部分也會被刪。寧可多刪，不留。
- 刪除要求只會刪「這個寄件者送來的」外來訊息，所以別人無法藉此刪掉第三方的資料。
- 授權自然到期不會送刪除要求；規則只要求撤銷時刪除。

## 本人怎麼管理

```bash
cloudyfami-portal home member 王一 --db home-gate.sqlite3
cloudyfami-portal home member 王奶奶 --cannot-consent --db home-gate.sqlite3
cloudyfami-portal home grant hca-李家 --category event_summary --purpose 家人關心 --days 30 --consent 王一 --db home-gate.sqlite3
cloudyfami-portal home grants --db home-gate.sqlite3
cloudyfami-portal home revoke 1 --db home-gate.sqlite3
cloudyfami-portal home audit --db home-gate.sqlite3
cloudyfami-portal home questions --db home-gate.sqlite3
cloudyfami-portal home answered 3 --db home-gate.sqlite3
```

`--consent` 列出這次當場同意的成員；`--subject` 列出授權涵蓋的成員，預設就是同意的人。命令列只是研究階段的管理方式，真正的「本人當次同意」畫面由 HCA 線另外做。

給本人的提問：同一件事（同一個寄件者、同一種請求）在本人處理前只問一次；`home answered` 標成已處理後，同一件事可以再問。引用對方的原文要先經過 `quote`：換成一行、去掉控制字元、最多 200 字，所以對方不能在 `home questions` 的輸出裡偽造一行，也不會把 HCA 自己的說明擠掉。整則提問最多 1,000 字。HCA 替身用的用途是「回覆提問」，要讓替身回答，授權的用途要寫這四個字。

## 還沒做的

- 長輩無法自己同意時由誰代為同意：規則未定，程式一律不讓授權涵蓋這樣的成員。
- 外來訊息與稽核紀錄的保存期限：#101。
- 替身判斷「要求動作」與「要 Q46 資料」用的是關鍵字表，只是範例；真正的 HCA 要自己判斷，但無論怎麼判斷，能做的事都只有 `Inbound` 上那四件。
- 權限閘的資料庫有版本號；打開舊版的檔案會明確報錯，不會自動轉換。研究階段請改用新的檔案。
