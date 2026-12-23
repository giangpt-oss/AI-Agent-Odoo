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


def quote_details(draft, *, only_filled=False):
    data = draft['quotation_data']
    hints = draft.get('quotation_hints', {})
    details = []
    customer_val = hints.get('partner_label') or hints.get('customer_query') or data.get('partner_id')
    if customer_val or not only_filled:
        details.append('Khách hàng: ' + str(customer_val or 'chưa nhập'))
    pricelist_val = hints.get('pricelist_label')
    if pricelist_val or not only_filled:
        details.append('Bảng giá: ' + str(pricelist_val or 'chưa chọn'))
    payment_val = hints.get('payment_term_label') or hints.get('payment_term_query')
    if payment_val or not only_filled:
        details.append('Điều khoản thanh toán: ' + str(payment_val or 'chưa chọn'))
    for index, line in enumerate(data.get('lines', []), 1):
        product = hints.get(f'product_label_{index}') or hints.get(f'product_query_{index}') or line.get('product_id')
        quantity = line.get('quantity')
        if only_filled and not product and not quantity:
            continue
        product = product or 'chưa nhập'
        quantity = quantity or 'chưa nhập'
        price = 'giá niêm yết Odoo' if line.get('use_catalog_price') else line.get('price_unit', 'theo bảng giá Odoo')
        taxes = line.get('tax_ids')
        tax_label = 'theo Odoo' if taxes is None else ', '.join(map(str, taxes)) if taxes else 'không thuế'
        details.append(f"Dòng {index}: {product} | Số lượng: {quantity} | Đơn giá: {price} | Thuế: {tax_label}")
        if line.get('name'):
            details.append('Mô tả: ' + line['name'])
        if line.get('uom_id'):
            details.append(f"Đơn vị tính (ID): {line['uom_id']}")
        if 'customer_lead' in line:
            details.append(f"Thời gian giao hàng: {line['customer_lead']} ngày.")
        for name, value in line.get('custom_fields', {}).items():
            details.append(f"{name}: {value}")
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


def save_reference(draft, kind, index, row):
    payload, hints = draft['quotation_data'], draft['quotation_hints']
    label = row.get('display_name') or row.get('name') or str(row['id'])
    if kind == 'partners':
        payload['partner_id'] = row['id']
        hints['partner_label'] = label
    elif kind == 'payment_terms':
        payload['payment_term_id'] = row['id']
        hints['payment_term_label'] = label
    elif kind == 'pricelists':
        if payload.get('pricelist_id') and payload['pricelist_id'] != row['id']:
            for line in payload.get('lines', []):
                for field in ('price_unit', 'price_confirmed', 'use_catalog_price'):
                    line.pop(field, None)
        payload['pricelist_id'] = row['id']
        hints['pricelist_label'] = label
        hints.pop('pricelist_lookup_pending', None)
    else:
        payload['lines'][index - 1]['product_id'] = row['id']
        hints[f'product_label_{index}'] = label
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


async def lookup_reference(context, kind, query, payload):
    params = {'kind': kind, 'query': query, **({'company_id': payload['company_id']} if payload.get('company_id') else {})}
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


async def ask_pricelist(context, draft):
    """Show only price lists visible to this sale user in the draft company."""
    payload = draft['quotation_data']
    data = await lookup_reference(context, 'pricelists', '', payload)
    rows = data.get('items') if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return 'Chưa đọc được danh mục bảng giá từ Odoo. Bạn có thể nhập tên bảng giá để tôi tra cứu lại.'
    if not rows:
        return 'Odoo không trả về bảng giá khả dụng cho tài khoản và công ty này. Hãy kiểm tra quyền hoặc nhập tên bảng giá để tra cứu.'
    remember(context, 'business_candidates_pricelists',
             {'kind': 'pricelists', 'data': data, 'observed_at': time.time()})
    updated = copy.deepcopy(draft)
    updated['quotation_hints']['selection'] = {
        'kind': 'pricelists', 'line_index': 1, 'ids': [row['id'] for row in rows], 'at': time.time()}
    if not save(context, updated, draft):
        return 'Nháp đã thay đổi. Hãy xem lại bảng giá trước khi chọn.'
    options = '\n'.join(f"{number}. {row.get('display_name') or row.get('name')}"
                        for number, row in enumerate(rows, 1))
    return 'Bạn muốn dùng bảng giá nào trong Odoo? Trả lời bằng số thứ tự hoặc tên bảng giá.\n' + options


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
        reopened = copy.deepcopy(previous)
        reopened.setdefault('quotation_hints', {})['optional'] = {
            'phase': 'menu', 'queue': [], 'candidates': [], 'button_token': secrets.token_hex(12)}
        saved = save(context, reopened, previous)
        if not saved:
            return ['Nháp đã thay đổi. Vui lòng thử lại.']
        return await prepare(context)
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
    if turn.customer_query is not None:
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
    payload.update(order_facts)
    if turn.custom_fields:
        payload.setdefault('custom_fields', {}).update(turn.custom_fields)
    from app.business.quote_fallback import plain
    for line in [turn, *(turn.line_updates or [])]:
        if (turn.pricelist_query and line.product_query and not line.quantity
                and plain(line.product_query) == plain(turn.pricelist_query)):
            continue
        apply_line_facts(line, payload, hints)
    quarantine_price_candidate(draft, session(context).get('history') or [])
    pending = hints.get('selection')
    if turn.selected_id:
        if not pending or time.time() - pending.get('at', 0) > 1800 or turn.selected_id not in pending['ids']:
            return ['Hãy tra cứu hoặc chọn lại từ danh sách hiện tại. ID này chưa xác minh.']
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
    if not payload.get('partner_id') and hints.get('customer_query'):
        references.append(('partners', hints['customer_query'], 1))
    if hints.get('payment_term_query') and not payload.get('payment_term_id'):
        references.append(('payment_terms', hints['payment_term_query'], 1))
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
    for (kind, query, index), data in zip(references, lookup_results):
        if not isinstance(data.get('items'), list):
            if data.get('http_status') == 429:
                return ['Đã giữ nguyên nháp; chưa tạo báo giá. Odoo đang giới hạn truy vấn. Vui lòng chờ rồi nhắn "xem báo giá" để tra cứu tiếp.']
            return ['Đã lưu nháp. Tra cứu Odoo chưa hoàn tất: ' + str(data.get('message', 'hãy thử lại.'))]
        rows = data['items']
        if not rows:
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
            save_reference(draft, kind, index, exact[0] if exact else rows[0])
        else:
            draft['quotation_hints']['selection'] = {'kind': kind, 'line_index': index,
                'ids': [row['id'] for row in choices], 'at': time.time()}
        saved = save(context, draft, saved)
        if not saved:
            return ['Nháp đã thay đổi trong lúc tra cứu. Vui lòng xem lại.']
        if draft['quotation_hints'].get('selection'):
            label = 'khách hàng' if kind == 'partners' else 'bảng giá' if kind == 'pricelists' else 'điều khoản thanh toán' if kind == 'payment_terms' else f'sản phẩm dòng {index}'
            options = '\n'.join(f"{number}. {row.get('display_name') or row.get('name')} (ID {row['id']})" for number, row in enumerate(choices, 1))
            more_hint = ''
            if data.get('has_more'):
                total = data.get('total_candidates')
                total_str = f'trong {total}+ kết quả khớp' if isinstance(total, int) and total > len(choices) else 'phù hợp nhất'
                more_hint = f'\n(Đang hiển thị {len(choices)} {label} phù hợp nhất {total_str}. Nếu chưa có đúng mục bạn cần, hãy nhập thêm tên/tỉnh/mã cụ thể hơn để lọc tiếp.)'
            return [f'Bạn muốn chọn {label} nào trong Odoo? Trả lời bằng số thứ tự của danh sách này.\n{options}{more_hint}']
    if not saved['quotation_data'].get('pricelist_id') and saved['quotation_data'].get('partner_id') and saved['quotation_data'].get('lines') and all(line.get('product_id') for line in saved['quotation_data']['lines']):
        return [await ask_pricelist(context, saved)]
    if saved != previous:
        resumed = await resume_quote(context, saved, prior)
        if resumed:
            return resumed
    return await prepare(context)
