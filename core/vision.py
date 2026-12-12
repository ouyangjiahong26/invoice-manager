"""票据识别：图片走视觉接口。PDF 按页路由，文本页走文本接口，扫描页渲染成图再走视觉接口。

凭据未配置或识别失败时返回空 dict，不阻塞上传。返回的 dict 含 "_source"
（"text" 或 "image"），供页面显示识别来源。PDF 打不开、超页数或文本量上限、
一个文件里装了多张发票或多种票据类型时，结果带可操作的拆分提示，不静默取第一页。
"""

import base64
import io
import json
import logging
import re
import threading
from datetime import date

import pypdf
import pypdfium2 as pdfium

from django.conf import settings

from . import llm
from .validation import is_platform_order_no, normalize_item_title, repair_platform_order_no

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = (".jpg", ".jpeg", ".png", ".pdf")
PDF_TEXT_MIN_CHARS = 50
PDF_RENDER_SCALE = 2
PDF_MAX_PAGES = 10
PDF_PAGE_TEXT_MAX_CHARS = 5000
PDF_TEXT_MAX_CHARS = 20000
PDF_OPEN_FAILED_TEXT = "无法解析 PDF 文件，可能已加密或已损坏，请解除密码或重新导出后再上传"
PLATFORMS = ("alipay", "wechat", "other", "unknown")


class PdfRecognitionError(Exception):
    """PDF 无法按票据识别：打不开、加密、超页数或文本量上限。文案可直接展示给用户。"""


INVOICE_PROMPT = (
    "这是一张发票文件。只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
    '{"invoice_amount": 数字, "invoice_no": "发票号码", '
    '"remark_order_no": "发票备注区的订单号/单号", '
    '"buyer_name": "购买方名称", "buyer_id": "购买方纳税人识别号", '
    '"invoice_date": "开票日期", "travel_date": "行程单或车票上的乘机或乘车日期", '
    '"departure": "出发地", "destination": "目的地", '
    '"items_summary": "发票经营业务范围或商品服务内容摘要"}。'
    "invoice_amount 为价税合计（元，数字）；invoice_date 与 travel_date 格式为 YYYY-MM-DD，"
    "取不到用空字符串。交通票据（打车、机票、火车票等）的 departure 与 destination 写明"
    "出发地与目的地，保留机场、车站等限定词，非交通票据用空字符串。"
    "无法识别的字段：金额用 null，其余用空字符串。"
)

PAYMENT_PROMPT = (
    "这是一张支付凭证（支付宝、微信或京东的支付记录、账单或交易详情）。只输出一个 JSON 对象，"
    '不要输出任何其他文字或代码围栏，格式：{"amount": 数字, "platform": "alipay|wechat|other|unknown", '
    '"order_no": "平台单号", "merchant_no": "商户单号", "paid_on": "交易日期", '
    '"departure": "出发地", "destination": "目的地"}。'
    "amount 为支付金额（元，数字）；order_no 指平台交易单号：支付宝订单号（20 开头，通常 28 位，"
    "银联等银行渠道可到 32 位）、微信交易单号（4 开头，共 28 位）"
    "或京东订单编号（3 开头，12 或 16 位，取账单详情的总订单编号）；"
    "单号在凭证上可能折行显示，须拼接完整后输出，不要漏掉换行处的数字；"
    "merchant_no 指商家订单号/商户单号（长度不定、可含字母）。"
    "paid_on 为交易日期，格式 YYYY-MM-DD，取不到用空字符串；"
    "打车、机票、火车票等交通支付的 departure 与 destination 写明出发地与目的地，"
    "保留机场、车站等限定词，看不出时用空字符串。"
    '无法识别的字段：amount 用 null，platform 用 "unknown"，其余用空字符串。'
)

REFUND_PROMPT = PAYMENT_PROMPT.replace(
    "这是一张支付凭证（支付宝、微信或京东的支付记录、账单或交易详情）。",
    "这是一张退款凭证（支付宝、微信或京东的退款记录或交易详情）。",
).replace("amount 为支付金额（元，数字）；", "amount 为退款金额（元，数字）；")


def _transfer_prompt(subject):
    """转账凭证提示词：两类转账凭证字段相同，只有首句描述付款方向。"""
    return (
        f"这是一张{subject}。"
        "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
        '{"amount": 数字, "paid_on": "转账日期", "items_summary": "收款方与用途摘要"}。'
        "amount 为转账金额（元，数字），识别不出用 null；paid_on 为转账日期，格式 YYYY-MM-DD，"
        "取不到用空字符串；items_summary 简述收款方与款项用途。"
    )


TRANSFER_PROMPT = _transfer_prompt("对公转账凭证（银行转账回单、对公转账记录、企业网银转账详情等）")

PERSONAL_TRANSFER_PROMPT = _transfer_prompt(
    "私对公转账凭证（个人账户向单位对公账户转账的银行回单、手机银行转账详情等）"
)

SUPPORT_PROMPT = (
    "这是一张报销证明材料（充值或余额消费流水、转账回单、账单截图、行程单等佐证文件）。"
    "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
    '{"amount": 数字, "travel_date": "行程单上的乘机或乘车日期", '
    '"departure": "出发地", "destination": "目的地", '
    '"items_summary": "内容摘要（如：腾讯云充值 1096.50 元入余额）"}。'
    "amount 为图面金额（元，数字），识别不出用 null；items_summary 简述这份材料证明什么。"
    "travel_date 格式为 YYYY-MM-DD，取不到用空字符串；行程单的 departure 与 destination "
    "写明出发地与目的地，保留机场、车站等限定词，其他材料用空字符串。"
)

ORDER_PROMPT = (
    "这是一张支付平台的订单截图（京东订单详情页、购买界面、确认订单页等）。"
    "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
    '{"amount": 数字, "platform": "alipay|wechat|other|unknown", '
    '"order_no": "订单号", "merchant_no": "商户单号", "items_summary": "商品或订单摘要"}。'
    "amount 为订单实付金额（元，数字），看不清用 null；"
    "order_no 指平台订单编号：京东订单编号（3 开头，12 或 16 位，取总订单编号）、"
    "支付宝订单号（20 开头）、微信交易单号（4 开头）；"
    "merchant_no 指商家订单号/商户单号（长度不定、可含字母）；items_summary 简述买了什么。"
    '无法识别的字段：amount 用 null，platform 用 "unknown"，其余用空字符串。'
)

ITEM_PROMPT = (
    "这是一张报销实物图（商品、包装、快递单或物品本身的拍摄照片）。"
    "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
    '{"items_summary": "内容摘要（如：硬盘实物与包装盒）"}。'
    "items_summary 简述照片中的物品或单据，识别不出用空字符串。"
)

# 付款凭证类型说明，配对与字段建议的提示词共用，避免漏掉转账类凭证
PAYMENT_EVIDENCE_KIND_TEXT = (
    "payment 支付记录 / transfer 对公转账凭证 / personal_transfer 私对公转账凭证"
)

PROMPTS = {
    "invoice": INVOICE_PROMPT,
    "payment": PAYMENT_PROMPT,
    "transfer": TRANSFER_PROMPT,
    "personal_transfer": PERSONAL_TRANSFER_PROMPT,
    "refund": REFUND_PROMPT,
    "order": ORDER_PROMPT,
    "support": SUPPORT_PROMPT,
    "item": ITEM_PROMPT,
}

DETECT_KINDS = ("invoice", "payment", "refund", "order", "support", "item", "unknown")

# PDFium 不是线程安全的，不同线程不能同时调用，即使是不同文档。pypdfium2 的
# 文档、页面与文本页对象在析构时也会调用 PDFium，所以调用与对象生命周期都在锁内。
_PDFIUM_LOCK = threading.Lock()

DETECT_PROMPT = (
    "这是一张报销票据文件，可能是电子发票、支付凭证（支付宝、微信或京东的支付记录、账单或交易详情）、"
    "退款凭证（支付宝、微信或京东的退款记录或交易详情）、平台订单截图（京东订单详情、购买界面、"
    "确认订单页等展示订单号的页面）、证明材料（充值/余额消费流水、转账回单、行程单等佐证文件）"
    "或实物图（商品、包装、快递单或物品本身的拍摄照片）之一。先判断票据类型，再提取字段。"
    "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
    '{"kind": "invoice|payment|refund|order|support|item|unknown", "invoice_amount": 数字, '
    '"invoice_no": "发票号码", "remark_order_no": "发票备注区的订单号/单号", '
    '"buyer_name": "购买方名称", "buyer_id": "购买方纳税人识别号", '
    '"invoice_date": "发票开票日期", "travel_date": "行程单或车票上的乘机或乘车日期", '
    '"paid_on": "支付或退款日期", "departure": "出发地", "destination": "目的地", '
    '"items_summary": "商品服务内容或实物内容摘要", "amount": 数字, '
    '"platform": "alipay|wechat|other|unknown", "order_no": "平台单号", '
    '"merchant_no": "商户单号", "handwritten_notes": "图面上的手写文字"}。'
    "kind 为票据类型：invoice 发票 / payment 支付凭证 / refund 退款凭证 / order 平台订单截图"
    "（京东订单详情、购买界面等只展示订单信息、没有支付成功凭证的截图）/ support 证明材料"
    "（流水、回单、行程单等佐证，不是发票、支付凭证或订单截图）/ item 实物图"
    "（商品、包装、快递单等拍摄照片），看不出类型用 unknown；"
    "invoice_amount 为价税合计，amount 为支付、退款、订单或流水金额（元，数字）；"
    "实物图不需要金额与单号。"
    "invoice_date、travel_date、paid_on 的格式为 YYYY-MM-DD，取不到用空字符串；"
    "交通票据（打车、机票、火车票等）的 departure 与 destination 写明出发地与目的地，"
    "保留机场、车站等限定词，看不出时用空字符串。"
    "order_no 指平台交易单号：支付宝订单号（20 开头，通常 28 位，银联等银行渠道可到 32 位）、"
    "微信交易单号（4 开头，共 28 位）"
    "或京东订单编号（3 开头，12 或 16 位，取账单详情的总订单编号）；"
    "单号在凭证上可能折行显示，须拼接完整后输出，不要漏掉换行处的数字；"
    "merchant_no 指商家订单号/商户单号（长度不定、可含字母）。"
    "handwritten_notes 抄录图面上所有手写内容（如手写编号、手写金额、勾画批注），没有手写用空字符串。"
    '与票据类型无关的字段以及无法识别的字段：金额用 null，platform 用 "unknown"，其余用空字符串。'
)


def configured():
    return bool(settings.DEEPSEEK_API_KEY)


def validate_upload(upload):
    """返回错误文案。None 表示通过。"""
    if not (upload.name or "").lower().endswith(ALLOWED_EXTENSIONS):
        return "仅支持 jpg / jpeg / png / pdf 文件"
    if upload.size > MAX_FILE_BYTES:
        return "单个文件不能超过 10 MB"
    return None


def prefill(data, filename, kind):
    """识别单个票据文件，返回回填字段 dict。失败返回 {}。"""
    if not configured() or kind not in PROMPTS:
        return {}
    try:
        if _is_pdf(data, filename):
            result = _prefill_pdf(data, kind, PROMPTS[kind])
        else:
            result = _prefill_image(data, kind, PROMPTS[kind])
    except PdfRecognitionError as exc:
        logger.info("PDF 无法识别：%s：%s", filename, exc)
        return _annotate_repair(_pdf_error_result(str(exc)), kind)
    except Exception:
        logger.exception("识别失败：%s", filename)
        return {}
    return _annotate_repair(result, kind)


def detect(data, filename):
    """判单个票据文件类型并提取字段，返回含 kind 的字段 dict。失败返回 {}。"""
    if not configured():
        return {}
    try:
        if _is_pdf(data, filename):
            return _annotate_review(_prefill_pdf(data, "detect", DETECT_PROMPT, True))
        return _annotate_review(_prefill_image(data, "detect", DETECT_PROMPT, True))
    except PdfRecognitionError as exc:
        logger.info("PDF 无法识别：%s：%s", filename, exc)
        return _annotate_review(_pdf_error_result(str(exc)))
    except Exception:
        logger.exception("识别失败：%s", filename)
        return {}


def reread(data, filename, hints):
    """配对智能体定向重读（ADR-0008）：标准 detect 模式加针对性线索，返回同形状字段 dict。

    hints 为给模型的补充线索文本（候选记录摘要、要重点核对的区域等）。失败返回 {}。
    """
    if not configured():
        return {}
    prompt = (
        "重新仔细识别这张报销票据文件。此前自动识别可能看错了手写标注、备注区文字或金额数字，"
        "请逐字核对后输出修正结果。\n\n" + DETECT_PROMPT + "\n\n补充线索：\n" + hints
    )
    try:
        if _is_pdf(data, filename):
            result = _prefill_pdf(data, "detect", prompt)
        else:
            result = _prefill_image(data, "detect", prompt)
    except PdfRecognitionError as exc:
        logger.info("PDF 无法识别：%s：%s", filename, exc)
        return {}
    except Exception:
        logger.exception("重读失败：%s", filename)
        return {}
    # 重读只用于修正字段：判不出类型的结果不作为修正，避免把记录类型改成未识别
    if not result or result.get("kind") == "unknown":
        return {}
    return _annotate_review(result)


def _is_pdf(data, filename):
    """按内容判 PDF：头部一段内有 %PDF- 魔数即算（腾讯云导出的发票文件名可能无后缀，
    且头部带脏字节，仅按文件名分流会把 PDF 字节当图发给识别服务被拒收）。"""
    if (filename or "").lower().endswith(".pdf"):
        return True
    return b"%PDF-" in data[:1024]


def _prefill_image(data, kind, prompt, keep_unknown=False):
    result = _recognize([_image_part(data), _text_part(prompt)], kind, keep_unknown)
    if result:
        result["_source"] = "image"
    return result


def _prefill_pdf(data, kind, prompt, keep_unknown=False):
    """PDF 识别：按页路由，文本页走文本接口，扫描页渲染成图（#177）。

    单页文本达 PDF_TEXT_MIN_CHARS 走文本识别，没有结果再按图像识别同一页；
    扫描页直接渲染。整份文件超过页数或文本量上限时抛 PdfRecognitionError，
    文案直接展示，提示拆分。多页合并见 _merge_page_results：一个文件里多张
    发票或多种票据类型不再静默取第一页，结果带拆页提示。

    文档在模型调用期间保持打开，但 PDFium 调用与对象析构都在锁内，模型请求在锁外。
    """
    try:
        doc, page_texts = _open_pdf(data)
    except pdfium.PdfiumError:
        raise PdfRecognitionError(PDF_OPEN_FAILED_TEXT) from None
    if len(page_texts) > PDF_MAX_PAGES:
        raise PdfRecognitionError(
            f"文件共 {len(page_texts)} 页，超过 {PDF_MAX_PAGES} 页上限，请拆分后上传"
        )
    if sum(len(text) for text in page_texts) > PDF_TEXT_MAX_CHARS:
        raise PdfRecognitionError(f"文件文本量超过 {PDF_TEXT_MAX_CHARS} 字上限，请拆分后上传")
    try:
        results = _recognize_pdf_pages(doc, page_texts, kind, prompt, keep_unknown)
    finally:
        if doc is not None:
            with _PDFIUM_LOCK:
                doc.close()
    if not results:
        if doc is None:
            raise PdfRecognitionError(
                "PDF 打开失败，仅按文本识别也没有得到结果，请重新导出后再上传"
            )
        return {}
    merged = _merge_page_results(results, kind)
    merged["_source"] = "text" if all(r.get("_source") == "text" for r in results) else "image"
    return merged


def _recognize_pdf_pages(doc, page_texts, kind, prompt, keep_unknown):
    """逐页识别：文本达门槛的页先走文本接口，没有结果或扫描页渲染成图（#177）。"""
    results = []
    for index, page_text in enumerate(page_texts):
        result = None
        if len(page_text) >= PDF_TEXT_MIN_CHARS:
            result = _recognize(
                [
                    _text_part(
                        prompt
                        + "\n\n以下是本页提取的文本内容：\n"
                        + page_text[:PDF_PAGE_TEXT_MAX_CHARS]
                    )
                ],
                kind,
            )
            if result:
                result["_source"] = "text"
        if not result and doc is not None:
            png = _render_page(doc, index)
            result = _recognize([_image_part(png), _text_part(prompt)], kind, keep_unknown)
        if result:
            results.append(result)
    return results


def _pdf_error_result(message):
    """PDF 无法识别时返回未识别记录，提示随识别卡片展示（#177）。"""
    return {"kind": "unknown", "needs_review": True, "review_reason": message}


def _pypdf_page_texts(data):
    """pypdf 兜底提取各页文本。完全打不开时抛 PdfRecognitionError（#177）。"""
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        return [page.extract_text() or "" for page in reader.pages]
    except Exception:
        raise PdfRecognitionError(PDF_OPEN_FAILED_TEXT) from None


def _open_pdf(data):
    """打开 PDF 并逐页提取文本，返回 (文档, 各页文本)。

    PDFium 打开失败时先在第一个 %PDF- 处截断重试（线上文件头常带脏字节），
    仍失败退回 pypdf 提取纯文本，此时文档为 None，不能渲染成图。调用方负责
    关闭文档；文本提取逐页进行，单页失败按无文本处理，退回图像识别。
    """
    with _PDFIUM_LOCK:
        doc = None
        try:
            doc = pdfium.PdfDocument(data)
        except pdfium.PdfiumError:
            offset = data.find(b"%PDF-")
            if offset > 0:
                try:
                    doc = pdfium.PdfDocument(data[offset:])
                except pdfium.PdfiumError:
                    doc = None
        if doc is None:
            return None, _pypdf_page_texts(data)
        texts = []
        try:
            for index in range(len(doc)):
                page = doc[index]
                try:
                    texts.append(page.get_textpage().get_text_range())
                except Exception:
                    texts.append("")
                finally:
                    page.close()
            return doc, texts
        except Exception:
            doc.close()
            raise


def _render_page(doc, index):
    """在锁内加载并渲染一页为 PNG 字节，页面对象在锁内关闭。"""
    with _PDFIUM_LOCK:
        page = doc[index]
        try:
            return _render_png(page)
        finally:
            page.close()


def _render_png(page):
    """按 PDF_RENDER_SCALE 渲染单页为 PNG 字节，送图像接口。"""
    buf = io.BytesIO()
    page.render(scale=PDF_RENDER_SCALE).to_pil().save(buf, format="PNG")
    return buf.getvalue()


def _pages_to_merge(results, kind):
    """选参与合并的页与合并后的类型。返回 (pages, merged_kind, merged, conflict)。

    pages 为 None 表示无法按单一类型合并：conflict=True 是各页判出了不同的
    类型（提示拆页），conflict=False 是没有任何页判出类型（按未识别返回，
    不挂拆页提示）。kind 已指定时不分类型，所有页参与合并（prefill 的结果
    不含 kind 字段）。
    """
    if kind not in (None, "detect"):
        return results, kind, dict(results[0]), False
    kinds = {result.get("kind") for result in results} - {"unknown", None}
    # 同一份账单里既有改判为支付记录的页又有证明材料页时按支付记录合并，
    # 改判不应把一份账单拆成两种类型
    same_bill = kinds == {"payment", "support"}
    if not same_bill and len(kinds) > 1:
        return (
            None,
            None,
            next(
                (dict(result) for result in results if result.get("kind") in kinds),
                dict(results[0]),
            ),
            True,
        )
    if not kinds:
        return None, None, dict(results[0]), False
    page_kinds = ("payment", "support") if same_bill else tuple(kinds)
    merged_kind = "payment" if same_bill else page_kinds[0]
    # 只合并判出该类型的页：未识别页的金额与单号可能属于另一张票据
    pages = [item for item in results if item.get("kind") in page_kinds]
    merged = dict(pages[0])
    merged["kind"] = merged_kind
    # 改判来源可能写在任意一页上，合并时继承，卡片提示不因页序丢失
    corrected = next(
        (item["kind_corrected_from"] for item in pages if item.get("kind_corrected_from")),
        "",
    )
    if corrected:
        merged["kind_corrected_from"] = corrected
    return pages, merged_kind, merged, False


def _merge_page_results(results, kind=None):
    """合并逐页识别结果。各页类型不一致时标未识别并提示拆页，不静默取首页。

    kind 为 detect 或缺省时按各页识别出的类型判定，否则按调用方指定类型合并
    （prefill 路径的识别结果不含 kind 字段）。未识别页可能与识别出类型的页共存，
    合并按判出的类型走，字段仍从各页取；全部页都未识别时不提示拆页，按未识别返回。
    """
    pages, merged_kind, merged, conflict = _pages_to_merge(results, kind)
    if conflict:
        merged["kind"] = "unknown"
        merged["needs_review"] = True
        merged["review_reason"] = "同一文件里识别出多种票据类型，请拆分后分别上传"
        return merged
    if pages is None:
        return merged
    _merge_fields(pages, merged)
    # 纠正标记跟着提供单号的那一页，避免给另一页未纠正的单号挂提示
    merged.pop("order_no_repaired", None)
    number_page = next((item for item in pages if item.get("order_no")), None)
    if number_page is not None and number_page.get("order_no_repaired"):
        merged["order_no_repaired"] = True
    # 金额按页合计后再改判：单号与金额分处不同页时也能凑齐，合计口径不受页序影响。
    # 证明材料只在自动判类型时合计（改判为支付记录要用），显式类型保持首页金额
    if merged_kind in ("payment", "transfer", "personal_transfer", "refund") or (
        kind in (None, "detect") and merged_kind == "support"
    ):
        values = [item.get("amount") for item in pages if item.get("amount") is not None]
        if values:
            merged["amount"] = round(sum(values), 2)
    if kind in (None, "detect"):
        merged = reconcile_kind(merged)
    _apply_split_hint(merged, pages, merged_kind)
    notes = [
        result.get("handwritten_notes") for result in results if result.get("handwritten_notes")
    ]
    if notes:
        merged["handwritten_notes"] = "；".join(notes)
    return merged


def _apply_split_hint(merged, pages, merged_kind):
    """一个文件里像装了多张发票时给合并结果挂拆页提示（#177）。"""
    if merged_kind != "invoice":
        return
    reason = _multi_invoice_reason(pages)
    if reason:
        merged["needs_review"] = True
        merged["review_reason"] = reason


def _merge_fields(pages, merged):
    """各页字段取首个非空值填进合并结果，字段顺序见键列表。"""
    for key in (
        "invoice_amount",
        "order_no",
        "merchant_no",
        "invoice_no",
        "remark_order_no",
        "invoice_date",
        "travel_date",
        "paid_on",
        "departure",
        "destination",
        "items_summary",
    ):
        for result in pages:
            if result.get(key):
                merged[key] = result[key]
                break


def _multi_invoice_reason(pages):
    """发票页是否像一个文件里装了多张发票，是则返回拆页提示，否则 None（#177）。

    只对多页判断：号码不同即判多张；都读不到号码但票面金额不同也算。每页只取
    一个票面金额（优先 invoice_amount，缺了退回 amount），同一页两个字段并存
    不算多张。同一张发票重复打印页的号码要么都为空要么相同，金额一致时不提示。
    """
    if len(pages) < 2:
        return None
    numbers = sorted({str(item.get("invoice_no") or "").strip() for item in pages} - {""})
    if len(numbers) > 1:
        return "同一文件里识别出多张不同发票（号码 " + "、".join(numbers) + "），请拆分后分别上传"
    amounts = sorted(
        {
            item["invoice_amount"] if item.get("invoice_amount") is not None else item["amount"]
            for item in pages
            if item.get("invoice_amount") is not None or item.get("amount") is not None
        }
    )
    if not numbers and len(amounts) > 1:
        return "同一文件里有多张发票页且金额不同，可能包含多张发票，请拆分后分别上传"
    return None


def _recognize(parts, kind, keep_unknown=False):
    """调一次模型并解析，返回有意义的结果。失败/无意义返回 {}。

    keep_unknown 用于自动判类型：模型给出未识别类型也是结论，页面标为未识别并提示核对。
    """
    content = _content(parts)
    if content is None:
        return {}
    try:
        result = _parse_content(content, kind)
    except (TypeError, ValueError):
        logger.warning("DeepSeek 回复无法解析为 JSON：%s", (content or "")[:200])
        return {}
    if keep_unknown and result.get("kind") == "unknown":
        return result
    return result if _meaningful(kind, result) else {}


def _content(parts):
    """调一次模型并返回回复正文。失败返回 None。"""
    response = _post(
        {
            "model": settings.DEEPSEEK_MODEL,
            "messages": [{"role": "user", "content": parts}],
            "thinking": {"type": "disabled"},
        }
    )
    if not response:
        return None
    try:
        return response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        logger.warning("DeepSeek 回复结构异常：%s", str(response)[:200])
        return None


def _post(payload):
    """调一次模型，失败按共享策略重试后退避，仍失败返回 None。"""
    return llm.post(payload, timeout=settings.MODEL_TIMEOUT_DETECT)


def _text_part(text):
    return {"type": "text", "text": text}


def _image_part(data):
    mime = "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"
    url = f"data:{mime};base64," + base64.b64encode(data).decode()
    return {"type": "image_url", "image_url": {"url": url}}


def _meaningful(kind, result):
    if kind == "detect":
        return (
            result.get("kind") != "unknown"
            or result.get("amount") is not None
            or result.get("invoice_amount") is not None
        )
    if kind == "invoice":
        return result.get("invoice_amount") is not None or bool(result.get("invoice_no"))
    if kind in ("transfer", "personal_transfer"):
        return result.get("amount") is not None or bool(result.get("items_summary"))
    if kind == "support":
        return result.get("amount") is not None or bool(result.get("items_summary"))
    if kind == "order":
        return (
            result.get("amount") is not None
            or bool(result.get("order_no"))
            or bool(result.get("merchant_no"))
            or bool(result.get("items_summary"))
        )
    if kind == "item":
        return True  # 实物图可以没有文字，识别出类型即保留

    return (
        result.get("amount") is not None
        or bool(result.get("order_no"))
        or bool(result.get("merchant_no"))
    )


def _parse_amount(raw):
    if raw is None:
        return None
    text = str(raw).replace("￥", "").replace("¥", "").replace(",", "").strip()
    try:
        return round(float(text), 2)
    except ValueError:
        return None


def _text(raw):
    return str(raw or "").strip()


def _load_json(content):
    """解析回复正文为 JSON。非法时抛 ValueError，兜底剥离围栏。"""
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:]
    return json.loads(text)


DATE_RE = re.compile(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})")


def _date(raw):
    """把识别到的日期归一为 YYYY-MM-DD，取不到或非法日期返回空串。"""
    match = DATE_RE.search(str(raw or ""))
    if not match:
        return ""
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def _parse_content(content, kind):
    """解析回复正文为回填字段。JSON 非法时抛 ValueError。

    平台单号零串多读一位是常见识别错误，解析后按格式纠正并标记，供复核提示使用。
    """
    result = _parse_fields(content, kind)
    repaired = repair_platform_order_no(result.get("order_no") or "")
    if repaired and repaired != result.get("order_no"):
        result["order_no"] = repaired
        result["order_no_repaired"] = True
    return result


def _parse_fields(content, kind):
    """按类型把回复正文解析成字段 dict。JSON 非法时抛 ValueError。"""
    data = _load_json(content)
    if kind == "invoice":
        return {
            "invoice_amount": _parse_amount(data.get("invoice_amount")),
            "invoice_no": _text(data.get("invoice_no")),
            "remark_order_no": _text(data.get("remark_order_no")),
            "buyer_name": _text(data.get("buyer_name")),
            "buyer_id": _text(data.get("buyer_id")),
            "invoice_date": _date(data.get("invoice_date")),
            "travel_date": _date(data.get("travel_date")),
            "departure": _text(data.get("departure")),
            "destination": _text(data.get("destination")),
            "items_summary": _text(data.get("items_summary")),
        }
    if kind == "support":
        return {
            "amount": _parse_amount(data.get("amount")),
            "travel_date": _date(data.get("travel_date")),
            "departure": _text(data.get("departure")),
            "destination": _text(data.get("destination")),
            "items_summary": _text(data.get("items_summary")),
        }
    if kind == "item":
        return {"items_summary": _text(data.get("items_summary"))}
    if kind in ("transfer", "personal_transfer"):
        return {
            "amount": _parse_amount(data.get("amount")),
            "paid_on": _date(data.get("paid_on")),
            "items_summary": _text(data.get("items_summary")),
        }
    platform = _text(data.get("platform")).lower()
    if kind == "order":
        return {
            "amount": _parse_amount(data.get("amount")),
            "platform": platform if platform in PLATFORMS else "unknown",
            "order_no": _text(data.get("order_no")),
            "merchant_no": _text(data.get("merchant_no")),
            "items_summary": _text(data.get("items_summary")),
        }
    if kind == "detect":
        detected = _text(data.get("kind")).lower()
        return reconcile_kind(
            {
                "kind": detected if detected in DETECT_KINDS else "unknown",
                "invoice_amount": _parse_amount(data.get("invoice_amount")),
                "invoice_no": _text(data.get("invoice_no")),
                "remark_order_no": _text(data.get("remark_order_no")),
                "buyer_name": _text(data.get("buyer_name")),
                "buyer_id": _text(data.get("buyer_id")),
                "invoice_date": _date(data.get("invoice_date")),
                "travel_date": _date(data.get("travel_date")),
                "paid_on": _date(data.get("paid_on")),
                "departure": _text(data.get("departure")),
                "destination": _text(data.get("destination")),
                "items_summary": _text(data.get("items_summary")),
                "amount": _parse_amount(data.get("amount")),
                "platform": platform if platform in PLATFORMS else "unknown",
                "order_no": _text(data.get("order_no")),
                "merchant_no": _text(data.get("merchant_no")),
                "handwritten_notes": _text(data.get("handwritten_notes")),
            }
        )
    return {
        "amount": _parse_amount(data.get("amount")),
        "platform": platform if platform in PLATFORMS else "unknown",
        "order_no": _text(data.get("order_no")),
        "merchant_no": _text(data.get("merchant_no")),
        "paid_on": _date(data.get("paid_on")),
        "departure": _text(data.get("departure")),
        "destination": _text(data.get("destination")),
    }


def reconcile_kind(result):
    """类型一致性校验：支付记录被识别服务判成证明材料时按支付记录处理。

    证明材料不参与单号互证与金额配平，支付记录一旦落成该类型，识别出的金额与平台单号
    就失去作用，条目会因缺付款凭证而不能提交。带金额与平台单号或商户单号的文件是支付
    凭证；行程单、充值流水、转账回单没有平台支付单号，不受影响。用户显式指定的类型
    （prefill）不经此校验。
    """
    if (
        result.get("kind") == "support"
        and result.get("amount") is not None
        and (result.get("order_no") or result.get("merchant_no"))
    ):
        result["kind_corrected_from"] = "support"
        result["kind"] = "payment"
    return result


def review_reasons(result):
    """识别结果的存疑原因。只依据确定的事实：类型被改判、关键字段没取到或格式不符。

    证明材料有平台单号或商户单号却没有金额时处于类型边界，可能是漏读金额的支付记录。
    """
    reasons = []
    if result.get("kind_corrected_from"):
        reasons.append("识别为证明材料，按支付记录处理，可改回证明材料")
    reasons.extend(_order_no_reasons(result))
    reasons.extend(_kind_review_reasons(result))
    return reasons


def _order_no_reasons(result, kind=None):
    """平台单号本身的存疑原因：纠正过的多读一位，以及填了号却不符合任何平台格式。

    格式不符只对支付记录判：与 check_item 同口径。其他票据类型的单号可能不在
    格式表里（平台上非支付宝、微信、京东的单号），不能据此判存疑。kind 缺省取结果里
    的类型判定，显式类型回填（prefill）没有该字段，由调用方传入。
    """
    reasons = []
    if result.get("order_no_repaired"):
        reasons.append("平台单号多读一位，已按格式纠正，请核对")
    order_no = str(result.get("order_no") or "").strip()
    kind = kind or result.get("kind")
    if kind == "payment" and order_no and not is_platform_order_no(order_no):
        # 折行处拼接时少读一位是这类错误的常见形态，提示写清楚核对什么
        reasons.append("平台单号格式不符，可能折行少读，请与凭证核对")
    return reasons


def _kind_review_reasons(result):
    """按类型检查关键字段。实物图没有必填字段，不判存疑。"""
    kind = result.get("kind")
    if kind == "unknown":
        return ["未能识别票据类型，请手动选择"]
    if kind == "item":
        return []
    if kind == "invoice":
        return _pick_reasons(
            (result.get("invoice_amount") is None, "未识别到发票金额"),
            (not result.get("invoice_no"), "未识别到发票号码"),
        )
    amount_missing = result.get("amount") is None
    number_missing = not (result.get("order_no") or result.get("merchant_no"))
    if kind == "support":
        # 证明材料金额选填（ADR-0011），有单号却没金额时才按类型边界提示
        return _pick_reasons(
            (amount_missing and not number_missing, "证明材料与支付记录的类型边界，请核对")
        )
    if kind == "order":
        # 平台订单截图金额选填（ADR-0029），只按单号判存疑
        return _pick_reasons((number_missing, "未识别到订单号或商户单号"))
    return _pick_reasons(
        (amount_missing, "未识别到金额"),
        (number_missing, "未识别到平台单号或商户单号"),
    )


def _pick_reasons(*pairs):
    """按条件取原因文案，保持给定顺序。"""
    return [reason for keep, reason in pairs if keep]


def _annotate_review(result):
    """自动判类型的识别结果补改判来源与存疑标记。失败结果（空 dict）不补。

    逐页识别时已按页改判，多页合并后可能才凑齐金额与单号，这里对最终结果再校验一次。
    结果里已带的 review_reason（多页合并的拆页提示等）保留在最前。
    """
    if not result:
        return result
    reconcile_kind(result)
    reasons = review_reasons(result)
    earlier = result.get("review_reason")
    result["needs_review"] = bool(reasons) or bool(earlier)
    if reasons or earlier:
        result["review_reason"] = "；".join(([earlier] if earlier else []) + reasons)
    return result


def _annotate_repair(result, kind):
    """显式类型回填时补出单号核对提示。

    回填结果不带类型判定，卡片上的单号提示不走审查通道。单号有问题时把关键字段
    缺失的提示一并列出，与自动判类型的识别结果同一套文案。
    """
    reasons = _order_no_reasons(result, kind)
    if not reasons:
        return result
    reasons.extend(_kind_review_reasons(result))
    result["needs_review"] = True
    result["review_reason"] = "；".join(reasons)
    return result


def group_suggest(records, evidence=None, existing_groups=None):
    """LLM 兜底配对：records 为未配对记录摘要（suggest.pair_summary 形状：id、kind、amount、
    order_no、merchant_no、remark_order_no、invoice_no、handwritten_notes、filename、
    items_summary），evidence 为不参与成组、只作归属证据的记录摘要（平台订单截图与证明材料），
    existing_groups 为规则已配成的组，元素形如 {"ids": [id, ...], "records": [成员摘要]}，
    作为归属建议的目标候选，成员摘要形状同 records。
    返回 {"groups": [[id, ...], ...], "attach": [{"id", "group"}]}：groups 为可成组的
    id 分组，attach 为证据记录的归属建议。失败返回空结构，退化为未配对提示，不阻断。"""
    evidence = evidence or []
    existing_groups = existing_groups or []
    if not configured() or not (records or evidence):
        return {"groups": [], "attach": []}
    record_kinds = {record.get("kind") for record in records}
    evidence_kinds = {record.get("kind") for record in evidence}
    support_records = "support" in record_kinds
    support_evidence = "support" in evidence_kinds
    record_kind_text = f"invoice 发票 / {PAYMENT_EVIDENCE_KIND_TEXT} / refund 退款"
    if support_records:
        record_kind_text += " / support 证明材料"
    evidence_kind_text = "平台订单截图（kind=order）"
    if support_evidence:
        evidence_kind_text += "与证明材料（kind=support）"
    support_rule = (
        "records 里的证明材料（kind=support）可以随发票与付款凭证一起成组，"
        "它不计入该组金额，也不改变发票金额与付款凭证合计。"
        if support_records
        else ""
    )
    prompt = (
        f"以下是一批未能按单号自动配对的报销票据记录（kind：{record_kind_text}；"
        "amount 为金额，order_no 为平台单号，merchant_no 为商户单号，"
        "remark_order_no 为发票备注单号，invoice_no 为发票号码，handwritten_notes 为手写标注，"
        "filename 为文件名，items_summary 为商品或订单摘要）。"
        "按单号、金额与常识把能组成一条报销的记录归组：每组至少一张发票（invoice）和一份付款凭证"
        f"（{PAYMENT_EVIDENCE_KIND_TEXT}），退款（refund）挂到对应付款凭证所在组。"
        "一笔付款凭证可能对应多张发票（合并下单、分单开票），这些发票与该笔付款凭证应归入"
        "同一组。归组前先核算金额：每组的发票金额合计应与付款凭证金额相等，或只差商家优惠、立减"
        "造成的小额差异（几元以内），合计对不上的组合不要输出；结合商家、订单号与商品摘要判断"
        "归属。金额与组合对不上、或同金额记录多到无法区分时不要强行分组。"
        f"evidence 是{evidence_kind_text}：不计入金额，也不能放进 groups；"
        "若截图或材料摘要里的商户、金额、时间等信息与某个组属于同一笔消费，可在 attach 里"
        "给出归属建议。证明材料可以挂到只有发票的单边发票组，平台订单截图的目标必须是同时含发票"
        "与付款凭证的组。"
        f"{support_rule}"
        "existing_groups 是已配成的组，ids 为成员记录 id，records 为成员摘要。"
        "attach 的 group 必须完整复制目标组在 existing_groups 里的全部 ids，包括组里已有的订单截图"
        "与证明材料，不要加入当前证据记录的 id，漏一个就不算同一个组，不确定就不要给建议。"
        "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
        '{"groups": [[id, ...], ...], "attach": [{"id": 证据记录 id, "group": [目标组 id, ...]}]}，'
        "groups 只包含能配对的记录 id，配不上的不要输出；没有归属建议时 attach 为空数组。"
    )
    try:
        content = _content(
            [
                _text_part(
                    prompt
                    + "\n\n记录列表：\n"
                    + json.dumps(
                        {
                            "records": records,
                            "evidence": evidence,
                            "existing_groups": existing_groups,
                        },
                        ensure_ascii=False,
                    )
                )
            ]
        )
        if content is None:
            return {"groups": [], "attach": []}
        return _parse_group_suggest(content, records, evidence)
    except Exception:
        logger.warning("LLM 配对建议解析失败", exc_info=True)
        return {"groups": [], "attach": []}


def _parse_group_suggest(content, records, evidence):
    """解析配对回复：组内只留候选 id，归属建议只留证据 id 与非空组 id 列表。"""
    data = _load_json(content)
    valid = {record["id"] for record in records}
    evidence_ids = {record["id"] for record in evidence}
    result = []
    raw_groups = data.get("groups")
    for group in raw_groups if isinstance(raw_groups, list) else []:
        if not isinstance(group, list):
            continue
        ids = [i for i in group if i in valid]
        if len(ids) >= 2:
            result.append(ids)
    attach = []
    raw_attach = data.get("attach")
    for entry in raw_attach if isinstance(raw_attach, list) else []:
        if not isinstance(entry, dict):
            continue
        rid = entry.get("id")
        target = entry.get("group")
        if not isinstance(rid, int) or rid not in evidence_ids:
            continue
        if not isinstance(target, list):
            continue
        target_ids = [i for i in target if isinstance(i, int)]
        if target_ids:
            attach.append({"id": rid, "group": target_ids})
    return {"groups": result, "attach": attach}


def field_suggest(groups, categories):
    """LLM 建议明细文案与类别：groups 为组成员摘要列表的列表（成员 {id, kind, amount,
    items_summary, invoice_date, travel_date, paid_on, departure, destination}），
    categories 为 [{id, name, description}]。返回
    {"suggestions": [{"title", "category_id"}]}（与组等长，无建议的位置为 None）。
    失败返回 {}（确认页字段留空手填）。"""
    if not configured() or not groups or not categories:
        return {}
    prompt = (
        "以下是若干组报销票据（普通组至少一张发票和一份付款凭证，单边发票组至少一张发票，"
        f"可能带平台订单截图；kind：invoice 发票 / {PAYMENT_EVIDENCE_KIND_TEXT} / "
        "refund 退款 / order 平台订单截图；amount 为金额；items_summary 为发票商品服务摘要；"
        "invoice_date 为发票开票日期，travel_date 为行程单或车票出行日期，paid_on 为支付交易日期，"
        "departure 与 destination 为出发地与目的地，取不到时为空字符串）。参考类别表，为每组拟一条"
        "明细文案并从类别表中选一个类别 id。明细文案标准：只写买了什么，不超过 40 字；单一商品写商品名；"
        "同一种商品多件用 ×N 后缀，如：绿联USB3.0转千兆网口×2；多个商品或书名用顿号连接，"
        "不用空格加号、斜杠、分号；条目多到超过 40 字时保留前几个，末尾写“等 N 件”，N 是总件数；"
        "去掉发票 OCR 带的 *品类* 前缀，如：*日用杂品*绝缘胶带 写成 绝缘胶带。"
        "交通票据的明细：组内是打车、机票、火车票等交通票据，且选中的类别是“市内交通费”或"
        "“高铁/飞机/火车”时，明细写成“出发地到目的地 YYYY-MM-DD”。出发地与目的地取组内记录的 "
        "departure、destination，没有时从 items_summary 提取，保留机场、车站等限定词；"
        "日期按 travel_date（行程单或车票出行日期）、paid_on（支付交易日期）、invoice_date"
        "（发票开票日期）的顺序取第一个非空值，都没有时只写“出发地到目的地”，不编造日期；"
        "出发地或目的地缺失时改用清理后的发票摘要，不写半段路线；不写“打车”“客运服务费”这类泛化词。"
        "订票费、住宿费、差旅其他与其他类别仍按商品或服务名写。"
        "只输出一个 JSON 对象，不要输出任何其他文字或代码围栏，格式："
        '{"suggestions": [{"title": "明细文案", "category_id": 数字}, ...]}，'
        "suggestions 与组顺序一致、等长。"
    )
    try:
        content = _content(
            [
                _text_part(
                    prompt
                    + "\n\n分组：\n"
                    + json.dumps(groups, ensure_ascii=False)
                    + "\n\n类别表：\n"
                    + json.dumps(categories, ensure_ascii=False)
                )
            ]
        )
        if content is None:
            return {}
        suggestions = _load_json(content).get("suggestions")
        if not isinstance(suggestions, list):
            return {}
        valid_ids = {int(category["id"]) for category in categories}
        result = []
        for entry in suggestions[: len(groups)]:
            if not isinstance(entry, dict):
                result.append(None)
                continue
            title = normalize_item_title(_text(entry.get("title")))
            try:
                category_id = int(entry.get("category_id"))
            except (TypeError, ValueError):
                category_id = None
            if category_id not in valid_ids:
                category_id = None
            result.append({"title": title, "category_id": category_id} if title else None)
        result.extend([None] * (len(groups) - len(result)))  # 模型少给时补 None，保证与组等长
        return {"suggestions": result}
    except Exception:
        logger.warning("LLM 字段建议解析失败", exc_info=True)
        return {}
