"""Conservative interpretation of explicit quote facts, independent of AI quota.

Only complete, unambiguous utterances match. Persistence, reference authorization,
preview and confirmation remain in their existing application boundaries.
"""
import re
import time
import unicodedata
from datetime import date

from app.business.quote_schema import parse_positive_int_quantity, parse_price_vnd


def _plain(text):
    """Normalize Vietnamese intent words without changing the facts sent to the extractor."""
    text = unicodedata.normalize('NFD', text.casefold().replace('đ', 'd').replace('₫', 'd'))
    return re.sub(r'\s+', ' ', ''.join(c for c in text if unicodedata.category(c) != 'Mn')).strip()


def requests_new_quote(text):
    """Recognize a positive creation request; leave search, help and negation alone."""
    plain = _plain(text)
    if not re.search(r'\bbao gia\b', plain):
        return False
    if re.search(r'\b(?:dung|khong|chua|khoan|thoi|cam)\s+(?:\w+\s+){0,3}(?:tao|lap|len|soan)\b', plain):
        return False
    if re.search(r'\b(?:cach|lam sao|huong dan|the nao|quy trinh)\b|\?', plain):
        return False
    if re.search(r'\b(?:tim|tra cuu|liet ke|xem|kiem tra)\s+(?:\w+\s+){0,3}bao gia\b', plain):
        return False
    return bool(re.search(r'\b(?:tao|lap|len|soan)\b(?:\s+\w+){0,7}\s+bao gia\b', plain)
                or re.search(r'\bbao gia\b(?:\s+\w+){0,4}\s+(?:tao|lap|len|soan)\b', plain))


def requests_fresh_quote(text):
    """Distinguish a new request from assent to create the draft in progress."""
    plain = _plain(text)
    return requests_new_quote(text) and not re.search(
        r'^(?:dung roi|ok|dong y|xac nhan|chot)\b|\b(?:bao gia nay|ban nay)\b', plain)


def asks_delivery_or_approval_status(text):
    return bool(re.search(r'đã gửi.*chưa|đang chờ.*duyệt|đã (?:được )?duyệt.*chưa|'
                          r'(?:cấp trên|quản lý).*xác nhận.*chưa', text.casefold()))


def structured_quote(text, draft):
    """Parse a complete, unambiguous multiline quote without an AI request."""
    data = draft.get('quotation_data') or {}
    if data.get('lines') or data.get('partner_id') or data.get('pricelist_id'):
        return None
    rows = [row.strip() for row in text.splitlines() if row.strip()]
    if len(rows) < 3:
        return None
    customer, pricelist, lines, no_tax = None, None, [], False
    for row in rows:
        price_match = re.fullmatch(r'bảng giá\s*:\s*(.+)', row, re.I)
        product_match = re.fullmatch(r'(.+?)\s+model\s*:\s*([\w-]+)\s*[,;]\s*số lượng\s*:?\s*(\d+(?:[.,]\d+)?)', row, re.I)
        if price_match and not pricelist:
            pricelist = price_match[1].strip()
        elif product_match:
            quantity = parse_positive_int_quantity(product_match[3])
            if quantity is None:
                return {'action': 'invalid_quantity', 'product_query': product_match[2], 'name': product_match[3]}
            lines.append({'line_index': len(lines) + 1, 'product_query': product_match[2], 'quantity': quantity})
        elif re.fullmatch(r'(?:thuế\s*(?:bỏ qua|không tính)|không (?:tính |áp dụng )?thuế)', row, re.I):
            no_tax = True
        elif customer is None and not lines and not pricelist and not re.search(r'[:;]', row):
            customer = re.sub(r'^khách hàng\s*:\s*', '', row, flags=re.I).strip()
        else:
            return None
    if not customer or not pricelist or not lines:
        return None
    if no_tax:
        for line in lines:
            line['tax_ids'] = []
    return {'action': 'update', 'customer_query': customer, 'pricelist_query': pricelist, 'line_updates': lines}


def _normalized_with_map(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    offsets: list[int] = []
    for idx, ch in enumerate(text):
        folded = unicodedata.normalize('NFD', ch.casefold().replace('đ', 'd'))
        for piece in folded:
            if unicodedata.category(piece) != 'Mn':
                chars.append(piece)
                offsets.append(idx)
    return ''.join(chars), offsets


def _parse_natural_price(text: str) -> float | None:
    """Parse a single, unambiguous VND amount with common chat fillers."""
    candidate = text.strip().strip(' .,!')
    candidate = re.sub(
        r'^(?:cho\s+(?:mình|minh|em|anh|chị|chi|tôi|toi)\s+)?', '', candidate, flags=re.I,
    )
    candidate = re.sub(
        r'^(?:đơn\s+giá|don\s+gia|giá(?:\s+bán)?|gia(?:\s+ban)?)\s*'
        r'(?:là|la|thành|thanh|:)?\s*',
        '', candidate, flags=re.I,
    )
    candidate = re.sub(
        r'(?:\s*(?:nhé|nhe|nhá|nha|ạ|a|đi|di|luôn|luon|thôi|thoi|mỗi\s+chiếc|moi\s+chiec|'
        r'/\s*chiếc|/\s*chiec|/\s*cái|/\s*cai|/\s*bộ|/\s*bo))+\s*$',
        '', candidate, flags=re.I,
    ).strip()
    if re.search(r'\b(?:hay|hoặc|hoac)\b', candidate, re.I):
        return None
    if not re.fullmatch(
        r'[+]?\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?'
        r'(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?',
        candidate,
        re.I,
    ):
        return None
    return parse_price_vnd(candidate)


def _find_matching_lines(draft, query):
    """Exact match first, then alphanumeric word-boundary token match so 'X2' never matches 'X200'."""
    hints = (draft or {}).get('quotation_hints') or {}
    lines = (draft or {}).get('quotation_data', {}).get('lines') or []
    q_norm = _plain(query)
    if not q_norm or not lines:
        return []
    exact, token = [], []
    tok_re = re.compile(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])')
    for idx, _ln in enumerate(lines, 1):
        lbl = _plain(hints.get(f'product_label_{idx}') or hints.get(f'product_query_{idx}') or '')
        if not lbl:
            continue
        if lbl == q_norm:
            exact.append(idx)
        elif tok_re.search(lbl):
            token.append(idx)
    return exact if exact else token


def _active_reference_line(draft):
    """Return validated 1-based line index of the product last referenced in this draft, or None."""
    if not isinstance(draft, dict):
        return None
    hints = draft.get('quotation_hints') or {}
    ref = hints.get('last_referenced')
    lines = (draft.get('quotation_data') or {}).get('lines') or []
    if not isinstance(ref, dict) or ref.get('draft_id') != draft.get('draft_id'):
        return None
    idx = ref.get('line_index')
    if isinstance(idx, bool) or not isinstance(idx, int) or not (1 <= idx <= len(lines)):
        return None
    line = lines[idx - 1]
    if ref.get('product_id') is not None and line.get('product_id') != ref.get('product_id'):
        return None
    if ref.get('product_query') and _plain(hints.get(f'product_query_{idx}') or '') != _plain(ref['product_query']):
        return None
    return idx


def _strip_chat_fillers(text):
    s = re.sub(r'^(?:(?:à|ừ|ờ|thế|vậy|dạ|vâng)\s+)+', '', text.strip(), flags=re.I)
    s = re.sub(r'(?:\s+(?:luôn|thôi|nhé|nhe|nhá|nha|ạ|a|đi|di|đấy|ấy|nữa|giúp|với))+$', '', s, flags=re.I)
    return s.strip(' ,;:.!?')


def _parse_date_clause(text: str) -> str | None:
    """Parse DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY, YYYY-MM-DD, or DD/MM/YY."""
    s = _plain(text)
    m_iso = re.fullmatch(r'(?:(?:ngay\s+)?het\s+han(?:\s+bao\s+gia)?(?:\s+la|\s+ngay|\s*:)?\s+|ngay\s+)?(\d{4})[/-](\d{1,2})[/-](\d{1,2})', s)
    if m_iso:
        try:
            return date(int(m_iso[1]), int(m_iso[2]), int(m_iso[3])).isoformat()
        except ValueError:
            return None
    m_dmy = re.fullmatch(
        r'(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc\s+den|co\s+hieu\s+luc\s+den)(?:\s+bao\s+gia)?(?:\s+la|\s+ngay|\s*:)?\s+|ngay\s+)?'
        r'(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})',
        s,
    )
    if m_dmy:
        year = int(m_dmy[3])
        if year < 100:
            year += 2000
        try:
            return date(year, int(m_dmy[2]), int(m_dmy[1])).isoformat()
        except ValueError:
            return None
    return None


def _detect_invalid_date(text: str) -> str | None:
    s = _plain(text)
    m_iso = re.fullmatch(r'(?:(?:doi|sua|cap\s+nhat)\s+)?(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc(?:\s+den)?)(?:\s+bao\s+gia)?(?:\s+(?:la|thanh|sang|ngay)|:)?\s+)(\d{4}[/-]\d{1,2}[/-]\d{1,2})', s)
    if m_iso:
        if _parse_date_clause(m_iso.group(1)) is None:
            return m_iso.group(1)
    m_dmy = re.fullmatch(r'(?:(?:doi|sua|cap\s+nhat)\s+)?(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc(?:\s+den)?)(?:\s+bao\s+gia)?(?:\s+(?:la|thanh|sang|ngay)|:)?\s+)(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})', s)
    if m_dmy:
        if _parse_date_clause(m_dmy.group(1)) is None:
            return m_dmy.group(1)
    return None


def _extract_payment_term_phrase(text: str, draft: dict) -> tuple[str | None, str]:
    """Extract canonical Vietnamese/English payment term (accent/case/spacing tolerant) and return (term, remaining_text)."""
    norm, offsets = _normalized_with_map(text)
    prefix = r'(?:(?:doi|sua|chuyen|cap\s+nhat)\s+)?(?:(?:dieu\s+khoan(?:\s+thanh\s+toan)?|dktt|phuong\s+thuc(?:\s+thanh\s+toan)?)(?:\s+(?:la|thanh|sang)|:)?\s*)?'
    patterns = [
        (prefix + r'(\d+\s*%\s*tra\s+ngay\s*,?\s*(?:con\s+lai(?:\s+tra)?\s+)?(?:trong\s+)?\d+\s*ngay)', None),
        (prefix + r'(trong\s+\d+\s*ngay\s*,?\s*giam\s+\d+(?:[.,]\d+)?\s*%\s*trong\s+\d+\s*ngay)', None),
        (prefix + r'(\d+\s*ngay\s*,?\s*vao\s+ngay\s+\d+)', None),
        (prefix + r'(\d+\s*ngay\s+sau\s+(?:ngay\s+)?cuoi\s+thang\s+(?:ke\s+tiep|sau|toi))', '{days} ngày sau ngày cuối tháng kế tiếp'),
        (prefix + r'(?:thanh\s+toan\s+)?(cuoi\s+thang\s+(?:ke\s+tiep|sau|toi)|het\s+thang\s+sau|end\s+of\s+(?:following|next)\s+month)', 'Cuối tháng kế tiếp'),
        (prefix + r'(?:(?:thanh\s+toan|tra(?:\s+tien)?|tt)\s+ngay(?:\s+lap\s+tuc)?|ngay\s+lap\s+tuc)(?:\s+nhe|\s+a)?\b', 'Thanh toán ngay'),
        (prefix + r'\bimmediate(?:\s+payment)?\b', 'Immediate Payment'),
        (r'(?:(?:dieu\s+khoan(?:\s+thanh\s+toan)?|dktt)(?:\s+la|\s*:)?\s+|(?:thanh\s+toan|tt)(?:\s+trong|\s+sau|\s+la|\s*:)?\s+|tra(?:\s+tien)?\s+(?:trong|sau)\s+|net\s+)(\d+)\s*(?:ngay|days?|d)\b(?:\s+nhe|\s+a)?', '{days} ngày'),
        (r'\bnet\s*(\d+)\b', '{days} ngày'),
    ]
    for pat, template in patterns:
        m = re.search(pat, norm, flags=re.I)
        if m:
            orig_start = offsets[m.start()]
            orig_end = offsets[m.end() - 1] + 1
            if template is None:
                # Preserve exact user slice when accented, or normalize cleanly
                g_start = offsets[m.start(1)]
                g_end = offsets[m.end(1) - 1] + 1
                term_val = text[g_start:g_end].strip()
            elif '{days}' in template:
                days_match = re.search(r'\d+', m.group(1))
                term_val = template.format(days=days_match.group(0) if days_match else m.group(1))
            else:
                term_val = template
            rest = (text[:orig_start] + ' ' + text[orig_end:]).strip(' ,;-\t\r\n|')
            rest = re.sub(r'^(?:và|va)\s+|\s+(?:và|va)$', '', rest, flags=re.I).strip(' ,;-|')
            return term_val, rest
    # Bare "<N> ngày" / "<N>ngay" / "<N> days" when validity_date is already filled on draft (unambiguously payment term!)
    qdata = draft.get('quotation_data') or {}
    if qdata.get('validity_date') and not qdata.get('payment_term_id'):
        m_bare = re.fullmatch(r'\s*(\d+)\s*(?:ngay|days?|d)(?:\s+nhe|\s+a)?\s*', norm, flags=re.I)
        if m_bare:
            return f"{m_bare.group(1)} ngày", ""
    return None, text


def _pricelist_reply(text, draft, session=None):
    """Keep the user's exact label while a quotation is waiting for a price list."""
    if draft.get('draft_type') != 'quotation':
        return None
    data = draft.get('quotation_data') or {}
    hints = draft.get('quotation_hints') or {}
    selection = hints.get('selection') or {}
    explicit = re.fullmatch(
        r'\s*(?:(?:đổi(?:\s+sang)?|chuyển(?:\s+sang)?|sửa|chọn|lấy|dùng|áp dụng)\s+)?(?:bảng giá|bang gia)\s*(?:(?:là|sang|thành)\s*|[:：]\s*)?(.+?)\s*',
        text, re.I)
    waiting = (bool(data.get('partner_id')) and not data.get('pricelist_id')
               and selection.get('kind') in (None, 'pricelists')) or bool(hints.get('pricelist_lookup_pending'))
    if not explicit and not waiting:
        return None
    if not explicit:
        last_answer = next((str(row.get('content') or '') for row in reversed((session or {}).get('history') or [])
                            if row.get('role') == 'assistant'), '')
        # A failed lookup for another field is a correction turn, even if a
        # price-list lookup is also pending in the saved draft.
        if last_answer.startswith('Không tìm thấy ') and repr(hints.get('pricelist_query')) not in last_answer:
            return None
    candidate = (explicit[1] if explicit else text).strip()
    if not explicit:
        candidate = re.sub(r'^(?:đổi\s+sang|chọn|lấy|dùng|áp\s+dụng)\s+', '', candidate, flags=re.I).strip()
    candidate = re.sub(r'\s+(?:đấy|ấy|nhé|ạ|đi)$', '', candidate, flags=re.I).strip(' .,!')
    normalized = _plain(candidate)
    if not candidate or len(candidate) > 150:
        return None
    if not explicit and (re.search(r'\d', normalized) and not re.search(r'\b(?:vnd|usd|eur)\b', normalized)
                         or re.search(r'\b(?:khach hang|san pham|so luong|don gia|thanh toan|het han|hieu luc|bao gia)\b', normalized)):
        return None
    return candidate


def interpret(text, draft, session=None):
    text = text.strip().rstrip('.!?').strip()
    lower = text.casefold()
    names = re.findall(r'\bS\d{3,}\b', text, re.I)
    if re.fullmatch(r'(?:gửi|lấy|xuất|tải)(?: lại)? (?:file )?pdf(?: báo giá)?\s+S\d{3,}', lower, re.I):
        return {'action': 'retry_pdf', 'quotation_name': names[0].upper()}
    if draft.get('draft_type') == 'quotation' and re.fullmatch(
            r'(?:gửi|lấy|xuất|tải)(?: lại)? (?:file )?pdf(?: báo giá)?(?: này)?', lower):
        return {'action': 'retry_pdf'}
    if asks_delivery_or_approval_status(text):
        if len(names) == 1:
            return {'action': 'status', 'quotation_name': names[0].upper()}
        if not names and draft.get('draft_type') == 'quotation':
            return {'action': 'status'}
    if len(names) == 1 and not re.search(r'\b(?:hủy|sửa|xóa|đổi|tạo|gửi|xác nhận)\b', lower):
        if re.search(r'trạng thái|tiến độ|đến đâu|xem|kiểm tra|thế nào|xong chưa|báo giá', lower) or text.upper() == names[0].upper():
            return {'action': 'status', 'quotation_name': names[0].upper()}
    if re.fullmatch(r'(?:hãy |giúp tôi |tôi muốn )?(?:tạo|lập)(?: cho tôi)? (?:một |1 )?báo giá(?: mới)?(?: đi)?', lower):
        return {'action': 'start'}
    if draft.get('draft_type') != 'quotation':
        return None
    m_z_ok = re.fullmatch(r'/quote_zero_ok\s+([0-9a-f]{24})', lower)
    if m_z_ok:
        return {'action': 'zero_price_confirm', 'zero_price_token': m_z_ok.group(1)}
    m_z_no = re.fullmatch(r'/quote_zero_retry\s+([0-9a-f]{24})', lower)
    if m_z_no:
        return {'action': 'zero_price_retry', 'zero_price_token': m_z_no.group(1)}
    hints = draft.get('quotation_hints') or {}
    pending_zero = hints.get('pending_zero_price')
    if isinstance(pending_zero, dict) and pending_zero.get('token'):
        if re.fullmatch(r'(?:áp dụng|đồng ý|xác nhận)(?:\s+đơn\s+giá|\s+giá)?\s+0(?:\s*(?:đồng|đ|vnd))?(?:\s+(?:đi|nhé|ạ))?|đồng ý', lower):
            return {'action': 'zero_price_confirm', 'zero_price_token': pending_zero['token']}
        if re.fullmatch(r'(?:nhập lại(?:\s+giá)?|giữ giá cũ|hủy\s+0\s*(?:đồng|đ|vnd)|không|không đồng ý)(?:\s+(?:nhé|ạ))?', lower):
            return {'action': 'zero_price_retry', 'zero_price_token': pending_zero['token']}
    pending_pchoice = hints.get('pending_price_choice')
    if isinstance(pending_pchoice, dict) and pending_pchoice.get('price_unit') is not None:
        m_line_pick = re.fullmatch(r'(?:(?:chọn|lấy|áp dụng\s+cho)\s+)?(?:dòng\s+|số\s*)?(\d+)', lower)
        if m_line_pick:
            return {
                'action': 'update',
                'line_index': int(m_line_pick.group(1)),
                'line_index_explicit': True,
                'price_unit': float(pending_pchoice['price_unit']),
                'price_confirmed': True,
            }
    # P1: Cancel commands ALWAYS take precedence over active selection or free-text pricelist replies.
    if re.fullmatch(
        r'(?:(?:hủy|huỷ|huy)(?:\s+(?:bỏ|bo|đi|di|nháp|nhap|toàn bộ|tạo|lập))?'
        r'(?:\s+(?:toàn bộ\s+)?(?:tạo\s+|lập\s+|nháp\s+)?báo giá(?:\s+này)?)?'
        r'|bỏ(?:\s+toàn bộ)?\s+(?:nháp\s+)?báo giá(?:\s+này)?'
        r'|(?:thôi\s+)?không\s+(?:tạo|lập)(?:\s+báo giá)?\s+nữa'
        r'|dừng(?:\s+lại)?|bỏ qua\s+nháp|cancel)(?:\s+(?:đi|nhé|nha|ạ))?',
        lower.rstrip('.!?'),
    ):
        return {'action': 'cancel'}
    # P0 (retry price / ambiguous price question): handle "thôi giữ nguyên" and direct price replies.
    # Also accept "cho em 150 nghìn/chiếc ạ" via _parse_natural_price!
    pending_pinput = hints.get('pending_price_input')
    if isinstance(pending_pinput, dict) and pending_pinput.get('line_index'):
        if re.fullmatch(
            r'(?:thôi\s+|thoi\s+)?(?:giữ\s+nguyên|giữ\s+giá\s+cũ|như\s+cũ|dùng\s+giá\s+cũ)(?:\s+(?:đi|nhé|nha|ạ))?',
            lower,
        ):
            return {'action': 'keep_old_price'}
        _pi_nat = _parse_natural_price(text)
        if _pi_nat is not None and (
            re.fullmatch(r'[+-]?\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?', text.strip(), re.I)
            or re.search(r'(?:đồng|dong|đ|₫|vnd|vnđ|triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k|/\s*chiếc|/\s*chiec|mỗi\s+chiếc|giá|gia)', text, re.I)
        ):
            return {
                'action': 'update',
                'line_index': int(pending_pinput['line_index']),
                'line_index_explicit': True,
                'price_unit': _pi_nat,
                'price_confirmed': True,
            }
        _pi_raw = re.sub(
            r'^(?:đổi\s+|sửa\s+|cập\s+nhật\s+)?(?:đơn\s+giá|giá(?:\s+mới)?)(?:\s+(?:là|thành)|:\s*|\s+)',
            '',
            text.strip(),
            flags=re.I,
        ).strip()
        _pi_raw_clean = re.sub(r'\s*(?:nhé|nhe|nhá|nha|ạ|a|đi|di|luôn|luon)\s*$', '', _pi_raw, flags=re.I).strip()
        if re.fullmatch(r'[+-]?\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?', _pi_raw_clean, re.I):
            _pi_val = _parse_natural_price(_pi_raw_clean)
            if _pi_val is None:
                return {'action': 'invalid_price', 'name': _pi_raw_clean}
            return {
                'action': 'update',
                'line_index': int(pending_pinput['line_index']),
                'line_index_explicit': True,
                'price_unit': _pi_val,
                'price_confirmed': True,
            }
    # BG-14: Negated edit/price change ("không đổi giá 150k nhé", "đừng sửa giá 150k")
    if re.fullmatch(r'(?:không|khong|đừng|dung|chưa|chua)\s+(?:đổi|doi|sửa|sua|thay\s+đổi|cập\s+nhật)\s+(?:đơn\s+giá|giá|số\s+lượng|sl|khách\s+hàng|sản\s+phẩm|bảng\s+giá|điều\s+khoản|ngày\s+hết\s+hạn)\b.*', lower):
        return {'action': 'keep_unchanged', 'name': text}
    # BG-03: Explicit invalid calendar date (e.g. "ngày hết hạn 31/02/2027")
    _bad_date = _detect_invalid_date(text)
    if _bad_date:
        return {'action': 'invalid_date', 'name': _bad_date}
    # B3 (R06): Explicitly keep the previous customer when a replacement lookup failed.
    if re.fullmatch(
        r'(?:thôi\s+|thoi\s+)?(?:giữ(?:\s+lại|\s+nguyên)?|dùng\s+lại|khong\s+doi|không\s+đổi)\s+(?:khách(?:\s+hàng)?(?:\s+cũ)?)(?:\s+(?:đi|nhé|nha|ạ))?',
        lower,
    ):
        return {'action': 'keep_old_customer'}
    # B2 (R03): Explicit "đổi/sửa/chỉnh số lượng dòng <N> thành <qty> [cái]"
    _m_set_line_qty = re.fullmatch(
        r'(?:đổi|doi|sửa|sua|chỉnh|chinh|cập\s+nhật|cap\s+nhat)\s+(?:số\s+lượng|so\s+luong|sl)\s+dòng\s+(?:số\s*)?(-?\d+)\s*(?:thành|thanh|lên|len|xuống|xuong|về|ve|là|la|:)?\s*'
        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?',
        _strip_chat_fillers(text), re.I,
    )
    if _m_set_line_qty:
        _slq_idx = int(_m_set_line_qty.group(1))
        _slq_val = parse_positive_int_quantity(_m_set_line_qty.group(2))
        if _slq_val is None:
            return {'action': 'invalid_quantity', 'line_index': max(1, _slq_idx), 'line_index_explicit': True, 'name': _m_set_line_qty.group(2)}
        return {'action': 'update', 'line_index': max(1, _slq_idx), 'line_index_explicit': True, 'quantity': _slq_val}
    # B2 (R03): Explicit "dòng <N> (đơn giá|giá) <price>" (e.g. "dòng 2 giá 150k")
    _m_line_price_first = re.fullmatch(
        r'(?:(?:chỉnh|chinh|sửa|sua|đổi|doi|cập\s+nhật|cap\s+nhat)\s+)?dòng\s+(?:số\s*)?(-?\d+)\s+(?:đơn\s+giá|don\s+gia|giá|gia)(?:\s+(?:là|la|thành|thanh)|:\s*|\s+)'
        r'([+-]?\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?)',
        _strip_chat_fillers(text), re.I,
    )
    if _m_line_price_first:
        _lpf_idx = int(_m_line_price_first.group(1))
        _lpf_raw = _m_line_price_first.group(2).strip()
        _lpf_val = parse_price_vnd(_lpf_raw)
        if _lpf_val is None:
            return {'action': 'invalid_price', 'name': _lpf_raw}
        _lpf_lines = draft.get('quotation_data', {}).get('lines') or []
        if _lpf_idx < 1 or (_lpf_lines and _lpf_idx > len(_lpf_lines)):
            return {'action': 'ambiguous_price_line', 'line_index': max(1, _lpf_idx), 'price_unit': _lpf_val, 'price_confirmed': True}
        return {'action': 'update', 'line_index': _lpf_idx, 'line_index_explicit': True, 'price_unit': _lpf_val, 'price_confirmed': True}
    # B1 (R01): Named product quantity update ("chỉnh Ghế nhựa thành 5 cái", "lấy 5 Ghế nhựa")
    _m_named_qty_edit = re.fullmatch(
        r'(?:chỉnh|chinh|sửa|sua|đổi|doi|cập\s+nhật)\s+(?:số\s+lượng\s+)?(.+?)\s+(?:thành|thanh|lên|len|xuống|xuong|về|ve)\s*'
        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?',
        _strip_chat_fillers(text), re.I,
    )
    if _m_named_qty_edit and draft.get('quotation_data', {}).get('lines'):
        _nq_prod = _m_named_qty_edit.group(1).strip(' :,-')
        _nq_plain = _plain(_nq_prod)
        if _nq_prod and not re.search(r'\b(?:khach|bang\s*gia|dieu\s+khoan|thanh\s+toan|ngay|het\s+han|dong\s+\d+|don\s+gia|gia|thue)\b', _nq_plain):
            _nq_matches = _find_matching_lines(draft, _nq_prod)
            if len(_nq_matches) == 1:
                _nq_val = parse_positive_int_quantity(_m_named_qty_edit.group(2))
                if _nq_val is None:
                    return {'action': 'invalid_quantity', 'line_index': _nq_matches[0], 'line_index_explicit': True, 'product_query': _nq_prod, 'name': _m_named_qty_edit.group(2)}
                return {'action': 'update', 'line_index': _nq_matches[0], 'line_index_explicit': True, 'quantity': _nq_val}
    _m_take_qty_prod = re.fullmatch(
        r'(?:lấy|lay)\s+(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s+(?:cái|chiếc|bộ|hộp))?\s+(.+)',
        _strip_chat_fillers(text), re.I,
    )
    if _m_take_qty_prod and draft.get('quotation_data', {}).get('lines'):
        _tp_prod = _m_take_qty_prod.group(2).strip(' :,-')
        _tp_matches = _find_matching_lines(draft, _tp_prod)
        if len(_tp_matches) == 1:
            _tp_val = parse_positive_int_quantity(_m_take_qty_prod.group(1))
            if _tp_val is None:
                return {'action': 'invalid_quantity', 'line_index': _tp_matches[0], 'line_index_explicit': True, 'product_query': _tp_prod, 'name': _m_take_qty_prod.group(1)}
            return {'action': 'update', 'line_index': _tp_matches[0], 'line_index_explicit': True, 'quantity': _tp_val}
    # Explicit delete line / remove product (BG-08, BG-24, BG-25, BG-26)
    _m_del_idx = re.fullmatch(r'(?:xóa|xoá|xoa|bỏ|bo|hủy|huỷ)\s+dòng\s+(?:số\s*)?(\d+)(?:\s+(?:đi|nhé|nha|ạ))?', lower)
    if _m_del_idx:
        return {'action': 'update', 'line_operation': 'delete', 'line_index': int(_m_del_idx.group(1)), 'line_index_explicit': True}
    _m_del_prod = re.fullmatch(r'(?:xóa|xoá|xoa|bỏ|bo)(?:\s+(?:sản\s+phẩm|sp|mặt\s+hàng|dòng))?\s+(.+?)(?:\s+(?:đi|ra|nhé|nha|ạ))?', text, re.I)
    if _m_del_prod and not re.search(r'\b(?:nháp|báo\s+giá|trang|lựa\s+chọn|qua|bỏ\s+qua|thuế)\b', _m_del_prod.group(1), re.I) and _plain(_m_del_prod.group(1)) not in {'qua', 'nhap', 'bao gia', 'dong'}:
        _del_q = _m_del_prod.group(1).strip(' :,-')
        _del_matches = _find_matching_lines(draft, _del_q)
        if len(_del_matches) == 1:
            return {'action': 'update', 'line_operation': 'delete', 'line_index': _del_matches[0], 'line_index_explicit': True, 'product_query': _del_q}
        if draft.get('quotation_data', {}).get('lines'):
            return {'action': 'update', 'line_operation': 'delete', 'product_query': _del_q}
    # Explicit replace customer ("đổi khách hàng thành Công ty ABC/XYZ", incl. '<org>, <contact>[, số lượng N]') — BG-11, BG-29, B3a
    _m_rep_cust = re.fullmatch(r'(?:đổi|doi|sửa|sua|chuyển|chuyen|thay)\s+(?:khách\s+hàng|khach\s+hang|khách|khach)(?:\s+từ\s+.+?)?\s+(?:thành|thanh|sang|lên|len|là|la)\s+(.+?)(?:\s+(?:nhé|nha|ạ|đi))?', text, re.I)
    if _m_rep_cust:
        _new_cust_raw = _m_rep_cust.group(1).strip(' :,-.')
        if _new_cust_raw:
            _m_tail_q = re.search(
                r',\s*(?:số\s+lượng|so\s+luong|sl)(?:\s+là|\s*:)?\s*(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?$',
                _new_cust_raw, re.I,
            )
            if _m_tail_q:
                _cust_only = _new_cust_raw[:_m_tail_q.start()].strip(' :,-.')
                _tq = parse_positive_int_quantity(_m_tail_q.group(1))
                if _cust_only:
                    if _tq is None:
                        return {'action': 'invalid_quantity', 'customer_query': _cust_only, 'name': _m_tail_q.group(1)}
                    return {'action': 'update', 'customer_query': _cust_only, 'quantity': _tq}
            return {'action': 'update', 'customer_query': _new_cust_raw}
    # Explicit replace product ("đổi sản phẩm thành Bàn gỗ" / "đổi Ghế nhựa thành Bàn gỗ") — BG-12, BG-32
    _m_rep_prod_gen = re.fullmatch(r'(?:đổi|doi|sửa|sua|chuyển|chuyen|thay)\s+(?:sản\s+phẩm|san\s+pham|sp)(?:\s+dòng\s+(\d+))?\s+(?:thành|thanh|sang|là|la)\s+(.+?)(?:\s+(?:nhé|nha|ạ|đi))?', text, re.I)
    if _m_rep_prod_gen:
        _li = int(_m_rep_prod_gen.group(1)) if _m_rep_prod_gen.group(1) else None
        _new_p = _m_rep_prod_gen.group(2).strip(' :,-.')
        if _new_p:
            return {
                'action': 'update', 'line_operation': 'replace', 'product_query': _new_p,
                **({'line_index': _li, 'line_index_explicit': True} if _li else {}),
            }
    _m_rep_prod_named = re.fullmatch(r'(?:đổi|doi|thay)\s+(.+?)\s+(?:thành|thanh|sang)\s+(.+?)(?:\s+(?:nhé|nha|ạ|đi))?', text, re.I)
    if _m_rep_prod_named:
        _old_q = _m_rep_prod_named.group(1).strip(' :,-.')
        _new_q = _m_rep_prod_named.group(2).strip(' :,-.')
        _old_plain = _plain(_old_q)
        if (
            _old_q and _new_q
            and not re.search(r'\b(?:khach|bang\s*gia|dieu\s+khoan|thanh\s+toan|ngay|het\s+han|so\s+luong|sl|gia|don\s+gia|thue)\b', _old_plain)
            and not re.fullmatch(r'\d+\s*(?:cai|chiec|bo|hop|san\s+pham)?', _old_plain)
        ):
            _rep_matches = _find_matching_lines(draft, _old_q)
            if len(_rep_matches) == 1:
                return {
                    'action': 'update', 'line_operation': 'replace',
                    'line_index': _rep_matches[0], 'line_index_explicit': True,
                    'replace_target_query': _old_q, 'product_query': _new_q,
                }
            if draft.get('quotation_data', {}).get('lines'):
                return {
                    'action': 'update', 'line_operation': 'replace',
                    'replace_target_query': _old_q, 'product_query': _new_q,
                }
    # Explicit add product (BG-33, BG-34, BG-38..43): "thêm 3 Bàn gỗ", "Thêm sản phẩm Bàn gỗ số lượng 3", "thêm 3 bàn gỗ nữa"
    _m_add_qty_first = re.fullmatch(
        r'(?:thêm|them|bổ\s+sung|bo\s+sung)\s+(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)'
        r'(?:\s+(?:cái|chiếc|bộ|hộp|sản\s+phẩm|sp))?\s+(.+?)(?:\s+(?:nữa|nua|nhé|nhe|nha|ạ|đi|di))?',
        text, re.I,
    )
    if _m_add_qty_first and not re.search(r'[,;\n]|\b(?:giá|đơn\s+giá|thuế|bảng\s+giá|thanh\s+toán)\b', _m_add_qty_first.group(2), re.I):
        _aq = parse_positive_int_quantity(_m_add_qty_first.group(1))
        _ap = _strip_chat_fillers(_m_add_qty_first.group(2))
        if _ap and _plain(_ap) not in {'dong', 'san pham', 'sp', 'hang', 'nua'}:
            if _aq is None:
                return {'action': 'invalid_quantity', 'product_query': _ap, 'name': _m_add_qty_first.group(1)}
            return {'action': 'update', 'line_operation': 'add', 'product_query': _ap, 'quantity': _aq}
    _m_add_prod_first = re.fullmatch(
        r'(?:thêm|them|bổ\s+sung|bo\s+sung)(?:\s+(?:sản\s+phẩm|sp|mặt\s+hàng))?\s+(.+?)\s+(?:số\s+lượng|sl|là)?\s*(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?(?:\s+(?:nữa|nua|nhé|nhe|nha|ạ|đi|di))?',
        text, re.I,
    )
    if _m_add_prod_first and not re.search(r'[,;\n]|\b(?:giá|đơn\s+giá|thuế|bảng\s+giá|thanh\s+toán)\b', _m_add_prod_first.group(1), re.I):
        _aq = parse_positive_int_quantity(_m_add_prod_first.group(2))
        _ap = _strip_chat_fillers(_m_add_prod_first.group(1))
        if _ap and _plain(_ap) not in {'dong', 'san pham', 'sp', 'hang'}:
            if _aq is None:
                return {'action': 'invalid_quantity', 'product_query': _ap, 'name': _m_add_prod_first.group(2)}
            return {'action': 'update', 'line_operation': 'add', 'product_query': _ap, 'quantity': _aq}

    # Unresolved alternative price with an optional valid quantity in the same message:
    # e.g. "Tăng lên 5 cái, giá 150k hay 160k nhỉ?" or "5 cái, giá 150k hay 160k?"
    if re.search(r'\b(?:hay|hoặc|hoac)\b', text, re.I):
        _alt_match = re.search(
            r'(?:đơn\s+giá|giá(?:\s+bán)?)\s*'
            r'(\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?)'
            r'\s+(?:hay|hoặc|hoac)\s+'
            r'(\d+(?:[.,]\d+)*(?:\s*(?:triệu|trieu|tr|tỷ|ty|nghìn|nghin|ngàn|ngan|k))?(?:\s*(?:đồng|dong|đ|₫|vnd|vnđ))?)',
            text,
            re.I,
        )
        if _alt_match:
            _p1 = _parse_natural_price(_alt_match.group(1))
            _p2 = _parse_natural_price(_alt_match.group(2))
            if _p1 is not None and _p2 is not None:
                _rest = (text[:_alt_match.start()] + ' ' + text[_alt_match.end():]).strip(' ,;:.!?-–')
                _rest = re.sub(r'\s*(?:nhỉ|nhi|nhé|nhe|nha|ạ|a)\s*$', '', _rest, flags=re.I).strip(' ,;:.!?-–')
                _qty_val = None
                if _rest:
                    _m_rest_qty = re.fullmatch(
                        r'(?:(?:à|ừ|thế|vậy)\s+)?(?:(?:tăng|đổi|chỉnh|sửa|giảm)(?:\s+(?:số\s+lượng|sl))?\s+(?:lên|thành|xuống|về)|lấy|lay|số\s+lượng|sl)?(?:\s*(?:là|:))?\s*'
                        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)'
                        r'(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?(?:\s+(?:thôi|luôn|nhé|nha|ạ))?',
                        _rest,
                        re.I,
                    )
                    if _m_rest_qty:
                        _q_parsed = parse_positive_int_quantity(_m_rest_qty.group(1))
                        if _q_parsed is None:
                            return {'action': 'invalid_quantity', 'name': _m_rest_qty.group(1)}
                        _qty_val = _q_parsed
                _opts_txt = f"{_alt_match.group(1).strip()} hay {_alt_match.group(2).strip()}"
                return {
                    'action': 'ambiguous_price_value',
                    'name': _opts_txt,
                    **({'quantity': _qty_val} if _qty_val is not None else {}),
                }

    # Apply independent facts from one message together. A conflicting or
    # ambiguous clause aborts the merge, leaving the existing draft untouched.
    if '\n' not in text and re.search(r'(?:(?<!\d)[,;]|[,;](?!\d))|\s+(?:và|va)\s+', text, re.I):
        parts = [part.strip() for part in re.split(r'(?:(?<!\d)[,;]|[,;](?!\d))|\s+(?:và|va)\s+', text, flags=re.I) if part.strip()]
        merged = {}
        line_map: dict[int, dict] = {}
        add_lines: list[dict] = []
        valid = True
        for part in parts:
            price_value = _parse_natural_price(part)
            price_has_context = bool(
                re.search(r'\b(?:đơn\s+giá|giá|don\s+gia|gia)\b', part, re.I)
                or re.search(r'(?:đồng|đ|₫|vnd|vnđ|triệu|tr|tỷ|nghìn|ngàn|k)', part, re.I)
            )
            sub = (
                {'action': 'update', 'price_unit': price_value, 'price_confirmed': True}
                if price_value is not None and price_has_context and not re.search(r'\bdòng\s+(?:số\s*)?\d+\b', part, re.I)
                else interpret(part, draft, session)
            )
            if not sub and len(parts) > 1:
                m_part_qty = re.fullmatch(
                    r'(?:(?:à|ừ|thế|vậy)\s+)?(?:(?:tăng|đổi|chỉnh|sửa|giảm)(?:\s+(?:số\s+lượng|sl))?\s+(?:lên|thành|xuống|về)|lấy|lay|số\s+lượng|sl)?(?:\s*(?:là|:))?\s*'
                    r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)'
                    r'(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?(?:\s+(?:luôn|thôi|nhé|nha|ạ))?',
                    part,
                    re.I,
                )
                if m_part_qty:
                    _mq = parse_positive_int_quantity(m_part_qty.group(1))
                    sub = {'action': 'update', 'quantity': _mq} if _mq is not None else {'action': 'invalid_quantity', 'name': m_part_qty.group(1)}
            if not sub or sub.get('action') not in {'update', 'invalid_quantity', 'invalid_price'}:
                valid = False
                break
            if sub.get('action') in {'invalid_price', 'invalid_quantity'}:
                for key, value in sub.items():
                    if key != 'action' and key in merged and merged[key] != value:
                        valid = False
                        break
                    if key != 'action':
                        merged[key] = value
                if not valid:
                    break
                merged['action'] = sub['action']
                continue
            # B1 (R01): Keep explicit ADD lines separate so adding a product and editing another
            # line in the same message never overwrite or cancel each other!
            if sub.get('line_operation') == 'add':
                add_lines.append({k: v for k, v in sub.items() if k != 'action'})
                continue
            # Merge line-specific facts into line_map when multiple distinct lines are targeted in one message!
            sub_li = sub.get('line_index') if sub.get('line_index_explicit') else None
            if sub_li is not None:
                entry = line_map.setdefault(sub_li, {'line_index': sub_li, 'line_index_explicit': True})
                for key, value in sub.items():
                    if key in ('action', 'line_index', 'line_index_explicit'):
                        continue
                    if key in entry and entry[key] != value:
                        valid = False
                        break
                    entry[key] = value
                if not valid:
                    break
                continue
            for key, value in sub.items():
                if key == 'action':
                    continue
                if key == 'price_unit' and key in merged and merged[key] != value:
                    # BG-13: Conflicting prices in same turn ("giá 150k, giá 160k") -> ask user which one!
                    p_old = merged[key]
                    p_old_s = f'{int(p_old):,}'.replace(',', '.') if float(p_old).is_integer() else str(p_old)
                    p_new_s = f'{int(value):,}'.replace(',', '.') if float(value).is_integer() else str(value)
                    return {'action': 'ambiguous_price_value', 'name': f'{p_old_s} hay {p_new_s}'}
                if key in merged and merged[key] != value:
                    valid = False
                    break
                merged[key] = value
            if not valid:
                break
        if valid and (merged or line_map or add_lines):
            if add_lines:
                # Attach bare price from the same turn (e.g. "thêm 3 Bàn gỗ, giá 150k") to the single add line.
                if len(add_lines) == 1 and 'price_unit' in merged and 'price_unit' not in add_lines[0]:
                    add_lines[0]['price_unit'] = merged.pop('price_unit')
                    if 'price_confirmed' in merged:
                        add_lines[0]['price_confirmed'] = merged.pop('price_confirmed')
                merged['line_updates'] = [*(line_map[k] for k in sorted(line_map)), *add_lines]
            elif len(line_map) > 1:
                merged['line_updates'] = [line_map[k] for k in sorted(line_map)]
            elif len(line_map) == 1:
                only = next(iter(line_map.values()))
                for k, v in only.items():
                    if k in merged and merged[k] != v:
                        valid = False
                        break
                    merged[k] = v
            if valid:
                if merged.get('action') == 'invalid_quantity' and 'price_unit' in merged:
                    return merged
                if merged.get('action') != 'invalid_quantity':
                    return {'action': 'update', **{key: value for key, value in merged.items() if key != 'action'}}

    # A reply may update a price and a quantity together. Parse the price
    # clause independently so the quantity parser never consumes its digits.
    composite_price = re.search(
        r'(?<!\w)(?:(?:đơn\s+giá|giá)\s*)?'
        r'(\d+(?:[.,]\d+)*(?:\s*(?:triệu|tr|tỷ|nghìn|ngàn|k))?'
        r'(?:\s*(?:đồng|đ|₫|vnd|vnđ))?)\s*(?:,|\s+(?:và|rồi|à)\s+)'
        r'(?:à\s+)?(?:(?:tăng|đổi|chỉnh|sửa|giảm)\s+(?:lên|thành|xuống|về)|lấy|lay|số\s+lượng|sl)\s*:?[ ]*'
        r'(-?\d+(?:[.,]\d+)*)(?:\s*(?:cái|chiếc|bộ|hộp))?(?:\s+(?:luôn|thôi|nhé|nha|ạ))?',
        text,
        re.I,
    )
    if composite_price:
        price_value = parse_price_vnd(composite_price.group(1))
        quantity_value = parse_positive_int_quantity(composite_price.group(2))
        if price_value is not None and quantity_value is not None:
            return {
                'action': 'update', 'quantity': quantity_value,
                'price_unit': price_value, 'price_confirmed': True,
            }
        if price_value is not None and quantity_value is None:
            return {
                'action': 'invalid_quantity', 'name': composite_price.group(2),
                'price_unit': price_value, 'price_confirmed': True,
            }

    named_price_after_product = re.fullmatch(
        r'(.+?)\s+(?:đơn\s+giá|giá(?:\s+bán)?)\s+(.+)', text, re.I,
    )
    if named_price_after_product:
        product_hint = named_price_after_product.group(1).strip(' ,;:-')
        _ph_plain = _plain(product_hint)
        _is_filler_prefix = bool(
            _ph_plain in {
                'don', 'cho', 'cho minh', 'cho em', 'cho anh', 'cho chi', 'cho toi',
                'minh', 'em', 'anh', 'chi', 'toi', 'doi', 'sua', 'cap nhat', 'bao',
                'muc', 'voi', 'lay', 'dung', 'dat', 'tinh', 'chot', 'bang', 'de',
                'tinh don', 'sua don', 'doi don', 'cap nhat don', 'dat don',
            }
            or re.search(r'\b(?:don|muc|doi|sua|cap nhat|cho minh|cho em|cho anh|cho chi|cho toi)$', _ph_plain)
        )
        price_value = None if _is_filler_prefix else _parse_natural_price(named_price_after_product.group(2))
        if product_hint and not _is_filler_prefix and price_value is not None:
            product_key = _plain(product_hint)
            exact_matches = []
            token_matches = []
            token_re = re.compile(rf'(?<![a-z0-9]){re.escape(product_key)}(?![a-z0-9])')
            for index, _line in enumerate(draft.get('quotation_data', {}).get('lines') or [], 1):
                label = _plain(
                    hints.get(f'product_label_{index}')
                    or hints.get(f'product_query_{index}')
                    or ''
                )
                if not label:
                    continue
                if label == product_key:
                    exact_matches.append(index)
                elif token_re.search(label):
                    token_matches.append(index)
            matches = exact_matches if exact_matches else token_matches
            if len(matches) == 1:
                return {
                    'action': 'update', 'line_index': matches[0], 'line_index_explicit': True,
                    'price_unit': price_value, 'price_confirmed': True,
                }
            if len(matches) > 1:
                return {
                    'action': 'ambiguous_price_line', 'product_query': product_hint,
                    'price_unit': price_value, 'price_confirmed': True,
                }
            if not (draft.get('quotation_data', {}).get('lines') or []):
                return {
                    'action': 'update', 'product_query': product_hint,
                    'price_unit': price_value, 'price_confirmed': True,
                }
            return {'action': 'unknown_price_product', 'product_query': product_hint, 'price_unit': price_value}

    # An explicit alternative is unresolved. Do not turn either amount into
    # a quantity or overwrite the saved unit price.
    if re.search(r'\b(?:hay|hoặc|hoac)\b', text, re.I) and _parse_natural_price(text.split('hay', 1)[0]):
        return None

    # Read a natural price reply before quantity parsing. This is deliberately
    # based on the shared VND parser, so symbols, abbreviations and polite
    # suffixes have exactly one interpretation across new and retry prices.
    natural_price = _parse_natural_price(text)
    if natural_price is not None and not (
        re.fullmatch(r'\d+(?:[.,]\d+)*', text.strip())
        and (
            draft.get('quotation_hints', {}).get('selection')
            or any('quantity' not in line for line in draft.get('quotation_data', {}).get('lines', []))
        )
    ):
        explicit_price = bool(re.search(r'\b(?:đơn\s+giá|giá|don\s+gia|gia)\b', text, re.I))
        has_currency_or_scale = bool(re.search(r'(?:đồng|đ|₫|vnd|vnđ|triệu|tr|tỷ|nghìn|ngàn|k)', text, re.I))
        if explicit_price or has_currency_or_scale:
            if len(draft.get('quotation_data', {}).get('lines') or []) > 1:
                _ref_li = _active_reference_line(draft)
                if _ref_li is not None:
                    return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'price_unit': natural_price, 'price_confirmed': True}
                return {'action': 'ambiguous_price_line', 'price_unit': natural_price, 'price_confirmed': True}
            return {'action': 'update', 'price_unit': natural_price, 'price_confirmed': True}
        natural_price = None

    # Explicit line-index quantity update ("dòng 2 lấy 5 cái", "dòng 2 số lượng 5", "dòng 1 lấy 3 cái") — BG-28
    _m_line_qty = re.fullmatch(
        r'(?:(?:chỉnh|sửa|đổi|cập\s+nhật)\s+)?dòng\s+(-?\d+)\s*(?:lấy|lay|số\s+lượng|sl|thành|lên|xuống|về)?\s*(?:là|:)?\s*'
        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?(?:\s+(?:luôn|thôi|nhé|nha|ạ|đi))?',
        _strip_chat_fillers(text), re.I,
    )
    if _m_line_qty:
        _lq_idx = int(_m_line_qty.group(1))
        _lq_val = parse_positive_int_quantity(_m_line_qty.group(2))
        if _lq_val is None:
            return {'action': 'invalid_quantity', 'line_index': max(1, _lq_idx), 'line_index_explicit': True, 'name': _m_line_qty.group(2)}
        return {'action': 'update', 'line_index': max(1, _lq_idx), 'line_index_explicit': True, 'quantity': _lq_val}

    # Explicit quantity edit phrasing ("chỉnh số lượng thành 5", "à chỉnh số lượng thành 5 luôn nhé", "đổi thành 5 cái") — BG-17, BG-18, BG-19
    # Require an existing line in the draft so empty-draft queries still pass through cleanly.
    _m_qty_edit = re.fullmatch(
        r'(?:chỉnh|chinh|đổi|doi|sửa|sua|tăng|tang|giảm|giam|cập\s+nhật)(?:\s+(?:số\s+lượng|so\s+luong|sl))?\s+(?:thành|thanh|lên|len|xuống|xuong|về|ve)\s*'
        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?',
        _strip_chat_fillers(text), re.I,
    )
    if _m_qty_edit and (draft.get('quotation_data') or {}).get('lines'):
        _qe_val = parse_positive_int_quantity(_m_qty_edit.group(1))
        if _qe_val is None:
            return {'action': 'invalid_quantity', 'name': _m_qty_edit.group(1)}
        _qe_lines = draft.get('quotation_data', {}).get('lines') or []
        _ref_li = _active_reference_line(draft) if len(_qe_lines) > 1 else None
        if _ref_li is not None:
            return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'quantity': _qe_val}
        if (
            len(_qe_lines) > 1
            and not hints.get('pending_invalid_quantities')
            and not hints.get('pending_price_input')
            and sum(1 for _l in _qe_lines if 'quantity' not in _l) != 1
        ):
            return {'action': 'ambiguous_qty_line', 'quantity': _qe_val}
        return {'action': 'update', 'quantity': _qe_val}

    quantity_only = re.fullmatch(
        r'(?:lấy|lay|số\s+lượng|sl)(?:\s*(?:là|:))?\s*'
        r'(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)'
        r'(?:\s*(?:cái|chiếc|bộ|hộp))?(?:\s+(?:thôi|nhé|nha|ạ))?',
        text,
        re.I,
    )
    if quantity_only:
        qty_val = parse_positive_int_quantity(quantity_only.group(1))
        if qty_val is None:
            return {'action': 'invalid_quantity', 'name': quantity_only.group(1)}
        _qo_lines = draft.get('quotation_data', {}).get('lines') or []
        _ref_li = _active_reference_line(draft) if len(_qo_lines) > 1 else None
        if _ref_li is not None:
            return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'quantity': qty_val}
        if (
            len(_qo_lines) > 1
            and not hints.get('pending_invalid_quantities')
            and not hints.get('pending_price_input')
            and sum(1 for _l in _qo_lines if 'quantity' not in _l) != 1
        ):
            return {'action': 'ambiguous_qty_line', 'quantity': qty_val}
        return {'action': 'update', 'quantity': qty_val}

    quantity_with_unit = re.fullmatch(
        r'(\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)\s+'
        r'(?:cái|chiếc|bộ|hộp|sản phẩm)(?:\s+(?:thôi|nhé|nha|ạ))?',
        text,
        re.I,
    )
    if quantity_with_unit:
        qty_val = parse_positive_int_quantity(quantity_with_unit.group(1))
        if qty_val is None:
            return {'action': 'invalid_quantity', 'name': quantity_with_unit.group(1)}
        _qu_lines = draft.get('quotation_data', {}).get('lines') or []
        _ref_li = _active_reference_line(draft) if len(_qu_lines) > 1 else None
        if _ref_li is not None:
            return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'quantity': qty_val}
        if (
            len(_qu_lines) > 1
            and not hints.get('pending_invalid_quantities')
            and not hints.get('pending_price_input')
            and sum(1 for _l in _qu_lines if 'quantity' not in _l) != 1
        ):
            return {'action': 'ambiguous_qty_line', 'quantity': qty_val}
        return {'action': 'update', 'quantity': qty_val}
    # P1 (pending invalid qty): Bare positive integer or invalid number resolves the queued bad line.
    pending_bad_qtys = hints.get('pending_invalid_quantities')
    if isinstance(pending_bad_qtys, list) and pending_bad_qtys:
        m_bare_q = re.fullmatch(r'(?:(?:số\s+lượng|sl)\s*:?\s*)?([+-]?\d+(?:[.,]\d+)*)', lower)
        if m_bare_q:
            q_val = parse_positive_int_quantity(m_bare_q.group(1))
            if q_val is None:
                return {'action': 'invalid_quantity', 'name': m_bare_q.group(1)}
            return {'action': 'update', 'quantity': q_val}
    if hints.get('unclassified_product_candidate') or hints.get('product_query_1_needs_confirmation'):
        if re.fullmatch(r'(?:đúng|đúng rồi|có|phải|chính xác)(?:[, ]+(?:chỉ là )?bảng giá)?', lower):
            return {'action': 'discard_price_candidate'}
        if re.fullmatch(r'(?:không|không phải)(?:[, ]+(?:đó là )?sản phẩm)?', lower):
            return {'action': 'restore_product_candidate'}
    structured = structured_quote(text, draft)
    if structured:
        return structured
    if re.fullmatch(r'(?:dùng|lấy)(?: chính)? địa chỉ khách hàng(?: đã chọn)? cho (?:cả )?xuất hóa đơn và giao hàng', lower):
        return {'action': 'update', 'use_customer_addresses': True}
    session = session or {}
    selection = draft.get('quotation_hints', {}).get('selection') or {}
    if selection and time.time() - selection.get('at', 0) <= 1800:
        if re.fullmatch(r'(?:xem tiếp|trang sau|tiếp theo|xem thêm|trang kế|tiếp|next)(?:\s+(?:đi|nhé|ạ))?', lower):
            return {'action': 'next_page'}
        if re.fullmatch(r'(?:trang trước|quay lại trang trước|lùi trang|prev|previous)(?:\s+(?:đi|nhé|ạ))?', lower):
            return {'action': 'prev_page'}
        candidate = (session.get('last_read') or {}).get('business_candidates_' + selection.get('kind', '')) or {}
        numbered = re.fullmatch(r'(?:(?:chọn|lấy)\s+)?(?:số\s*)?(-?\d+)', lower)
        if numbered:
            number = int(numbered[1])
            displayed_ids = selection.get('ids') or []
            if 1 <= number <= len(displayed_ids):
                return {'action': 'update', 'selected_id': displayed_ids[number - 1]}
            return {'action': 'invalid_selection'}
        requested = re.sub(r'^(?:chọn|lấy)\s+', '', text, flags=re.I).strip()
        req_plain = _plain(requested)
        matches = [row['id'] for row in candidate.get('data', {}).get('items', [])
                   if row.get('id') in selection.get('ids', [])
                   and req_plain in {_plain(str(row.get('display_name') or '')), _plain(str(row.get('name') or ''))}]
        if len(matches) == 1:
            return {'action': 'update', 'selected_id': matches[0]}
        # Also allow matching Vietnamese "Mặc định" <-> "Default" in pricelist selection.
        if selection.get('kind') == 'pricelists' and req_plain in {'mac dinh', 'bang gia mac dinh', 'default', 'mac dinh vnd', 'default vnd'}:
            default_matches = [row['id'] for row in candidate.get('data', {}).get('items', [])
                               if row.get('id') in selection.get('ids', [])
                               and _plain(re.sub(r'\s*\([a-z]{3}\)\s*$', '', str(row.get('name') or row.get('display_name') or ''), flags=re.I)) in {'default', 'mac dinh'}]
            if len(default_matches) == 1:
                return {'action': 'update', 'selected_id': default_matches[0]}
    # Check multi-clause messages containing both pricelist and manual unit price BEFORE greedy _pricelist_reply.
    if '\n' not in text and re.search(r'(?:(?<!\d)[,;]|[,;](?!\d))', text) and re.search(r'đơn giá|don gia', lower):
        parts = [p.strip() for p in re.split(r'(?:(?<!\d)[,;]|[,;](?!\d))', text) if p.strip()]
        if len(parts) > 1:
            combined = {}
            sub_ok = True
            for part in parts:
                sub = interpret(part, draft, session)
                if not sub or sub.get('action') not in ('update', 'invalid_quantity', 'invalid_price', 'ambiguous_price_line', 'unknown_price_product'):
                    sub_ok = False
                    break
                if sub.get('action') in ('invalid_quantity', 'invalid_price', 'ambiguous_price_line', 'unknown_price_product'):
                    return sub
                for field, value in sub.items():
                    if field != 'action':
                        if field == 'selected_id' and selection.get('kind') == 'pricelists':
                            combined[field] = value
                        elif field in combined and combined[field] != value:
                            sub_ok = False
                            break
                        else:
                            combined[field] = value
            if sub_ok and combined:
                return {'action': 'update', **combined}
    price = _pricelist_reply(text, draft, session)
    if price is not None:
        return {'action': 'update', 'pricelist_query': price}
    if re.fullmatch(r'(?:tôi )?(?:xác nhận|đồng ý)(?: tạo| thực hiện)?(?: báo giá)?(?: theo bản vừa xem| theo bản xem trước| này)?', lower):
        return {'action': 'confirm'}
    if re.fullmatch(r'(?:cho |tôi muốn |cho tôi )?(?:xem trước|xem bản|xem lại|xem)(?: bản)?(?: nháp)? báo giá(?: trước| này| trước khi tạo trên odoo)?', lower):
        return {'action': 'preview'} if 'trước' in lower else {'action': 'show'}
    if re.fullmatch(r'(?:không cần xem trước,? )?(?:tôi muốn )?tạo(?: luôn)?(?: báo giá)?(?: này)?(?: luôn| đi| trên odoo)?', lower):
        return {'action': 'preview'}
    if re.fullmatch(r'(?:báo giá )?(?:kiểm tra xong chưa|đến đâu rồi|đang ở trạng thái nào|trạng thái|tiến độ)(?: báo giá)?', lower):
        return {'action': 'status'}
    if re.fullmatch(r'không thêm(?: dòng| sản phẩm)?(?: nào)?(?: nữa)?', lower):
        return {'action': 'finish_lines'}
    if re.fullmatch(
        r'(?:(?:hủy|huỷ|huy)(?:\s+(?:bỏ|bo|đi|di|nháp|nhap|toàn bộ|tạo|lập))?'
        r'(?:\s+(?:toàn bộ\s+)?(?:tạo\s+|lập\s+|nháp\s+)?báo giá(?:\s+này)?)?'
        r'|bỏ(?:\s+toàn bộ)?\s+(?:nháp\s+)?báo giá(?:\s+này)?'
        r'|(?:thôi\s+)?không\s+(?:tạo|lập)(?:\s+báo giá)?\s+nữa'
        r'|dừng(?:\s+lại)?|bỏ qua\s+nháp|cancel)(?:\s+(?:đi|nhé|nha|ạ))?',
        lower.rstrip('.!?'),
    ):
        return {'action': 'cancel'}
    for pattern, field in [(r'(?:khách hàng|khách)(?:(?:\s+là)?\s*:|\s+là|\s+)\s*(.+)', 'customer_query'), (r'sản phẩm(?: là|:)?\s+(.+)', 'product_query')]:
        match = re.fullmatch(pattern, text, re.I)
        if match:
            _val = match[1].strip(' :,-.')
            if field == 'customer_query':
                _m_tail_q = re.search(
                    r',\s*(?:số\s+lượng|so\s+luong|sl)(?:\s+là|\s*:)?\s*(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản\s+phẩm))?$',
                    _val, re.I,
                )
                _cust_check = _val[:_m_tail_q.start()].strip(' :,-.') if _m_tail_q else _val
                if _cust_check and _cust_check.count(',') <= 1 and not re.search(r'[;\n]|\s(?:và|hay|không)\s|\b(?:bảng\s*giá|điều\s+khoản|thanh\s+toán|hết\s+hạn|đơn\s+giá|thuế|sản\s+phẩm|ID)\b', _cust_check, re.I):
                    if _m_tail_q:
                        _tq = parse_positive_int_quantity(_m_tail_q.group(1))
                        if _tq is None:
                            return {'action': 'invalid_quantity', 'customer_query': _cust_check, 'name': _m_tail_q.group(1)}
                        return {'action': 'update', 'customer_query': _cust_check, 'quantity': _tq}
                    return {'action': 'update', 'customer_query': _cust_check}
            elif not re.search(r'[;\n]|\b(?:khách\s+hàng|bảng\s*giá|điều\s+khoản|thanh\s+toán|hết\s+hạn|đơn\s+giá|thuế|số\s+lượng|ID)\b', _val, re.I) and (',' not in _val or re.search(r'^\s*sản\s+phẩm\s*:', text, re.I)):
                return {'action': 'update', field: _val}
    # Only explicit "id <number>" may select by internal Odoo ID; bare numbers are strictly ordinals.
    match = re.fullmatch(r'(?:(?:chọn|lấy)(?: khách hàng| sản phẩm| bảng giá)?\s+)?id\s*(\d+)', lower)
    if match and selection:
        selected = int(match[1])
        if time.time() - selection.get('at', 0) <= 1800 and selected in selection.get('ids', []):
            return {'action': 'update', 'selected_id': selected}
        return {'action': 'invalid_selection'}
    match = re.fullmatch(r'(?:sản phẩm(?: là|:)?\s+)?(.+?)\s+(?:số lượng|sl|lấy|lay)(?: là|:)?\s+(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)(?:\s*(?:cái|chiếc|bộ|hộp|sản phẩm))?(?:\s+(?:nhé|nha|ạ|thôi|luôn))?',
        text,
        re.I,
    )
    if match and not re.search(r'[,;\n]|\bID\b', match[1], re.I):
        prod_name = match[1].strip(' :,-')
        if prod_name and not re.search(r'\b(?:không|đừng|chưa)\b', prod_name, re.I):
            qty_val = parse_positive_int_quantity(match[2])
            _draft_lines_now = draft.get('quotation_data', {}).get('lines') or []
            if len(_draft_lines_now) > 1:
                _p_norm = _plain(prod_name)
                _tok_re = re.compile(rf'(?<![a-z0-9]){re.escape(_p_norm)}(?![a-z0-9])')
                _m_idxs = [
                    _i for _i, _ln in enumerate(_draft_lines_now, 1)
                    if _plain(hints.get(f'product_label_{_i}') or hints.get(f'product_query_{_i}') or '')
                    and (_p_norm == _plain(hints.get(f'product_label_{_i}') or hints.get(f'product_query_{_i}') or '')
                         or _tok_re.search(_plain(hints.get(f'product_label_{_i}') or hints.get(f'product_query_{_i}') or '')))
                ]
                if len(_m_idxs) == 1:
                    if qty_val is None:
                        return {'action': 'invalid_quantity', 'line_index': _m_idxs[0], 'line_index_explicit': True, 'product_query': prod_name, 'name': match[2]}
                    return {'action': 'update', 'line_index': _m_idxs[0], 'line_index_explicit': True, 'quantity': qty_val}
            elif qty_val is None:
                return {'action': 'invalid_quantity', 'product_query': prod_name, 'name': match[2]}
            else:
                return {'action': 'update', 'product_query': prod_name, 'quantity': qty_val}
    match = re.fullmatch(r'số lượng(?: là|:)?\s+(-?\d+(?:[.,]\d+)*|một|hai|ba|bốn|năm|sáu|bảy|tám|chín|mười)', lower)
    if not match and re.fullmatch(r'-?\d+(?:[.,]\d+)*', lower):
        lines = draft.get('quotation_data', {}).get('lines', [])
        if len(lines) == 1 and lines[0].get('product_id') and 'quantity' not in lines[0]:
            match = re.fullmatch(r'(-?\d+(?:[.,]\d+)*)', lower)
    if match:
        qty_val = parse_positive_int_quantity(match[1])
        if qty_val is None:
            return {'action': 'invalid_quantity', 'name': match[1]}
        _ml_lines = draft.get('quotation_data', {}).get('lines') or []
        _ref_li = _active_reference_line(draft) if len(_ml_lines) > 1 else None
        if _ref_li is not None:
            return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'quantity': qty_val}
        if (
            len(_ml_lines) > 1
            and not hints.get('pending_invalid_quantities')
            and not hints.get('pending_price_input')
            and sum(1 for _l in _ml_lines if 'quantity' not in _l) != 1
        ):
            return {'action': 'ambiguous_qty_line', 'quantity': qty_val}
        return {'action': 'update', 'quantity': qty_val}
    # P0-01/02: Check bare unit price & explicit line unit price BEFORE named product price,
    # so "Đơn giá 200000 đồng" or "Đơn giá -50000" is never split into product + partial digits.
    draft_lines = draft.get('quotation_data', {}).get('lines') or []
    _price_token = r'([+-]?\d+(?:[.,]\d+)*(?:\s*(?:triệu|tr|tỷ|nghìn|ngàn|k))?(?:\s*(?:đồng|đ|vnd))?)'
    m_bare_price = re.fullmatch(
        r'(?:đổi\s+|sửa\s+|cập\s+nhật\s+)?(?:đơn\s+giá|giá(?:\s+mới)?)(?:\s+(?:là|thành)|:\s*|\s+)' + _price_token,
        text,
        re.I,
    )
    if m_bare_price:
        raw_price = m_bare_price.group(1).strip()
        price_val = parse_price_vnd(raw_price)
        if price_val is None:
            return {'action': 'invalid_price', 'name': raw_price}
        if len(draft_lines) > 1:
            _ref_li = _active_reference_line(draft)
            if _ref_li is not None:
                return {'action': 'update', 'line_index': _ref_li, 'line_index_explicit': True, 'price_unit': price_val, 'price_confirmed': True}
            return {'action': 'ambiguous_price_line', 'price_unit': price_val, 'price_confirmed': True}
        return {'action': 'update', 'price_unit': price_val, 'price_confirmed': True}
    m_explicit_line_price = re.fullmatch(
        r'(?:đổi\s+|sửa\s+|cập\s+nhật\s+)?(?:đơn\s+giá|giá)\s+dòng\s+(-?\d+)\s*(?:thành\s+|là\s+|:\s*)?' + _price_token,
        text,
        re.I,
    )
    if m_explicit_line_price:
        idx_val = int(m_explicit_line_price.group(1))
        raw_price = m_explicit_line_price.group(2).strip()
        price_val = parse_price_vnd(raw_price)
        if price_val is None:
            return {'action': 'invalid_price', 'name': raw_price}
        if idx_val < 1 or (draft_lines and idx_val > len(draft_lines)):
            return {'action': 'ambiguous_price_line', 'line_index': max(1, idx_val), 'price_unit': price_val, 'price_confirmed': True}
        return {'action': 'update', 'line_index': idx_val, 'line_index_explicit': True, 'price_unit': price_val, 'price_confirmed': True}
    # Named unit price: require prod_hint to contain a letter (never pure digits/minus sign).
    m_price = re.fullmatch(
        r'(?:đổi\s+|sửa\s+|cập\s+nhật\s+)?(?:đơn\s+giá|giá)\s+(?:là\s*:?\s*)?(.+?)\s+(?:thành\s+|là\s+|:\s*)?' + _price_token,
        text,
        re.I,
    )
    if m_price:
        prod_hint = re.sub(r'^(?:của|cho)\s+', '', m_price.group(1).strip(' :,-'), flags=re.I).strip()
        raw_price = m_price.group(2).strip()
        if re.search(r'[a-zA-ZÀ-ỹ]', prod_hint) and _plain(prod_hint) not in {
            'khoang', 'tam', 'uoc', 'gan', 'hon', 'duoi', 'chung', 'tu', 'den', 'toi da', 'toi thieu',
            'ban', 'niem yet', 'cu', 'moi', 'nay', 'do', 'kia', 'bao nhieu',
        }:
            price_val = parse_price_vnd(raw_price)
            if price_val is None:
                return {'action': 'invalid_price', 'product_query': prod_hint, 'name': raw_price}
            q_norm = _plain(prod_hint)
            if not draft_lines:
                return {'action': 'update', 'product_query': prod_hint, 'price_unit': price_val, 'price_confirmed': True}
            # Match strictly by exact name or full alphanumeric token boundary so "X2" never hits "X200".
            exact_indices = []
            token_indices = []
            token_re = re.compile(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])')
            for idx, _ln in enumerate(draft_lines, 1):
                lbl = _plain(hints.get(f'product_label_{idx}') or hints.get(f'product_query_{idx}') or '')
                if not lbl:
                    continue
                if q_norm == lbl:
                    exact_indices.append(idx)
                elif token_re.search(lbl):
                    token_indices.append(idx)
            matched_indices = exact_indices if exact_indices else token_indices
            if len(matched_indices) == 1:
                return {
                    'action': 'update',
                    'line_index': matched_indices[0],
                    'line_index_explicit': True,
                    'price_unit': price_val,
                    'price_confirmed': True,
                }
            if len(matched_indices) > 1:
                return {'action': 'ambiguous_price_line', 'product_query': prod_hint, 'price_unit': price_val, 'price_confirmed': True}
            return {'action': 'unknown_price_product', 'product_query': prod_hint, 'price_unit': price_val}
    m_bare_invalid = re.fullmatch(r'(?:đổi\s+|sửa\s+|cập\s+nhật\s+)?đơn\s+giá(?:\s+(?:là|thành)|:\s*|\s+)(\S.*)', text, re.I)
    if m_bare_invalid and re.match(r'^[+-]?\d', m_bare_invalid.group(1).strip()):
        return {'action': 'invalid_price', 'name': m_bare_invalid.group(1).strip()}
    match = re.fullmatch(r'(?:giao sau |thời gian giao hàng(?: là)? |nhập(?: là)? )(\d+) ngày', lower)
    if match:
        return {'action': 'update', 'customer_lead': float(match[1])}
    parsed_date = _parse_date_clause(text)
    if parsed_date and (
        re.search(r'hết hạn|het han|hiệu lực|hieu luc', lower)
        or not draft.get('quotation_data', {}).get('validity_date')
    ):
        return {'action': 'update', 'validity_date': parsed_date}
    term_val, term_rest = _extract_payment_term_phrase(text, draft)
    if term_val:
        if not term_rest:
            return {'action': 'update', 'payment_term_query': term_val}
        sub_update = interpret(term_rest, draft, session)
        if sub_update and sub_update.get('action') == 'update' and 'payment_term_query' not in sub_update:
            return {**sub_update, 'payment_term_query': term_val}
    if '\n' in text:
        return None
    clauses = [part.strip() for part in re.split(r'[,;]|\s+và\s+', lower)]
    facts = {}
    for clause in clauses:
        if re.fullmatch(r'(?:xác nhận )?(?:không thuế|không áp dụng thuế|không tính thuế)', clause):
            facts['tax_ids'] = []
            _ref_li = _active_reference_line(draft) if len(draft.get('quotation_data', {}).get('lines') or []) > 1 else None
            if _ref_li is not None:
                facts['line_index'] = _ref_li
                facts['line_index_explicit'] = True
        elif re.fullmatch(r'(?:sử dụng|dùng|lấy|áp dụng)(?: giá bán)?(?: giá)?(?: đang)? niêm yết(?: trên odoo)?(?: đi)?', clause):
            facts['use_catalog_price'] = True
        else:
            break
    else:
        return {'action': 'update', **facts} if facts else None
    parts = re.split(r'[,;]|\s+và\s+', text, flags=re.I)
    if len(parts) > 1:
        combined = {}
        for part in parts:
            update = interpret(part, draft, session)
            if not update or update.get('action') != 'update':
                return None
            for field, value in update.items():
                if field != 'action':
                    if field in combined and combined[field] != value:
                        return None
                    combined[field] = value
        return {'action': 'update', **combined}
    history = session.get('history') or []
    last_question = next((row.get('content', '') for row in reversed(history) if row.get('role') == 'assistant'), '').casefold()
    # Bare names are lookup queries only, never selected Odoo records.
    if not selection and re.fullmatch(r'[^\W_][\w\s\-\'’]{1,150}', text) and not re.search(r'\b(?:không|có|hủy|tạo|lập|xem|báo|ngày|giá|thuế|sao|gì|đâu|đồng ý|xác nhận|bỏ qua)\b', lower):
        data, hints = draft.get('quotation_data', {}), draft.get('quotation_hints', {})
        if not data.get('partner_id') and not hints.get('customer_query') and 'tên khách hàng' in last_question:
            return {'action': 'update', 'customer_query': text}
        lines = data.get('lines') or []
        needs_product = (not lines) or (len(lines) == 1 and not lines[0].get('product_id'))
        if (
            data.get('partner_id')
            and needs_product
            and not re.match(r'^\d+\s+', lower)
            and 'số lượng' not in lower
            and 'so luong' not in lower
            and any(phrase in last_question for phrase in ('tên sản phẩm', 'sản phẩm nào', 'tên hoặc mã sản phẩm'))
        ):
            return {'action': 'update', 'product_query': text}
    return None
