"""Optional sale order fields between required facts and creation preview."""
import copy
import re
import secrets
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.business.client import request
from app.business.quote_fallback import plain
from app.business.workflow import session
from app.services.confirmation_service import InlineButtonsMessage


MENU = (
    ('BÁN HÀNG', (
        ('user_id', 'Nhân viên sales'), ('team_id', 'Bộ phận sales'),
        ('require_signature', 'Chữ ký online'), ('require_payment', 'Thanh toán online'),
        ('client_order_ref', 'Tham chiếu khách hàng'), ('tag_ids', 'Thẻ'),
        ('x_studio_thoi_gian_bao_tri', 'Thời gian bảo trì'))),
    ('GIAO HÀNG', (
        ('warehouse_id', 'Kho hàng'), ('incoterm', 'Incoterm'),
        ('incoterm_location', 'Địa điểm Incoterm'), ('picking_policy', 'Chính sách vận chuyển'),
        ('commitment_date', 'Ngày giao hàng'))),
    ('XUẤT HÓA ĐƠN', (
        ('fiscal_position_id', 'Vị trí tài chính'),
        ('preferred_payment_method_line_id', 'Phương thức thanh toán'))),
    ('THEO DÕI', (
        ('origin', 'Chứng từ gốc'), ('opportunity_id', 'Cơ hội'),
        ('campaign_id', 'Chiến dịch'), ('medium_id', 'Phương tiện'),
        ('source_id', 'Nguồn'))),
)
FIELDS = tuple(item for _, group in MENU for item in group)
BY_FIELD = {field: label for field, label in FIELDS}
OPTIONAL_DEFAULTS_VERSION = 2  # Re-read computed Odoo defaults in existing drafts.


def _display(draft, field):
    data = draft.get('quotation_data') or {}
    options = data.get('optional_fields') or {}
    if field not in options and field not in data:
        return None
    value = options[field] if field in options else data[field]
    if value is None or value == '' or (value is False and field not in ('require_signature', 'require_payment')):
        return None
    if field in ('require_signature', 'require_payment'):
        return 'Bật' if value is True else 'Tắt' if value is False else None
    label = ((draft.get('quotation_hints') or {}).get('optional_labels') or {}).get(field)
    if label:
        return str(label)
    if field.endswith('_id') or field == 'tag_ids' or field in ('picking_policy', 'x_studio_thoi_gian_bao_tri', 'commitment_date'):
        return None  # An Odoo ID or selection key is not a display label.
    return str(value)


def menu_text(draft=None, saved=False):
    draft = draft or {}
    lines = ["Ngoài các mục trên bạn muốn sửa mục nào khác?" if saved else
             'Đã đủ thông tin bắt buộc. Bạn có muốn bổ sung mục nào không?', '']
    number = 1
    for group, fields in MENU:
        lines.append(group)
        for field, label in fields:
            display = _display(draft, field)
            lines.append(f'{number}. {label}: {display}' if display is not None else f'{number}. {label}')
            number += 1
        lines.append('')
    lines.extend(['Nhập số mục muốn thay đổi, ví dụ 1.' if saved else
                  'Nhập số mục muốn bổ sung hoặc thay đổi, ví dụ 1, 7, 12.'])
    if not saved:
        lines.append('Bấm Bỏ qua để giữ nguyên thông tin hiện tại và tiếp tục.')
    return '\n'.join(lines)


def saved_menu_text(items, context):
    options, labels = {}, {}
    for field, item in (items or {}).items():
        if field not in BY_FIELD or not isinstance(item, dict):
            continue
        options[field] = item.get('value')
        label = item.get('label')
        if field == 'commitment_date' and isinstance(label, str):
            try:
                label = datetime.strptime(label, '%Y-%m-%d %H:%M:%S').replace(
                    tzinfo=timezone.utc).astimezone(
                        ZoneInfo(context.timezone or 'Asia/Ho_Chi_Minh')).strftime('%d/%m/%Y %H:%M')
            except (ValueError, KeyError):
                label = None
        if label is not None:
            labels[field] = label
    return menu_text({'quotation_data': {'optional_fields': options},
                      'quotation_hints': {'optional_labels': labels}}, saved=True)


def _button_message(context, text):
    draft = session(context).get('active_draft') or {}
    state = (draft.get('quotation_hints') or {}).get('optional') or {}
    token = state.get('button_token')
    if not token or state.get('phase') not in ('menu', 'asking'):
        return text
    label = 'Bỏ qua' if state['phase'] == 'menu' else 'Bỏ qua mục này'
    return InlineButtonsMessage(str(text), [[{'text': label, 'callback_data': 'qskip:' + token}]])


def _save(context, draft, previous):
    from app.business.quote_collector import save
    return save(context, draft, previous)


def default_signature(draft):
    data = draft.get('quotation_data') or {}
    options = data.get('optional_fields') or {}
    return [OPTIONAL_DEFAULTS_VERSION, data.get('company_id'), data.get('partner_id'), options.get('user_id'),
            data.get('pricelist_id'), data.get('payment_term_id'), data.get('fiscal_position_id'),
            [[line.get('product_id'), line.get('quantity')]
             for line in data.get('lines') or []]]


async def hydrate_defaults(context, draft, remote):
    """Freeze verified Odoo defaults so menu, preview and create agree."""
    hints = draft.get('quotation_hints') or {}
    signature = default_signature(draft)
    if hints.get('optional_default_context') == signature:
        return draft, None
    valid = remote.get('status') != 'error' and isinstance(remote.get('items'), dict)
    updated = copy.deepcopy(draft)
    h = updated.setdefault('quotation_hints', {})
    d = updated['quotation_data'].setdefault('optional_fields', {})
    labels = h.setdefault('optional_labels', {})
    auto = h.setdefault('optional_auto_fields', {})
    for field, old_value in list(auto.items()):
        if d.get(field) == old_value:
            d.pop(field, None)
            labels.pop(field, None)
        auto.pop(field, None)
    for field, item in (remote['items'] if valid else {}).items():
        if field not in BY_FIELD or field in d or not isinstance(item, dict):
            continue
        value, label = item.get('value'), item.get('label')
        if label is None or value is None:
            continue
        if field in updated['quotation_data']:
            if value == updated['quotation_data'][field]:
                labels[field] = str(label)
            else:
                labels.pop(field, None)
            continue
        if field == 'commitment_date':
            try:
                label = datetime.strptime(value, '%Y-%m-%d %H:%M:%S').replace(
                    tzinfo=timezone.utc).astimezone(
                        ZoneInfo(context.timezone or 'Asia/Ho_Chi_Minh')).strftime('%d/%m/%Y %H:%M')
            except (TypeError, ValueError, KeyError):
                continue
        d[field] = value
        labels[field] = str(label)
        auto[field] = value
    if valid:
        h['optional_default_context'] = signature
    else:
        h.pop('optional_default_context', None)
    if updated == draft:
        return draft, None
    saved = _save(context, updated, draft)
    return (saved, None) if saved else (None, 'Nháp vừa thay đổi. Hãy xem lại menu tùy chọn trước khi tiếp tục.')


def _param(context, field, query=None, company_id=None):
    payload = {'field': field}
    draft = session(context).get('active_draft') or {}
    company_id = company_id or (draft.get('quotation_data') or {}).get('company_id')
    if company_id:
        payload['company_id'] = company_id
    if query is not None:
        payload['query'] = query
    return payload


def _label_value(value):
    if value is True:
        return 'Bật'
    if value is False:
        return 'Tắt'
    return str(value)


def _summary(draft):
    labels = draft.get('quotation_hints', {}).get('optional_labels', {})
    lines = ['Thông tin tùy chọn đã chọn:']
    for field, value in draft.get('quotation_data', {}).get('optional_fields', {}).items():
        display = _display(draft, field)
        lines.append(f"- {BY_FIELD[field]}: {display}" if display is not None else f"- {BY_FIELD[field]}")
    if len(lines) == 1:
        lines.append('- Chưa bổ sung mục nào.')
    lines.append('Nhập “Thêm mục khác” hoặc “Xong” để xem bản tổng hợp và xác nhận tạo báo giá.')
    return '\n'.join(lines)


def _field_request(text):
    normalized = plain(text)
    if not re.search(r'\b(?:them|bo sung|doi|sua|chinh|xoa)\b', normalized):
        return None
    matches = [field for field, label in FIELDS if re.search(r'(?<!\w)' + re.escape(plain(label)) + r'(?!\w)', normalized)]
    return matches[0] if len(matches) == 1 else None


def _numbers(text):
    normalized = plain(text)
    normalized = re.sub(r'^(?:chon|muc|so)\s+', '', normalized)
    if not re.fullmatch(r'\d+(?:\s*[,; ]\s*\d+)*', normalized):
        return None
    return [int(value) for value in re.findall(r'\d+', normalized)]


SKIP_MENU_PHRASES = {
    '0', 'bo qua', 'xong', 'khong', 'khong nhe', 'khong can', 'khong bo sung',
    'khong them', 'thoi', 'tiep tuc', 'xem truoc', 'xem truoc bao gia',
    'tao luon', 'tao bao gia luon',
}


async def _question(context, field, company_id=None, draft=None):
    spec = await request(context, 'GET', 'quotations/optional-metadata', _param(context, field, company_id=company_id))
    if not spec.get('available'):
        raw_msg = spec.get('message')
        if raw_msg and str(raw_msg).strip().lower() == 'not found':
            raw_msg = f'{BY_FIELD[field]} hiện chưa được bật trên Gateway; bạn có thể nhập “Bỏ qua” để tiếp tục tạo báo giá.'
        return None, raw_msg or f'{BY_FIELD[field]} hiện không khả dụng trên Odoo.'
    label = BY_FIELD[field]
    current = _display(draft or session(context).get('active_draft') or {}, field)
    prefix = f'Giá trị hiện tại của {label}: {current}.\n' if current is not None else ''
    kind = spec['type']
    if kind == 'boolean':
        return spec, prefix + f'{label}: bạn chọn Có hay Không? Có thể nhập “Bỏ qua”.'
    if kind == 'selection':
        options = '\n'.join(f"{i}. {item['label']}" for i, item in enumerate(spec['options'], 1))
        return spec, prefix + f'{label}: chọn một giá trị Odoo bằng số thứ tự hoặc tên:\n{options}\nCó thể nhập “Bỏ qua”.'
    if kind == 'datetime':
        return spec, prefix + f'{label}: nhập ngày và giờ theo giờ Việt Nam, ví dụ 20/12/2026 14:30. Có thể nhập “Bỏ qua”.'
    if kind in ('many2one', 'many2many'):
        return spec, prefix + f'{label}: nhập tên để tra cứu trong Odoo, sau đó chọn ứng viên theo số thứ tự. Có thể nhập “Bỏ qua”.'
    return spec, prefix + f'{label}: nhập giá trị muốn dùng. Có thể nhập “Bỏ qua”.'


async def resolve_value(context, field, text, state, company_id=None):
    """Return (value, display, prompt); value None means keep asking."""
    spec, error = await _question(context, field, company_id)
    if spec is None:
        return None, None, error
    kind = spec['type']
    normalized = plain(text)
    if kind == 'boolean':
        if normalized in ('co', 'co nhe', 'bat', 'bat len', 'yes'):
            return True, 'Có', None
        if normalized in ('khong', 'khong nhe', 'tat', 'tat di', 'no'):
            return False, 'Không', None
        return None, None, f"{BY_FIELD[field]}: vui lòng chọn Có hoặc Không."
    if kind == 'selection':
        options = spec.get('options') or []
        numbers = _numbers(text)
        if numbers and len(numbers) == 1 and 1 <= numbers[0] <= len(options):
            choice = options[numbers[0] - 1]
            return choice['value'], choice['label'], None
        matches = [item for item in options if normalized in (plain(item['label']), plain(str(item['value'])))]
        if len(matches) == 1:
            return matches[0]['value'], matches[0]['label'], None
        return None, None, f"Giá trị {BY_FIELD[field]} chưa hợp lệ.\n" + '\n'.join(f"{i}. {item['label']}" for i, item in enumerate(options, 1))
    if kind in ('many2one', 'many2many'):
        candidates = state.get('candidates') or []
        numbers = _numbers(text)
        if candidates and numbers:
            if any(number < 1 or number > len(candidates) for number in numbers):
                return None, None, f'Hãy chọn số từ 1 đến {len(candidates)} trong danh sách vừa gửi.'
            if kind == 'many2one' and len(numbers) != 1:
                return None, None, 'Mục này chỉ chọn một bản ghi Odoo.'
            chosen = [candidates[number - 1] for number in numbers]
            if len({row['id'] for row in chosen}) != len(chosen):
                return None, None, 'Bạn đã chọn trùng bản ghi. Hãy nhập mỗi số một lần.'
            return ([row['id'] for row in chosen] if kind == 'many2many' else chosen[0]['id'],
                    ', '.join(row['name'] for row in chosen), None)
        query = text.strip()
        if not query or len(query) > 150:
            return None, None, f'Nhập tên {BY_FIELD[field]} để tra cứu Odoo.'
        data = await request(context, 'GET', 'quotations/optional-candidates', _param(context, field, query, company_id))
        if data.get('status') == 'error':
            return None, None, data.get('message') or 'Chưa tra cứu được danh mục Odoo.'
        rows = data.get('items') or []
        if not rows:
            return None, None, f'Chưa thấy {BY_FIELD[field]} trong Odoo. Hãy thử tên khác.'
        if len(rows) == 1 and data.get('exact_match_unique'):
            row = rows[0]
            return ([row['id']] if kind == 'many2many' else row['id'],
                    row.get('display_name') or row.get('name') or str(row['id']), None)
        state['candidates'] = [{'id': row['id'], 'name': row.get('display_name') or row.get('name') or str(row['id'])} for row in rows]
        listing = '\n'.join(f"{i}. {row['name']}" for i, row in enumerate(state['candidates'], 1))
        return None, None, f"Chọn {BY_FIELD[field]} theo số thứ tự của danh sách này:\n{listing}"
    if kind == 'datetime':
        match = re.fullmatch(r'(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})', text.strip())
        if not match:
            return None, None, 'Nhập ngày và giờ, ví dụ 20/12/2026 14:30.'
        try:
            local = datetime(int(match[3]), int(match[2]), int(match[1]), int(match[4]), int(match[5]), tzinfo=ZoneInfo(context.timezone or 'Asia/Ho_Chi_Minh'))
        except (ValueError, KeyError):
            return None, None, 'Ngày hoặc giờ không hợp lệ.'
        return local.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'), local.strftime('%d/%m/%Y %H:%M'), None
    if not text.strip() or len(text.strip()) > 255:
        return None, None, 'Nhập văn bản không rỗng, tối đa 255 ký tự.'
    return text.strip(), text.strip(), None


async def ensure(context, draft):
    state = draft.get('quotation_hints', {}).get('optional')
    if state is None:
        updated = copy.deepcopy(draft)
        updated['quotation_hints']['optional'] = {'phase': 'menu', 'queue': [],
                                                   'button_token': secrets.token_hex(12)}
        if not _save(context, updated, draft):
            return 'Nháp vừa thay đổi. Hãy xem lại trước khi tiếp tục.'
        return _button_message(context, menu_text(updated))
    if state.get('phase') in ('menu', 'asking') and not state.get('button_token'):
        updated = copy.deepcopy(draft)
        updated['quotation_hints']['optional']['button_token'] = secrets.token_hex(12)
        if not _save(context, updated, draft):
            return 'Nháp vừa thay đổi. Hãy xem lại trước khi tiếp tục.'
    if state['phase'] == 'done':
        return None
    if state['phase'] == 'menu':
        return _button_message(context, menu_text(session(context).get('active_draft') or draft))
    if state['phase'] == 'summary':
        return _summary(draft)
    field = state['queue'][0]
    _, question = await _question(context, field)
    return _button_message(context, question)


async def _handle_core(text, context, session_ctx):
    active = (session_ctx or {}).get('active_draft') or {}
    if plain(text).strip() in ('xem lai menu tuy chon', 'xem menu tuy chon'):
        return None  # Route through collect/show so old confirmations and draft state are checked.
    if text.startswith('/quote_skip ') and active.get('draft_type') != 'quotation':
        return ['Nút bỏ qua này đã cũ. Hãy mở lại menu tùy chọn của nháp hiện tại.']
    if active.get('draft_type') != 'quotation':
        return None
    state = (active.get('quotation_hints') or {}).get('optional')
    if text.startswith('/quote_skip '):
        token = text.split(' ', 1)[1].strip()
        if not state or not secrets.compare_digest(token, state.get('button_token') or '') or state.get('phase') not in ('menu', 'asking'):
            return ['Nút bỏ qua này đã cũ. Hãy mở lại menu tùy chọn của nháp hiện tại.']
        text = 'Bỏ qua' if state['phase'] == 'menu' else 'Bỏ qua mục này'
    if not state:
        return None
    from app.business.quote_local import requests_fresh_quote
    if requests_fresh_quote(text):
        return None
    normalized = plain(text)
    phase = state['phase']
    if phase == 'done' and normalized not in ('them muc khac', 'bo sung muc khac'):
        return None
    draft = copy.deepcopy(active)
    current = draft['quotation_hints']['optional']
    if phase == 'done':
        current.update(phase='menu', queue=[], candidates=[], button_token=secrets.token_hex(12))
        if not _save(context, draft, active):
            return ['Nháp vừa thay đổi. Hãy thử lại.']
        return [menu_text(draft)]
    if phase == 'menu':
        if normalized in SKIP_MENU_PHRASES:
            current['phase'] = 'done'
            if not _save(context, draft, active):
                return ['Nháp vừa thay đổi. Hãy thử lại.']
            from app.business.workflow import prepare
            return await prepare(context)
        numbers = _numbers(text)
        named = _field_request(text)
        if named:
            numbers = [next(index for index, item in enumerate(FIELDS, 1) if item[0] == named)]
        if numbers is None:
            return None
        if not numbers or any(number < 1 or number > len(FIELDS) for number in numbers):
            return ['Chọn số từ 1 đến 19, ví dụ 7, 12; hoặc nhập 0 để bỏ qua.']
        if len(set(numbers)) != len(numbers):
            return ['Bạn đã chọn trùng mục. Hãy nhập mỗi số một lần.']
        current['queue'] = [FIELDS[number - 1][0] for number in numbers]
        current['phase'] = 'asking'
        current['candidates'] = []
        current['button_token'] = secrets.token_hex(12)
        field = current['queue'][0]
        if field == 'incoterm_location' and not draft['quotation_data'].get('optional_fields', {}).get('incoterm'):
            current['queue'].insert(0, 'incoterm')
            field = 'incoterm'
        spec_check, question = await _question(context, field, draft=draft)
        if spec_check is None and len(current['queue']) == 1 and 'chưa được bật trên Gateway' in question:
            return [question]
        if not _save(context, draft, active):
            return ['Nháp vừa thay đổi. Hãy thử lại.']
        return [question]
    if phase == 'summary':
        if normalized in SKIP_MENU_PHRASES:
            current['phase'] = 'done'
            if not _save(context, draft, active):
                return ['Nháp vừa thay đổi. Hãy thử lại.']
            from app.business.workflow import prepare
            return await prepare(context)
        if normalized in ('them muc khac', 'bo sung muc khac'):
            current.update(phase='menu', queue=[], candidates=[], button_token=secrets.token_hex(12))
            if not _save(context, draft, active):
                return ['Nháp vừa thay đổi. Hãy thử lại.']
            return [menu_text(draft)]
        return ['Nhập “Thêm mục khác” hoặc “Xong”.']
    field = current['queue'][0]
    if normalized in ('bo qua', 'bo qua muc nay'):
        notice = f'Đã bỏ qua {BY_FIELD[field]}. '
    elif normalized in ('xoa', 'xoa gia tri', 'de trong') and field != 'user_id':
        draft['quotation_data'].setdefault('optional_fields', {})[field] = (
            [] if field == 'tag_ids' else False)
        draft['quotation_hints'].setdefault('optional_labels', {}).pop(field, None)
        draft['quotation_hints'].setdefault('optional_auto_fields', {}).pop(field, None)
        notice = f'Đã để trống {BY_FIELD[field]}. '
    else:
        spec, error = await _question(context, field)
        if spec is None:
            notice = error + ' '
        else:
            value, display, prompt = await resolve_value(context, field, text, current)
            if prompt:
                if current != state:
                    _save(context, draft, active)
                return [prompt]
            draft['quotation_data'].setdefault('optional_fields', {})[field] = value
            draft['quotation_hints'].setdefault('optional_labels', {})[field] = display
            draft['quotation_hints'].setdefault('optional_auto_fields', {}).pop(field, None)
            if field == 'user_id':
                draft['quotation_hints']['sale_user_source'] = 'selected'
                draft['quotation_hints'].pop('optional_default_context', None)
                for default_field, default_value in list(draft['quotation_hints'].get('optional_auto_fields', {}).items()):
                    if draft['quotation_data']['optional_fields'].get(default_field) == default_value:
                        draft['quotation_data']['optional_fields'].pop(default_field, None)
                        draft['quotation_hints'].get('optional_labels', {}).pop(default_field, None)
                    draft['quotation_hints']['optional_auto_fields'].pop(default_field, None)
            notice = ''
    current['queue'].pop(0)
    current['candidates'] = []
    if current['queue']:
        current['button_token'] = secrets.token_hex(12)
        next_field = current['queue'][0]
        _, question = await _question(context, next_field, draft=draft)
        if not _save(context, draft, active):
            return ['Nháp vừa thay đổi. Hãy thử lại.']
        return [notice + question]
    current['phase'] = 'summary'
    if not _save(context, draft, active):
        return ['Nháp vừa thay đổi. Hãy thử lại.']
    if field == 'user_id':
        from app.business.workflow import prepare
        return [notice + str((await prepare(context))[0])]
    return [notice + _summary(draft)]


async def handle(text, context, session_ctx):
    messages = await _handle_core(text, context, session_ctx)
    if messages is None:
        return None
    return [_button_message(context, message) for message in messages]


def _saved_value_text(text, field):
    from app.business.quote_fallback import normalized_with_map
    normalized, offsets = normalized_with_map(text)
    marker = plain(BY_FIELD[field])
    match = re.search(r'(?<!\w)' + re.escape(marker) + r'(?!\w)', normalized)
    if not match:
        return ''
    end = offsets[match.end() - 1] + 1
    return re.sub(r'^\s*(?:thành|sang|là|thanh|la|:|=)\s*', '', text[end:], flags=re.I).strip()


async def handle_saved(text, context, pending, store):
    field = pending.get('optional_field') or _field_request(text)
    if field is None:
        return None
    from app.business.quote_saved_interaction import _pending_store
    if plain(text) in ('bo qua', 'bo qua muc nay'):
        pending.pop('optional_field', None)
        pending.pop('optional_candidates', None)
        _pending_store(store, context, pending)
        return [f"Đã bỏ qua {BY_FIELD[field]}. Bạn muốn sửa gì khác trên báo giá {pending['name']}?"]
    company_id = pending.get('company_id')
    current_items = pending.get('optional_items') or {}
    current_draft = {'quotation_data': {'optional_fields': {key: item.get('value') for key, item in current_items.items()}},
                     'quotation_hints': {'optional_labels': {key: item.get('label') for key, item in current_items.items()}}}
    spec, question = await _question(context, field, company_id, draft=current_draft)
    if spec is None:
        return [question]
    value_text = text if pending.get('optional_field') else _saved_value_text(text, field)
    pending['optional_field'] = field
    if not value_text:
        _pending_store(store, context, pending)
        return [question]
    if plain(value_text) in ('xoa', 'xoa gia tri', 'de trong') and field != 'user_id':
        result = await request(context, 'POST', 'quotations/pdf-edit',
            {'token': pending['token'], 'optional_fields': {field: [] if field == 'tag_ids' else False}})
        if result.get('status') in ('sent', 'saved_pdf_failed'):
            _pending_store(store, context, None)
            return ([f"Đã xóa {BY_FIELD[field]} trên cùng báo giá {pending['name']} và gửi PDF mới."]
                    if result['status'] == 'sent' else [result['message']])
        return [result.get('message') or 'Chưa xóa được mục này; hãy thử lại trên PDF hiện hành.']
    state = {'candidates': pending.get('optional_candidates') or []}
    value, _display, prompt = await resolve_value(context, field, value_text, state, company_id)
    if prompt:
        pending['optional_candidates'] = state.get('candidates') or []
        _pending_store(store, context, pending)
        return [prompt]
    result = await request(context, 'POST', 'quotations/pdf-edit',
        {'token': pending['token'], 'optional_fields': {field: value}})
    if result.get('status') in ('sent', 'saved_pdf_failed'):
        _pending_store(store, context, None)
        return ([f"Đã sửa {BY_FIELD[field]} trên cùng báo giá {pending['name']} và gửi PDF mới."]
                if result['status'] == 'sent' else [result['message']])
    return [result.get('message') or 'Chưa sửa được báo giá; hãy thử lại trên PDF mới.']
