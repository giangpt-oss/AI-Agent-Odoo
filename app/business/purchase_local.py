"""Deterministic Vietnamese natural-language helpers for Odoo Purchasing (RFQ / PO)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Optional

_PO_NAME_RE = re.compile(r"\b(P(?:O)?\d{3,})\b", re.I)

_PAYMENT_TERM_MAP = {
    "thanh toan ngay": ("Thanh toán ngay", "Immediate Payment"),
    "thanh toan ngay lap tuc": ("Thanh toán ngay", "Immediate Payment"),
    "tra ngay": ("Thanh toán ngay", "Immediate Payment"),
    "ngay lap tuc": ("Thanh toán ngay", "Immediate Payment"),
    "cuoi thang ke tiep": ("Cuối tháng kế tiếp", "End of Following Month"),
    "10 ngay sau ngay cuoi thang ke tiep": ("10 ngày sau ngày cuối tháng kế tiếp", "10 Days After End of Next Month"),
    "30% tra ngay, con lai tra trong 60 ngay": ("30% trả ngay, còn lại trả trong 60 ngày", "30% Now, Balance 60 Days"),
    "trong 30 ngay, giam 2% trong 7 ngay": ("Trong 30 ngày, giảm 2% trong 7 ngày", "2% 7 Days, Net 30"),
    "90 ngay, vao ngay 10": ("90 ngày, vào ngày 10", "90 Days, on the 10th"),
}

_ARBITRARY_QUERIES = {"bất kỳ", "bất kì", "bất kỳ ai", "gì cũng được", "nào cũng được"}

_CANCEL_DRAFT_PHRASES = {
    "hủy", "huy", "hủy bỏ", "huy bo", "hủy nháp", "huy nhap",
    "bỏ qua nháp", "thôi không tạo nữa", "thoi khong tao nua",
    "không tạo nữa", "khong tao nua", "dừng lại", "dung lai",
    "thôi", "thoi", "hủy tạo", "huy tao",
}

_OFF_TOPIC_OR_QUERY_RE = re.compile(
    r"\?|\b(?:cho tôi biết|cho mình biết|cho em biết|là gì|như thế nào|ở đâu|khi nào|bao nhiêu|giải thích|tóm tắt|"
    r"quy chế|nội quy|chính sách|sổ tay|tài liệu|sơ đồ|hướng dẫn|quy trình|nghiệp vụ|"
    r"drive|gmail|calendar|docs|sheets|slides|mail|email|lịch|cuộc họp|"
    r"xem|tra cứu|tìm kiếm|kiểm tra|liệt kê|báo cáo|tạo|hủy|huỷ|xác nhận)\b",
    re.I,
)


def is_cancel_draft_phrase(text: str) -> bool:
    folded = fold_vi(text).rstrip(".!?")
    if folded in {fold_vi(p) for p in _CANCEL_DRAFT_PHRASES}:
        return True
    return bool(re.fullmatch(
        r"(?:huy|bo)(?:\s+(?:bo|di|nhap|tao|lap))?(?:\s+(?:tao|lap|nhap))?\s+(?:don\s+(?:mua\s+)?hang|don\s+mua|rfq|phieu(?:\s+kho)?)(?:\s+(?:nay|di|nhe|nha))?",
        folded,
    ))


def is_resume_purchase_draft_phrase(text: str) -> bool:
    folded = fold_vi(text).rstrip(".!?")
    return bool(re.fullmatch(
        r"(?:quay lai|tiep tuc|mo lai|tro lai|ve lai)(?:\s+(?:voi|lam|tao|soan))?\s+(?:nhap\s+)?(?:don mua(?: hang)?|rfq|yeu cau bao gia mua(?: hang)?)(?:\s+(?:nay|do|truoc|nhe|nha|di))?",
        folded,
    ))


def fold_vi(text: str) -> str:
    """Fold Vietnamese accents and whitespace for robust comparison."""
    s = unicodedata.normalize("NFD", (text or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.casefold()).strip()


_VI_ORDINAL_WORDS: dict[str, int] = {
    "dau tien": 1,
    "dau": 1,
    "nhat": 1,
    "mot": 1,
    "hai": 2,
    "nhi": 2,
    "ba": 3,
    "tu": 4,
    "bon": 4,
    "nam": 5,
    "sau": 6,
    "bay": 7,
    "tam": 8,
    "chin": 9,
    "muoi": 10,
}

_VI_ORDINAL_TOKEN = r"\d+|dau tien|dau|nhat|mot|hai|nhi|ba|tu|bon|nam|sau|bay|tam|chin|muoi"
_VI_SUPPLIER_NOUN = r"nha cung cap|ncc"
_VI_PRODUCT_NOUN = r"san pham|sp|mat hang|hang hoa"
_VI_ENTITY_NOUN = rf"{_VI_SUPPLIER_NOUN}|{_VI_PRODUCT_NOUN}"
_VI_GENERIC_NOUN = r"muc|cai|dong|so|ket qua|lua chon|phuong an"

_VI_ORDINAL_RE = re.compile(
    rf"^(?:"
    rf"(?:chon\s+)?(?:(?P<kind1>{_VI_ENTITY_NOUN})\s+)?(?:(?:{_VI_GENERIC_NOUN})\s+)?thu\s+(?P<ord1>{_VI_ORDINAL_TOKEN})"
    rf"|chon\s+(?:(?P<kind2>{_VI_ENTITY_NOUN})\s+)?(?:(?:{_VI_GENERIC_NOUN})\s+)?(?P<ord2>{_VI_ORDINAL_TOKEN})"
    rf"|(?P<kind3>{_VI_ENTITY_NOUN})\s+(?:so\s+)?(?P<ord3>{_VI_ORDINAL_TOKEN})"
    rf")$"
)


@dataclass(frozen=True)
class OrdinalSelection:
    index: int
    target_kind: Optional[Literal["supplier", "product"]] = None


def _normalize_ordinal_kind(raw_kind: Optional[str]) -> Optional[Literal["supplier", "product"]]:
    if not raw_kind:
        return None
    if raw_kind in ("nha cung cap", "ncc"):
        return "supplier"
    if raw_kind in ("san pham", "sp", "mat hang", "hang hoa"):
        return "product"
    return None


def parse_vi_ordinal_target(text: str) -> Optional[OrdinalSelection]:
    """Parse Vietnamese ordinal selection preserving entity kind (supplier/product/generic)."""
    folded = fold_vi(text).rstrip(".!?")
    if not folded:
        return None
    m = _VI_ORDINAL_RE.fullmatch(folded)
    if not m:
        return None
    tok = m["ord1"] or m["ord2"] or m["ord3"]
    if tok.isdigit():
        val = int(tok)
        if val < 1:
            return None
    else:
        val = _VI_ORDINAL_WORDS.get(tok)
        if val is None:
            return None
    raw_kind = m["kind1"] or m["kind2"] or m["kind3"]
    return OrdinalSelection(index=val, target_kind=_normalize_ordinal_kind(raw_kind))


def parse_vi_ordinal_selection(text: str) -> Optional[int]:
    """Parse explicit Vietnamese ordinal selection phrases like 'chọn thứ hai', 'mục thứ 2', 'chọn số 2'."""
    sel = parse_vi_ordinal_target(text)
    return sel.index if sel is not None else None


def parse_purchase_date(raw: str, timezone: str = "UTC") -> Optional[str]:
    """Honor explicit offsets. A date without a clock keeps its calendar day."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    text = (raw or "").strip()
    date = re.fullmatch(
        r"(?:(\d{1,2})[/-](\d{1,2})[/-](\d{4})|(\d{4})-(\d{1,2})-(\d{1,2}))"
        r"(?:[T\s](\d{1,2}):(\d{2})(?::(\d{2}))?(Z|[+-]\d{2}:?[0-5]\d)?)?", text,
    )
    if not date:
        return None
    try:
        dt = datetime(int(date[3] or date[4]), int(date[2] or date[5]), int(date[1] or date[6]),
                      int(date[7] or 0), int(date[8] or 0), int(date[9] or 0))
        if offset := date[10]:
            dt = datetime.fromisoformat(dt.isoformat() + offset).astimezone(UTC)
        elif date[7] is not None:
            zone = ZoneInfo(timezone or "UTC")
            local = dt.replace(tzinfo=zone)
            if local.utcoffset() != local.replace(fold=1).utcoffset():
                return None  # ambiguous or nonexistent local time
            dt = local.astimezone(UTC)
        return dt.strftime("%Y-%m-%d %H:%M:%S+00:00")
    except (ValueError, OverflowError, ZoneInfoNotFoundError):
        return None


def payment_term_candidates(query: str) -> list[str]:
    """Return ordered Vietnamese + English lookup queries for a payment term phrase."""
    folded = fold_vi(query)
    if not folded:
        return []
    if folded in _PAYMENT_TERM_MAP:
        return list(_PAYMENT_TERM_MAP[folded])
    m_days = re.fullmatch(r"(?:trong\s+)?(\d+)\s*(?:ngay|days?)", folded)
    if m_days:
        n = m_days[1]
        return [f"{n} ngày", f"{n} Days", query.strip()]
    return [query.strip()]


def parse_price_value(raw: str) -> Optional[float]:
    """Parse Vietnamese price expressions like 500000, 500.000, 500,000, 500k, 1.5tr."""
    s = (raw or "").strip().lower().replace("vnd", "").replace("vnđ", "").replace("đ", "").strip()
    if not s:
        return None
    mult = 1.0
    if s.endswith(("tr", "triệu", "trieu")):
        s = re.sub(r"(?:triệu|trieu|tr)$", "", s).strip()
        mult = 1_000_000.0
    elif s.endswith("k"):
        s = s[:-1].strip()
        mult = 1_000.0
    # Handle Vietnamese thousands separators like 500.000 or 1.200.000
    if re.fullmatch(r"\d{1,3}(?:\.\d{3})+", s):
        s = s.replace(".", "")
    elif re.fullmatch(r"\d{1,3}(?:,\d{3})+", s):
        s = s.replace(",", "")
    else:
        s = s.replace(",", ".")
    try:
        val = float(s) * mult
        return val if val >= 0 else None
    except ValueError:
        return None


def interpret_purchase_flow(
    text: str,
    history: Optional[list[dict[str, Any]]] = None,
    last_read: Optional[dict[str, Any]] = None,
    *, session_context=None, owner_key=None,
) -> Optional[dict[str, Any]]:
    """Parse lifecycle actions on an existing Odoo RFQ / PO (confirm, approve, reject, cancel, draft, copy, delete, send)."""
    clean = (text or "").strip()
    if not clean:
        return None
    from app.services.reference_resolver import resolve_reference
    lower = fold_vi(clean)
    # Never hijack read/report/question turns
    if "?" in clean or re.match(r"^(?:xem|tra cuu|kiem tra|liet ke|bao cao|cho toi xem|tinh trang|trang thai)\b", lower):
        return None
    if re.search(r"\b(?:khong|dung|chua|chi xem|thong tin|gui (?:cho )?(?:toi|minh|em)|cho (?:toi|minh|em)|roi gui)\b", lower):
        return None
    names = _PO_NAME_RE.findall(clean)
    if not names and not re.search(r"\bdon (?:mua|do|nay)|rfq|yeu cau bao gia mua", lower) and not (
            (session_context or {}).get("reply_to_message_id") and (last_read or {}).get("purchase_results")):
        return None
    if re.search(r"huy\s+(?:tao|lap|nhap)", lower):
        return None

    action: Optional[str] = None
    if re.search(r"tu choi|reject", lower):
        action = "reject"
    elif re.search(r"(?:dua|chuyen|khoi phuc|mo lai).*(?:ve\s+)?nhap|set\s+to\s+draft", lower):
        action = "draft"
    elif re.search(r"sao chep|nhan ban|copy|duplicate", lower):
        action = "copy"
    elif re.search(r"\bxoa\b|\bdelete\b", lower):
        action = "delete"
    elif re.search(r"\bhuy\b|\bcancel\b", lower):
        action = "cancel"
    elif re.search(r"\b(?:gui|send)\b", lower) and re.search(r"rfq|nha cung cap|ncc|@", lower):
        action = "send"
    elif re.search(r"\b(?:phe duyet|duyet|approve)\b", lower):
        action = "approve"
    elif re.search(r"\b(?:xac nhan|chot|confirm)\b", lower):
        action = "confirm"

    if not action:
        return None

    reference = resolve_reference(lower, names, last_read or {}, session_context, owner_key)
    result: dict[str, Any] = {"action": action, "purchase_name": "", **reference}
    if action == "send":
        emails = re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", clean)
        if emails:
            result["recipient_emails"] = emails
        m_subj = re.search(r"tiêu đề\s*[:\-]?\s*([^;\n]+)", clean, re.I)
        if m_subj:
            result["subject"] = m_subj[1].strip()
        m_body = re.search(r"nội dung\s*[:\-]?\s*(.+)$", clean, re.I)
        if m_body:
            result["body"] = m_body[1].strip()
    return result


def _extract_optional_fields(text: str, timezone: str) -> tuple[str, dict[str, Any]]:
    """Strip and extract optional purchase fields (date_planned, payment_term, partner_ref, notes) from text."""
    extra: dict[str, Any] = {}
    rest = text

    # Notes
    m_note = re.search(r"(?:[,;.\n]\s*|\s+)ghi chú\s*[:\-]?\s*(.+)$", rest, re.I)
    if m_note:
        extra["notes"] = m_note[1].strip().rstrip(".")
        rest = rest[:m_note.start()].strip()

    # Partner ref
    m_ref = re.search(r"(?:[,;.\n]\s*|\s+)(?:mã tham chiếu(?:\s+ncc|\s+nhà cung cấp)?|tham chiếu(?:\s+ncc)?|số tham chiếu)\s*[:\-]?\s*([^,;\n.]+)", rest, re.I)
    if m_ref:
        extra["partner_ref"] = m_ref[1].strip()
        rest = (rest[:m_ref.start()] + " " + rest[m_ref.end():]).strip()

    # Payment terms (compound comma terms first)
    compound_terms = (
        r"30%\s*trả\s*ngay,\s*còn\s*lại\s*trả\s*trong\s*60\s*ngày",
        r"trong\s*30\s*ngày,\s*giảm\s*2%\s*trong\s*7\s*ngày",
        r"90\s*ngày,\s*vào\s*ngày\s*10",
        r"10\s*ngày\s*sau\s*ngày\s*cuối\s*tháng\s*kế\s*tiếp",
        r"cuối\s*tháng\s*kế\s*tiếp",
        r"thanh\s*toán\s*ngay(?:\s*lập\s*tức)?",
    )
    for pat in compound_terms:
        m_pt = re.search(rf"(?:[,;.\n]\s*|\s+)(?:điều khoản thanh toán\s*[:\-]?\s*)?({pat})", rest, re.I)
        if m_pt:
            extra["payment_term_query"] = m_pt[1].strip()
            rest = (rest[:m_pt.start()] + " " + rest[m_pt.end():]).strip()
            break
    if "payment_term_query" not in extra:
        m_pt = re.search(r"(?:[,;.\n]\s*|\s+)điều khoản thanh toán\s*[:\-]?\s*([^,;\n.]+)", rest, re.I)
        if m_pt:
            extra["payment_term_query"] = m_pt[1].strip()
            rest = (rest[:m_pt.start()] + " " + rest[m_pt.end():]).strip()

    # Planned delivery date
    m_date = re.search(
        r"(?:[,;.\n]\s*|\s+)(?:ngày nhận(?:\s+dự kiến)?|ngày giao(?:\s+dự kiến)?|giao ngày|nhận ngày)\s*[:\-]?\s*((?:\d{1,2}[/-]\d{1,2}[/-]\d{4}|\d{4}-\d{1,2}-\d{1,2})(?:[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)",
        rest, re.I,
    )
    if m_date:
        parsed_dt = parse_purchase_date(m_date[1], timezone)
        if parsed_dt:
            extra["date_planned"] = parsed_dt
        rest = (rest[:m_date.start()] + " " + rest[m_date.end():]).strip()

    return rest.strip(" ,;."), extra


def _parse_product_segments(raw_items: str, default_date_planned: Optional[str] = None) -> list[dict[str, Any]]:
    """Parse one or more Vietnamese product line segments into [{product_query, quantity, price_unit?, date_planned?}]."""
    lines: list[dict[str, Any]] = []
    # Split on comma, semicolon, newline, or " và "
    segments = [seg.strip() for seg in re.split(r"[,;\n]+|\s+và\s+", raw_items) if seg.strip()]
    pending_prod: Optional[str] = None
    for seg in segments:
        # Skip bare dates or punctuation
        if re.fullmatch(r"\d{1,2}[/-]\d{1,2}[/-]\d{4}", seg) or not re.search(r"[a-zA-ZÀ-ỹ0-9]", seg):
            continue

        # Standalone quantity segment paired with the preceding product segment (e.g. "Máy ET800\nsố lượng 5")
        m_qty_only = re.fullmatch(
            r"(?:số lượng|sl)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)"
            r"(?:\s*(?:cái|chiếc|bộ|hộp|thùng|kg|g|lít|mét|m|cây|cuộn|túi|gói|chai|lon|bịch|tấm|đơn vị))?"
            r"(?:\s+(?:đơn\s*giá|giá)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?))?",
            seg, re.I,
        )
        if m_qty_only and pending_prod:
            prod = re.sub(r"^(?:sản phẩm|sp)\s*[:\-]?\s*", "", pending_prod, flags=re.I)
            prod = re.sub(r"\s+mã\s+\S+$", "", prod, flags=re.I).strip(" -–—:;,.")
            qty = float(m_qty_only["qty"].replace(",", "."))
            pending_prod = None
            if prod and qty > 0:
                item: dict[str, Any] = {
                    "product_query": "" if prod.casefold() in _ARBITRARY_QUERIES else prod,
                    "quantity": qty,
                }
                if m_qty_only["price"]:
                    p_val = parse_price_value(m_qty_only["price"])
                    if p_val is not None:
                        item["price_unit"] = p_val
                if default_date_planned:
                    item["date_planned"] = default_date_planned
                lines.append(item)
            continue

        # Standalone price segment paired with the preceding product line (e.g. "đơn giá 10tr")
        m_price_only = re.fullmatch(
            r"(?:đơn\s*giá|giá)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?)",
            seg, re.I,
        )
        if m_price_only and lines:
            p_val = parse_price_value(m_price_only["price"])
            if p_val is not None:
                lines[-1]["price_unit"] = p_val
            continue

        price_unit: Optional[float] = None
        m_price = re.search(r"(?:\s+|^)(?:đơn\s*giá|giá)\s*[:\-]?\s*(\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?)\b", seg, re.I)
        if m_price:
            price_unit = parse_price_value(m_price[1])
            seg = (seg[:m_price.start()] + " " + seg[m_price.end():]).strip()

        qty: Optional[float] = None
        prod: Optional[str] = None

        # Pattern 1: "sản phẩm X - số lượng N" or "X số lượng N" or "X SL N"
        m1 = re.fullmatch(
            r"(?:sản phẩm\s+)?(?P<prod>.+?)\s*(?:[-–—:,]\s*|\s+)(?:số lượng|sl|x)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)",
            seg, re.I,
        )
        # Pattern 2: "N [cái/chiếc/bộ/hộp/thùng/kg/mét] X"
        m2 = re.fullmatch(
            r"(?P<qty>\d+(?:[.,]\d+)?)\s*(?:(?:cái|chiếc|bộ|hộp|thùng|kg|g|lít|mét|m|cây|cuộn|túi|gói|chai|lon|bịch|tấm|đơn vị|sp|sản phẩm)\s+)?(?P<prod>[a-zA-ZÀ-ỹ].+)",
            seg, re.I,
        )
        if m1:
            prod = m1["prod"].strip(" -–—:;,.")
            qty = float(m1["qty"].replace(",", "."))
        elif m2:
            prod = m2["prod"].strip(" -–—:;,.")
            qty = float(m2["qty"].replace(",", "."))

        if prod and qty and qty > 0:
            pending_prod = None
            prod = re.sub(r"\s+mã\s+\S+$", "", prod, flags=re.I).strip(" ,;.")
            if prod:
                item = {
                    "product_query": "" if prod.casefold() in _ARBITRARY_QUERIES else prod,
                    "quantity": qty,
                }
                if price_unit is not None:
                    item["price_unit"] = price_unit
                if default_date_planned:
                    item["date_planned"] = default_date_planned
                lines.append(item)
        else:
            pending_prod = seg
    return lines


def interpret_purchase_create(text: str, timezone: str = "UTC") -> Optional[dict[str, Any]]:
    """Parse Vietnamese natural-language RFQ / purchase order creation requests."""
    clean = (text or "").strip()
    if not clean or re.search(r"\b(?:roi gui|sau do gui|va gui|dung gui|khong gui)\b", fold_vi(clean)):
        return None
    lower = clean.casefold()
    if "?" in clean or re.match(r"^(?:xem|tra cứu|kiểm tra|liệt kê|báo cáo)\b", lower):
        return None

    # Exact legacy template first (preserves 100% compatibility with existing tests)
    legacy = re.fullmatch(
        r"(?:(?:hãy|giúp tôi|tôi muốn)\s+)?(?:tạo|lập)\s+(?:(?:một|1)\s+)?"
        r"(?:rfq(?: mua hàng)?|đơn mua(?: hàng)?)\s+(?:cho\s+)?nhà cung cấp\s+(?P<supplier>[^,.\n]+)"
        r"[,;]\s*sản phẩm\s+(?P<product>[^,.\n]+)[,;]\s*số lượng\s+(?P<quantity>\d+(?:[.,]\d+)?)"
        r"(?:\.\s*Dùng giá và thuế Odoo)?[.!]?",
        clean, re.I,
    )
    if legacy:
        supplier = legacy["supplier"].strip()
        product = re.sub(r"\s+mã\s+\S+$", "", legacy["product"].strip(), flags=re.I)
        return {
            "action": "start",
            "supplier_query": "" if supplier.casefold() in _ARBITRARY_QUERIES else supplier,
            "choose_first": supplier.casefold() in _ARBITRARY_QUERIES or product.casefold() in _ARBITRARY_QUERIES,
            "lines": [{
                "product_query": "" if product.casefold() in _ARBITRARY_QUERIES else product,
                "quantity": float(legacy["quantity"].replace(",", ".")),
            }],
        }

    # Must clearly indicate creating a new RFQ / purchase order
    prefix = re.match(
        r"^(?:(?:hãy|giúp tôi|tôi muốn|cần|muốn)\s+)?(?:(?:tạo|lập|đặt|lên)\s+(?:(?:một|1|mới)\s+)?(?:rfq(?:\s+mua hàng)?|yêu cầu báo giá mua(?:\s+hàng)?|đơn mua(?:\s+hàng)?|đơn đặt hàng(?:\s+mua)?)|mua\s+(?=\d))(?P<rest>.*)$",
        clean, re.I | re.S,
    )
    if not prefix:
        return None

    body = prefix["rest"].strip()
    body = re.sub(
        r"^(?:(?:cho|giúp|giùm)\s+(?:tôi|mình|em|anh|chị)\s*)+",
        "",
        body,
        flags=re.I,
    ).strip()
    body = re.sub(
        r"(?:\s+(?:mới|cho tôi|giúp tôi|giùm tôi|cho mình|giúp mình|nhé|nha|đi|đê|với|ạ))+[.!?]*$",
        "",
        body,
        flags=re.I,
    ).strip(" .!?")
    if not body or body.casefold() in {"mới", "hàng", "hàng mới", "giúp tôi", "cho tôi", "nhé", "đi", "đê"}:
        return {"action": "start"}

    body, extra = _extract_optional_fields(body, timezone)
    body = re.sub(r"\.\s*Dùng giá và thuế Odoo[.!]?$", "", body, flags=re.I).strip()

    supplier: Optional[str] = None
    items_text = ""

    # Form A: "... (cho/từ/của) (nhà cung cấp|NCC) <supplier> [,;:\n] <items>"
    m_sup_first = re.match(
        r"^(?:(?:cho|từ|của|với)\s+)?(?:nhà cung cấp|ncc)\s*[:\-]?\s*(?P<sup_and_rest>.+)$",
        body, re.I | re.S,
    )
    # Form B: "<items> (từ|của|cho) (nhà cung cấp|NCC) <supplier>"
    m_sup_last = re.search(
        r"(?:[,;\n]\s*|\s+)(?:từ|của|cho)\s+(?:nhà cung cấp|ncc)\s*[:\-]?\s*(?P<supplier>[^,;\n.]+)$",
        body, re.I,
    )

    if m_sup_first:
        sup_rest = m_sup_first["sup_and_rest"].strip()
        # Split supplier from product clauses by ", ; : \n" or " sản phẩm " or " mua "
        m_split = re.search(r"[,;:\n]|\s+(?:sản phẩm|gồm|mua|với)\s+", sup_rest, re.I)
        if m_split:
            supplier = sup_rest[:m_split.start()].strip(" ,;:.")
            items_text = sup_rest[m_split.end():].strip(" ,;:.")
            if m_split.group(0).strip().lower() == "sản phẩm":
                items_text = "sản phẩm " + items_text
        else:
            supplier = sup_rest.strip(" ,;:.")
    elif m_sup_last:
        supplier = m_sup_last["supplier"].strip(" ,;:.")
        items_text = body[:m_sup_last.start()].strip(" ,;:.")
    elif "\n" in body:
        # Multi-line one-shot: e.g. "Tạo đơn mua hàng\nPagani\nMáy ET800\nsố lượng 5"
        multi = interpret_purchase_draft_reply(
            body,
            {"draft_type": "business", "business_action": "business.purchases.create", "business_data": {}}, timezone,
        )
        if multi:
            supplier = multi.get("supplier_query")
            lines_from_multi = multi.get("lines") or []
            if lines_from_multi:
                payload_multi: dict[str, Any] = {"action": "start", "lines": lines_from_multi}
                if supplier is not None:
                    payload_multi["supplier_query"] = "" if supplier.casefold() in _ARBITRARY_QUERIES else supplier
                payload_multi.update(extra)
                return payload_multi
        items_text = body
    else:
        # Only product lines provided (no supplier yet)
        items_text = body

    # Handle "sản phẩm X, số lượng N" as a single line before comma-splitting
    lines: list[dict[str, Any]] = []
    if items_text:
        m_single = re.fullmatch(
            r"(?:sản phẩm\s+)?(?P<prod>[^,;\n]+?)[,;]\s*(?:số lượng|sl)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)(?:[,;\s]+(?:đơn\s*giá|giá)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?))?",
            items_text, re.I,
        )
        if m_single:
            prod = re.sub(r"\s+mã\s+\S+$", "", m_single["prod"].strip(), flags=re.I)
            item: dict[str, Any] = {
                "product_query": "" if prod.casefold() in _ARBITRARY_QUERIES else prod,
                "quantity": float(m_single["qty"].replace(",", ".")),
            }
            if m_single["price"]:
                p = parse_price_value(m_single["price"])
                if p is not None:
                    item["price_unit"] = p
            if extra.get("date_planned"):
                item["date_planned"] = extra["date_planned"]
            lines = [item]
        else:
            lines = _parse_product_segments(items_text, default_date_planned=extra.get("date_planned"))

    if not supplier and not lines and not extra:
        return None

    choose_first = bool(
        (supplier and supplier.casefold() in _ARBITRARY_QUERIES)
        or any(not line.get("product_query") for line in lines)
    )
    payload: dict[str, Any] = {"action": "start"}
    if supplier is not None:
        payload["supplier_query"] = "" if supplier.casefold() in _ARBITRARY_QUERIES else supplier
    if choose_first:
        payload["choose_first"] = True
    if lines:
        payload["lines"] = lines
    payload.update(extra)
    return payload


def interpret_purchase_draft_reply(text: str, active_draft: dict[str, Any], timezone: str = "UTC") -> Optional[dict[str, Any]]:
    """Interpret a follow-up reply while a business.purchases.create draft is active."""
    if not active_draft or active_draft.get("business_action") != "business.purchases.create":
        return None
    clean = (text or "").strip()
    if not clean or clean.startswith("/"):
        return None
    if is_cancel_draft_phrase(clean):
        return {"action": "cancel"}
    if parse_vi_ordinal_target(clean) is not None:
        return None

    saved = active_draft.get("business_data") or {}
    has_supplier = bool((saved.get("values") or {}).get("partner_id"))
    has_lines = bool(saved.get("lines"))

    body, extra = _extract_optional_fields(clean, timezone)
    payload: dict[str, Any] = {"action": "update", **extra}

    # Multi-line reply: e.g. line 1 = supplier name ("GOLD GULF INT'L TRADE CO., LTD - NA"),
    # line 2+ = product lines ("Buồng oxy cao áp... - số lượng 2")
    if "\n" in body:
        raw_lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
        parsed_lines: list[dict[str, Any]] = []
        non_product_lines: list[str] = []
        for ln in raw_lines:
            m_sup_ln = re.match(r"^(?:nhà cung cấp|ncc)\s*[:\-]?\s*(.+)$", ln, re.I)
            if m_sup_ln:
                payload["supplier_query"] = m_sup_ln[1].strip(" ,;.")
                continue
            m_qty_only = re.fullmatch(
                r"(?:số lượng|sl)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)"
                r"(?:\s*(?:cái|chiếc|bộ|hộp|thùng|kg|g|lít|mét|m|cây|cuộn|túi|gói|chai|lon|bịch|tấm|đơn vị))?"
                r"(?:[,;\s]+(?:đơn\s*giá|giá)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?))?",
                ln, re.I,
            )
            if m_qty_only and non_product_lines:
                prev_prod = re.sub(r"^(?:sản phẩm|sp)\s*[:\-]?\s*", "", non_product_lines.pop(), flags=re.I).strip(" -–—:;,.")
                qty_val = float(m_qty_only["qty"].replace(",", "."))
                if prev_prod and qty_val > 0:
                    item = {
                        "product_query": "" if prev_prod.casefold() in _ARBITRARY_QUERIES else prev_prod,
                        "quantity": qty_val,
                    }
                    if m_qty_only["price"]:
                        p_val = parse_price_value(m_qty_only["price"])
                        if p_val is not None:
                            item["price_unit"] = p_val
                    if extra.get("date_planned"):
                        item["date_planned"] = extra["date_planned"]
                    parsed_lines.append(item)
                    continue
            m_price_only = re.fullmatch(
                r"(?:đơn\s*giá|giá)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?)",
                ln, re.I,
            )
            if m_price_only and parsed_lines:
                p_val = parse_price_value(m_price_only["price"])
                if p_val is not None:
                    parsed_lines[-1]["price_unit"] = p_val
                    continue
            m_single_ln = re.fullmatch(
                r"(?:sản phẩm\s+)?(?P<prod>.+?)\s*(?:[-–—:,;]\s*|\s+)(?:số lượng|sl)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)",
                ln, re.I,
            )
            if m_single_ln:
                item = {
                    "product_query": m_single_ln["prod"].strip(" -–—:;,."),
                    "quantity": float(m_single_ln["qty"].replace(",", ".")),
                }
                if extra.get("date_planned"):
                    item["date_planned"] = extra["date_planned"]
                parsed_lines.append(item)
                continue
            segs = _parse_product_segments(ln, default_date_planned=extra.get("date_planned"))
            if segs:
                parsed_lines.extend(segs)
            else:
                non_product_lines.append(ln)
        if not has_supplier and "supplier_query" not in payload and non_product_lines:
            payload["supplier_query"] = non_product_lines[0]
        if parsed_lines:
            payload["lines"] = parsed_lines
        if "supplier_query" in payload or "lines" in payload or extra:
            return payload

    # Explicit supplier update ("nhà cung cấp X" / "NCC X")
    m_sup = re.match(r"^(?:nhà cung cấp|ncc)\s*[:\-]?\s*(.+)$", body, re.I)
    if m_sup:
        payload["supplier_query"] = m_sup[1].strip(" ,;.")
        return payload

    # Try parsing product lines
    if body:
        m_single = re.fullmatch(
            r"(?:sản phẩm\s+)?(?P<prod>[^,;\n]+?)\s*(?:[-–—:,;]\s*|\s+)(?:số lượng|sl)\s*[:\-]?\s*(?P<qty>\d+(?:[.,]\d+)?)",
            body, re.I,
        )
        if m_single:
            line: dict[str, Any] = {
                "product_query": m_single["prod"].strip(),
                "quantity": float(m_single["qty"].replace(",", ".")),
            }
            if extra.get("date_planned"):
                line["date_planned"] = extra["date_planned"]
            payload["lines"] = [line]
            return payload
        lines = _parse_product_segments(body, default_date_planned=extra.get("date_planned"))
        if lines:
            if not has_supplier and "supplier_query" not in payload and re.search(r"[,;]", body):
                first_seg = re.split(r"[,;]", body, maxsplit=1)[0].strip(" ,;.")
                if (
                    first_seg
                    and not _parse_product_segments(first_seg)
                    and not re.match(r"^(?:sản phẩm|sp|số lượng|sl|đơn giá|giá)\b", first_seg, re.I)
                    and all(first_seg.casefold() not in (ln.get("product_query") or "").casefold() for ln in lines)
                ):
                    payload["supplier_query"] = first_seg
            payload["lines"] = lines
            return payload

    # Never hijack off-topic/RAG/workspace questions, bare refusals, resume phrases, or ordinal selections into supplier/product lookup
    if (
        _OFF_TOPIC_OR_QUERY_RE.search(clean)
        or re.match(r"^(?:không|khong|đừng|dung|chưa|chua)\b", body.casefold())
        or parse_vi_ordinal_selection(clean) is not None
        or is_resume_purchase_draft_phrase(clean)
    ):
        return None

    # If supplier is still missing and user replied with a plain name
    if not has_supplier and body:
        payload["supplier_query"] = body
        return payload

    # If supplier is already chosen and no lines/pending product yet, treat a plain product name reply
    # as pending_product_query so the next turn ('2 cái') pairs deterministically without guessing.
    if (
        has_supplier
        and not has_lines
        and not active_draft.get("pending_product_query")
        and not active_draft.get("pending_lines")
        and body
        and not re.fullmatch(r"\d+(?:[.,]\d+)?", body)
        and fold_vi(body).rstrip(".!?") not in {
            "xac nhan", "dong y", "ok", "co", "xem truoc", "bo qua", "tiep tuc", "skip",
        }
    ):
        payload["pending_product_query"] = body
        return payload

    if extra and (has_supplier or has_lines):
        return payload
    return None
