# AstrBot 社群媒體轉發

在 QQ 私聊貼上一條支援的連結，或在群聊 @ Bot 並貼上連結。外掛辨識文字和 QQ 分享卡片，抓取公開媒體，再透過 OneBot v11 發回同一個對話。若完全沒有媒體送出，訊息會繼續走 AstrBot 的一般流程。

| 來源 | 支援 |
| --- | --- |
| X / Twitter | 圖片、原生 GIF、影片。同一貼文有多段影片時會依序處理。單獨的短影片可轉成 GIF。 |
| Instagram | 公開頁面的圖片與輪播。Reels 或需要 JavaScript 載入的頁面可使用選配瀏覽器。 |
| Threads | 公開貼文內的圖片與輪播。 |
| 圖片直鏈 | 白名單內的 X、Instagram 和 Meta 圖片 CDN。 |

## 安裝

1. 在 AstrBot 的「外掛管理」選擇從 URL 安裝，貼上本倉庫網址。
2. 確認 QQ 已透過 `aiocqhttp`（OneBot v11）接入。私聊直接貼連結，群聊先 @ Bot。
3. 在執行 AstrBot 的環境安裝 `ffmpeg` 和 `ffprobe`，即可啟用 X 動圖和短片轉 GIF。

使用 AstrBot 4.29.1 以上及 Python 3.11 以上。依賴列在 [requirements.txt](requirements.txt)。[AstrBot 外掛安裝說明](https://docs.astrbot.app/use/plugin.html)

## 選配瀏覽器

公開頁面可直接讀取時，外掛不需要瀏覽器。若公開貼文需要 JavaScript 才能取得附件，可以另外執行 [Selenium Chromium](https://github.com/SeleniumHQ/docker-selenium) 和本倉庫的讀取程式。Chromium 使用訪客工作階段，平台只向登入帳號提供的媒體會略過。

在可連到 Selenium WebDriver 的 Linux 主機執行以下指令。把 socket 路徑換成 AstrBot 與讀取程式都能讀寫的目錄，並讓兩者使用同一個 Unix 使用者。

```sh
python -m browser_reader --socket /path/to/shared/media-reader.sock --webdriver http://127.0.0.1:4444
```

將 AstrBot 的 `ASTRBOT_MEDIA_READER_SOCKET` 環境變數設為 AstrBot 進程看到的 socket 路徑。使用 Docker 時，把共用目錄掛載到 AstrBot 容器。Selenium 的 WebDriver 請綁定在本機或私有容器網路。

## 測試

從倉庫的上層目錄執行下列指令。測試以合成貼文、模擬 HTTP 回應和模擬 OneBot 發送驗證辨識、下載和轉發流程。

```sh
python -m unittest discover -s astrbot_plugin_social_media_forwarder/tests -t .
```

授權採用 [MIT](LICENSE)。
