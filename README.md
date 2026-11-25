# 中文

## 劇本殺繁化助手 — 本機 OCR 服務

只在使用者本機執行的小型 HTTP 服務，由桌面版 App（`zh-cn-to-tw-mac`）啟動時當內嵌引擎子行程拉起來。這份文件分兩部分：

- **[專案報告](#專案報告)**：為什麼 OCR 要獨立成一支本機服務、打包上踩過的坑。
- **[架設 SOP](#架設-sop)**：本機開發、打包成獨立執行檔的完整步驟。

---

## 專案報告

### 為什麼需要這支服務

`zh-cn-to-tw-backend` 部署在 Render 免費方案（0.1 CPU、512MB RAM），實測無法穩定跑 PaddleOCR——OOM、CPU 配額耗盡被判定無回應、特定主機 CPU 不支援 PP-OCRv4 用到的向量化指令導致 SIGILL。PaddleOCR 光是第一次推論就會把 RSS 衝到 2.6-2.8GB，遠超過免費方案上限，付費方案在這個低毛利專案上不可行。解法是把 OCR 這一段搬到使用者自己的機器上執行，其餘（DB、Gemini/Claude API 金鑰、登入、管理員介面、job/review 狀態、OpenCC+LLM 潤飾）維持在 Render 不變。完整的資源限制細節見 `zh-cn-to-tw-backend` README。

### 職責範圍（刻意畫得很窄）

- `POST /ocr/pdf/start`：收 PDF，立刻回一個 `job_id`，實際辨識丟到背景執行緒跑。
- `GET /ocr/pdf/status/<job_id>`：查詢進度，含目前階段（見下方「進度回報」）、目前頁數/總頁數，完成時附上每頁辨識出來的文字，以及要請人對照原檔確認的位置（見下方「請人對照原檔確認的位置」）。
- `GET /health`：就緒探測，不算活動、不重置閒置計時器。
- **不連 DB、不碰任何 API 金鑰**——job/review 擁有權檢查、管理員權限、個人專案額度限制等規則全部留在 `zh-cn-to-tw-backend`，不會因為多了這支本機服務而被繞過。

原本是單一個 `POST /ocr/pdf` request 等到整份 PDF 都做完才回應——大檔案/高 DPI 時前端會長時間停在同一句「本機 OCR 辨識中」動也不動，使用者分不出是在正常處理還是卡死了。改成跟 `zh-cn-to-tw-backend` 的 job manager 一樣的模式：先回 `job_id`，前端輪詢進度。

### 進度回報：把模型載入從「藏在第一頁裡」拉出來

PaddleOCR 的模型不是 process 啟動時就載入，是第一次真的呼叫辨識時才載入——這一步實測要 25 秒左右（不同機器差異很大），而且會把記憶體從 26MB 拉到 393MB。如果不特別處理，這 25 秒會直接藏在「第一頁的辨識」裡，前端輪詢看到的就是「第 0/N 頁」停住不動 25 秒，跟當掉沒兩樣——尤其現在服務是用到才開的（見下方），每次上傳都要重新付一次這個代價，更容易讓人誤判成沒啟動成功。

解法是把模型載入拉成一個明確的步驟，job 狀態多一個 `phase` 欄位（`preparing` → `loading_model` → `ocr`），前端依這個欄位顯示對應的文字，不是等第一頁跑完才有反應。

### 頁面前處理：封面偵測與切割左右頁

OCR 之前，頁面圖片依序經過兩個可選步驟，由前端兩個開關控制。10.15 分流的 `zh-cn-to-tw-mac/Legacy/.../TesseractOCRManager.swift` 用同樣的順序、同樣的算法實作。

1. **偵測首頁是否為封面**（預設開）：拿第 1、2 頁比墨水覆蓋率跟飽和度（`ocr_utils/cover_detect.py`），判定為封面就拿掉第 1 頁。
2. **切割左右頁格式**（預設關，2026-10-03 新增）：有些劇本是把攤開的兩頁掃成一張橫式圖（例如 595×433），左右各有完整的頁首與頁碼，中間是空白的裝訂邊。開關打開就把每一張從正中間切開，左半是前一頁、右半是後一頁（4 張橫式 → 8 頁直式），再進 OCR（`ocr_utils/pdf_to_images.py` 的 `split_left_right_pages`）。

切割**刻意不做任何偵測**。一開始評估過用「橫式長寬比 + 中間有空白帶 + 左右兩半都有內容」自動判斷，但實測兩個問題：一般直式劇本的頁面也可能剛好中間有一條空白（一份 24 頁的劇本裡，有 10 頁的中央有寬度 ≥1.5% 的空白帶），而同一份左右頁檔案裡也會有半邊幾乎全白的頁面（例如只有一個章節標題），逐頁判斷會漏切。最後決定由使用者自己判斷檔案格式，開關打開就整份切——所以預設一定要關，一般直式劇本被誤切的話，每一頁的文字都會從中間斷掉。切點固定在 50%：範例檔的中縫落在寬度 45%–55% 之間，正中間一定是空白處。

順序是先封面、後切割，因為封面偵測比對的是原始的第 1、2 張。已知的副作用：左右頁格式的檔案裡，如果第 2 張剛好有半邊幾乎全白，它的墨水量會偏低，第 1 張就可能因為相對門檻（1.5 倍）被誤判成封面拿掉——範例檔就撞到這個情況，遇到時要關掉封面偵測。

### 補回整頁偵測漏掉的行

整頁偵測會漏掉整行文字，沒有任何錯誤或警告；後面的 LLM 潤飾會把前後句接起來，校對時很難發現中間少了一句。認錯字後面還有校對把關，漏掉一行卻很可能再也沒有人發現，所以這一段的取捨一律是寧可多收。實測漏掉的有兩種：

- **傾斜、彎曲的行**：手機拍的書頁，靠近裝訂處的文字行會整行傾斜、甚至沿著書頁彎曲，候選框分數偏低、過不了門檻。確認是偵測階段沒框到、不是辨識結果被濾掉：把辨識信心的門檻降到 0 那一行還是沒有，提高解析度或加強對比也沒用。
- **孤立的短行**：段落最後只剩「了。」兩個字的一行、單獨佔一行的章節編號「4.」。引擎會先把整頁縮到長邊 2000 再偵測，縮小後這種行太小——那個「4.」在整頁的偵測機率圖上完全沒有反應；「了。」只圈到比字還小的框，照框裁出來的圖辨識結果是空字串。

每一頁在原本的整頁辨識之後再補兩步（`ocr_utils/ocr_engine.py` 的 `_recover_missed_lines`）：

1. **整頁切左右兩半再偵測一次**（中間各多看頁寬的 5%，形成重疊帶；門檻 0.1；只做偵測）。每一段只有半行長、接近直線，斜行就框得到。左半碰到右邊界的框、右半碰到左邊界的框，在重疊帶裡中線高度對得上的就是同一行，接成整行（`ocr_utils/line_layout.py` 的 `pair_half_segments`）。
2. **每個空檔再偵測一次**。上一步補完之後，行距達到這一頁行距中位數 1.6 倍的空檔（`wide_spacings`）全部裁出來，同樣切左右兩半偵測。段落之間的空行也算——從行距分不出空行跟漏行，所以不分，每一個都實際看過。空檔只有幾行高、半頁寬，縮圖的倍率只有整頁的三分之一左右，等於用將近三倍的解析度看那一塊。同一頁的空檔上下疊成一張圖一次偵測（`_detect_bands`）。

兩步找到的框都這樣處理：只留還沒讀到的（框的中線落在已讀到的行裡的比例不到一半；用中線與四邊形判斷，不用外接矩形的重疊面積——傾斜的相鄰兩行，外接矩形會重疊一半以上），裁成拉直的橫條圖辨識，信心達到 0.5 就補進結果，再跟第一次的行一起依閱讀順序排列。0.5 是辨識引擎自己對一般文字行的保留門檻，第一次整頁辨識用的也是它。補進來的行信心不到 0.8 的，另外回報成「認不清楚的行」（見下一節）。

幾個選擇的理由，都有實測：

- **只多做偵測，不整頁重新辨識**：一頁的時間大部分花在辨識。補行這兩步一頁多花約 8 秒（同一台機器上第一次辨識約 15–20 秒）。
- **空檔要疊成一張圖**：一個空檔一張圖的話，引擎會把每一張都放大到偵測模型的最小邊長（736），一頁五六個空檔等於多做十幾次整頁偵測，實測一頁要 16–33 秒；疊起來之後約 8 秒，找到的行相同。
- **切半比單純降低整頁門檻準**：整頁用 0.1 也框得到一部分漏掉的斜行，但框是整行長的斜四邊形，裁出來的字是歪的，辨識信心只有 0.55、內容是亂字；同一行切半之後信心 0.95 以上。
- **左右兩個框分別拉直再接，不合成一個四邊形**：書頁彎曲時整行是一條曲線，合成一個四邊形會從中間偏出去切到字（實測信心 0.57–0.89、後半句變成亂字），分段拉直後 0.89–1.00。也不把兩半各自辨識出來的文字做字串接合：重疊帶邊緣被切到的字，兩邊會認成不同的字，字串對不上就會重複或缺字。
- **太小的框先撐回行高再辨識**（`grow_to_line_height`）：孤立短行的框常常只圈到筆畫最密的一小塊，高度不到行高的一半。照框裁圖辨識出來是空字串或亂字（信心 0.04）；以框的中心撐回一個行高之後，同一個位置讀出「下。」，信心 0.90。

閱讀順序也改用行的中線換算到頁面中央的高度來排（`sort_reading_order`），不用外接矩形的上緣：傾斜的頁面上，同一列的左右兩段、或一長一短的相鄰兩行，外接矩形的上緣高度不能直接比。

### 請人對照原檔確認的位置

辨識完每一頁會回報兩種位置（`ocr_utils/line_layout.py` 的 `find_hints`）：

- **認不清楚的行**（`kind: "unclear"`）：補進來的行裡辨識信心不到 0.8 的。字已經放進結果，但可能錯很多（實測一行 0.78 的句子有一半的字認錯）。只回報落在正文欄位裡的，頁面邊緣拍到的隔壁頁文字不算。
- **可能漏行**（`kind: "gap"`）：補完之後行距還是偏大的地方。相鄰兩列的行距達到這一頁行距中位數的 1.6 倍就是候選，再排除長得像正常版面的情況：缺口下面是置中的標題或頁碼、缺口上面還沒出現過正文（頁首到正文的距離沒有基準可比）、以及行距不到 2.6 倍而且前後像段落交界（上一列沒寫到右邊界，或下一列有縮排）。留下來的主要是「上一列寫滿、下一列頂著左邊界接著寫，中間卻空了一行」，以及空了兩行以上的地方。行距一律用行的中線換算到頁面中央的高度來算，傾斜的頁面才比得準；單獨佔一行的章節編號也算一列，不然編號上下的兩個空檔會被加成一個大缺口。

結果放在 job 狀態的 `possible_missing` 欄位，跟 `pages` 一起在完成時回傳，每一筆是 `{kind, page, pdf_page, half, line, before, after, text}`：`page` 是輸出的第幾頁，`pdf_page` 是原始 PDF 的頁碼（封面被拿掉、切割左右頁時跟 `page` 不同），`half` 是切割左右頁時的 `left`／`right`。`kind` 是 `gap` 時 `line` 是缺口前一行在該頁的行號、`before`／`after` 是缺口前後兩行的文字；是 `unclear` 時 `line` 是那一行自己的行號、`text` 是辨識出來的文字。前端把它列在 Stage 1 的處理進度下方。

「可能漏行」只是提示，兩個方向都會錯：頁面最上面第一行不見不會標；版面本來就留白的地方（例如插圖、佔一行的圖案）會被標出來。
### 服務生命週期：用到才開、用完就關

這支服務本身不決定自己什麼時候啟動/關閉——完全由桌面殼跟網頁前端控制（見 `zh-cn-to-tw-mac`/`zh-cn-to-tw-web` README 的完整說明）。這支服務自己只保留兩個保險：

- **閒置逾時自我關閉**：檢查的是「有沒有 job 在 running」，不是單純「多久沒收到請求」——一個大檔案跑很久、沒人在輪詢的 job，不該被誤判成閒置而砍掉正在進行的工作。
- **孤兒行程看門狗**：每隔幾秒確認一次自己的 parent pid 有沒有變。桌面殼正常結束時會主動關掉這個子行程；這是萬一桌面殼是被系統直接砍掉（例如崩潰）的保險，parent 死掉後這個 process 會被作業系統重新掛到別的 parent 底下，一偵測到就自我了結，不留下孤兒 process 佔用 port 或吃記憶體。

### 安全性

`/ocr/pdf/start` 要求呼叫端在 `X-OCR-Token` header 帶出殼啟動這支服務時給的隨機 token。同一台機器上任何其他本機程式或頁面理論上都碰得到 localhost 的這個 port，用一個殼啟動時才產生、只有殼自己知道的隨機值來防止冒充呼叫。

CORS 放行清單要涵蓋桌面殼載入頁面的每一種方式，因為瀏覽器對跨來源請求送出的 `Origin` header 跟著載入方式走，漏了任何一種，桌面版打這支服務的每個請求都會被瀏覽器 CORS 擋下來：

- `"https://zh-cn-to-tw.example"`：2.0 起的 Windows 版，殼用 WebView2 虛擬主機對應載入頁面（見 `zh-cn-to-tw-windows` README）。
- `"zhcntotw://app"`：2.0 起的 Mac 版，殼用自訂 scheme 載入頁面。
- `"null"`：用 `file://` 載入頁面的桌面版，`Origin` header 字面上就是 `"null"`（實測撞過：`Origin null is not allowed by Access-Control-Allow-Origin`）。這支服務跟著 App 一起打包，Mac 版改成自訂 scheme 之前，打包進去的殼還是 `file://` 版，所以先留著。

這份清單要跟 `zh-cn-to-tw-backend` 的 CORS 設定保持一致，兩邊都要改——上面那次實測撞到的就是只改了後端、漏了這支服務。

### 為什麼從 paddleocr 換成 rapidocr_onnxruntime

2026-08-17：Windows 版開發初期，在一台真實的使用者機器（Intel Pentium Gold G5400，2018 年桌機晶片）上實測 `import paddle` 直接讓整個 process 崩潰——Windows 回報「動態連結程式庫 (DLL) 初始化例行程序失敗」，連 Python 的 `try/except` 都攔不住，是記憶體層級的崩潰，不是乾淨的例外。用 `py-cpuinfo` 直接查這顆 CPU 的指令集，確認沒有 `avx`/`avx2`/`fma`——paddlepaddle 官方 PyPI 上的 pip wheel 是假設 CPU 有 AVX2 才編譯的，沒有的話不是變慢，是直接跑不起來。

這不是單一台機器的特例，也不是新發現的問題——上面「為什麼需要這支服務」那段提到的、曾經在 Render 主機上遇過的 SIGILL 崩潰，就是同一類問題的前一次現身；當時的結論是「那是 Render 那台主機特定的問題，OCR 搬到使用者本機執行後就不會再遇到」，這次證明那個結論下錯了——問題不是「雲端 vs 本機」，是「這顆 CPU 有沒有 AVX2」，任何使用者自己的機器只要 CPU 沒有 AVX2 都會踩到，而 Pentium/Celeron 這類入門款 CPU，即使是近幾年出的，也常見被廠商刻意閹割掉 AVX2（這台 G5400 不是老古董，是 2018 年的桌機晶片）。

換成 `rapidocr_onnxruntime`（ONNXRuntime 為底的推論引擎）解決了這個問題，而且是同一組模型：RapidOCR 內建的就是 `ch_PP-OCRv4_det/rec_infer.onnx`——PP-OCRv4 本人轉存成 ONNX 格式，辨識品質理論上不變。在同一台無 AVX2 的機器上實測：`RapidOCR()` 初始化 0.4 秒、單頁推論約 5 秒，簡體、繁體文字都正確辨識出來，信心分數全部 >0.96，完全沒有 paddlepaddle 那種載入階段崩潰的問題。ONNXRuntime 本身在 ML 推論引擎裡就是以廣泛硬體/OS 相容性著稱，這次的實測結果符合這個名聲。

這是共用 repo（`zh-cn-to-tw-mac` 跟 `zh-cn-to-tw-windows` 都用同一份原始碼各自 PyInstaller 打包），這個決策同時影響兩個平台；Mac 版沒有實測撞過這個崩潰（Mac 上的 Intel/Apple Silicon CPU 目前用到的機型都有 AVX2 或本來就不受這個限制），但為了兩邊共用同一套邏輯、不要維護兩份 OCR 引擎，兩邊一起換。

### Windows 上的孤兒行程看門狗不可靠

上面「服務生命週期」那段的孤兒行程看門狗（輪詢 `os.getppid()` 有沒有變）在 Windows 上基本上失效：POSIX 系統（macOS/Linux）parent process 死掉後，子行程會被系統重新掛到別的 parent（通常是 init/launchd），`getppid()` 讀到的值真的會變；Windows 不會重新掛接子行程的 parent pid——那個值是建立當下就固定住的，parent 死了也不會變，除非剛好有新 process 巧合搶到同一個 pid。`zh-cn-to-tw-windows` 那邊改用 Windows 原生的 Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）當作對應的保險機制，殼死掉時系統核心會直接連坐砍掉這個子行程，不依賴這裡的輪詢邏輯——細節見 `zh-cn-to-tw-windows` 的 `ProcessJobObject.cs`。這個看門狗本身留著沒拿掉：Mac 版還是用它，拿掉對 Windows 沒有壞處也沒有好處（Job Object 已經是更可靠的保險），拿掉反而讓 Mac 版少一層保護。

### 已知限制

- Windows 版對應服務已經接上（`zh-cn-to-tw-windows`），細節見上面兩節。

---

# 架設 SOP / Setup Guide

## 本機開發

Python 一律用 3.12（`.python-version`），開發跟打包用同一版。macOS 用 [uv](https://docs.astral.sh/uv/) 安裝的 3.12（或 python.org 的安裝檔）：打包時直譯器會一起被包進 App，它自己的最低系統版本要在 macOS 11 以下；pyenv、Homebrew 在新系統上自己編的 Python 是跟著開發機的版本（例如 26），包出來在舊系統上跑不起來，`build_mac_dmg.sh` 會檢查並拒絕。Windows 用 python.org 的 3.12 安裝檔（會一起裝 `py` 啟動器）。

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

啟動後會在 stdout 印出 `OCR_SERVICE_PORT=<port>`——沒有帶 `OCR_SERVICE_PORT` 環境變數時，會讓作業系統配一個空 port，不寫死固定 port（這個專案本機測試階段吃過很多次「port 被舊 process 卡住」的虧）。

測試（不需要 token，本機開發沒設 `OCR_SERVICE_TOKEN` 時不會擋）：

```bash
curl -X POST http://127.0.0.1:<port>/ocr/pdf/start -F "file=@test.pdf"
curl http://127.0.0.1:<port>/ocr/pdf/status/<job_id>
```

## 打包成獨立執行檔（PyInstaller）

**打包用的環境要是這個 repo 自己的 `venv/`，不要借用專案外、跟這個 repo 無關的暫存目錄。** 之前一度直接沿用另一個實驗（DPI 耗時測試）臨時建立、放在系統暫存路徑下的 venv，那個目錄不屬於任何 repo、隨時可能被系統清掉，會導致「換一台機器、甚至只是隔了一段時間」就沒辦法重新打包出結果，完全不符合長期維護的需求。正確做法是照下面步驟在這個 repo 底下建一個永久的 `venv/`（已被 `.gitignore` 排除，不進版控，但目錄本身留在磁碟上，不依賴任何跟這個 repo 無關的路徑）。

換成 `rapidocr_onnxruntime` 之後（見「為什麼從 paddleocr 換成 rapidocr_onnxruntime」），打包大幅簡化：不再需要 paddle 專屬的三個相容性 hack（原本的 runtime hook、`collect_data_files("Cython")`、`Tree()` 複製 paddleocr 原始碼，完整原因見 git 歷史裡舊版這份 README 跟 `packaging/ocr_service.spec` 的說明）。`pyinstaller` 的 `pyinstaller-hooks-contrib` 依賴已經內建 onnxruntime/opencv/lxml 等套件的打包規則，`.spec` 檔只需要 `collect_data_files("rapidocr_onnxruntime")` 把套件內建的 `config.yaml`、`models/*.onnx` 收進來就夠了，不需要任何自訂 runtime hook。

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

`requirements.txt` 與 `requirements-build.txt` 連同間接相依與每個檔案的雜湊一起鎖住，pip 會自動比對雜湊，對不上就拒絕安裝。不要手改它們：要新增或升級套件，改 `requirements.in`／`requirements-build.in`（停版原因都寫在 `requirements.in`），再照檔案開頭的指令用 `uv pip compile` 重新產生，兩個都要重新產生。同一份檔案涵蓋 Mac 與 Windows，只解 Python 3.12。

打包結果在 `dist/zh-cn-to-tw-ocr-service/`，是完全自足的目錄——**執行期完全不需要 Python、不需要任何 venv**，這是 PyInstaller onedir 打包的重點，凍結執行檔可以在沒有裝 Python 的機器上直接跑。上面這個 venv 只在「重新產生這份打包結果」時才需要，跟最終使用者拿到的東西（.app/.exe 裡的內容）無關。實測 Windows 打包結果約 278MB，比舊版 paddleocr 打包（約 850MB）小非常多——這不只是 Win7 決策帶來的效果（見 `zh-cn-to-tw-windows` README），主要就是 onnxruntime 本身遠比 paddlepaddle 精簡。

## 環境變數

| 變數 | 說明 |
|---|---|
| `OCR_SERVICE_PORT` | 監聽的 port，沒設定就讓系統配一個空的 |
| `OCR_SERVICE_TOKEN` | `/ocr/pdf/start` 要求的驗證 token，沒設定就不驗證（本機開發用） |
| `OCR_SERVICE_IDLE_TIMEOUT_MINUTES` | 閒置多久自我關閉，單位分鐘（沒有 job 在跑才算），預設 30 |
| `PDF_RENDER_DPI` | 請求沒帶 `dpi` 時，PDF 轉圖片的解析度，預設 200。請求帶的 `dpi` 必須介於 100–400（跟前端 DPI 欄位的範圍一致），超出範圍回 400：不設上限的話，一個很大的 dpi 會讓 PyMuPDF 配置一張巨大的點陣圖，A4 用 5000 dpi 畫一頁就要好幾 GB 記憶體 |
| `OCR_DET_BOX_THRESH_DEFAULT` | 請求沒帶 `box_thresh` 時的偵測框門檻，預設 0.3（為什麼不是套件預設的 0.5，見 `configs/config.py` 的說明） |
| `COVER_DETECT_DEFAULT` | 請求沒帶 `detect_cover` 時要不要做封面偵測，預設 `true` |
| `COVER_DETECT_DARK_RATIO_THRESHOLD` | 封面偵測：首頁墨水覆蓋率超過這個值就判定為封面，預設 0.35 |
| `COVER_DETECT_SATURATION_THRESHOLD` | 封面偵測：首頁平均飽和度（0–255）超過這個值就判定為封面，預設 20 |
| `COVER_DETECT_RELATIVE_MARGIN` | 封面偵測：首頁的墨水覆蓋率或飽和度達到第 2 頁的幾倍就判定為封面，預設 1.5 |
| `SPLIT_LEFT_RIGHT_DEFAULT` | 請求沒帶 `split_left_right` 時要不要切割左右頁，預設 `false`（見「頁面前處理」） |

**這些變數只在本機手動執行服務時有作用。** 桌面殼啟動這支服務時，整個環境變數只傳 `OCR_SERVICE_TOKEN` 一個（`OCRServiceManager.swift` 的 `process.environment`），打包後的 App 裡其他變數一律是預設值。另外前端每次都會明確帶 `dpi`、`detect_cover`、`split_left_right`、`box_thresh`，名字帶 `_DEFAULT` 的那幾個只在請求沒帶對應欄位時（例如手動用 curl 測試）才會生效。

---

# English

## Script Murder Mystery Traditionalization Assistant — Local OCR Service

A small HTTP service that only ever runs on the user's own machine, launched by the desktop app (`zh-cn-to-tw-mac`) as an embedded engine subprocess. This document has two parts:

- **[Project Report](#project-report)**: why OCR became its own local service, and the packaging pitfalls hit along the way.
- **[Setup Guide](#setup-guide)**: the full steps for local dev and building a standalone executable.

## Project Report

### Why This Service Exists

`zh-cn-to-tw-backend` deploys on Render's free tier (0.1 CPU, 512MB RAM), which turned out unable to run PaddleOCR reliably — OOM kills, CPU-quota exhaustion misread as unresponsiveness, and a SIGILL crash from a specific host CPU not supporting a vectorized instruction PP-OCRv4 used. PaddleOCR's very first inference call alone spikes RSS to 2.6–2.8GB, far past the free-tier ceiling, and a paid tier isn't realistic for this low-margin project. The fix was moving OCR to the user's own machine, while everything else (DB, Gemini/Claude API keys, login, the admin interface, job/review state, OpenCC+LLM polishing) stays on Render. Full resource-constraint detail is in `zh-cn-to-tw-backend`'s README.

### Scope (deliberately narrow)

- `POST /ocr/pdf/start`: accepts a PDF, immediately returns a `job_id`, runs the actual recognition on a background thread.
- `GET /ocr/pdf/status/<job_id>`: reports progress, including the current phase (see "Progress Reporting" below) and current/total page counts, with each page's recognized text once done, plus the positions to check against the original (see "Positions to Check Against the Original" below).
- `GET /health`: a readiness probe — doesn't count as activity, doesn't reset the idle timer.
- **No database connection, no API keys of any kind** — job/review ownership checks, admin permissions, per-project quota limits all stay in `zh-cn-to-tw-backend` and can't be bypassed just because this local service exists.

Originally a single `POST /ocr/pdf` request that didn't respond until the entire PDF was done — for large files or high DPI, the frontend would sit on "本機 OCR 辨識中" motionless for a long stretch, and users couldn't tell whether it was working or stuck. Changed to the same pattern as `zh-cn-to-tw-backend`'s job manager: return a `job_id` immediately, let the frontend poll.

### Progress Reporting: Pulling Model Loading Out From Inside Page One

PaddleOCR's model isn't loaded at process startup — it loads the first time recognition is actually called, which measures at around 25 seconds (varies a lot by machine) and pulls memory from 26MB to 393MB. Left alone, those 25 seconds hide inside "recognizing page one," so what the frontend's polling sees is "page 0/N" frozen for 25 seconds — indistinguishable from a hang, especially now that the service starts on demand (see below) and pays this cost fresh on every single upload, making it even easier to mistake for a failed startup.

The fix was pulling model loading into its own explicit step: the job state gained a `phase` field (`preparing` → `loading_model` → `ocr`), and the frontend shows text matching the actual phase instead of waiting for page one to finish before showing anything.

### Page Pre-processing: Cover Detection and Left/Right Page Splitting

Before OCR, page images go through two optional steps in order, controlled by two switches in the frontend. The 10.15 tier's `zh-cn-to-tw-mac/Legacy/.../TesseractOCRManager.swift` implements the same order and the same algorithms.

1. **Detect whether the first page is a cover** (on by default): compares ink coverage and saturation between pages 1 and 2 (`ocr_utils/cover_detect.py`), and drops page 1 if it's judged a cover.
2. **Split left/right page format** (off by default, added 2026-10-03): some scripts are scanned as an open spread — two pages side by side on one landscape image (e.g. 595×433), each half with its own full header and page number, and a blank binding gutter in the middle. With the switch on, every image is cut down the exact middle, the left half becoming the earlier page and the right half the later one (4 landscape images → 8 portrait pages), before OCR (`split_left_right_pages` in `ocr_utils/pdf_to_images.py`).

The split **deliberately does no detection**. Auto-detecting it via "landscape aspect ratio + a blank vertical band in the middle + content on both halves" was evaluated first, but testing found two problems: ordinary portrait pages can also happen to have a blank band down the middle (in one 24-page script, 10 pages had a central blank band ≥1.5% of the width), and a genuine spread file can contain a page whose one half is almost entirely blank (e.g. just a chapter title), so per-page detection would miss splits. The decision was to let the user judge the file's format and split the whole document whenever the switch is on — which is why it must default to off: an ordinary portrait script split by mistake gets every page's text cut in half. The cut is fixed at 50%: the sample file's gutter sits between 45% and 55% of the width, so the exact middle is always blank.

Cover detection runs first, then the split, because cover detection compares the original first two images. A known side effect: in a spread-format file, if the second image happens to have one nearly-blank half, its ink coverage comes out low, and the first image can then be misjudged as a cover (via the 1.5× relative threshold) and dropped — the sample file hit exactly this; when it happens, turn cover detection off.

### Recovering Lines the Full-Page Detection Missed

Full-page detection loses entire lines of text with no error or warning; the downstream LLM polish then joins the sentences on either side, so a proofreader has little chance of noticing that one is missing. A misread character still has proofreading behind it, whereas a lost line may never be noticed by anyone again, so every trade-off in this part leans toward keeping more. Two kinds of line were found to go missing:

- **Slanted or curved lines**: on pages photographed from a bound booklet, text lines near the binding come out slanted across their whole length, or even curved along the page, so their candidate boxes score low and fail the threshold. This is a detection failure, not a recognition result being filtered out: with the recognition-confidence cutoff at 0 the line is still absent, and neither higher resolution nor contrast enhancement helps.
- **Isolated short lines**: a paragraph's last line consisting of just two characters, or a section number ("4.") standing alone on its line. The engine first shrinks the whole page to a long side of 2000 before detecting, and after shrinking such a line is too small — that "4." produced no response at all in the full-page detection probability map, and the two-character line was boxed with a box smaller than the characters themselves, whose crop was recognized as an empty string.

After the usual full-page recognition, each page gets two more steps (`_recover_missed_lines` in `ocr_utils/ocr_engine.py`):

1. **Detect the whole page again as a left and a right half** (each reaching 5% of the page width past the middle, forming an overlap band; threshold 0.1; detection only). Each segment is only half a line long and close to straight, so slanted lines get boxed. A left-half box touching its right edge and a right-half box touching its left edge belong to the same line if their centerlines meet at the same height inside the overlap band; they are joined into one line (`pair_half_segments` in `ocr_utils/line_layout.py`).
2. **Detect every empty stretch again.** Once step 1 has filled in what it can, every stretch whose line spacing reaches 1.6 times the page's median spacing (`wide_spacings`) is cropped out and detected the same way, as left and right halves. Blank lines between paragraphs are included — spacing alone cannot tell a blank line from a missing one, so no attempt is made and each one is actually looked at. A stretch is only a few lines tall and half a page wide, so it is shrunk only about a third as much as the full page, which amounts to viewing that area at nearly three times the resolution. All of a page's stretches are stacked vertically into one image and detected in a single call (`_detect_bands`).

Boxes from both steps are handled the same way: only those not already read are kept (less than half of the box's centerline falls inside lines already read; the test uses the centerline against the quadrilaterals, not bounding-rectangle overlap — the bounding rectangles of two adjacent slanted lines overlap by more than half), each is cropped into a straightened strip and recognized, and it is added to the result if its confidence reaches 0.5, then sorted into reading order together with the first pass's lines. 0.5 is the recognition engine's own cutoff for keeping an ordinary text line, the same one the first full-page pass uses. Added lines scoring under 0.8 are additionally reported as "unclear lines" (see the next section).

The reasons behind these choices, each backed by measurement:

- **Only detection is added; the page is not recognized a second time**: most of a page's time goes to recognition. The two recovery steps add about 8 s per page (on the same machine the first pass takes about 15–20 s).
- **Empty stretches must be stacked into one image**: with one image per stretch, the engine enlarges each one to the detection model's minimum side length (736), so five or six stretches on a page cost as much as a dozen extra full-page detections — measured at 16–33 s per page; stacked, it is about 8 s and finds the same lines.
- **Halving beats simply lowering the full-page threshold**: a full-page pass at 0.1 does box some of the missed slanted lines, but as one long slanted quadrilateral whose crop is skewed, giving a recognition confidence of only 0.55 and garbled text; the same line read in halves scores above 0.95.
- **Straighten the left and right boxes separately and join them, rather than merging them into one quadrilateral**: when the page is curved the line is a curve, so a single quadrilateral drifts off it in the middle and cuts through characters (measured confidence 0.57–0.89, with the second half of the sentence garbled), versus 0.89–1.00 when straightened piecewise. Nor are the two halves' recognized strings stitched together: a character cut by the edge of the overlap band is read differently from each side, and when the strings fail to line up the result has duplicated or missing characters.
- **A box that is too small is grown back to line height before recognition** (`grow_to_line_height`): the box for an isolated short line often encloses only the densest patch of strokes, less than half a line tall. Cropped to that box, the text is recognized as an empty string or garbage (confidence 0.04); grown about its center to one line height, the same position reads correctly with confidence 0.90.

Reading order is now also derived from each line's centerline projected to the horizontal middle of the page (`sort_reading_order`) instead of the top of its bounding rectangle: on a slanted page, the tops of two segments of the same row, or of a long line and a short neighbour, are not comparable.

### Positions to Check Against the Original

After each page is recognized, two kinds of position are reported (`find_hints` in `ocr_utils/line_layout.py`):

- **Unclear lines** (`kind: "unclear"`): added lines whose recognition confidence is under 0.8. The text is already in the result but may be badly wrong (one sentence measured at 0.78 had half its characters misread). Only lines within the body column are reported; text from the facing page caught at the edge of the photo does not count.
- **Possible missing lines** (`kind: "gap"`): places where the spacing is still too large after recovery. Two adjacent rows whose spacing reaches 1.6 times the page's median spacing are a candidate, and candidates that look like ordinary layout are then dropped: the row below the gap is a centered heading or page number; no body-width line has appeared above the gap yet (the header-to-body distance has no baseline to compare against); or the spacing is under 2.6 times and the surroundings look like a paragraph boundary (the row above stops short of the right margin, or the row below is indented). What remains is mainly "the row above is full, the row below continues from the left margin, yet there is an empty line between them," plus places where two or more lines' worth of space is empty. Spacing is always measured between centerlines projected to the horizontal middle of the page, which is what makes it comparable on a slanted page; a section number standing alone on its line counts as a row too, otherwise the gaps above and below it would add up to one large gap.

The result goes into the job state's `possible_missing` field, returned along with `pages` on completion. Each entry is `{kind, page, pdf_page, half, line, before, after, text}`: `page` is the output page number, `pdf_page` is the page number in the original PDF (different from `page` when the cover was dropped or left/right pages are split), and `half` is `left`/`right` when left/right splitting is on. For `gap`, `line` is the line number within that page of the line just before the gap and `before`/`after` are the text of the lines on either side; for `unclear`, `line` is that line's own number and `text` is what was recognized. The frontend lists them below Stage 1's progress log.

"Possible missing line" is only a hint, and it errs in both directions: a lost first line at the very top of a page is not flagged, and a layout that genuinely leaves space (an illustration, a graphic occupying a line) is flagged.
### Service Lifecycle: Start on Use, Stop When Done

This service doesn't decide its own start/stop timing at all — that's entirely controlled by the desktop shell and the web frontend (full story in `zh-cn-to-tw-mac`/`zh-cn-to-tw-web`'s READMEs). It keeps only two safety nets of its own:

- **Idle-timeout self-shutdown**: checks whether any job is currently `running`, not simply "how long since the last request" — a large file that takes a long time with nobody polling it shouldn't be mistaken for idle and killed mid-work.
- **Orphan-process watchdog**: checks every few seconds whether its parent PID has changed. The desktop shell normally kills this subprocess itself on clean exit; this is the safety net for the shell being killed abruptly (e.g. a crash) — once the parent dies, the OS reparents this process to something else, which the watchdog detects and self-terminates on, so no orphan process is left holding a port or memory.

### Security

`/ocr/pdf/start` requires the caller to supply, in the `X-OCR-Token` header, the random token the shell generated when it launched this service. Any other local program or page on the same machine could in theory reach this localhost port, so a value that's randomly generated per-launch and known only to the shell itself prevents impersonated calls.

The CORS allowlist must cover every way a desktop shell loads its page, because the browser's `Origin` header on cross-origin requests follows the loading method; miss any one of them and every desktop-mode call to this service gets blocked by CORS:

- `"https://zh-cn-to-tw.example"`: the Windows build from 2.0, whose shell loads the page through a WebView2 virtual host mapping (see the `zh-cn-to-tw-windows` README).
- `"zhcntotw://app"`: the Mac build from 2.0, whose shell loads the page through a custom scheme.
- `"null"`: desktop builds that load the page via `file://`, where the `Origin` header is the literal string `"null"` (confirmed by reproduction: `Origin null is not allowed by Access-Control-Allow-Origin`). This service is bundled with the app, and until the Mac build switches to its custom scheme the shell bundled alongside it is still the `file://` one, so this entry stays for now.

This list must stay in sync with `zh-cn-to-tw-backend`'s CORS settings, and both must be changed together — the reproduction above happened precisely because only the backend was updated and this service was missed.

### Why paddleocr Was Replaced With rapidocr_onnxruntime

2026-08-17: early in Windows development, `import paddle` crashed the entire process on a real user-grade machine (an Intel Pentium Gold G5400, a 2018 desktop chip) — Windows reported "the dynamic-link library (DLL) initialization routine failed," a crash even Python's own `try/except` couldn't catch, since it's a memory-level fault, not a clean exception. Checking that CPU's instruction set directly with `py-cpuinfo` confirmed it has no `avx`/`avx2`/`fma` — the official paddlepaddle wheel on PyPI is compiled assuming AVX2 is present; without it, the library doesn't just run slower, it doesn't run at all.

This isn't a one-machine fluke, and it isn't even a new problem — the SIGILL crash mentioned above under "Why This Service Exists," once seen on a Render host, was the same class of failure showing up earlier; the conclusion drawn at the time was "that was specific to that one Render host, and moving OCR to the user's own machine means it won't happen again." This session proved that conclusion wrong: the real variable isn't "cloud vs. local," it's "does this CPU have AVX2" — any user's own machine can hit this if its CPU lacks it, and budget-tier chips (Pentium/Celeron) commonly have AVX2 deliberately disabled by the vendor even on relatively recent silicon (the G5400 here isn't an antique — it's a 2018 desktop chip).

Switching to `rapidocr_onnxruntime` (an ONNXRuntime-backed inference engine) fixed this, using the same underlying model: RapidOCR ships `ch_PP-OCRv4_det/rec_infer.onnx` — literally PP-OCRv4 itself, exported to ONNX format — so recognition quality should be unchanged in principle. Tested on the exact same non-AVX2 machine: `RapidOCR()` initializes in 0.4s, single-page inference takes about 5s, both Simplified and Traditional Chinese text recognized correctly with confidence scores all above 0.96, with none of paddlepaddle's load-time crash. ONNXRuntime is known industry-wide for broad hardware/OS compatibility as an inference engine, and this result matches that reputation.

Since this is a shared repo (`zh-cn-to-tw-mac` and `zh-cn-to-tw-windows` each PyInstaller-package the exact same source), this decision affects both platforms at once. The Mac build never actually reproduced this crash (the Intel/Apple Silicon chips currently in use on Mac either have AVX2 or aren't subject to this limitation at all), but both platforms switched together anyway, to keep a single shared OCR-engine codepath instead of maintaining two.

### The Orphan-Process Watchdog Is Unreliable on Windows

The orphan-process watchdog mentioned above under "Service Lifecycle" (polling whether `os.getppid()` has changed) is effectively broken on Windows: on POSIX systems (macOS/Linux), once a parent process dies, the child gets reparented to something else by the OS (typically init/launchd), so `getppid()`'s return value genuinely changes and the polling loop catches it. Windows does not reparent a child's tracked parent PID — that value is fixed at process-creation time and stays the same even after the parent dies, unless some unrelated new process happens to reuse that exact PID. `zh-cn-to-tw-windows` uses the native Windows equivalent instead — a Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` — so the OS kernel itself kills this subprocess the moment the shell process dies, with no dependence on polling; see `ProcessJobObject.cs` in that repo for details. This watchdog itself wasn't removed: the Mac build still relies on it, and removing it would cost the Mac build a safety net for zero benefit on the Windows side (which already has the more reliable Job Object guarantee).

### Known Limitations

- The Windows counterpart service is now wired up (`zh-cn-to-tw-windows`); see the two sections above for details.

---

# Setup Guide

## Local Development

Always use Python 3.12 (`.python-version`), the same version for development and packaging. On macOS use 3.12 installed by [uv](https://docs.astral.sh/uv/) (or the python.org installer): packaging bundles the interpreter into the app, so its own minimum OS must be macOS 11 or lower; Python built by pyenv or Homebrew on a new system follows the development machine (e.g. 26) and won't run on older systems, and `build_mac_dmg.sh` checks for this and refuses. On Windows use the python.org 3.12 installer (it also installs the `py` launcher).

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

On startup it prints `OCR_SERVICE_PORT=<port>` to stdout — without an `OCR_SERVICE_PORT` environment variable set, the OS assigns a free port; a fixed port is never hardcoded (this project got burned repeatedly during local testing by a stale process squatting a fixed port).

Testing (no token needed — without `OCR_SERVICE_TOKEN` set, local dev doesn't enforce it):

```bash
curl -X POST http://127.0.0.1:<port>/ocr/pdf/start -F "file=@test.pdf"
curl http://127.0.0.1:<port>/ocr/pdf/status/<job_id>
```

## Building a Standalone Executable (PyInstaller)

**The build environment must be this repo's own `venv/` — never borrow a scratch directory unrelated to this repo.** This project once reused a venv that had been temporarily created for an unrelated experiment (a DPI timing test) and lived under a system temp path; that directory belonged to no repo and could vanish at any time, meaning "switch machines, or even just wait a while" was enough to make rebuilding impossible — completely unfit for long-term maintenance. The correct approach is a permanent `venv/` inside this repo itself (excluded from version control via `.gitignore`, but the directory itself stays on disk, independent of any path unrelated to this repo).

Since switching to `rapidocr_onnxruntime` (see "Why paddleocr Was Replaced With rapidocr_onnxruntime" above), packaging is dramatically simpler: the three paddle-specific compatibility hacks are gone (the custom runtime hook, `collect_data_files("Cython")`, and the `Tree()` copy of paddleocr's source — full history of why they existed is preserved in git history for the old version of this README and `packaging/ocr_service.spec`). `pyinstaller`'s `pyinstaller-hooks-contrib` dependency already ships packaging rules for onnxruntime/opencv/lxml and friends, so the `.spec` file only needs `collect_data_files("rapidocr_onnxruntime")` to pull in the package's bundled `config.yaml` and `models/*.onnx` — no custom runtime hook needed at all.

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

`requirements.txt` and `requirements-build.txt` lock the indirect dependencies too, along with every file's hash; pip checks the hashes automatically and refuses to install anything that doesn't match. Don't edit them by hand: to add or upgrade a package, change `requirements.in` / `requirements-build.in` (the reasons for held versions live in `requirements.in`), then regenerate both with `uv pip compile` using the command at the top of each file. One file covers both Mac and Windows and resolves for Python 3.12 only.

The result lands in `dist/zh-cn-to-tw-ocr-service/`, a fully self-contained directory — **it needs no Python and no venv at runtime**, which is the whole point of PyInstaller's onedir mode: the frozen executable runs on a machine with no Python installed at all. The venv above is only needed to *regenerate* this build output — it has nothing to do with what the end user actually receives (what ships inside the `.app`/`.exe`). Measured on Windows: about 278MB, far smaller than the old paddleocr-based build (roughly 850MB) — that's not primarily a side effect of dropping Windows 7 support (see `zh-cn-to-tw-windows`'s README), it's mostly just onnxruntime being far leaner than paddlepaddle.

## Environment Variables

| Variable | Description |
|---|---|
| `OCR_SERVICE_PORT` | Port to listen on; unset lets the OS assign a free one |
| `OCR_SERVICE_TOKEN` | Token required by `/ocr/pdf/start`; unset means no verification (for local dev) |
| `OCR_SERVICE_IDLE_TIMEOUT_MINUTES` | How long idle, in minutes (with no job running), before self-shutdown; default 30 |
| `PDF_RENDER_DPI` | PDF-to-image resolution when a request doesn't send `dpi`; default 200. A `dpi` sent with a request must be within 100–400 (the same range as the frontend's DPI field), otherwise the request gets a 400: without an upper bound, a huge dpi makes PyMuPDF allocate an enormous bitmap — one A4 page at 5000 dpi needs several GB of memory |
| `OCR_DET_BOX_THRESH_DEFAULT` | Detection-box threshold when a request doesn't send `box_thresh`; default 0.3 (for why it isn't the package's own 0.5, see the comment in `configs/config.py`) |
| `COVER_DETECT_DEFAULT` | Whether to run cover detection when a request doesn't send `detect_cover`; default `true` |
| `COVER_DETECT_DARK_RATIO_THRESHOLD` | Cover detection: page 1 is judged a cover if its ink coverage exceeds this; default 0.35 |
| `COVER_DETECT_SATURATION_THRESHOLD` | Cover detection: page 1 is judged a cover if its mean saturation (0–255) exceeds this; default 20 |
| `COVER_DETECT_RELATIVE_MARGIN` | Cover detection: page 1 is judged a cover if its ink coverage or saturation reaches this multiple of page 2's; default 1.5 |
| `SPLIT_LEFT_RIGHT_DEFAULT` | Whether to split left/right pages when a request doesn't send `split_left_right`; default `false` (see "Page Pre-processing") |

**These variables only take effect when running the service manually.** When the desktop shell launches this service, the only environment variable it passes is `OCR_SERVICE_TOKEN` (`process.environment` in `OCRServiceManager.swift`), so inside the packaged app every other variable stays at its default. Also, the frontend always sends `dpi`, `detect_cover`, `split_left_right`, and `box_thresh` explicitly; the `_DEFAULT` ones only apply when a request omits the matching field (e.g. manual testing with curl).
