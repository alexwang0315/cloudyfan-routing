# 使用說明：兩個終端機視窗完成一次來回

這份說明在一台電腦上開三個終端機視窗：一個跑轉送服務，另外兩個分別當「甲」與「乙」兩個客戶端。照著做完，甲會送一則訊息給乙、拿到回條，乙再回一則給甲，最後互傳一個檔案。

需要 Python 3.12 以上與加密用的 `cryptography` 套件。以下指令都在 `cloudyfami-portal` 資料夾裡執行，每個視窗先 `source .venv/bin/activate`；還沒有 `.venv` 時先照 [README](../README.md) 的「執行」準備一次。

訊息與檔案在甲、乙各自的電腦上加密，平台只轉送密文（見 README 的「端對端加密」）。這些都自動完成，下面的步驟不用另外處理金鑰；想看或核對金鑰，見「金鑰」一節。

## 先登記甲、乙與營運者

平台只認得登記過的客戶端，每個客戶端拿著一組只屬於它的憑證連線。登記直接寫進平台的資料庫檔，服務開著或關著都可以做：

```bash
export PYTHONPATH=src
python3 -m cloudyfami_portal admin add 甲 --role client --customer 王家 --db /tmp/portal-demo.sqlite3 > /tmp/portal-甲.token
python3 -m cloudyfami_portal admin add 乙 --role client --customer 王家 --db /tmp/portal-demo.sqlite3 > /tmp/portal-乙.token
python3 -m cloudyfami_portal admin add 營運 --role operator --db /tmp/portal-demo.sqlite3 > /tmp/portal-營運.token
```

憑證只印這一次，所以直接存進檔案。平台資料庫裡只留憑證的雜湊值，忘了只能換一組新的（見「身分與憑證」）。`--customer 王家` 把甲、乙放在同一戶，同一戶才能直接互傳；不同戶要雙方都同意（見「通訊對象」）。

## 視窗一：啟動轉送服務

```bash
PYTHONPATH=src python3 -m cloudyfami_portal serve --db /tmp/portal-demo.sqlite3 --port 8790
```

看到這一行就代表服務起來了：

```text
Cloudyfami portal relay listening on http://127.0.0.1:8790 (db: /tmp/portal-demo.sqlite3)
```

這個視窗保持開著。按 Ctrl-C 停止。

## 視窗二：當「乙」，開始收聽

```bash
export PYTHONPATH=src CLOUDYFAMI_PORTAL_URL=http://127.0.0.1:8790 CLOUDYFAMI_PORTAL_NAME=乙
export CLOUDYFAMI_PORTAL_TOKEN=$(cat /tmp/portal-乙.token)
python3 -m cloudyfami_portal listen --save-dir /tmp/portal-inbox
```

乙會一直等訊息。收到的文字直接印出，收到的檔案存到 `/tmp/portal-inbox`。第一次執行時，乙會在 `~/.local/state/cloudyfami-portal/keys/` 產生自己的金鑰，並把公鑰登記到平台；甲要先等乙登記過，才寄得出去。

每個指令都要能拿到憑證。這裡用環境變數 `CLOUDYFAMI_PORTAL_TOKEN`；也可以每次加 `--token-file /tmp/portal-乙.token`，或寫進設定檔（見「設定檔」）。

## 視窗三：當「甲」，送出訊息

```bash
export PYTHONPATH=src CLOUDYFAMI_PORTAL_URL=http://127.0.0.1:8790 CLOUDYFAMI_PORTAL_NAME=甲
export CLOUDYFAMI_PORTAL_TOKEN=$(cat /tmp/portal-甲.token)
python3 -m cloudyfami_portal send 乙 你好
```

甲會等乙的回條，最多 10 秒。成功時印出：

```text
<訊息代號> → 乙（6 位元組）：acked
```

同時視窗二會印出：

```text
<時間> 甲 [text] <代號前 8 碼> 你好
```

## 反過來：乙回訊息給甲

在視窗二按 Ctrl-C 停止收聽，改送一則：

```bash
python3 -m cloudyfami_portal send 甲 收到了 --wait-ack 0
```

`--wait-ack 0` 表示不等回條，送進平台就結束，因為甲現在沒有在收聽。

回到視窗三，讓甲收一則就結束：

```bash
python3 -m cloudyfami_portal listen --count 1
```

甲會印出乙的「收到了」。甲沒在線時，這則訊息一直在平台排隊，所以先送後收也不會遺失。

## 傳檔案

視窗二重新開始收聽（指令同上），然後在視窗三：

```bash
python3 -m cloudyfami_portal send-file 乙 /etc/hosts
```

視窗二會印出存檔位置，例如 `/tmp/portal-inbox/hosts`。檔案逐塊加密後上傳；乙逐塊核對、解密、再核對原文雜湊值，不一致不會存檔。平台上看不到檔名。

## 查紀錄

```bash
python3 -m cloudyfami_portal status <訊息代號>
CLOUDYFAMI_PORTAL_TOKEN=$(cat /tmp/portal-營運.token) python3 -m cloudyfami_portal log --name 營運
```

`status` 顯示一則訊息的完整歷程，只查得到自己送出或收到的訊息。`log` 列出所有訊息的每一次狀態變化與檔案傳輸統計，`clients` 列出平台見過的客戶端；這兩個看得到所有人的往來，所以只有營運者的憑證能用，客戶端的憑證會被拒（403）。

## 把訊息交給自己的程式

`listen --exec` 會對每則訊息執行一個指令。訊息內容從標準輸入給，另外設好四個環境變數：

| 變數 | 內容 |
|---|---|
| `CLOUDYFAMI_MESSAGE_ID` | 訊息代號 |
| `CLOUDYFAMI_SENDER` | 寄件客戶端 |
| `CLOUDYFAMI_KIND` | `text`、`signal`、`file` 或 `transfer` |
| `CLOUDYFAMI_FILE` | 收到檔案時的存檔路徑，否則是空字串 |

```bash
python3 -m cloudyfami_portal listen --exec 'echo "$CLOUDYFAMI_SENDER 說：$(cat)" >> /tmp/portal-messages.txt'
```

指令結束碼是 0 才會回條。不是 0 的話訊息不回條，平台逾時後會再交一次，所以處理失敗不會讓訊息消失。第一階段不限制這個指令能做什麼。

**處理程式要回覆時，用 `--reply-to`。** 處理失敗時訊息會被再交一次，處理程式就會再跑一次。如果它在失敗前已經送出回覆，重跑會再送一份。`--reply-to` 讓回覆的訊息代號由它回覆的那則訊息決定，重跑時平台認出是同一則回覆，只保留第一份：

```bash
python3 -m cloudyfami_portal listen --exec 'python3 -m cloudyfami_portal send "$CLOUDYFAMI_SENDER" "收到：$(cat)" --reply-to "$CLOUDYFAMI_MESSAGE_ID" --wait-ack 0'
```

這是 2026-11-30 跨網路實測發現的：Scout 剛接回網路時查不到網域名稱，一個處理程式在回覆送出後失敗，重跑時又回覆了一次。

## 網頁主控台

主控台在瀏覽器裡加密與解密，平台存下與轉送的只有密文。主控台頁面有兩種打開方式，差別在頁面的程式碼是誰給的：

| 打開方式 | 頁面從哪裡來 | 防得住平台本身嗎 |
|---|---|---|
| 在自己電腦上跑 `console`，打開 `http://127.0.0.1:8791/`（建議） | 這台電腦安裝的程式裡附的那份 | 防得住：平台只回答它的請求，改不到頁面的程式碼 |
| 直接打開平台的網址（例如 `https://…/`） | 平台 | 防不住：控制平台、或在中間解開 TLS 的通道的人，可以送一份改過的頁面，讀到你打的原文或換掉記下的對方公鑰 |

在自己電腦上跑（#107）：

```bash
python3 -m cloudyfami_portal console --platform https://平台的網址
```

然後用同一台電腦的瀏覽器打開它印出的網址（預設 `http://127.0.0.1:8791/`）。頁面是安裝在這台電腦上的那份，只多一行告訴它平台在哪；它只能連到 `--platform` 那個平台（同一個來源），連不到別的網站（頁面帶 Content-Security-Policy）。這要建立在兩件事上：這台電腦本身可信，而且程式是從可信的地方安裝的，不是從同一個平台或通道下載的。平台允許 `127.0.0.1`、`localhost` 來的頁面跨站呼叫它（CORS），但每個請求仍要帶你的憑證，所以別的網站不能借你的瀏覽器冒用你。要讓其他來源（例如日後另一個獨立網域的靜態頁）的頁面也能呼叫，營運者在 `serve` 加 `--console-origin https://那個網域`。

兩種打開方式是不同的網站，各自在瀏覽器裡存自己的金鑰：同一個名稱換一種方式打開，等於換了一把金鑰，對方會看到你的金鑰變了。請固定用一種，或兩種各登記一個名稱。本機主控台也一樣：`127.0.0.1` 和 `localhost` 算不同網站，換 `--port` 也是，所以請固定用它印出的那個網址。本機主控台換連另一個平台時（例如正式實例與研究實例），金鑰、記下的對方公鑰、憑證都按平台分開存，不會把一個平台的憑證送到另一個平台。

**手機上：** 目前手機沒辦法跑本機的 `console`，只能打開平台的網址，也就是上表第二種，防不住平台本身。要在手機上也防得住，需要把頁面放在平台以外、手機連得到的地方，例如另一個獨立網域的靜態頁，這要另外決定主機與費用（#106）。在那之前，涉及照護資料或要防平台時，請用電腦上的 `console`、命令列或 MCP 伺服器。

**為什麼不在平台的頁面上加「子資源完整性」：** 子資源完整性只能檢查頁面載入的其他檔案，不能檢查頁面本身；頁面是平台給的，平台改頁面時也會一起改掉檢查碼。所以這條路防不住平台本身，沒有採用。

兩種方式都要用到瀏覽器的 WebCrypto，所以有兩個條件：網址要是安全連線（`https://`，或在本機用 `localhost`、`127.0.0.1`），瀏覽器要支援 X25519（Chrome 133、Safari 17、Firefox 130 或更新）。不符合時，主控台會直接寫出原因並停用收發，不會改用明文；營運者的總覽照常可用。用區域網路位址（例如 `http://192.168.x.x:8790/`）打開就屬於不安全連線。

主控台是自己的一個客戶端身分：每台裝置、每個名稱一把金鑰，在瀏覽器裡產生，私鑰不能匯出，存在這個網站的 IndexedDB。所以請替主控台另外登記一個名稱，不要和命令列或 MCP 共用；清除網站資料等於換一把新金鑰，對方會看到你的金鑰變了。

1. 在「我的名稱與憑證」填你在平台上的客戶端名稱（例如「家人」）與營運者發給你的憑證。憑證存在這個瀏覽器的 localStorage，重開頁面不用重填；清空欄位就會忘掉（使用者 2026-12-02 決定，測試期間靠手機鎖屏保護）。憑證不對、已換新或已停用時，畫面會寫「平台不認得這個憑證」（401）；做沒有權限的事時寫「這個身分沒有權限」（403）。
2. 按「開始收件」，主控台先把公鑰登記到平台，之後送給這個名稱的訊息會解密後出現在收件匣；勾著「收到後自動回條」時，看到就回條。檔案要按「下載」，逐塊解密並核對雜湊值後才回條。打不開或寄件人金鑰對不上的訊息標成「已拒收」並寫出原因，內容不顯示，也不回條：平台會再投遞幾次，最後狀態變成 `failed`，寄件人看得到。
   同一區會顯示「我的金鑰指紋」。對方換了金鑰時，送出會被擋下並寫出新舊指紋；請對方當面或打電話唸出指紋，在「信任對方的新金鑰」旁邊填對方名稱與這組指紋再按。指紋和平台給的金鑰對不上時不會接受。記下的對方公鑰存在這個瀏覽器的 localStorage。
3. 「送出」可以傳文字、短訊號或檔案（瀏覽器端一次最多 200 MB）。按收件匣訊息上的「回覆」會自動填好收件者與原訊息代號，同一則只會回一次。
4. 「通訊對象」列出你屬於哪一戶、能和誰互傳與原因（同一戶、雙方都同意、平台服務），以及對方已同意、等你同意的（按「同意」），和你已同意、等對方的。在上方填對方名稱按「同意和對方互傳」就是給出同意；雙方都同意或你單方同意的對象旁邊有「收回同意」，按下會先問你確定。送出時的收件者欄位會提示這裡能互傳的對象。送給沒有通訊許可的人時，送出區會寫「沒有通訊許可：」與原因，例如還沒同意的是誰。
5. 「問 MRC／Scout」把問題交給算力端（見 [compute.md](compute.md)）：選問 MRC（由它挑模型）或直接問 Scout 本機模型，可選模型偏好、這一題的費用上限（預設 0.05，夠雲端模型回答；填 0 只用免費模型）與「照護資料」（只能在家裡算）。回答、用了哪個模型、花費與秒數會列在區塊下方；同時在收件時，回答也只出現在這裡，不進收件匣。問題送出後重新載入頁面，舊頁面已領走的回答要等平台逾時（預設 60 秒）重新交付才會出現。
6. 「MRC 設定」按「讀取」向 MRC 要目前設定：付費總額度、已花費、是否允許雲端模型、等 Scout 本機模型的秒數、各模型開關。只有 MRC 的管理者（預設「營運」「家人」）能改；按「儲存」只送出有改動的欄位，MRC 收到立即生效。格式由 MRC 定義（`cloudyfami.mrc.settings.request`／`cloudyfami.mrc.settings` v1），請求與回覆和其他訊息一樣端對端加密，主控台只接受 `mrc` 本身封裝、而且對應這次請求的回覆；MRC 那一端因此也要用帶金鑰的客戶端收發。金鑰不經主控台。
7. 下方可用代號查自己送出或收到的一則訊息的歷程。「誰在線上」「傳送紀錄」「檔案傳輸」只在填營運者憑證時顯示，客戶端憑證會看到「只有營運者的憑證看得到」。

主控台只用平台原本的 HTTP 介面，和命令列、MCP 伺服器是對等的客戶端，互傳的訊息與檔案兩邊都解得開。它記得的「已回條訊息」存在瀏覽器裡，換瀏覽器或清除網站資料就會忘記。

## 設定檔

每次都打 `--url` 與 `--name` 太麻煩時，可以寫一個設定檔 `~/.config/cloudyfami-portal/client.toml`：

```toml
url = "http://127.0.0.1:8790"
name = "甲"
token = "cfp_..."
```

網址與名稱的優先順序是指令參數，其次環境變數 `CLOUDYFAMI_PORTAL_URL`、`CLOUDYFAMI_PORTAL_NAME`，最後是設定檔。憑證依序找環境變數 `CLOUDYFAMI_PORTAL_TOKEN`、`--token-file` 指定的檔案、設定檔的 `token`。刻意沒有 `--token` 參數，因為指令參數會出現在 `ps` 裡，同一台電腦的其他使用者看得到。設定檔裡有憑證時，記得把檔案權限設成只有自己能讀（`chmod 600`）。設定檔也可以用 `--config` 或 `CLOUDYFAMI_PORTAL_CONFIG` 指定別的位置。

## 身分與憑證

憑證由營運者用 `admin` 管理，直接作用在平台的資料庫檔（`--db` 與 `serve` 用的同一個）。改了之後，平台的下一個請求就照新的規則判斷，不必重開。

| 指令 | 作用 |
|---|---|
| `admin add 名稱 --role client\|base\|operator` | 登記一個身分，把憑證印一次 |
| `admin add 名稱 --role client --home 基地名稱` | 登記住在某個基地的客戶端；由那個基地代為收發，它沒有自己的憑證（見[基地部署說明](base.md)） |
| `admin add 名稱 --role client --customer 戶名` | 登記客戶端時一起指定它屬於哪一戶；同一戶隨時能互傳。另可加 `--external`（不是 Cloudyfami 自己跑的代理，不能跨戶）或 `--service`（Cloudyfami 的平台服務，例如 `mrc`，誰都能找） |
| `admin set 名稱 --customer 戶名`、`--external`／`--no-external`、`--service`／`--no-service` | 改已登記客戶端的戶或標記；沒給的項目不變 |
| `admin consents` | 列出誰同意和誰互傳；雙方都同意的會註明 |
| `admin rotate 名稱` | 換一組新憑證，舊的立刻失效。名稱不變，所以之前的訊息、回條與歷程都還在 |
| `admin disable 名稱`、`admin enable 名稱` | 停用後這個身分的所有請求都被拒；啟用後恢復，憑證不變 |
| `admin list` | 列出所有身分、角色、屬於哪一戶與標記，不顯示憑證。有「還沒分戶」的客戶端時另外提醒：它們只能和雙方都同意的對象、平台服務互傳 |

`serve` 啟動時如果還沒有任何人登記，會先印一行警告：這時除了健康檢查與主控台頁面，所有請求都會被拒。

## 通訊對象

同一戶的客戶端隨時能互傳；不同戶要雙方都同意（像加好友），任一方收回就停止；平台服務（例如 `mrc`）誰都能找。規則的完整說明見 README 的「通訊許可」。

| 指令 | 作用 |
|---|---|
| `contacts list` | 印出你屬於哪一戶、能和誰互傳與原因，以及誰已同意、等你同意，你已同意、等誰同意 |
| `contacts add 對方` | 同意和對方互傳，並印出兩邊現在的關係，例如「你已同意，等對方也同意後就能互傳」 |
| `contacts remove 對方` | 收回同意，之後雙方都不能再互傳 |

加 `--json` 印出平台的原始回覆。送給沒有通訊許可的人時，`send`、`send-file` 會失敗（結束碼 2），並印出平台的白話原因，例如「甲 和 丙 不同戶，要雙方都同意才能互傳；還沒同意的是 丙」。

## 金鑰

金鑰和憑證是兩回事：憑證讓平台認得你，由營運者發；金鑰讓對方確認訊息是你封的、只有對方打得開，由你自己的裝置產生，平台只存公鑰。

| 指令 | 作用 |
|---|---|
| `keys init` | 沒有金鑰就產生一把，並把公鑰登記到平台。`send`、`send-file`、`listen`、`mcp`、`ask` 第一次用時會自動做 |
| `keys show` | 印出自己的金鑰指紋（32 個十六進位字元，四個一組），給對方當面或電話核對；不用連平台 |
| `keys peers` | 列出記下的對方指紋 |
| `keys trust 對方 指紋` | 接受對方目前登記的新金鑰，但只在它的指紋和你填的一致時才接受。指紋要請對方用 `keys show` 印出來、當面或電話唸給你，不要抄平台或錯誤訊息裡的；空格可省略 |
| `keys rotate` | 換一把新金鑰並登記。舊的留 14 天，換之前寄來的訊息照樣打得開；對方要重新 `keys trust` 你 |

金鑰放在 `--state-dir`（或 `CLOUDYFAMI_PORTAL_STATE_DIR`，預設 `~/.local/state/cloudyfami-portal`）底下的 `keys/`。同一個名稱只在一台裝置上用；換電腦時，等於換一把新金鑰。

對方的金鑰變了時，`send` 會失敗並寫出新舊指紋與 `keys trust 對方 指紋` 的用法；同時對方寄來的訊息會被拒收：不交給你，也不回條。平台會在回條逾時後重新投遞，確認並執行 `keys trust` 之後，下一次投遞就能打開；投遞次數用完（預設 5 次，每次間隔 60 秒）就變成 `failed`，所以核對要盡快。

## 斷線時會怎樣

`listen` 連不上平台時不會結束，而是隔一段時間再試，間隔從 0.5 秒逐步拉長到 10 秒，並在標準錯誤印出原因。平台恢復後會接著領取還沒收到的訊息。收過並回條的訊息不會再出現；回條在斷線時沒送出去的，平台會再交一次，`listen` 會直接補回條，不會重複印出。回條過的訊息代號記在 `~/.local/state/cloudyfami-portal/acked-<名稱>.txt`，所以 `listen` 重開後也一樣不會重複。要換位置用 `--state-dir` 或環境變數 `CLOUDYFAMI_PORTAL_STATE_DIR`。

傳檔時斷線，已下載的部分留在 `<檔名>.part`。平台重新投遞後，`listen` 會核對這些部分，從斷掉的地方接著下載。
