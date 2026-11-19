"""文字行的幾何運算：閱讀順序、左右半頁偵測框的配對與拉直、行距異常偵測。

這裡只做座標計算與影像裁切，不碰辨識引擎，呼叫端是 ocr_engine.py。

共通的前提：頁面可能是手機拍的書頁，文字行會整行傾斜、甚至沿著書頁彎曲。
傾斜的行，外接矩形（座標軸對齊）的高度會是實際行高的兩倍以上，相鄰兩行
的外接矩形大幅重疊——所以這裡所有「這一行在哪個高度」「兩個框是不是同
一行」的判斷都用行的中線（左緣中點連到右緣中點），不用外接矩形。
"""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


# eq=False：quad 是 numpy 陣列，dataclass 自動產生的 == 會逐欄位比較而出錯；
# 這裡要的本來就是「是不是同一個物件」。
@dataclass(eq=False)
class Line:
    """一行文字。quad 是四個角（左上、右上、右下、左下）的頁面座標。"""

    quad: np.ndarray
    text: str
    score: float

    @property
    def left_mid(self) -> np.ndarray:
        return (self.quad[0] + self.quad[3]) / 2

    @property
    def right_mid(self) -> np.ndarray:
        return (self.quad[1] + self.quad[2]) / 2

    @property
    def height(self) -> float:
        return float(
            (np.linalg.norm(self.quad[0] - self.quad[3]) + np.linalg.norm(self.quad[1] - self.quad[2])) / 2
        )

    @property
    def width(self) -> float:
        return float(self.right_mid[0] - self.left_mid[0])

    @property
    def slope(self) -> float:
        return float((self.right_mid[1] - self.left_mid[1]) / max(self.width, 1.0))


def _quad(points) -> np.ndarray:
    return np.asarray(points, dtype=np.float64).reshape(4, 2)


def _y_on_centerline(quad: np.ndarray, x: float) -> float:
    """中線在水平位置 x 的高度（x 超出框的範圍時沿中線延伸）。"""
    left, right = (quad[0] + quad[3]) / 2, (quad[1] + quad[2]) / 2
    return float(left[1] + (right[1] - left[1]) * (x - left[0]) / max(right[0] - left[0], 1.0))


def _quad_height(quad: np.ndarray) -> float:
    return float((np.linalg.norm(quad[0] - quad[3]) + np.linalg.norm(quad[1] - quad[2])) / 2)


# ---------------------------------------------------------------------------
# 閱讀順序
# ---------------------------------------------------------------------------

# 寬度達到最寬那一行的這個比例，才拿它自己的傾斜角度來用；更短的行（頁碼、
# 段落最後幾個字）量出來的角度誤差大，改用高度最接近的長行的角度。
_LONG_LINE_WIDTH_RATIO = 0.5

# 換算到同一個水平位置之後，高度差在這個比例的行高以內就當成同一列，同一列
# 裡由左到右排。
_SAME_ROW_HEIGHT_RATIO = 0.5


def reference_heights(lines: list[Line], page_width: float) -> list[float]:
    """每一行換算到頁面水平中央的高度。

    傾斜的頁面上，同一列的左右兩段、或一長一短的相鄰兩行，各自的中心點
    高度不能直接比（短的那行偏左或偏右，中心高度就跟著傾斜偏移），要先
    沿著行的方向換算到同一個水平位置。
    """
    if not lines:
        return []
    max_width = max(line.width for line in lines)
    long_lines = [line for line in lines if line.width >= max_width * _LONG_LINE_WIDTH_RATIO]
    centre_x = page_width / 2
    heights = []
    for line in lines:
        centre = (line.left_mid + line.right_mid) / 2
        if line in long_lines:
            slope = line.slope
        elif long_lines:
            nearest = min(long_lines, key=lambda other: abs((other.left_mid[1] + other.right_mid[1]) / 2 - centre[1]))
            slope = nearest.slope
        else:
            slope = 0.0
        heights.append(float(centre[1] - slope * (centre[0] - centre_x)))
    return heights


def group_rows(lines: list[Line], page_width: float) -> list[list[Line]]:
    """把行分成由上到下的列，每一列裡由左到右。"""
    if not lines:
        return []
    heights = reference_heights(lines, page_width)
    typical_height = float(np.median([line.height for line in lines]))
    order = sorted(range(len(lines)), key=lambda i: heights[i])
    rows: list[list[int]] = []
    for i in order:
        if rows and heights[i] - heights[rows[-1][0]] < typical_height * _SAME_ROW_HEIGHT_RATIO:
            rows[-1].append(i)
        else:
            rows.append([i])
    return [[lines[i] for i in sorted(row, key=lambda i: lines[i].left_mid[0])] for row in rows]


def sort_reading_order(lines: list[Line], page_width: float) -> list[Line]:
    return [line for row in group_rows(lines, page_width) for line in row]


# ---------------------------------------------------------------------------
# 左右半頁的偵測框：配對、判斷是不是新的、拉直
# ---------------------------------------------------------------------------


def pair_half_segments(
    left_quads: list[np.ndarray], right_quads: list[np.ndarray], cut_left: float, cut_right: float
) -> list[list[np.ndarray]]:
    """把左半頁、右半頁各自偵測到的框接成整行。

    左半頁的範圍是 x <= cut_right、右半頁是 x >= cut_left，中間
    [cut_left, cut_right] 是兩邊都看得到的重疊帶。跨過頁面中央的一行，在
    左半頁會是一個碰到右邊界的框、在右半頁是一個碰到左邊界的框；兩個框
    在重疊帶裡的中線高度對得上，就是同一行。

    回傳的每個元素是一行：配成對的是 [左框, 右框]，其餘是只有一個框的
    [框]。
    """
    quads_l = [_quad(q) for q in left_quads]
    quads_r = [_quad(q) for q in right_quads]
    used_right: set[int] = set()
    rows: list[list[np.ndarray]] = []

    for left in quads_l:
        height = _quad_height(left)
        left_end = (left[1] + left[2]) / 2
        match = None
        # 「碰到邊界」留一個字寬（約一個行高）的餘裕：邊界上被切到的那個字
        # 常常不會被框進去，框會在邊界前一個字的位置結束。
        if left_end[0] >= cut_right - height:
            for j, right in enumerate(quads_r):
                if j in used_right:
                    continue
                right_start_x = ((right[0] + right[3]) / 2)[0]
                if right_start_x > cut_left + height:
                    continue
                gap = abs(_y_on_centerline(right, left_end[0]) - left_end[1])
                if gap < height * 0.5 and (match is None or gap < match[0]):
                    match = (gap, j)
        if match is None:
            rows.append([left])
        else:
            used_right.add(match[1])
            rows.append([left, quads_r[match[1]]])

    rows.extend([right] for j, right in enumerate(quads_r) if j not in used_right)
    return rows


def covered_ratio(quad: np.ndarray, existing: list[np.ndarray]) -> float:
    """quad 的中線有多少比例落在 existing 的任何一個框裡。

    用中線上的取樣點對「框的四邊形」做判斷，不用外接矩形的重疊面積：
    傾斜的相鄰兩行外接矩形會重疊一半以上，用面積會把漏掉的那一行誤判成
    「上下兩行已經涵蓋了」。
    """
    quad = _quad(quad)
    left, right = (quad[0] + quad[3]) / 2, (quad[1] + quad[2]) / 2
    contours = [q.astype(np.float32).reshape(-1, 1, 2) for q in existing]
    samples = [left + (right - left) * t for t in np.linspace(0.1, 0.9, 9)]
    inside = sum(
        1
        for point in samples
        if any(cv2.pointPolygonTest(c, (float(point[0]), float(point[1])), False) >= 0 for c in contours)
    )
    return inside / len(samples)


def _clip_quad(quad: np.ndarray, x: float, keep_left: bool) -> np.ndarray:
    """把框在垂直線 x 切開，留下左邊或右邊那一塊。"""

    def on_edge(start: np.ndarray, end: np.ndarray) -> np.ndarray:
        span = end[0] - start[0]
        t = min(max((x - start[0]) / span, 0.0), 1.0) if span else 0.0
        return start + (end - start) * t

    top, bottom = on_edge(quad[0], quad[1]), on_edge(quad[3], quad[2])
    if keep_left:
        return np.array([quad[0], top, bottom, quad[3]])
    return np.array([top, quad[1], quad[2], bottom])


# 拉直後的行高（像素）。辨識模型的輸入高度是 48，取兩倍讓縮放有餘裕。
_STRIP_HEIGHT = 96


def _straighten(image: np.ndarray, quad: np.ndarray) -> np.ndarray:
    width = max(np.linalg.norm(quad[0] - quad[1]), np.linalg.norm(quad[3] - quad[2]))
    height = max(_quad_height(quad), 1.0)
    out_width = max(int(round(width * _STRIP_HEIGHT / height)), 1)
    target = np.array(
        [[0, 0], [out_width, 0], [out_width, _STRIP_HEIGHT], [0, _STRIP_HEIGHT]], dtype=np.float32
    )
    matrix = cv2.getPerspectiveTransform(quad.astype(np.float32), target)
    return cv2.warpPerspective(
        image, matrix, (out_width, _STRIP_HEIGHT), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC
    )


def straighten_row(image: np.ndarray, pieces: list[np.ndarray], cut_x: float) -> np.ndarray:
    """把一行裁成一張拉直的橫條圖，交給辨識模型。

    一行有左右兩個框時，兩個框各自拉直、在 cut_x 接起來，不是合成一個大
    四邊形：書頁彎曲時整行是一條曲線，兩個框的角度不一樣，合成一個四邊形
    會從中間偏出去切到字（實測整行辨識信心掉到 0.57～0.89、後半句變成
    亂字；分段拉直後 0.89～1.00）。也不是把兩半各自的辨識文字接起來：
    重疊帶邊緣被切到的字兩邊會認成不同的字，字串對不上就會重複或缺字。
    """
    if len(pieces) == 1:
        return _straighten(image, _quad(pieces[0]))
    left = _straighten(image, _clip_quad(_quad(pieces[0]), cut_x, keep_left=True))
    right = _straighten(image, _clip_quad(_quad(pieces[1]), cut_x, keep_left=False))
    return np.hstack([left, right])


def grow_to_line_height(quad: np.ndarray, line_height: float) -> np.ndarray:
    """框的高度明顯小於行高時，以框的中心為準撐回一個行高，左右各放寬同樣
    的量。

    孤立的短行（一兩個字）偵測出來的框常常比字還小——只圈到筆畫最密的
    一小塊。照這個框裁圖，字被切掉，辨識結果是空字串或亂字（實測「了。」
    的框高只有行高的三分之一）。撐回行高之後同一個位置就讀得出來。
    """
    quad = _quad(quad)
    height = _quad_height(quad)
    if height >= line_height * 0.75:
        return quad
    grow = (line_height - height) / 2
    along = (quad[1] - quad[0]) / max(np.linalg.norm(quad[1] - quad[0]), 1.0)
    down = (quad[3] - quad[0]) / max(np.linalg.norm(quad[3] - quad[0]), 1.0)
    return quad + grow * np.array([-along - down, along - down, along + down, -along + down])

def row_quad(pieces: list[np.ndarray]) -> np.ndarray:
    """一行的整體範圍：左框的左緣接右框的右緣。"""
    first, last = _quad(pieces[0]), _quad(pieces[-1])
    return np.array([first[0], last[1], last[2], first[3]])


# ---------------------------------------------------------------------------
# 行距：空檔在哪裡、哪些空檔可能是漏行
# ---------------------------------------------------------------------------


@dataclass
class Hint:
    """要請人對照原檔確認的位置。

    kind 是 "gap" 時：行距異常，中間可能漏掉一行。line_number 是缺口前面
    那一行在這一頁的行號（從 1 算起），before_text／after_text 是缺口前後
    兩行的文字。

    kind 是 "unclear" 時：這一行有收進結果，但辨識信心低、字可能錯很多。
    line_number 是這一行自己的行號，text 是辨識出來的文字。
    """

    kind: str
    line_number: int
    before_text: str = ""
    after_text: str = ""
    text: str = ""


@dataclass
class _Layout:
    """一頁的版面量測，wide_spacings 與 find_hints 共用。"""

    line_height: float
    column_left: float
    column_right: float
    body_lines: list[Line]
    rows: list[list[Line]]  # 落在正文欄位裡的列，由上到下
    ratios: list[float]  # ratios[i]：第 i 列到第 i+1 列的行距，是行距中位數的幾倍

    def inside_column(self, line: Line) -> bool:
        centre = (line.left_mid[0] + line.right_mid[0]) / 2
        return self.column_left - self.line_height <= centre <= self.column_right + self.line_height


def _measure(lines: list[Line], page_width: float) -> _Layout | None:
    if not lines:
        return None
    line_height = float(np.median([line.height for line in lines]))
    max_width = max(line.width for line in lines)
    body_lines = [line for line in lines if line.width >= max_width * _LONG_LINE_WIDTH_RATIO]
    layout = _Layout(
        line_height,
        float(np.percentile([line.left_mid[0] for line in body_lines], 20)),
        float(np.percentile([line.right_mid[0] for line in body_lines], 80)),
        body_lines,
        [],
        [],
    )
    # 只看落在正文欄位裡的列：頁面邊緣拍到的隔壁頁文字不算。用水平中心判斷，
    # 不要求寬度——單獨佔一行的章節編號（「2.」）只有一兩個字寬，漏掉它的話，
    # 編號上下的兩個空檔會被加成一個大缺口。
    rows = [[line for line in row if layout.inside_column(line)] for row in group_rows(lines, page_width)]
    layout.rows = [row for row in rows if row]
    if len(layout.rows) >= 2:
        heights_by_line = dict(zip(map(id, lines), reference_heights(lines, page_width)))
        heights = [float(np.mean([heights_by_line[id(line)] for line in row])) for row in layout.rows]
        spacings = np.diff(heights)
        pitch = float(np.median(spacings))
        if pitch > 0:
            layout.ratios = [float(spacing / pitch) for spacing in spacings]
    return layout


def column_test(lines: list[Line], page_width: float):
    """回傳一個函式，判斷某一行是不是落在這一頁的正文欄位裡；量不出欄位
    （一行都沒有）時一律回答是。

    用來擋掉頁面邊緣拍到的隔壁頁文字：那些字在欄位外面，而真正漏掉的行
    一定在欄位裡面。
    """
    layout = _measure(lines, page_width)
    if layout is None:
        return lambda line: True
    return layout.inside_column

def wide_spacings(lines: list[Line], page_width: float, gap_ratio: float, min_rows: int) -> list[tuple[int, int]]:
    """行距達到這一頁中位數 gap_ratio 倍的空檔，回傳每個空檔的 (上緣, 下緣)。

    不分是段落之間的空行還是漏行——這裡只負責指出「哪裡是空的」，呼叫端
    會把每個空檔裁出來再偵測一次。範圍取到上下兩列的框邊為止：頁面傾斜
    時會帶到鄰行的一角，那些框會因為落在已知的行上而被呼叫端略過。
    """
    layout = _measure(lines, page_width)
    if layout is None or len(layout.rows) < min_rows:
        return []
    bands = []
    for index, ratio in enumerate(layout.ratios):
        if ratio < gap_ratio:
            continue
        top = min(float(line.quad[2:, 1].min()) for line in layout.rows[index])
        bottom = max(float(line.quad[:2, 1].max()) for line in layout.rows[index + 1])
        if bottom - top >= layout.line_height * 0.5:
            bands.append((int(top), int(np.ceil(bottom))))
    return bands


def find_hints(
    lines: list[Line],
    unclear: list[Line],
    page_width: float,
    gap_ratio: float,
    blank_line_ratio: float,
    min_rows: int,
) -> list[Hint]:
    """找出要請人確認的位置。lines 要已經照閱讀順序排好，unclear 是其中
    辨識信心低的行。

    認不清楚的行只回報落在正文欄位裡的——頁面邊緣拍到的隔壁頁文字本來
    就不是這一頁的內容。

    行距的部分：相鄰兩列的行距達到這一頁行距中位數的 gap_ratio 倍就是
    候選，再排除長得像正常版面的：

    - 缺口下面那一列不是從正文左邊界（或段首縮排的位置）開始的——置中的
      標題、頁碼，跟上面的正文之間本來就會空一段。
    - 缺口上面還沒出現過正文寬度的行——頁首跟正文之間的距離每份劇本都不
      一樣，沒有基準可以比。
    - 行距不到 blank_line_ratio 倍，而且缺口上面那一列沒寫到右邊界（段落
      的最後一行）或下面那一列有縮排（新段落的第一行）——這是段落之間空
      一行。

    留下來的主要是「上一列寫滿、下一列頂著左邊界接著寫，中間卻空了一行」，
    同一段文字中間不會有空行，這種幾乎一定是漏讀。
    """
    layout = _measure(lines, page_width)
    if layout is None:
        return []

    numbers = {id(line): n for n, line in enumerate(lines, start=1)}
    hints = [Hint("unclear", numbers[id(line)], text=line.text) for line in unclear if layout.inside_column(line)]

    if len(layout.rows) >= min_rows:
        seen_body = False
        for index, ratio in enumerate(layout.ratios):
            above, below = layout.rows[index], layout.rows[index + 1]
            if any(line in layout.body_lines for line in above):
                seen_body = True
            if ratio < gap_ratio or not seen_body:
                continue

            indent = below[0].left_mid[0] - layout.column_left
            starts_at_margin = abs(indent) <= layout.line_height
            starts_indented = layout.line_height < indent <= layout.line_height * 3.5
            if not (starts_at_margin or starts_indented):
                continue

            above_is_short = above[-1].right_mid[0] < layout.column_right - layout.line_height * 2
            if ratio < blank_line_ratio and (above_is_short or starts_indented):
                continue

            hints.append(Hint("gap", numbers[id(above[-1])], above[-1].text, below[0].text))

    return sorted(hints, key=lambda hint: hint.line_number)
