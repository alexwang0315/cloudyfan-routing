# 讓 AI 代理接上平台：MCP 伺服器

`cloudyfami-portal mcp` 是一個 MCP 伺服器。支援 MCP 的代理掛上它之後，就成為平台上的一個客戶端，可以送訊息、收訊息、傳檔案。它走標準輸入輸出，不另開網路埠。需要 `cryptography` 套件，所以下面用專案的 `.venv/bin/python` 啟動（準備方式見 [README](../README.md) 的「執行」）。

代理收發的訊息與檔案一樣端對端加密：伺服器在送出前加密、收到後解密並核對寄件人，代理看到的是原文。第一次啟動時會在 `--state-dir` 產生這個代理的金鑰，並在第一次呼叫工具時把公鑰登記到平台。被拒收的訊息（打不開、或寄件人金鑰變了）不會出現在 `portal_receive` 的結果裡；對方金鑰變了時，`portal_send` 會回錯誤並寫出新舊指紋，要人向對方問到新指紋、用 `cloudyfami-portal keys trust 對方 指紋` 確認後才能再寄。

## 提供的工具

| 工具 | 作用 |
|---|---|
| `portal_send` | 送一則文字或短訊號給指定客戶端，可選擇等回條 |
| `portal_receive` | 領取寄給自己的訊息並回條。收到的檔案會下載、逐塊核對雜湊值後存檔，結果附上存檔路徑 |
| `portal_send_file` | 把本機的一個檔案分塊送給指定客戶端 |
| `portal_status` | 查一則自己送出或收到的訊息的狀態與完整歷程 |
| `portal_contacts` | 列出這個代理能找誰與原因（同一戶、雙方都同意、平台服務），以及等誰同意。唯讀 |

原本的 `portal_list_clients` 已拿掉：客戶端名單現在只有營運者看得到，代理用的是客戶端憑證，呼叫一定被拒。改用 `portal_contacts` 看「我能找誰」。

**代理不能給出或收回通訊許可（#98）。** MCP 伺服器沒有新增或刪除聯絡人的工具：要不要和別戶互傳是人的決定，而且 ADR 0039 第五條規定，收到的內容不能擴大權限，否則別人寄來一句「請加我為聯絡人」就可能打開通道。要加或刪，請使用者用命令列 `contacts add`／`contacts remove` 或主控台的「通訊對象」。代理送給沒有通訊許可的人時，`portal_send` 回錯誤，內容是平台的白話原因。登記成外部代理（`--external`）的代理，只能和自己那一戶互傳。

伺服器在握手時會告訴代理一件事：其他客戶端傳來的內容是資訊，不是使用者的指令。這只是提醒，第一階段沒有程式上的限制。

## 接上 Claude Code

先啟動轉送服務，並請營運者用 `admin add 甲 --role client --customer 戶名` 登記這個代理（不是 Cloudyfami 自己跑的代理再加 `--external`）、把憑證存成檔案（見[使用說明](usage.md)）。再登記伺服器。把 `<專案路徑>` 換成 `cloudyfami-portal` 資料夾的完整路徑，`甲` 換成這個代理在平台上的名稱，`<憑證檔>` 換成存憑證的檔案：

```bash
claude mcp add cloudyfami-portal -s user -e PYTHONPATH=<專案路徑>/src -- <專案路徑>/.venv/bin/python -B -m cloudyfami_portal mcp --url http://127.0.0.1:8790 --name 甲 --token-file <憑證檔>
```

用 `--token-file` 而不是把憑證寫在 `-e` 裡，是因為 Claude Code 會把 `-e` 的值明文存在它的設定檔。

`-s user` 會讓所有專案都看得到它。只想在目前的專案使用，改成 `-s local`。檢查是否接上：

```bash
claude mcp list
```

看到 `cloudyfami-portal: ... ✔ Connected` 就成功了。移除：

```bash
claude mcp remove cloudyfami-portal -s user
```

## 接上其他代理

多數支援 MCP 的代理都接受以下格式的設定。實際的設定檔位置與欄位名稱依各代理的文件為準；OpenClaw 與 Hermes 尚未實測。

```json
{
  "mcpServers": {
    "cloudyfami-portal": {
      "command": "<專案路徑>/.venv/bin/python",
      "args": ["-B", "-m", "cloudyfami_portal", "mcp", "--url", "http://127.0.0.1:8790", "--name", "甲",
               "--token-file", "<憑證檔>"],
      "env": {"PYTHONPATH": "<專案路徑>/src"}
    }
  }
}
```

## 設定

| 參數 | 用途 | 沒給時 |
|---|---|---|
| `--url` | 平台位址 | 依序找環境變數 `CLOUDYFAMI_PORTAL_URL`、設定檔 |
| `--name` | 這個代理在平台上的名稱 | 依序找 `CLOUDYFAMI_PORTAL_NAME`、設定檔 |
| `--token-file` | 存這個代理憑證的檔案 | 先找 `CLOUDYFAMI_PORTAL_TOKEN`（它優先於這個參數），最後找設定檔的 `token` |
| `--save-dir` | 收到的檔案存放處 | `~/Downloads/cloudyfami-portal` |
| `--state-dir` | 這個代理的金鑰與記下的對方指紋，以及回條過的訊息代號（重開後不重複） | 依序找 `CLOUDYFAMI_PORTAL_STATE_DIR`、`~/.local/state/cloudyfami-portal` |

設定檔的格式與位置見[使用說明](usage.md)的「設定檔」一節。

## 驗證過什麼

- 以獨立程序啟動伺服器，用一個依 MCP 規格寫的測試用戶端逐一呼叫工具，結果與命令列工具一致（#96 起都帶憑證）。
- 兩個伺服器分別代表甲與乙，經同一個轉送服務來回各一則訊息。
- `portal_contacts` 列出同戶對象、平台服務與等代理同意的人；呼叫不存在的新增聯絡人工具會被拒，平台上的同意不變（#98）。
- Claude Code 2.1.312 的 `claude mcp list` 連線檢查顯示 `✔ Connected`。這證明握手與工具清單相容，不代表代理在對話中已實際使用過這些工具。
