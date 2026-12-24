# tmux Attention

<img src="web/icons/favicon.svg" width="72" height="72" alt="tmux Attention">

**同時開一堆 coding agent 時，你不該再一個 pane 一個 pane 猜誰在等你。**

tmux Attention 讓你一眼知道：誰在問你、誰做完還沒看、誰還在跑——在 tmux 底列、手機或另一台電腦的網頁上都一樣。

支援 **Claude Code** · **Codex** · **Cursor CLI** · **Pi** · **OpenCode** · **Grok CLI** · **Antigravity (`agy`)**。

主 repo：[`cubrady/tmux-attn`](https://github.com/cubrady/tmux-attn)。所有更新與 issue 集中在此；舊私人 repo `tmux-attention` 已封存。

---

## 解決什麼問題

| 痛點 | 怎麼解 |
| --- | --- |
| 多 agent 並行，注意力被打散 | 狀態分組：🙋 等你 · 👀 做完未讀 · 🏃 進行中 · 💤 閒置 |
| 人不在電腦前，錯過批准／問句 | 手機開網頁面板；可選 ntfy 只在新進入 🙋 時推播 |
| 想快速回一句，卻要先找對 pane | 點卡片 → 輸入文字（可附圖片／檔案）→ 貼進正確 pane |
| 多台工作機（本機 + CI / 實驗室） | 一台 server 聚合多 client，一頁看完整 fleet |

**不是**遠端遙控 IDE，也**不是**再包一層 LLM。狀態來自各 CLI 的 hooks（observer 只做交叉驗證），資料留在你的機器上。

---

## 30 秒印象

```text
tmux 底列    project-alpha 🏃 · wallet 👀 · lending 🙋
網頁面板     最新完成置頂 · Markdown 預覽 · 一鍵回覆 / 關 pane · 右上 ? 看連線指令與 server 資訊
```

- **看**：底列計數、popup 清單、fleet 卡片（含對話預覽與 git 環境）
- **動**：跳到該 pane、標記已看、從手機貼回覆
- **穩**：web 可用 launchd / systemd 常駐，掛掉會自己起來

tmux 底列、視窗圖示、popup 與網頁使用相同分類：🙋 等待介入、👀 完成未看、
🏃 進行中、💤 已看／等待新任務。查看結果後移到「閒置」，回覆內容與版本仍保留；
有新結果時回到「待看」。👀 主計數只計尚未看的結果，web 下方文案為「待看」。
點 tmux 底部視窗標籤、切換 pane／session，或從底列計數、清單 Enter、
`tmux-attn next` 跳轉後，會自動標記實際顯示的 pane 結果已看。多 pane 視窗只確認
選到的那個 pane。Web 開啟卡片並成功顯示可確認版本的內容，也會同步保存。
僅載入總覽、失敗的跳轉／預覽、背景或 control-mode 選擇，不會自動標記。

確認綁定實際開啟的內容版本：閱讀期間的新結果仍是未看。Web 展開後保留當下內容，
可按「重新整理內容」載入新訊息或重試儲存；跨主機確認保存在 pane 所在主機。
若只有舊快取或無法確認歸屬的預覽，保留未看，待最新內容就緒再確認。
「等待回覆／批准」看過仍須處理，保留在等待回覆。

在 Web 看板點選「專案」列中的短名，就能一起查看該專案在所選主機上的 coding agent 卡片。
各狀態與「稍後」計數會跟著篩選。主機按鈕顯示各主機的 session 總數。
如果其他專案有工作等你回覆，點擊提示可保留主機選擇、顯示全部專案並跳到「等待回覆」。
重新整理會保留目前分頁的專案選擇。所選主機沒有該專案的 session 時，看板會回到「全部」。
Session 卡片名稱顯示「專案」與 agent 自訂標題（若有）；開啟時的 aria 名稱可附帶任務提示：
從最近三則使用者訊息中取有內容的短原文，略過 status check、continue、進度詢問等泛用訊息，
再以回覆原文補足，最多 56 字元，不推測語意主題。沒有可用內容時不捏造任務名稱。
專案名稱左側只在有明確專案設定時顯示代表圖示：Android、React／Next.js、Vue／Nuxt、Svelte、Angular、Flutter、React Native／Expo、Python、CLI、Rust 或 Go。
混合 workspace 與無法確認的專案不顯示；依所在目錄向上檢查最近的專案設定，不從對話或專案名猜測。
各主機自行辨識，舊版 peer 尚未提供類型時維持無圖示；結果最多快取 60 秒。
辨識規則、官方文件依據與限制見 [專案圖示說明](docs/project-icons.md)。
卡片資訊列最右顯示 tmux window 編號，與底列一致（例如 `7`）。同一個 window 分成多個 pane 時，
非 0 的 pane 會寫成 `7.1`，避免兩張卡片看起來一樣。編號是一顆小標籤，和後面的模型版號分開。
游標停在上面會看到完整 target `session:window.pane`，也就是 `tmux select-pane -t` 用的地址；
開啟卡片後，回覆面板也會寫出這個地址，手機上沒有游標時仍看得到。
兩台以上時，資訊列最前面用與頁首相同顏色的機器膠囊標出 session 所在主機，回覆面板標題區也顯示同一顆；
名稱超過 16 字會截斷，游標可看全名。只有一台機器時不顯示。篩選仍只用頁首膠囊。

更新既有安裝時可執行 `tmux-attn install-view-hooks` 補上一般切換的確認 hooks；
它會備份並保留既有 tmux 設定。Web 約每 20 秒同步 tmux 的已看狀態。

---

## 兩種用法

**Solo** — 一台機器跑 agent + web，瀏覽器開 `:7788`。

**Multi** — 若干 client（各跑 agent + 本機 feed）+ 一台 server（聚合給手機開）：

```text
client A ── /api/agents ──┐
client B ── /api/agents ──┼──▶ server /api/fleet ──▶ 手機
```

新安裝預設只監聽 `127.0.0.1`。瀏覽器使用主機存取金鑰登入，主機間使用 Bearer 憑證。
遠端可明確綁定 Tailscale IP，或由 Tailscale Serve 提供私有 HTTPS；設定 Tailnet 存取規則。

總覽由背景快照提供：本機每輪完成後約 2 秒更新、peer 約 3 秒；多個裝置共用同一次收集。
啟動時顯示暖機狀態，收集失敗保留有時間標示的舊資料。
既有 fleet 升級需先設定各台憑證與監聽位址，詳見 [架構與升級說明](docs/architecture-stage1.md)。

---

## 安裝

需要 Python ≥ 3.11、支援 popup 標題（`display-popup -T`，tmux ≥ 3.3）的 tmux、已登入的 agent CLI。建議 tmux ≥ 3.7；
安裝時會實測 server 是否支援點擊計數，不支援時改用純文字計數，仍可用 Prefix → `a`／`N` 導覽。

```sh
git clone https://github.com/cubrady/tmux-attn.git
cd tmux-attn
sh install.sh --solo          # 單機
# 多機 client：
# PEER_NAME='…' LOCAL_FEED_URL="http://$(tailscale ip -4):7788" \
#   SERVER_URL='http://<server>:7788' SERVER_TOKEN="$TMUX_ATTN_SERVER_TOKEN" sh install.sh

sh install_web_service.sh     # 常駐 web，預設只監聽本機
tmux-attn auth-token          # 取得此主機的瀏覽器登入金鑰
# 遠端直接連線時，明確選擇這台機器的 Tailscale IP：
# TMUX_ATTN_WEB_HOST="$(tailscale ip -4)" sh install_web_service.sh
```

也可以在沒有 checkout 的 client 使用 GitHub 託管的安裝腳本（需要 `curl`、`git`，並已登入 Tailscale）：

```sh
curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/main/install.sh | \
  PEER_NAME='client-1' LOCAL_FEED_URL="http://$(tailscale ip -4):7788" SERVER_URL='http://<server>:7788' SERVER_TOKEN="$TMUX_ATTN_SERVER_TOKEN" sh
```

腳本會 clone repo 到目前目錄下的 `tmux-attn`，再執行安裝與加入 server。執行前可先開啟上述 raw 網址檢視腳本；`main` 會隨更新改變。

然後重開／resume agent session（或 Codex `/hooks`、Pi `/reload`；OpenCode 首次安裝後重開 TUI），讓 hooks 掛上。

Grok CLI 使用原生 hooks。安裝器會寫入 `~/.grok/hooks/tmux-attn.json`（支援 `GROK_HOME`）。已開啟的 Grok 可在 `/hooks` 按 `r` 重新載入。tmux-attn 以互動 session 的 PID 對應 pane，追蹤執行、核准、提問、中斷與完成，並保存 hooks 收到的提問與最後回覆。既有 session 也可由畫面辨識執行或閒置。[Grok hooks 官方文件](https://docs.grok.com/build/features/hooks)

OpenCode 使用 TUI plugin，安裝器會寫入
`~/.config/opencode/plugins/tmux-attention/tui.ts`，只回報在 tmux pane 內執行的
OpenCode TUI；`opencode run` 等沒有 TUI pane 的模式不會出現在清單。OpenCode
的標題、模型與權限狀態由 plugin 直接提供，不需要讀 transcript。

Codex 使用自訂資料目錄時，安裝前設定同一個 `CODEX_HOME`，例如
`CODEX_HOME="/path/to/profile" sh bootstrap.sh`。安裝器只備份及更新所選目錄的
`config.toml`／`hooks.json`；hooks 仍需在該 profile 的 `/hooks` 信任。
Observer 會依每個 CLI 程序的實際 `CODEX_HOME` 動態尋找對話，支援同時使用不同 profile；
未設定時使用預設 `~/.codex`。無法確認歸屬時保留未綁定，不借用其他 CLI 的對話。

```sh
tmux attach                   # Prefix → a 開清單
# 手機：http://<這台或 server 的 IP>:7788/
```

### 更新

首次升級到有驗證的版本，先依 [升級步驟](docs/architecture-stage1.md#fleet-rollout) 準備憑證與 listener。既有 wildcard listener 未配置可信 origins 時，updater 會在修改程式前拒絕升級。

在已安裝的機器上，一個指令升級：

```sh
tmux-attn update            # 升級到 checkout 的 upstream
tmux-attn update --check    # 只顯示會改什麼，不動任何東西
```

沒有 `tmux-attn update` 的舊機器，或第一次升級，用 curl（網址和 `TMUX_ATTN_REF` 請固定在你信任的 tag 或 commit，`main` 代表「此刻 main 上的任何內容」）：

```sh
curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/<tag-或-sha>/update.sh | sh
curl -fsSL https://raw.githubusercontent.com/cubrady/tmux-attn/<tag-或-sha>/update.sh | sh -s -- --check
```

`update` 只做必要的事：

- 比對 git 物件與已安裝檔案，只複製有變的；`attention.py` 變了才重啟 web 服務與 observer，只有網頁變了不重啟。
- 先備份，再部署，驗證通過才 fast-forward checkout；web 服務重啟後 `/api/health` 不健康（或版本不符）會自動還原。
- checkout 有未提交修改、已分叉、或指定的 `--ref` 比 checkout 舊時拒絕執行；不會動 tmux，也不會改 web 服務綁定的位址。
- hooks 或 tmux 設定相關檔案（`install.py`、`bootstrap.sh`、`pi-attention.ts`、`opencode-attention.ts`）有變時只提示，要加 `--reinstall` 才會重跑安裝器。
- 還原：`tmux-attn update --rollback`（最近一次）或 `--rollback <備份目錄>`。
- hub 畫面在 peer 版本不同時顯示一顆「更新全部」。點下去先列出各台到 hub 的 commit，確認後 hub 請每台有版本的 peer 在本機執行 `tmux-attn update --ref <完整 SHA>`。沒回報版本的舊機器仍只顯示安裝指令。這條請求需要登入；hub 透過各 peer 的憑證驗證。

第一次安裝或需要重裝 hooks 時仍用 `sh install.sh --no-clone`。

### 給 coding agent 的短 prompt

```text
Install tmux-attn on THIS machine. Tailscale/LAN only; never expose :7788 publicly. Never guess IPs.

Ask: SETUP=solo|multi
  solo → clone https://github.com/cubrady/tmux-attn.git && cd tmux-attn && sh install.sh --solo
  multi client → PEER_NAME, LOCAL_FEED_URL=http://$(tailscale ip -4):7788, SERVER_URL=http://<server>:7788, SERVER_TOKEN=<server access key>
       clone … && cd tmux-attn
       PEER_NAME='…' LOCAL_FEED_URL='…' SERVER_URL='…' SERVER_TOKEN="$TMUX_ATTN_SERVER_TOKEN" sh install.sh
Then EXACTLY follow printed NEXT STEPS:
  sh ~/.local/share/tmux-attn/install_web_service.sh   # solo defaults loopback; multi uses explicit Tailscale bind
  ~/.local/bin/tmux-attn auth-token   # browser key; never paste into logs or reports
  curl -s http://127.0.0.1:7788/api/health
  reload hooks (Claude new session | Codex /hooks | Cursor reopen | Pi /reload | OpenCode restart TUI | Grok /hooks → r)
  verify: ~/.local/bin/tmux-attn status   # expect non-zero counts when an agent is live
Join uses POST SERVER_URL/api/peers (no SSH). Phone opens server:7788.
Report: install JSON (status_control_clicks), web health, peers, tmux status line.
```

| 你給 agent | 內容 |
| --- | --- |
| Solo | `SETUP=solo` |
| Multi client | `PEER_NAME`、本機 `LOCAL_FEED_URL`、`SERVER_URL`、`SERVER_TOKEN` |
| Multi server | 常駐 web（建議 `install_web_service.sh`）+ `peers.json` |

---

## 常用操作

| 何處 | 做什麼 |
| --- | --- |
| Prefix → `a` | Popup：分組清單、預覽、標記已看、暫緩 |
| Prefix → `N` | 跳到第一個待處理 |
| 底列 🙋／👀／🏃／💤 | 點擊循環跳到該狀態 pane |
| 網頁卡片 | 開 sheet：回覆、附圖片／檔案、關 pane（兩次確認）；點任一則訊息的「全文」開全頁閱讀，底部可直接輸入與附檔回覆（返回鍵關閉全文） |

狀態語意：🙋 要你介入 · 👀 做完未讀（含 soft `?`）· 🏃 進行中 · 💤 已看／等待新任務。
⏳ 是 🏃 的一種：Claude 畫面明確顯示正在等待背景 agent 完成時才使用；
僅有背景 shell／subagent／workflow 仍在跑，不代表主 agent 正在等待。
視窗標籤只在該視窗沒有其他在工作的 agent 時顯示 ⏳，底列計數仍算在 🏃。
成功切換到結果所在 pane 或開啟可確認版本的 web 內容，會自動標已看。

**Web 稍後分組**：已看完的結果可在卡片或內容面板按封存圖示，五秒內再按一次確認，
收進網頁底部預設收合的「稍後」群組；按移回圖示並再次確認可手動還原。這份分組由目前開啟的
Web 服務保存，使用同一服務的手機與電腦瀏覽器會同步。agent 開始新工作、產生新結果或等待回覆時會自動移回；關閉
對應 tmux pane 後項目會消失。看板只在有項目時顯示「稍後」數量，點擊會展開並跳到群組。
此分組只改變 Web 顯示，不改 tmux session、底列或 popup。

**全文與草稿**：開啟卡片後會背景預抓最新 Agent 回覆；點「全文」時先顯示現有預覽，
再補齊完整內容。同一份預覽中的全文會暫存，重新整理或出現新版本時失效。
文字草稿按主機與 session 分開保存在目前瀏覽器；關閉訊息框或頁面後重新開啟仍會恢復，
直到手動清空或成功送出。送出失敗及送出途中新增的草稿都會保留。

**網頁回答問題**：Codex 排隊中的問題（`? N questions`）與 Claude Code 的 AskUserQuestion 對話框，
會顯示在卡片 sheet 的「等你回答」區塊。點選項或自行輸入後按「送出回答」，伺服器會在該 pane 代為按鍵，
並確認 agent 確實收到才回報成功。Codex 每題各自送出；Claude 同一組問題一起送出。
限制：Codex 只能用前 9 個選項，終端太窄、看不到完整選項時會拒絕作答；Claude 多選題不能自行輸入；
不支援 Codex 舊的同步 `request_user_input`。Codex 會在該輪結束時丟棄未回答的問題，之後網頁也不再顯示。
多主機時，hub 與每台 client 都要更新到同一版。

**自動續跑**：在 session 回覆面板開啟後，tmux-attn 會在 Antigravity、Claude Code 或 Codex
因已辨識的暫時性 API 錯誤停下時，確認同一對話和空輸入框，再代送 `continue`。
Codex 的代送限於已辨識的 503。看板顯示 CLI 內建重試、等待配額重置、代送倒數與接手原因。
Claude Code 訂閱配額的續跑由其原生功能處理。

預設使用帶隨機抖動的指數退避，每次等待 5–120 秒，同一任務最多代送 5 次、最長 20 分鐘。
切回終端 pane、手動送出訊息或出現授權提示時會取消待送。關閉網頁後，已啟用的排程仍由
pane 所在主機處理。進階預設可於該主機的 `~/.config/tmux-attn/retry.json` 設定
`max_attempts`（1–20）與 `window_seconds`（60–14400），套用到新觀測的對話。

**唯讀指令自動核准**：Claude Code 讀不準指令時會跳出「can't rule out a dangerous removal」，任何權限模式都會停下來問。
`PermissionRequest` hook 只在畫面上正是這個提示、且完整指令能確認全部唯讀時回覆 Yes（卡片顯示 `Auto-approved read-only command`，放行過的指令記在 `~/.local/state/tmux-attn/auto-approve.log`）。
放行範圍：`cd`、`grep`、`echo`、`cat`、`ls`、`head`、`tail`、`wc`、`cut`、`tr` 等，限定寫法的 `sort`、`uniq`、`sed -n …p`、`find`、`rg`，
以及管線、`;`、`&&`、`||`、`for` 迴圈、`$(…)`、`/dev/null` 重導向。其他指令（任何刪除、寫檔、腳本直譯器、`git` 等）或看不懂的語法一律留給你決定。
判定是白名單解析，不是沙箱；其他授權提示不受影響。多主機時每台 client 都要更新。

**網頁附件**：圖片在手機端先縮到長邊 2048px 並重新編碼（同時去除 EXIF），上傳到該 pane
所在主機的 `~/.local/state/tmux-attn/uploads/`（保留 7 天、最多 200 個／256MB），送出時以絕對路徑
各自貼上一次。Claude Code、Codex 會變成附件（`[Image #n]`）；Pi 沒有附件功能，只收到文字路徑。
另支援常見文件與文字／程式碼檔（含 `.pdf`、OpenDocument、壓縮檔 `.zip`／`.tar`／`.gz`／`.tgz`／`.bz2`／`.xz`／`.7z`／`.rar`、`.rtf`，
以及 `.py`／`.js`／`.ts`／`.go`／`.rs`／`.java`／`.sql`／`.html`／`.css` 等常見原始碼與設定副檔名；文字檔需為 UTF-8／含 BOM 的 UTF-16），
Word（`.doc`、`.docx`）、Excel（`.xls`、`.xlsx`）、PowerPoint（`.ppt`、`.pptx`），
以及短影片（`.mp4`、`.m4v`、`.mov`、`.webm`、`.mkv`、`.avi`、`.ogv`）。
每檔上限 50MB，一次最多 30 個附件（圖片與檔案合計）；仍不接受執行檔與未列在允許清單的格式。
**圖片標註**：附件縮圖左下角的鉛筆（或預覽頁右上角的鉛筆）可開啟全螢幕標註，提供紅筆、方框、箭頭、編號（①②③）與復原／清除。
標註在送出前都是向量，按「完成」才燒進像素並重新上傳，agent 收到的是一張標註後的圖；編號讓你能在訊息裡寫「①是跑版、②字被截掉」。
原圖會保留在這個分頁裡，重新開啟仍可修改，清除全部標註再按「完成」即還原原圖（GIF 不支援標註）。
伺服器會檢查文字編碼／控制字元、Office／OpenDocument 容器結構，或 PDF／壓縮檔／影片等的 magic bytes；檔案保留原始內容，以隨機名稱及原格式副檔名儲存。

**`.zip` 自動解壓縮**：上傳 zip 時，所在主機會同時把內容解到 `~/.local/state/tmux-attn/unzipped/<id>/`
（資料夾權限 700），送出時不貼 zip 本身的路徑，改貼一行說明（資料夾路徑與檔案數）請 agent 讀取該資料夾；
不把壓縮檔內的檔名貼進提示。解壓縮時會略過絕對路徑、`..`、符號連結、裝置檔、加密項目與 `__MACOSX`／`.DS_Store`，
最多 2000 個項目、解開後 128MB（依實際寫出的位元組計算），Windows 產生的 GBK 檔名會還原。
資料夾隨原 zip 一起到期，所有解壓縮資料夾合計上限 512MB（先清最舊）。無法安全解開（損毀、過大、空檔）時，
仍照原樣把 zip 路徑貼給 agent。

**`/new`、`/clear`、`/reset`**：在網頁送出這三個指令之一（會自動去除前後空白／斷行，且 agent 沒有在工作或等待中）或直接在終端機清空回歡迎畫面（Codex、Antigravity CLI、Claude Code `/clear`）後，該卡片會同步清掉
舊對話的預覽與完成狀態，並忽略已結束的 transcript，直到出現新對話內容（或 hook 回報同一份 transcript，代表對話其實沒換）。
Markdown 對話預覽與全文閱讀中的程式碼／指令區塊也提供一鍵複製按鈕。
文字、Office、影片與其他文件送出後以路徑交給 agent，能否解析取決於該 agent 的工具。
多主機時，hub 與每台 client 都要更新到同一版才能使用新增的檔案附件。

**開新工作**：Web 右上角「＋ 開新工作」可選主機、既有 tmux session、最近專案或輸入完整目錄路徑，並釘選常用專案。
每台來源主機保存自己的近期紀錄與上次使用的 agent；選擇專案時帶入可用的上次選項，也能切換其他已安裝的 agent。
「啟動方式」會從該主機的 zsh／bash 啟動歷史與簡單 alias 提供近期候選，保留支援的參數與 profile 設定，並記住專案上次選擇。
僅辨識已知 agent 的完整啟動指令；複合腳本、臨時 prompt、resume 與管理指令不列入候選。
可偵測 Codex、Claude Code、Cursor、Pi、OpenCode、Grok 與 Antigravity 的 CLI。在所選既有 tmux session 新增 window（分頁）後啟動全新對話，不恢復舊對話。
預設選擇有連線使用者的 session；該主機尚無 session 時，需先建立一個 session 才能開新工作。
Agent 選項旁共用首頁帳號的各週期剩餘用量、取樣時間與快取狀態；沒有資料則顯示「暫無用量」。
用量統一從首頁服務讀取有效快取（包含 CodexBar 匯出的 quota snapshot），立即回傳後在背景更新。伺服器快取會持久化，重啟後仍可使用；取樣時間保留來源的實際時間。
背景更新中的缺少資料顯示「更新用量中」，失敗顯示「暫時無法讀取」；用量詳情可查看資料來源並重新讀取。未安裝的 agent 不列入啟動候選。
首頁與啟動視窗共用同一份首頁帳號用量快照，切換執行主機不會改變額度來源；任一畫面取得更新都會同步另一畫面，依來源取樣時間避免舊回應覆蓋新資料。缺少某 provider 時保留其上次資料並標示快取。帳號分組、所有額度週期、順序與顏色規則一致；有快取先立即顯示，過期或缺少的資料才背景更新。候選與專案也先顯示已保存的資料，再確認來源主機。
重試使用相同請求識別，避免連線逾時重複建立。多主機使用時需更新來源 client。

**輸出檔案**：agent 回覆中的絕對路徑（Markdown 連結、反引號或一般路徑）會在 sheet 與全文下方顯示「預覽／下載」。
原文中的本地 Markdown 連結也會在 Web 顯示時接到檔案預覽 API，保留原連結文字、對話紀錄及複製原文。
獨立「預覽／下載」操作只顯示來源主機確認存在且可讀取的一般檔案；專案目錄、範例路徑及已刪除檔案不會產生操作。
每次開啟都由來源主機重新讀取原檔，不保存副本、不修改 agent 輸出；已開啟的預覽可重新整理以取得最新內容。
Markdown 預設顯示排版後的標題、清單、表格與程式碼，可切換原文；JSON 格式化縮排，CSV 以表格顯示，程式碼與文字保留縮排。
文字預覽提供重新整理、來源路徑與原檔下載；不會自動開啟 Markdown 中的其他本地檔案。
另支援單檔 HTML 及 PNG／JPEG／GIF／WebP 預覽；PDF、Office 等其他格式直接下載。每檔上限 256 MiB。
HTML 使用隔離環境，可執行內嵌 JavaScript；不載入其他本地檔案、外部資源或連線 API。
來源主機與 agent pane 必須仍在線，路徑須出現在目前可讀取的 agent 回覆；關閉 pane 或換成新回覆後，舊連結可能失效。
僅提供一般檔案，不開放目錄、末端符號連結或任意路徑存取。多主機使用時 hub 與來源 client 都要更新。

---

## 維運速查

```sh
sh install_web_service.sh --status
~/.local/bin/tmux-attn status
curl -s http://127.0.0.1:7788/api/health
curl --max-time 10 -s -H "Authorization: Bearer $(~/.local/bin/tmux-attn auth-token)" http://127.0.0.1:7788/api/agents
```

`health.ok` 表示 web 程序存活；session feed 是否正常需另看 `/api/agents`，
以及 health 的 `agent_feed` 最近成功時間、掃描耗時與進行中的請求。
專案圖示由背景子程序偵測，逾時只會暫時缺少圖示，狀態在 health 的 `project_icons`。
可在 web 服務環境設定 `TMUX_ATTN_PROJECT_ICONS=0` 並重啟以停用；
快取、逾時與重試限制見 [專案圖示說明](docs/project-icons.md)。

若 Codex 視窗只有專案名、沒有狀態 emoji，先跑 `tmux-attn status`，再用
`tmux-attn dump` 確認 pane 是否已登記。status 刷新會自動恢復停止的 observer，
通常幾秒內就能重新建立對應；不需要重開 agent。observer 使用每個 tmux socket
各自的鎖，避免重複啟動及跨 server 讀錯 pane。

Codex 的 hooks 可能由共用 app-server 執行，無法從程序祖先直接找到 tmux pane；
這時需要 observer 驗證 CLI 與 session 的對應，再讓 hooks 更新正確的 pane。
若仍未恢復，檢查 `~/.local/state/tmux-attn/hook-errors.log` 與
`~/.local/state/tmux-attn/observer-errors.log`，並確認已重新載入 hooks。

| 路徑 | 用途 |
| --- | --- |
| `~/.local/bin/tmux-attn` | CLI |
| `~/.local/share/tmux-attn/` | 程式與 web |
| `~/.config/tmux-attn/peers.json` | 多機聚合 |
| `~/.config/tmux-attn/project-aliases.json` | 專案短名 |
| `~/.local/state/tmux-attn/inbox.sqlite3` | 狀態 DB |

別名、移植、ntfy、還原：見 `project-aliases.example.json`、`peers.example.json`、`notify.example.json`、`migrate.py`、`rollback.py`。

```sh
python3 -m unittest discover -v
node --test tests/*.test.cjs
python3 tests/popup_roundtrip.py
python3 tests/status_click_roundtrip.py
```

開發檢查（需另裝 Ruff、ShellCheck）：

```sh
ruff check --select F .
shellcheck bootstrap.sh install.sh install_web_service.sh update.sh
```

GitHub Actions 會在 push／PR 自動執行上述檢查，涵蓋 Python 3.11 與 3.14。
Python 整合測試使用臨時 HOME 和獨立 tmux server，驗證安裝、hooks、遷移與還原。


Antigravity usage authentication can be selected for the web service with
`TMUX_ATTN_AGY_AUTH_SCOPE=file` (agy file tokens) or `keychain`; the default
`inherit` preserves the process environment. This setting applies only to the
Antigravity quota subprocess, and the panel labels the selected scope and actual
CodexBar source. Match the scope used by your terminal CLI; separate logins can
have different quota groups and limits.

Slow local snapshot scans record Python stacks in
`~/.local/state/tmux-attn/snapshot-timeout.log` after six seconds, before the
collector's eight-second deadline. The dashboard marks failed or older-than-ten-second
host snapshots as delayed instead of presenting HTTP success as fresh agent status.

Git branch/dirty metadata is collected through a bounded background cache in the
web process, separately from status snapshots. macOS launchd runs this interactive
web service with `ProcessType=Interactive`, so its CLI helpers do not inherit the
default daemon CPU/I/O throttling that can exhaust short collection deadlines.
