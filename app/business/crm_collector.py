"""Stateful multi-turn CRM conversation collector, quick-create preview, and card buttons."""
from __future__ import annotations

import copy
import re
import secrets
import time
from typing import Any

from app.business.client import request as gw_request
from app.business.crm_local import (
    parse_classification_and_deal_type,
    parse_crm_intent,
    parse_date_vn,
    parse_money_vnd,
    parse_phone_vn,
    parse_priority,
    plain,
)
from app.business.crm_query import (
    _fmt_money,
    _fmt_stars,
    format_crm_detail_card,
    format_crm_search_result,
    get_crm_options,
    get_crm_timeline,
    get_lead_detail,
    search_leads,
)
from app.services.confirmation_service import (
    ConfirmationPreview,
    InlineButtonsMessage,
    OptionButtonsMessage,
    confirmation_service,
)

PREVIEW_TTL_SECONDS = 300


def load_crm_state(context) -> dict[str, Any]:
    """Load owner-scoped CRM conversation state from ConversationHistoryStore."""
    from app.services.conversation_history_store import conversation_history_store as store
    sess = store.get_session(
        context.tenant, context.user_id, context.chat_id,
        context.telegram_binding_id, database=context.database,
    )
    raw = (sess.get('last_read') or {}).get('crm_state')
    return copy.deepcopy(raw) if isinstance(raw, dict) else {}


def save_crm_state(context, state: dict[str, Any]) -> None:
    """Persist owner-scoped CRM conversation state without schema changes."""
    from app.services.conversation_history_store import conversation_history_store as store
    payload = copy.deepcopy(state) if isinstance(state, dict) else {}
    store.set_last_read_data(
        context.tenant, context.user_id, context.chat_id,
        context.telegram_binding_id, 'crm_state', payload,
        database=context.database, owner_key=getattr(context, 'owner_key', None),
    )


async def prepare_crm_action(
    context,
    action: str,
    payload: dict[str, Any],
    *,
    button_labels: tuple[str, str] | None = None,
    preview_override: str | None = None,
    draft_id: str | None = None,
    draft_version: int | None = None,
) -> tuple[bool, Any]:
    """Call Gateway business/prepare and create a single-use ConfirmationPreview."""
    owner_key = getattr(context, 'owner_key', None)
    if not owner_key:
        return False, 'Chưa xác minh được tài khoản để chuẩn bị thao tác ghi CRM.'
    res = await gw_request(context, 'POST', 'business/prepare', {'action': action, 'payload': payload})
    if res.get('status') == 'needs_information':
        reqs = res.get('requirements') or res.get('missing') or []
        labels = [
            (r.get('label') or r.get('field')) if isinstance(r, dict) else str(r)
            for r in reqs
        ]
        return False, 'Cần bổ sung thông tin:\n' + '\n'.join(f'• {x}' for x in labels) + '\nChưa thay đổi Odoo.'
    if res.get('status') != 'ready' or not res.get('prepared_id'):
        msg = res.get('message') or 'Chưa chuẩn bị được thao tác CRM trên Odoo.'
        return False, str(msg)
    if preview_override:
        text = preview_override
        warns = (res.get('preview') or {}).get('warnings') or []
        if warns:
            text += '\n' + '\n'.join(f'Lưu ý: {w}' for w in warns)
    else:
        from app.business.operations import preview_text
        text = preview_text(res.get('preview') or {}, business_action=action, timezone=getattr(context, 'timezone', None))
    _, conf = confirmation_service.create_confirmation(
        user_id=context.user_id,
        chat_id=context.chat_id,
        telegram_binding_id=getattr(context, 'telegram_binding_id', None) or 'default',
        action=action,
        arguments={'prepared_id': res['prepared_id']},
        preview_text=text,
        owner_key=owner_key,
        draft_id=draft_id,
        draft_version=draft_version,
        telegram_user_id=getattr(context, 'telegram_user_id', None),
    )
    if button_labels:
        conf = ConfirmationPreview(str(conf), conf.confirmation_id, button_labels=button_labels)
    return True, conf


def build_crm_action_buttons(record: dict[str, Any], available_actions: dict[str, Any] | None = None) -> tuple[list[list[dict[str, str]]], dict[str, str]]:
    """Build the 2-3 row inline button cluster placed once at the bottom of a CRM detail card."""
    acts = available_actions or {}
    rows: list[list[dict[str, str]]] = []
    tokens: dict[str, str] = {}
    row1: list[dict[str, str]] = []
    if acts.get('can_create_quote', True):
        tok = secrets.token_hex(12)
        tokens[tok] = 'quote'
        row1.append({'text': 'Báo giá mới', 'callback_data': f'crmq:{tok}'})
    if acts.get('can_create_rental', False):
        tok = secrets.token_hex(12)
        tokens[tok] = 'rental'
        row1.append({'text': 'Cho thuê mới', 'callback_data': f'crmr:{tok}'})
    if row1:
        rows.append(row1)
    row2: list[dict[str, str]] = []
    if acts.get('can_mark_won', False):
        tok = secrets.token_hex(12)
        tokens[tok] = 'won'
        row2.append({'text': 'Đạt', 'callback_data': f'crmw:{tok}'})
    if acts.get('can_mark_lost', False):
        tok = secrets.token_hex(12)
        tokens[tok] = 'lost'
        row2.append({'text': 'Mất', 'callback_data': f'crml:{tok}'})
    if row2:
        rows.append(row2)
    url = record.get('url')
    if isinstance(url, str) and url.startswith(('https://', 'http://')):
        rows.append([{'text': 'Mở trên Odoo', 'url': url}])
    return rows, tokens


def _new_crm_draft(record_type: str = 'opportunity') -> dict[str, Any]:
    return {
        'draft_id': 'crm_' + secrets.token_hex(8),
        'version': 1,
        'record_type': record_type,
        'priority': '0',
        'expected_revenue': 0.0,
        'options': {},
    }


def _cancel_draft_confirmations(context, draft: dict[str, Any] | None) -> int:
    """Cancel ALL pending confirmations bound to this CRM draft (Issue 06)."""
    if not draft or not draft.get('draft_id') or not getattr(context, 'user_id', None):
        return 0
    try:
        return confirmation_service.cancel_pending_draft_confirmations(
            user_id=context.user_id,
            chat_id=getattr(context, 'chat_id', 0),
            telegram_binding_id=getattr(context, 'telegram_binding_id', None) or 'default',
            draft_id=draft['draft_id'],
        )
    except Exception:
        return 0


def _bump_draft(context, draft: dict[str, Any]) -> dict[str, Any]:
    """Increment draft version and invalidate all prior confirmations for it (Issues 05/06)."""
    if not draft.get('draft_id'):
        draft['draft_id'] = 'crm_' + secrets.token_hex(8)
    draft['version'] = int(draft.get('version') or 1) + 1
    _cancel_draft_confirmations(context, draft)
    return draft


def _draft_short_label(draft: dict[str, Any] | None) -> str:
    if not draft:
        return 'bản nháp hiện tại'
    return draft.get('company_label') or draft.get('name') or 'bản nháp hiện tại'


async def _resolve_target_lead(context, state: dict[str, Any], target_query: str | None) -> tuple[dict[str, Any] | None, str | None]:
    """Resolve an explicit target lead name/index without silently falling back to active_lead (Issue 02)."""
    if not target_query:
        lead = state.get('active_lead')
        if not lead:
            return None, 'Chưa có cơ hội nào đang mở. Bạn hãy tìm và chọn cơ hội trước.'
        return lead, None
    tq = str(target_query).strip()
    tqp = plain(tq)
    m_idx = re.search(r'(?:so|muc|cai\s+thu)\s+(nhat|mot|hai|ba|bon|nam|\d+)$', tqp)
    if m_idx:
        word_map = {'nhat': 1, 'mot': 1, 'hai': 2, 'ba': 3, 'bon': 4, 'nam': 5}
        idx = word_map.get(m_idx.group(1)) or int(m_idx.group(1))
        items = state.get('last_list') or []
        if 1 <= idx <= len(items):
            detail = await get_lead_detail(context, items[idx - 1]['id'])
            if detail.get('status') == 'ok':
                return detail['record'], None
            return None, str(detail.get('message') or 'Chưa đọc được chi tiết cơ hội.')
        return None, f'Danh sách hiện có {len(items)} mục; không tìm thấy số {idx}.'
    res = await search_leads(context, {'query': tq, 'record_type': 'all', 'scope': 'accessible', 'active_mode': 'all', 'limit': 10, 'offset': 0})
    items = res.get('items') or []
    exact = [r for r in items if plain(r.get('name') or '') == tqp]
    chosen = exact[0] if len(exact) == 1 else (items[0] if len(items) == 1 and not res.get('has_more') else None)
    if chosen:
        detail = await get_lead_detail(context, chosen['id'])
        if detail.get('status') == 'ok':
            return detail['record'], None
        return None, str(detail.get('message') or 'Chưa đọc được chi tiết cơ hội.')
    if not items:
        return None, f'Không tìm thấy cơ hội khớp “{tq}” trong phạm vi bạn được xem. Tôi không thao tác lên hồ sơ khác.'
    opts = '\n'.join(f"{i}. {r.get('name')} (#{r['id']})" for i, r in enumerate(items[:10], 1))
    return None, f'Tìm thấy nhiều cơ hội khớp “{tq}”. Vui lòng chọn rõ hồ sơ cần thao tác:\n{opts}'


def _match_activity_type(items: list[dict[str, Any]], kind: str) -> dict[str, Any] | None:
    """Strictly match mail.activity.type for call/meeting/todo — NEVER fallback to Email for a call (Issue 14)."""
    if kind == 'call':
        kw = ('phonecall', 'call', 'cuoc goi', 'goi dien', 'goi', 'dien thoai')
    elif kind == 'meeting':
        kw = ('meeting', 'hop', 'gap mat', 'cuoc hop')
    else:
        kw = ('default', 'todo', 'to-do', 'viec can lam', 'nhac viec')
    for t in items:
        cat = plain(str(t.get('category') or ''))
        nm = plain(str(t.get('name') or ''))
        if cat in kw or any(k == nm or k in nm for k in kw):
            return t
    return None


def _activity_matches_kind(act: dict[str, Any], kind: str | None) -> bool:
    if not kind:
        return True
    tn = plain(str((act.get('type') or {}).get('name') or ''))
    sm = plain(str(act.get('summary') or ''))
    if kind == 'call':
        return any(k in tn or k in sm for k in ('call', 'goi', 'dien thoai', 'phone'))
    if kind == 'meeting':
        return any(k in tn or k in sm for k in ('meeting', 'hop', 'gap'))
    return True


def format_quick_create_preview(draft: dict[str, Any]) -> str:
    """Display all 7 actual draft values (never 'Theo dữ liệu Odoo') + optional Phân loại / Loại."""
    is_lead = draft.get('record_type') == 'lead'
    heading = 'Xem trước tạo lead mới:' if is_lead else 'Xem trước tạo cơ hội mới:'
    company = draft.get('company_label') or 'Chưa chọn'
    contact = draft.get('contact_label') or ('Chỉ chọn công ty' if draft.get('company_only') else 'Chưa chọn')
    name = draft.get('name') or ('Chưa có tên lead' if is_lead else 'Chưa có tên cơ hội')
    email = draft.get('email_from') or 'Trống'
    phone = draft.get('phone') or 'Trống'
    rev = _fmt_money(draft.get('expected_revenue', 0.0), draft.get('currency'))
    prio = _fmt_stars(draft.get('priority', '0'))
    lines = [
        heading,
        f'• Công ty khách hàng: {company}',
        f'• Liên hệ: {contact}',
        f"• {'Tên lead' if is_lead else 'Tên cơ hội'}: {name}",
        f'• Email: {email}',
        f'• Điện thoại: {phone}',
        f'• Doanh thu dự kiến: {rev}',
        f'• Ưu tiên: {prio}',
    ]
    opts = draft.get('options') or {}
    if opts.get('classification'):
        lines.append(f"• Phân loại: {opts['classification']}")
    if opts.get('deal_type'):
        lines.append(f"• Loại: {opts['deal_type']}")
    if draft.get('date_deadline'):
        lines.append(f"• Ngày chốt dự kiến: {draft['date_deadline']}")
    lines.append('Bấm [Thêm] để lưu trên Odoo, [Chỉnh sửa] để đổi thông tin, hoặc [Hủy] để bỏ nháp.')
    return '\n'.join(lines)


async def handle_crm_edit_button(confirmation_id: str, context, session_state: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Handle [Chỉnh sửa] on a 3-button confirmation preview WITHOUT deleting the draft (Issue 05)."""
    state = copy.deepcopy(session_state or {})
    binding_id = getattr(context, 'telegram_binding_id', None) or 'default'
    if confirmation_id and getattr(context, 'user_id', None):
        confirmation_service.cancel_confirmation(
            confirmation_id=confirmation_id,
            user_id=context.user_id,
            chat_id=getattr(context, 'chat_id', 0),
            telegram_binding_id=binding_id,
            telegram_user_id=getattr(context, 'telegram_user_id', None),
        )
    draft = state.get('create_draft')
    if not draft:
        return ['Đã hủy bản xác nhận cũ. Hiện không còn nháp CRM đang mở để chỉnh sửa.'], state
    draft = _bump_draft(context, draft)
    state['create_draft'] = draft
    state['active'] = True
    return [
        format_quick_create_preview(draft)
        + '\n\nBạn muốn sửa trường nào? (Ví dụ: “Đổi tên thành ..., doanh thu 180 triệu, ưu tiên 2 sao” hoặc “đổi khách thành ...”).'
    ], state


def _build_create_payload(draft: dict[str, Any]) -> dict[str, Any]:
    values: dict[str, Any] = {
        'name': draft.get('name') or f"Cơ hội - {draft.get('company_label') or 'Mới'}",
        'type': draft.get('record_type') or 'opportunity',
        'expected_revenue': float(draft.get('expected_revenue', 0.0)),
        'priority': str(draft.get('priority', '0')),
    }
    if draft.get('partner_id'):
        values['partner_id'] = draft['partner_id']
    if draft.get('contact_label') and draft.get('contact_label') != draft.get('company_label'):
        values['contact_name'] = draft['contact_label']
    if draft.get('company_label'):
        values['partner_name'] = draft['company_label']
    if draft.get('email_from'):
        values['email_from'] = draft['email_from']
    if draft.get('phone'):
        values['phone'] = draft['phone']
    if draft.get('date_deadline'):
        values['date_deadline'] = draft['date_deadline']
    payload: dict[str, Any] = {'values': values}
    if draft.get('company_id'):
        payload['company_id'] = draft['company_id']
    if draft.get('options'):
        payload['options'] = dict(draft['options'])
    return payload


async def _prepare_lost_for_lead(context, lead: dict[str, Any], reason: dict[str, Any], feedback: str | None = None) -> tuple[bool, Any]:
    values: dict[str, Any] = {'lost_reason_id': reason['id']}
    if feedback:
        values['lost_feedback'] = feedback
    payload: dict[str, Any] = {'target_id': lead['id'], 'values': values}
    if lead.get('company_id'):
        payload['company_id'] = lead['company_id']
    override = (
        f"Xác nhận đánh dấu Mất cho cơ hội “{lead.get('name') or lead['id']}”:\n"
        f"• Lý do: {reason.get('name') or reason['id']}"
        + (f"\n• Ghi chú phản hồi: {feedback}" if feedback else '')
    )
    return await prepare_crm_action(context, 'business.crm.lost', payload, button_labels=('Mất', 'Hủy'), preview_override=override)


async def _prepare_won_for_lead(context, lead: dict[str, Any]) -> tuple[bool, Any]:
    payload: dict[str, Any] = {'target_id': lead['id']}
    if lead.get('company_id'):
        payload['company_id'] = lead['company_id']
    override = f"Xác nhận đánh dấu Đạt cho cơ hội “{lead.get('name') or lead['id']}”?"
    return await prepare_crm_action(context, 'business.crm.won', payload, button_labels=('Đạt', 'Hủy'), preview_override=override)


async def handle_crm_button(action: str, token: str, context, session_state: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Handle inline detail-card buttons: crmq (quote), crmr (rental), crmw (won), crml (lost)."""
    state = copy.deepcopy(session_state or {})
    entry = (state.get('card_buttons') or {}).get(token)
    if not entry or entry.get('action') != action:
        return ['Nút thao tác CRM này đã hết hiệu lực. Hãy mở lại phiếu cơ hội.'], state
    if time.time() - float(entry.get('at') or 0) > PREVIEW_TTL_SECONDS:
        return ['Nút thao tác CRM đã quá hạn. Hãy mở lại phiếu cơ hội để cập nhật trạng thái mới.'], state
    lead_id = entry.get('lead_id')
    if not isinstance(lead_id, int) or lead_id <= 0:
        return ['Không xác định được mã cơ hội cho nút bấm này.'], state
    detail = await get_lead_detail(context, lead_id)
    if detail.get('status') != 'ok':
        return [str(detail.get('message') or 'Chưa đọc được trạng thái mới nhất của cơ hội.')], state
    lead = detail['record']
    acts = detail.get('available_actions') or {}
    if entry.get('write_date') and lead.get('write_date') and entry['write_date'] != lead['write_date']:
        # Refresh card buttons to the latest snapshot so the employee confirms against current data
        msgs, new_tokens = build_detail_messages(lead, restricted_fields=detail.get('restricted_fields'), available_actions=acts)
        state['active_lead'] = lead
        state['active_lead_actions'] = acts
        state['card_buttons'] = {
            tok: {'action': act, 'lead_id': lead['id'], 'write_date': lead.get('write_date'), 'at': time.time()}
            for tok, act in new_tokens.items()
        }
        return ['Cơ hội đã thay đổi trên Odoo kể từ lúc mở thẻ. Vui lòng kiểm tra lại bản mới rồi bấm lại nút.'] + msgs, state

    if action == 'won':
        if not acts.get('can_mark_won'):
            return ['Cơ hội này hiện không thể đánh dấu Đạt (có thể đã Đạt, đã lưu trữ hoặc thiếu quyền).'], state
        ok, res = await _prepare_won_for_lead(context, lead)
        return [res], state

    if action == 'lost':
        if not acts.get('can_mark_lost'):
            return ['Cơ hội này hiện không thể đánh dấu Mất (có thể đã Mất, đã Đạt hoặc thiếu quyền).'], state
        reasons_res = await get_crm_options(context, 'lost_reasons', limit=20)
        reasons = reasons_res.get('items') or []
        if not reasons:
            return ['Chưa đọc được danh sách lý do Mất trên Odoo. Vui lòng thử lại hoặc thao tác trên Odoo.'], state
        state['pending_lost'] = {'lead_id': lead['id'], 'lead_name': lead.get('name'), 'company_id': detail.get('company_id'), 'reasons': reasons, 'at': time.time()}
        state['active_lead'] = lead
        state['active'] = True
        lines = [f"Chọn lý do đánh dấu Mất cho “{lead.get('name')}”:"] + [f"{i}. {r.get('name')}" for i, r in enumerate(reasons, 1)]
        lines.append('Nhắn số thứ tự hoặc tên lý do (kèm ghi chú phản hồi nếu có).')
        return ['\n'.join(lines)], state

    if action == 'quote':
        if not acts.get('can_create_quote'):
            return ['Bạn không đủ quyền tạo báo giá từ cơ hội này hoặc cơ hội đã lưu trữ.'], state
        from app.services.conversation_history_store import conversation_history_store as store
        # Issue 13: Never silently wipe an existing quotation draft with lines when clicking [Báo giá mới]!
        existing_sess = store.get_session(
            context.tenant, context.user_id, context.chat_id,
            context.telegram_binding_id, database=context.database,
        ) or {}
        existing_draft = existing_sess.get('active_draft') or {}
        if existing_draft.get('draft_type') == 'quotation':
            existing_opp = (existing_draft.get('quotation_data', {}).get('optional_fields') or {}).get('opportunity_id')
            if existing_opp == lead['id'] and (existing_draft.get('quotation_data', {}).get('lines') or []):
                return [f"Bạn đang có nháp báo giá cho chính cơ hội “{lead.get('name')}” (#{lead['id']}). Các dòng đã nhập vẫn được giữ nguyên — hãy tiếp tục chỉnh sửa hoặc xem trước."], state
            if existing_opp != lead['id'] and (existing_draft.get('quotation_data', {}).get('lines') or []):
                return [f"Hiện đang có nháp báo giá khác chưa hoàn tất (cơ hội #{existing_opp or 'khác'}). Hãy hoàn tất hoặc nhắn “hủy tạo báo giá” trước khi mở báo giá mới cho cơ hội #{lead['id']}."], state
        partner = lead.get('partner') or {}
        partner_id = partner.get('id')
        partner_name = partner.get('name') or lead.get('partner_name') or ''
        company_id = detail.get('company_id') or getattr(context, 'company_id', None) or 1
        draft = {
            'draft_type': 'quotation',
            'draft_id': 'quote_' + secrets.token_hex(8),
            'version': 1,
            'content': 'Báo giá nháp',
            'owner_key': getattr(context, 'owner_key', None),
            'quotation_data': {
                'company_id': company_id,
                'partner_id': partner_id,
                'lines': [],
                'optional_fields': {'opportunity_id': lead['id']},
            },
            'quotation_hints': {
                'partner_label': partner_name,
                'opportunity_id': lead['id'],
                'opportunity_name': lead.get('name'),
                'optional_labels': {'opportunity_id': lead.get('name') or f"#{lead['id']}"},
                'source': 'crm_button',
            },
        }
        store.set_active_draft(
            context.tenant, context.user_id, context.chat_id,
            context.telegram_binding_id, draft, database=context.database,
        )
        state['active'] = False
        prompt = f"Đã mở nháp báo giá gắn với cơ hội “{lead.get('name')}” (#{lead['id']})"
        if partner_id:
            prompt += f" cho khách hàng {partner_name}."
        else:
            prompt += ". Cơ hội chưa có khách hàng liên kết — vui lòng cho biết tên khách hàng."
        prompt += "\nHãy nhập sản phẩm, số lượng và bảng giá bạn muốn dùng."
        return [prompt], state

    if action == 'rental':
        if not acts.get('can_create_rental'):
            return ['Chức năng Báo giá cho thuê chưa được bật hoặc chưa xác minh module sale_renting trên Odoo. Không tự thay bằng báo giá bán.'], state
        from app.business.rental_collector import build_rental_draft
        from app.services.conversation_history_store import conversation_history_store as store
        partner = lead.get('partner') or {}
        company_id = detail.get('company_id') or getattr(context, 'company_id', None) or 1
        rdraft = build_rental_draft(
            opportunity_id=lead['id'],
            opportunity_name=lead.get('name') or f"#{lead['id']}",
            partner_id=partner.get('id'),
            partner_label=partner.get('name') or lead.get('partner_name'),
            company_id=company_id,
            user_timezone=getattr(context, 'timezone', 'Asia/Ho_Chi_Minh') or 'Asia/Ho_Chi_Minh',
        )
        store.set_active_draft(
            context.tenant, context.user_id, context.chat_id,
            context.telegram_binding_id, rdraft, database=context.database,
        )
        state['active'] = False
        return [f"Đã mở nháp báo giá cho thuê gắn với cơ hội “{lead.get('name')}” (#{lead['id']}). Hãy nhập sản phẩm cho thuê, số lượng và thời điểm bắt đầu → kết thúc."], state

    return ['Thao tác nút CRM không được hỗ trợ.'], state


def _match_partner_choice(partner_query: str, items: list[dict[str, Any]], *, allow_unique_contains: bool = False) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Select uniquely matching partner or contact; never guess on duplicates or near-matches."""
    q = str(partner_query or '').strip()
    if not q or not items:
        return None, []
    qf = q.casefold()
    qn = plain(q)
    has_tone = qf != qn
    if has_tone:
        exact = [r for r in items if str(r.get('display_name') or '').strip().casefold() == qf or str(r.get('name') or '').strip().casefold() == qf]
    else:
        exact = [r for r in items if plain(r.get('display_name') or '') == qn or plain(r.get('name') or '') == qn]
    if len(exact) == 1:
        return exact[0], exact
    if len(exact) > 1:
        return None, exact
    if allow_unique_contains and len(items) == 1:
        cand = items[0]
        hay = plain(f"{cand.get('display_name') or ''} {cand.get('name') or ''}")
        if qn and qn in hay:
            return cand, items
    return None, items


def build_detail_messages(record: dict[str, Any], *, restricted_fields: list[str] | None = None, available_actions: dict[str, Any] | None = None) -> tuple[list[Any], dict[str, str]]:
    """Attach the inline action cluster ONCE at the very end of the detail card."""
    chunks = format_crm_detail_card(record, restricted_fields=restricted_fields)
    rows, tokens = build_crm_action_buttons(record, available_actions)
    messages: list[Any] = list(chunks[:-1])
    if rows:
        messages.append(InlineButtonsMessage(chunks[-1], rows))
    else:
        messages.append(chunks[-1])
    return messages, tokens


async def _emit_create_preview(context, draft: dict[str, Any], state: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Build 3-button confirmation preview for create_draft bound to draft_id & version (Issues 05/06/09)."""
    if not draft.get('draft_id'):
        draft['draft_id'] = 'crm_' + secrets.token_hex(8)
    draft['version'] = int(draft.get('version') or 1)
    state['create_draft'] = draft
    state['active'] = True
    ready_for_btn = bool(draft.get('partner_id') or (draft.get('record_type') == 'lead' and draft.get('name')))
    if getattr(context, 'owner_key', None) and ready_for_btn:
        ok, conf = await prepare_crm_action(
            context, 'business.crm.create', _build_create_payload(draft),
            button_labels=('Thêm', 'Chỉnh sửa', 'Hủy'),
            preview_override=format_quick_create_preview(draft),
            draft_id=draft['draft_id'],
            draft_version=draft['version'],
        )
        return [conf], state
    return [format_quick_create_preview(draft)], state


async def _apply_create_fields(context, draft: dict[str, Any], parsed: dict[str, Any], state: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Populate a CRM create draft from parsed user intent, handling org/contact disambiguation cleanly."""
    for field in ('name', 'expected_revenue', 'date_deadline', 'priority'):
        if field in parsed and parsed[field] is not None:
            draft[field] = parsed[field]
    if parsed.get('phone'):
        draft['phone_override'] = parsed['phone']
        draft['phone'] = parsed['phone']
    if parsed.get('options'):
        draft.setdefault('options', {}).update(parsed['options'])
    if parsed.get('partner_query'):
        pq = parsed['partner_query']
        if ',' in pq and not re.search(r'\bco\.?\s*,\s*ltd\b', pq, re.I):
            org_q, contact_q = [s.strip() for s in pq.rsplit(',', 1)]
            orgs = await get_crm_options(context, 'partners', query=org_q)
            org_match, org_cands = _match_partner_choice(org_q, orgs.get('items') or [], allow_unique_contains=not orgs.get('has_more'))
            if not org_match:
                state['create_draft'] = draft
                state['active'] = True
                if org_cands:
                    state['pending_partner_pick'] = {'kind': 'company', 'items': org_cands}
                    opts = '\n'.join(f"{i}. {o.get('display_name') or o.get('name')}" for i, o in enumerate(org_cands, 1))
                    return [f"Có nhiều công ty khớp “{org_q}”. Bạn muốn chọn công ty nào?\n{opts}"], state
                return [f"Chưa xác định duy nhất công ty khách hàng “{org_q}”. Vui lòng chọn hoặc cung cấp tên chính xác."], state
            contacts = await get_crm_options(context, 'contacts', query=contact_q, parent_partner_id=org_match['id'])
            c_match, c_cands = _match_partner_choice(contact_q, contacts.get('items') or [])
            if not c_match:
                state['create_draft'] = draft
                state['active'] = True
                if c_cands:
                    # Issue 18: ALWAYS persist pending_partner_pick for duplicate contacts!
                    state['pending_partner_pick'] = {'kind': 'contact', 'company': org_match, 'items': c_cands}
                    opts = '\n'.join(f"{i}. {c.get('display_name') or c.get('name')}" for i, c in enumerate(c_cands, 1))
                    return [f"Tìm thấy nhiều liên hệ khớp “{contact_q}” tại {org_match['name']}. Bạn muốn chọn ai?\n{opts}"], state
                return [f"Không tìm thấy liên hệ “{contact_q}” thuộc {org_match['name']}. Tôi không tự chọn công ty mẹ; vui lòng làm rõ."], state
            draft['company_partner_id'] = org_match['id']
            draft['company_label'] = org_match.get('display_name') or org_match.get('name')
            draft['partner_id'] = c_match['id']
            draft['contact_label'] = c_match.get('display_name') or c_match.get('name')
            draft['company_only'] = False
            draft['email_from'] = c_match.get('email') or ''
            draft['phone'] = draft.get('phone_override') or c_match.get('phone') or ''
        else:
            orgs = await get_crm_options(context, 'partners', query=pq)
            org_match, org_cands = _match_partner_choice(pq, orgs.get('items') or [], allow_unique_contains=not orgs.get('has_more'))
            if not org_match:
                state['create_draft'] = draft
                state['active'] = True
                if org_cands:
                    state['pending_partner_pick'] = {'kind': 'company', 'items': org_cands}
                    opts = '\n'.join(f"{i}. {o.get('display_name') or o.get('name')}" for i, o in enumerate(org_cands, 1))
                    return [f"Có nhiều công ty khớp “{pq}”. Bạn muốn chọn công ty nào?\n{opts}"], state
                return [f"Không tìm thấy công ty khách hàng “{pq}” trên Odoo."], state
            # Issue 08: Clear stale contact & phone override when changing company; keep user-typed name!
            if draft.get('company_partner_id') and draft['company_partner_id'] != org_match['id']:
                draft.pop('contact_label', None)
                draft.pop('company_only', None)
                draft.pop('phone_override', None)
            draft['company_partner_id'] = org_match['id']
            draft['company_label'] = org_match.get('display_name') or org_match.get('name')
            draft['partner_id'] = org_match['id']
            draft['contact_label'] = None
            draft['company_only'] = True
            draft['email_from'] = org_match.get('email') or ''
            draft['phone'] = draft.get('phone_override') or org_match.get('phone') or ''
    if not draft.get('partner_id') and not draft.get('name'):
        draft['step'] = 'awaiting_company'
        state['create_draft'] = draft
        state['active'] = True
        return [
            'Bạn muốn tạo cơ hội cho công ty khách hàng nào?\n'
            'Có thể ghi kèm tên người liên hệ, tên cơ hội và doanh thu dự kiến (email và số điện thoại sẽ tự động lấy từ hồ sơ liên hệ trên Odoo).'
        ], state
    if not draft.get('name') and draft.get('company_label'):
        draft['name'] = f"{'Lead' if draft.get('record_type') == 'lead' else 'Cơ hội'} - {draft['company_label']}"
    return await _emit_create_preview(context, draft, state)


async def return_to_crm_opportunity(context, *, opportunity_id: int | None = None) -> tuple[list[Any], dict[str, Any]]:
    """Restore active CRM context and re-render the linked opportunity detail card safely."""
    import time as _t
    try:
        state = load_crm_state(context)
    except Exception:
        return [], {}
    cached = state.get('active_lead') if isinstance(state.get('active_lead'), dict) else None
    opp_id = opportunity_id or (cached.get('id') if cached else None)
    if not opp_id:
        return ['Hiện chưa có cơ hội CRM nào được lưu để quay lại. Bạn hãy nhắn “xem danh sách cơ hội”.'], state
    card = None
    avail: dict[str, Any] = {}
    restricted: list[str] | None = None
    try:
        detail = await get_lead_detail(context, int(opp_id))
        if isinstance(detail, dict) and detail.get('status') == 'ok' and isinstance(detail.get('record'), dict):
            card = detail['record']
            avail = detail.get('available_actions') or {}
            restricted = detail.get('restricted_fields')
    except Exception:
        card = None
    if card is None and cached and cached.get('id') == int(opp_id):
        card = cached
    if card is None:
        return [f'Chưa tải lại được chi tiết cơ hội #{opp_id} từ Odoo. Bạn có thể nhắn “xem ID {opp_id}”.'], state
    state['active_lead'] = card
    state['active'] = True
    msgs, tokens = build_detail_messages(card, restricted_fields=restricted, available_actions=avail)
    state['card_buttons'] = {
        tok: {'action': act, 'lead_id': card['id'], 'write_date': card.get('write_date'), 'at': _t.time()}
        for tok, act in tokens.items()
    }
    try:
        save_crm_state(context, state)
    except Exception:
        pass
    return msgs, state


async def handle_crm_turn(text: str, context, session_state: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    """Process one natural CRM turn, returning (messages, updated_crm_session_state)."""
    state = copy.deepcopy(session_state or {})
    raw = str(text or '').strip()
    p_raw = plain(raw)

    # 3-choice draft switch resolution (Section 2 of 2026-12-25-hopita-crm-19-fixes.md)
    if state.get('pending_switch') and not raw.startswith('/'):
        sw = state['pending_switch']
        b_draft = state.get('create_draft') or {}
        if re.fullmatch(r'(?:huy|huy\s+bo|dung\s+lai)(?:\s+(?:nhe|nha|a|di))?', p_raw):
            # Saying bare "hủy" during switch prompt cancels ONLY the switch request, keeping B!
            state.pop('pending_switch', None)
            msgs, state = await _emit_create_preview(context, _bump_draft(context, b_draft), state)
            return ['Đã hủy yêu cầu chuyển nháp. Tôi giữ nguyên bản nháp hiện tại:'] + msgs, state
        if re.search(r'\b(?:giu\s+(?:nhap|ban)|cat\s+ban|tao\s+cai\s+khac|roi\s+lam)\b', p_raw):
            state.pop('pending_switch', None)
            _cancel_draft_confirmations(context, b_draft)
            state.setdefault('saved_drafts', []).append(copy.deepcopy(b_draft))
            state.pop('create_draft', None)
            state.pop('pending_partner_pick', None)
            c_draft = _new_crm_draft(sw['incoming'].get('record_type', 'opportunity'))
            msgs, state = await _apply_create_fields(context, c_draft, sw['incoming'], state)
            return [f"Đã cất bản nháp “{_draft_short_label(b_draft)}”. Dưới đây là bản nháp mới:"] + msgs, state
        if re.search(r'\b(?:huy\s+(?:nhap|ban)|bo\s+ban\s+cu|bo\s+nhap\s+cu|xoa\s+nhap)\b', p_raw):
            state.pop('pending_switch', None)
            _cancel_draft_confirmations(context, b_draft)
            state.pop('create_draft', None)
            state.pop('pending_partner_pick', None)
            c_draft = _new_crm_draft(sw['incoming'].get('record_type', 'opportunity'))
            msgs, state = await _apply_create_fields(context, c_draft, sw['incoming'], state)
            return [f"Đã hủy bản nháp “{_draft_short_label(b_draft)}”. Dưới đây là bản nháp mới:"] + msgs, state
        if re.search(r'\b(?:tiep\s+tuc\s+sua|sua\s+tiep|giu\s+lai\s+ban\s+nay)\b', p_raw):
            state.pop('pending_switch', None)
            msgs, state = await _emit_create_preview(context, _bump_draft(context, b_draft), state)
            return ['Tiếp tục sửa bản nháp hiện tại (đã bỏ yêu cầu tạo mới):'] + msgs, state
        return [OptionButtonsMessage(
            f"Bạn đang soạn “{_draft_short_label(b_draft)}”. Vui lòng chọn một trong 3 cách xử lý:",
            ['Giữ nháp cũ và tạo mới', 'Hủy nháp cũ và tạo mới', 'Tiếp tục sửa nháp cũ'],
        )], state

    # Pending activity pick (Issue 15)
    if state.get('pending_activity_pick') and not raw.startswith('/') and p_raw.isdigit():
        ap = state['pending_activity_pick']
        items = ap.get('items') or []
        idx = int(p_raw)
        if 1 <= idx <= len(items):
            state.pop('pending_activity_pick', None)
            act_id = items[idx - 1]['id']
            if ap['op'] == 'reschedule':
                payload = {'target_id': act_id, 'values': {'date_deadline': ap['date_deadline']}}
                if ap.get('company_id'):
                    payload['company_id'] = ap['company_id']
                ok, res = await prepare_crm_action(context, 'business.activities.update', payload, button_labels=('Xác nhận', 'Hủy'))
                return [res], state
            payload = {'target_id': act_id, 'options': {'feedback': ap.get('feedback') or 'Đã hoàn tất'}}
            if ap.get('company_id'):
                payload['company_id'] = ap['company_id']
            ok, res = await prepare_crm_action(context, 'business.activities.done', payload, button_labels=('Xác nhận', 'Hủy'))
            return [res], state
        return [f'Danh sách hoạt động có {len(items)} mục; vui lòng chọn từ 1 đến {len(items)}.'], state

    # Pending lost reason follow-up
    if state.get('pending_lost') and not raw.startswith('/'):
        if re.fullmatch(r'(?:huy|huy\s+bo|dung\s+lai|bo\s+qua)', p_raw):
            state.pop('pending_lost', None)
            return ['Đã hủy thao tác đánh dấu Mất. Cơ hội giữ nguyên trên Odoo.'], state
        pl = state['pending_lost']
        reasons = pl.get('reasons') or []
        chosen = None
        if p_raw.isdigit() and 1 <= int(p_raw) <= len(reasons):
            chosen = reasons[int(p_raw) - 1]
        else:
            matches = [r for r in reasons if plain(r.get('name') or '') == p_raw or plain(r.get('name') or '') in p_raw]
            if len(matches) == 1:
                chosen = matches[0]
        if chosen:
            feedback = None
            if ' - ' in raw:
                feedback = raw.split(' - ', 1)[1].strip() or None
            state.pop('pending_lost', None)
            lead = {'id': pl['lead_id'], 'name': pl.get('lead_name'), 'company_id': pl.get('company_id')}
            ok, res = await _prepare_lost_for_lead(context, lead, chosen, feedback=feedback)
            return [res], state
        return ['Chưa khớp lý do Mất. Vui lòng chọn đúng số thứ tự hoặc tên lý do trong danh sách (hoặc nhắn “hủy”).'], state

    # Pending quick-create disambiguation or field edit / star / revenue reply
    if state.get('create_draft') and not raw.startswith('/'):
        draft = state['create_draft']
        if re.fullmatch(r'(?:chinh\s+sua|sua\s+lai|doi\s+thong\s+tin)', p_raw):
            draft = _bump_draft(context, draft)
            state['create_draft'] = draft
            return ['Bạn muốn sửa trường nào của nháp? (tên cơ hội, khách hàng, doanh thu, ngày đóng, ưu tiên, phân loại, loại)'], state
        if state.get('pending_partner_pick'):
            pick = state['pending_partner_pick']
            cands = pick.get('items') or []
            if re.fullmatch(r'(?:chi\s+chon\s+cong\s+ty|khong\s+co\s+nguoi\s+lien\s+he|bo\s+qua\s+lien\s+he)', p_raw) and pick.get('company'):
                org = pick['company']
                state.pop('pending_partner_pick', None)
                draft = _bump_draft(context, draft)
                draft['company_partner_id'] = org['id']
                draft['company_label'] = org.get('display_name') or org.get('name')
                draft['partner_id'] = org['id']
                draft['contact_label'] = None
                draft['company_only'] = True
                draft['email_from'] = org.get('email') or ''
                draft['phone'] = org.get('phone') or ''
                if not draft.get('name'):
                    draft['name'] = f"{'Lead' if draft.get('record_type') == 'lead' else 'Cơ hội'} - {draft['company_label']}"
                return await _emit_create_preview(context, draft, state)
            if p_raw.isdigit():
                idx = int(p_raw)
                if 1 <= idx <= len(cands):
                    picked = cands[idx - 1]
                    state.pop('pending_partner_pick', None)
                    draft = _bump_draft(context, draft)
                    if pick.get('kind') == 'contact':
                        if pick.get('company'):
                            draft['company_partner_id'] = pick['company']['id']
                            draft['company_label'] = pick['company'].get('display_name') or pick['company'].get('name')
                        draft['partner_id'] = picked['id']
                        draft['contact_label'] = picked.get('display_name') or picked.get('name')
                        draft['company_only'] = False
                        draft['email_from'] = picked.get('email') or ''
                        draft['phone'] = picked.get('phone') or ''
                    else:
                        draft['company_partner_id'] = picked['id']
                        draft['company_label'] = picked.get('display_name') or picked.get('name')
                        draft['partner_id'] = picked['id']
                        draft['company_only'] = True
                        draft['email_from'] = picked.get('email') or ''
                        draft['phone'] = picked.get('phone') or ''
                    if not draft.get('name') and draft.get('company_label'):
                        draft['name'] = f"{'Lead' if draft.get('record_type') == 'lead' else 'Cơ hội'} - {draft['company_label']}"
                    return await _emit_create_preview(context, draft, state)
                return [f'Danh sách hiện có {len(cands)} lựa chọn; vui lòng chọn từ 1 đến {len(cands)}.'], state
        # Inline priority star click/text during create draft
        prio_ans = parse_priority(raw)
        if prio_ans is not None and len(raw) <= 18:
            draft = _bump_draft(context, draft)
            draft['priority'] = prio_ans
            return await _emit_create_preview(context, draft, state)
        # Inline revenue reply (including explicit 0, field-first verbs like "Doanh thu đổi thành 456765366")
        rev_raw = re.sub(
            r'^(?:doanh\s+thu(?:\s+dự\s+kiến|\s+du\s+kien)?|giá\s+trị|gia\s+tri)\s*'
            r'(?:(?:đổi|doi|sửa|sua|chỉnh|chinh|cập\s+nhật|cap\s+nhat|chuyển|chuyen|nâng|nang|tăng|tang|giảm|giam|đặt|dat)\s+)?'
            r'(?:thành|thanh|sang|lên|len|xuống|xuong|là|la|:)?\s*',
            '', raw, flags=re.I,
        ).strip()
        rev_ans = parse_money_vnd(rev_raw)
        if rev_ans is not None and not state.get('pending_partner_pick') and draft.get('partner_id'):
            draft = _bump_draft(context, draft)
            draft['expected_revenue'] = rev_ans
            return await _emit_create_preview(context, draft, state)
        # Answering awaiting_company (single-line, comma-separated, or multi-line:
        # e.g. "Bệnh viện E, doanh thu 32193102" OR "Bệnh viện E\n23217393"!)
        if (
            not draft.get('partner_id')
            and not state.get('pending_partner_pick')
            and not re.fullmatch(r'(?:huy(?:\s+(?:bo|nhap|tao\s+(?:crm|co\s+hoi|lead)|crm|co\s+hoi|lead))?|dung\s+lai|thoi\s+khong\s+tao\s+nua|bo\s+nhap)(?:\s+(?:nhe|nha|a|di))?', p_raw)
            and not re.search(r'\b(?:tao|them|lap)\s+(?:cho\s+toi\s+)?(?:co\s+hoi|lead|crm)\b', p_raw)
        ):
            partner_lines: list[str] = []
            for ln in (s.strip() for s in re.split(r'\r?\n', raw) if s.strip()):
                # Protect "CO., LTD" while splitting comma-separated inline fields
                protected = re.sub(r'\b(co\.?)\s*,\s*(ltd\b)', r'\1__COMMA__\2', ln, flags=re.I)
                segments = [seg.replace('__COMMA__', ', ').strip() for seg in protected.split(',') if seg.strip()]
                line_partner_parts: list[str] = []
                for seg in segments:
                    seg_p = plain(seg)
                    # Phone number ("0912345678", "SĐT: +84 912 345 678") — NEVER confuse with contact name or revenue!
                    ph_seg = parse_phone_vn(seg)
                    if ph_seg:
                        draft['phone_override'] = ph_seg
                        draft['phone'] = ph_seg
                        continue
                    # Labeled or bare revenue ("doanh thu 32193102", "giá trị: 120 triệu", "32193102")
                    seg_rev_txt = re.sub(r'^(?:doanh\s+thu(?:\s+dự\s+kiến|\s+du\s+kien)?|giá\s+trị|gia\s+tri)\s*:?\s*', '', seg, flags=re.I).strip()
                    rev_seg = parse_money_vnd(seg_rev_txt)
                    if rev_seg is not None and not re.fullmatch(r'0\d{7,11}', seg_rev_txt.replace('.', '').replace(' ', '')):
                        draft['expected_revenue'] = rev_seg
                        continue
                    # Labeled opportunity/lead name ("tên cơ hội: ...")
                    m_nm = re.fullmatch(r'(?:ten\s+)?(?:co\s+hoi|lead)\s*:\s*(.+)', seg_p)
                    if m_nm:
                        draft['name'] = re.sub(r'^[^:]+:\s*', '', seg).strip()
                        continue
                    # Deadline date
                    dt_seg = parse_date_vn(seg)
                    if dt_seg and re.search(r'\d', seg) and len(seg) <= 32:
                        draft['date_deadline'] = dt_seg
                        continue
                    # Star priority
                    prio_seg = parse_priority(seg)
                    if prio_seg is not None and len(seg) <= 20:
                        draft['priority'] = prio_seg
                        continue
                    # Optional classification / deal type
                    opts_seg = parse_classification_and_deal_type(seg)
                    if opts_seg and len(seg_p.split()) <= 5:
                        draft.setdefault('options', {}).update(opts_seg)
                        continue
                    line_partner_parts.append(seg)
                if line_partner_parts:
                    cleaned = ', '.join(line_partner_parts)
                    cleaned = re.sub(r',\s*(?:liên\s+hệ|lien\s+he)\s+(?:(?:anh|chị|chi|ông|ong|bà|ba|em)\s+)?', ', ', cleaned, flags=re.I).strip()
                    partner_lines.append(cleaned)
            if partner_lines:
                pq = partner_lines[0]
                if len(partner_lines) > 1 and not draft.get('name'):
                    draft['name'] = partner_lines[1]
                draft = _bump_draft(context, draft)
                return await _apply_create_fields(context, draft, {'partner_query': pq}, state)

    parsed = parse_crm_intent(text, has_active_crm=bool(state.get('active') or state.get('last_list') or state.get('active_lead')))
    if not parsed:
        return ['Chưa rõ yêu cầu CRM của bạn. Bạn có thể nhắn ví dụ: “Cho tôi xem các cơ hội đang theo đuổi” hoặc “Tạo cơ hội mới”.'], state

    intent = parsed['intent']
    if intent == 'return_to_opportunity':
        return await return_to_crm_opportunity(context)

    if intent == 'cancel':
        # Issue 06 & 17: Cancel ALL pending confirmations tied to active create_draft & clear pending stage!
        _cancel_draft_confirmations(context, state.get('create_draft'))
        saved = state.get('saved_drafts') or []
        new_state = {'saved_drafts': saved} if saved else {}
        return ['Đã hủy nháp CRM đang soạn và vô hiệu toàn bộ nút xác nhận cũ. Không có thay đổi nào trên Odoo.'], new_state

    if intent == 'list_saved_drafts':
        saved = state.get('saved_drafts') or []
        if not saved:
            return ['Hiện chưa có nháp CRM nào đang cất.'], state
        lines = ['Các nháp CRM đã lưu:'] + [
            f"{i}. {_draft_short_label(d)} ({_fmt_money(d.get('expected_revenue', 0.0))})"
            for i, d in enumerate(saved, 1)
        ]
        lines.append('Nhắn “mở lại nháp <tên>” để tiếp tục sửa.')
        return ['\n'.join(lines)], state

    if intent == 'reopen_saved_draft':
        saved = state.get('saved_drafts') or []
        q = plain(parsed.get('query') or '')
        idx_found = next((i for i, d in enumerate(saved) if q and q in plain(_draft_short_label(d))), None)
        if idx_found is None:
            return [f"Không tìm thấy nháp đã lưu khớp “{parsed.get('query') or ''}”."], state
        if state.get('create_draft'):
            _cancel_draft_confirmations(context, state['create_draft'])
            saved.append(copy.deepcopy(state['create_draft']))
        picked = saved.pop(idx_found)
        state['saved_drafts'] = saved
        state.pop('pending_partner_pick', None)
        state.pop('pending_switch', None)
        return await _emit_create_preview(context, _bump_draft(context, picked), state)

    if intent == 'send_customer_message':
        return [
            'Tính năng gửi tin/email trực tiếp cho khách hàng đang tạm tắt để tránh gửi nhầm người nhận thật. '
            'Bạn có thể nhờ tôi lưu thành ghi chú nội bộ trên cơ hội hoặc tự gửi trên Odoo.'
        ], state

    if intent == 'search':
        req = {
            'query': parsed.get('query', ''),
            'record_type': parsed.get('record_type', 'opportunity'),
            'scope': parsed.get('scope', 'mine'),
            'outcome': parsed.get('outcome', 'all'),
            'active_mode': parsed.get('active_mode'),
            'limit': 10,
            'offset': 0,
        }
        data = await search_leads(context, req)
        if data.get('status') == 'ok':
            state['last_search'] = req
            state['last_list'] = data.get('items') or []
            state['last_list_at'] = time.time()
            state['last_has_more'] = bool(data.get('has_more'))
            state['last_next_offset'] = data.get('next_offset')
            state['active'] = True
        return [format_crm_search_result(data)], state

    if intent == 'clear_filters':
        req = {'query': '', 'record_type': 'opportunity', 'scope': 'mine', 'outcome': 'all', 'active_mode': 'active', 'limit': 10, 'offset': 0}
        data = await search_leads(context, req)
        if data.get('status') == 'ok':
            state['last_search'] = req
            state['last_list'] = data.get('items') or []
            state['last_list_at'] = time.time()
            state['last_has_more'] = bool(data.get('has_more'))
            state['last_next_offset'] = data.get('next_offset')
        return [format_crm_search_result(data)], state

    if intent in ('next_page', 'prev_page') and state.get('last_search'):
        req = dict(state['last_search'])
        if intent == 'next_page':
            if not state.get('last_has_more'):
                return ['Bạn đang ở trang cuối của danh sách cơ hội.'], state
            req['offset'] = int(state.get('last_next_offset') or 0)
        else:
            req['offset'] = max(0, int(req.get('offset') or 0) - int(req.get('limit') or 10))
        data = await search_leads(context, req)
        if data.get('status') == 'ok':
            state['last_search'] = req
            state['last_list'] = data.get('items') or []
            state['last_list_at'] = time.time()
            state['last_has_more'] = bool(data.get('has_more'))
            state['last_next_offset'] = data.get('next_offset')
        return [format_crm_search_result(data)], state

    if intent == 'refine_filter' and state.get('last_search'):
        req = dict(state['last_search'])
        req['offset'] = 0
        if 'scope' in parsed:
            req['scope'] = parsed['scope']
        if 'partner_query' in parsed:
            req['partner_query'] = parsed['partner_query']
        data = await search_leads(context, req)
        if data.get('status') == 'ok':
            state['last_search'] = req
            state['last_list'] = data.get('items') or []
            state['last_list_at'] = time.time()
            state['last_has_more'] = bool(data.get('has_more'))
            state['last_next_offset'] = data.get('next_offset')
        return [format_crm_search_result(data)], state

    if intent == 'select_index':
        items = state.get('last_list') or []
        idx = int(parsed['index'])
        if not items or time.time() - float(state.get('last_list_at') or 0) > 1800:
            return ['Danh sách cơ hội đã cũ. Bạn hãy tìm lại trước khi chọn.'], state
        if not (1 <= idx <= len(items)):
            return [f'Danh sách hiện có {len(items)} mục; vui lòng chọn số từ 1 đến {len(items)}.'], state
        target_id = items[idx - 1]['id']
        detail = await get_lead_detail(context, target_id)
        if detail.get('status') != 'ok':
            return [str(detail.get('message') or 'Chưa đọc được chi tiết cơ hội.')], state
        state['active_lead'] = detail['record']
        state['active_lead_actions'] = detail.get('available_actions') or {}
        state['active'] = True
        msgs, tokens = build_detail_messages(
            detail['record'],
            restricted_fields=detail.get('restricted_fields'),
            available_actions=detail.get('available_actions'),
        )
        state['card_buttons'] = {
            tok: {'action': act, 'lead_id': detail['record']['id'], 'write_date': detail['record'].get('write_date'), 'at': time.time()}
            for tok, act in tokens.items()
        }
        return msgs, state

    if intent == 'ask_field':
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở. Bạn hãy tìm và chọn một cơ hội trước nhé.'], state
        if parsed['field'] == 'partner':
            p_name = (lead.get('partner') or {}).get('name') or lead.get('partner_name') or 'Chưa có khách hàng'
            return [f"Khách hàng của “{lead.get('name')}”: {p_name}"], state
        s_name = (lead.get('stage') or {}).get('name') or 'Chưa rõ giai đoạn'
        return [f"Cơ hội “{lead.get('name')}” đang ở giai đoạn: {s_name}"], state

    if intent == 'timeline':
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở để xem lịch sử.'], state
        tl = await get_crm_timeline(context, lead['id'], section='all')
        if tl.get('status') != 'ok':
            return [str(tl.get('message') or 'Chưa đọc được lịch sử cơ hội.')], state
        parts = [f"Lịch sử của “{lead.get('name')}”:"]
        acts = (tl.get('activities') or {}).get('items') or []
        if acts:
            parts.append('Hoạt động đang mở:')
            for a in acts:
                tag = ' [Quá hạn]' if a.get('overdue') else ''
                parts.append(f"• {(a.get('type') or {}).get('name') or 'Hoạt động'} ({a.get('date_deadline')}){tag}: {a.get('summary') or ''}")
        chat = (tl.get('chatter') or {}).get('items') or []
        if chat:
            parts.append('Trao đổi gần đây:')
            for m in chat[:5]:
                parts.append(f"• {(m.get('author') or {}).get('name') or 'Hệ thống'} ({m.get('date') or ''}): {m.get('body_text') or ''}")
        for w in tl.get('warnings') or []:
            parts.append(f'Lưu ý: {w}')
        return ['\n'.join(parts)], state

    if intent == 'create':
        existing_draft = state.get('create_draft')
        # Section 2 Draft Switching: if B already has customer/name and user requests C, ask 3 choices & lock B's buttons!
        if (
            existing_draft
            and (existing_draft.get('partner_id') or existing_draft.get('name'))
            and (parsed.get('is_new_separate') or parsed.get('partner_query') or parsed.get('name'))
        ):
            _cancel_draft_confirmations(context, existing_draft)
            state['pending_switch'] = {'incoming': parsed, 'incoming_text': raw, 'at': time.time()}
            b_lbl = _draft_short_label(existing_draft)
            return [OptionButtonsMessage(
                f"Bạn đang soạn cơ hội “{b_lbl}”. Bạn muốn làm gì với bản nháp này?",
                ['Giữ nháp cũ và tạo mới', 'Hủy nháp cũ và tạo mới', 'Tiếp tục sửa nháp cũ'],
            )], state
        draft = existing_draft if (existing_draft and parsed.get('record_type') == existing_draft.get('record_type')) else _new_crm_draft(parsed.get('record_type', 'opportunity'))
        return await _apply_create_fields(context, draft, parsed, state)

    if intent == 'mark_won':
        lead, err = await _resolve_target_lead(context, state, parsed.get('target_query'))
        if err:
            return [err], state
        ok, res = await _prepare_won_for_lead(context, lead)
        return [res], state

    if intent == 'mark_lost':
        lead, err = await _resolve_target_lead(context, state, parsed.get('target_query'))
        if err:
            return [err], state
        reasons_res = await get_crm_options(context, 'lost_reasons', limit=20)
        reasons = reasons_res.get('items') or []
        if not reasons:
            return ['Chưa đọc được danh sách lý do Mất trên Odoo.'], state
        rq = parsed.get('reason_query')
        if rq:
            matches = [r for r in reasons if plain(r.get('name') or '') == plain(rq) or plain(rq) in plain(r.get('name') or '')]
            if len(matches) == 1:
                ok, res = await _prepare_lost_for_lead(context, lead, matches[0])
                return [res], state
        state['pending_lost'] = {'lead_id': lead['id'], 'lead_name': lead.get('name'), 'company_id': lead.get('company_id'), 'reasons': reasons, 'at': time.time()}
        lines = [f"Chọn lý do đánh dấu Mất cho “{lead.get('name')}”:"] + [f"{i}. {r.get('name')}" for i, r in enumerate(reasons, 1)]
        return ['\n'.join(lines)], state

    if intent in ('reopen', 'archive', 'restore'):
        lead, err = await _resolve_target_lead(context, state, parsed.get('target_query'))
        if err:
            return [err], state
        action_name = f'business.crm.{intent}'
        payload = {'target_id': lead['id']}
        if lead.get('company_id'):
            payload['company_id'] = lead['company_id']
        ok, res = await prepare_crm_action(context, action_name, payload, button_labels=('Xác nhận', 'Hủy'))
        return [res], state

    if intent == 'update':
        # Issue 03: Prioritize active create_draft when editing fields (unless user explicitly wants to change stage on a saved lead)
        if state.get('create_draft') and not parsed.get('stage_query'):
            draft = _bump_draft(context, state['create_draft'])
            if parsed.get('options'):
                draft.setdefault('options', {}).update(parsed['options'])
            return await _apply_create_fields(context, draft, parsed, state)
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở để cập nhật. Bạn hãy tìm và chọn cơ hội trước.'], state
        # Issue 17: Any independent new update clears stale pending_stage_after_update!
        state.pop('pending_stage_after_update', None)
        values: dict[str, Any] = {}
        options: dict[str, Any] = dict(parsed.get('options') or {})
        if parsed.get('name'):
            values['name'] = parsed['name']
        if parsed.get('expected_revenue') is not None:
            values['expected_revenue'] = float(parsed['expected_revenue'])
        if parsed.get('date_deadline'):
            values['date_deadline'] = parsed['date_deadline']
        if parsed.get('priority') is not None:
            values['priority'] = str(parsed['priority'])
        if parsed.get('partner_query'):
            pq = parsed['partner_query']
            if ' bên ' in pq:
                c_q, o_q = [s.strip() for s in pq.split(' bên ', 1)]
            elif ',' in pq and not re.search(r'\bco\.?\s*,\s*ltd\b', pq, re.I):
                o_q, c_q = [s.strip() for s in pq.rsplit(',', 1)]
            else:
                o_q, c_q = pq, None
            orgs = await get_crm_options(context, 'partners', query=o_q)
            org_match, _ = _match_partner_choice(o_q, orgs.get('items') or [], allow_unique_contains=not orgs.get('has_more'))
            if not org_match:
                return [f'Chưa xác định duy nhất công ty “{o_q}”. Vui lòng chọn rõ hơn.'], state
            if c_q:
                contacts = await get_crm_options(context, 'contacts', query=c_q, parent_partner_id=org_match['id'])
                c_match, c_cands = _match_partner_choice(c_q, contacts.get('items') or [])
                if not c_match:
                    return [f'Chưa xác định duy nhất liên hệ “{c_q}” tại {org_match["name"]}. Không tự đổi sang công ty mẹ.'], state
                values['partner_id'] = c_match['id']
            else:
                values['partner_id'] = org_match['id']
        if parsed.get('stage_query'):
            sq = parsed['stage_query']
            stages_res = await get_crm_options(context, 'stages', query=sq, lead_id=lead['id'], limit=20)
            sitems = stages_res.get('items') or []
            s_exact = [s for s in sitems if plain(s.get('name') or '') == plain(sq)]
            stage_match = s_exact[0] if len(s_exact) == 1 else (sitems[0] if len(sitems) == 1 else None)
            if not stage_match:
                return [f'Chưa xác định duy nhất giai đoạn “{sq}” trong đội của cơ hội.'], state
            if stage_match.get('is_won'):
                return ['Chỉ được chuyển sang giai đoạn Đạt khi bạn bấm nút [Đạt] cho đúng cơ hội.'], state
            if values or options:
                payload = {'target_id': lead['id'], 'values': values, **({'options': options} if options else {})}
                if lead.get('company_id'):
                    payload['company_id'] = lead['company_id']
                ok, res = await prepare_crm_action(context, 'business.crm.update', payload, button_labels=('Xác nhận', 'Hủy'))
                if ok and hasattr(res, 'confirmation_id'):
                    state['pending_stage_after_update'] = {
                        'lead_id': lead['id'],
                        'stage': stage_match,
                        'step1_conf_id': res.confirmation_id,
                    }
                return [f'Sẽ tách 2 bước: (1) cập nhật thông tin cơ hội, (2) chuyển sang giai đoạn “{stage_match["name"]}”.', res], state
            payload = {'target_id': lead['id'], 'values': {'stage_id': stage_match['id']}}
            if lead.get('company_id'):
                payload['company_id'] = lead['company_id']
            ok, res = await prepare_crm_action(context, 'business.crm.stage', payload, button_labels=('Xác nhận', 'Hủy'))
            return [res], state
        if not values and not options:
            return ['Bạn muốn cập nhật trường nào cho cơ hội này?'], state
        payload = {'target_id': lead['id'], 'values': values, **({'options': options} if options else {})}
        if lead.get('company_id'):
            payload['company_id'] = lead['company_id']
        ok, res = await prepare_crm_action(context, 'business.crm.update', payload, button_labels=('Xác nhận', 'Hủy'))
        return [res], state

    if intent == 'add_note':
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở để ghi chú nội bộ.'], state
        body = (parsed.get('body') or '').strip()
        if not body:
            return ['Vui lòng nhập nội dung ghi chú nội bộ.'], state
        payload = {'target_kind': 'crm', 'target_id': lead['id'], 'options': {'body': body}}
        if lead.get('company_id'):
            payload['company_id'] = lead['company_id']
        ok, res = await prepare_crm_action(context, 'business.notes.create', payload)
        return [res], state

    if intent in ('activities_overdue', 'activities_today'):
        lead = state.get('active_lead')
        if lead:
            tl = await get_crm_timeline(context, lead['id'], section='activities')
            if tl.get('status') != 'ok':
                return [str(tl.get('message') or 'Chưa đọc được hoạt động của cơ hội.')], state
            raw_acts = (tl.get('activities') or {}).get('items') or []
            if intent == 'activities_overdue':
                filtered = [a for a in raw_acts if a.get('overdue')]
                lbl = 'quá hạn'
            else:
                from datetime import date as _date
                today_iso = _date.today().isoformat()
                filtered = [a for a in raw_acts if a.get('overdue') or str(a.get('date_deadline') or '') == today_iso]
                lbl = 'hôm nay / quá hạn'
            if not filtered:
                return [f"Cơ hội “{lead.get('name')}” không có hoạt động {lbl}."], state
            lines = [f"Hoạt động {lbl} của “{lead.get('name')}”:"] + [
                f"• {(a.get('type') or {}).get('name') or 'Hoạt động'} (hạn {a.get('date_deadline')}): {a.get('summary') or ''}"
                for a in filtered
            ]
            return ['\n'.join(lines)], state
        return ['Bạn hãy mở một cơ hội trước để xem hoạt động của cơ hội đó.'], state

    if intent == 'activity_create':
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở để lên lịch hoạt động.'], state
        if not parsed.get('date_deadline'):
            return ['Vui lòng cho biết ngày thực hiện hoạt động (ví dụ: ngày mai, thứ sáu, 30/12/2026).'], state
        atypes = await get_crm_options(context, 'activity_types', limit=25)
        models_res = await gw_request(context, 'POST', 'business/lookup', {'kind': 'models', 'query': ''})
        model_id = next((m['id'] for m in (models_res.get('items') or []) if m.get('model') == 'crm.lead'), None)
        kind_kw = parsed.get('activity_kind') or 'todo'
        type_match = _match_activity_type(atypes.get('items') or [], kind_kw)
        if not model_id:
            return ['Chưa tra cứu được mô hình crm.lead trên Odoo.'], state
        if not type_match:
            return [f'Chưa tìm thấy loại hoạt động phù hợp cho “{kind_kw}” trên Odoo (không tự chọn loại khác như Email).'], state
        values: dict[str, Any] = {
            'res_model_id': model_id,
            'res_id': lead['id'],
            'activity_type_id': type_match['id'],
            'date_deadline': parsed['date_deadline'],
            'summary': parsed.get('summary') or '',
        }
        if getattr(context, 'odoo_uid', None):
            values['user_id'] = context.odoo_uid
        payload = {'values': values}
        if lead.get('company_id'):
            payload['company_id'] = lead['company_id']
        ok, res = await prepare_crm_action(context, 'business.activities.create', payload, button_labels=('Xác nhận', 'Hủy'))
        return [res], state

    if intent in ('activity_reschedule', 'activity_done'):
        lead = state.get('active_lead')
        if not lead:
            return ['Chưa có cơ hội nào đang mở để cập nhật hoạt động.'], state
        tl = await get_crm_timeline(context, lead['id'], section='activities')
        raw_items = (tl.get('activities') or {}).get('items') or []
        kind_filter = parsed.get('activity_kind')
        items = [a for a in raw_items if _activity_matches_kind(a, kind_filter)]
        if not items:
            if kind_filter and raw_items:
                return [f'Không tìm thấy hoạt động loại “{kind_filter}” đang mở (không tự lấy loại khác như Email).'], state
            return ['Cơ hội hiện không có hoạt động đang mở phù hợp.'], state
        if len(items) > 1:
            op = 'reschedule' if intent == 'activity_reschedule' else 'done'
            state['pending_activity_pick'] = {
                'op': op,
                'items': items,
                'company_id': lead.get('company_id'),
                'date_deadline': parsed.get('date_deadline'),
                'feedback': parsed.get('feedback') or 'Đã hoàn tất',
            }
            lines = ['Có nhiều hoạt động phù hợp. Bạn chọn số thứ tự nào?'] + [
                f"{i}. {(a.get('type') or {}).get('name') or 'Hoạt động'} ({a.get('date_deadline')}): {a.get('summary') or ''}"
                for i, a in enumerate(items, 1)
            ]
            return ['\n'.join(lines)], state
        act_id = items[0]['id']
        if intent == 'activity_reschedule':
            if not parsed.get('date_deadline'):
                return ['Vui lòng cho biết ngày mới cho hoạt động.'], state
            payload = {'target_id': act_id, 'values': {'date_deadline': parsed['date_deadline']}}
            if lead.get('company_id'):
                payload['company_id'] = lead['company_id']
            ok, res = await prepare_crm_action(context, 'business.activities.update', payload, button_labels=('Xác nhận', 'Hủy'))
            return [res], state
        payload = {'target_id': act_id, 'options': {'feedback': parsed.get('feedback') or 'Đã hoàn tất'}}
        if lead.get('company_id'):
            payload['company_id'] = lead['company_id']
        ok, res = await prepare_crm_action(context, 'business.activities.done', payload, button_labels=('Xác nhận', 'Hủy'))
        return [res], state

    return [f'Đã nhận yêu cầu CRM ({intent}). Vui lòng xác nhận trên bản xem trước tương ứng.'], state
