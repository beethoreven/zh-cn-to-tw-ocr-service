"""把 PDF 逐頁轉成圖片，供 OCR 辨識使用。"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator

import pymupdf
from PIL import Image

from configs import config


def get_pdf_page_count(pdf_path: str) -> int:
    """只讀取頁數，不渲染任何一頁——呼叫端要在還沒實際轉圖之前就先知道
    總頁數（例如記 log、算進度）時用這個，不要為了拿頁數就把整份 PDF
    轉完。"""
    with pymupdf.open(pdf_path) as doc:
        return doc.page_count


def page_dpi(width: float, height: float, dpi: int) -> int:
    """這一頁實際要用的解析度。width、height 是頁面尺寸（單位是 1/72 英寸），畫出來
    會超過 PDF_RENDER_MAX_PAGE_PIXELS 時調低。"""
    pixels = width * height * (dpi / 72) ** 2
    if pixels <= config.PDF_RENDER_MAX_PAGE_PIXELS:
        return dpi
    return max(1, math.floor(dpi * math.sqrt(config.PDF_RENDER_MAX_PAGE_PIXELS / pixels)))


def render_pdf_pages(
    pdf_path: str, dpi: int | None = None, on_reduced: Callable[[int, int], None] | None = None
) -> Iterator[Image.Image]:
    """逐頁 yield PIL Image，依原始頁序排列。某一頁的尺寸太大、解析度被調低時（見
    page_dpi）呼叫 on_reduced(第幾頁, 實際的 dpi)。

    刻意做成產生器、不是一次回傳整個 list：如果把整份 PDF 每一頁的圖
    同時留在記憶體裡，頁數多、DPI 高的劇本很容易吃掉幾百 MB 到超過
    1GB，Render 免費方案的記憶體上限（512MB）撐不住，會被直接 OOM
    砍掉整個 process（連帶讓所有還在進行中的請求，包括前端輪詢，一起
    失敗）。呼叫端應該一次處理一頁（轉圖 → OCR → 丟棄這個 Image）就
    繼續下一頁，不要自己把整個產生器塞回 list。"""
    wanted = dpi or config.PDF_RENDER_DPI

    with pymupdf.open(pdf_path) as doc:
        for number, page in enumerate(doc, start=1):
            actual = page_dpi(page.rect.width, page.rect.height, wanted)
            if actual != wanted and on_reduced is not None:
                on_reduced(number, actual)
            zoom = actual / 72  # PDF 預設 72 DPI，換算縮放倍率
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom))
            mode = "RGB" if pix.n < 4 else "RGBA"
            img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
            yield img.convert("RGB")


def split_left_right_pages(images: Iterable[Image.Image]) -> Iterator[Image.Image]:
    """把每張左右頁格式（一張掃描裡並排兩頁）的圖從正中間切開，依序
    yield 左半、右半——左頁是前一頁、右頁是後一頁。不做任何偵測，呼叫
    端（使用者開了「切割左右頁格式」開關）負責保證這份檔案真的是這種
    格式。維持逐張處理的產生器形式，理由同 render_pdf_pages。"""
    for img in images:
        mid = img.width // 2
        yield img.crop((0, 0, mid, img.height))
        yield img.crop((mid, 0, img.width, img.height))
