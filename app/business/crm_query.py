"""Agent-side HTTP wrappers and Vietnamese formatters (ALEXANDAVE detail card) for CRM."""
from __future__ import annotations

from typing import Any

from app.business.client import request as gw_request


def _fmt_money(amount: Any, currency: dict[str, Any] | None = None) -> str:
    if amount is None:
        return 'Chưa có thông tin'
    try:
        num = float(amount)
    except (TypeError, ValueError):
        return str(amount)
    unit = (currency or {}).get('name') or 'đ'
    if unit == 'VND':
        unit = 'đ'
    if num.is_integer():
        return f"{int(num):,}".replace(',', '.') + f" {unit}"
    return f"{num:,.2f}".replace(',', 'X').replace('.', ',').replace('X', '.') + f" {unit}"


def _fmt_percent(prob: Any) -> str:
    if prob is None:
        return 'Chưa có thông tin'
    try:
        return f"{float(prob):.2f}".replace('.', ',') + '%'
    except (TypeError, ValueError):
        return str(prob)


def _fmt_stars(priority: Any) -> str:
    try:
        n = max(0, min(3, int(str(priority or '0'))))
    except ValueError:
        n = 0
    return '★' * n + '☆' * (3 - n)


async def search_leads(context, params: dict[str, Any]) -> dict[str, Any]:
    return await gw_request(context, 'POST', 'business/crm/search', params)


async def get_lead_detail(context, lead_id: int, company_id: int | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {'lead_id': lead_id}
    if company_id:
        payload['company_id'] = company_id
    return await gw_request(context, 'POST', 'business/crm/detail', payload)


async def get_crm_options(context, kind: str, *, query: str = '', company_id: int | None = None, lead_id: int | None = None, team_id: int | None = None, parent_partner_id: int | None = None, limit: int = 10, offset: int = 0) -> dict[str, Any]:
    payload: dict[str, Any] = {'kind': kind, 'query': query, 'limit': limit, 'offset': offset}
    if company_id:
        payload['company_id'] = company_id
    if lead_id:
        payload['lead_id'] = lead_id
    if team_id:
        payload['team_id'] = team_id
    if parent_partner_id:
        payload['parent_partner_id'] = parent_partner_id
    return await gw_request(context, 'POST', 'business/crm/options', payload)


async def get_crm_timeline(context, lead_id: int, *, section: str = 'all', company_id: int | None = None, limit: int = 10, offset: int = 0) -> dict[str, Any]:
    payload: dict[str, Any] = {'lead_id': lead_id, 'section': section, 'limit': limit, 'offset': offset}
    if company_id:
        payload['company_id'] = company_id
    return await gw_request(context, 'POST', 'business/crm/timeline', payload)


def format_crm_search_result(data: dict[str, Any]) -> str:
    if data.get('status') != 'ok':
        return str(data.get('message') or 'Chưa tra cứu được dữ liệu CRM.')
    items = data.get('items') or []
    scope_label = {'mine': 'của bạn', 'team': 'của đội', 'accessible': 'bạn được phép xem'}.get(data.get('scope_used'), '')
    if not items:
        stages = data.get('stages') or {}
        if stages.get('status') == 'unreadable':
            return 'Không có cơ hội khớp bộ lọc này. (Chưa kiểm tra được danh sách giai đoạn trên Odoo.)'
        return 'Không có cơ hội khớp bộ lọc này. Bạn có thể nhắn “bỏ lọc” hoặc mở rộng phạm vi tìm kiếm.'
    lines = [f"Danh sách cơ hội {scope_label} ({len(items)} mục):".strip()]
    for idx, row in enumerate(items, 1):
        partner = (row.get('partner') or {}).get('name') or row.get('partner_name') or 'Chưa có khách hàng'
        stage = (row.get('stage') or {}).get('name') or 'Chưa rõ giai đoạn'
        owner = (row.get('user') or {}).get('name') or 'Chưa phân công'
        outcome_tag = {'won': ' [Đạt]', 'lost': ' [Mất]'}.get(row.get('outcome'), '')
        arch_tag = ' [Đã lưu trữ]' if row.get('active') is False else ''
        rev = _fmt_money(row.get('expected_revenue'), row.get('currency'))
        lines.append(f"{idx}. {row.get('name') or 'Chưa đặt tên'} (#{row['id']}){outcome_tag}{arch_tag}")
        lines.append(f"   Khách: {partner} | Giai đoạn: {stage} | Phụ trách: {owner} | Dự kiến: {rev}")
    if data.get('has_more'):
        lines.append('Còn trang tiếp theo — nhắn “xem tiếp” để xem thêm hoặc “xem số <STT>” để mở chi tiết.')
    else:
        lines.append('Nhắn “xem số <STT>” để mở phiếu chi tiết.')
    return '\n'.join(lines)


def format_crm_detail_card(record: dict[str, Any], *, restricted_fields: list[str] | None = None) -> list[str]:
    """Render the full ALEXANDAVE CRM detail card, chunked safely if description is long."""
    restricted = set(restricted_fields or [])

    def _val(key: str, actual: Any, empty_label: str = 'Chưa có thông tin') -> str:
        if key in restricted:
            return 'Không đủ quyền xem'
        if actual in (None, False, ''):
            return empty_label
        return str(actual)

    title = record.get('name') or 'Chưa đặt tên'
    stage_name = (record.get('stage') or {}).get('name') or 'Chưa có giai đoạn'
    outcome_note = ''
    if record.get('outcome') == 'won':
        outcome_note = ' • Kết quả: Đạt'
    elif record.get('outcome') == 'lost':
        outcome_note = ' • Kết quả: Mất'
    if record.get('active') is False:
        outcome_note += ' • Trạng thái: Đã lưu trữ'

    partner_disp = (record.get('partner') or {}).get('name')
    # Prefer live Studio form display fields ('Tên người', 'Tên công ty') when Gateway discovered them.
    contact_name = record['display_person_name'] if 'display_person_name' in record else record.get('contact_name')
    company_name = record['display_company_name'] if 'display_company_name' in record else record.get('partner_name')

    cls_val = record.get('classification') or ('Chưa xác minh trường' if record.get('classification_available') is False else 'Chưa chọn')
    dt_val = record.get('deal_type') or ('Chưa xác minh trường' if record.get('deal_type_available') is False else 'Chưa chọn')

    tags = record.get('tags') or []
    tags_text = ', '.join(t.get('name', '') for t in tags if t.get('name')) if tags else 'Chưa có thẻ'
    owner_name = (record.get('user') or {}).get('name')
    deadline = record.get('date_deadline') or 'Chưa có ngày dự kiến'
    note_text = record.get('description_text') or 'Chưa có ghi chú'

    lines = [
        f"📌 {title}",
        f"Giai đoạn hiện tại: {stage_name}{outcome_note}",
        f"Doanh thu dự kiến: {_fmt_money(record.get('expected_revenue'), record.get('currency'))} | Xác suất: {_fmt_percent(record.get('probability'))}",
        f"Liên hệ: {_val('partner_id', partner_disp)}",
        f"Tên người: {_val('contact_name', contact_name)}",
        f"Tên công ty: {_val('partner_name', company_name)}",
        f"Email: {_val('email_from', record.get('email_from'))}",
        f"Điện thoại: {_val('phone', record.get('phone'))}",
        f"Phân loại: {cls_val}",
        f"Loại: {dt_val}",
        f"Nhân viên sales: {_val('user_id', owner_name)}",
        f"Ngày đóng dự kiến: {deadline}",
        f"Mức độ ưu tiên: {_fmt_stars(record.get('priority'))}",
        f"Thẻ: {tags_text}",
    ]
    if record.get('lost_reason'):
        lines.append(f"Lý do Mất: {record['lost_reason'].get('name')}")
    header = '\n'.join(lines)
    note_block = f"Ghi chú:\n{note_text}"
    full = f"{header}\n{note_block}"
    if len(full) <= 3500:
        return [full]
    chunks = [header]
    remaining = note_block
    while remaining:
        chunks.append(remaining[:3500])
        remaining = remaining[3500:]
    return chunks
