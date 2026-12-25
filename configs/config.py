"""zh-cn-to-tw-ocr-service 設定值。這支服務只在使用者本機執行、只服務同一台
機器上的桌面 App 殼，不連 DB、不碰任何 Gemini/Claude/Neon 憑證——那些全部
留在 zh-cn-to-tw-backend（Render）那一側，這裡刻意保持「無憑證」。
"""

import os

# 桌面殼啟動這支服務時會透過環境變數帶一個隨機 token 進來，/ocr/pdf 要求
# 呼叫端在 header 帶同一個 token 才放行——同一台機器上任何網頁（包括桌面殼
# 裡的 WKWebView 載入的頁面本身如果被injection）理論上都碰得到 localhost
# 的固定 port，用一個殼啟動時才產生、只有殼自己知道的隨機值，避免其他
# 本機程式或惡意頁面冒充呼叫這支服務。
OCR_SERVICE_TOKEN = os.environ.get("OCR_SERVICE_TOKEN", "")

# 監聽 port：0 代表讓作業系統配一個目前沒人用的空 port，啟動後把實際拿到
# 的 port 印到 stdout 給殼讀取——絕不寫死固定 port，這個專案本機測試階段
# 吃過很多次「port 被舊 process 卡住」的虧，桌面 App 尤其不能重蹈覆轍。
PORT = int(os.environ.get("OCR_SERVICE_PORT", "0"))

# 閒置這麼多分鐘沒有任何 /ocr/pdf 請求就自動關閉，避免無限期占用
# OCR 模型常駐的記憶體。殼本身的健康監控/自動重啟邏輯會在下次真的需要時
# 無感重新拉起這支服務，使用者不需要重開整個 App。
IDLE_TIMEOUT_MINUTES = float(os.environ.get("OCR_SERVICE_IDLE_TIMEOUT_MINUTES", "30"))

PDF_RENDER_DPI = int(os.environ.get("PDF_RENDER_DPI", "200"))

# dpi 的上下限，跟前端 DPI 欄位的範圍一致（zh-cn-to-tw-backend 的 DPI_MIN／
# DPI_MAX，經由 /api/options 給前端）。不設上限的話，一個很大的 dpi 會讓
# PyMuPDF 配置一張巨大的點陣圖：A4 用 5000 dpi 畫，一頁就要好幾 GB 記憶體，
# 足以讓使用者的電腦卡死。
PDF_RENDER_DPI_MIN = 100
PDF_RENDER_DPI_MAX = 400

# 一頁最多畫成幾個像素，超過就降低那一頁的解析度。只限制 dpi 不夠：頁面的尺寸是
# PDF 自己寫的，幾百 bytes 的檔案就能宣告一頁好幾公尺見方，用 200 dpi 畫要十幾 GB
# 記憶體。4,000 萬像素大於 A3 用 400 dpi（約 3,100 萬），正常的頁面不受影響。
# Mac 10.15 版的 TesseractOCRManager.swift 用同一個值。
PDF_RENDER_MAX_PAGE_PIXELS = 40_000_000

# RapidOCR 偵測階段候選文字框的信心分數門檻（不是辨識信心）。套件自帶
# config.yaml 預設 0.5，實測撞到真實案例：一份劇本裡有兩整行清清楚楚的
# 文字，候選框信心分數卡在 0.3~0.5 之間，被 0.5 這個門檻擋掉、整行憑空
# 消失，沒有任何錯誤或警告；辨識信心分數其實是 0.998，證明文字本身完全
# 清楚，純粹是偵測門檻設太高。降到 0.3 後正確出現，同一頁其他行重新
# 驗證過沒有因此多出雜訊行。開放成前端「OCR門檻值」下拉選單可調整
# （越低越不會漏字，但抓到雜訊的風險也越高，見 ocr_utils/ocr_engine.py
# 的 ocr_page 呼叫端），這裡只是使用者沒有明確帶值時的預設。
OCR_DET_BOX_THRESH_DEFAULT = float(os.environ.get("OCR_DET_BOX_THRESH_DEFAULT", "0.3"))

# 第二次偵測（補回第一次沒框到的行，見 ocr_utils/ocr_engine.py 的
# _recover_missed_lines）。這幾個值不開放環境變數：桌面殼啟動服務時只傳
# token，打包後改不到，留著只會讓人以為調得動。
#
# 第二次偵測用的門檻。使用者選的門檻比這個還低時用使用者的。
OCR_RECOVER_BOX_THRESH = 0.1
# 左右兩半各自往對面多看頁寬的這個比例（中間重疊帶是兩倍），配對兩半的框
# 時靠重疊帶裡的中線高度判斷是不是同一行。
OCR_RECOVER_HALF_OVERLAP = 0.05
# 第二次偵測到的框，中線落在第一次已讀到的行裡的比例不到這個值，才算
# 「第一次沒讀到」。
OCR_RECOVER_MAX_COVERED = 0.5
# 補進來的行，辨識信心至少要這麼高。0.5 是辨識引擎自己對一般文字行的保留
# 門檻，第一次整頁辨識用的也是它。刻意不設得更高：漏掉一行之後沒有人會
# 發現，認錯字還有校對。
OCR_RECOVER_MIN_SCORE = 0.5
# 補進來的行信心不到這個值，另外回報成「認不清楚的行」請人對照原檔。
# 實測補回的真實句子多數在 0.87 以上；0.78 的那一行有一半的字認錯。
OCR_RECOVER_UNCLEAR_SCORE = 0.8

# 行距的判斷（見 ocr_utils/line_layout.py 的 wide_spacings 與 find_hints）。
# 相鄰兩列的行距達到這一頁行距中位數的幾倍，就當成空檔：會單獨裁出來再
# 偵測一次，也是「可能漏行」提示的候選。
OCR_GAP_RATIO = 1.6
# 行距不到這個倍數、而且前後看起來像段落交界的，當成段落之間的空行。
OCR_GAP_BLANK_LINE_RATIO = 2.6
# 一頁的列數少於這個值就不判斷（行距中位數沒有代表性）。
OCR_GAP_MIN_ROWS = 6
COVER_DETECT_DEFAULT = os.environ.get("COVER_DETECT_DEFAULT", "true").lower() == "true"
COVER_DETECT_DARK_RATIO_THRESHOLD = float(os.environ.get("COVER_DETECT_DARK_RATIO_THRESHOLD", "0.35"))
COVER_DETECT_SATURATION_THRESHOLD = float(os.environ.get("COVER_DETECT_SATURATION_THRESHOLD", "20"))
COVER_DETECT_RELATIVE_MARGIN = float(os.environ.get("COVER_DETECT_RELATIVE_MARGIN", "1.5"))

# 「切割左右頁格式」：不做偵測、開了就整份切，所以預設一定要關——一般直式
# 劇本被誤切成兩半會讓每一頁的文字都斷掉。
SPLIT_LEFT_RIGHT_DEFAULT = os.environ.get("SPLIT_LEFT_RIGHT_DEFAULT", "false").lower() == "true"
