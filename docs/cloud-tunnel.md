# 在這台電腦上跑雲端角色，經通道對外

第一階段的平台主機（#90）採用 Cloudflare 的快速通道：轉送服務跑在這台電腦上，`cloudflared` 從這台電腦主動連出到 Cloudflare，換到一個 `https://….trycloudflare.com` 的公開位址。不用註冊帳號，不用開路由器的埠，也不花錢。

**要先知道的三件事：**

- **位址每次啟動都會換。** 重新啟動後，要把新位址告訴各客戶端。
- **這台電腦要一直開著。** 關機或睡眠時，平台就連不上。
- **只有登記過的客戶端能用。** 拿到位址但沒有憑證的人只能打開主控台頁面與健康檢查，其他請求一律被拒（401）。通道本身不登記任何人，要先用下面的 `admin` 登記。憑證只擋住冒名與偷看；內容從 #97 起端對端加密，通道與平台只看到密文。還沒有限制誰能寄給誰（#98），所以仍只在測試時開啟，測完就停。轉送服務需要 `cryptography` 套件；`scripts/cloud-tunnel` 會優先用專案的 `.venv/bin/python`，也可以用環境變數 `PYTHON` 指定。網頁主控台要從 `https://….trycloudflare.com` 打開才能加密收發；不過 Cloudflare 在通道上解開 TLS，主控台頁面也經它送來，它（或控制平台的人）可以換掉頁面讀到原文。要防這一層時改用命令列或 MCP 伺服器。

## 安裝 cloudflared

需要 Cloudflare 官方的 `cloudflared`。這台 Mac 是 macOS 13，Homebrew 已不提供預先編好的版本，所以從官方 GitHub 下載執行檔。以下用 2026.10.7，Intel 版（`cloudflared-darwin-amd64.tgz`，約 22 MB）：

```bash
gh release download 2026.10.7 --repo cloudflare/cloudflared --pattern cloudflared-darwin-amd64.tgz --dir /tmp/cloudflared-dl
```

核對雜湊值，兩行要相同：

```bash
gh release view 2026.10.7 --repo cloudflare/cloudflared --json assets --jq '.assets[]|select(.name=="cloudflared-darwin-amd64.tgz")|.digest'
```

```bash
shasum -a 256 /tmp/cloudflared-dl/cloudflared-darwin-amd64.tgz
```

解壓到使用者目錄：

```bash
mkdir -p ~/.local/opt/cloudflared-2026.10.7 && tar -xzf /tmp/cloudflared-dl/cloudflared-darwin-amd64.tgz -C ~/.local/opt/cloudflared-2026.10.7
```

## 啟動、查狀態、停止

以下在 `cloudyfami-portal` 資料夾執行。`CLOUDFLARED` 指向剛才解壓的執行檔。

```bash
CLOUDFLARED=~/.local/opt/cloudflared-2026.10.7/cloudflared scripts/cloud-tunnel start
```

印出 `portal: https://….trycloudflare.com` 就是公開位址。

Cloudflare 有時會拒絕開新的快速通道（429 Too Many Requests）。`start` 遇到時會在標準錯誤說明原因，等 15、30、60、120 秒各再試一次，五次都失敗才放棄。等待秒數可用 `CLOUDYFAMI_TUNNEL_RETRY_DELAYS="15 30 60 120"` 改。每次失敗的紀錄附加在 `tunnel-failed.log`。

```bash
scripts/cloud-tunnel status
```

`public health check: ok` 代表從網際網路連得到。

## 登記能用平台的人

`admin` 直接作用在雲端資料庫（`$CLOUDYFAMI_PORTAL_DATA/cloud.sqlite3`），平台開著也能做，下一個請求就生效：

```bash
scripts/cloud-tunnel admin add 甲 --role client --customer 王家 > 甲.token
scripts/cloud-tunnel admin add 營運 --role operator > 營運.token
scripts/cloud-tunnel admin list
```

憑證只印這一次，請用安全的方式交給對方，例如當面或加密訊息，不要貼在公開的地方。之後可以 `admin rotate 甲` 換新憑證、`admin disable 甲` 停用。完整說明見[使用說明](usage.md)的「身分與憑證」；基地的登記方式見[基地部署說明](base.md)。

```bash
scripts/cloud-tunnel stop
```

資料、紀錄與程序編號放在 `~/.local/share/cloudyfami-portal/`。可用 `CLOUDYFAMI_PORTAL_DATA` 換位置，`CLOUDYFAMI_PORTAL_PORT` 換本機埠，預設 8790。`scripts/cloud-tunnel logs` 看最後 50 行紀錄。連線紀錄 `access.log` 超過 10 MB 會換成 `access.log.1`；已結束超過 30 天的訊息與檔案傳輸會自動清掉，見 [README](../README.md) 的「清理舊資料」。

## 撤除

1. `scripts/cloud-tunnel stop`，公開位址立即失效。
2. 不再需要時刪掉 `~/.local/opt/cloudflared-2026.10.7`。
3. 不需要保留訊息紀錄時，刪掉 `~/.local/share/cloudyfami-portal/`。

快速通道沒有在 Cloudflare 留下任何設定，所以沒有其他要清的東西。
