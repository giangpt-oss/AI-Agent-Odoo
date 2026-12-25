"""Quote conversations store user facts before resolving Odoo references."""
import copy
import json
import re
import secrets
import time
import unicodedata

from app.business.client import request
from app.business.quote_schema import QuoteTurn
from app.business.workflow import (
    confirmation_service, latest_quote_confirmation, remember, resume_quote, session, store,
)


def pricelist_name_key(value):
    """Compare Odoo display names accent-/case-/prefix-insensitively without conflating distinct lists."""
    name = unicodedata.normalize('NFD', str(value or '').casefold().replace('đ', 'd'))
    name = ''.join(ch for ch in name if unicodedata.category(ch) != 'Mn')
    name = re.sub(r'\s*\(\s*[a-z]{3}\s*\)\s*$', '', name)
    name = re.sub(r'^(?:bang\s*gia|bg|gia)(?:\s+(?:cho|ap\s+dung))?\s+', '', name.strip())
    name = re.sub(r'\bkhach\s+hang\b', 'kh', name)
    return ' '.join(re.sub(r'[^\w]+', ' ', name).split())


def state_prompt(draft):
    data = draft.get('quotation_data', {})
    hints = draft.get('quotation_hints', {})
    lines = data.get('lines', [])
    candidate = hints.get('unclassified_product_candidate')
    if candidate:
        return (f"Thông tin ‘{candidate['text']}’ trước đó chỉ là bảng giá, đúng không?"
                '\nTrả lời Có hoặc Không.\n' + quote_details(draft))
    missing = []
    if not data.get('partner_id'):
        missing.append('Tên khách hàng')
    if not data.get('pricelist_id'):
        missing.append('Bảng giá')
    if not data.get('validity_date'):
        missing.append('Ngày hết hạn báo giá')
    if not data.get('payment_term_id'):
        missing.append('Điều khoản thanh toán')
    if not lines:
        missing.extend(('Tên sản phẩm', 'Số lượng'))
    for index, line in enumerate(lines, 1):
        if not line.get('product_id'):
            missing.append(f'Dòng sản phẩm {index} - Tên sản phẩm')
        if not line.get('quantity'):
            missing.append(f'Dòng sản phẩm {index} - Số lượng')
    if missing:
        filled = quote_details(draft, only_filled=True)
        head = 'Thông tin cần bổ sung:\n' + '\n'.join(f'- {field}: ' for field in missing)
        guidance = '\n\nBạn muốn báo giá sản phẩm nào và số lượng bao nhiêu?' if not lines else ''
        return f"{head}{guidance}\n\n{filled}" if filled else head + guidance
    return quote_details(draft)


def _fmt_money(value, currency_label=''):
    if value is None:
        return 'chưa tính được'
    try:
        num = float(value)
    except (TypeError, ValueError):
        return str(value)
    rounded = f'{num:,.0f}'.replace(',', '.') if num.is_integer() else f'{num:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')
    return f'{rounded} {currency_label}'.strip() if currency_label else rounded


def quote_details(draft, *, only_filled=False):
    data = draft['quotation_data']
    hints = draft.get('quotation_hints', {})
    pricing = hints.get('preview_pricing') or {}
    pricing_lines = pricing.get('lines') or []
    currency_label = pricing.get('currency_label') or ''
    details = []
    customer_val = hints.get('partner_label') or hints.get('customer_query') or data.get('partner_id')
    if customer_val or not only_filled:
        details.append('Khách hàng: ' + str(customer_val or 'chưa nhập'))
    pricelist_val = hints.get('pricelist_label') or pricing.get('pricelist_label')
    if pricelist_val or not only_filled:
        details.append('Bảng giá: ' + str(pricelist_val or 'chưa chọn'))
    payment_val = hints.get('payment_term_label') or pricing.get('payment_term_label') or hints.get('payment_term_query')
    if payment_val:
        details.append('Điều khoản thanh toán: ' + str(payment_val))
    elif pricing and not only_filled:
        details.append('Điều khoản thanh toán: theo mặc định Odoo')
    for index, line in enumerate(data.get('lines', []), 1):
        product = hints.get(f'product_label_{index}') or hints.get(f'product_query_{index}') or line.get('product_id')
        quantity = line.get('quantity')
        if only_filled and not product and not quantity:
            continue
        product = product or 'chưa nhập'
        quantity = quantity or 'chưa nhập'
        pline = pricing_lines[index - 1] if index - 1 < len(pricing_lines) else {}
        if line.get('use_catalog_price'):
            price_str = 'giá niêm yết Odoo'
        elif line.get('price_unit') is not None:
            price_str = f"{_fmt_money(line['price_unit'], currency_label)} (giá nhập tay)"
        elif pline.get('price_unit') is not None:
            price_str = f"{_fmt_money(pline['price_unit'], currency_label)} (theo bảng giá Odoo)"
        else:
            price_str = 'theo bảng giá Odoo'
        taxes = line.get('tax_ids')
        if taxes is None and pline.get('tax_labels'):
            tax_label = ', '.join(pline['tax_labels'])
        elif taxes is None and pline.get('tax_ids') == []:
            tax_label = 'không thuế'
        else:
            tax_label = 'theo Odoo' if taxes is None else ', '.join(map(str, taxes)) if taxes else 'không thuế'
        subtotal_str = f" | Thành tiền: {_fmt_money(pline['price_subtotal'], currency_label)}" if pline.get('price_subtotal') is not None else ''
        details.append(f"Dòng {index}: {product} | Số lượng: {quantity} | Đơn giá: {price_str} | Thuế: {tax_label}{subtotal_str}")
        if line.get('name'):
            details.append('Mô tả: ' + line['name'])
        if line.get('uom_id'):
            uom_lbl = pline.get('uom_name') or line['uom_id']
            details.append(f"Đơn vị tính: {uom_lbl}")
        if 'customer_lead' in line:
            details.append(f"Thời gian giao hàng: {line['customer_lead']} ngày.")
        for name, value in line.get('custom_fields', {}).items():
            details.append(f"{name}: {value}")
    if pricing.get('amount_total') is not None:
        if pricing.get('amount_untaxed') is not None:
            details.append(f"Tiền trước thuế: {_fmt_money(pricing['amount_untaxed'], currency_label)}")
        if pricing.get('amount_tax') is not None:
            details.append(f"Tiền thuế: {_fmt_money(pricing['amount_tax'], currency_label)}")
        details.append(f"Tổng cộng: {_fmt_money(pricing['amount_total'], currency_label)}")
    labels = {'validity_date': 'Ngày hết hạn báo giá', 'note': 'Ghi chú',
              'client_order_ref': 'Tham chiếu khách hàng', 'partner_invoice_id': 'Địa chỉ hóa đơn (ID)',
              'partner_shipping_id': 'Địa chỉ giao hàng (ID)',
              'payment_term_id': 'Điều khoản thanh toán (ID)', 'fiscal_position_id': 'Vị thế thuế (ID)',
              'currency_id': 'Tiền tệ (ID)', 'origin': 'Chứng từ gốc'}
    details.extend(f"{label}: {data[name]}" for name, label in labels.items() if name in data)
    details.extend(f"{name}: {value}" for name, value in data.get('custom_fields', {}).items())
    if data.get('optional_fields'):
        from app.business.quote_optional import BY_FIELD, _display
        labels = hints.get('optional_labels', {})
        details.append('Thông tin tùy chọn:')
        details.extend(f"{BY_FIELD[field]}: {display}" if display is not None else BY_FIELD[field]
                       for field in data['optional_fields']
                       for display in [_display(draft, field)])
    return "\n".join(details)


def _record_last_ref(hints, draft, line_index):
    lines = (draft.get('quotation_data') or {}).get('lines') or []
    if not (1 <= line_index <= len(lines)):
        return
    line = lines[line_index - 1]
    hints['last_referenced'] = {
        'draft_id': draft.get('draft_id'),
        'line_index': line_index,
        'product_id': line.get('product_id'),
        'product_query': hints.get(f'product_query_{line_index}'),
    }


def _reindex_lines_after_delete(payload, hints, deleted_idx):
    """Remove deleted_idx (1-based) and keep all remaining hints/pending queues aligned."""
    lines = payload.get('lines') or []
    if not (1 <= deleted_idx <= len(lines)):
        return
    lines.pop(deleted_idx - 1)
    for prefix in ('product_query_', 'product_label_'):
        hints.pop(f'{prefix}{deleted_idx}', None)
    hints.pop(f'product_query_{deleted_idx}_needs_confirmation', None)
    for key in list(hints):
        m = re.fullmatch(r'(product_query_|product_label_)(\d+)(_needs_confirmation)?', key)
        if m and int(m.group(2)) > deleted_idx:
            new_key = f"{m.group(1)}{int(m.group(2)) - 1}{m.group(3) or ''}"
            hints[new_key] = hints.pop(key)
    hints.pop('preview_pricing', None)
    hints.pop('preview_digest', None)
    hints.pop('pending_price_choice', None)
    if (hints.get('selection') or {}).get('kind') == 'products':
        hints.pop('selection', None)
    ref = hints.get('last_referenced')
    if isinstance(ref, dict):
        if ref.get('line_index') == deleted_idx:
            hints.pop('last_referenced', None)
        elif isinstance(ref.get('line_index'), int) and ref['line_index'] > deleted_idx:
            ref['line_index'] -= 1
    p_in = hints.get('pending_price_input')
    if isinstance(p_in, dict):
        if p_in.get('line_index') == deleted_idx:
            hints.pop('pending_price_input', None)
        elif isinstance(p_in.get('line_index'), int) and p_in['line_index'] > deleted_idx:
            p_in['line_index'] -= 1
    raw_zlist = hints.get('pending_zero_prices')
    if isinstance(raw_zlist, list):
        kept_z = []
        for item in raw_zlist:
            li = item.get('line_index')
            if li == deleted_idx:
                continue
            if isinstance(li, int) and li > deleted_idx:
                item = {**item, 'line_index': li - 1}
            kept_z.append(item)
        if kept_z:
            hints['pending_zero_prices'] = kept_z
            hints['pending_zero_price'] = kept_z[0]
        else:
            hints.pop('pending_zero_prices', None)
            hints.pop('pending_zero_price', None)
    elif isinstance(hints.get('pending_zero_price'), dict):
        li = hints['pending_zero_price'].get('line_index')
        if li == deleted_idx:
            hints.pop('pending_zero_price', None)
        elif isinstance(li, int) and li > deleted_idx:
            hints['pending_zero_price']['line_index'] = li - 1
    bad_list = hints.get('pending_invalid_quantities')
    if isinstance(bad_list, list):
        kept_b = []
        for item in bad_list:
            li = item.get('line_index')
            if li == deleted_idx:
                continue
            if isinstance(li, int) and li > deleted_idx:
                item = {**item, 'line_index': li - 1}
            kept_b.append(item)
        if kept_b:
            hints['pending_invalid_quantities'] = kept_b
        else:
            hints.pop('pending_invalid_quantities', None)


def _zero_price_prompt_message(pz, hints, total_pending):
    from app.services.confirmation_service import InlineButtonsMessage
    qty_val = pz.get('quantity')
    qty_text = f'{int(qty_val) if float(qty_val).is_integer() else qty_val} ' if qty_val else ''
    pl_note = f" (bảng giá: {hints.get('pricelist_label')})" if hints.get('pricelist_label') else ''
    more_note = f" (còn {total_pending - 1} dòng giá 0 đồng khác chờ xác nhận)" if total_pending > 1 else ''
    token = pz['token']
    return InlineButtonsMessage(
        f"Bạn muốn đặt đơn giá 0 đồng cho {qty_text}{pz['product_label']} ở dòng {pz['line_index']}{pl_note}{more_note}?",
        [[
            {'text': 'Áp dụng 0 đồng', 'callback_data': f'qzok:{token}'},
            {'text': 'Nhập lại giá', 'callback_data': f'qzno:{token}'},
        ]],
    )


def save_reference(draft, kind, index, row):
    payload, hints = draft['quotation_data'], draft['quotation_hints']
    label = row.get('display_name') or row.get('name') or str(row['id'])
    if kind == 'partners':
        if payload.get('partner_id') and payload['partner_id'] != row['id']:
            hints.pop('preview_pricing', None)
            hints.pop('preview_digest', None)
            hints.pop('pending_zero_price', None)
            hints.pop('pending_zero_prices', None)
            hints.pop('pending_price_input', None)
            hints.pop('pending_price_choice', None)
        payload['partner_id'] = row['id']
        hints['partner_label'] = label
    elif kind == 'payment_terms':
        payload['payment_term_id'] = row['id']
        hints['payment_term_label'] = label
    elif kind == 'pricelists':
        old_pl = payload.get('pricelist_id')
        if old_pl and old_pl != row['id']:
            replaced = False
            for line in payload.get('lines', []):
                if any(field in line for field in ('price_unit', 'price_confirmed', 'use_catalog_price')):
                    replaced = True
                for field in ('price_unit', 'price_confirmed', 'use_catalog_price'):
                    line.pop(field, None)
            hints.pop('preview_pricing', None)
            hints.pop('preview_digest', None)
            hints.pop('pending_zero_price', None)
            hints.pop('pending_zero_prices', None)
            hints.pop('pending_price_input', None)
            hints.pop('pending_price_choice', None)
            if replaced:
                hints['manual_prices_replaced'] = True
            hints['pricelist_switched'] = True
        payload['pricelist_id'] = row['id']
        hints['pricelist_label'] = label
        hints.pop('pricelist_lookup_pending', None)
    else:
        payload['lines'][index - 1]['product_id'] = row['id']
        hints[f'product_label_{index}'] = label
        hints.pop('preview_pricing', None)
        hints.pop('preview_digest', None)
        hints.pop('pending_zero_price', None)
        hints.pop('pending_zero_prices', None)
        hints.pop('pending_price_input', None)
        hints.pop('pending_price_choice', None)
    hints.pop('selection', None)


def apply_line_facts(turn, payload, hints):
    facts = turn.model_dump(exclude_none=True, include={
        'quantity', 'price_unit', 'price_confirmed', 'use_catalog_price', 'customer_lead', 'tax_ids', 'uom_id', 'name',
    })
    if turn.product_query is None and not facts and not turn.line_custom_fields:
        return
    while len(payload['lines']) < turn.line_index:
        payload['lines'].append({})
    line = payload['lines'][turn.line_index - 1]
    query_key = f'product_query_{turn.line_index}'
    if turn.product_query is not None:
        hints.pop(f'{query_key}_needs_confirmation', None)
        if hints.get(query_key) and hints[query_key].casefold() != turn.product_query.casefold():
            for key in ('product_id', 'price_unit', 'price_confirmed', 'use_catalog_price', 'tax_ids', 'uom_id', 'name'):
                line.pop(key, None)
            hints.pop(f'product_label_{turn.line_index}', None)
            selection = hints.get('selection') or {}
            if selection.get('kind') == 'products' and selection.get('line_index') == turn.line_index:
                hints.pop('selection', None)
        hints[query_key] = turn.product_query
    if 'price_unit' in facts and line.get('use_catalog_price') and 'use_catalog_price' not in facts:
        facts['use_catalog_price'] = False
    line.update(facts)
    if turn.line_custom_fields:
        line.setdefault('custom_fields', {}).update(turn.line_custom_fields)


def recover_pending_multiline_facts(draft, history):
    """Re-read a prior user turn when an older draft omitted fields before selection."""
    from app.business.quote_fallback import extract, plain
    from app.business.quote_schema import QuoteLineFacts

    payload = draft['quotation_data']
    hints = draft['quotation_hints']
    if (payload.get('payment_term_id') and payload.get('lines')
            and all(line.get('product_id') and line.get('quantity') for line in payload['lines'])):
        return
    for entry in reversed(history):
        text = str(entry.get('content') or '')
        if entry.get('role') != 'user' or '\n' not in text:
            continue
        facts = extract(text, draft, {}) or {}
        customer = facts.get('customer_query')
        expiry = facts.get('validity_date')
        saved_customer = hints.get('customer_query')
        saved_expiry = payload.get('validity_date')
        # A matching saved anchor ties the old turn to this draft. Never import
        # facts from an unrelated quotation in the same conversation history.
        if not ((customer and saved_customer and plain(customer) == plain(saved_customer))
                or (expiry and saved_expiry and expiry == saved_expiry)):
            continue
        if customer and saved_customer and plain(customer) != plain(saved_customer):
            continue
        if expiry and saved_expiry and expiry != saved_expiry:
            continue
        # Repair an older draft where a numeric customer name was also parsed
        # as a product quantity. Require the original turn and every remaining
        # product row to agree before removing the unverified extra line.
        numbered_customer = re.fullmatch(r'(\d+)\s+(.+)', customer or '')
        source_lines = facts.get('line_updates') or []
        existing_lines = payload.get('lines') or []
        if (numbered_customer and customer == saved_customer and customer in text.splitlines()
                and source_lines and len(existing_lines) in (len(source_lines), len(source_lines) + 1)
                and not existing_lines[0].get('product_id')
                and existing_lines[0].get('quantity') == int(numbered_customer[1])
                and plain(hints.get('product_query_1') or '') == plain(numbered_customer[2])
                and ((len(existing_lines) == len(source_lines) == 1) or
                     all(plain(hints.get(f'product_query_{index + 1}') or '') == plain(line['product_query'])
                         and existing_lines[index].get('quantity') == line.get('quantity')
                         for index, line in enumerate(source_lines, 1)))):
            existing_lines.pop(0)
            if (payload.get('client_order_ref') == numbered_customer[1]
                    and 'tham chiếu' not in text.casefold()):
                payload.pop('client_order_ref', None)
            hints.pop('product_query_1', None)
            for key in list(hints):
                match = re.fullmatch(r'(product_query_|product_label_)(\d+)(.*)', key)
                if match and int(match[2]) > 1:
                    hints[f'{match[1]}{int(match[2]) - 1}{match[3]}'] = hints.pop(key)
            if (hints.get('selection') or {}).get('kind') == 'products':
                hints.pop('selection', None)
            # Older turns could also save a later customer correction as the
            # price-list query while this spurious product lookup was failing.
            last_answer = next((str(item.get('content') or '') for item in reversed(history)
                                if item.get('role') == 'assistant'), '')
            latest_user = next((str(item.get('content') or '').strip() for item in reversed(history)
                                if item.get('role') == 'user'), '')
            if (not payload.get('pricelist_id') and facts.get('pricelist_query')
                    and hints.get('pricelist_lookup_pending')
                    and hints.get('pricelist_query') == latest_user
                    and last_answer.startswith('Không tìm thấy ')
                    and repr(numbered_customer[2].strip()) in last_answer):
                hints['pricelist_query'] = facts['pricelist_query']
                hints.pop('pricelist_label', None)
        if not payload.get('validity_date') and expiry:
            payload['validity_date'] = expiry
        if not hints.get('customer_query') and customer and not payload.get('partner_id'):
            hints['customer_query'] = customer
        if not payload.get('payment_term_id') and not hints.get('payment_term_query') and facts.get('payment_term_query'):
            hints['payment_term_query'] = facts['payment_term_query']
        if facts.get('line_updates'):
            for line in facts['line_updates']:
                index = line['line_index']
                existing = payload['lines'][index - 1] if index <= len(payload['lines']) else {}
                missing = dict(line)
                if existing.get('product_id') or hints.get(f'product_query_{index}'):
                    missing.pop('product_query', None)
                if existing.get('quantity'):
                    missing.pop('quantity', None)
                if 'product_query' in missing or 'quantity' in missing:
                    apply_line_facts(QuoteLineFacts.model_validate(missing), payload, hints)
        return


def save(context, draft, previous):
    saved = store.set_active_draft(context.tenant, context.user_id, context.chat_id, context.telegram_binding_id, draft,
        database=context.database, expected_version=previous.get('version') if previous else None,
        expected_draft_id=previous.get('draft_id') if previous else None)
    if saved and previous:
        confirmation_service.cancel_pending_draft_confirmations(user_id=context.user_id, chat_id=context.chat_id,
            telegram_binding_id=context.telegram_binding_id or 'default', draft_id=previous['draft_id'])
    return saved


async def lookup_reference(context, kind, query, payload, *, limit=10, offset=0):
    params = {'kind': kind, 'query': query, 'limit': limit, 'offset': offset, **({'company_id': payload['company_id']} if payload.get('company_id') else {})}
    data = await request(context, 'GET', 'quotations/lookup', params)
    if kind == 'pricelists' and data.get('items') == []:
        simplified = re.sub(r'^(?:bảng\s+)?giá(?:\s+(?:cho|áp\s+dụng))?\s+', '', query.strip(), flags=re.I)
        simplified = re.sub(r'\s*\([A-Z]{3}\)\s*$', '', simplified, flags=re.I).strip()
        if simplified and simplified.casefold() != query.strip().casefold():
            data = await request(context, 'GET', 'quotations/lookup', dict(params, query=simplified))
            # Gateway's exact/unique flags refer to an actual visible Odoo record.
        if data.get('items') == []:
            alt_alias = None
            if re.search(r'\bkhách\s+hàng\b', simplified, flags=re.I):
                alt_alias = re.sub(r'\bkhách\s+hàng\b', 'KH', simplified, flags=re.I).strip()
            elif re.search(r'\bkh\b', simplified, flags=re.I):
                alt_alias = re.sub(r'\bkh\b', 'khách hàng', simplified, flags=re.I).strip()
            elif pricelist_name_key(simplified) in {'mac dinh', 'default'}:
                alt_alias = 'Default'
            if alt_alias and alt_alias.casefold() != simplified.casefold():
                alt_data = await request(context, 'GET', 'quotations/lookup', dict(params, query=alt_alias))
                if alt_data.get('items'):
                    data = alt_data
    elif kind == 'payment_terms' and not data.get('exact_match_unique'):
        from app.business.quote_fallback import plain
        q_norm = re.sub(r'\s+', ' ', plain(query)).strip()
        fallbacks = []
        if any(k in q_norm for k in ('ngay lap tuc', 'thanh toan ngay', 'tt ngay', 'immediate')) and not re.search(r'\d|%', q_norm):
            fallbacks = ['Thanh toán ngay', 'Immediate Payment']
        elif m_days := re.search(r'(\d+)\s*(?:ngay|days?|d)\b', q_norm):
            if '%' not in q_norm and not any(w in q_norm for w in ('giam', 'cuoi thang', 'vao ngay', 'con lai')):
                days = m_days.group(1)
                fallbacks = [f'{days} ngày', f'{days} Days']
        elif any(k in q_norm for k in ('cuoi thang sau', 'cuoi thang ke tiep', 'cuoi thang toi')) and not re.search(r'\d', q_norm):
            fallbacks = ['Cuối tháng kế tiếp', 'End of Following Month']
        for fb in fallbacks:
            if fb.casefold() == query.strip().casefold():
                continue
            alt = await request(context, 'GET', 'quotations/lookup', dict(params, query=fb))
            if alt.get('exact_match_unique') or (alt.get('items') and not data.get('items')):
                data = alt
                if alt.get('exact_match_unique'):
                    break
    return data


def _format_page_hint(kind_label, count, offset, data):
    hints = []
    total = data.get('total_candidates')
    if data.get('has_more'):
        total_str = f'/{total}' if isinstance(total, int) and total >= offset + count else ''
        hints.append(f'Đang hiển thị {offset + 1}–{offset + count}{total_str} {kind_label}. Nhắn “xem tiếp” để xem trang sau hoặc nhập tên để tìm.')
    elif offset > 0:
        total_str = f'/{total}' if isinstance(total, int) else ''
        hints.append(f'Đang hiển thị {offset + 1}–{offset + count}{total_str} {kind_label}.')
    if offset > 0:
        hints.append('Nhắn “trang trước” để quay lại.')
    return ('\n(' + ' '.join(hints) + ')') if hints else ''


async def ask_pricelist(context, draft, *, offset=0, limit=10):
    """Show all price lists visible to this sale user in the draft company (never auto-select)."""
    payload = draft['quotation_data']
    data = await lookup_reference(context, 'pricelists', '', payload, limit=limit, offset=offset)
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return 'Chưa đọc được danh mục bảng giá từ Odoo. Bạn có thể nhập tên bảng giá để tôi tra cứu lại.'
    if not rows:
        return 'Odoo không trả về bảng giá khả dụng cho tài khoản và công ty này. Hãy kiểm tra quyền hoặc nhập tên bảng giá để tra cứu.'
    remember(context, 'business_candidates_pricelists',
             {'kind': 'pricelists', 'data': data, 'observed_at': time.time()})
    updated = copy.deepcopy(draft)
    updated['quotation_hints']['selection'] = {
        'kind': 'pricelists',
        'line_index': 1,
        'ids': [row['id'] for row in rows],
        'query': '',
        'offset': offset,
        'limit': limit,
        'has_more': bool(data.get('has_more')),
        'total_candidates': data.get('total_candidates'),
        'draft_id': draft.get('draft_id'),
        'company_id': payload.get('company_id') or data.get('company_id'),
        'at': time.time(),
    }
    if not save(context, updated, draft):
        return 'Nháp đã thay đổi. Hãy xem lại bảng giá trước khi chọn.'
    options = '\n'.join(f"{number}. {row.get('display_name') or row.get('name')}"
                        for number, row in enumerate(rows, 1))
    page_hint = _format_page_hint('bảng giá', len(rows), offset, data)
    return 'Bạn muốn dùng bảng giá nào trong Odoo? Trả lời bằng số thứ tự hoặc tên bảng giá.\n' + options + page_hint


def _price_answer_in_history(history, candidate):
    """A price-list question immediately followed by the same answer is provenance."""
    from app.business.quote_fallback import plain
    for question, answer in zip(history, history[1:]):
        if (question.get('role') == 'assistant' and answer.get('role') == 'user'
                and 'bảng giá' in str(question.get('content') or '').casefold()
                and '?' in str(question.get('content') or '')
                and plain(str(answer.get('content') or '')) == plain(candidate)):
            return True
    return False


def quarantine_price_candidate(draft, history):
    """Move one suspected classifier output out of Odoo lines without losing it."""
    from app.business.quote_fallback import plain
    data, hints = draft['quotation_data'], draft['quotation_hints']
    if hints.get('unclassified_product_candidate'):
        return False
    price = hints.get('pricelist_query') or hints.get('pricelist_label') or ''
    if not price or not (data.get('pricelist_id') or hints.get('pricelist_lookup_pending')):
        return False
    for index, line in enumerate(data.get('lines') or [], 1):
        query = hints.get(f'product_query_{index}') or ''
        if line or not query or plain(query) not in plain(price):
            continue
        proven = (hints.get(f'product_query_{index}_misclassified_pricelist') is True
                  or _price_answer_in_history(history, query))
        data['lines'].pop(index - 1)
        hints.pop(f'product_query_{index}', None)
        hints.pop(f'product_query_{index}_needs_confirmation', None)
        hints.pop(f'product_query_{index}_misclassified_pricelist', None)
        for position in range(index + 1, len(data['lines']) + 2):
            for prefix in ('product_query_', 'product_label_'):
                key = f'{prefix}{position}'
                if key in hints:
                    hints[f'{prefix}{position - 1}'] = hints.pop(key)
        if not proven:
            hints['unclassified_product_candidate'] = {'text': query, 'line_index': index}
        return True
    return False


async def collect(params, context):
    uncertain = []
    if QuoteTurn.model_validate(params).action == 'start':
        uncertain = confirmation_service.unresolved_quote_confirmations(
            user_id=context.user_id, chat_id=context.chat_id,
            telegram_binding_id=context.telegram_binding_id or 'default')
    result = await _collect(params, context)
    if uncertain:
        return [f'Yêu cầu cũ {uncertain[0]["operation_id"]} chưa rõ kết quả tạo trên Odoo; tôi giữ nguyên để đối soát. Bạn có thể nhập nháp mới, nhưng xác nhận có nội dung trùng sẽ bị chặn.', *result]
    return result


async def _collect(params, context):
    from app.business.workflow import prepare

    turn = QuoteTurn.model_validate(params)
    if turn.action == 'status' and turn.quotation_name:
        from app.business.quote_status import status_by_name
        return [await status_by_name(context, turn.quotation_name)]
    previous = session(context).get('active_draft')
    previous = previous if previous and previous.get('draft_type') == 'quotation' else None
    if previous and turn.action != 'start':
        migrated = copy.deepcopy(previous)
        if quarantine_price_candidate(migrated, session(context).get('history') or []):
            previous = save(context, migrated, previous)
            if not previous:
                return ['Nháp đã thay đổi. Vui lòng thử lại.']
    prior = latest_quote_confirmation(context, previous) if previous else None
    if turn.action == 'retry_pdf':
        result = json.loads(prior.get('result_json') or '{}') if prior and prior['status'] == 'completed' else {}
        if not turn.quotation_name and not result.get('id'):
            return ['Cho tôi mã báo giá cần gửi lại PDF, ví dụ S00097.']
        target = {'name': turn.quotation_name} if turn.quotation_name else {'order_id': result['id']}
        remote = await request(context, 'POST', 'quotations/pdf-retry', target)
        if remote.get('status') == 'sent':
            return [f"Đã gửi lại PDF của báo giá {remote['name']}."]
        label = turn.quotation_name or result.get('name') or result.get('id')
        return [f"Báo giá {label} vẫn đã lưu trên Odoo. Chưa gửi lại được PDF: {remote.get('message') or 'hãy thử lại sau'}. Không tạo báo giá mới."]
    if turn.action == 'show':
        if not previous:
            return ['Không còn nháp báo giá đang chỉnh sửa trong cuộc trò chuyện này. Hãy bắt đầu nháp mới nếu muốn lập báo giá khác.']
        if prior and prior['status'] == 'completed':
            result = json.loads(prior.get('result_json') or '{}')
            name = result.get('name') or (f"Odoo ID {result['id']}" if result.get('id') else 'này')
            return [f'Báo giá {name} đã được tạo trên Odoo. Menu tùy chọn của nháp đã xác nhận không còn mở để sửa; hãy nhập yêu cầu sửa kèm mã {name} hoặc trả lời PDF hiện hành.']
        if prior and prior['status'] in ('executing', 'unknown_result', 'manual_closed_unknown'):
            return [f"Yêu cầu tạo báo giá {prior['operation_id']} đang ở trạng thái {prior['status']}; chưa thể mở lại menu của nháp này. Hãy kiểm tra kết quả thao tác trước khi chỉnh sửa hoặc tạo lại."]
        recovered = copy.deepcopy(previous)
        recover_pending_multiline_facts(recovered, session(context).get('history') or [])
        if recovered != previous:
            saved = save(context, recovered, previous)
            if not saved:
                return ['Nháp đã thay đổi. Vui lòng thử lại.']
            previous = saved
        data = previous['quotation_data']
        if (not all(data.get(field) for field in ('partner_id', 'pricelist_id', 'validity_date', 'payment_term_id'))
                or not data.get('lines')
                or any(not row.get('product_id') or not row.get('quantity') for row in data['lines'])
                or previous.get('quotation_hints', {}).get('pricelist_lookup_pending')):
            hints = previous.get('quotation_hints', {})
            pending_lookup = (not data.get('partner_id') and hints.get('customer_query')) or (
                not data.get('pricelist_id') and hints.get('pricelist_query')) or (
                not data.get('payment_term_id') and hints.get('payment_term_query')) or any(
                not row.get('product_id') and hints.get(f'product_query_{index}')
                for index, row in enumerate(data.get('lines', []), 1))
            if pending_lookup and not hints.get('selection'):
                return await _collect({'action': 'update'}, context)
            return [state_prompt(previous)]
        from app.business.workflow import pending_question_prompt
        if pending_question_prompt(previous):
            return await prepare(context)
        reopened = copy.deepcopy(previous)
        reopened.setdefault('quotation_hints', {})['optional'] = {
            'phase': 'menu', 'queue': [], 'candidates': [], 'button_token': secrets.token_hex(12)}
        saved = save(context, reopened, previous)
        if not saved:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return await prepare(context)
    if turn.action == 'keep_old_customer':
        if not previous:
            return ['Không còn nháp báo giá đang chỉnh sửa.']
        updated = copy.deepcopy(previous)
        uhints = updated.setdefault('quotation_hints', {})
        old_lbl = uhints.get('partner_label') or uhints.get('customer_query') or updated['quotation_data'].get('partner_id')
        uhints.pop('pending_customer_change', None)
        saved_keep = save(context, updated, previous)
        if not saved_keep:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return await prepare(context)
    if turn.action == 'keep_unchanged':
        return ['Đã giữ nguyên thông tin báo giá hiện tại theo yêu cầu của bạn.']
    if turn.action == 'invalid_date':
        bad_d = f' ({turn.name})' if turn.name else ''
        return [f'Ngày hết hạn{bad_d} không hợp lệ trên lịch. Ngày hết hạn cũ và nháp vẫn được giữ nguyên; vui lòng nhập lại ngày hợp lệ (ví dụ: 31/12/2026).']
    if turn.action == 'invalid_price':
        bad_raw = turn.name or ''
        prod_hint = f' cho “{turn.product_query}”' if turn.product_query else ''
        raw_hint = f' ({bad_raw})' if bad_raw else ''
        return [f'Đơn giá{prod_hint}{raw_hint} chưa hợp lệ (chỉ nhận số không âm, ví dụ: 150.000đ, 200000 đồng, 8 triệu, 8,5 triệu, 1.500.000đ). Giá cũ và nháp vẫn được giữ nguyên; vui lòng nhập lại.']
    if turn.action == 'unknown_price_product':
        lines_now = (previous or {}).get('quotation_data', {}).get('lines') or []
        hints_now = (previous or {}).get('quotation_hints') or {}
        summary = '\n'.join(
            f"{i}. {hints_now.get(f'product_label_{i}') or hints_now.get(f'product_query_{i}') or ln.get('product_id') or f'Dòng {i}'}"
            for i, ln in enumerate(lines_now, 1)
        )
        missing_name = f'“{turn.product_query}”' if turn.product_query else 'sản phẩm bạn nêu'
        return [f'Không tìm thấy {missing_name} trong nháp hiện tại nên tôi chưa đổi giá dòng nào.\nCác dòng hiện có:\n{summary}\nBạn muốn sửa đơn giá của dòng nào?']
    if turn.action == 'ambiguous_qty_line':
        if not previous or not (previous.get('quotation_data', {}).get('lines') or []):
            return ['Nháp chưa có dòng sản phẩm nào để cập nhật số lượng. Hãy thêm sản phẩm trước nhé.']
        lines_now = previous['quotation_data']['lines']
        hints_now = previous.get('quotation_hints') or {}
        options = '\n'.join(
            f"Dòng {i}: {hints_now.get(f'product_label_{i}') or hints_now.get(f'product_query_{i}') or ln.get('product_id') or f'Dòng {i}'}"
            for i, ln in enumerate(lines_now, 1)
        )
        qty_txt = int(turn.quantity) if turn.quantity is not None and float(turn.quantity).is_integer() else turn.quantity
        qty_hint = f' {qty_txt}' if qty_txt is not None else ''
        return [f'Chưa rõ bạn muốn đổi số lượng{qty_hint} cho dòng nào. Các dòng hiện có:\n{options}\nVui lòng nêu rõ tên sản phẩm hoặc số dòng (ví dụ: “dòng 2 lấy {qty_txt or 5} cái”). Tôi vẫn giữ nguyên toàn bộ nháp.']
    if turn.action == 'ambiguous_price_line':
        if not previous or not (previous.get('quotation_data', {}).get('lines') or []):
            return ['Nháp chưa có dòng sản phẩm nào để sửa đơn giá. Hãy thêm sản phẩm trước nhé.']
        lines_now = previous['quotation_data']['lines']
        hints_now = previous.get('quotation_hints') or {}
        from app.business.quote_fallback import plain as _plain_local
        q_norm = _plain_local(turn.product_query) if turn.product_query else ''
        matching_rows = []
        for i, ln in enumerate(lines_now, 1):
            lbl = hints_now.get(f'product_label_{i}') or hints_now.get(f'product_query_{i}') or str(ln.get('product_id') or f'Dòng {i}')
            if not q_norm or re.search(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])', _plain_local(lbl)):
                matching_rows.append((i, lbl, ln.get('product_id'), ln.get('quantity')))
        if not matching_rows:
            matching_rows = [
                (i, hints_now.get(f'product_label_{i}') or hints_now.get(f'product_query_{i}') or str(ln.get('product_id') or f'Dòng {i}'), ln.get('product_id'), ln.get('quantity'))
                for i, ln in enumerate(lines_now, 1)
            ]
        updated = copy.deepcopy(previous)
        if turn.price_unit is not None:
            updated.setdefault('quotation_hints', {})['pending_price_choice'] = {
                'price_unit': float(turn.price_unit),
                'product_query': turn.product_query,
                'draft_id': previous.get('draft_id'),
                'draft_version': previous.get('version', 0) + 1,
                'line_snapshot': [[i, pid, qty] for i, _lbl, pid, qty in matching_rows],
            }
            save(context, updated, previous)
        options = '\n'.join(f'Dòng {i}: {lbl}' for i, lbl, _pid, _qty in matching_rows)
        price_hint = f' {_fmt_money(turn.price_unit, "đồng")}' if turn.price_unit is not None else ''
        return [f'Chưa rõ bạn muốn áp dụng đơn giá{price_hint} cho dòng nào. Các dòng hiện có:\n{options}\nVui lòng trả lời ví dụ “dòng 1” hoặc “dòng 2”. Tôi vẫn giữ nguyên toàn bộ nháp.']
    if turn.action in ('zero_price_confirm', 'zero_price_retry'):
        if not previous:
            return ['Không còn nháp báo giá đang chỉnh sửa.']
        hints_now = previous.get('quotation_hints') or {}
        z_queue = list(hints_now.get('pending_zero_prices') or [])
        pending_zero = hints_now.get('pending_zero_price')
        if not z_queue and isinstance(pending_zero, dict):
            z_queue = [pending_zero]
        if not z_queue or not turn.zero_price_token or z_queue[0].get('token') != turn.zero_price_token:
            return ['Xác nhận đơn giá 0 đồng này đã cũ hoặc không còn hiệu lực. Giá cũ vẫn được giữ nguyên.']
        pending_zero = z_queue[0]
        lines_now = previous.get('quotation_data', {}).get('lines') or []
        line_idx = int(pending_zero.get('line_index') or 0)
        valid_target = (
            pending_zero.get('user_id') == context.user_id
            and pending_zero.get('draft_id') == previous.get('draft_id')
            and pending_zero.get('draft_version') == previous.get('version')
            and 1 <= line_idx <= len(lines_now)
            and lines_now[line_idx - 1].get('product_id') == pending_zero.get('product_id')
            and lines_now[line_idx - 1].get('quantity') == pending_zero.get('quantity')
            and previous.get('quotation_data', {}).get('pricelist_id') == pending_zero.get('pricelist_id')
        )
        if not valid_target:
            cleared = copy.deepcopy(previous)
            ch = cleared.setdefault('quotation_hints', {})
            ch.pop('pending_zero_price', None)
            ch.pop('pending_zero_prices', None)
            save(context, cleared, previous)
            return ['Xác nhận đơn giá 0 đồng không còn hiệu lực do nháp đã thay đổi. Giá cũ vẫn được giữ nguyên; vui lòng thao tác lại nếu cần.']
        updated = copy.deepcopy(previous)
        uhints = updated.setdefault('quotation_hints', {})
        remaining_z = z_queue[1:]
        if turn.action == 'zero_price_retry':
            target_line = updated['quotation_data']['lines'][line_idx - 1]
            if remaining_z:
                uhints['pending_zero_prices'] = remaining_z
                uhints['pending_zero_price'] = remaining_z[0]
            else:
                uhints.pop('pending_zero_prices', None)
                uhints.pop('pending_zero_price', None)
            uhints['pending_price_input'] = {
                'user_id': context.user_id,
                'draft_id': previous.get('draft_id'),
                'draft_version': previous.get('version', 0) + 1,
                'line_index': line_idx,
                'product_id': target_line.get('product_id'),
                'product_label': pending_zero.get('product_label'),
                'quantity': target_line.get('quantity'),
                'pricelist_id': previous.get('quotation_data', {}).get('pricelist_id'),
            }
            if not save(context, updated, previous):
                return ['Nháp đã thay đổi. Vui lòng thử lại.']
            return [f'Đã giữ nguyên đơn giá cũ ở dòng {line_idx}. Bạn muốn nhập đơn giá mới là bao nhiêu?']
        target_line = updated['quotation_data']['lines'][line_idx - 1]
        target_line['price_unit'] = 0.0
        target_line['price_confirmed'] = True
        target_line['use_catalog_price'] = False
        uhints.pop('preview_pricing', None)
        uhints.pop('preview_digest', None)
        if remaining_z:
            next_ver = previous.get('version', 0) + 1
            next_z = [{**item, 'draft_version': next_ver} for item in remaining_z]
            uhints['pending_zero_prices'] = next_z
            uhints['pending_zero_price'] = next_z[0]
            saved_zero = save(context, updated, previous)
            if not saved_zero:
                return ['Nháp đã thay đổi. Vui lòng xem lại trước khi xác nhận giá 0 đồng.']
            return [_zero_price_prompt_message(next_z[0], uhints, len(next_z))]
        uhints.pop('pending_zero_prices', None)
        uhints.pop('pending_zero_price', None)
        saved_zero = save(context, updated, previous)
        if not saved_zero:
            return ['Nháp đã thay đổi. Vui lòng xem lại trước khi xác nhận giá 0 đồng.']
        return await prepare(context)
    if turn.action == 'ambiguous_price_value':
        if not previous or not (previous.get('quotation_data', {}).get('lines') or []):
            return ['Nháp chưa có dòng sản phẩm nào. Hãy thêm sản phẩm và số lượng trước nhé.']
        updated = copy.deepcopy(previous)
        upayload = updated['quotation_data']
        uhints = updated.setdefault('quotation_hints', {})
        ulines = upayload['lines']
        target_idx = turn.line_index if turn.line_index_explicit else 1
        if len(ulines) > 1 and not turn.line_index_explicit and not turn.product_query:
            return ['Chưa rõ bạn muốn cập nhật dòng sản phẩm nào. Vui lòng nêu rõ sản phẩm hoặc số dòng.']
        if not (1 <= target_idx <= len(ulines)):
            return [f'Nháp chỉ có {len(ulines)} dòng; không tìm thấy dòng {target_idx}.']
        target_line = ulines[target_idx - 1]
        if turn.quantity is not None:
            target_line['quantity'] = turn.quantity
            uhints.pop('preview_pricing', None)
            uhints.pop('preview_digest', None)
        old_p = target_line.get('price_unit')
        has_valid_old = isinstance(old_p, (int, float)) and not isinstance(old_p, bool) and old_p >= 0
        # Also pull Odoo-computed old unit price from preview_pricing if no manual price was stored yet.
        if not has_valid_old:
            plines = (uhints.get('preview_pricing') or {}).get('lines') or []
            if target_idx - 1 < len(plines):
                cand = plines[target_idx - 1].get('price_unit')
                if isinstance(cand, (int, float)) and not isinstance(cand, bool) and cand >= 0:
                    old_p = float(cand)
                    has_valid_old = True
        uhints['pending_price_input'] = {
            'user_id': context.user_id,
            'draft_id': updated.get('draft_id'),
            'draft_version': previous.get('version', 0) + 1,
            'line_index': target_idx,
            'product_id': target_line.get('product_id'),
            'product_label': uhints.get(f'product_label_{target_idx}') or uhints.get(f'product_query_{target_idx}') or f'dòng {target_idx}',
            'quantity': target_line.get('quantity'),
            'pricelist_id': upayload.get('pricelist_id'),
            'old_price_unit': float(old_p) if has_valid_old else None,
            'options_text': turn.name or '',
            'reason': 'ambiguous_price',
        }
        uhints.pop('pending_zero_price', None)
        if not save(context, updated, previous):
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        qty_note = f'Đã cập nhật số lượng dòng {target_idx} thành {int(turn.quantity)}. ' if turn.quantity is not None else ''
        opts_note = f' ({turn.name})' if turn.name else ''
        keep_note = f' Bạn cũng có thể trả lời “thôi giữ nguyên” để giữ giá cũ {_fmt_money(old_p, "đồng")}.' if has_valid_old else ''
        return [f'{qty_note}Bạn muốn chốt đơn giá nào{opts_note}?{keep_note} Tôi tạm khóa nút xác nhận cho đến khi bạn chốt giá.']
    if turn.action == 'keep_old_price':
        if not previous:
            return ['Không còn nháp báo giá đang chỉnh sửa.']
        hints_now = previous.get('quotation_hints') or {}
        pending_pi = hints_now.get('pending_price_input')
        lines_now = previous.get('quotation_data', {}).get('lines') or []
        if not isinstance(pending_pi, dict) or not pending_pi.get('line_index'):
            return ['Chưa rõ bạn muốn giữ nguyên mục nào. Nháp vẫn được giữ nguyên.']
        li = int(pending_pi['line_index'])
        old_p = pending_pi.get('old_price_unit')
        valid_keep = (
            pending_pi.get('draft_id') == previous.get('draft_id')
            and 1 <= li <= len(lines_now)
            and lines_now[li - 1].get('product_id') == pending_pi.get('product_id')
            and previous.get('quotation_data', {}).get('pricelist_id') == pending_pi.get('pricelist_id')
            and isinstance(old_p, (int, float)) and not isinstance(old_p, bool) and old_p >= 0
        )
        if not valid_keep:
            cleared = copy.deepcopy(previous)
            cleared.setdefault('quotation_hints', {}).pop('pending_price_input', None)
            save(context, cleared, previous)
            return ['Chưa có đơn giá cũ hợp lệ để giữ nguyên (hoặc dòng hàng đã thay đổi). Vui lòng nhập đơn giá cụ thể.']
        updated = copy.deepcopy(previous)
        uhints = updated.setdefault('quotation_hints', {})
        uhints.pop('pending_price_input', None)
        uhints.pop('preview_pricing', None)
        uhints.pop('preview_digest', None)
        # Preserve existing manual price on the line (or keep Odoo pricelist price if it wasn't manual).
        saved_keep = save(context, updated, previous)
        if not saved_keep:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return await prepare(context)
    if turn.action == 'invalid_quantity':
        bad_raw = turn.name or ''
        prod_hint = f' cho “{turn.product_query}”' if turn.product_query else ''
        raw_hint = f' ({bad_raw})' if bad_raw else ''
        saved_price_note = ''
        if previous and turn.price_unit is not None and turn.price_unit >= 0:
            lines_now = previous.get('quotation_data', {}).get('lines') or []
            target_idx = turn.line_index if turn.line_index_explicit else 1
            if len(lines_now) == 1 or (turn.line_index_explicit and 1 <= target_idx <= len(lines_now)):
                updated = copy.deepcopy(previous)
                uhints = updated.setdefault('quotation_hints', {})
                target_line = updated['quotation_data']['lines'][target_idx - 1]
                p_label = turn.product_query or uhints.get(f'product_label_{target_idx}') or uhints.get(f'product_query_{target_idx}')
                bad_list = list(uhints.get('pending_invalid_quantities') or [])
                entry = {
                    'raw': bad_raw or 'không hợp lệ',
                    **({'product_query': p_label} if p_label else {}),
                    'line_index': target_idx,
                    **({'requested_zero_price': True} if turn.price_unit == 0 else {}),
                }
                if not any((b.get('product_query') or '') == (entry.get('product_query') or '') and b.get('raw') == entry['raw'] for b in bad_list):
                    bad_list.append(entry)
                uhints['pending_invalid_quantities'] = bad_list
                if turn.price_unit > 0:
                    target_line['price_unit'] = float(turn.price_unit)
                    target_line['price_confirmed'] = True
                    target_line['use_catalog_price'] = False
                    saved_price_note = f' Đã lưu đơn giá {_fmt_money(turn.price_unit, "đồng")} ở dòng {target_idx}.'
                else:
                    saved_price_note = ' Sau khi bạn nhập lại số lượng hợp lệ, tôi sẽ hỏi xác nhận riêng đơn giá 0 đồng.'
                uhints.pop('preview_pricing', None)
                uhints.pop('preview_digest', None)
                uhints.pop('pending_price_input', None)
                if not save(context, updated, previous):
                    saved_price_note = ''
        return [f'Số lượng{prod_hint}{raw_hint} chưa hợp lệ. Chỉ nhận số nguyên dương (ví dụ: 10, 1.000, 2.500; không nhận số thập phân như 1,5 hay 0).{saved_price_note} Các thông tin hợp lệ khác vẫn được giữ nguyên; vui lòng nhập lại số lượng.']
    if turn.action == 'invalid_selection':
        pending = (previous or {}).get('quotation_hints', {}).get('selection') or {}
        count = len(pending.get('ids') or [])
        if count:
            return [f'Danh sách hiện tại chỉ có {count} mục. Vui lòng chọn số thứ tự từ 1 đến {count} hoặc nhập tên.']
        return ['Danh sách lựa chọn không còn hiệu lực. Hãy nhập lại tên để tra cứu.']
    if turn.action in ('next_page', 'prev_page'):
        if not previous:
            return ['Không còn danh sách lựa chọn đang mở.']
        pending = (previous.get('quotation_hints') or {}).get('selection') or {}
        if not pending or time.time() - pending.get('at', 0) > 1800:
            return ['Danh sách đã hết hạn. Hãy nhập lại tên để tra cứu.']
        limit = int(pending.get('limit') or 10)
        offset = int(pending.get('offset') or 0)
        new_offset = offset + limit if turn.action == 'next_page' else max(0, offset - limit)
        if turn.action == 'next_page' and not pending.get('has_more'):
            return ['Đã ở trang cuối danh sách.']
        if turn.action == 'prev_page' and offset <= 0:
            return ['Đã ở trang đầu danh sách.']
        kind = pending['kind']
        query = str(pending.get('query') or '')
        index = int(pending.get('line_index') or 1)
        data = await lookup_reference(context, kind, query, previous['quotation_data'], limit=limit, offset=new_offset)
        rows = data.get('items') if isinstance(data, dict) else None
        if not isinstance(rows, list) or not rows:
            return ['Chưa tải thêm được lựa chọn từ Odoo. Nháp vẫn được giữ nguyên; hãy thử lại.']
        remember(context, f'business_candidates_{kind}', {'kind': kind, 'data': {**data, 'items': rows}, 'observed_at': time.time()})
        updated = copy.deepcopy(previous)
        updated['quotation_hints']['selection'] = {
            **pending,
            'ids': [row['id'] for row in rows],
            'offset': new_offset,
            'limit': limit,
            'has_more': bool(data.get('has_more')),
            'total_candidates': data.get('total_candidates'),
            'at': time.time(),
        }
        if not save(context, updated, previous):
            return ['Nháp đã thay đổi. Vui lòng xem lại.']
        label = 'khách hàng' if kind == 'partners' else 'bảng giá' if kind == 'pricelists' else 'điều khoản thanh toán' if kind == 'payment_terms' else f'sản phẩm dòng {index}'
        options = '\n'.join(f"{number}. {row.get('display_name') or row.get('name')}" for number, row in enumerate(rows, 1))
        page_hint = _format_page_hint(label, len(rows), new_offset, data)
        return [f'Bạn muốn chọn {label} nào trong Odoo? Trả lời bằng số thứ tự hoặc tên.\n{options}{page_hint}']
    if turn.action == 'confirm':
        return ['Chọn Tạo báo giá này trên bản xem trước để tạo bản nháp trên Odoo.']
    if turn.action == 'status':
        return await prepare(context, status_only=True)
    if turn.action == 'explain':
        return ['Ngày hết hạn là ngày lịch. Thời gian giao hàng là số ngày và Odoo tự tính khi bạn để trống.']
    if turn.action == 'cancel':
        from app.business.workflow import edit_quote
        return await edit_quote({'action': 'cancel'}, context)
    if turn.action != 'start' and prior and prior['status'] in ('executing', 'unknown_result'):
        from app.business.quote_status import refresh_confirmation
        prior, remote = await refresh_confirmation(context, confirmation_service, prior)
        if prior['status'] in ('executing', 'unknown_result'):
            if remote == 'manual_review_required':
                return [f'Yêu cầu {prior["operation_id"]} vẫn chưa rõ kết quả sau thời gian đối soát tự động. Cần kiểm tra thủ công trên Odoo; tôi không gửi lại lệnh tạo. Bạn có thể bắt đầu nháp mới.']
            if remote == 'in_progress':
                return ['Đang tạo báo giá trên Odoo. Tôi sẽ gửi kết quả khi hoàn tất.']
            return ['Đang đối soát kết quả tạo báo giá trên Odoo.']
    if prior and prior['status'] == 'completed' and turn.action != 'start':
        return await prepare(context, status_only=True)
    if turn.action == 'start' or not previous:
        draft = {'draft_type': 'quotation', 'draft_id': 'quote_' + secrets.token_hex(8), 'version': 1,
                 'content': 'Báo giá nháp', 'quotation_data': {'lines': []}, 'quotation_hints': {}}
        uncertain = confirmation_service.unresolved_quote_confirmations(
            user_id=context.user_id, chat_id=context.chat_id,
            telegram_binding_id=context.telegram_binding_id or 'default')
        if uncertain:
            draft['quotation_hints']['prior_uncertain_operation'] = uncertain[0]['operation_id']
        prior = None
    else:
        draft = copy.deepcopy(previous)
        recover_pending_multiline_facts(draft, session(context).get('history') or [])
        if (turn.selected_id and (draft.get('quotation_hints', {}).get('selection') or {}).get('kind') == 'pricelists'):
            recover_pending_multiline_facts(draft, session(context).get('history') or [])
    payload = draft['quotation_data']
    hints = draft.setdefault('quotation_hints', {})
    candidate = hints.get('unclassified_product_candidate')
    if turn.action in ('discard_price_candidate', 'restore_product_candidate'):
        if not candidate:
            return ['Không còn thông tin nào cần xác nhận.']
        if turn.action == 'restore_product_candidate':
            index = min(candidate['line_index'], len(payload['lines']) + 1)
            for position in range(len(payload['lines']), index - 1, -1):
                for prefix in ('product_query_', 'product_label_'):
                    key = f'{prefix}{position}'
                    if key in hints:
                        hints[f'{prefix}{position + 1}'] = hints.pop(key)
            payload['lines'].insert(index - 1, {})
            hints[f'product_query_{index}'] = candidate['text']
        hints.pop('unclassified_product_candidate', None)
        saved = save(context, draft, previous)
        if not saved:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return [state_prompt(saved)]
    if candidate and not (turn.pricelist_query or turn.selected_id):
        return [state_prompt(draft)]
    if turn.action == 'finish_lines' and prior and prior['status'] == 'pending':
        return await prepare(context)
    if turn.action == 'finish_lines':
        hints['lines_complete'] = True
    if turn.delivery_date:
        hints['requested_delivery_date'] = turn.delivery_date
    pending_customer_lookup = None
    if turn.customer_query is not None:
        if payload.get('partner_id') and hints.get('customer_query', '').casefold() != turn.customer_query.casefold():
            # Preserve existing verified customer until the replacement is resolved in Odoo!
            pending_customer_lookup = turn.customer_query
        else:
            if hints.get('customer_query', '').casefold() != turn.customer_query.casefold():
                for field in ('partner_id', 'partner_invoice_id', 'partner_shipping_id'):
                    payload.pop(field, None)
                hints.pop('partner_label', None)
                if (hints.get('selection') or {}).get('kind') == 'partners':
                    hints.pop('selection', None)
            hints['customer_query'] = turn.customer_query
    if turn.pricelist_query is not None:
        if hints.get('pricelist_query', '').casefold() != turn.pricelist_query.casefold():
            hints.pop('pricelist_label', None)
            hints['pricelist_lookup_pending'] = True
        hints['pricelist_query'] = turn.pricelist_query
    if turn.payment_term_query is not None:
        if hints.get('payment_term_query', '').casefold() != turn.payment_term_query.casefold():
            payload.pop('payment_term_id', None)
            hints.pop('payment_term_label', None)
        hints['payment_term_query'] = turn.payment_term_query
    order_facts = turn.model_dump(exclude_none=True, include={
        'validity_date', 'partner_invoice_id', 'partner_shipping_id', 'pricelist_id',
        'payment_term_id', 'fiscal_position_id', 'currency_id', 'note', 'client_order_ref', 'origin',
    })
    if turn.validity_date is not None:
        from datetime import date
        order_facts['validity_date'] = date.fromisoformat(turn.validity_date).isoformat()
    if 'pricelist_id' in order_facts and payload.get('pricelist_id') and order_facts['pricelist_id'] != payload['pricelist_id']:
        replaced = False
        for line in payload.get('lines', []):
            if any(field in line for field in ('price_unit', 'price_confirmed', 'use_catalog_price')):
                replaced = True
            for field in ('price_unit', 'price_confirmed', 'use_catalog_price'):
                line.pop(field, None)
        hints.pop('preview_pricing', None)
        hints.pop('preview_digest', None)
        if replaced:
            hints['manual_prices_replaced'] = True
        hints['pricelist_switched'] = True
    payload.update(order_facts)
    if turn.custom_fields:
        payload.setdefault('custom_fields', {}).update(turn.custom_fields)
    from app.business.quote_fallback import plain
    # P0-02: Validate pending_price_choice snapshot if user picked a line after disambiguation.
    pending_pchoice = hints.get('pending_price_choice')
    if turn.line_index_explicit and turn.price_unit is not None and isinstance(pending_pchoice, dict):
        expected_snap = pending_pchoice.get('line_snapshot') or []
        valid_choice = (
            pending_pchoice.get('draft_id') == draft.get('draft_id')
            and pending_pchoice.get('draft_version') == draft.get('version')
            and any(
                int(row[0]) == turn.line_index
                and turn.line_index <= len(payload['lines'])
                and payload['lines'][turn.line_index - 1].get('product_id') == row[1]
                and payload['lines'][turn.line_index - 1].get('quantity') == row[2]
                for row in expected_snap
            )
        )
        hints.pop('pending_price_choice', None)
        if not valid_choice:
            if previous:
                save(context, draft, previous)
            return ['Lựa chọn dòng sửa giá cũ không còn hiệu lực vì danh sách dòng đã thay đổi. Vui lòng nêu rõ sản phẩm và đơn giá cần sửa.']
    elif turn.line_index_explicit and turn.price_unit is not None and payload.get('lines') and turn.line_index > len(payload['lines']):
        return [f'Nháp chỉ có {len(payload["lines"])} dòng; không thể sửa dòng {turn.line_index}.']

    # Handle explicit line DELETE safely (BG-08, BG-24..26) before mutating or looking up lines.
    if turn.line_operation == 'delete':
        lines_now = payload.get('lines') or []
        if not lines_now:
            return ['Nháp hiện không có dòng sản phẩm nào để xóa.']
        target_del = None
        if turn.line_index_explicit:
            if not (1 <= turn.line_index <= len(lines_now)):
                return [f'Nháp chỉ có {len(lines_now)} dòng; không tìm thấy dòng {turn.line_index} để xóa.']
            target_del = turn.line_index
        elif turn.product_query:
            q_norm = plain(turn.product_query)
            tok_re = re.compile(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])')
            exact_m, tok_m = [], []
            for i, _ln in enumerate(lines_now, 1):
                lbl = plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '')
                if lbl == q_norm:
                    exact_m.append(i)
                elif lbl and tok_re.search(lbl):
                    tok_m.append(i)
            matches = exact_m or tok_m
            if len(matches) == 1:
                target_del = matches[0]
            elif len(matches) > 1:
                return [f'Có nhiều dòng khớp “{turn.product_query}”. Vui lòng nêu rõ số dòng cần xóa.']
            else:
                return [f'Không tìm thấy “{turn.product_query}” trong nháp hiện tại nên tôi chưa xóa dòng nào.']
        elif len(lines_now) == 1:
            target_del = 1
        else:
            return ['Chưa rõ bạn muốn xóa dòng nào. Vui lòng nêu rõ số dòng hoặc tên sản phẩm.']
        removed_label = hints.get(f'product_label_{target_del}') or hints.get(f'product_query_{target_del}') or f'dòng {target_del}'
        _reindex_lines_after_delete(payload, hints, target_del)
        saved_del = save(context, draft, previous) if previous else None
        if not saved_del:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        if not saved_del['quotation_data'].get('lines'):
            return [f'Đã xóa {removed_label}. Nháp hiện chưa còn sản phẩm nào; bạn muốn thêm sản phẩm gì?']
        return await prepare(context)

    # Handle explicit line REPLACE safely (BG-12, BG-32): never drop the old product until Odoo finds the new one!
    pending_product_replacements = []
    if turn.line_operation == 'replace' and turn.product_query:
        lines_now = payload.get('lines') or []
        if not lines_now:
            return ['Nháp chưa có sản phẩm nào để đổi. Bạn muốn thêm sản phẩm nào?']
        rep_idx = None
        if turn.line_index_explicit:
            if not (1 <= turn.line_index <= len(lines_now)):
                return [f'Nháp chỉ có {len(lines_now)} dòng; không tìm thấy dòng {turn.line_index}.']
            rep_idx = turn.line_index
        elif turn.replace_target_query:
            q_norm = plain(turn.replace_target_query)
            tok_re = re.compile(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])')
            matches = [
                i for i, _ln in enumerate(lines_now, 1)
                if plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '')
                and (plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '') == q_norm
                     or tok_re.search(plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '')))
            ]
            if len(matches) == 1:
                rep_idx = matches[0]
            elif len(matches) > 1:
                return [f'Có nhiều dòng khớp “{turn.replace_target_query}”. Vui lòng nêu rõ số dòng cần đổi.']
            else:
                return [f'Không tìm thấy “{turn.replace_target_query}” trong nháp hiện tại nên tôi vẫn giữ nguyên nháp.']
        elif len(lines_now) == 1:
            rep_idx = 1
        else:
            return ['Chưa rõ bạn muốn đổi dòng sản phẩm nào. Vui lòng nêu rõ sản phẩm cũ hoặc số dòng.']
        pending_product_replacements.append((rep_idx, turn.product_query))

    # P0-01 (zero manual price): collect ALL zero-price lines in this turn (Situation 5!).
    # Defer asking until AFTER pricelist/references are verified & saved!
    pending_zero_requests = []
    for line in [turn, *(turn.line_updates or [])]:
        if (turn.pricelist_query and line.product_query and not line.quantity
                and plain(line.product_query) == plain(turn.pricelist_query)):
            continue
        if line.price_unit == 0:
            pending_zero_requests.append(line)

    # Clear pending_price_input once a valid price update arrives, and clear matching zero-price entry.
    if turn.price_unit is not None and turn.price_unit > 0:
        hints.pop('pending_price_input', None)
        _t_li = turn.line_index if turn.line_index_explicit else (1 if len(payload.get('lines') or []) == 1 else None)
        _rz = list(hints.get('pending_zero_prices') or [])
        if _rz and _t_li is not None:
            _rz = [it for it in _rz if it.get('line_index') != _t_li]
            if _rz:
                hints['pending_zero_prices'] = _rz
                hints['pending_zero_price'] = _rz[0]
            else:
                hints.pop('pending_zero_prices', None)
                hints.pop('pending_zero_price', None)
        elif isinstance(hints.get('pending_zero_price'), dict) and _t_li is not None and hints['pending_zero_price'].get('line_index') == _t_li:
            hints.pop('pending_zero_price', None)

    # Defer explicitly requested non-zero manual prices when a pricelist lookup/switch happens
    # in the same turn, so save_reference clears old manual prices FIRST and new prices apply AFTER.
    defer_nonzero_for_pricelist = bool(hints.get('pricelist_lookup_pending') or (turn.selected_id and (hints.get('selection') or {}).get('kind') == 'pricelists'))
    deferred_nonzero_prices = []

    # P1-05: Record invalid_quantities queue while saving all valid facts from the same turn.
    pending_bad_qtys = list(hints.get('pending_invalid_quantities') or [])
    if turn.invalid_quantities:
        for bad in turn.invalid_quantities:
            entry = bad.model_dump(exclude_none=True)
            if not any(
                (p.get('product_query') or '').casefold() == (entry.get('product_query') or '').casefold()
                and p.get('raw') == entry.get('raw')
                for p in pending_bad_qtys
            ):
                pending_bad_qtys.append(entry)
        hints['pending_invalid_quantities'] = pending_bad_qtys

    # P1-05: When user replies with a valid positive integer while invalid_quantities are pending,
    # apply it to the matching bad line (or update price+qty together when both are supplied!).
    applied_pending_bad_qty = False
    if pending_bad_qtys and turn.quantity is not None and not turn.line_updates and not turn.invalid_quantities:
        match_pos = None
        if turn.product_query:
            q_norm = plain(turn.product_query)
            for idx_b, bad in enumerate(pending_bad_qtys):
                if plain(bad.get('product_query') or '') == q_norm:
                    match_pos = idx_b
                    break
            if match_pos is None:
                details = '; '.join(
                    f"“{item['product_query']}” ({item['raw']})" if item.get('product_query') else f"({item.get('raw')})"
                    for item in pending_bad_qtys
                )
                return [f'Không tìm thấy “{turn.product_query}” trong các dòng cần sửa số lượng ({details}). Nháp vẫn được giữ nguyên; vui lòng nêu đúng sản phẩm cần sửa số lượng.']
        else:
            match_pos = 0
        bad_item = pending_bad_qtys.pop(match_pos)
        if pending_bad_qtys:
            hints['pending_invalid_quantities'] = pending_bad_qtys
        else:
            hints.pop('pending_invalid_quantities', None)
        target_name = turn.product_query or bad_item.get('product_query')
        existing_idx = None
        if target_name:
            for i, _ln in enumerate(payload['lines'], 1):
                if plain(hints.get(f'product_query_{i}') or hints.get(f'product_label_{i}') or '') == plain(target_name):
                    existing_idx = i
                    break
        if existing_idx is None:
            existing_idx = bad_item.get('line_index') if isinstance(bad_item.get('line_index'), int) and 1 <= bad_item['line_index'] <= len(payload['lines']) else len(payload['lines']) + 1
            while len(payload['lines']) < existing_idx:
                payload['lines'].append({})
            if target_name:
                hints[f'product_query_{existing_idx}'] = target_name
        payload['lines'][existing_idx - 1]['quantity'] = turn.quantity
        if turn.price_unit is not None and turn.price_unit > 0:
            payload['lines'][existing_idx - 1]['price_unit'] = float(turn.price_unit)
            payload['lines'][existing_idx - 1]['price_confirmed'] = True
            payload['lines'][existing_idx - 1]['use_catalog_price'] = False
        elif bad_item.get('requested_zero_price') and turn.price_unit is None:
            pending_zero_requests.append(turn.model_copy(update={'line_index': existing_idx, 'line_index_explicit': True, 'price_unit': 0.0}))
        hints.pop('preview_pricing', None)
        hints.pop('preview_digest', None)
        hints.pop('pending_zero_price', None)
        hints.pop('pending_zero_prices', None)
        hints.pop('pending_price_input', None)
        applied_pending_bad_qty = True

    if not applied_pending_bad_qty and not pending_product_replacements:
        for line in [turn, *(turn.line_updates or [])]:
            if (turn.pricelist_query and line.product_query and not line.quantity
                    and plain(line.product_query) == plain(turn.pricelist_query)):
                continue
            # BG-33, BG-34, BG-38..43: Handle explicit ADD without overwriting line 1!
            if getattr(line, 'line_operation', None) == 'add' and line.product_query:
                q_norm = plain(line.product_query)
                matching_existing = [
                    i for i, _ln in enumerate(payload['lines'], 1)
                    if plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '')
                    and (plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '') == q_norm
                         or re.search(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])', plain(hints.get(f'product_label_{i}') or hints.get(f'product_query_{i}') or '')))
                ]
                if len(matching_existing) == 1 and line.quantity is not None:
                    ex_i = matching_existing[0]
                    ex_line = payload['lines'][ex_i - 1]
                    same_price = line.price_unit is None or ex_line.get('price_unit') == line.price_unit
                    same_tax = line.tax_ids is None or ex_line.get('tax_ids') == line.tax_ids
                    if same_price and same_tax:
                        ex_line['quantity'] = float(ex_line.get('quantity') or 0) + float(line.quantity)
                        hints.pop('preview_pricing', None)
                        hints.pop('preview_digest', None)
                        _record_last_ref(hints, draft, ex_i)
                        continue
                new_idx = len(payload['lines']) + 1
                payload['lines'].append({})
                hints[f'product_query_{new_idx}'] = line.product_query
                add_copy = line.model_copy(update={'line_index': new_idx, 'line_index_explicit': True, 'line_operation': None})
                if add_copy.price_unit == 0:
                    add_copy = add_copy.model_copy(update={'price_unit': None, 'price_confirmed': None})
                elif defer_nonzero_for_pricelist and add_copy.price_unit is not None and add_copy.price_unit > 0:
                    deferred_nonzero_prices.append((new_idx, float(add_copy.price_unit), bool(add_copy.price_confirmed)))
                    add_copy = add_copy.model_copy(update={'price_unit': None, 'price_confirmed': None})
                apply_line_facts(add_copy, payload, hints)
                _record_last_ref(hints, draft, new_idx)
                continue
            if line.price_unit == 0:
                # Never apply 0 before explicit confirmation, BUT still save quantity/other valid facts on the same turn!
                safe_line = line.model_copy(update={'price_unit': None, 'price_confirmed': None})
                if safe_line.quantity is not None:
                    prev_line = payload['lines'][safe_line.line_index - 1] if safe_line.line_index <= len(payload['lines']) else {}
                    if prev_line.get('quantity') != safe_line.quantity:
                        hints.pop('preview_pricing', None)
                        hints.pop('preview_digest', None)
                apply_line_facts(safe_line, payload, hints)
                if getattr(line, 'line_index_explicit', False):
                    _record_last_ref(hints, draft, line.line_index)
                continue
            if defer_nonzero_for_pricelist and line.price_unit is not None and line.price_unit > 0:
                deferred_nonzero_prices.append((line.line_index, float(line.price_unit), bool(line.price_confirmed)))
                line_copy = line.model_copy(update={'price_unit': None, 'price_confirmed': None})
                apply_line_facts(line_copy, payload, hints)
                continue
            prev_line = payload['lines'][line.line_index - 1] if line.line_index <= len(payload['lines']) else {}
            qty_changed = line.quantity is not None and prev_line.get('quantity') != line.quantity
            prod_changed = line.product_query is not None and plain(hints.get(f'product_query_{line.line_index}') or '') != plain(line.product_query)
            if qty_changed or prod_changed:
                # Situation 4: if pending_price_input is active and ONLY quantity changed, KEEP waiting for price!
                p_in = hints.get('pending_price_input')
                if qty_changed and not prod_changed and line.price_unit is None and isinstance(p_in, dict) and p_in.get('line_index') == line.line_index:
                    p_in['quantity'] = line.quantity
                    hints.pop('preview_pricing', None)
                    hints.pop('preview_digest', None)
                else:
                    hints.pop('pending_price_input', None)
                    hints.pop('pending_price_choice', None)
                    hints.pop('preview_pricing', None)
                    hints.pop('preview_digest', None)
                # Situation 5: if pending_zero_price was waiting on this line and ONLY quantity changed,
                # queue a fresh zero-price confirmation with the NEW quantity!
                old_z = hints.get('pending_zero_prices') or ([hints['pending_zero_price']] if isinstance(hints.get('pending_zero_price'), dict) else [])
                matching_z = [it for it in old_z if it.get('line_index') == line.line_index]
                if qty_changed and not prod_changed and line.price_unit is None and matching_z:
                    pending_zero_requests.append(line.model_copy(update={'price_unit': 0.0}))
                hints.pop('pending_zero_price', None)
                hints.pop('pending_zero_prices', None)
            apply_line_facts(line, payload, hints)
            # B2 (R02): Only remember last_referenced on an explicit single-line reference,
            # never while adding/creating multiple product lines in one message.
            explicit_single_line = (
                len(turn.line_updates or []) <= 1
                and not (turn.line_updates and line is turn)
                and (line.line_index_explicit or line.price_unit is not None)
                and turn.action != 'start'
            )
            if explicit_single_line:
                _record_last_ref(hints, draft, line.line_index)
    quarantine_price_candidate(draft, session(context).get('history') or [])
    pending = hints.get('selection')
    if turn.selected_id:
        stale_draft = pending and pending.get('draft_id') and pending['draft_id'] != draft.get('draft_id')
        stale_company = pending and pending.get('company_id') and payload.get('company_id') and pending['company_id'] != payload['company_id']
        if not pending or stale_draft or stale_company or time.time() - pending.get('at', 0) > 1800 or turn.selected_id not in pending['ids']:
            return ['Hãy tra cứu hoặc chọn lại từ danh sách hiện tại. Lựa chọn này không còn hợp lệ.']
        candidates = ((session(context).get('last_read') or {}).get('business_candidates_' + pending['kind']) or {})
        row = next((row for row in candidates.get('data', {}).get('items', []) if row['id'] == turn.selected_id), None)
        save_reference(draft, pending['kind'], pending['line_index'], row or {'id': turn.selected_id})
        if pending['kind'] == 'pricelists':
            quarantine_price_candidate(draft, session(context).get('history') or [])
    if turn.use_customer_addresses is True:
        if not payload.get('partner_id'):
            return ['Hãy chọn khách hàng trước để dùng địa chỉ của khách hàng đó.']
        address_fields = {'partner_invoice_id', 'partner_shipping_id'}
        correction = json.loads(prior.get('result_json') or '{}') if prior and prior['status'] == 'failed' else {}
        requested = address_fields.intersection(correction.get('missing_fields') or [])
        for field in requested or address_fields:
            payload[field] = payload['partner_id']
    saved = previous if draft == previous else save(context, draft, previous)
    if not saved:
        return ['Nháp đã thay đổi. Vui lòng xem lại trước khi sửa.']
    if turn.delivery_date:
        return ['Bạn vừa cung cấp một ngày lịch. Thời gian giao hàng cần số ngày, ví dụ 10 ngày.']

    references = []
    if pending_customer_lookup:
        references.append(('partners', pending_customer_lookup, 1))
    elif not payload.get('partner_id') and hints.get('customer_query'):
        references.append(('partners', hints['customer_query'], 1))
    if hints.get('payment_term_query') and not payload.get('payment_term_id'):
        references.append(('payment_terms', hints['payment_term_query'], 1))
    for rep_idx, rep_q in pending_product_replacements:
        references.append(('products', rep_q, rep_idx))
    references.extend(('products', hints[f'product_query_{index}'], index)
                      for index, line in enumerate(payload['lines'], 1)
                      if not line.get('product_id') and hints.get(f'product_query_{index}')
                      and not hints.get(f'product_query_{index}_needs_confirmation'))
    if hints.get('pricelist_query') and (not payload.get('pricelist_id') or hints.get('pricelist_lookup_pending')):
        references.append(('pricelists', hints['pricelist_query'], 1))
    # Each Gateway lookup validates the same Odoo user. Space the reads so one
    # Telegram update cannot burst several account checks into Odoo at once.
    lookup_results = []
    for kind, query, _ in references:
        data = await lookup_reference(context, kind, query, payload)
        lookup_results.append(data)
        if not isinstance(data.get('items'), list):
            break
    # Count product lookups in this turn so B2 (R02) never auto-selects the last looked-up product.
    product_lookup_count = sum(1 for k, _q, _i in references if k == 'products')
    for (kind, query, index), data in zip(references, lookup_results):
        if not isinstance(data.get('items'), list):
            if pending_customer_lookup and kind == 'partners' and query == pending_customer_lookup:
                fail_d = copy.deepcopy(saved)
                fail_d.setdefault('quotation_hints', {})['pending_customer_change'] = {
                    'query': query,
                    'previous_partner_id': fail_d['quotation_data'].get('partner_id'),
                    'previous_partner_label': fail_d['quotation_hints'].get('partner_label'),
                    'draft_id': fail_d.get('draft_id'),
                }
                save(context, fail_d, saved)
            if data.get('http_status') == 429:
                return ['Đã giữ nguyên nháp; chưa tạo báo giá. Odoo đang giới hạn truy vấn. Vui lòng chờ rồi nhắn "xem báo giá" để tra cứu tiếp.']
            return ['Đã lưu nháp. Tra cứu Odoo chưa hoàn tất: ' + str(data.get('message', 'hãy thử lại.'))]
        rows = data['items']
        if not rows:
            if pending_customer_lookup and kind == 'partners' and query == pending_customer_lookup:
                fail_d = copy.deepcopy(saved)
                old_lbl = fail_d['quotation_hints'].get('partner_label') or fail_d['quotation_hints'].get('customer_query') or fail_d['quotation_data'].get('partner_id')
                fail_d.setdefault('quotation_hints', {})['pending_customer_change'] = {
                    'query': query,
                    'previous_partner_id': fail_d['quotation_data'].get('partner_id'),
                    'previous_partner_label': old_lbl,
                    'draft_id': fail_d.get('draft_id'),
                }
                save(context, fail_d, saved)
                confirmation_service.cancel_pending_draft_confirmations(
                    user_id=context.user_id, chat_id=context.chat_id,
                    telegram_binding_id=context.telegram_binding_id or 'default', draft_id=saved['draft_id'],
                )
                return [f"Không tìm thấy {query!r} trong Odoo. Tôi vẫn giữ khách hàng “{old_lbl}” và tạm khóa xác nhận. Hãy cung cấp tên khách hàng chính xác hoặc trả lời “giữ khách hàng cũ”."]
            return [f'Không tìm thấy {query!r} trong Odoo. Hãy cung cấp tên hoặc mã chính xác.']
        resolved = data.get('resolved_query') or query
        if kind == 'pricelists':
            key = pricelist_name_key(resolved)
            exact = [row for row in rows if key and key in {
                pricelist_name_key(row.get(field)) for field in ('name', 'display_name')
            }]
        else:
            exact = [row for row in rows if resolved.strip().casefold() in {
                str(row.get(field) or '').strip().casefold() for field in ('name', 'display_name', 'default_code')
            }]
        choices = exact if kind == 'pricelists' and len(exact) > 1 else rows
        remember(context, f'business_candidates_{kind}', {'kind': kind, 'data': {**data, 'items': choices},
                                                            'observed_at': time.time()})
        draft = copy.deepcopy(saved)
        if data.get('company_id'):
            draft['quotation_data'].setdefault('company_id', data['company_id'])
        if (kind == 'pricelists' and len(exact) == 1) or (len(rows) == 1 and data.get('exact_match_unique') is True) or (len(rows) == 1 and data.get('unique_query_match') is True and not (kind == 'pricelists' and len(exact) > 1)):
            chosen_row = exact[0] if exact else rows[0]
            if kind == 'partners' and pending_customer_lookup and query == pending_customer_lookup:
                draft['quotation_hints']['customer_query'] = query
                draft['quotation_hints'].pop('pending_customer_change', None)
                for field in ('partner_invoice_id', 'partner_shipping_id'):
                    draft['quotation_data'].pop(field, None)
            elif kind == 'partners':
                draft['quotation_hints'].pop('pending_customer_change', None)
            if kind == 'products' and any(r_i == index and r_q == query for r_i, r_q in pending_product_replacements):
                line_obj = draft['quotation_data']['lines'][index - 1]
                for dep_k in ('price_unit', 'price_confirmed', 'use_catalog_price', 'tax_ids', 'uom_id', 'name'):
                    line_obj.pop(dep_k, None)
                draft['quotation_hints'][f'product_query_{index}'] = query
            save_reference(draft, kind, index, chosen_row)
            # B2 (R02): NEVER record last_referenced just because a product was looked up last during multi-line creation!
            if kind == 'products' and product_lookup_count == 1 and turn.action != 'start':
                _record_last_ref(draft['quotation_hints'], draft, index)
        else:
            if kind == 'partners' and pending_customer_lookup and query == pending_customer_lookup:
                draft['quotation_hints']['customer_query'] = query
            if kind == 'products' and any(r_i == index and r_q == query for r_i, r_q in pending_product_replacements):
                draft['quotation_hints'][f'product_query_{index}'] = query
            draft['quotation_hints']['selection'] = {
                'kind': kind,
                'line_index': index,
                'ids': [row['id'] for row in choices],
                'query': query,
                'offset': int(data.get('offset') or 0),
                'limit': int(data.get('limit') or 10),
                'has_more': bool(data.get('has_more')),
                'total_candidates': data.get('total_candidates'),
                'draft_id': draft.get('draft_id'),
                'company_id': draft['quotation_data'].get('company_id') or data.get('company_id'),
                'at': time.time(),
            }
        saved = save(context, draft, saved)
        if not saved:
            return ['Nháp đã thay đổi trong lúc tra cứu. Vui lòng xem lại.']
        if draft['quotation_hints'].get('selection'):
            label = 'khách hàng' if kind == 'partners' else 'bảng giá' if kind == 'pricelists' else 'điều khoản thanh toán' if kind == 'payment_terms' else f'sản phẩm dòng {index}'
            def _opt_label(row):
                base = str(row.get('display_name') or row.get('name') or '')
                if kind == 'partners':
                    extras = [
                        str(row.get(k)).strip()
                        for k in ('function', 'email', 'phone', 'mobile')
                        if row.get(k) and isinstance(row.get(k), str) and str(row.get(k)).strip()
                    ]
                    if extras:
                        return f"{base} ({' | '.join(extras)})"
                return base
            options = '\n'.join(f"{number}. {_opt_label(row)}" for number, row in enumerate(choices, 1))
            more_hint = _format_page_hint(label, len(choices), int(data.get('offset') or 0), data)
            return [f'Bạn muốn chọn {label} nào trong Odoo? Trả lời bằng số thứ tự của danh sách này.\n{options}{more_hint}']
    if deferred_nonzero_prices and saved.get('quotation_data', {}).get('pricelist_id'):
        p_draft = copy.deepcopy(saved)
        p_lines = p_draft['quotation_data'].get('lines') or []
        applied_any = False
        for li, pv, pc in deferred_nonzero_prices:
            if 1 <= li <= len(p_lines):
                p_lines[li - 1]['price_unit'] = pv
                p_lines[li - 1]['price_confirmed'] = True if pc else True
                p_lines[li - 1]['use_catalog_price'] = False
                applied_any = True
        if applied_any:
            p_draft.setdefault('quotation_hints', {}).pop('preview_pricing', None)
            p_draft.setdefault('quotation_hints', {}).pop('preview_digest', None)
            p_draft.setdefault('quotation_hints', {}).pop('manual_prices_replaced', None)
            saved_p = save(context, p_draft, saved)
            if saved_p:
                saved = saved_p
    if saved.get('quotation_hints', {}).get('pending_invalid_quantities'):
        bad_list = saved['quotation_hints']['pending_invalid_quantities']
        details = '; '.join(
            f"“{item['product_query']}” ({item['raw']})" if item.get('product_query') else f"({item.get('raw')})"
            for item in bad_list
        )
        return [f'Số lượng chưa hợp lệ cho: {details}. Chỉ nhận số nguyên dương (ví dụ: 10, 1.000, 2.500; không nhận số thập phân như 1,5, 0 hay số âm). Các thông tin hợp lệ khác đã được giữ nguyên; vui lòng nhập lại số lượng cho dòng đầu tiên bị lỗi.']
    # P0-01 + Situation 5: Queue ALL zero-price lines individually, bound to verified pricelist_id & version!
    if pending_zero_requests:
        z_draft = copy.deepcopy(saved)
        z_payload = z_draft['quotation_data']
        z_hints = z_draft.setdefault('quotation_hints', {})
        z_hints.pop('pending_price_input', None)
        lines_now = z_payload.get('lines') or []
        next_ver = saved['version'] + 1
        built_z = []
        for req_line in pending_zero_requests:
            target_idx = req_line.line_index
            if len(lines_now) > 1 and not req_line.line_index_explicit and not req_line.product_query:
                return ['Chưa rõ bạn muốn đặt đơn giá 0 đồng cho dòng nào. Vui lòng nêu rõ sản phẩm hoặc số dòng.']
            if req_line.product_query and lines_now and not req_line.line_index_explicit:
                q_norm = plain(req_line.product_query)
                tok_re = re.compile(rf'(?<![a-z0-9]){re.escape(q_norm)}(?![a-z0-9])')
                matches = [
                    i for i, _ln in enumerate(lines_now, 1)
                    if plain(z_hints.get(f'product_label_{i}') or z_hints.get(f'product_query_{i}') or '')
                    and (q_norm == plain(z_hints.get(f'product_label_{i}') or z_hints.get(f'product_query_{i}') or '')
                         or tok_re.search(plain(z_hints.get(f'product_label_{i}') or z_hints.get(f'product_query_{i}') or '')))
                ]
                if len(matches) == 1:
                    target_idx = matches[0]
                elif len(matches) == 0:
                    return [f'Không tìm thấy “{req_line.product_query}” trong nháp hiện tại để đặt đơn giá 0 đồng.']
                else:
                    return [f'Có nhiều dòng khớp “{req_line.product_query}”. Vui lòng nêu rõ số dòng cần đặt đơn giá 0 đồng.']
            if not (1 <= target_idx <= len(lines_now)):
                return ['Chưa có dòng sản phẩm tương ứng để đặt đơn giá 0 đồng. Vui lòng kiểm tra lại nháp.']
            if any(it['line_index'] == target_idx for it in built_z):
                continue
            target_line = lines_now[target_idx - 1]
            prod_label = z_hints.get(f'product_label_{target_idx}') or z_hints.get(f'product_query_{target_idx}') or f'sản phẩm dòng {target_idx}'
            built_z.append({
                'token': secrets.token_hex(12),
                'user_id': context.user_id,
                'draft_id': z_draft['draft_id'],
                'draft_version': next_ver,
                'line_index': target_idx,
                'product_id': target_line.get('product_id'),
                'product_label': prod_label,
                'quantity': target_line.get('quantity'),
                'pricelist_id': z_payload.get('pricelist_id'),
            })
        z_hints['pending_zero_prices'] = built_z
        z_hints['pending_zero_price'] = built_z[0]
        if not save(context, z_draft, saved):
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return [_zero_price_prompt_message(built_z[0], z_hints, len(built_z))]
    # Situation 4: If pending_price_input is STILL active (e.g. user changed qty from 2 to 5 while choosing 150k vs 160k),
    # keep confirmation locked and re-ask the unresolved price question!
    if isinstance(saved.get('quotation_hints', {}).get('pending_price_input'), dict) and saved['quotation_hints']['pending_price_input'].get('line_index'):
        from app.business.workflow import pending_question_prompt
        pq = pending_question_prompt(saved)
        if pq:
            return [f'{pq}\n\n{quote_details(saved, only_filled=True)}']
    if not saved['quotation_data'].get('pricelist_id') and saved['quotation_data'].get('partner_id') and saved['quotation_data'].get('lines') and all(line.get('product_id') for line in saved['quotation_data']['lines']):
        return [await ask_pricelist(context, saved)]
    if saved != previous:
        resumed = await resume_quote(context, saved, prior)
        if resumed:
            return resumed
    return await prepare(context)
