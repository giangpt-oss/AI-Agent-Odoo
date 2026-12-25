"""Conservative Vietnamese quotation facts when the semantic provider is unavailable.

Only field labels and quantities are normalized. Names are sliced from the original
utterance so accents, punctuation and product codes survive Odoo lookup.
"""
import re
import time
import unicodedata
from datetime import date, timedelta

from app.business.quote_local import requests_fresh_quote


NUMBER_WORDS = {'mot': 1, 'hai': 2, 'ba': 3, 'bon': 4, 'nam': 5,
                'sau': 6, 'bay': 7, 'tam': 8, 'chin': 9, 'muoi': 10}
UNITS = r'(?:cai|chiec|bo|hop|san pham)'
ACTION = r'(?:tao|lap|len|soan)'
POLITE = r'(?:giup|cho|em|minh|toi|anh|chi|nhe|a|voi|mot|1|moi)'


def plain(text):
    normalized = unicodedata.normalize('NFD', text.casefold().replace('đ', 'd'))
    return ''.join(c for c in normalized if unicodedata.category(c) != 'Mn')


def normalized_with_map(text):
    """Return normalized characters and offsets into the original text."""
    result, offsets = [], []
    for index, char in enumerate(text):
        for normalized in plain(char):
            result.append(normalized)
            offsets.append(index)
    return ''.join(result), offsets


def original_slice(text, offsets, start, end):
    return text[offsets[start]:offsets[end - 1] + 1].strip(' ,;.!?') if end > start else ''


def pending_field(session, draft=None):
    if (draft or {}).get('quotation_hints', {}).get('unclassified_product_candidate'):
        return 'product_candidate_confirmation'
    selection = (draft or {}).get('quotation_hints', {}).get('selection') or {}
    if selection.get('kind') and time.time() - selection.get('at', 0) <= 1800:
        return selection['kind']
    if (draft or {}).get('quotation_hints', {}).get('product_query_1_needs_confirmation'):
        return 'product'
    last = next((str(row.get('content') or '') for row in reversed((session or {}).get('history') or [])
                 if row.get('role') == 'assistant'), '')
    last = plain(last)
    matched = [field for phrase, field in (
        ('dieu khoan thanh toan', 'payment_term'), ('het han', 'validity_date'),
        ('bang gia', 'pricelist'), ('khach', 'customer'),
        ('san pham', 'product')) if phrase in last]
    return matched[0] if len(matched) == 1 else None


_CUSTOMER_FIELD_BOUNDARY_RE = re.compile(
    r',\s*(?=(?:so\s+luong|sl|bang\s*gia|bg|dieu\s+khoan|dktt|thanh\s+toan|tra\s+tien|'
    r'het\s+han|ngay\s+het\s+han|hieu\s+luc|co\s+hieu\s+luc|don\s+gia|gia\b|thue\b|'
    r'san\s+pham|sp\b|hang\s+hoa|mat\s+hang|giao\s+hang|ghi\s+chu|xuat\s+hoa\s+don)\b)',
    re.I,
)


def _split_customer_and_tail(raw_text: str) -> tuple[str, str]:
    """Keep '<org>, <contact>' intact while splitting off trailing quote field clauses."""
    norm, offsets = normalized_with_map(raw_text)
    m = _CUSTOMER_FIELD_BOUNDARY_RE.search(norm)
    if m:
        cust = raw_text[:offsets[m.start()]].strip(' ,;.!?')
        tail = raw_text[offsets[m.start()] + 1:].strip(' ,;.!?')
        return cust, tail
    return raw_text.strip(' ,;.!?'), ''


def explicit_customer_name(text):
    normalized, offsets = normalized_with_map(text)
    match = re.search(r'\b(?:ten khach hang|khach hang|khach)(?:\s+la)?\s*:\s*([^;\n]+)', normalized)
    if not match:
        return None
    raw_val = original_slice(text, offsets, *match.span(1)).strip()
    value, _tail = _split_customer_and_tail(raw_val)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'", '“', '”'):
        value = value[1:-1].strip()
    return value or None


def non_creation_intent(text):
    """Conservative fallback for requests that must never create a quotation."""
    normalized, offsets = normalized_with_map(text.strip())
    if not re.search(r'\bbao gia\b', normalized):
        return None
    if re.search(r'\b(?:dung|khong|chua|cam)\s+(?:\w+\s+){0,3}(?:tao|lap|len|soan)\b', normalized):
        return 'decline', None
    if re.search(r'\b(?:cach|huong dan|lam sao|the nao|quy trinh)\b', normalized):
        return 'help', None
    if re.search(r'\b(?:tim|tra cuu|liet ke|kiem tra|xem)\s+(?:\w+\s+){0,3}bao gia\b', normalized):
        match = re.search(r'\b(?:cua|cho)\s+(.+?)[.!?]*$', normalized)
        return 'lookup', original_slice(text.strip(), offsets, *match.span(1)) if match else None
    return None


def bare_customer_name(text, pending=None):
    """Accept a literal answer to the customer question or a clear proper name."""
    value = text.strip(' \t\r\n,;.!?')
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'", '“', '”'):
        value = value[1:-1].strip()
    normalized = plain(value)
    if not value or len(value) > 200 or re.search(r'\bbao gia\b', normalized):
        return None
    if normalized in {'mac dinh', 'benh vien', 'thuong mai', 'co', 'khong'}:
        return None
    if pending == 'customer':
        return value
    if re.search(r'\d', normalized):
        return None
    words = value.split()
    if len(words) >= 3 and len([word for word in words if word[:1].isupper()]) >= 2:
        return value
    return None


def numeric_customer_artifact(draft):
    """A saved, unverified product line came from splitting the customer row."""
    hints = draft.get('quotation_hints') or {}
    match = re.fullmatch(r'(\d+)\s+(.+)', str(hints.get('customer_query') or ''))
    lines = (draft.get('quotation_data') or {}).get('lines') or []
    if not match or not lines or lines[0].get('product_id'):
        return False
    tail = plain(match[2]).strip()
    product = plain(str(hints.get('product_query_1') or '')).strip()
    return (lines[0].get('quantity') == int(match[1])
            and product in {tail, re.sub(r'^(?:va)\s+', '', tail)})


def _quantity(token):
    from app.business.quote_schema import parse_positive_int_quantity
    return parse_positive_int_quantity(token)


def _product_lines(clause):
    norm, offsets = normalized_with_map(clause)
    if re.fullmatch(r'\s*\d+\s+(?:ngay|days?)\s*', norm.strip()):
        return []
    if re.search(r'\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b', norm):
        return []
    amount = r'(?:\d+|' + '|'.join(NUMBER_WORDS) + r')'
    match_trailing = re.fullmatch(
        r'(?:san pham\s*:?\s*)?(.+?)\s*(?:[,;-]\s*)?(?:lấy|lay|số lượng|so luong|sl)\s*:?\s*('
        + amount + r')(?:\s+' + UNITS + r')?(?:\s+nhé|\s+nhe|\s+ạ|\s+a)?',
        norm,
    )
    if match_trailing:
        product = original_slice(clause, offsets, *match_trailing.span(1)).strip(' :,-')
        if (
            product
            and re.search(r'[a-z0-9]', plain(product))
            and plain(product) not in {'khong', 'dung', 'chua'}
            and not re.search(r'\b(?:ngay|han|thanh toan|bang gia|bao gia)\b', plain(product))
        ):
            return [(product, _quantity(match_trailing.group(2)))]
    starts = list(re.finditer(r'\b' + amount + r'\b\s*(?:' + UNITS + r'\b\s*)?', norm))
    result = []
    if starts:
        for index, match in enumerate(starts):
            tok_raw = match.group().split()[0]
            orig_tok = original_slice(clause, offsets, match.start(), match.start() + len(tok_raw))
            has_unit = bool(re.search(r'\b' + UNITS + r'\b', match.group()))
            # Never confuse Vietnamese 'Nam' (South / proper name) with 'năm' (5) when no unit follows.
            if tok_raw == 'nam' and orig_tok.casefold() == 'nam' and not has_unit:
                continue
            # Require 'mot'/'1' etc. to actually behave as a leading count, not a capitalized name word.
            end = starts[index + 1].start() if index + 1 < len(starts) else len(norm)
            product = original_slice(clause, offsets, match.end(), end)
            product = re.sub(r'\s+(?:và|va)\s*$', '', product, flags=re.I).strip()
            p_plain = plain(product)
            if (
                product
                and re.search(r'[a-z0-9]', p_plain)
                and p_plain not in {'nhe', 'a', 'di', 'voi'}
                and not re.search(r'\b(?:ngay|han|thanh toan|gia|bao gia)\b', p_plain)
            ):
                result.append((product, _quantity(match.group().split()[0])))
    if result:
        return result
    return []


def _multiline_facts(clauses, draft, facts):
    """Keep independent labelled facts and product/quantity rows when the model fails."""
    if len(clauses) < 3:
        return
    free_rows = []
    product_rows = []
    waiting_product = None
    # A standalone quantity line already identifies its preceding product row.
    # A different unlabelled row beginning with digits may be a customer name;
    # never split that number into a product quantity just because it is first.
    paired_products = {index - 1 for index, row in enumerate(clauses) if index > 0
                       and re.fullmatch(r'(?:so luong|sl)\s*:?\s*-?\d+(?:[.,]\d+)*', plain(row).strip())}
    numeric_customer_rows = [index for index, row in enumerate(clauses)
                             if paired_products and index not in paired_products
                             and re.match(r'^\d+\s+\S', row)
                             and not re.match(r'^\d+\s*[.)-]\s+', row)
                             and not re.fullmatch(r'\d+\s+ngay', plain(row).strip())
                             and not re.fullmatch(r'\d{1,2}[/-]\d{1,2}[/-]\d{4}', row.strip())]
    customer_row = numeric_customer_rows[0] if len(numeric_customer_rows) == 1 else None
    for index, row in enumerate(clauses):
        if index == customer_row:
            free_rows.append(row.strip())
            continue
        norm = plain(row).strip()
        if requests_fresh_quote(row) and not re.search(r'\b(?:cho|khach|san pham)\b', norm):
            continue  # A standalone creation request is not a customer name.
        if re.fullmatch(r'(?:ngay\s+)?\d{1,2}[/-]\d{1,2}[/-]\d{4}', norm):
            continue
        labelled_price = re.fullmatch(r'bang gia\s*(?::|la\s+)?\s*(.+)', norm)
        if labelled_price:
            normalized, offsets = normalized_with_map(row)
            facts.setdefault('pricelist_query', original_slice(row, offsets, *labelled_price.span(1)))
            continue
        if re.fullmatch(r'(?:mac dinh|thuong mai|benh vien|default)(?:\s*\([a-z]{3}\))?', norm):
            facts.setdefault('pricelist_query', row.strip())
            continue
        term = re.fullmatch(r'(\d+)\s+ngay', norm)
        if term and (facts.get('validity_date') or (draft.get('quotation_data') or {}).get('validity_date')):
            facts.setdefault('payment_term_query', f'{term[1]} ngày')
            continue
        if re.match(r'^(?:khach hang|ten khach hang|khach)\s*:', norm):
            continue  # explicit_customer_name already preserves the original text
        if re.match(r'^(?:(?:ngay\s+)?het han|dieu khoan|thanh toan|tra tien|hieu luc)\b', norm):
            continue
        labelled_product = re.fullmatch(r'(?:san pham|hang hoa)\s*:\s*(.+)', norm)
        if labelled_product:
            waiting_product = row.split(':', 1)[1].strip()
            continue
        blank_quantity = re.fullmatch(r'(?:so luong|sl)\s*:?\s*', norm)
        if blank_quantity:
            if not waiting_product and free_rows and (
                facts.get('customer_query') or len(free_rows) >= 2
            ):
                waiting_product = free_rows.pop()
            if waiting_product:
                product_rows.append((waiting_product, None))
                waiting_product = None
            continue
        quantity = re.fullmatch(r'(?:so luong|sl)\s*:?\s*(-?\d+(?:[.,]\d+)*)', norm)
        if quantity:
            qval = _quantity(quantity[1])
            if qval is None:
                prod_for_bad = waiting_product or (free_rows.pop() if free_rows else None)
                facts.setdefault('invalid_quantities', []).append({'raw': quantity[1], 'product_query': prod_for_bad})
                waiting_product = None
                continue
            if waiting_product:
                product_rows.append((waiting_product, qval))
                waiting_product = None
            elif free_rows:
                product_rows.append((free_rows.pop(), qval))
            continue
        # Handle bare numeric row (e.g. '1,5', '0', '-2') immediately following a product row
        if re.fullmatch(r'-?\d+(?:[.,]\d+)*', norm) and (waiting_product or len(free_rows) >= 2):
            qval = _quantity(norm)
            if qval is None:
                prod_for_bad = waiting_product or free_rows.pop()
                facts.setdefault('invalid_quantities', []).append({'raw': norm, 'product_query': prod_for_bad})
                waiting_product = None
                continue
            if waiting_product:
                product_rows.append((waiting_product, qval))
                waiting_product = None
            else:
                product_rows.append((free_rows.pop(), qval))
            continue
        # Handle "Product: qty" multiline rows BEFORE _product_lines so 'Ghế nhựa: 1,5' isn't parsed as qty=1
        kv_qty = re.fullmatch(r'([^:]+):\s*(-?\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?', row.strip())
        if (
            kv_qty
            and not re.search(r'\bmodel\s*$', plain(kv_qty[1]).strip())
            and not re.search(r'\b(?:khach|bang gia|ngay|het han|thanh toan|han|gia|don gia|chiet khau|so dien thoai|sdt|id|so luong|sl)\b', plain(kv_qty[1]))
        ):
            qval = _quantity(kv_qty[2])
            if qval is None:
                facts.setdefault('invalid_quantities', []).append({'raw': kv_qty[2], 'product_query': kv_qty[1].strip()})
            else:
                product_rows.append((kv_qty[1].strip(), qval))
            continue
        direct_lines = _product_lines(row)
        if direct_lines:
            product_rows.extend(direct_lines)
            waiting_product = None
            continue
        free_rows.append(row.strip())
    if waiting_product:
        product_rows.append((waiting_product, None))
    if product_rows:
        facts['line_updates'] = [
            {'line_index': index, 'product_query': name, **({'quantity': amount} if amount is not None else {})}
            for index, (name, amount) in enumerate(product_rows, 1)
        ]
    # Keep an unquantified product instead of dropping it. In a multiline
    # quote the first free row is the customer and subsequent free rows are
    # product names; quantity must be asked for explicitly later.
    known_customer = bool(
        facts.get('customer_query')
        or (draft.get('quotation_data') or {}).get('partner_id')
        or (draft.get('quotation_hints') or {}).get('customer_query')
    )
    if not product_rows and (len(free_rows) >= 2 or (known_customer and free_rows)):
        product_start = 0 if known_customer else 1
        if not known_customer and not facts.get('customer_query'):
            facts['customer_query'] = free_rows[0]
        facts['line_updates'] = [
            {'line_index': index, 'product_query': name}
            for index, name in enumerate(free_rows[product_start:], 1)
        ]
        free_rows = []
    if len(free_rows) == 1:
        candidate = free_rows[0]
        current = facts.get('customer_query')
        if not current or (
            not re.search(r'\b(?:tao|lap|len|soan)\s+(?:mot\s+|1\s+)?bao\s+gia\b', plain(candidate))
            and plain(candidate).endswith(plain(current))
        ):
            facts['customer_query'] = candidate


def _parse_date_value(norm_clause: str, *, allow_bare: bool) -> str | None:
    s = re.sub(r'\s+', ' ', norm_clause).strip()
    m_iso = re.search(r'\b(?:(?:ngay\s+)?(?:het han|hieu luc den|co hieu luc den)(?:\s+bao gia)?(?:\s+ngay)?\s*:?\s*)(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b', s)
    if not m_iso and allow_bare:
        m_iso = re.fullmatch(r'(?:ngay\s+)?(\d{4})[/-](\d{1,2})[/-](\d{1,2})(?:\s+nhe|\s+a)?', s)
    if m_iso:
        try:
            return date(int(m_iso[1]), int(m_iso[2]), int(m_iso[3])).isoformat()
        except ValueError:
            return None
    m_dmy = re.search(r'\b(?:het han|hieu luc den|co hieu luc den)(?:\s+bao gia)?(?:\s+ngay)?\s*:?\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b', s)
    if not m_dmy and allow_bare:
        m_dmy = re.fullmatch(r'(?:ngay\s+)?(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})(?:\s+nhe|\s+a)?', s)
    if m_dmy:
        year = int(m_dmy[3])
        if year < 100:
            year += 2000
        try:
            return date(year, int(m_dmy[2]), int(m_dmy[1])).isoformat()
        except ValueError:
            return None
    return None


def _extract_multiline_anchored(original: str, draft: dict, today=None) -> dict | None:
    """Parse multiline quotation messages preserving line boundaries and internal commas
    inside customer names (e.g. '<org>, <contact>') and product names (e.g. '..., Model: SY-HR03E').
    """
    from app.business.quote_local import _extract_payment_term_phrase

    if '\n' not in original:
        return None
    raw_lines = [line.strip() for line in re.split(r'\r?\n', original) if line.strip()]
    if len(raw_lines) < 2:
        return None

    # Strip optional standalone creation header line or "Tạo báo giá cho <customer>" prefix.
    lines_clean: list[str] = []
    replace_customer: str | None = None
    for idx, line in enumerate(raw_lines):
        norm_l, off_l = normalized_with_map(line)
        norm_l_flat = re.sub(r'\s+', ' ', norm_l).strip()
        if idx == 0 and requests_fresh_quote(line):
            m_lead_cho = re.match(r'^(?:' + ACTION + r'\s+)?(?:' + POLITE + r'\s+)*bao\s+gia\s+cho\s+(.+)$', norm_l)
            if m_lead_cho:
                rest = original_slice(line, off_l, *m_lead_cho.span(1)).strip()
                if rest:
                    lines_clean.append(rest)
                continue
            if re.fullmatch(r'(?:' + ACTION + r'\s+)?(?:' + POLITE + r'\s+)*(?:mot\s+|1\s+)?bao\s+gia(?:\s+moi)?(?:\s*:)?', norm_l_flat):
                continue
        if idx == 0:
            m_rep = re.fullmatch(
                r'(?:đổi|doi|sửa|sua|chuyển|chuyen|thay)\s+(?:khách\s+hàng|khach\s+hang|khách|khach)(?:\s+từ\s+.+?)?\s+(?:thành|thanh|sang|lên|len|là|la)\s+(.+?)(?:\s+(?:nhé|nha|ạ|đi))?',
                line, re.I,
            )
            if m_rep:
                replace_customer = m_rep.group(1).strip(' :,-.')
                continue
        lines_clean.append(line)

    if not lines_clean:
        return None

    # Pass 1: recognize date, pricelist, explicit labels, quantities, and tax skips per line.
    tags: list[tuple[str, object]] = []
    has_date_anywhere = False
    for line in lines_clean:
        norm_l = re.sub(r'\s+', ' ', plain(line)).strip()
        if re.fullmatch(r'(?:thue\s*(?:bo qua|khong tinh)|khong\s+(?:tinh\s+|ap\s+dung\s+)?thue)', norm_l):
            tags.append(('no_tax', True))
            continue
        if requests_fresh_quote(line) and not re.search(r'\b(?:cho|khach|san pham)\b', norm_l):
            tags.append(('skip', None))
            continue
        d_val = _parse_date_value(norm_l, allow_bare=True)
        if d_val:
            has_date_anywhere = True
            tags.append(('date', d_val))
            continue
        dur = re.fullmatch(r'(?:bao gia\s+)?(?:co hieu luc|het han sau)\s+(\d+)\s+ngay', norm_l)
        if dur:
            has_date_anywhere = True
            tags.append(('date', ((today or date.today()) + timedelta(days=int(dur[1]))).isoformat()))
            continue
        m_lbl_cust = re.fullmatch(r'(?:ten\s+)?(?:khach\s+hang|khach)(?:\s+la)?\s*:\s*(.+)', norm_l)
        if m_lbl_cust:
            nl, ol = normalized_with_map(line)
            ml = re.fullmatch(r'(?:ten\s+)?(?:khach\s+hang|khach)(?:\s+la)?\s*:\s*(.+)', nl)
            val = original_slice(line, ol, *ml.span(1)).strip() if ml else line.split(':', 1)[1].strip()
            tags.append(('customer', val))
            continue
        m_lbl_prod = re.fullmatch(r'(?:san\s+pham|hang\s+hoa|mat\s+hang)\s*:\s*(.+)', norm_l)
        if m_lbl_prod:
            val = line.split(':', 1)[1].strip()
            tags.append(('labelled_product', val))
            continue
        m_pl = re.fullmatch(
            r'(?:(?:dung|lay|ap dung|chon)\s+)?(?:bang\s*gia|bg|pricelist)\s*(?:la\s*|:)?\s*(.+)',
            norm_l,
        )
        if m_pl:
            cleaned_pl = re.sub(r'^(?:dùng|lấy|áp dụng|chọn)\s+', '', line, flags=re.I).strip()
            cleaned_pl = re.sub(r'^(?:bảng\s*giá|bang\s*gia|bg|pricelist)\s*(?:là\s*|:\s*|\s+)', '', cleaned_pl, flags=re.I).strip()
            tags.append(('pricelist', cleaned_pl or line))
            continue
        if re.fullmatch(
            r'(?:gia\s+(?:cho\s+)?)?(?:(?:kh|khach\s+hang)\s+)?(?:thuong\s+mai|benh\s+vien|mac\s+dinh|default|dai\s+ly|ban\s+le|ban\s+buon|si)(?:\s*\([a-z]{3}\))?',
            norm_l,
        ):
            tags.append(('pricelist', line))
            continue
        m_qty = re.fullmatch(r'(?:(?:so\s+luong|sl)\s*(?:la|:)?\s*)?(-?\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?', norm_l)
        if m_qty:
            qnum = _quantity(m_qty[1])
            if qnum is not None:
                tags.append(('quantity', qnum))
            else:
                tags.append(('invalid_quantity', m_qty[1]))
            continue
        if re.fullmatch(r'(?:so\s+luong|sl)\s*:?', norm_l):
            tags.append(('blank_quantity', None))
            continue
        tags.append(('other', line))

    # Pass 2: recognize payment terms on un-tagged lines (knowing whether a date exists anywhere).
    synth_draft = {
        **draft,
        'quotation_data': {
            **{k: v for k, v in (draft.get('quotation_data') or {}).items() if k != 'payment_term_id'},
            **({'validity_date': '2099-01-01'} if has_date_anywhere else {}),
        },
    }
    for i, (kind, val) in enumerate(tags):
        if kind != 'other':
            continue
        pt_val, pt_rest = _extract_payment_term_phrase(str(val), synth_draft)
        if pt_val and not pt_rest:
            tags[i] = ('payment_term', pt_val)

    # Pass 3: pair products with their quantities while keeping full comma-containing names intact.
    parsed: dict = {}
    if replace_customer:
        parsed['customer_query'] = replace_customer
    product_rows: list[tuple[str, object | None]] = []
    invalid_qtys: list[dict] = []
    free_customer_rows: list[str] = []
    standalone_qtys: list[int] = []
    no_tax = False
    anchor_count = 1 if replace_customer else 0

    def _split_trailing_qty_clause(text_line: str) -> tuple[str, object | None, str | None]:
        nl, ol = normalized_with_map(text_line)
        m_tq = re.fullmatch(
            r'(.+?)\s*(?:[,;-]\s*)?(?:so\s+luong|sl)\s*(?:la|:)?\s*(-?\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?(?:\s+(?:nhe|nha|a|di))?',
            nl,
        )
        if m_tq:
            p_name = original_slice(text_line, ol, *m_tq.span(1)).strip(' :,-')
            if p_name and not re.search(r'\b(?:khach|bang gia|dieu khoan|thanh toan|het han)\b', plain(p_name)):
                qv = _quantity(m_tq.group(2))
                return (p_name, qv, None) if qv is not None else (p_name, None, m_tq.group(2))
        kv = re.fullmatch(r'([^:]+):\s*(-?\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?', text_line.strip())
        if (
            kv
            and not re.search(r'\bmodel\s*$', plain(kv[1]).strip())
            and not re.search(r'\b(?:khach|bang gia|ngay|het han|thanh toan|han|gia|don gia|chiet khau|so dien thoai|sdt|id|so luong|sl)\b', plain(kv[1]))
        ):
            qv = _quantity(kv[2])
            return (kv[1].strip(), qv, None) if qv is not None else (kv[1].strip(), None, kv[2])
        return text_line, None, None

    paired_product_tags = {
        i - 1 for i, (tk, _) in enumerate(tags)
        if i > 0 and tk in ('quantity', 'invalid_quantity', 'blank_quantity') and tags[i - 1][0] in ('other', 'labelled_product')
    }
    numeric_cust_tags = [
        i for i, (tk, tv) in enumerate(tags)
        if paired_product_tags and i not in paired_product_tags and tk == 'other'
        and re.match(r'^\d+\s+\S', str(tv))
        and not re.match(r'^\d+\s*[.)-]\s+', str(tv))
    ]
    numeric_cust_idx = numeric_cust_tags[0] if len(numeric_cust_tags) == 1 else None

    idx = 0
    while idx < len(tags):
        kind, val = tags[idx]
        if kind == 'no_tax':
            no_tax = True
            idx += 1
            continue
        if kind == 'skip':
            idx += 1
            continue
        if kind == 'date':
            parsed.setdefault('validity_date', val)
            anchor_count += 1
            idx += 1
            continue
        if kind == 'pricelist':
            parsed.setdefault('pricelist_query', val)
            anchor_count += 1
            idx += 1
            continue
        if kind == 'payment_term':
            parsed.setdefault('payment_term_query', val)
            anchor_count += 1
            idx += 1
            continue
        if kind == 'customer':
            parsed.setdefault('customer_query', val)
            anchor_count += 1
            idx += 1
            continue
        if kind == 'labelled_product':
            p_text, p_qty, p_bad = _split_trailing_qty_clause(str(val))
            if p_bad is not None:
                invalid_qtys.append({'raw': p_bad, 'product_query': p_text})
                anchor_count += 1
                idx += 1
                continue
            if p_qty is None and idx + 1 < len(tags) and tags[idx + 1][0] in ('quantity', 'invalid_quantity', 'blank_quantity'):
                nxt_k, nxt_v = tags[idx + 1]
                if nxt_k == 'quantity':
                    p_qty = nxt_v
                elif nxt_k == 'invalid_quantity':
                    invalid_qtys.append({'raw': str(nxt_v), 'product_query': p_text})
                    anchor_count += 1
                    idx += 2
                    continue
                idx += 2
            else:
                idx += 1
            product_rows.append((p_text, p_qty))
            anchor_count += 1
            continue
        if kind == 'other':
            line_text = str(val)
            # A standalone unlabelled row starting with digits (e.g. '87 và PK Mô Phỏng') when another row
            # is already explicitly paired with a quantity is a customer name, never a product quantity.
            if idx == numeric_cust_idx:
                free_customer_rows.append(line_text)
                idx += 1
                continue
            # If the very next line is a quantity, treat this ENTIRE line as the product name
            # (preserving all internal commas and Model: codes untouched!).
            if idx + 1 < len(tags) and tags[idx + 1][0] in ('quantity', 'invalid_quantity', 'blank_quantity'):
                nxt_k, nxt_v = tags[idx + 1]
                if nxt_k == 'quantity':
                    product_rows.append((line_text, nxt_v))
                elif nxt_k == 'invalid_quantity':
                    invalid_qtys.append({'raw': str(nxt_v), 'product_query': line_text})
                else:
                    product_rows.append((line_text, None))
                anchor_count += 1
                idx += 2
                continue
            p_text, p_qty, p_bad = _split_trailing_qty_clause(line_text)
            if p_bad is not None:
                invalid_qtys.append({'raw': p_bad, 'product_query': p_text})
                anchor_count += 1
                idx += 1
                continue
            if p_qty is not None:
                product_rows.append((p_text, p_qty))
                anchor_count += 1
                idx += 1
                continue
            if not re.search(r'\bmodel\s*:', plain(line_text)):
                inline_lines = _product_lines(line_text)
                if inline_lines:
                    product_rows.extend(inline_lines)
                    anchor_count += 1
                    idx += 1
                    continue
            free_customer_rows.append(line_text)
            idx += 1
            continue
        if kind == 'quantity':
            standalone_qtys.append(int(val))
            idx += 1
            continue
        idx += 1

    if anchor_count < 1 and not invalid_qtys:
        return None

    if not parsed.get('customer_query'):
        if len(free_customer_rows) == 1:
            parsed['customer_query'] = free_customer_rows[0]
        elif len(free_customer_rows) >= 2 and not product_rows and not invalid_qtys:
            known_customer = bool(
                (draft.get('quotation_data') or {}).get('partner_id')
                or (draft.get('quotation_hints') or {}).get('customer_query')
            )
            saved_cust = str((draft.get('quotation_hints') or {}).get('customer_query') or '')
            if not known_customer or (saved_cust and plain(free_customer_rows[0]) == plain(saved_cust)):
                parsed['customer_query'] = free_customer_rows[0]
                product_rows = [(name, None) for name in free_customer_rows[1:]]
            else:
                product_rows = [(name, None) for name in free_customer_rows]
    if product_rows:
        parsed['line_updates'] = [
            {
                'line_index': i,
                'product_query': name,
                **({'quantity': amount} if amount is not None else {}),
                **({'tax_ids': []} if no_tax else {}),
            }
            for i, (name, amount) in enumerate(product_rows, 1)
        ]
    elif len(standalone_qtys) == 1:
        parsed['quantity'] = standalone_qtys[0]
    if invalid_qtys:
        parsed['invalid_quantities'] = invalid_qtys
    return parsed if parsed else None


def _extract_anchor_segmented(original: str, draft: dict, today=None) -> dict | None:
    """Parse single-line comma/semicolon/pipe quotation dumps while preserving internal commas
    inside customer names (e.g. '..., Trường') and product names (e.g. 'Dụng cụ..., ngón tay Model: SY-HR03E, 8').
    """
    from app.business.quote_local import _extract_payment_term_phrase

    if '\n' in original:
        return None
    # Strip optional leading creation command ("Tạo báo giá: ..." / "Tạo báo giá cho ...")
    body = original.strip()
    norm_body, body_offsets = normalized_with_map(body)
    lead = re.match(r'^(?:' + ACTION + r'\s+)?(?:' + POLITE + r'\s+)*bao\s+gia(?:\s+cho)?\s*:?\s*', norm_body)
    if lead and lead.end() < len(norm_body):
        body = body[body_offsets[lead.end()]:].strip(' ,;:|')

    # Split into raw spans separated by ',', ';', or '|'
    spans: list[tuple[int, int, str]] = []
    pos = 0
    for sep in re.finditer(r'[,;|]+', body):
        seg = body[pos:sep.start()]
        if seg.strip():
            lpad = len(seg) - len(seg.lstrip())
            rpad = len(seg) - len(seg.rstrip())
            spans.append((pos + lpad, sep.start() - rpad, seg.strip()))
        pos = sep.end()
    tail = body[pos:]
    if tail.strip():
        lpad = len(tail) - len(tail.lstrip())
        rpad = len(tail) - len(tail.rstrip())
        spans.append((pos + lpad, len(body) - rpad, tail.strip()))
    if len(spans) < 3:
        return None

    tags: list[tuple[str, object]] = []
    anchor_count = 0
    for _, _, chunk in spans:
        c_norm = re.sub(r'\s+', ' ', plain(chunk)).strip()
        # 1. Date anchor
        d_val = _parse_date_value(c_norm, allow_bare=True)
        if d_val:
            tags.append(('date', d_val))
            anchor_count += 1
            continue
        # 2. Pricelist anchor
        m_pl = re.fullmatch(
            r'(?:(?:dung|lay|ap dung|chon)\s+)?(?:bang\s*gia|bg|pricelist)\s*(?:la\s*|:)?\s*(.+)',
            c_norm,
        )
        if m_pl:
            # Keep original casing/accents of chunk (strip optional leading label colon only)
            cleaned_pl = re.sub(r'^(?:dùng|lấy|áp dụng|chọn)\s+', '', chunk, flags=re.I).strip()
            cleaned_pl = re.sub(r'^(?:bảng\s*giá|bang\s*gia|bg|pricelist)\s*:\s*', '', cleaned_pl, flags=re.I).strip()
            tags.append(('pricelist', cleaned_pl or chunk))
            anchor_count += 1
            continue
        if re.fullmatch(
            r'(?:gia\s+(?:cho\s+)?)?(?:(?:kh|khach\s+hang)\s+)?(?:thuong\s+mai|benh\s+vien|mac\s+dinh|dai\s+ly|ban\s+le|ban\s+buon|si)(?:\s*\([a-z]{3}\))?',
            c_norm,
        ):
            tags.append(('pricelist', chunk))
            anchor_count += 1
            continue
        # 3. Payment term anchor (single-chunk exact or synonym)
        pt_val, pt_rest = _extract_payment_term_phrase(chunk, {**draft, 'quotation_data': {**(draft.get('quotation_data') or {}), 'validity_date': '2099-01-01'}})
        if pt_val and not pt_rest:
            tags.append(('payment_term', pt_val))
            anchor_count += 1
            continue
        # 4. Standalone quantity anchor (bare positive integer or "SL: N" / "số lượng N")
        m_qty = re.fullmatch(r'(?:(?:so\s+luong|sl)\s*(?:la|:)?\s*)?(\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?', c_norm)
        if m_qty:
            qnum = _quantity(m_qty[1])
            if qnum is not None:
                tags.append(('quantity', qnum))
                anchor_count += 1
                continue
        tags.append(('other', chunk))

    if anchor_count < 2:
        return None

    parsed: dict = {}
    groups: list[tuple[int, int, str, object | None]] = []
    idx = 0
    while idx < len(spans):
        kind, val = tags[idx]
        if kind == 'date' and 'validity_date' not in parsed:
            parsed['validity_date'] = val
            idx += 1
            continue
        if kind == 'pricelist' and 'pricelist_query' not in parsed:
            parsed['pricelist_query'] = val
            idx += 1
            continue
        if kind == 'payment_term' and 'payment_term_query' not in parsed:
            parsed['payment_term_query'] = val
            idx += 1
            continue
        if kind == 'other':
            start_i = idx
            while idx < len(spans) and tags[idx][0] == 'other':
                idx += 1
            end_i = idx - 1
            combined_text = body[spans[start_i][0]:spans[end_i][1]].strip(' ,;:|')
            attached_qty = None
            if idx < len(spans) and tags[idx][0] == 'quantity':
                attached_qty = tags[idx][1]
                idx += 1
            groups.append((start_i, end_i, combined_text, attached_qty))
            continue
        idx += 1

    product_rows: list[tuple[str, object]] = []
    customer_candidates: list[str] = []
    _polite_only = {'nhe', 'nha', 'a', 'di', 'voi', 'nao', 'giup', 'ok', 'da', 'vang'}
    for _, _, seg_text, qty in groups:
        seg_clean = re.sub(r'^(?:tên\s+khách\s+hàng|khách\s+hàng|khách|sản\s+phẩm|hàng\s+hóa)\s*:\s*', '', seg_text, flags=re.I).strip(' .!?,;:|')
        if not seg_clean or plain(seg_clean) in _polite_only:
            continue
        if qty is not None:
            product_rows.append((seg_clean, qty))
        else:
            inline_lines = _product_lines(seg_clean)
            if inline_lines:
                product_rows.extend(inline_lines)
            else:
                customer_candidates.append(seg_clean)

    if product_rows:
        parsed['line_updates'] = [
            {'line_index': i, 'product_query': name, 'quantity': q}
            for i, (name, q) in enumerate(product_rows, 1)
        ]
    if len(customer_candidates) == 1 and customer_candidates[0]:
        parsed['customer_query'] = customer_candidates[0]
    return parsed if len(parsed) >= 2 else None


def _extract_inline_anchored(original: str, draft: dict, today=None) -> dict | None:
    """Parse continuous single-line quotation text with NO commas/punctuation (and optionally NO accents),
    using embedded inline anchors (pricelist, date, payment term, trailing quantity).
    """
    if '\n' in original:
        return None
    body = original.strip()
    norm_body, body_offsets = normalized_with_map(body)
    lead = re.match(r'^(?:' + ACTION + r'\s+)?(?:' + POLITE + r'\s+)*bao\s+gia(?:\s+cho)?\s*:?\s*', norm_body)
    if lead and lead.end() < len(norm_body):
        body = body[body_offsets[lead.end()]:].strip(' ,;:|')
    norm, offsets = normalized_with_map(body)
    if len(norm.split()) < 4:
        return None

    anchors: list[tuple[int, int, str, object]] = []

    def _overlaps(s: int, e: int) -> bool:
        return any(not (e <= a_s or s >= a_e) for a_s, a_e, _, _ in anchors)

    # 1. Pricelist inline anchor
    pl_pat = re.compile(
        r'\b(?:(?:dung|lay|ap\s+dung|chon)\s+)?'
        r'(?:(?:bang\s*gia|bg|(?<!bao\s)gia\s+cho)\s*:?\s*(?:(?:cho\s+)?(?:kh|khach\s+hang)\s+)?'
        r'(thuong\s+mai|benh\s+vien|mac\s+dinh|dai\s+ly|ban\s+le|ban\s+buon)'
        r'|(?:kh|khach\s+hang)\s+(thuong\s+mai|benh\s+vien))(?:\s*\([a-z]{3}\))?\b'
    )
    m_pl = pl_pat.search(norm)
    if m_pl:
        raw_pl = original_slice(body, offsets, m_pl.start(), m_pl.end())
        cleaned_pl = re.sub(r'^(?:dùng|lấy|áp dụng|chọn)\s+', '', raw_pl, flags=re.I).strip()
        cleaned_pl = re.sub(r'^(?:bảng\s*giá|bang\s*gia|bg)\s*:?\s*', '', cleaned_pl, flags=re.I).strip()
        anchors.append((m_pl.start(), m_pl.end(), 'pricelist', cleaned_pl or raw_pl))

    # 2. Date inline anchor (DD/MM/YYYY, DD-MM-YYYY, DD.MM.YYYY, YYYY-MM-DD, DD/MM/YY, or space-separated DD MM 20YY)
    date_pats = [
        (r'\b(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc\s+den|co\s+hieu\s+luc\s+den)(?:\s+bao\s+gia)?(?:\s+ngay)?\s*:?\s*)?(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b', 'ymd'),
        (r'\b(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc\s+den|co\s+hieu\s+luc\s+den)(?:\s+bao\s+gia)?(?:\s+ngay)?\s*:?\s*|ngay\s+)?(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b', 'dmy'),
        (r'\b(?:(?:ngay\s+)?(?:het\s+han|hieu\s+luc\s+den|co\s+hieu\s+luc\s+den)(?:\s+bao\s+gia)?(?:\s+ngay)?\s*:?\s*|ngay\s+)?([0-3]?\d)\s+([01]?\d)\s+(20\d{2})\b', 'dmy'),
    ]
    for pat_s, order_kind in date_pats:
        for m_dt in re.finditer(pat_s, norm):
            if _overlaps(m_dt.start(), m_dt.end()):
                continue
            try:
                if order_kind == 'ymd':
                    d_iso = date(int(m_dt[1]), int(m_dt[2]), int(m_dt[3])).isoformat()
                else:
                    yr = int(m_dt[3])
                    if yr < 100:
                        yr += 2000
                    d_iso = date(yr, int(m_dt[2]), int(m_dt[1])).isoformat()
            except ValueError:
                continue
            anchors.append((m_dt.start(), m_dt.end(), 'date', d_iso))
            break
        if any(k == 'date' for _, _, k, _ in anchors):
            break

    # 3. Payment term inline anchor
    pt_prefix = r'(?:(?:dieu\s+khoan(?:\s+thanh\s+toan)?|dktt|phuong\s+thuc(?:\s+thanh\s+toan)?)(?:\s+la|\s*:)?\s*)?'
    pt_pats = [
        (pt_prefix + r'(\d+\s*%\s*tra\s+ngay\s*,?\s*(?:con\s+lai(?:\s+tra)?\s+)?(?:trong\s+)?\d+\s*ngay)\b', None),
        (pt_prefix + r'(trong\s+\d+\s*ngay\s*,?\s*giam\s+\d+(?:[.,]\d+)?\s*%\s*trong\s+\d+\s*ngay)\b', None),
        (pt_prefix + r'(\d+\s*ngay\s*,?\s*vao\s+ngay\s+\d+)\b', None),
        (pt_prefix + r'(\d+\s*ngay\s+sau\s+(?:ngay\s+)?cuoi\s+thang\s+(?:ke\s+tiep|sau|toi))\b', '{days} ngày sau ngày cuối tháng kế tiếp'),
        (pt_prefix + r'(?:thanh\s+toan\s+)?(cuoi\s+thang\s+(?:ke\s+tiep|sau|toi)|het\s+thang\s+sau|end\s+of\s+(?:following|next)\s+month)\b', 'Cuối tháng kế tiếp'),
        (pt_prefix + r'(?:(?:thanh\s+toan|tra(?:\s+tien)?|tt)\s+ngay(?:\s+lap\s+tuc)?|ngay\s+lap\s+tuc|immediate(?:\s+payment)?)\b', 'Thanh toán ngay'),
        (r'\b(?:(?:dieu\s+khoan(?:\s+thanh\s+toan)?|dktt)(?:\s+la|\s*:)?\s+|(?:thanh\s+toan|tt)(?:\s+trong|\s+sau|\s+la|\s*:)?\s+|tra(?:\s+tien)?\s+(?:trong|sau)\s+|net\s+)(\d+)\s*(?:ngay|days?|d)\b', '{days} ngày'),
        (r'\bnet\s*(\d+)\b', '{days} ngày'),
    ]
    if any(k == 'date' for _, _, k, _ in anchors):
        pt_pats.append((r'\b(\d+)\s*(?:ngay|days?|d)\b', '{days} ngày'))
    for pat_s, tmpl in pt_pats:
        found_pt = False
        for m_pt in re.finditer(pat_s, norm):
            if _overlaps(m_pt.start(), m_pt.end()):
                continue
            if tmpl is None:
                val = original_slice(body, offsets, m_pt.start(1), m_pt.end(1))
            elif '{days}' in tmpl:
                dm = re.search(r'\d+', m_pt.group(1))
                val = tmpl.format(days=dm.group(0) if dm else m_pt.group(1))
            else:
                val = tmpl
            anchors.append((m_pt.start(), m_pt.end(), 'payment_term', val))
            found_pt = True
            break
        if found_pt:
            break

    if len(anchors) < 2:
        return None

    anchors.sort(key=lambda item: item[0])
    parsed: dict = {}
    for _, _, k, v in anchors:
        if k == 'date' and 'validity_date' not in parsed:
            parsed['validity_date'] = v
        elif k == 'pricelist' and 'pricelist_query' not in parsed:
            parsed['pricelist_query'] = v
        elif k == 'payment_term' and 'payment_term_query' not in parsed:
            parsed['payment_term_query'] = v

    # Collect non-anchor text gaps between anchors
    gaps: list[str] = []
    cursor = 0
    for a_s, a_e, _, _ in anchors:
        if a_s > cursor:
            seg = original_slice(body, offsets, cursor, a_s).strip(' ,;:|')
            if seg:
                gaps.append(seg)
        cursor = a_e
    if cursor < len(norm):
        seg = original_slice(body, offsets, cursor, len(norm)).strip(' ,;:|')
        if seg:
            gaps.append(seg)

    product_rows: list[tuple[str, object]] = []
    customer_candidates: list[str] = []
    _polite_only = {'nhe', 'nha', 'a', 'di', 'voi', 'nao', 'giup', 'ok', 'da', 'vang'}
    for seg in gaps:
        seg_clean = re.sub(r'^(?:tên\s+khách\s+hàng|khách\s+hàng|khách|sản\s+phẩm|hàng\s+hóa)\s*:?\s*', '', seg, flags=re.I).strip(' .!?,;:|')
        if not seg_clean or plain(seg_clean) in _polite_only:
            continue
        inline_lines = _product_lines(seg_clean)
        if inline_lines:
            product_rows.extend(inline_lines)
            continue
        # Trailing bare quantity or "sl N" / "so luong N" on a product segment
        seg_norm, seg_off = normalized_with_map(seg_clean)
        m_tail_qty = re.search(
            r'\s+(?:(?:so\s+luong|sl)\s*:?\s*)?(\d+(?:[.,]\d+)*)(?:\s+' + UNITS + r')?$',
            seg_norm,
        )
        if m_tail_qty and m_tail_qty.start() > 0:
            qnum = _quantity(m_tail_qty[1])
            prod_part = original_slice(seg_clean, seg_off, 0, m_tail_qty.start()).strip(' ,;:-')
            if prod_part and qnum is not None:
                product_rows.append((prod_part, qnum))
                continue
        customer_candidates.append(seg_clean)

    if product_rows:
        parsed['line_updates'] = [
            {'line_index': i, 'product_query': name, 'quantity': q}
            for i, (name, q) in enumerate(product_rows, 1)
        ]
    if len(customer_candidates) == 1 and customer_candidates[0]:
        parsed['customer_query'] = customer_candidates[0]
    return parsed if len(parsed) >= 2 else None


def extract(text, draft=None, session=None, today=None, strict=False):
    draft, session = draft or {}, session or {}
    original = text.strip()
    norm = plain(original)
    creating = requests_fresh_quote(original)
    # A new quotation starts from an empty parse context, even if an older
    # quotation is still saved in this Telegram session.
    active = draft.get('draft_type') == 'quotation' and not creating
    if creating:
        draft = {'draft_type': 'quotation', 'quotation_data': {'lines': []}, 'quotation_hints': {}}
    if not creating and not active:
        return None
    if re.search(r'\b(?:dung|khong|chua)\s+' + ACTION + r'\b', norm):
        return None
    if active:
        amount = r'(?:\d+|' + '|'.join(NUMBER_WORDS) + r')'
        existing_lines = (draft.get('quotation_data') or {}).get('lines') or []
        if len(existing_lines) == 1 and existing_lines[0].get('quantity'):
            cur_qty = float(existing_lines[0]['quantity'])
            rel_dec = re.search(r'\b(?:giam|bot|tru)(?:\s+(?:so luong|sl))?\s+(?:di|bot)\s+(' + amount + r')\b', norm)
            if rel_dec:
                delta = _quantity(rel_dec[1])
                if delta and cur_qty - delta > 0:
                    return {'action': 'update', 'quantity': cur_qty - delta}
            rel_inc = re.search(r'\b(?:tang|them|cong)(?:\s+(?:so luong|sl))?\s+(?:len\s+)?them\s+(' + amount + r')\b', norm)
            if rel_inc:
                delta = _quantity(rel_inc[1])
                if delta:
                    return {'action': 'update', 'quantity': cur_qty + delta}
        correction = re.search(r'\b(?:doi|sua|giam|tang)(?:\s+(?:so luong|sl))?(?:\s+tu\s+\d+)?\s+(?:len|thanh|xuong|con)\s+(' + amount + r')\b', norm)
        if correction:
            return {'action': 'update', 'quantity': _quantity(correction[1])}
        alternatives = re.findall(r'\b(?:chuyen sang|doi sang|lay lai|lay|con)\s+(' + amount + r')\b', norm)
        if alternatives and not (len(alternatives) == 1 and re.search(r'\bkhong\s+lay\b', norm)):
            return {'action': 'update', 'quantity': _quantity(alternatives[-1])}
    if active and re.fullmatch(r'\d+\s+ngay(?:\s+nhe)?', norm):
        pending = pending_field(session, draft)
        if pending == 'payment_term':
            return {'action': 'update', 'payment_term_query': f'{norm.split()[0]} ngày'}
        if pending == 'validity_date':
            return {'action': 'update', 'validity_date': ((today or date.today()) + timedelta(days=int(norm.split()[0]))).isoformat()}
        return None
    data = draft.get('quotation_data') or {}
    facts = {'action': 'start' if creating else 'update'}
    if '\n' in original:
        ml = _extract_multiline_anchored(original, draft, today=today)
        if ml:
            facts.update(ml)
            return facts
    # Single-line explicit "Sản phẩm: <full name including commas and Model: code>"
    if '\n' not in original and ';' not in original:
        _sp_norm, _sp_off = normalized_with_map(original)
        _m_sp = re.fullmatch(r'(?:san\s+pham|hang\s+hoa|mat\s+hang)(?:\s+la)?\s*:\s*(.+)', _sp_norm)
        if _m_sp:
            _sp_val = original_slice(original, _sp_off, *_m_sp.span(1)).strip()
            if _sp_val and not re.search(r'\b(?:khach\s+hang|bang\s*gia|dieu\s+khoan|thanh\s+toan|het\s+han|don\s+gia|thue|so\s+luong|sl)\b', plain(_sp_val)):
                facts['product_query'] = _sp_val
                return facts
    working_original = original
    from app.business.quote_local import _extract_payment_term_phrase
    pre_term, rest_after_term = _extract_payment_term_phrase(working_original, draft)
    if pre_term:
        facts['payment_term_query'] = pre_term
        working_original = rest_after_term
    clauses = [part.strip() for part in re.split(r'(?:[;\n]|(?<!\d),|,(?!\d))+', working_original) if part.strip()]
    lines = []
    unknown = False
    labelled_customer = explicit_customer_name(original)
    if labelled_customer:
        facts['customer_query'] = labelled_customer
        _m_lbl = re.search(r'\b(?:ten khach hang|khach hang|khach)(?:\s+la)?\s*:\s*([^;\n]+)', normalized_with_map(original)[0])
        if _m_lbl:
            _l_norm, _l_off = normalized_with_map(original)
            _l_raw = original_slice(original, _l_off, *_m_lbl.span(1))
            _, _l_tail = _split_customer_and_tail(_l_raw)
            if _l_tail:
                working_original = _l_tail
                clauses = [part.strip() for part in re.split(r'(?:[;\n]|(?<!\d),|,(?!\d))+', working_original) if part.strip()]
    elif active and '\n' not in original and ';' not in original and original.count(',') <= 1:
        hints = draft.get('quotation_hints') or {}
        last_answer = next((str(row.get('content') or '') for row in reversed(session.get('history') or [])
                            if row.get('role') == 'assistant'), '')
        customer_retry = bool(hints.get('customer_query') and
                              last_answer.startswith('Không tìm thấy ') and
                              repr(hints['customer_query']) in last_answer)
        same_customer = plain(original).strip() == plain(str(hints.get('customer_query') or '')).strip()
        artifact_correction = (numeric_customer_artifact(draft) and
                               last_answer.startswith('Không tìm thấy ') and
                               len(original.split()) >= 3 and
                               plain(original).strip() not in {'benh vien', 'thuong mai', 'mac dinh', 'default'})
        cand_cust, cand_tail = _split_customer_and_tail(original)
        is_org_contact = ',' in cand_cust and not cand_tail and not re.search(r'\d', cand_cust)
        if not cand_tail and (',' not in original or is_org_contact):
            name = bare_customer_name(cand_cust, 'customer' if customer_retry or same_customer or artifact_correction
                                      else pending_field(session, draft))
            if name:
                facts['customer_query'] = name
                return facts
    # B3a: Preserve '<org>, <contact>' in single-line 'Tạo báo giá cho ...' before splitting on commas,
    # while never absorbing product lines or trailing notes after a comma.
    if not labelled_customer and '\n' not in original and ';' not in original and ',' in original:
        _o_norm, _o_off = normalized_with_map(original)
        _m_create_cust = re.search(r'\b(?:tao|lap|len|soan)\s+(?:mot\s+|1\s+)?bao\s+gia\s+cho\s+(.+)', _o_norm)
        if _m_create_cust:
            _c_raw = original_slice(original, _o_off, *_m_create_cust.span(1))
            _c_cust, _c_tail = _split_customer_and_tail(_c_raw)
            if _c_cust.count(',') == 1:
                _org_p, _contact_p = [s.strip() for s in _c_cust.split(',', 1)]
                _cp_norm = plain(_contact_p)
                _looks_like_contact = (
                    bool(_org_p)
                    and bool(_contact_p)
                    and not re.search(r'\d', _contact_p)
                    and not _product_lines(_contact_p)
                    and not re.search(r'\b(?:va|hay|hoac|bao gia|san pham|uu tien|giao|chuyen|gui|them|bot|doi|sua|xoa|lay)\b', _cp_norm)
                    and 1 <= len(_contact_p.split()) <= 5
                )
                if _looks_like_contact:
                    facts['customer_query'] = _c_cust.rstrip(' .,!')
                    labelled_customer = _c_cust.rstrip(' .,!')
                    if _c_tail:
                        working_original = _c_tail
                        clauses = [part.strip() for part in re.split(r'(?:[;\n]|(?<!\d),|,(?!\d))+', working_original) if part.strip()]
                    else:
                        clauses = []
    for clause in clauses:
        normalized, offsets = normalized_with_map(clause)
        # Explicit date and payment terms use distinct anchors; bare DD/MM/YYYY is accepted when active draft needs validity_date.
        parsed_date = _parse_date_value(normalized, allow_bare=bool((active or creating) and not data.get('validity_date')))
        if parsed_date:
            facts['validity_date'] = parsed_date
            continue
        duration = re.search(r'\b(?:bao gia\s+)?(?:co hieu luc|het han sau)\s+(\d+)\s+ngay\b', normalized)
        if duration:
            facts['validity_date'] = ((today or date.today()) + timedelta(days=int(duration[1]))).isoformat()
            continue
        immediate_term = re.search(
            r'\b(?:(?:dieu khoan\s+)?(?:thanh toan|tt)|tra(?:\s+tien)?)\s+(ngay(?:\s+lap\s+tuc)?)\b|\b(ngay\s+lap\s+tuc)\b|\b(immediate(?:\s+payment)?)\b',
            normalized,
        )
        if immediate_term:
            facts['payment_term_query'] = 'Thanh toán ngay'
            continue
        # A plain ``30 ngày`` on its own is not a product/quantity row.
        # With an expiry anchor it is an existing payment-term shorthand;
        # otherwise keep it unclassified rather than saving product "ngày".
        bare_days = re.fullmatch(r'(\d+)\s+ngay', normalized)
        if bare_days:
            if facts.get('validity_date') or data.get('validity_date'):
                facts.setdefault('payment_term_query', f'{bare_days[1]} ngày')
            continue
        term = re.search(
            r'\b(?:dieu khoan\s+)?(?:thanh toan|tt)(?:\s+trong|\s+sau|\s+la|\s*:)?\s*(\d+)\s*(?:ngay|days?|d)\b'
            r'|\btra(?:\s+tien)?\s+(?:trong|sau)\s+(\d+)\s*(?:ngay|days?|d)\b'
            r'|\bnet\s*(\d+)\b',
            normalized,
        )
        if term:
            days_val = term.group(1) or term.group(2) or term.group(3)
            facts['payment_term_query'] = f'{days_val} ngày'
            continue
        price = re.search(
            r'\b(?:bang\s*gia|bg|dung\s+gia|lay\s+gia|(?<!bao\s)gia(?:\s+cho\s+(?:kh|khach\s+hang))?)\s+((?:(?:kh|khach\s+hang)\s+)?(?:mac dinh|benh vien|thuong mai))\b',
            normalized,
        )
        if price:
            m_full_pl = re.fullmatch(r'\s*(?:bang\s*gia|bg)\s*:?\s*(.+?)\s*', normalized)
            if m_full_pl:
                facts['pricelist_query'] = original_slice(clause, offsets, *m_full_pl.span(1))
            else:
                facts['pricelist_query'] = original_slice(clause, offsets, *price.span(1))
            continue
        m_any_pl = re.fullmatch(r'\s*(?:bang\s*gia|bg)\s*:?\s*([^\d/]{2,60})\s*', normalized)
        if m_any_pl:
            facts['pricelist_query'] = original_slice(clause, offsets, *m_any_pl.span(1))
            continue
        if labelled_customer and re.search(r'\b(?:ten khach hang|khach hang|khach)\s*:', normalized):
            continue
        customer = re.search(r'\b(?:bao gia\s+cho|khach hang|khach)(?:\s+(?:la|sang|thanh))?\s+(.+)', normalized)
        if not customer:
            customer = re.search(r'^cho\s+(.+?)\s+' + ACTION + r'\s+bao gia\b', normalized)
        if customer:
            name = original_slice(clause, offsets, *customer.span(1))
            name_norm = plain(name)
            name_norm = re.sub(r'\s+(?:nhe|nha|a|voi|di|nao|nua|giup)$', '', name_norm).strip()
            self_pronouns = {'toi', 'minh', 'em', 'anh', 'chi', 'to', 'ta', 'chung toi', 'ben em', 'ben minh'}
            if name_norm in self_pronouns:
                continue
            if name and not re.search(r'\b(?:bao gia|may|san pham)\b', name_norm):
                facts['customer_query'] = name.rstrip(' .,!')
                continue
        product_clause = re.sub(r'^\s*(?:' + ACTION + r'\s+)?(?:' + POLITE + r'\s+)*bao gia\s*', '', normalized)
        if product_clause != normalized:
            start = len(normalized) - len(product_clause)
            clause = original_slice(clause, offsets, start, len(normalized))
        parsed_lines = _product_lines(clause)
        lines.extend(parsed_lines)
        if not parsed_lines and not re.fullmatch(r'(?:' + ACTION + r'|' + POLITE + r'|bao|gia|\s)+', plain(clause)):
            unknown = True
    if lines:
        facts['line_updates'] = [{'line_index': i, 'product_query': name, 'quantity': amount}
                                 for i, (name, amount) in enumerate(lines, 1)]
    if (active or creating) and '\n' in original:
        _multiline_facts(clauses, draft, facts)
    elif (active or creating) and (unknown or not facts.get('customer_query') or not facts.get('line_updates')):
        segmented = _extract_anchor_segmented(original, draft, today=today) or _extract_inline_anchored(original, draft, today=today)
        if segmented:
            for k, v in segmented.items():
                if k == 'customer_query':
                    cur_c = facts.get('customer_query')
                    if not cur_c or (plain(v).startswith(plain(cur_c)) and len(v) > len(cur_c)):
                        facts['customer_query'] = v
                elif k == 'line_updates' and not facts.get('line_updates'):
                    facts['line_updates'] = v
                elif k not in facts:
                    facts[k] = v
            if segmented.get('customer_query') and segmented.get('line_updates'):
                unknown = False
    if active and not lines:
        if not facts.get('pricelist_query') and re.fullmatch(r'(?:dung\s+)?(?:gia\s+)?(?:mac dinh|benh vien|thuong mai)(?:\s+nhe|\s+a|\s+voi)?', norm):
            normalized, offsets = normalized_with_map(original)
            choice = re.search(r'mac dinh|benh vien|thuong mai', normalized)
            facts['pricelist_query'] = original_slice(original, offsets, *choice.span())
            unknown = False
    if strict and unknown:
        return None
    return facts if len(facts) > 1 or creating else None
