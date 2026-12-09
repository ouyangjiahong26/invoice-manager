"""导出票据标注：把附件字节标注成盖黑色标记的 PDF。

规格来自人工批次处理流程（共享盘 20260924 批次处理脚本.py）：
条目导出序号盖在该条目全部附件每一页左下角（22 pt 粗体拉丁字体），各支付记录的
平台单号逐行写在第一张发票附件首页序号上方（8.5 pt 中文字体，前缀称谓对齐
支付平台截图字段名），付款人姓名右对齐写在每一页右下角（10 pt 中文字体，
过长截断加省略号）。图片附件先转单页 PDF（150 dpi 换算页宽）。
只处理内存字节，不碰 ORM 与文件系统。任何一步失败返回 None，
调用方降级把原文件放入导出包（详见 GLOSSARY.md 票据标注、ADR-0030、ADR-0032）。
"""

import io
from pathlib import Path

from django.conf import settings
from PIL import Image
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as pdf_canvas

from .validation import (
    ALIPAY_ORDER_NO_RE,
    IMAGE_SUFFIXES,
    JD_ORDER_NO_RE,
    WECHAT_ORDER_NO_RE,
)

STAMP_COLOR = (0, 0, 0)
# 标注字体：序号用内置 Helvetica-Bold；中文用随包分发的 TrueType 字体并嵌入
# 实际用到的字形（ADR-0032），不依赖阅读器或部署机的字体。
# 姓名右侧与页面右边界对齐，放不下时截断。
CJK_FONT = "NotoSansSC"
CJK_FONT_PATH = Path(__file__).resolve().parent / "fonts" / "NotoSansSC-GBK.ttf"
SEQ_FONT = "Helvetica-Bold"
pdfmetrics.registerFont(TTFont(CJK_FONT, str(CJK_FONT_PATH)))
# 姓名与左侧序号之间至少留出的水平间距（pt）
NAME_GAP = 6
# 单号前缀称谓对齐支付平台截图里的字段名，方便秘书逐字核对。判不出平台时兜底
PLATFORM_LABELS = {"alipay": "订单号", "wechat": "交易单号"}
FALLBACK_LABEL = "平台单号"


def order_lines(payments):
    """把支付记录附件列表转成发票首页单号标注行。order_no 为空的支付不生成行。"""
    return [
        f"{_label(payment, no)}: {no}"
        for payment in payments
        if (no := (payment.order_no or "").strip())
    ]


def _label(payment, no):
    ocr = payment.ocr_data if isinstance(payment.ocr_data, dict) else {}
    platform = (ocr.get("platform") or "").strip()
    if platform in PLATFORM_LABELS:
        return PLATFORM_LABELS[platform]
    if ALIPAY_ORDER_NO_RE.match(no):
        return PLATFORM_LABELS["alipay"]
    if WECHAT_ORDER_NO_RE.match(no):
        return PLATFORM_LABELS["wechat"]
    if JD_ORDER_NO_RE.match(no):
        return "总订单编号"
    return FALLBACK_LABEL


def stamped_pdf(data, filename, seq, lines, name):
    """附件字节标注为 PDF：图片先转单页 PDF，每页盖序号与姓名、首页写单号行。

    lines 为空则只盖序号与姓名，name 为空则只盖序号。文件损坏、加密无法写入等
    一律返回 None。
    """
    try:
        if filename.lower().endswith(IMAGE_SUFFIXES):
            data = _image_pdf(data)
        writer = PdfWriter(clone_from=io.BytesIO(data))
        layouts = [_page_layout(page) for page in writer.pages]
        sizes = [size for size, _ in layouts]
        overlay = PdfReader(io.BytesIO(_overlay(sizes, seq, lines, name)))
        for page, (_, ctm), stamped in zip(writer.pages, layouts, overlay.pages, strict=True):
            if ctm:
                page.merge_transformed_page(stamped, Transformation(ctm))
            else:
                page.merge_page(stamped)
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()
    except Exception:
        return None


def _image_pdf(data):
    """把图片字节转成单页 PDF：按 150 dpi 换算页面尺寸，图片全幅铺放（人工脚本口径）。"""
    img = Image.open(io.BytesIO(data))
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        base = Image.new("RGB", img.size, (255, 255, 255))
        base.paste(img, mask=img.getchannel("A"))
        img = base
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PDF", resolution=150.0)
    return buf.getvalue()


def _page_layout(page):
    """取一页的视口尺寸与叠加层变换（ctm）。

    页面内容坐标是未旋转的页面空间，/Rotate 与 CropBox 只作用于显示。叠加层按
    旋转后的视口尺寸布局（与人工看到的页面一致），再经逆旋转与裁剪框平移写回
    内容空间，标注在阅读器里正立、贴合可见区边角。无旋转且裁剪框在原点时不需
    变换。
    """
    box = page.cropbox
    left, bottom = float(box.left), float(box.bottom)
    width, height = float(box.width), float(box.height)
    rotation = page.rotation % 360
    if rotation == 90:
        return (height, width), (0, 1, -1, 0, left + width, bottom)
    if rotation == 180:
        return (width, height), (-1, 0, 0, -1, left + width, bottom + height)
    if rotation == 270:
        return (height, width), (0, -1, 1, 0, left, bottom + height)
    if left or bottom:
        return (width, height), (1, 0, 0, 1, left, bottom)
    return (width, height), None


def _overlay(sizes, seq, lines, name):
    """按各页视口尺寸生成叠加层 PDF 字节：每页盖序号与姓名，首页写单号行。

    文本矩阵以视口左下角为原点，y 即基线。序号与姓名同在距底 margin 的基线上，
    单号行自序号上方逐行向上排。
    """
    margin = settings.EXPORT_STAMP_MARGIN
    seq_size = settings.EXPORT_STAMP_SEQ_SIZE
    name_size = settings.EXPORT_STAMP_NAME_SIZE
    buf = io.BytesIO()
    c = pdf_canvas.Canvas(buf)
    for pno, (width, height) in enumerate(sizes):
        c.setPageSize((width, height))
        c.setFillColorRGB(*STAMP_COLOR)
        c.setFont(SEQ_FONT, seq_size)
        c.drawString(margin, margin, seq)
        available = width - 2 * margin - _text_width(seq, SEQ_FONT, seq_size) - NAME_GAP
        fitted = _fitted_name(name, available, name_size)
        if fitted:
            c.setFont(CJK_FONT, name_size)
            c.drawRightString(width - margin, margin, fitted)
        if pno == 0 and lines:
            y = margin + seq_size
            c.setFont(CJK_FONT, settings.EXPORT_STAMP_ORDER_SIZE)
            for line in lines:
                c.drawString(margin, y, line)
                y += settings.EXPORT_STAMP_ORDER_GAP
        c.showPage()
    c.save()
    return buf.getvalue()


def _text_width(text, fontname, size):
    return pdfmetrics.stringWidth(text, fontname, size)


def _fitted_name(name, available, size):
    """姓名放不进可用宽度时截断并加省略号。连省略号都放不下则返回空串。"""
    if not name:
        return ""
    if _text_width(name, CJK_FONT, size) <= available:
        return name
    suffix = "..."
    if _text_width(suffix, CJK_FONT, size) > available:
        return ""
    low, high = 0, len(name)
    while low < high:
        mid = (low + high + 1) // 2
        if _text_width(name[:mid] + suffix, CJK_FONT, size) <= available:
            low = mid
        else:
            high = mid - 1
    return name[:low] + suffix
