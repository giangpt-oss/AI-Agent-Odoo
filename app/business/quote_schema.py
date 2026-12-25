import math
import re
import unicodedata
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

_VN_QTY_WORDS = {
    'mot': 1, 'hai': 2, 'ba': 3, 'bon': 4, 'nam': 5,
    'sau': 6, 'bay': 7, 'tam': 8, 'chin': 9, 'muoi': 10,
}


def _fold_plain(text: str) -> str:
    folded = unicodedata.normalize(
        'NFD', str(text or '').casefold().replace('đ', 'd').replace('₫', 'd')
    )
    return re.sub(r'\s+', ' ', ''.join(c for c in folded if unicodedata.category(c) != 'Mn')).strip()


def parse_positive_int_quantity(raw) -> int | None:
    """Strict positive integer parser shared across chat, fallback, schema, and saved edits.

    Understands Vietnamese thousands dots ('1.000' -> 1000, '2.500' -> 2500).
    Rejects decimals ('1,5', '1.5'), 0, negatives, booleans, and mixed separators.
    """
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0 or not raw.is_integer():
            return None
        return int(raw)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    word = _VN_QTY_WORDS.get(_fold_plain(text))
    if word is not None:
        return word
    if ',' in text or text.startswith('-') or text.startswith('+'):
        return None
    if '.' in text:
        parts = text.split('.')
        if len(parts) < 2 or not parts[0].isdigit() or parts[0].startswith('0'):
            return None
        if not all(len(part) == 3 and part.isdigit() for part in parts[1:]):
            return None
        val = int(''.join(parts))
        return val if val > 0 else None
    if text.isdigit():
        val = int(text)
        return val if val > 0 else None
    return None


def parse_price_vnd(raw: str) -> float | None:
    """Parse Vietnamese unit price strings ('150.000đ', '8 triệu', '8,5 triệu', '9tr', '200000 đồng', '0 đồng').

    Strictly rejects negative amounts ('-50000'), malformed decimals, and trailing garbage.
    """
    if not isinstance(raw, str):
        return None
    s = _fold_plain(raw).replace('vn d', 'vnd')
    if not s or s.startswith('-') or s.startswith('+') or re.match(r'^-\s*\d', s):
        return None
    m_mul = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*(trieu|tr|ty|nghin|ngan|k)(?:\s*(?:dong|vnd|d))?', s)
    if m_mul:
        num = float(m_mul.group(1).replace(',', '.'))
        factor = {'trieu': 1_000_000, 'tr': 1_000_000, 'ty': 1_000_000_000,
                  'nghin': 1_000, 'ngan': 1_000, 'k': 1_000}[m_mul.group(2)]
        val = num * factor
        return val if math.isfinite(val) and val >= 0 else None
    m_abs = re.fullmatch(r'(\d{1,3}(?:\.\d{3})+|\d+)(?:\s*(?:dong|vnd|d))?', s)
    if m_abs:
        val = float(m_abs.group(1).replace('.', ''))
        return val if math.isfinite(val) and val >= 0 else None
    return None


def explicit_zero_price_in_text(text: str) -> bool:
    """Return True ONLY when the user's own text explicitly specifies a 0 unit price."""
    s = _fold_plain(text)
    if not s:
        return False
    return bool(re.search(
        r'(?:don\s+gia|gia(?:\s+tay)?)(?:\s+(?!\d)[a-z0-9\s-]{0,40})?\s+(?:la\s+|thanh\s+|:\s*)?0(?:\s*(?:dong|vnd|d))?(?!\d|[.,]\d)'
        r'|\b0\s*(?:dong|vnd|d)\b',
        s,
    ))


class InvalidQuantityItem(BaseModel):
    model_config = ConfigDict(extra='forbid')
    raw: str = Field(max_length=64)
    product_query: str | None = Field(default=None, max_length=200)
    line_index: int | None = Field(default=None, ge=1, le=100)


class QuoteLineFacts(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product_query: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=2000)
    line_index: int = Field(default=1, ge=1, le=100)
    line_index_explicit: bool | None = None
    line_operation: Literal['add', 'increment', 'replace', 'update', 'delete'] | None = None
    replace_target_query: str | None = Field(default=None, max_length=200)
    quantity: float | None = Field(default=None, gt=0, strict=True)
    price_unit: float | None = Field(default=None, ge=0, strict=True)
    price_confirmed: bool | None = None
    use_catalog_price: bool | None = None
    customer_lead: float | None = Field(default=None, ge=0, strict=True)
    tax_ids: list[int] | None = None
    uom_id: int | None = Field(default=None, gt=0, strict=True)
    line_custom_fields: dict[str, str | int | float | bool] | None = None

    @field_validator('quantity', mode='after')
    @classmethod
    def require_integer_quantity(cls, value):
        if value is not None:
            parsed = parse_positive_int_quantity(value)
            if parsed is None:
                raise ValueError('Số lượng phải là số nguyên dương.')
            return parsed
        return value


class QuoteTurn(QuoteLineFacts):
    """Semantic interpretation only; IDs, persistence and validation are application-owned."""
    action: Literal[
        'start', 'update', 'preview', 'status', 'show', 'confirm', 'cancel',
        'finish_lines', 'explain', 'retry_pdf', 'lookup', 'help', 'decline',
        'other', 'discard_price_candidate', 'restore_product_candidate',
        'next_page', 'prev_page', 'invalid_selection', 'invalid_quantity',
        'invalid_price', 'ambiguous_price_line', 'ambiguous_qty_line', 'ambiguous_price_value',
        'keep_old_price', 'keep_old_customer', 'unknown_price_product', 'invalid_date', 'keep_unchanged',
        'zero_price_confirm', 'zero_price_retry',
    ] = 'update'
    customer_query: str | None = Field(default=None, max_length=200)
    pricelist_query: str | None = Field(default=None, max_length=200)
    payment_term_query: str | None = Field(default=None, max_length=200)
    selected_id: int | None = Field(default=None, gt=0, strict=True)
    line_updates: list[QuoteLineFacts] | None = Field(default=None, max_length=100)
    invalid_quantities: list[InvalidQuantityItem] | None = Field(default=None, max_length=50)
    zero_price_token: str | None = Field(default=None, max_length=64)
    use_customer_addresses: bool | None = None
    validity_date: str | None = None

    @field_validator('validity_date')
    @classmethod
    def valid_expiry(cls, value):
        if value is not None:
            date.fromisoformat(value)
        return value
    delivery_date: str | None = None
    quotation_name: str | None = Field(default=None, min_length=1, max_length=100)
    custom_fields: dict[str, str | int | float | bool] | None = None
    partner_invoice_id: int | None = Field(default=None, gt=0, strict=True)
    partner_shipping_id: int | None = Field(default=None, gt=0, strict=True)
    pricelist_id: int | None = Field(default=None, gt=0, strict=True)
    payment_term_id: int | None = Field(default=None, gt=0, strict=True)
    fiscal_position_id: int | None = Field(default=None, gt=0, strict=True)
    currency_id: int | None = Field(default=None, gt=0, strict=True)
    note: str | None = Field(default=None, max_length=10000)
    client_order_ref: str | None = Field(default=None, max_length=200)
    origin: str | None = Field(default=None, max_length=200)
