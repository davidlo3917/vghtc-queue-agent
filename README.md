# VGHTC Queue Agent

以臺中榮民總醫院**公開看診進度（燈號）資料**預測門診叫號時間、在該出門時主動提醒的 Domain AI Agent。

國立中興大學 人工智慧學位學程・課程「人工智慧與資訊安全」期末專題・指導教授：陳煥
組員：羅志緯（5115050039）、鄭博仁（5115050003）、張佳筑（5115050030）

**展示網站**：<https://davidlo3917.github.io/vghtc-queue-agent/>（重播一個真實上午診，選號碼和路程，看系統什麼時候通知出門）
**專題影片**：<https://www.youtube.com/watch?v=SkToiQq9QDo>
**論文**：[vghtc-queue-agent-paper](https://github.com/davidlo3917/vghtc-queue-agent-paper)（投稿 ICEIB 2027）

> 目前階段：**期末（2026-12）**。收集器、分析、模型、Agent 與 LINE Bot 都已上線；出門規則用兩段沒看過的資料確認過。還沒做的：LLM 的公告分類與說明文字、較大規模的真人測試、三項資安改善（見「狀態」）。

## 期末結果

- 只用公開燈號猜不準幾點輪到：調校後的模型只有 48% 的預測誤差在 10 分鐘內。所以改成直接決定何時出門。
- 路程 30 分鐘、過號率約 5% 時，到場後空等中位數 42 分鐘；持續盯著官網心算是 53 分鐘（11/10–11/16 重播）。
- 設定固定後，用沒看過的 11 個平日（11/27–12/11，2,588 個診次）重播完整系統，過號率：

| 路程（分鐘） | 5 | 10 | 15 | 30 | 45 | 60 | 目標 |
|---|---|---|---|---|---|---|---|
| 少等 | 8.9% | 9.2% | 8.8% | 8.9% | 8.7% | 8.2% | ≤ 10% |
| 不過號 | 4.4% | 3.9% | 4.5% | 4.2% | 4.2% | 3.7% | ≤ 5% |

目標是多日合計，單看一天會超過（少等最高 11.5%、不過號 6.3%）。以上都是歷史重播，不是真人的過號率。

## 這個專題在解什麼問題

同樣是「前面還有 10 號」，可能等 10 分鐘，也可能等一個多小時：各診間每叫一號的時間相差近 10 倍（1.0–9.3 分鐘），單一下午全院有 89 次超過 20 分鐘的停滯，而現場已報到人數中位數只占剩餘號碼的 18%。病人要的不是「現在看到幾號」，而是**「我幾點會被叫到」**與**「我幾點該出門」**，而且答案會隨代診、延誤、速度變化而改變。

VGHTC Queue Agent 只用醫院公開的看診進度 API（不登入、不碰個資），每分鐘重新估計「最快還要多久輪到」，一短於路程就用 LINE 通知出門，並在代診、速度異常、快輪到、叫到時再通知。

三個情境：

| 情境 | 內容 |
|---|---|
| S1 掛號前查詢 | 這位醫師平常多快、常在幾點卡住、通常幾點看完 |
| S2 掛號後訂閱（核心） | 給診間、午別、號碼、交通時間；Agent 監看、預測、在該出門時推播 |
| S3 變化提醒 | 代診、延誤、速度異常、預測大幅改變、已叫到、診次結束時重新推理並通知 |

不掛號、不換診、不查個人掛號資料；所有提醒皆為建議。

## 文件

| 文件 | 內容 |
|---|---|
| [`DESIGN.md`](DESIGN.md) | 系統設計文件（規範要求自 Proposal 階段起維護） |
| [`docs/proposal/VGHTC-Queue-Agent-Proposal.pdf`](docs/proposal/VGHTC-Queue-Agent-Proposal.pdf) | Proposal 完整版（IEEE 雙欄，9 頁） |
| [`docs/proposal/VGHTC-Queue-Agent-Proposal-lean.pdf`](docs/proposal/VGHTC-Queue-Agent-Proposal-lean.pdf) | Proposal 精簡版（8 頁） |
| [`docs/proposal/slides-src/`](docs/proposal/slides-src/) | Proposal 簡報原始檔（25 頁） |
| [`docs/proposal/VGHTC-Queue-Agent-Proposal.docx`](docs/proposal/VGHTC-Queue-Agent-Proposal.docx) | Proposal Word 版 |
| [`collector/README.md`](collector/README.md) | 燈號收集器與資料分析的知識庫：API 欄位意義、資料怪癖、基準線與模型結果、資料庫結構、部署 |

## 目錄結構

```
vghtc-queue-agent/
├── README.md                 本文件
├── DESIGN.md                 系統設計文件
├── collector/                燈號收集器（已上線）
│   ├── vghtc_collector.py    純標準函式庫，每 60 秒全院一次，只存變化到 SQLite
│   ├── analysis/             資料分析：first_look（重驗）、baseline（基準線）、
│   │                         signal_check（訊號檢查）、model（梯度提升模型）、
│   │                         extra_info 與 seq_model（點預測的最後確認）、
│   │                         advice（出門規則重播、病人端指標；frozen_2026-11-16.json 是凍結的設定）、
│   │                         requeue（過號的人怎麼插回來、最晚報到時間）
│   ├── sample/               兩週的範例資料（醫師姓名已換成代號）
│   ├── dashboard/            監控網頁（Cloud Run + IAP）
│   ├── deploy/               GCP 建置、安裝、部署、備份腳本
│   └── docs/HANDOFF.md       2026-10-26 的舊交接文件（內容以 collector/README.md 為準）
├── agent/                    Agent 與 LINE Bot（已上線，說明見下）
├── site/                     展示網站（GitHub Pages，.github/workflows/pages.yml 部署）
├── tools/export_chat_log.py  把 Claude Code 的對話紀錄匯出成 Markdown，並遮掉金鑰
├── docs/final/               期末文件：開發紀錄
└── docs/proposal/            Proposal 文件與簡報
    ├── main.tex / main-lean.tex   XeLaTeX 原始檔（build.sh 建置）
    ├── figures/              架構圖、流程圖（TikZ 原始檔 + PNG）、監控網頁截圖
    ├── slides-src/           簡報原始檔
    ├── sources/              引用的官方統計原始檔（健保署、內政部）
    └── drafts/               撰寫過程的 Markdown 草稿（內容以 PDF 為準）
```

`agent/` 從 2026-11-28 開始實作：`agent/estimate.py`（訓練並存檔、即時估「最快還要多久」、核對）、`agent/monitor.py`（出門與通知的規則、把過去某一天當現場重播）、`agent/preopen.py`（還沒開始叫號時的出門規則，設定在 `agent/preopen_2026-11-16.json`）、`agent/store.py`（訂閱與通知紀錄）、`agent/linebot.py`（LINE 上的對話、Webhook、推播，加上每分鐘一輪的監看迴圈；可以用醫師的名字找診間；2026-12-14）、`agent/richmenu.py`（聊天室下方的按鈕選單）、`agent/liff.html`（訂閱的表單，在 LINE 裡開一頁填完）已完成；`agent/front/`（Cloud Run 上的 Webhook 入口）和 `agent/deploy/`（VM 的安裝與部署腳本，和收集器的分開）已於 2026-12-14 部署。特徵和基準線直接用 `collector/analysis/` 的程式，沒有另開 `model/` 或 `notebooks/`。`data/`（資料庫備份、訓練好的模型檔）不進版本庫。

## 資料來源

臺中榮總官網[門診看診進度](https://www.vghtc.gov.tw/OutpatientProcess/5986)背後的公開 JSON API，欄位：目前看診號次、最末號、已報到待看診人次、過號看診號、醫師、公告。輪詢頻率與官網自動刷新相同（60 秒），每輪一次請求。欄位意義與驗證過程見 [`collector/README.md`](collector/README.md)。

Introduction 引用的官方統計：
- 衛生福利部中央健康保險署，「2025 年國人平均每人門診就醫次數前二十大疾病」（全國合計 16.32 次／人）— [連結](https://www.nhi.gov.tw/ch/cp-6015-0907b-3023-1.html)，原始檔 `docs/proposal/sources/`
- 內政部統計處，「02-01 人口年齡分配按單齡」2025 年底（65 歲以上 20.06%）— [連結](https://statis.moi.gov.tw/micst/webMain.aspx?k=menuy)，原始檔 `docs/proposal/sources/`

## Demo

- **展示網站**：<https://davidlo3917.github.io/vghtc-queue-agent/>，重播一個真實上午診，不用安裝。
- **專題影片**：<https://www.youtube.com/watch?v=SkToiQq9QDo>，專題介紹與手機操作模擬。
- **LINE Bot**：在 LINE 搜尋 `@523ugvfo` 加好友，按「查詢」→「查即時叫號」，不用訂閱就能試（平日上午、下午診的時段才有燈號）。
- **在自己的電腦上和 Bot 對話**：不用 LINE 帳號，見下面的「Agent 與 LINE Bot」。

## Installation

需要 Python 3.11 以上。收集器和多數分析只用標準函式庫；模型與 Agent 需要 numpy 和 scikit-learn。

```bash
git clone https://github.com/davidlo3917/vghtc-queue-agent.git
cd vghtc-queue-agent
python3 -m venv .venv && source .venv/bin/activate
pip install -r agent/requirements.txt
gunzip -k collector/sample/vghtc_sample_2026-11-03_11-16.db.gz      # 範例資料，解壓後約 21 MB
```

**範例資料**：`collector/sample/` 是 2026-11-03 至 11-16 的公開燈號（2,576 個診次、158,217 筆變化），資料表格式和正式資料庫相同。醫師姓名換成代號、公告清空，所以不能用來跑 `requeue.py`；期間也比較短，跑出來的數字不會等於報告裡的數字。報告的數字用完整資料庫重算，完整資料可向作者索取。

## How to Run

### 收集器（Python 3.9+，無第三方套件）

```bash
cd collector
python vghtc_collector.py once     # 跑一輪確認連得上
python vghtc_collector.py run      # 持續收集（週一至週六 07:30–22:30，每 60 秒）
python vghtc_collector.py stats    # 資料庫概況
```

正式環境部署在 GCP 免費層（自動重啟、每日備份、監控網頁），步驟見 [`collector/README.md`](collector/README.md)。

### 資料分析

```bash
cd collector                             # <db> 是從 bucket 下載並解壓的備份
python3 analysis/first_look.py <db>      # 欄位意義與統計特性重驗
python3 analysis/baseline.py <db>        # 基準線，約 25 秒
python3 analysis/signal_check.py <db>    # 訊號檢查，約 25 秒
python3 analysis/model.py <db>           # 梯度提升模型，約 20 分鐘；需 numpy 與 scikit-learn 1.7 以上
python3 analysis/extra_info.py <db>      # 點預測的最後確認，約 70 分鐘；另需 scipy
python3 analysis/seq_model.py <db>       # 序列模型，約 70 分鐘；另需 PyTorch
python3 analysis/requeue.py <db>         # 過號的人怎麼插回來、最晚報到時間，約 5 秒
python3 analysis/advice.py <db>          # 出門規則重播與病人端指標，約 45 分鐘
python3 analysis/advice.py <新 db> --frozen analysis/frozen_2026-11-16.json --test-days <天數>   # 用凍結的設定在沒看過的資料上確認
```

下載備份的指令與結果解讀見 [`collector/README.md`](collector/README.md)。

用範例資料試跑：

```bash
python3 collector/analysis/first_look.py collector/sample/vghtc_sample_2026-11-03_11-16.db
python3 collector/analysis/baseline.py collector/sample/vghtc_sample_2026-11-03_11-16.db
```

### Agent 與 LINE Bot

```bash
python3 agent/estimate.py train collector/sample/vghtc_sample_2026-11-03_11-16.db sample.pkl     # 訓練並存檔，約 7 分鐘
python3 agent/linebot.py chat collector/sample/vghtc_sample_2026-11-03_11-16.db sample.pkl --at "2026-11-16 08:30"   # 在終端機和 Bot 對話，把 11/16 當現場
```

對話裡依序輸入 `訂閱`、`今天上午`、`醫師299`、`40`、`30`、`不過號`，Bot 會立刻判斷該不該出門；再輸入 `+60` 讓時間前進 60 分鐘，會收到「燈號到 40 號了」。範例的 11/16 也在訓練資料裡，這裡只示範流程，不能當成準確度的證據。

正式上線（`linebot.py serve`）需要 LINE 的金鑰，步驟和部署見 [`DESIGN.md`](DESIGN.md) §10。

### 測試

每支程式都有自我檢查，不需要資料庫，也不連外部服務：

```bash
for f in agent/{store,monitor,estimate,preopen,linebot,richmenu}.py agent/front/main.py collector/analysis/{first_look,baseline,signal_check,model,requeue,advice}.py; do
  echo "$f"; python3 "$f" --selftest || break
done
```

### Proposal PDF

```bash
cd docs/proposal && ./build.sh    # 需 XeLaTeX + Noto CJK 字型
```

## 資料倫理與資安

- 只使用無需登入的公開 API；**不使用**同頁面的「以身分證／病歷號查詢掛號」API。
- 不蒐集身分證、病歷號、定位。訂閱結束後，那筆訂閱的 LINE 使用者 ID 清掉，只留認不出是誰的紀錄（診間、號碼、通知、實際叫號時間）。另外保留「使用者 ID＋上次選的出門模式」，下次不用再問；使用者可以要求刪除（2026-11-28 改）。
- 收集器主機不開對外連接埠，SSH 僅經 IAP；監控網頁以 Google 登入保護。
- 若要對外公開服務，先徵詢醫院資訊室。

## 狀態

| 項目 | 狀態 |
|---|---|
| 燈號收集器 | 2026-10-22 上線，GCP e2-micro，24/7 |
| 累積資料 | 截至 11/16 約 24.7 萬筆變化；完整門診日每天約 1.4–1.7 萬筆。排除 10/23 颱風特別門診、10/24 與 10/26 停診後有 4,014 個診次、約 11.4 萬次真叫號。10/22 僅下午 5 小時 |
| Proposal 文件與簡報 | 完成 |
| 資料分析與基準線 | 週間日診完成（2026-11-17）。基準線誤差中位 12.2 分鐘；調校後的梯度提升模型 10.7 分鐘、±10 分鐘內 48%、P80 涵蓋率 82%。點預測仍不準，瓶頸是資訊不夠 |
| 點預測的最後確認 | 完成（2026-11-18）。試了加新資訊、換序列模型、集成、每天重訓，最好的組合只再好 1.3%，±10 分鐘內仍是 48%；誤差的七成來自停滯。已決定不以點預測為主要輸出，改提供什麼討論中 |
| 病人端指標（過號率、空等分鐘、侵擾率） | 過號率與空等已量測（2026-11-18）：照直覺心算出門 47–77% 會過號；同樣 5% 過號率，照模型出門比持續盯著官網心算少空等 8–12 分鐘，比一開診就到少 67–104 分鐘。侵擾率尚未量測 |
| 過號之後的等待與出門規則的目標 | 完成（2026-11-19）。官網規定過號後等兩個順號，資料符合，重新報到後等到兩個順號的中位約 14 分鐘。目標改成「到場後總等待最短、到的時候診可能已經關了的比例 ≤ 1%」，比 5% 過號率的設定少等 3–9 分鐘；這個目標下模型和調好的固定門檻互有輸贏。出門規則分成少等與不過號兩種模式，並讀當天公告的最晚報到時間 |
| 用沒看過的資料確認 | 完成（2026-11-27）。設定定死後用在 11/17–11/26 的 8 個平日（1,916 個診次）：平均等待每一格和之前差 2 分鐘以內，固定門檻 30–71 分鐘、模型 22–64 分鐘、一開診就到 109–164 分鐘；不過號模式的過號率 3.5–5.1%；診可能已經關了的比例 ≤ 0.8%。「總等待最短」挑出來的固定門檻換一段驗證期重挑會變小，所以少等模式改成直接訂過號率目標 |
| 出門模式的決定 | 2026-11-27 定案。不設預設模式，第一次使用時問使用者。少等：過號率目標 10%，用模型（確認期過號率 7.9–9.1%、空等中位 20–51 分鐘），固定門檻當退路。不過號：過號率目標 5%，用模型（3.5–5.1%、25–65 分鐘）。過號率一樣時模型在每個交通時間都比固定門檻少等 5–18 分鐘。模型維持 scikit-learn |
| 即時估計（Agent 的第一塊） | 完成（2026-11-28）。模型存檔再載入、逐診次讀資料庫、只用當下以前的紀錄；用 11/17–11/26 核對，特徵和事後算的完全相同，過號率與空等和確認的結果差在 0.3 個百分點、1 分鐘以內 |
| 監看迴圈的規則與儲存 | 完成（2026-11-28）。把 11/25 當現場重播 300 個訂閱：開診後才需要出門的人過號率 6.5%（少等）／3.7%（不過號），每個訂閱平均 2.1 則通知、最多 4 則。開診前就得出門的人（28%）在第一版規則下仍有三分之一過號，那條規則後來改成查表（見下一列） |
| 開診前的出門規則 | 完成（2026-11-28），2026-12-14 用沒看過的資料確認。還沒開始叫號時查表（這個號碼最早在表定開診後幾分鐘輪到），診次還沒出現在官網也通知。11/17–11/26 含開診前就得出門的人在內，所有人的過號率：少等 9.2–10.0%（第一版規則 9.9–32.1%）、不過號 4.4–5.0%（5.9–28.0%），空等平均差在 5 分鐘以內。設定是在同一段日子挑的，所以原封不動再用在 11/27–12/11 沒看過的 11 個平日：少等 8.2–9.2%、不過號 3.7–4.5%，12 格都達到目標（單看一天少等最高 11.5%、不過號 6.3%） |
| 常駐迴圈與 LINE Bot | 程式完成（2026-12-14），在開發機驗證：把 11/25 當現場在終端機對話（`linebot.py chat`），開診前查表和模型兩條路的通知都正確；Webhook 的簽章、事件、回覆用假的 LINE 測過。2026-12-15 起接上真的 LINE 頻道，2 位使用者試用，依回饋改了通知文字；12-16 加「查即時叫號」與「快輪到了」 |
| 部署（Cloud Run 入口、VM 上的服務） | 完成（2026-12-14）：VM 上的服務 `vghtc-agent` 和 Cloud Run 入口 `vghtc-front` 都在執行，收集器沒有中斷；模型檔在 VM（Python 3.11）載得進來。2026-12-15 起收發真的 LINE 訊息 |
| 資安檢查 | 2026-12-15 用 gitleaks、semgrep、pip-audit 加人工檢查。已修正：單行超過 80 字直接拒絕。處理中：入口提前驗簽、單一帳號的推播上限、備份保存期限 |
| 尚未完成 | LLM 公告分類與說明文字（目前用固定樣板）；侵擾率與真人過號率（只有 2 位試用者） |
