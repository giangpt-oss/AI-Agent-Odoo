"""Conservative interpretation of explicit quote facts, independent of AI quota.

Only complete, unambiguous utterances match. Persistence, reference authorization,
preview and confirmation remain in their existing application boundaries.
"""
import re
import time
import unicodedata
from datetime import date


def _plain(text):
    """Normalize Vietnamese intent words without changing the facts sent to the extractor."""
    text = unicodedata.normalize('NFD', text.casefold().replace('đ', 'd'))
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
            quantity = float(product_match[3].replace(',', '.'))
            if quantity <= 0:
                return None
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


def _extract_payment_term_phrase(text: str, draft: dict) -> tuple[str | None, str]:
    """Extract canonical Vietnamese/English payment term (accent/case/spacing tolerant) and return (term, remaining_text)."""
    norm, offsets = _normalized_with_map(text)
    prefix = r'(?:(?:dieu\s+khoan(?:\s+thanh\s+toan)?|dktt|phuong\s+thuc(?:\s+thanh\s+toan)?)(?:\s+la|\s*:)?\s*)?'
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
        r'\s*(?:(?:đổi|sửa|chọn|lấy|dùng|áp dụng)\s+)?(?:bảng giá|bang gia)\s*(?:(?:là|sang|thành)\s*|[:：]\s*)?(.+?)\s*',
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
    candidate = re.sub(r'\s+(?:đấy|ấy|nhé|ạ|đi)$', '', candidate, flags=re.I).strip(' .,!')
    normalized = _plain(candidate)
    if not candidate or len(candidate) > 150:
        return None
    if not explicit and (re.search(r'\d', normalized) and not re.search(r'\b(?:vnd|usd|eur)\b', normalized)
                         or re.search(r'\b(?:khach hang|san pham|so luong|thanh toan|het han|hieu luc|bao gia)\b', normalized)):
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
    hints = draft.get('quotation_hints') or {}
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
        candidate = (session.get('last_read') or {}).get('business_candidates_' + selection.get('kind', '')) or {}
        numbered = re.fullmatch(r'(?:(?:chọn|lấy)\s+)?(?:số\s*)?(\d+)', lower)
        if numbered:
            number = int(numbered[1])
            displayed_ids = selection.get('ids') or []
            if 1 <= number <= len(displayed_ids):
                return {'action': 'update', 'selected_id': displayed_ids[number - 1]}
        requested = re.sub(r'^(?:chọn|lấy)\s+', '', text, flags=re.I).strip()
        req_plain = _plain(requested)
        matches = [row['id'] for row in candidate.get('data', {}).get('items', [])
                   if row.get('id') in selection.get('ids', [])
                   and req_plain in {_plain(str(row.get('display_name') or '')), _plain(str(row.get('name') or ''))}]
        if len(matches) == 1:
            return {'action': 'update', 'selected_id': matches[0]}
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
    for pattern, field in [(r'(?:khách hàng|khách)(?: là|:)?\s+(.+)', 'customer_query'), (r'sản phẩm(?: là|:)?\s+(.+)', 'product_query')]:
        match = re.fullmatch(pattern, text, re.I)
        if match and not re.search(r'[,;\n]|\s(?:và|hay|số lượng|không)\s|\bID\b', match[1], re.I):
            return {'action': 'update', field: match[1].strip()}
    match = re.fullmatch(r'(?:(?:chọn|lấy)(?: khách hàng| sản phẩm)?\s+)?(?:id\s*)?(\d+)', lower)
    if match and selection:
        selected = int(match[1])
        if time.time() - selection.get('at', 0) <= 1800 and selected in selection.get('ids', []):
            return {'action': 'update', 'selected_id': selected}
        return None
    match = re.fullmatch(
        r'(?:sản phẩm(?: là|:)?\s+)?(.+?)\s+số lượng(?: là|:)?\s+(\d+(?:[.,]\d+)?|một|hai|ba)',
        text,
        re.I,
    )
    if match and not re.search(r'[,;\n]|\bID\b', match[1], re.I) and len(draft.get('quotation_data', {}).get('lines', [])) <= 1:
        prod_name = match[1].strip(' :,-')
        qty_str = {'một': '1', 'hai': '2', 'ba': '3'}.get(match[2].casefold(), match[2])
        qty_val = float(qty_str.replace(',', '.'))
        if prod_name and qty_val > 0 and not re.search(r'\b(?:không|đừng|chưa)\b', prod_name, re.I):
            return {'action': 'update', 'product_query': prod_name, 'quantity': qty_val}
    match = re.fullmatch(r'số lượng(?: là|:)?\s+(\d+(?:[.,]\d+)?|một|hai|ba)', lower)
    if not match and re.fullmatch(r'\d+(?:[.,]\d+)?', lower):
        lines = draft.get('quotation_data', {}).get('lines', [])
        if len(lines) == 1 and lines[0].get('product_id') and 'quantity' not in lines[0]:
            match = re.fullmatch(r'(\d+(?:[.,]\d+)?)', lower)
    if match:
        number = {'một': '1', 'hai': '2', 'ba': '3'}.get(match[1], match[1])
        value = float(number.replace(',', '.'))
        return {'action': 'update', 'quantity': value} if value > 0 else None
    match = re.fullmatch(r'đơn giá(?: là|:)?\s+(\d+(?:\.\d{3})*|\d+)(?: đồng| đ| vnd)?', lower)
    if match:
        return {'action': 'update', 'price_unit': float(match[1].replace('.', '')), 'price_confirmed': True}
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
    clauses = [part.strip() for part in re.split(r'[,;]|\s+và\s+', lower)]
    facts = {}
    for clause in clauses:
        if re.fullmatch(r'(?:xác nhận )?(?:không thuế|không áp dụng thuế|không tính thuế)', clause):
            facts['tax_ids'] = []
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
