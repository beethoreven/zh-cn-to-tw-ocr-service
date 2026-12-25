# 中文

## 劇本殺繁化助手 — 本機 OCR 服務

只在使用者本機執行的小型 HTTP 服務，由桌面版 App（`zh-cn-to-tw-mac` 的 11+ 那包、`zh-cn-to-tw-windows`）當子行程啟動。這份文件分成兩個獨立的部分，請依需求閱讀:

- **[專案報告](#專案報告)**：為什麼 OCR 要獨立成一支本機服務、辨識流程怎麼設計。
- **[架設 SOP](#架設-sop)**：本機執行、打包成獨立執行檔的步驟。

這兩部分刻意分開，不要交叉閱讀；報告是背景知識，SOP 是操作手冊。

---

## 專案報告

### 為什麼需要這支服務

後端 `zh-cn-to-tw-backend` 部署在 Render 免費方案（0.1 CPU、512 MB 記憶體），OCR 模型第一次推論就要兩三 GB 記憶體，跑不起來；付費方案對這個專案不划算。所以 OCR 搬到使用者自己的機器上執行，其餘（資料庫、LLM 金鑰、登入、管理介面、簡轉繁與 LLM 處理）留在後端。

### 系統架構

```
zh-cn-to-tw/                     ← meta-repo，本機開發統一入口，本身不部署
├── zh-cn-to-tw-backend/         ← 後端 API，部署到 Render（Flask）
├── zh-cn-to-tw-web/             ← 前端，被桌面版 App 內嵌，直接呼叫這支服務
├── zh-cn-to-tw-mac/             ← macOS 桌面殼，11+ 那包內嵌這支服務
├── zh-cn-to-tw-windows/         ← Windows 桌面殼，內嵌這支服務
└── zh-cn-to-tw-ocr-service/     ← 本 repo
```

同一份原始碼在 Mac 與 Windows 上各自用 PyInstaller 打包，放進兩個桌面殼。

### 職責範圍（刻意畫得很窄）

- `POST /ocr/pdf/start`：收 PDF，立刻回一個 `job_id`，實際辨識在背景執行緒跑。
- `GET /ocr/pdf/status/<job_id>`：查詢進度（目前階段、目前頁數／總頁數），完成時附上每頁的文字，以及要請人對照原檔確認的位置。
- `GET /health`：就緒探測，不算活動、不重置閒置計時器。
- **不連資料庫、不碰任何 API 金鑰**：權限、額度這些規則全部留在後端，不會因為多了這支本機服務而被繞過。

用「先回 `job_id`、再輪詢」而不是一個請求等到整份做完：大檔案要跑很久，使用者要看得到進度，才分得出是在處理還是卡住了。

### 進度回報：模型載入是獨立的一步

模型在第一次辨識時才載入，要花一段時間。如果不特別處理，這段時間會藏在「第一頁的辨識」裡，前端看到的是「第 0/N 頁」停住不動，跟當掉沒兩樣；服務又是用到才開的，每次都要付這個代價。所以 job 狀態有一個 `phase` 欄位（`preparing` → `loading_model` → `ocr`），前端依這個欄位顯示正在做什麼。

### 頁面前處理：封面偵測與切割左右頁

OCR 之前，頁面依序經過兩個可選步驟，由前端的兩個開關控制。Mac 10.15 那包的 `TesseractOCRManager.swift` 用同樣的順序與算法實作。

1. **偵測首頁是否為封面**（預設開）：比較第 1、2 頁的墨水覆蓋率與飽和度（`ocr_utils/cover_detect.py`），判定為封面就拿掉第 1 頁。
2. **切割左右頁格式**（預設關）：有些劇本把攤開的兩頁掃成一張橫式圖。開關打開就把每一張從正中間切開，左半是前一頁、右半是後一頁（`ocr_utils/pdf_to_images.py` 的 `split_left_right_pages`）。

切割**刻意不做自動偵測**：一般直式劇本的頁面也可能中間剛好有一條空白，左右頁的檔案裡也會有半邊幾乎全白的頁面，逐頁判斷會誤切或漏切。所以由使用者判斷檔案格式，打開就整份切；預設一定要關，直式劇本被誤切的話，每一頁的文字都會從中間斷掉。切點固定在 50%。

先做封面偵測、再切割，因為封面偵測比的是原始的第 1、2 張。副作用：左右頁格式的檔案如果第 2 張剛好有半邊全白，第 1 張可能被誤判成封面，遇到時要關掉封面偵測。

### 補回整頁偵測漏掉的行

整頁偵測會漏掉整行文字，而且沒有任何錯誤或警告；後面的處理會把前後句接起來，校對時很難發現少了一句。認錯字後面還有校對把關，漏掉一行卻可能再也沒人發現，所以這裡的取捨一律是寧可多收。常漏的有兩種：手機拍的書頁靠近裝訂處、整行傾斜或彎曲的行；以及段落最後只剩兩三個字、或單獨佔一行的章節編號這種孤立的短行（引擎會先把整頁縮小再偵測，縮小後太小）。

每一頁在整頁辨識之後再補兩步（`ocr_utils/ocr_engine.py` 的 `_recover_missed_lines`）：

1. **整頁切左右兩半再偵測一次**（中間留重疊帶，門檻放低，只做偵測）。每段只有半行長、接近直線，斜行就框得到。左右兩半在重疊帶裡高度對得上的框是同一行，接成整行（`ocr_utils/line_layout.py` 的 `pair_half_segments`）。
2. **每個行距偏大的空檔再偵測一次**：行距達到這一頁中位數 1.6 倍的空檔全部裁出來，同樣切兩半偵測。空檔只有幾行高，縮小的倍率小很多，等於用更高的解析度看那一塊。同一頁的空檔疊成一張圖一次偵測，比一個空檔一張圖快很多，找到的行相同。

找到的框只留還沒讀到的（用行的中線判斷，不用外接矩形：傾斜的相鄰兩行，外接矩形會大幅重疊），裁成拉直的橫條圖辨識，信心達到 0.5 就補進結果，再跟原本的行一起依閱讀順序排列。

幾個做法的理由：

- **只多做偵測，不整頁重新辨識**：一頁的時間大部分花在辨識。
- **切半比單純降低整頁門檻準**：整行長的斜框裁出來的字是歪的，辨識結果是亂字；切半之後每段接近水平。
- **左右兩段分別拉直再接，不合成一個四邊形**：書頁彎曲時整行是一條曲線，合成一個四邊形會切到字。也不把兩半各自辨識出來的文字做字串接合，重疊帶邊緣被切到的字兩邊會認成不同的字。
- **太小的框先撐回一個行高再辨識**（`grow_to_line_height`）：孤立短行的框常常只圈到筆畫最密的一小塊，照框裁圖辨識不出東西。
- **閱讀順序用行的中線換算到頁面中央的高度來排**（`sort_reading_order`）：傾斜的頁面上，外接矩形的上緣不能直接比。

### 請人對照原檔確認的位置

辨識完每一頁會回報兩種位置（`ocr_utils/line_layout.py` 的 `find_hints`）：

- **認不清楚的行**（`kind: "unclear"`）：補進來的行裡辨識信心不到 0.8 的。字已經放進結果，但可能錯很多。只回報落在正文欄位裡的。
- **可能漏行**（`kind: "gap"`）：補完之後行距還是偏大的地方，排除長得像正常版面的情況（缺口下面是置中的標題或頁碼、缺口在正文開始之前、看起來像段落交界）。

結果放在 job 狀態的 `possible_missing`，每一筆是 `{kind, page, pdf_page, half, line, before, after, text}`：`page` 是輸出的第幾頁，`pdf_page` 是原始 PDF 的頁碼（拿掉封面、切割左右頁時兩者不同），`half` 是切割時的 `left`／`right`。`gap` 的 `line` 是缺口前一行的行號、`before`／`after` 是缺口前後兩行；`unclear` 的 `line` 是那一行自己的行號、`text` 是辨識出來的文字。前端把它列在 Stage 1 的進度下方。

「可能漏行」只是提示，兩個方向都會錯：頁面最上面第一行不見不會標；版面本來就留白的地方（例如插圖）會被標出來。

### 服務生命週期：用到才開、用完就關

什麼時候啟動、關閉完全由桌面殼與前端決定，這支服務自己只留兩個保險：

- **閒置逾時自我關閉**：看的是「有沒有 job 在跑」，不是「多久沒收到請求」，一個跑很久、沒人在輪詢的 job 不會被誤判成閒置。
- **孤兒行程看門狗**：每隔幾秒確認自己的 parent pid 有沒有變，桌面殼被系統直接砍掉時自我結束，不留下佔著 port 和記憶體的孤兒行程。這在 macOS 有效；Windows 不會重新掛接孤兒行程的 parent，那邊由殼用 Job Object 保證，看門狗留著不影響 Windows。

### 安全性

- `/ocr/pdf/start` 要求 `X-OCR-Token` header 帶上殼啟動服務時給的隨機 token。同一台機器上的其他程式或網頁都碰得到 localhost 的這個 port，用一個只有殼知道的隨機值防止冒充。
- 請求帶的 `dpi` 必須介於 100–400，超出範圍回 400：一個很大的 dpi 會配置一張巨大的點陣圖，一頁就能吃掉好幾 GB 記憶體。
- 一頁最多畫成 4,000 萬像素（大於 A3 用 400 dpi），超過就自動降低那一頁的解析度並寫進紀錄：頁面的尺寸是 PDF 自己寫的，只限制 dpi 擋不住宣告成好幾公尺見方的頁面。
- CORS 放行清單要涵蓋桌面殼載入網頁的每一種方式，漏了任何一種，桌面版打這支服務的請求都會被擋：
  - `https://zh-cn-to-tw.example`：Windows 版（WebView2 虛擬主機）。
  - `zhcntotw://app`：Mac 版（自訂 scheme）。
  - `null`：用 `file://` 載入網頁的舊版桌面殼。
  
  這份清單要跟 `zh-cn-to-tw-backend` 的 CORS 設定一致，兩邊一起改。

### 為什麼用 rapidocr_onnxruntime

paddlepaddle 的 pip wheel 假設 CPU 有 AVX2，在沒有 AVX2 的 CPU 上（入門款的 Pentium／Celeron 即使是近幾年的也常沒有）一載入就讓整個程式崩潰，連例外都攔不住。`rapidocr_onnxruntime` 用 ONNXRuntime 推論，內建的模型就是 PP-OCRv4 轉成的 ONNX 格式，辨識品質相同，不要求 AVX2，打包結果也小很多。Mac 與 Windows 共用同一個引擎，不維護兩套。

### 檔案結構

```
app.py                  HTTP 服務入口：路由、背景工作、閒置逾時、孤兒看門狗
configs/config.py       設定值與環境變數
ocr_utils/
  pdf_to_images.py      PDF 轉圖片、切割左右頁
  cover_detect.py       封面偵測
  ocr_engine.py         RapidOCR 呼叫、補回漏掉的行
  line_layout.py        行的配對、閱讀順序、請人確認的位置
packaging/ocr_service.spec  PyInstaller 打包設定
requirements.in / requirements.txt              執行用套件（.txt 含雜湊）
requirements-build.in / requirements-build.txt  打包用套件（.txt 含雜湊）
.python-version         Python 版本（3.12）
```

### 已知限制

- 只辨識簡體中文為主的劇本，模型是 RapidOCR 內建的中文模型。
- 「可能漏行」的提示會有誤報與漏報（見上面）。
- 在 macOS 上第一次啟動時，系統要先檢查打包結果裡上百個執行檔，可能要一兩分鐘；之後就快了。

---

# 架設 SOP / Setup Guide

## 本機執行

Python 一律用 **3.12**（寫在 `.python-version`），開發與打包用同一版。

- **macOS**：用 [uv](https://docs.astral.sh/uv/) 安裝的 3.12，或 python.org 的安裝檔。打包時直譯器會一起被包進 App，它自己支援的最低系統要在 macOS 11 以下；pyenv、Homebrew 在新系統上自己編的 Python 只支援編譯它的那個系統版本，包出來在舊系統上跑不起來。
- **Windows**：python.org 的 3.12 安裝檔（會一起裝 `py` 啟動器）。

venv（虛擬環境）是專案專用的一份 Python 套件資料夾，放在這個 repo 底下的 `venv/`（不進版控）。

macOS：

```bash
uv python install 3.12
"$(uv python find 3.12)" -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python3 app.py
```

Windows：

```powershell
py -3.12 -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

啟動後 stdout 會印出 `OCR_SERVICE_PORT=<port>`：沒設 `OCR_SERVICE_PORT` 時由系統配一個空的 port。

測試（本機沒設 `OCR_SERVICE_TOKEN` 時不驗證 token）：

```bash
curl -X POST http://127.0.0.1:<port>/ocr/pdf/start -F "file=@test.pdf"
```

```bash
curl http://127.0.0.1:<port>/ocr/pdf/status/<job_id>
```

## 打包成獨立執行檔（PyInstaller）

macOS：

```bash
uv python install 3.12
"$(uv python find 3.12)" -m venv venv
source venv/bin/activate
pip install -r requirements.txt -r requirements-build.txt
pyinstaller packaging/ocr_service.spec --noconfirm
```

Windows：

```powershell
py -3.12 -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-build.txt
pyinstaller packaging\ocr_service.spec --noconfirm
```

打包結果在 `dist/zh-cn-to-tw-ocr-service/`，是完全自足的資料夾，執行時不需要 Python 也不需要 venv。打包到 App 裡的流程由兩個桌面殼的打包腳本負責（Mac 用 meta-repo 根目錄的 `build_mac_dmg.sh`，Windows 用 `build_app_exe.bat`），它們會先照 requirements 檔同步 venv 再打包。

- `requirements.txt` 與 `requirements-build.txt` 連同間接相依與每個檔案的雜湊一起鎖住，雜湊對不上 pip 會拒絕安裝。不要手改：要新增或升級套件，改 `requirements.in`／`requirements-build.in`，再照檔案開頭的指令用 `uv pip compile` 重新產生，兩個都要重新產生。同一份檔案涵蓋 Mac 與 Windows。
- 打包用的 venv 一定要是這個 repo 自己的 `venv/`。PyInstaller 包進去的是 venv 裡實際裝著的版本，不是 requirements 檔寫的版本。

## 環境變數

| 變數 | 說明 |
|---|---|
| `OCR_SERVICE_PORT` | 監聽的 port，沒設就讓系統配一個空的 |
| `OCR_SERVICE_TOKEN` | `/ocr/pdf/start` 要求的驗證 token，沒設就不驗證（本機開發用） |
| `OCR_SERVICE_IDLE_TIMEOUT_MINUTES` | 沒有 job 在跑多久之後自我關閉，單位分鐘，預設 30 |
| `PDF_RENDER_DPI` | 請求沒帶 `dpi` 時 PDF 轉圖片的解析度，預設 200 |
| `OCR_DET_BOX_THRESH_DEFAULT` | 請求沒帶 `box_thresh` 時的偵測框門檻，預設 0.3（理由見 `configs/config.py`） |
| `COVER_DETECT_DEFAULT` | 請求沒帶 `detect_cover` 時要不要做封面偵測，預設 `true` |
| `COVER_DETECT_DARK_RATIO_THRESHOLD` | 封面偵測：首頁墨水覆蓋率超過這個值就判定為封面，預設 0.35 |
| `COVER_DETECT_SATURATION_THRESHOLD` | 封面偵測：首頁平均飽和度（0–255）超過這個值就判定為封面，預設 20 |
| `COVER_DETECT_RELATIVE_MARGIN` | 封面偵測：首頁的墨水覆蓋率或飽和度達到第 2 頁的幾倍就判定為封面，預設 1.5 |
| `SPLIT_LEFT_RIGHT_DEFAULT` | 請求沒帶 `split_left_right` 時要不要切割左右頁，預設 `false` |

這些變數只在手動執行服務時有作用：桌面殼啟動服務時只傳 `OCR_SERVICE_TOKEN`，其他一律是預設值。前端每次都會明確帶 `dpi`、`detect_cover`、`split_left_right`、`box_thresh`，名字帶 `_DEFAULT` 的變數只在請求沒帶對應欄位時（例如用 curl 測試）才生效。

---

# English

## Script Murder Mystery Traditionalization Assistant — Local OCR Service

A small HTTP service that runs only on the user's machine, started as a subprocess by the desktop apps (the 11+ build of `zh-cn-to-tw-mac`, and `zh-cn-to-tw-windows`). This document has two independent parts:

- **[Project Report](#project-report)**: why OCR is a separate local service and how the recognition pipeline is designed.
- **[Setup Guide](#setup-guide)**: steps to run it locally and package it as a standalone executable.

The two parts are deliberately separate; the report is background, the guide is the manual.

---

## Project Report

### Why This Service Exists

The backend `zh-cn-to-tw-backend` runs on Render's free tier (0.1 CPU, 512 MB memory), and the OCR model needs two to three GB on its first inference, so it cannot run there; a paid tier is not worth it for this project. OCR therefore moved to the user's own machine, and everything else (database, LLM keys, sign-in, admin, conversion and LLM processing) stays on the backend.

### System Architecture

```
zh-cn-to-tw/                     ← meta-repo, local development entry point, not deployed
├── zh-cn-to-tw-backend/         ← backend API, deployed to Render (Flask)
├── zh-cn-to-tw-web/             ← frontend, embedded in the desktop apps, calls this service directly
├── zh-cn-to-tw-mac/             ← macOS shell; the 11+ build embeds this service
├── zh-cn-to-tw-windows/         ← Windows shell; embeds this service
└── zh-cn-to-tw-ocr-service/     ← this repo
```

The same source is packaged with PyInstaller separately on Mac and Windows and placed in both desktop shells.

### Scope (Deliberately Narrow)

- `POST /ocr/pdf/start`: receives a PDF and immediately returns a `job_id`; recognition runs in a background thread.
- `GET /ocr/pdf/status/<job_id>`: progress (current phase, current page / total pages), and on completion each page's text plus positions to check against the original.
- `GET /health`: readiness probe; does not count as activity or reset the idle timer.
- **No database, no API keys**: permission and quota rules all stay on the backend and cannot be bypassed through this local service.

It uses "return a `job_id`, then poll" rather than one request that waits for the whole file: large files take a long time, and users need to see progress to tell processing from a hang.

### Progress Reporting: Model Loading Is Its Own Step

The model is loaded on the first recognition call, which takes a while. Without special handling that time would hide inside "recognising page one", and the frontend would show "page 0/N" frozen, indistinguishable from a crash; since the service starts on demand, that cost is paid every time. So the job status has a `phase` field (`preparing` → `loading_model` → `ocr`), and the frontend shows what is happening from it.

### Page Pre-processing: Cover Detection and Left/Right Splitting

Before OCR, pages pass through two optional steps in order, controlled by two frontend switches. The Mac 10.15 build's `TesseractOCRManager.swift` implements the same order and algorithms.

1. **Detect whether the first page is a cover** (on by default): compares ink coverage and saturation of pages 1 and 2 (`ocr_utils/cover_detect.py`) and drops page 1 if it is judged a cover.
2. **Split left/right pages** (off by default): some scripts scan an open spread as one landscape image. With the switch on, each image is cut down the middle, the left half becoming the earlier page and the right half the later (`split_left_right_pages` in `ocr_utils/pdf_to_images.py`).

Splitting **deliberately has no automatic detection**: ordinary portrait pages can happen to have a blank strip down the middle, and spread files contain pages with one half nearly blank, so per-page detection would split wrongly or miss pages. The user decides the file's format and the switch splits the whole file; it must be off by default, since a wrongly split portrait script would have every page's text broken in half. The cut is always at 50%.

Cover detection runs before splitting because it compares the original first two images. Side effect: in a spread file whose second image has a nearly blank half, the first image may be wrongly judged a cover; turn cover detection off in that case.

### Recovering Lines Full-Page Detection Misses

Full-page detection can miss whole lines with no error or warning; later processing joins the surrounding sentences, and proofreading rarely notices a missing sentence. Misread characters still go through proofreading, but a missing line may never be noticed, so the trade-off here is always to collect more rather than less. Two kinds are often missed: lines near the binding of a phone-photographed page that are tilted or curved; and isolated short lines such as a paragraph's last two or three characters or a chapter number on its own line (the engine shrinks the whole page before detecting, and they become too small).

After full-page recognition, each page gets two extra steps (`_recover_missed_lines` in `ocr_utils/ocr_engine.py`):

1. **Detect again on the left and right halves** (with an overlap band in the middle, a lower threshold, detection only). Each segment is only half a line long and nearly straight, so tilted lines get boxed. Boxes from the two halves whose heights match inside the overlap band are the same line and are joined (`pair_half_segments` in `ocr_utils/line_layout.py`).
2. **Detect again in every wide gap**: every gap at least 1.6 times the page's median line spacing is cropped and also split in halves for detection. A gap is only a few lines tall, so it is shrunk far less, effectively seen at higher resolution. The gaps of one page are stacked into one image and detected at once, much faster than one image per gap with the same lines found.

Only boxes not already read are kept (judged by the line's centre line, not the bounding rectangle: the rectangles of tilted neighbouring lines overlap heavily); they are cropped into straightened strips and recognised, added if confidence reaches 0.5, and sorted into reading order with the original lines.

Reasons for these choices:

- **Only extra detection, no second full recognition**: most of a page's time goes into recognition.
- **Splitting in halves beats lowering the full-page threshold**: a full-length tilted box crops skewed characters that recognise as gibberish; halves are nearly horizontal.
- **The two halves are straightened separately and then joined, not merged into one quadrilateral**: on a curved page a line is a curve, and one quadrilateral would cut through characters. Nor are the texts recognised from each half spliced as strings: characters cut at the edge of the overlap band are read differently by each side.
- **Boxes that are too small are grown to one line height before recognition** (`grow_to_line_height`): boxes around isolated short lines often cover only the densest strokes, and cropping just the box recognises nothing.
- **Reading order uses each line's centre line projected to the page's middle** (`sort_reading_order`): on a tilted page, top edges of bounding rectangles cannot be compared directly.

### Positions to Check Against the Original

After each page, two kinds of positions are reported (`find_hints` in `ocr_utils/line_layout.py`):

- **Unclear lines** (`kind: "unclear"`): recovered lines with recognition confidence below 0.8. The text is in the result but may contain many errors. Only lines inside the body column are reported.
- **Possible missing lines** (`kind: "gap"`): places where line spacing is still too wide after recovery, excluding cases that look like normal layout (a centred heading or page number below the gap, a gap before the body text starts, what looks like a paragraph boundary).

Results are in the job status's `possible_missing`, each entry `{kind, page, pdf_page, half, line, before, after, text}`: `page` is the output page number, `pdf_page` the original PDF page (they differ when a cover is dropped or pages are split), `half` is `left` / `right` when splitting. For `gap`, `line` is the line number before the gap and `before` / `after` the lines either side; for `unclear`, `line` is that line's own number and `text` the recognised text. The frontend lists them under Stage 1's progress.

"Possible missing line" is only a hint and can be wrong both ways: a missing first line at the top of a page is not flagged, and deliberate white space (e.g. an illustration) can be flagged.

### Service Lifecycle: Start on Use, Stop When Done

When to start and stop is decided entirely by the desktop shell and the frontend; the service itself keeps only two safeguards:

- **Idle self-shutdown**: based on "is any job running", not "how long since the last request", so a long job nobody is polling is not mistaken for idleness.
- **Orphan watchdog**: every few seconds it checks whether its parent pid has changed, and exits if the desktop shell was killed outright, so no orphan holds a port and memory. This works on macOS; Windows does not reparent orphans, so there the shell guarantees it with a Job Object, and the watchdog does no harm on Windows.

### Security

- `/ocr/pdf/start` requires an `X-OCR-Token` header carrying the random token the shell gave when starting the service. Other programs or web pages on the same machine can reach this localhost port, and a random value only the shell knows prevents impersonation.
- A request's `dpi` must be between 100 and 400, otherwise 400 is returned: a huge dpi would allocate a giant bitmap eating several GB of memory for one page.
- A page is rendered to at most 40 million pixels (more than A3 at 400 dpi); beyond that its resolution is lowered and noted in the log. Page size is whatever the PDF declares, so limiting dpi alone does not stop a page several metres wide.
- The CORS allow-list must cover every way the desktop shells load the page; missing one blocks every request from that desktop build:
  - `https://zh-cn-to-tw.example`: the Windows build (WebView2 virtual host).
  - `zhcntotw://app`: the Mac build (custom scheme).
  - `null`: older desktop shells that load the page from `file://`.
  
  This list must match the CORS settings of `zh-cn-to-tw-backend`; change both together.

### Why rapidocr_onnxruntime

paddlepaddle's pip wheels assume the CPU has AVX2, and on CPUs without it (entry-level Pentium / Celeron chips often lack it, even recent ones) loading it crashes the whole program, beyond the reach of exception handling. `rapidocr_onnxruntime` runs inference with ONNXRuntime, and its bundled models are PP-OCRv4 converted to ONNX, so recognition quality is the same, AVX2 is not required, and the packaged result is much smaller. Mac and Windows share one engine rather than maintaining two.

### File Structure

```
app.py                  HTTP service entry: routes, background jobs, idle timeout, orphan watchdog
configs/config.py       settings and environment variables
ocr_utils/
  pdf_to_images.py      PDF to images, left/right splitting
  cover_detect.py       cover detection
  ocr_engine.py         RapidOCR calls, recovering missed lines
  line_layout.py        line pairing, reading order, positions to check
packaging/ocr_service.spec  PyInstaller spec
requirements.in / requirements.txt              runtime packages (.txt with hashes)
requirements-build.in / requirements-build.txt  packaging packages (.txt with hashes)
.python-version         Python version (3.12)
```

### Known Limitations

- It targets mainly Simplified Chinese scripts, using RapidOCR's bundled Chinese models.
- "Possible missing line" hints have false positives and false negatives (see above).
- On macOS the first launch makes the system check the hundreds of executables in the packaged output, which can take a minute or two; later launches are fast.

---

# Setup Guide

## Running Locally

Always use Python **3.12** (in `.python-version`), the same for development and packaging.

- **macOS**: a 3.12 installed with [uv](https://docs.astral.sh/uv/), or the python.org installer. The interpreter is bundled into the app, so its own minimum supported system must be macOS 11 or lower; Pythons that pyenv or Homebrew compile on a new system only support that system version and will not run on older ones once packaged.
- **Windows**: the python.org 3.12 installer (it also installs the `py` launcher).

A venv (virtual environment) is a project-only folder of Python packages, kept at `venv/` in this repo (not under version control).

macOS:

```bash
uv python install 3.12
"$(uv python find 3.12)" -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python3 app.py
```

Windows:

```powershell
py -3.12 -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
python app.py
```

On start it prints `OCR_SERVICE_PORT=<port>` to stdout; without `OCR_SERVICE_PORT` the system assigns a free port.

To test (the token is not checked when `OCR_SERVICE_TOKEN` is unset locally):

```bash
curl -X POST http://127.0.0.1:<port>/ocr/pdf/start -F "file=@test.pdf"
```

```bash
curl http://127.0.0.1:<port>/ocr/pdf/status/<job_id>
```

## Building a Standalone Executable (PyInstaller)

macOS:

```bash
uv python install 3.12
"$(uv python find 3.12)" -m venv venv
source venv/bin/activate
pip install -r requirements.txt -r requirements-build.txt
pyinstaller packaging/ocr_service.spec --noconfirm
```

Windows:

```powershell
py -3.12 -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-build.txt
pyinstaller packaging\ocr_service.spec --noconfirm
```

The output is `dist/zh-cn-to-tw-ocr-service/`, a fully self-contained folder that needs neither Python nor a venv to run. Packaging it into the apps is handled by the desktop shells' scripts (`build_mac_dmg.sh` at the meta-repo root for Mac, `build_app_exe.bat` for Windows), which sync the venv to the requirements files first.

- `requirements.txt` and `requirements-build.txt` pin indirect dependencies and every file's hash; pip refuses to install on a mismatch. Do not edit them by hand: to add or upgrade a package, edit `requirements.in` / `requirements-build.in` and regenerate both with `uv pip compile` as described at the top of each file. The same files cover Mac and Windows.
- The packaging venv must be this repo's own `venv/`. PyInstaller bundles what is actually installed in the venv, not what the requirements files say.

## Environment Variables

| Variable | Description |
|---|---|
| `OCR_SERVICE_PORT` | port to listen on; if unset, the system assigns a free one |
| `OCR_SERVICE_TOKEN` | token required by `/ocr/pdf/start`; if unset, not checked (local development) |
| `OCR_SERVICE_IDLE_TIMEOUT_MINUTES` | minutes with no running job before self-shutdown, default 30 |
| `PDF_RENDER_DPI` | PDF-to-image resolution when a request has no `dpi`, default 200 |
| `OCR_DET_BOX_THRESH_DEFAULT` | detection box threshold when a request has no `box_thresh`, default 0.3 (reason in `configs/config.py`) |
| `COVER_DETECT_DEFAULT` | whether to detect covers when a request has no `detect_cover`, default `true` |
| `COVER_DETECT_DARK_RATIO_THRESHOLD` | cover detection: first page is a cover if ink coverage exceeds this, default 0.35 |
| `COVER_DETECT_SATURATION_THRESHOLD` | cover detection: first page is a cover if mean saturation (0–255) exceeds this, default 20 |
| `COVER_DETECT_RELATIVE_MARGIN` | cover detection: first page is a cover if its ink coverage or saturation reaches this multiple of page 2's, default 1.5 |
| `SPLIT_LEFT_RIGHT_DEFAULT` | whether to split left/right pages when a request has no `split_left_right`, default `false` |

These only matter when running the service by hand: desktop shells pass only `OCR_SERVICE_TOKEN`, so everything else is at its default. The frontend always sends `dpi`, `detect_cover`, `split_left_right` and `box_thresh`, so the `_DEFAULT` variables only apply when a request omits the field (e.g. testing with curl).
