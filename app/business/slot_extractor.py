"""Universal LLM Structured Slot Extractor & Partial-Slot Memory for Odoo Business Workflows.

Acts as Tier-2 fallback behind deterministic regex fast-paths (`purchase_local.py`, `stock_local.py`):
- Extracts structured fields from any free-form Vietnamese phrasing (no accents, conversational,
  revisions, multi-item, relative dates) using a flat Pydantic JSON schema.
- Pairs partial-slot replies (e.g., Turn 1: product name -> Turn 2: "5 cái") in 0ms without LLM.
- Detects off-topic switches ("off_topic") so active drafts never hijack RAG/Workspace questions.
- Deterministic code retains 100% control over Odoo ID lookups, validation, previews, and approvals.
"""
from __future__ import annotations

from datetime import datetime
import json
import logging
import re
from typing import Any, Literal, Optional
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.business.purchase_local import fold_vi, parse_price_value, parse_purchase_date
from app.services.llm_client import generate_json

logger = logging.getLogger(__name__)
DEFAULT_TZ = "Asia/Ho_Chi_Minh"


class ExtractedLine(BaseModel):
    product_query: str = Field(min_length=1, max_length=200)
    quantity: Optional[float] = None
    price_unit: Optional[float] = None


class PurchaseSlotExtraction(BaseModel):
    intent: Literal["update", "cancel", "off_topic"] = "update"
    supplier_query: Optional[str] = None
    lines: list[ExtractedLine] = Field(default_factory=list, max_length=20)
    pending_product_query: Optional[str] = None
    quantity_only: Optional[float] = None
    price_only: Optional[float] = None
    date_planned: Optional[str] = None
    date_order: Optional[str] = None
    currency_query: Optional[str] = None
    payment_term_query: Optional[str] = None
    partner_ref: Optional[str] = None
    notes: Optional[str] = None


class StockSlotExtraction(BaseModel):
    intent: Literal["update", "cancel", "off_topic"] = "update"
    operation_type: Optional[Literal["incoming", "outgoing", "internal"]] = None
    partner_query: Optional[str] = None
    lines: list[ExtractedLine] = Field(default_factory=list, max_length=20)
    pending_product_query: Optional[str] = None
    quantity_only: Optional[float] = None
    scheduled_date: Optional[str] = None
    origin: Optional[str] = None
    note: Optional[str] = None


_QTY_ONLY_RE = re.compile(
    r"^(?:(?:số lượng|so luong|sl|lấy|lay|đặt|dat|mua|giao|nhập|nhap|xuất|xuat)\s*[:\-]?\s*)?"
    r"(?P<qty>\d+(?:[.,]\d+)?)"
    r"(?:\s*(?:cái|cai|chiếc|chiec|bộ|bo|hộp|hop|thùng|thung|con|máy|may|kg|g|lít|lit|mét|met|m|cây|cay|cuộn|cuon|túi|tui|gói|goi|chai|lon|bịch|bich|tấm|tam|đơn vị|don vi|sp))?"
    r"(?:[,;\s]+(?:đơn\s*giá|don\s*gia|giá|gia)\s*[:\-]?\s*(?P<price>\d[\d.,]*(?:\s*(?:k|tr|triệu|trieu|vnd|vnđ|đ))?))?"
    r"(?:\s*(?:nhé|nhe|nha|đi|di|ạ|a))?[.!]*$",
    re.I,
)


def _line_reply(text, draft):
    """Bind explicit line numbers to the exact revision displayed in chat."""
    clean = text.strip()
    folded = fold_vi(clean)
    update = {"action": "update", "expected_revision": draft.get("version"), "expected_draft_id": draft.get("draft_id")}
    pending = draft.get("pending_lines", [])
    for index, line in enumerate(pending):
        if clean in line.get("choices", []):
            return {**update, "pending_index": index,
                    "lines": [{"product_query": clean, "quantity": line["quantity"]}]}
    if not draft.get("business_data", {}).get("lines"):
        return None
    edit = re.fullmatch(
        r"(?:sua|doi)(?: (?:so luong|sl))?(?: dong (?:so )?(\d+))? (?:thanh|sang) (\d+(?:[.,]\d+)?)"
        r"(?: (?:cai|chiec|bo|hop|thung|con|may|kg|g|lit|met|m|cay|cuon|tui|goi|chai|lon|bich|tam|don vi|sp))?"
        r"(?: (?:nhe|nha|di|a))?[.!]*",
        folded,
    )
    remove = re.fullmatch(r"xoa dong (?:so )?(\d+)", folded)
    if edit or remove:
        if edit:
            update.update(line_operation="edit", revise_quantity=float(edit[2].replace(",", ".")))
        else:
            update["line_operation"] = "remove"
        number = (edit or remove)[1]
        if number:
            update["line_number"] = int(number)
        return update
    add = re.fullmatch(r"(thêm|them|thay (?:thế |the )?(?:toàn bộ|toan bo|tất cả|tat ca) (?:bằng|bang))\s+(.+)", clean, re.I)
    if add:
        parts = re.split(r"\s+(?:và|va)\s+|;\s*", add[2], flags=re.I)
        lines = []
        for part in parts:
            item = re.fullmatch(r"(\d+(?:[.,]\d+)?)\s+(?:cái\s+)?(.+)", part, re.I)
            if not item:
                return None
            lines.append({"quantity": float(item[1].replace(",", ".")), "product_query": item[2]})
        return {**update, "line_operation": "append" if folded.startswith("them ") else "replace_all", "lines": lines}
    return None


def try_pair_pending_product(text: str, active_draft: Optional[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Zero-LLM fast-path: pair a standalone quantity reply ('5', '5 cái') with saved pending_product_query."""
    if not active_draft:
        return None
    if reply := _line_reply(text or "", active_draft):
        return reply
    pending_prod = str(active_draft.get("pending_product_query") or "").strip()
    if not pending_prod:
        return None
    clean = (text or "").strip()
    if not clean or clean.startswith("/"):
        return None
    m = _QTY_ONLY_RE.match(clean)
    if not m:
        return None
    qty = float(m["qty"].replace(",", "."))
    if qty <= 0:
        return None
    line: dict[str, Any] = {"product_query": pending_prod, "quantity": qty}
    if m["price"]:
        price = parse_price_value(m["price"])
        if price is not None:
            line["price_unit"] = price
    return {"action": "update", "lines": [line], "clear_pending_product": True}


def _strip_json_fences(raw: str) -> str:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _draft_summary(domain: str, active_draft: Optional[dict[str, Any]]) -> str:
    if not active_draft:
        return "Chưa có nháp (đây là câu khởi tạo mới)."
    data = active_draft.get("business_data") or {}
    vals = data.get("values") or {}
    lines = data.get("lines") or []
    parts: list[str] = []
    if domain == "purchases":
        parts.append(f"Đã có nhà cung cấp: {'CÓ' if vals.get('partner_id') else 'CHƯA'}")
    else:
        parts.append(f"Đã có đối tác: {'CÓ' if vals.get('partner_id') else 'CHƯA'}")
    parts.append(f"Đã có dòng sản phẩm: {len(lines)} dòng")
    if active_draft.get("pending_product_query"):
        parts.append(f"Sản phẩm đang chờ hỏi số lượng: {active_draft['pending_product_query']}")
    return "; ".join(parts)


def _build_prompt(domain: str, text: str, active_draft: Optional[dict[str, Any]]) -> str:
    today = datetime.now(ZoneInfo(DEFAULT_TZ)).strftime("%Y-%m-%d")
    state = _draft_summary(domain, active_draft)
    if domain == "purchases":
        return (
            "Bạn là bộ trích xuất trường dữ liệu (slot extractor) cho luồng TẠO ĐƠN MUA HÀNG (Purchase RFQ) trên Odoo.\n"
            f"Ngày hôm nay (Asia/Ho_Chi_Minh): {today}.\n"
            f"Trạng thái nháp hiện tại: {state}\n"
            f"Tin nhắn người dùng: {json.dumps(text, ensure_ascii=False)}\n\n"
            "Quy tắc:\n"
            "- Nếu người dùng muốn hủy nháp đang soạn -> intent='cancel'.\n"
            "- Nếu người dùng chuyển sang hỏi việc khác KHÔNG liên quan đơn mua (hỏi quy chế/tài liệu RAG, Gmail, Drive, Calendar, chào hỏi chung) -> intent='off_topic'.\n"
            "- Nếu người dùng cung cấp/sửa thông tin đơn mua -> intent='update' và điền đúng các trường trích được (để null nếu không nhắc tới):\n"
            "  * supplier_query: tên nhà cung cấp (chỉ điền nếu tin nhắn nhắc tới nhà cung cấp).\n"
            "  * lines: danh sách [{product_query, quantity, price_unit}] cho từng sản phẩm CÓ SỐ LƯỢNG > 0. Chuẩn hóa giá (vd 500k -> 500000, 50tr -> 50000000).\n"
            "  * pending_product_query: tên/mã sản phẩm nếu người dùng chỉ nhắc tên sản phẩm mà CHƯA nói số lượng.\n"
            "  * quantity_only: chỉ điền khi người dùng chỉ nói số lượng mới (vd 'đổi sang 10 cái', '5 bộ') mà không nhắc lại tên sản phẩm.\n"
            "  * price_only: chỉ điền khi người dùng chỉ nói đơn giá mới mà không nhắc tên sản phẩm.\n"
            "  * date_planned: ngày nhận hàng dự kiến dạng YYYY-MM-DD (quy đổi ngày tương đối theo ngày hôm nay).\n"
            "  * payment_term_query, partner_ref, notes: chỉ điền nếu có trong tin nhắn.\n"
            "KHÔNG bịa dữ liệu không có trong tin nhắn. Chỉ trả về JSON hợp lệ theo schema."
        )
    return (
        "Bạn là bộ trích xuất trường dữ liệu (slot extractor) cho luồng TẠO PHIẾU KHO (Stock Picking) trên Odoo.\n"
        f"Ngày hôm nay (Asia/Ho_Chi_Minh): {today}.\n"
        f"Trạng thái nháp hiện tại: {state}\n"
        f"Tin nhắn người dùng: {json.dumps(text, ensure_ascii=False)}\n\n"
        "Quy tắc:\n"
        "- Nếu người dùng muốn hủy nháp đang soạn -> intent='cancel'.\n"
        "- Nếu người dùng chuyển sang hỏi việc khác KHÔNG liên quan phiếu kho (RAG, Gmail, Drive, Calendar, chào hỏi) -> intent='off_topic'.\n"
        "- Nếu người dùng cung cấp/sửa thông tin phiếu kho -> intent='update':\n"
        "  * operation_type: 'incoming' (nhập kho) | 'outgoing' (xuất/giao hàng) | 'internal' (chuyển kho nội bộ) nếu nêu rõ.\n"
        "  * partner_query: tên khách hàng/nhà cung cấp/đối tác nếu có.\n"
        "  * lines: danh sách [{product_query, quantity}] cho từng sản phẩm CÓ SỐ LƯỢNG > 0.\n"
        "  * pending_product_query: tên/mã sản phẩm nếu người dùng chưa nói số lượng.\n"
        "  * quantity_only: số lượng nếu người dùng chỉ nói số lượng mà không nhắc lại tên sản phẩm.\n"
        "  * scheduled_date: YYYY-MM-DD nếu có; origin, note nếu có.\n"
        "KHÔNG bịa dữ liệu không có trong tin nhắn. Chỉ trả về JSON hợp lệ theo schema."
    )


def _normalize_date(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    return parse_purchase_date(s)


def _convert_purchase_extraction(
    extracted: PurchaseSlotExtraction,
    active_draft: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    if extracted.intent == "cancel":
        return {"action": "cancel"}
    if extracted.intent == "off_topic":
        return {"action": "off_topic"}

    mode = "update" if active_draft else "start"
    payload: dict[str, Any] = {"action": mode}
    if extracted.supplier_query and extracted.supplier_query.strip():
        payload["supplier_query"] = extracted.supplier_query.strip()

    complete_lines: list[dict[str, Any]] = []
    pending_prod = (extracted.pending_product_query or "").strip() or None
    for ln in extracted.lines:
        prod = (ln.product_query or "").strip()
        if not prod:
            continue
        if ln.quantity is not None and ln.quantity > 0:
            item: dict[str, Any] = {"product_query": prod, "quantity": float(ln.quantity)}
            if ln.price_unit is not None and ln.price_unit >= 0:
                item["price_unit"] = float(ln.price_unit)
            complete_lines.append(item)
        elif not pending_prod:
            pending_prod = prod

    # Pair quantity_only with existing pending_product_query if present
    saved_pending = str((active_draft or {}).get("pending_product_query") or "").strip()
    if not complete_lines and extracted.quantity_only and extracted.quantity_only > 0:
        if pending_prod:
            item = {"product_query": pending_prod, "quantity": float(extracted.quantity_only)}
            if extracted.price_only is not None and extracted.price_only >= 0:
                item["price_unit"] = float(extracted.price_only)
            complete_lines.append(item)
            pending_prod = None
        elif saved_pending:
            item = {"product_query": saved_pending, "quantity": float(extracted.quantity_only)}
            if extracted.price_only is not None and extracted.price_only >= 0:
                item["price_unit"] = float(extracted.price_only)
            complete_lines.append(item)
            payload["clear_pending_product"] = True
        elif active_draft and ((active_draft.get("business_data") or {}).get("lines")):
            payload["revise_quantity"] = float(extracted.quantity_only)

    if extracted.price_only is not None and extracted.price_only >= 0 and not complete_lines:
        if active_draft and ((active_draft.get("business_data") or {}).get("lines")):
            payload["revise_price"] = float(extracted.price_only)

    if complete_lines:
        payload["lines"] = complete_lines
    elif pending_prod:
        payload["pending_product_query"] = pending_prod

    norm_date = _normalize_date(extracted.date_planned)
    if norm_date:
        payload["date_planned"] = norm_date
    norm_order_date = _normalize_date(extracted.date_order)
    if norm_order_date:
        payload["date_order"] = norm_order_date
    if extracted.currency_query and extracted.currency_query.strip():
        payload["currency_query"] = extracted.currency_query.strip()
    if extracted.payment_term_query and extracted.payment_term_query.strip():
        payload["payment_term_query"] = extracted.payment_term_query.strip()
    if extracted.partner_ref and extracted.partner_ref.strip():
        payload["partner_ref"] = extracted.partner_ref.strip()
    if extracted.notes and extracted.notes.strip():
        payload["notes"] = extracted.notes.strip()

    if len(payload) <= 1:
        return None
    return payload


def _convert_stock_extraction(
    extracted: StockSlotExtraction,
    active_draft: Optional[dict[str, Any]],
) -> Optional[dict[str, Any]]:
    if extracted.intent == "cancel":
        return {"action": "cancel"}
    if extracted.intent == "off_topic":
        return {"action": "off_topic"}

    mode = "update" if active_draft else "start"
    payload: dict[str, Any] = {"action": mode}
    if extracted.operation_type:
        payload["operation_type"] = extracted.operation_type
    if extracted.partner_query and extracted.partner_query.strip():
        payload["partner_query"] = extracted.partner_query.strip()

    complete_lines: list[dict[str, Any]] = []
    pending_prod = (extracted.pending_product_query or "").strip() or None
    for ln in extracted.lines:
        prod = (ln.product_query or "").strip()
        if not prod:
            continue
        if ln.quantity is not None and ln.quantity > 0:
            complete_lines.append({"product_query": prod, "quantity": float(ln.quantity)})
        elif not pending_prod:
            pending_prod = prod

    saved_pending = str((active_draft or {}).get("pending_product_query") or "").strip()
    if not complete_lines and extracted.quantity_only and extracted.quantity_only > 0:
        if pending_prod:
            complete_lines.append({"product_query": pending_prod, "quantity": float(extracted.quantity_only)})
            pending_prod = None
        elif saved_pending:
            complete_lines.append({"product_query": saved_pending, "quantity": float(extracted.quantity_only)})
            payload["clear_pending_product"] = True
        elif active_draft and ((active_draft.get("business_data") or {}).get("lines")):
            payload["revise_quantity"] = float(extracted.quantity_only)

    if complete_lines:
        payload["lines"] = complete_lines
    elif pending_prod:
        payload["pending_product_query"] = pending_prod

    norm_date = _normalize_date(extracted.scheduled_date)
    if norm_date:
        payload["scheduled_date"] = norm_date
    if extracted.origin and extracted.origin.strip():
        payload["origin"] = extracted.origin.strip()
    if extracted.note and extracted.note.strip():
        payload["note"] = extracted.note.strip()

    if len(payload) <= 1:
        return None
    return payload


async def extract_draft_slots(
    domain: Literal["purchases", "stock"],
    text: str,
    active_draft: Optional[dict[str, Any]] = None,
    *,
    timeout_seconds: float = 12.0,
) -> Optional[dict[str, Any]]:
    """Use LLM structured JSON extraction as fallback when regex fast-path cannot parse free-form Vietnamese."""
    clean = (text or "").strip()
    if not clean or clean.startswith("/"):
        return None

    schema_cls = PurchaseSlotExtraction if domain == "purchases" else StockSlotExtraction
    prompt = _build_prompt(domain, clean, active_draft)
    try:
        raw = await generate_json(
            prompt,
            response_schema=schema_cls.model_json_schema(),
            timeout_seconds=timeout_seconds,
        )
        parsed = schema_cls.model_validate_json(_strip_json_fences(raw))
    except Exception as exc:
        logger.warning("slot_extractor_fallback_failed domain=%s err=%s", domain, type(exc).__name__)
        return None

    if domain == "purchases":
        return _convert_purchase_extraction(parsed, active_draft)
    return _convert_stock_extraction(parsed, active_draft)
