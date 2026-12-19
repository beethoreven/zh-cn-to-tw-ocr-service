"""OCR 包裝層——底層引擎是 RapidOCR（ONNXRuntime），模型只在第一次呼叫時
載入、用 lock 序列化辨識呼叫、依文字框座標排序回傳閱讀順序。

2026-08-17 從 paddleocr（paddlepaddle 原生推論引擎）換成 rapidocr_onnxruntime：
paddlepaddle 的官方 pip wheel 假設 CPU 有 AVX/AVX2，實測在一台 Intel
Pentium Gold G5400（2018 年桌機晶片，py-cpuinfo 確認沒有 avx/avx2/fma）上，
`import paddle` 直接讓整個 process 崩潰（Windows「動態連結程式庫 (DLL)
初始化例行程序失敗」，連 Python try/except 都攔不住，是記憶體層級的
崩潰）。這不是單一台機器的特例——configs/config.py 裡舊註解就記錄過同一
類崩潰（SIGILL）曾經在 Render 的雲端主機上發生過，當時判斷是「那台主機
特定的問題，OCR 搬到使用者本機後不會再遇到」；這次證明是判斷錯了，這個
問題只要使用者自己的機器 CPU 缺 AVX2 就會重演，跟雲端還是本機無關——而
入門/預算款 CPU（例如這次踩到的 Pentium Gold）即使是近幾年出的，也常見
被廠商刻意閹割掉 AVX2。

RapidOCR 用的還是同一個 ch_PP-OCRv4 模型（det/cls/rec 三個 .onnx 檔，就是
PP-OCRv4 轉存成 ONNX 格式），辨識品質理論上跟原本 paddleocr 一致，差別
只在推論引擎換成 ONNXRuntime——這套引擎本身就以廣泛的硬體/OS 相容性
著稱，同一台無 AVX2 的機器上實測跑起來完全正常、辨識結果正確（繁簡體
文字都認得出來，信心分數 >0.96），不會出現原本那種載入階段直接崩潰的
問題。
"""

# 這一行是必要的，不是慣例性的樣板：ocr_page 的簽章用了 `float | None`
# 這種 PEP 604 寫法，而 PEP 604 在型別註解裡直接求值需要 Python 3.10+。
# 這支服務打包用的環境是 Python 3.9（見 README 的 PyInstaller 章節），
# 沒有這行的話 import 階段就會 TypeError: unsupported operand type(s)
# for |: 'type' and 'NoneType' 整支服務起不來——而且是打包成執行檔之後
# 才會炸（開發機如果剛好是 3.10+ 就完全看不出問題）。同 repo 的 app.py、
# pdf_to_images.py、cover_detect.py 都有這行，這支是後來加參數時漏掉的。
from __future__ import annotations

import threading
from typing import NamedTuple

import cv2
import numpy as np
from PIL import Image

from configs import config
from ocr_utils.line_layout import (
    Hint,
    Line,
    column_test,
    covered_ratio,
    find_hints,
    grow_to_line_height,
    pair_half_segments,
    row_quad,
    sort_reading_order,
    straighten_row,
    wide_spacings,
)

_ocr = None
_ocr_lock = threading.Lock()


def preload() -> None:
    """先把辨識模型載入完成。

    不呼叫這支也不會壞——模型本來就會在第一次 ocr_page() 時自動載入——
    但那樣這段時間會「藏」在第一頁的辨識裡，對呼叫端來說就是進度停在
    第 0 頁不動一段時間，看起來跟當掉一模一樣。拉出來變成一個明確的
    步驟，呼叫端才能誠實告訴使用者現在在等什麼（見 app.py 的
    phase：preparing -> loading_model -> ocr）。
    """
    _get_ocr()


def _get_ocr():
    global _ocr
    if _ocr is None:
        from rapidocr_onnxruntime import RapidOCR

        _ocr = RapidOCR()
    return _ocr


class PageOcr(NamedTuple):
    """一頁的辨識結果。

    text：依閱讀順序組合的文字（保留原始簡體，尚未轉繁）。
    hints：要請人對照原檔確認的位置（見 line_layout.find_hints）。
    recovered：有幾行是第二次偵測補回來的（見 _recover_missed_lines）。
    lines：每一行在頁面上的位置，順序跟 text 的行一樣（見 _line_geometry）。
    width、height：頁面圖片的大小（像素），lines 的座標都以它為準。
    """

    text: str
    hints: list[Hint]
    recovered: int
    lines: list[dict]
    width: int
    height: int


def _ink_extent(dark: np.ndarray, line: Line) -> tuple[float, float]:
    """這一行實際墨跡的左右緣：在這一行的高度範圍內，從 OCR 框往左右延伸，中間的
    空白不超過約一個字寬就算同一行。OCR 框常常沒包到行尾的「……」「——」，後端判斷
    這一行寫滿了沒有時要用墨跡才量得準。"""
    quad = line.quad
    left, right = int(quad[:, 0].min()), int(quad[:, 0].max())
    y0 = int(max(0, quad[:, 1].min()))
    y1 = int(min(dark.shape[0], quad[:, 1].max() + 1))
    if y1 <= y0:
        return float(left), float(right)
    cols = dark[y0:y1].sum(axis=0) >= 2
    gap = max(int(line.height * 1.2), 3)
    x, blank = right, 0
    while x + 1 < len(cols) and blank <= gap:
        x += 1
        if cols[x]:
            right, blank = x, 0
        else:
            blank += 1
    x, blank = left, 0
    while x - 1 >= 0 and blank <= gap:
        x -= 1
        if cols[x]:
            left, blank = x, 0
        else:
            blank += 1
    return float(left), float(right)


def _line_geometry(pixels: np.ndarray, lines: list[Line]) -> list[dict]:
    """給後端 Stage 1 依版面接行用（見 zh-cn-to-tw-backend 的 pipeline/layout_join.py）：
    每一行的文字、OCR 框左右緣與垂直中心、框高、墨跡左右緣，單位是像素，取到小數一位
    （送出去的 JSON 小一點，精度遠超過需要）。"""
    gray = pixels.mean(axis=2) if pixels.ndim == 3 else pixels
    dark = gray < 150
    out = []
    for line in lines:
        ink_left, ink_right = _ink_extent(dark, line)
        out.append(
            {
                "text": line.text,
                "left": round(float(line.left_mid[0]), 1),
                "right": round(float(line.right_mid[0]), 1),
                "y": round(float((line.left_mid[1] + line.right_mid[1]) / 2), 1),
                "height": round(line.height, 1),
                "ink_left": ink_left,
                "ink_right": ink_right,
            }
        )
    return out


# 同一時間只能有一個呼叫在用辨識引擎：偵測門檻是寫進引擎物件裡的狀態
# （每次呼叫帶的 box_thresh 會改掉它），兩個呼叫交錯會用到對方的門檻。
# 只包住引擎呼叫本身——一頁會呼叫引擎好幾次，中間的裁圖、配對、拉直都在
# 鎖外面做。
def _detect_and_recognize(image: np.ndarray, box_thresh: float) -> list[Line]:
    ocr = _get_ocr()
    with _ocr_lock:
        # use_cls=False：關掉文字方向分類器（RapidOCR 預設開著）。它會把某些
        # 行（常見於同一行粗體、細體混排）誤判成上下顛倒，轉 180 度後辨識
        # 失敗、信心分數很低，再被套件內建的 text_score 0.5 濾掉，整行憑空
        # 消失，沒有任何錯誤或警告。2026-11-08 實測一份 24 頁的劇本（200
        # dpi）：開著 654 行、關掉 660 行，漏掉的都是完整的劇情句子；反過來
        # 「只有開著才讀得到」的行一行都沒有。劇本都是正向橫排，用不到方向
        # 判斷。
        result, _elapse = ocr(image, box_thresh=box_thresh, use_cls=False)
    # 回傳格式是 [box, text, score] 的扁平三元素列表。
    return [Line(np.asarray(box, dtype=np.float64), text, float(score)) for box, text, score in result or []]


def _detect(image: np.ndarray, box_thresh: float) -> list[np.ndarray]:
    """只做偵測、不做辨識，回傳文字框。"""
    ocr = _get_ocr()
    with _ocr_lock:
        result, _elapse = ocr(image, use_det=True, use_cls=False, use_rec=False, box_thresh=box_thresh)
    return [np.asarray(box, dtype=np.float64) for box in result or []]


def _recognize(strip: np.ndarray) -> tuple[str, float]:
    """把一張已經裁好、拉直的單行圖交給辨識模型，回傳文字與信心分數。"""
    ocr = _get_ocr()
    with _ocr_lock:
        result, _elapse = ocr(strip, use_det=False, use_cls=False, use_rec=True)
    if not result:
        return "", 0.0
    return result[0][0], float(result[0][1])


# 疊圖時兩段之間留的空白（像素），避免上一段的字跟下一段的字被框成一個。
_STACK_GAP = 32


def _detect_bands(
    image: np.ndarray, bands: list[tuple[int, int]], left: int, right: int, box_thresh: float
) -> list[np.ndarray]:
    """對頁面 x 在 [left, right) 的這一欄裡、bands 列出的每一段高度做偵測，
    回傳換算回整頁座標的文字框。

    每一段都先自己縮到引擎的長邊上限以內（引擎本來就會縮，自己先縮可以
    少複製一份原尺寸的圖），再把幾段上下疊成一張圖一次偵測：空檔通常
    只有幾行高，一段一張的話，引擎會把每一張都放大到偵測模型的最小邊長，
    一頁五六個空檔就等於多做十幾次整頁偵測。疊起來的圖不夠高時用底色
    墊到那個最小邊長，同樣是為了不讓引擎放大。
    """
    ocr = _get_ocr()
    max_side, min_side = ocr.max_side_len, ocr.text_det.limit_side_len
    quads: list[np.ndarray] = []
    stack: list[tuple[np.ndarray, int, float]] = []  # (縮過的圖, 這一段在頁面上的上緣, 縮放倍率)

    def flush() -> None:
        if not stack:
            return
        width = max(strip.shape[1] for strip, _top, _scale in stack)
        fill = int(np.median(stack[0][0]))
        total = sum(strip.shape[0] for strip, _top, _scale in stack) + _STACK_GAP * (len(stack) - 1)
        canvas = np.full((max(total, min(min_side, max_side)), width, 3), fill, dtype=np.uint8)
        offsets, y = [], 0
        for strip, _top, _scale in stack:
            canvas[y : y + strip.shape[0], : strip.shape[1]] = strip
            offsets.append(y)
            y += strip.shape[0] + _STACK_GAP
        for quad in _detect(canvas, box_thresh):
            centre_y = quad[:, 1].mean()
            index = max(i for i, offset in enumerate(offsets) if offset <= centre_y or i == 0)
            _strip, top, scale = stack[index]
            quads.append((quad - [0, offsets[index]]) / scale + [left, top])
        stack.clear()

    for top, bottom in bands:
        region = image[top:bottom, left:right]
        scale = min(1.0, max_side / max(region.shape[:2]))
        if scale < 1.0:
            region = cv2.resize(region, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        used = sum(strip.shape[0] + _STACK_GAP for strip, _top, _scale in stack)
        if stack and used + region.shape[0] > max_side:
            flush()
        stack.append((region, top, scale))
    flush()
    return quads


def _recover_in_bands(
    image: np.ndarray,
    known: list[np.ndarray],
    bands: list[tuple[int, int]],
    box_thresh: float,
    line_height: float,
    in_column,
) -> list[Line]:
    """在 bands 列出的每一段高度裡，找出 known 以外的行並辨識。

    每一段都切成左右兩半（中間各多看一點，形成重疊帶）各自偵測，再把跨過
    頁面中央的行接回來。切半有兩個作用：傾斜、彎曲的行切成半行長就接近
    直線，框得到也認得準；圖變窄，縮圖的倍率跟著變小，小字不會糊掉。

    in_column 判斷一行是不是在正文欄位裡，欄位外的框不辨識也不收：低門檻
    會框到頁面邊緣拍到的隔壁頁文字，那些不是這一頁的內容。

    known 會被加上新找到的行。
    """
    if not bands:
        return []
    width = image.shape[1]
    mid = width // 2
    overlap = int(width * config.OCR_RECOVER_HALF_OVERLAP)
    cut_left, cut_right = mid - overlap, mid + overlap
    low_thresh = min(box_thresh, config.OCR_RECOVER_BOX_THRESH)

    rows = pair_half_segments(
        _detect_bands(image, bands, 0, cut_right, low_thresh),
        _detect_bands(image, bands, cut_left, width, low_thresh),
        cut_left,
        cut_right,
    )
    # 配成對的整行先處理，再來是單獨的框（由寬到窄）：落在重疊帶裡的短字串
    # 兩半各框到一次，先收進來的那個會讓另一個被判定為已涵蓋。
    rows.sort(key=lambda pieces: (-len(pieces), -(pieces[-1][1][0] - pieces[0][0][0])))

    found: list[Line] = []
    for pieces in rows:
        # 一行的兩個框分開判斷：已經讀到半行時，只補沒讀到的那一半。
        fresh = [piece for piece in pieces if covered_ratio(piece, known) < config.OCR_RECOVER_MAX_COVERED]
        if not fresh:
            continue
        if len(fresh) == 1:
            fresh = [grow_to_line_height(fresh[0], line_height)]
        line = Line(row_quad(fresh), "", 0.0)
        if not in_column(line):
            continue
        line.text, line.score = _recognize(straighten_row(image, fresh, mid))
        if not line.text.strip() or line.score < config.OCR_RECOVER_MIN_SCORE:
            continue
        found.append(line)
        known.append(line.quad)
    return found

def _recover_missed_lines(image: np.ndarray, lines: list[Line], box_thresh: float) -> list[Line]:
    """補回第一次整頁辨識沒框到的行。

    整頁偵測會漏掉兩種行，都是整行消失、沒有任何錯誤或警告：

    - 手機拍的書頁，靠近裝訂處的文字行會整行傾斜或彎曲，候選框分數偏低、
      過不了門檻。
    - 孤立的短行（段落最後只剩「了。」兩個字的一行、單獨一行的章節編號）。
      整頁會先縮到長邊 max_side_len 再偵測，縮小後這種行太小：實測一個
      章節編號在整頁的機率圖上完全沒有反應，「了。」只框到比字還小的框、
      辨識出空字串。

    分兩步補：

    1. 整頁切左右兩半再偵測一次，補回斜行。
    2. 補完之後，行距偏大的空檔（包含段落之間的空行——從行距分不出空行
       跟漏行）都裁出來再偵測一次。空檔只有幾行高、半頁寬，縮圖的倍率
       只有整頁的三分之一左右，等於用將近三倍的解析度看那一塊；上面兩個
       短行的例子這樣都讀得到，辨識信心 0.9 以上。漏掉的行一定會留下
       空檔，所以這一步等於把每個可能藏著漏行的地方都實際看過。

    漏掉一行在後面的流程裡沒有人會發現，認錯字則有校對把關，所以取捨是
    寧可多收：位置不在已經讀到的行上、辨識信心達到
    config.OCR_RECOVER_MIN_SCORE 就補進來。

    多出來的都是偵測；辨識（一頁裡最花時間的部分）只對新找到的行做，
    不會把整頁再辨識一遍。
    """
    height, width = image.shape[:2]
    known = [line.quad for line in lines]
    # 還沒有任何一行可以量行高時（整頁第一次什麼都沒讀到）就不撐框。
    line_height = float(np.median([line.height for line in lines])) if lines else 0.0
    in_column = column_test(lines, width)
    recovered = _recover_in_bands(image, known, [(0, height)], box_thresh, line_height, in_column)
    spacings = wide_spacings(lines + recovered, width, config.OCR_GAP_RATIO, config.OCR_GAP_MIN_ROWS)
    bands = [(max(top, 0), min(bottom, height)) for top, bottom in spacings]
    recovered += _recover_in_bands(image, known, bands, box_thresh, line_height, in_column)
    return recovered


def ocr_page(image: Image.Image, box_thresh: float | None = None) -> PageOcr:
    """辨識單一頁面圖片。

    box_thresh 是 RapidOCR 偵測階段候選文字框的信心分數門檻，不是辨識
    信心；沒有指定就用 config.OCR_DET_BOX_THRESH_DEFAULT（見該處的說明：
    這個門檻設太高會讓清楚可辨的文字整行憑空消失，且沒有任何錯誤或警告）。
    開放給前端「OCR門檻值」下拉選單調整，呼叫端是 app.py 的
    _run_local_ocr_job。"""
    if box_thresh is None:
        box_thresh = config.OCR_DET_BOX_THRESH_DEFAULT

    pixels = np.array(image)
    lines = _detect_and_recognize(pixels, box_thresh)
    recovered = _recover_missed_lines(pixels, lines, box_thresh)
    ordered = sort_reading_order(lines + recovered, pixels.shape[1])
    hints = find_hints(
        ordered,
        [line for line in recovered if line.score < config.OCR_RECOVER_UNCLEAR_SCORE],
        pixels.shape[1],
        gap_ratio=config.OCR_GAP_RATIO,
        blank_line_ratio=config.OCR_GAP_BLANK_LINE_RATIO,
        min_rows=config.OCR_GAP_MIN_ROWS,
    )
    return PageOcr(
        "\n".join(line.text for line in ordered),
        hints,
        len(recovered),
        _line_geometry(pixels, ordered),
        int(pixels.shape[1]),
        int(pixels.shape[0]),
    )
