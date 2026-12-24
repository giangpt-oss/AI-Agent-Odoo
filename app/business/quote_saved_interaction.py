"""A PDF button selects the saved Odoo quotation before conversational edits."""
import re
import time
import math

from app.business.client import request
from app.business.quote_fallback import plain


TOKEN = r'[0-9a-f]{24}'


def _pending_store(store, context, value):
    args = (context.tenant, context.user_id, context.chat_id, context.telegram_binding_id)
    if value:
        store.set_pending_clarification(*args, value, database=context.database)
    else:
        store.clear_pending_clarification(*args, database=context.database)


def _line_name(line):
    product = line.get('product_id')
    if isinstance(product, (list, tuple)) and len(product) > 1:
        return str(product[1])
    return str(line.get('name') or '')


def _core_summary_block(opened: dict) -> str:
    core = opened.get('core_summary') or {}
    lines = opened.get('lines') or []
    parts: list[str] = []
    if core.get('partner'):
        parts.append(f"• Khách hàng: {core['partner']}")
    if core.get('pricelist'):
        parts.append(f"• Bảng giá: {core['pricelist']}")
    if core.get('validity_date'):
        parts.append(f"• Ngày hết hạn: {core['validity_date']}")
    if core.get('payment_term'):
        parts.append(f"• Điều khoản thanh toán: {core['payment_term']}")
    if lines:
        parts.append("• Sản phẩm & Số lượng:")
        for idx, ln in enumerate(lines, 1):
            pname = _line_name(ln) or f"Dòng {idx}"
            qty = ln.get('product_uom_qty')
            qty_str = f"{int(qty)}" if isinstance(qty, (int, float)) and float(qty).is_integer() else str(qty)
            parts.append(f"  - {pname} · SL: {qty_str}")
    if not parts:
        return ""
    return "THÔNG TIN CHÍNH\n" + "\n".join(parts) + "\n\n"


def _number(text):
    numbers = {'mot': 1, 'hai': 2, 'ba': 3, 'bon': 4, 'nam': 5,
               'sau': 6, 'bay': 7, 'tam': 8, 'chin': 9, 'muoi': 10}
    value = plain(text)
    return int(value) if value.isdigit() else numbers.get(value)


_LINE_FIELD = re.compile(r'\b(so luong|sl|don gia|gia ban)\b')
_LINE_NUMBER = re.compile(r'(?<![\w-])(?:\d+(?:[.,]\d+)*|mot|hai|ba|bon|nam|sau|bay|tam|chin|muoi)(?!\w)')


def _line_number(raw, *, quantity):
    if quantity:
        from app.business.quote_schema import parse_positive_int_quantity
        parsed = parse_positive_int_quantity(raw)
        return float(parsed) if parsed is not None else None
    value = raw
    if '.' in value and ',' in value:
        return None
    if '.' in value:
        parts = value.split('.')
        value = ''.join(parts) if len(parts) > 1 and all(len(p) == 3 for p in parts[1:]) else value
    if ',' in value:
        parts = value.split(',')
        value = ''.join(parts) if len(parts) > 1 and all(len(p) == 3 for p in parts[1:]) else value.replace(',', '.')
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _requested_line_values(text, lines):
    """Return only explicitly named line fields; never infer price as quantity."""
    normalized = plain(text)
    labels = list(_LINE_FIELD.finditer(normalized))
    if not labels:
        # The old phrasing names an existing quantity and its replacement.
        change = re.search(r'\bdoi\s+(\d+)\s+(.+?)\s+thanh\s+(\d+)\b', normalized)
        if change and len(lines) == 1 and _number(change[1]) == lines[0].get('product_uom_qty'):
            name = plain(_line_name(lines[0]))
            if name and name in change[2]:
                return {'quantity': float(change[3])}
        return None
    values = {}
    for index, label in enumerate(labels):
        field = 'quantity' if label[1] in ('so luong', 'sl') else 'price_unit'
        if field in values or (field == 'quantity' and 'quantity_delta' in values):
            return None
        prefix = normalized[labels[index - 1].end() if index > 0 else 0:label.start()]
        segment = normalized[label.end():labels[index + 1].start() if index + 1 < len(labels) else None]
        if field == 'quantity':
            # Relative decrease: "giảm số lượng đi 2", "giảm số lượng bớt 2", "bớt số lượng 2", "trừ số lượng đi 2"
            is_rel_dec = bool(
                (re.search(r'\b(?:giam|bot|tru)\b', prefix) and re.search(r'^\s*(?:di|bot|them)\b', segment))
                or (re.search(r'\b(?:bot|tru)\b', prefix) and not re.search(r'\b(?:xuong|con|thanh|la|bang)\b', segment))
                or re.search(r'^\s*(?:giam\s+(?:di|bot)|bot\s*(?:di)?|tru\s*(?:di)?)\b', segment)
            )
            # Relative increase: "tăng số lượng thêm 2", "tăng số lượng lên thêm 2", "cộng thêm số lượng 2"
            is_rel_inc = bool(
                (re.search(r'\b(?:tang|them|cong)\b', prefix) and re.search(r'^\s*(?:len\s+)?(?:them|di)\b', segment))
                or (re.search(r'\b(?:cong\s+them)\b', prefix) and not re.search(r'\b(?:thanh|la|bang)\b', segment))
                or re.search(r'^\s*(?:tang\s+(?:len\s+)?them|cong\s+them|them)\b', segment)
            )
            if is_rel_dec or is_rel_inc:
                rel_nums = list(_LINE_NUMBER.finditer(segment))
                if len(rel_nums) != 1:
                    return None
                delta_val = _line_number(rel_nums[0][0], quantity=True)
                if delta_val is None:
                    return None
                values['quantity_delta'] = -float(delta_val) if is_rel_dec else float(delta_val)
                continue
        after_connector = re.search(r'\b(?:len|xuong|con|thanh|la|bang)\s+(.+)', segment)
        candidates = list(_LINE_NUMBER.finditer(after_connector[1] if after_connector else segment))
        if len(candidates) != 1:
            return None
        value = _line_number(candidates[0][0], quantity=field == 'quantity')
        if value is None:
            return None
        values[field] = value
    return values


def _saved_pending(opened, token):
    return {'kind': 'saved_quote_edit', 'token': token,
        'order_id': opened['order_id'], 'name': opened['name'],
        'version': opened['version'], 'company_id': opened.get('company_id'),
        'lines': opened['lines'], 'optional_items': opened.get('optional_items') or {},
        'core_summary': opened.get('core_summary') or {},
        'opened_at': time.time()}


_SAVED_EDIT_CANCEL_RE = re.compile(
    r'^(?:huy(?:\s+(?:bo|di|sua|chinh sua|ban nhap|nhap|bao gia|thao tac|chon))?'
    r'|thoat(?:\s+(?:sua|chinh sua))?'
    r'|thoi(?:\s+khong\s+sua(?:\s+nua)?)?'
    r'|khong\s+sua(?:\s+nua)?'
    r'|dung(?:\s+sua|\s+lai)?'
    r'|bo\s+qua|cancel)$'
)

_SAVED_EDIT_ESCAPE_RE = re.compile(
    r'\b(?:tao|lap)\s+(?:(?:mot|1)\s+)?bao\s+gia(?:\s+moi)?\b'
    r'|\b(?:rfq|don mua|nha cung cap|phieu kho|nhap kho|xuat kho|chuyen kho|'
    r'lich hop|calendar|gmail|soan email|soan mail|tren drive|tao task|tao cong viec|hom nay co gi|ghi chu)\b'
)


def _feedback_thread(opened, token):
    return {'kind': 'quote_feedback_thread', 'token': token,
            'name': opened.get('name'), 'order_id': opened.get('order_id'),
            'version': opened.get('version'), 'company_id': opened.get('company_id'),
            'pdf_message_id': opened.get('message_id') or opened.get('pdf_message_id'),
            'opened_at': time.time()}


async def _send_direct_feedback(context, token, text, session=None, store=None, opened=None):
    if store and opened is None:
        opened = await request(context, 'POST', 'quotations/approval-open', {'token': token})
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'PDF duyệt đã cũ; hãy chọn bản hiện hành.']
    payload = {'token': token, 'feedback': text}
    if session and session.get('_request_id'):
        payload['feedback_id'] = session['_request_id']
    result = await request(context, 'POST', 'quotations/approval-decision', payload)
    if store and result.get('status') == 'stale':
        _pending_store(store, context, None)
    if (store and opened and result.get('status') == 'recorded'
            and isinstance(result.get('message'), str) and result['message'].strip()):
        _pending_store(store, context, _feedback_thread(opened, token))
    return [result.get('message') or 'Chưa xác minh được việc ghi và chuyển góp ý; hãy kiểm tra trạng thái trước khi gửi lại.']


async def handle(text, context, session, store, pipeline):
    edit = re.fullmatch(r'/quote_edit\s+(' + TOKEN + r')', text)
    approve = re.fullmatch(r'/quote_approve\s+(' + TOKEN + r')', text)
    grant = re.fullmatch(r'/quote_grant\s+(' + TOKEN + r')', text)
    reject = re.fullmatch(r'/quote_reject\s+(' + TOKEN + r')', text)
    feedback = re.fullmatch(r'/quote_feedback\s+(' + TOKEN + r')', text)
    accept_diff = re.fullmatch(r'/quote_accept_diff\s+(' + TOKEN + r')', text)
    recheck = re.fullmatch(r'/quote_recheck\s+(' + TOKEN + r')', text)
    waiting = session.get('pending_clarification') or {}
    if accept_diff:
        res = await request(context, 'POST', 'quotations/reconciliation-accept', {'token': accept_diff[1]})
        return [res.get('message') or 'Chưa xử lý được xác nhận chênh lệch. Hãy kiểm tra lại PDF hiện hành.']
    if recheck:
        res = await request(context, 'POST', 'quotations/reconciliation-recheck', {'token': recheck[1]})
        return [res.get('message') or 'Chưa đọc lại được báo giá từ Odoo. Vui lòng thử lại sau.']
    if (waiting.get('kind') == 'quote_approval_feedback' and (edit or approve or grant or reject)
            and not (feedback and feedback[1] == waiting.get('token'))):
        return [f"Bạn đang nhập góp ý cho báo giá {waiting['name']}. Gửi góp ý hoặc nhắn 'hủy' trước khi dùng nút khác."]
    if reject:
        if waiting.get('kind') == 'quote_feedback_thread':
            _pending_store(store, context, None)
        decided = await request(context, 'POST', 'quotations/approval-decision',
            {'token': reject[1], 'reject': True})
        return [decided.get('message') or 'Chưa xác minh được quyết định từ chối trên Odoo; không bấm lại trước khi đối soát.']
    if grant:
        if waiting.get('kind') == 'quote_feedback_thread':
            _pending_store(store, context, None)
        decided = await request(context, 'POST', 'quotations/approval-decision', {'token': grant[1]})
        msg = decided.get('message') or 'Chưa ghi nhận được quyết định duyệt.'
        retry_btn = decided.get('retry_button')
        if isinstance(retry_btn, dict) and retry_btn.get('text') and retry_btn.get('callback_data'):
            from app.services.confirmation_service import InlineButtonsMessage
            return [InlineButtonsMessage(text=msg, inline_keyboard=[[retry_btn]])]
        return [msg]
    if feedback:
        waiting = session.get('pending_clarification') or {}
        if waiting.get('kind') == 'quote_feedback_thread':
            _pending_store(store, context, None)
        if waiting.get('kind') == 'quote_approval_feedback' and waiting.get('token') != feedback[1]:
            return [f"Bạn đang góp ý cho báo giá {waiting['name']}. Hãy gửi nội dung góp ý trước khi mở báo giá khác."]
        opened = await request(context, 'POST', 'quotations/approval-open', {'token': feedback[1]})
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'Bản duyệt này đã cũ. Hãy chờ PDF mới.']
        _pending_store(store, context, {'kind': 'quote_approval_feedback',
            'token': feedback[1], 'name': opened['name'], 'order_id': opened['order_id'],
            'version': opened.get('version'), 'company_id': opened.get('company_id'),
            'message_id': opened.get('message_id'),
            'opened_at': time.time()})
        return [f"Anh muốn yêu cầu chỉnh sửa gì cho báo giá {opened['name']}? Nhập nội dung góp ý, hoặc nhắn Hủy."]
    if edit or approve:
        token = (edit or approve)[1]
        opened = await request(context, 'POST', 'quotations/pdf-open', {'token': token})
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'Nút PDF này đã cũ hoặc không thuộc tài khoản của bạn. Hãy gửi lại PDF.']
        if approve:
            submitted = await request(context, 'POST', 'quotations/approval-submit', {'token': token})
            return [submitted.get('message') or 'Chưa gửi được yêu cầu duyệt; báo giá vẫn là nháp.']
        _pending_store(store, context, _saved_pending(opened, token))
        core_block = _core_summary_block(opened)
        if 'optional_items' in opened:
            from app.business.quote_optional import saved_menu_text
            return [f"Báo giá {opened['name']}:\n" + core_block + saved_menu_text(opened['optional_items'], context)]
        return [f"Bạn muốn sửa gì trên báo giá {opened['name']}?"]
    pending = (session.get('pending_clarification') or {})
    if pending.get('kind') in ('quote_role_select', 'quote_feedback_select'):
        if pending.get('opened_at') and time.time() - pending['opened_at'] > 1800:
            _pending_store(store, context, None)
            return ['Lượt chọn vai trò hoặc báo giá đã hết hạn. Hãy gửi lại góp ý kèm mã báo giá hoặc trả lời PDF duyệt hiện hành.']
        norm_role = plain(text).strip(' .!?')
        if _SAVED_EDIT_ESCAPE_RE.search(norm_role) or text.strip().startswith('/'):
            _pending_store(store, context, None)
            return None
        if _SAVED_EDIT_CANCEL_RE.match(norm_role):
            _pending_store(store, context, None)
            return ['Đã hủy lượt chọn; chưa ghi góp ý hoặc sửa báo giá trên Odoo.']
        if pending['kind'] == 'quote_role_select':
            choice = plain(text)
            if choice not in ('gop y', 'nguoi duyet', 'sua', 'nguoi tao', 'sale'):
                return ['Bạn muốn gửi góp ý với vai trò người duyệt hay sửa báo giá với vai trò sale? Trả lời “góp ý” hoặc “sửa”.']
            if choice in ('gop y', 'nguoi duyet'):
                if not pending.get('approver_token'):
                    _pending_store(store, context, {'kind': 'quote_feedback_select',
                        'text': pending['text'], 'opened_at': time.time()})
                    return ['Hãy nêu mã báo giá cần góp ý hoặc trả lời đúng PDF duyệt.']
                _pending_store(store, context, None)
                return await _send_direct_feedback(context, pending['approver_token'], pending['text'],
                    session, store, pending.get('approver_opened'))
            selected = _saved_pending(pending['sale_opened'], pending['sale_token'])
            _pending_store(store, context, selected)
            return await handle(pending['text'], context,
                {**session, 'pending_clarification': selected, 'reply_to_message_id': None},
                store, pipeline)
        names = set(re.findall(r'\bS\d{3,}\b', text, re.I))
        replied_pdf = session.get('reply_to_message_id')
        if len(names) != 1 and type(replied_pdf) is not int:
            return ['Hãy nhập một mã báo giá hoặc trả lời đúng PDF duyệt cần góp ý.']
        params = {'name': next(iter(names)).upper()} if len(names) == 1 else {
            'reply_to_message_id': replied_pdf}
        opened = await request(context, 'GET', 'quotations/approval-context', params)
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'Chưa xác định được báo giá cần góp ý.']
        return await _send_direct_feedback(context, opened['token'], pending['text'], session, store, opened)
    if pending.get('kind') == 'saved_quote_select':
        if pending.get('opened_at') and time.time() - pending['opened_at'] > 1800:
            _pending_store(store, context, None)
            return ['Lượt chọn báo giá cần sửa đã hết hạn. Hãy gửi lại yêu cầu sửa kèm mã báo giá hoặc trả lời PDF hiện hành.']
        norm_sel = plain(text).strip(' .!?')
        if _SAVED_EDIT_ESCAPE_RE.search(norm_sel) or text.strip().startswith('/'):
            _pending_store(store, context, None)
            return None
        if _SAVED_EDIT_CANCEL_RE.match(norm_sel):
            _pending_store(store, context, None)
            return ['Đã hủy chọn báo giá cần sửa. Báo giá trên Odoo không thay đổi.']
        names = set(re.findall(r'\bS\d{3,}\b', text, re.I))
        replied_pdf = session.get('reply_to_message_id')
        if len(names) != 1 and type(replied_pdf) is not int:
            return ['Hãy nhập một mã báo giá hoặc trả lời đúng PDF cần sửa.']
        params = {}
        if len(names) == 1:
            params['name'] = next(iter(names)).upper()
        elif type(replied_pdf) is int:
            params['reply_to_message_id'] = replied_pdf
        opened = await request(context, 'GET', 'quotations/pdf-context', params)
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'Chưa xác định được báo giá cần sửa.']
        selected = _saved_pending(opened, opened['token'])
        _pending_store(store, context, selected)
        return await handle(pending['edit_text'], context,
            {**session, 'pending_clarification': selected, 'reply_to_message_id': None},
            store, pipeline)
    if pending.get('kind') == 'quote_approval_feedback':
        if pending.get('opened_at') and time.time() - pending['opened_at'] > 1800:
            _pending_store(store, context, None)
            return [f"Lượt nhập góp ý cho báo giá {pending['name']} đã hết hạn. Hãy bấm lại Yêu cầu chỉnh sửa trên PDF hiện hành."]
        if plain(text) in ('huy', 'huy gop y', 'cancel'):
            _pending_store(store, context, None)
            return [f"Đã hủy nhập góp ý cho báo giá {pending['name']}."]
        if not text.strip():
            return [f"Bạn gửi nội dung cần sửa trên báo giá {pending['name']} nhé."]
        linked = re.findall(r'\bS\d{3,}\b', str(session.get('reply_to_text') or '') + ' ' + text, re.I)
        if linked and any(name.upper() != pending['name'].upper() for name in linked):
            return [f"Bạn đang góp ý cho báo giá {pending['name']}. Hãy bấm Yêu cầu chỉnh sửa trên PDF của báo giá khác."]
        payload = {'token': pending['token'], 'feedback': text}
        if session.get('_request_id'):
            payload['feedback_id'] = session['_request_id']
        decided = await request(context, 'POST', 'quotations/approval-decision', payload)
        if decided.get('status') == 'recorded' and isinstance(decided.get('message'), str) and decided['message'].strip():
            _pending_store(store, context, _feedback_thread(pending, pending['token']))
        elif decided.get('status') == 'recorded':
            return ['Gateway báo đã ghi góp ý nhưng phản hồi thiếu thông tin chuyển cho sale. Giữ phiên góp ý để đối soát, chưa gửi lại tự động.']
        elif decided.get('status') == 'stale':
            _pending_store(store, context, None)
            return [decided.get('message') or 'Bản duyệt này đã cũ. Hãy bấm lại nút trên PDF hiện hành.']
        return [decided.get('message') or 'Chưa chuyển được góp ý; bạn có thể gửi lại.']
    if pending.get('kind') == 'quote_feedback_thread':
        norm_thread = plain(text)
        if norm_thread in ('huy', 'huy gop y', 'cancel'):
            _pending_store(store, context, None)
            return [f"Đã kết thúc trao đổi góp ý cho {pending['name']}. Báo giá trên Odoo không thay đổi."]
        if (
            text.strip().startswith('/')
            or re.search(
                r'\b(?:tao\s+(?:1\s+)?bao\s+gia\s+moi|rfq|don mua|nha cung cap|phieu kho|nhap kho|xuat kho|chuyen kho|'
                r'lich hop|calendar|gmail|soan email|soan mail|tren drive|tao task|tao cong viec|hom nay co gi)\b',
                norm_thread,
            )
            or ('?' in text and re.search(r'\b(?:lich|hop|email|mail|drive|ton kho|cong viec|task|doanh thu|hom nay)\b', norm_thread))
        ):
            _pending_store(store, context, None)
            return None
        if time.time() - pending.get('opened_at', 0) > 1800:
            _pending_store(store, context, None)
            return ['Phiên trao đổi góp ý đã hết hạn. Hãy nêu mã báo giá hoặc trả lời PDF hiện hành.']
        names = set(re.findall(r'\bS\d{3,}\b', text, re.I))
        if len(names) > 1:
            return ['Hãy nêu một mã báo giá cho mỗi tin góp ý.']
        replied = session.get('reply_to_message_id')
        different = (names and next(iter(names)).upper() != str(pending.get('name')).upper())
        different_reply = (type(replied) is int and replied != pending.get('pdf_message_id'))
        if different or different_reply:
            params = {'name': next(iter(names)).upper()} if names else {'reply_to_message_id': replied}
            opened = await request(context, 'GET', 'quotations/approval-context', params)
            if opened.get('status') != 'OK':
                return [opened.get('message') or 'Chưa xác định được báo giá khác. Hãy nêu mã hoặc trả lời PDF đúng.']
            return await _send_direct_feedback(context, opened['token'], text, session, store, opened)
        return await _send_direct_feedback(context, pending['token'], text, session, store, pending)
    resolved_this_turn = False
    if pending.get('kind') != 'saved_quote_edit':
        normalized = plain(text)
        draft = session.get('active_draft') or {}
        edit_request = (re.search(r'\b(?:chinh|doi|sua|giam|tang|bot|them)\b', normalized)
            and re.search(r'\b(?:so luong|sl|don gia|gia ban|bang gia|dieu khoan|thanh toan|ngay het han)\b', normalized))
        feedback_hint = (re.search(r'\b(?:gop y|yeu cau chinh sua|chinh|doi|sua|giam|tang|bo sung|can sua)\b', normalized)
            or type(session.get('reply_to_message_id')) is int)
        names = set(re.findall(r'\bS\d{3,}\b', text, re.I))
        completed_quote_draft = False
        if draft.get('draft_type') == 'quotation' and draft.get('draft_id'):
            from app.business.workflow import latest_quote_confirmation
            prior_quote = latest_quote_confirmation(context, draft)
            completed_quote_draft = bool(prior_quote and prior_quote.get('status') == 'completed')
        has_other_draft = bool(draft) and not completed_quote_draft
        in_unsaved_quote = draft.get('draft_type') == 'quotation' and not completed_quote_draft
        unrelated_topic = bool(
            not names
            and type(session.get('reply_to_message_id')) is not int
            and (
                '?' in text
                or re.search(
                    r'\b(?:doanh thu|bao cao|thong ke|lich|cuoc hop|calendar|email|gmail|mail|drive|'
                    r'ton kho|phieu kho|nhap kho|xuat kho|chuyen kho|cong viec|task|crm|lead|co hoi)\b',
                    normalized,
                )
            )
        )
        allowed_quote_text = (
            not re.search(r'\b(?:rfq|don mua|nha cung cap|tao bao gia moi)\b', normalized)
            and (not has_other_draft or bool(names))
            and not in_unsaved_quote
            and not unrelated_topic
        )
        if len(names) > 1 and allowed_quote_text and (edit_request or feedback_hint):
            return ['Hãy nêu một mã báo giá trong mỗi yêu cầu sửa hoặc góp ý.']
        params = {}
        if names:
            params['name'] = next(iter(names)).upper()
        if type(session.get('reply_to_message_id')) is int:
            params['reply_to_message_id'] = session['reply_to_message_id']
        if allowed_quote_text and feedback_hint and not edit_request:
            approver = await request(context, 'GET', 'quotations/approval-context', params)
            if approver.get('status') == 'OK':
                sale = await request(context, 'GET', 'quotations/pdf-context', params)
                if sale.get('status') == 'OK':
                    _pending_store(store, context, {'kind': 'quote_role_select',
                        'text': text, 'sale_token': sale['token'], 'sale_opened': sale,
                        'approver_token': approver['token'], 'approver_opened': approver,
                        'opened_at': time.time()})
                    return ['Bạn đang có cả vai sale và người duyệt. Tin này là góp ý hay yêu cầu tự sửa báo giá? Trả lời “góp ý” hoặc “sửa”.']
                return await _send_direct_feedback(context, approver['token'], text, session, store, approver)
            if approver.get('status') == 'ambiguous':
                sale = await request(context, 'GET', 'quotations/pdf-context', params)
                if sale.get('status') == 'OK':
                    _pending_store(store, context, {'kind': 'quote_role_select',
                        'text': text, 'sale_token': sale['token'], 'sale_opened': sale,
                        'approver_token': None, 'opened_at': time.time()})
                    return ['Bạn có cả vai sale và người duyệt. Tin này là góp ý hay tự sửa báo giá? Trả lời “góp ý” hoặc “sửa”.']
                _pending_store(store, context, {'kind': 'quote_feedback_select',
                    'text': text, 'opened_at': time.time()})
                return [approver.get('message') or 'Hãy nêu mã báo giá cần góp ý.']
            if approver.get('status') not in ('not_found', 'stale', 'locked'):
                return [approver.get('message') or 'Chưa kiểm tra được ngữ cảnh duyệt; chưa ghi góp ý.']
            if re.search(r'\b(?:gop y|yeu cau chinh sua)\b', normalized):
                return [approver.get('message') or 'Hãy nêu mã báo giá hoặc trả lời PDF duyệt hiện hành.']
        if (edit_request and allowed_quote_text):
            opened = await request(context, 'GET', 'quotations/pdf-context', params)
            approver = await request(context, 'GET', 'quotations/approval-context', params)
            if approver.get('status') == 'OK':
                if opened.get('status') == 'OK':
                    _pending_store(store, context, {'kind': 'quote_role_select',
                        'text': text, 'sale_token': opened['token'], 'sale_opened': opened,
                        'approver_token': approver['token'], 'approver_opened': approver,
                        'opened_at': time.time()})
                    return ['Bạn đang có cả vai sale và người duyệt. Tin này là góp ý hay yêu cầu tự sửa báo giá? Trả lời “góp ý” hoặc “sửa”.']
                return await _send_direct_feedback(context, approver['token'], text, session, store, approver)
            if approver.get('status') == 'ambiguous':
                if opened.get('status') == 'OK':
                    _pending_store(store, context, {'kind': 'quote_role_select',
                        'text': text, 'sale_token': opened['token'], 'sale_opened': opened,
                        'approver_token': None, 'opened_at': time.time()})
                    return ['Bạn có cả vai sale và người duyệt. Tin này là góp ý hay tự sửa báo giá? Trả lời “góp ý” hoặc “sửa”.']
                _pending_store(store, context, {'kind': 'quote_feedback_select',
                    'text': text, 'opened_at': time.time()})
                return [approver.get('message') or 'Hãy nêu mã báo giá cần góp ý.']
            if approver.get('status') not in ('not_found', 'stale', 'locked'):
                return [approver.get('message') or 'Chưa kiểm tra được vai trò người duyệt; chưa sửa báo giá.']
            if opened.get('status') == 'OK':
                pending = _saved_pending(opened, opened['token'])
                _pending_store(store, context, pending)
                resolved_this_turn = True
            else:
                if opened.get('status') in ('ambiguous', 'stale', 'locked'):
                    if opened.get('status') == 'ambiguous':
                        _pending_store(store, context, {'kind': 'saved_quote_select',
                            'edit_text': text, 'opened_at': time.time()})
                    return [opened.get('message') or 'Hãy nêu mã báo giá cần sửa.']
                if opened.get('status') != 'not_found':
                    return [opened.get('message') or 'Chưa kiểm tra được báo giá cần sửa.']
            if pending.get('kind') != 'saved_quote_edit':
                _pending_store(store, context, {'kind': 'saved_quote_select',
                    'edit_text': text, 'opened_at': time.time()})
                return [opened.get('message') or 'Hãy nêu mã báo giá hoặc trả lời PDF cần sửa.']
        else:
            return None
    if pending.get('opened_at') and time.time() - pending['opened_at'] > 1800:
        _pending_store(store, context, None)
        return [f"Phiên chỉnh sửa báo giá {pending['name']} đã hết hạn. Hãy bấm Sửa trên PDF hiện hành hoặc gửi yêu cầu mới."]
    norm_edit = plain(text).strip(' .!?')
    if _SAVED_EDIT_CANCEL_RE.match(norm_edit):
        _pending_store(store, context, None)
        return [f"Đã thoát chế độ chỉnh sửa báo giá {pending['name']}. Báo giá trên Odoo không thay đổi."]
    if (
        text.strip().startswith('/')
        or _SAVED_EDIT_ESCAPE_RE.search(norm_edit)
        or ('?' in text and not re.search(r'\b(?:sua|chinh|doi|so luong|don gia|bang gia|dieu khoan|het han)\b', norm_edit))
    ):
        _pending_store(store, context, None)
        return None
    named = re.search(r'\bS\d{3,}\b', text, re.I)
    replied_pdf = session.get('reply_to_message_id')
    if not resolved_this_turn and ((named and named.group().upper() != pending['name'].upper())
                                   or type(replied_pdf) is int):
        params = {}
        if named:
            params['name'] = named.group().upper()
        if type(replied_pdf) is int:
            params['reply_to_message_id'] = replied_pdf
        opened = await request(context, 'GET', 'quotations/pdf-context', params)
        if opened.get('status') != 'OK':
            return [opened.get('message') or 'Chưa xác định được PDF báo giá cần sửa.']
        pending = _saved_pending(opened, opened['token'])
        _pending_store(store, context, pending)
    from app.business.quote_optional import FIELDS, _numbers, handle_saved as handle_saved_optional
    optional_numbers = _numbers(text)
    if not pending.get('optional_field') and not pending.get('term_options') and not pending.get('pricelist_options') and optional_numbers:
        if len(optional_numbers) != 1 or not 1 <= optional_numbers[0] <= len(FIELDS):
            return ['Khi sửa báo giá đã lưu, hãy chọn một mục từ 1 đến 19 trên PDF hiện tại.']
        pending['optional_field'] = FIELDS[optional_numbers[0] - 1][0]
        _pending_store(store, context, pending)
        return await handle_saved_optional('', context, pending, store)
    optional_reply = await handle_saved_optional(text, context, pending, store)
    if optional_reply is not None:
        return optional_reply
    pl_options = pending.get('pricelist_options') or []
    choice = re.fullmatch(r'\s*(?:(?:chọn|lấy)\s+)?(?:số\s*)?(\d+)\s*', plain(text))
    if pl_options and choice:
        position = int(choice[1])
        if not 1 <= position <= len(pl_options):
            return [f"Hãy chọn số từ 1 đến {len(pl_options)} trong danh sách bảng giá vừa gửi."]
        selected = pl_options[position - 1]
        result = await request(context, 'POST', 'quotations/pdf-edit',
            {'token': pending['token'], 'pricelist_id': selected['id']})
        if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
            _pending_store(store, context, None)
            return ([f"Đã sửa bảng giá trên báo giá {pending['name']} và gửi PDF mới."]
                    if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được bảng giá; hãy thử lại trên PDF mới.'])
        return [result.get('message') or 'Chưa sửa được bảng giá; hãy thử lại trên PDF mới.']
    if re.search(r'\b(?:bang gia|pricelist)\b', plain(text)):
        pl_query = re.sub(r'^.*?(?:đổi|sửa|chuyển|chọn|lấy|dùng|doi|sua|chuyen|chon|lay|dung)\s+(?:bảng giá|bang gia|pricelist)?\s*(?:thành|sang|là|thanh|la)?\s*', '', text, flags=re.I).strip()
        pl_query = re.sub(r'^(?:bảng giá|bang gia|pricelist)\s*[:：]?\s*', '', pl_query, flags=re.I).strip()
        data = await request(context, 'GET', 'quotations/lookup', {'kind': 'pricelists', 'query': pl_query, 'company_id': pending.get('company_id')})
        rows = data.get('items') or []
        if len(rows) == 1:
            result = await request(context, 'POST', 'quotations/pdf-edit',
                {'token': pending['token'], 'pricelist_id': rows[0]['id']})
            if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
                _pending_store(store, context, None)
                return ([f"Đã sửa bảng giá trên báo giá {pending['name']} và gửi PDF mới."]
                        if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được bảng giá; hãy thử lại trên PDF mới.'])
            return [result.get('message') or 'Chưa sửa được bảng giá; hãy thử lại trên PDF mới.']
        if rows:
            pending['pricelist_options'] = [{'id': row['id'], 'name': row.get('display_name') or row.get('name')} for row in rows]
            _pending_store(store, context, pending)
            listing = '\n'.join(f"{i}. {row['name']}" for i, row in enumerate(pending['pricelist_options'], 1))
            return [f"Bạn muốn dùng bảng giá nào cho báo giá {pending['name']}? Trả lời số thứ tự:\n{listing}"]
        return [f"Không tìm thấy bảng giá phù hợp cho báo giá {pending['name']}."]
    if re.search(r'\b(?:ngay het han|han bao gia|het han)\b', plain(text)):
        m_iso = re.search(r'\b(\d{4})-(\d{1,2})-(\d{1,2})\b', text)
        m_dmy = re.search(r'\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b', text)
        vdate = (f"{m_iso[1]}-{int(m_iso[2]):02d}-{int(m_iso[3]):02d}" if m_iso
                 else f"{m_dmy[3]}-{int(m_dmy[2]):02d}-{int(m_dmy[1]):02d}" if m_dmy else None)
        if not vdate:
            return [f"Bạn muốn đổi ngày hết hạn của báo giá {pending['name']} sang ngày nào (VD: 31/12/2026)?"]
        result = await request(context, 'POST', 'quotations/pdf-edit',
            {'token': pending['token'], 'validity_date': vdate})
        if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
            _pending_store(store, context, None)
            return ([f"Đã sửa ngày hết hạn trên báo giá {pending['name']} thành {vdate} và gửi PDF mới."]
                    if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được ngày hết hạn; hãy thử lại trên PDF mới.'])
        return [result.get('message') or 'Chưa sửa được ngày hết hạn; hãy thử lại trên PDF mới.']
    options = pending.get('term_options') or []
    if options and choice:
        position = int(choice[1])
        if not 1 <= position <= len(options):
            return [f"Hãy chọn số từ 1 đến {len(options)} trong danh sách điều khoản vừa gửi."]
        selected = options[position - 1]
        result = await request(context, 'POST', 'quotations/pdf-edit',
            {'token': pending['token'], 'payment_term_id': selected['id']})
        if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
            _pending_store(store, context, None)
            return ([f"Đã sửa điều khoản trên báo giá {pending['name']} và gửi PDF mới."]
                    if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được điều khoản; hãy thử lại trên PDF mới.'])
        return [result.get('message') or 'Chưa sửa được điều khoản; hãy thử lại trên PDF mới.']
    if options and plain(text) in ('dong y', 'xac nhan', 'ok') and len(options) == 1:
        return await handle('1', context, session, store, pipeline)
    term_request = re.search(r'(?:dieu khoan|thanh toan|tra ngay|ngay lap tuc|\d+\s*ngay|immediate payment|cuoi thang)', plain(text))
    if term_request:
        query = re.sub(r'^.*?(?:đổi|sửa|chuyển|chọn|lấy|dùng|doi|sua|chuyen|chon|lay|dung)\s+(?:(?:điều khoản|dieu khoan)(?: thanh toán| thanh toan)?\s+)?(?:thành|sang|là|thanh|la)?\s*', '', text, flags=re.I).strip()
        query = re.sub(r'^(?:điều khoản|dieu khoan)(?: thanh toán| thanh toan)?\s*[:：]?\s*', '', query, flags=re.I).strip()
        if query:
            data = await request(context, 'GET', 'quotations/lookup', {'kind': 'payment_terms', 'query': query})
            rows = data.get('items') or []
            if len(rows) == 1 and data.get('exact_match_unique') is True:
                result = await request(context, 'POST', 'quotations/pdf-edit',
                    {'token': pending['token'], 'payment_term_id': rows[0]['id']})
                if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
                    _pending_store(store, context, None)
                    return ([f"Đã sửa điều khoản trên báo giá {pending['name']} và gửi PDF mới."]
                            if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được điều khoản; hãy thử lại trên PDF mới.'])
                return [result.get('message') or 'Chưa sửa được điều khoản; hãy thử lại trên PDF mới.']
            if rows:
                pending['term_options'] = [{'id': row['id'], 'name': row.get('name') or row.get('display_name')} for row in rows]
                _pending_store(store, context, pending)
                listing = '\n'.join(f"{i}. {row['name']}" for i, row in enumerate(pending['term_options'], 1))
                return [f"Bạn muốn dùng điều khoản nào cho báo giá {pending['name']}? Trả lời số thứ tự:\n{listing}"]
    lines = pending.get('lines') or []
    normalized = plain(text)
    values = _requested_line_values(text, lines)
    target = None
    mentioned = [line for line in lines if _line_name(line) and plain(_line_name(line)) in normalized]
    if len(mentioned) == 1:
        target = mentioned[0]
    elif len(lines) == 1:
        target = lines[0]
    if not values and target is not None and pending.get('line_values'):
        values = pending['line_values']
    if not values:
        return [f"Bạn muốn sửa số lượng hay đơn giá của sản phẩm nào trên báo giá {pending['name']}? Hãy nêu rõ trường, sản phẩm và giá trị mới."]
    if target is None:
        pending['line_values'] = values
        _pending_store(store, context, pending)
        names = ', '.join(_line_name(line) for line in lines)
        return [f"Bạn muốn sửa dòng sản phẩm nào trên báo giá {pending['name']}? Hãy nêu tên sản phẩm: {names}."]
    send_values = dict(values)
    if 'quantity_delta' in send_values:
        delta = float(send_values.pop('quantity_delta'))
        current_qty = float(target.get('product_uom_qty') or 0)
        new_qty = current_qty + delta
        if new_qty <= 0:
            return [f"Số lượng hiện tại là {current_qty:g}, không thể giảm đi {abs(delta):g}. Hãy nêu số lượng giảm nhỏ hơn hoặc số lượng mới hợp lệ."]
        send_values['quantity'] = new_qty
    result = await request(context, 'POST', 'quotations/pdf-edit', {'token': pending['token'],
        'line_id': target['id'], **send_values})
    if result.get('status') in ('sent', 'saved_pdf_failed', 'locked', 'stale'):
        _pending_store(store, context, None)
        return ([f"Đã sửa báo giá {pending['name']} trên cùng bản ghi và gửi PDF mới."]
                if result['status'] == 'sent' else [result.get('message') or 'Chưa sửa được báo giá. Hãy kiểm tra PDF hiện hành hoặc nêu mã báo giá để thử lại.'])
    return [result.get('message') or 'Chưa sửa được báo giá. Hãy kiểm tra PDF hiện hành hoặc nêu mã báo giá để thử lại.']
