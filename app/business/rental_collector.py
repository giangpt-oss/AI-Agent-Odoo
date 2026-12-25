"""Rental quotation draft collector anchored to a CRM opportunity (Odoo 19 sale_renting).

Explicitly distinguishes rental period (start -> end & duration_days) from quote validity_date
and CRM date_deadline. Calls Gateway rental/options and rental/preview (read-only onchange) and
creates strictly via ConfirmationPreview -> business.sales.rental_create.
"""
from __future__ import annotations

import copy
import re
import secrets
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from app.business.client import request as gw_request
from app.business.crm_local import parse_money_vnd, plain
from app.services.confirmation_service import ConfirmationPreview, confirmation_service


def build_rental_draft(
    *,
    opportunity_id: int,
    opportunity_name: str,
    partner_id: int | None,
    partner_label: str | None,
    company_id: int,
    user_timezone: str = 'Asia/Ho_Chi_Minh',
) -> dict[str, Any]:
    return {
        'draft_type': 'rental_quotation',
        'draft_id': 'rent_' + secrets.token_hex(8),
        'version': 1,
        'opportunity_id': opportunity_id,
        'opportunity_name': opportunity_name,
        'partner_id': partner_id,
        'partner_label': partner_label,
        'company_id': company_id,
        'timezone': user_timezone,
        'rental_start': None,
        'rental_end': None,
        'rental_start_display': None,
        'rental_end_display': None,
        'duration_label': None,
        'pricelist_id': None,
        'pricelist_label': None,
        'lines': [],
        'pending_pick': None,
    }


def validate_rental_period(start_iso: str | None, end_iso: str | None) -> tuple[bool, str]:
    if not start_iso or not end_iso:
        return False, 'Vui lòng cung cấp cả thời điểm bắt đầu và kết thúc cho giai đoạn cho thuê.'
    try:
        s = datetime.fromisoformat(str(start_iso).replace('Z', '+00:00'))
        e = datetime.fromisoformat(str(end_iso).replace('Z', '+00:00'))
    except ValueError:
        return False, 'Định dạng thời gian cho thuê chưa hợp lệ.'
    if e <= s:
        return False, 'Thời điểm kết thúc cho thuê phải sau thời điểm bắt đầu.'
    return True, ''


def _parse_local_dt(raw: str, tz: ZoneInfo, base: datetime) -> datetime | None:
    s = plain(raw).strip()
    m_time = re.search(r'(\d{1,2})\s*(?:h|:|gio)\s*(\d{0,2})', s)
    hour = int(m_time.group(1)) if m_time else 8
    minute = int(m_time.group(2)) if (m_time and m_time.group(2)) else 0
    if 'chieu' in s or 'toi' in s:
        if 1 <= hour < 12:
            hour += 12
    m_dmy = re.search(r'(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?', s)
    if m_dmy:
        day, month = int(m_dmy.group(1)), int(m_dmy.group(2))
        yr = int(m_dmy.group(3)) if m_dmy.group(3) else base.year
        if yr < 100:
            yr += 2000
        try:
            return datetime(yr, month, day, hour, minute, tzinfo=tz)
        except ValueError:
            return None
    if 'hom nay' in s:
        return base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if 'ngay mai' in s or re.search(r'\bmai\b', s):
        d = base + timedelta(days=1)
        return d.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return None


def parse_rental_period_vn(text: str, tz_name: str = 'Asia/Ho_Chi_Minh') -> tuple[datetime | None, datetime | None]:
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo('Asia/Ho_Chi_Minh')
    now_local = datetime.now(tz)
    p = plain(text)
    m_range = re.search(r'\btu\s+(.+?)\s+(?:den|toi|->|→)\s+(.+?)(?:\s*(?:,|;|\n|bang\s+gia|don\s+gia|$))', p)
    if m_range:
        s_dt = _parse_local_dt(m_range.group(1), tz, now_local)
        e_dt = _parse_local_dt(m_range.group(2), tz, now_local)
        if s_dt and e_dt:
            return s_dt, e_dt
    return None, None


def _fmt_vnd(val: Any, currency: str = 'VND') -> str:
    if val is None:
        return 'Theo Odoo'
    unit = 'đ' if currency == 'VND' else currency
    try:
        num = float(val)
        return f"{int(round(num)):,}".replace(',', '.') + f' {unit}'
    except (TypeError, ValueError):
        return str(val)


def format_rental_preview(draft: dict[str, Any], pricing: dict[str, Any] | None = None) -> str:
    start = draft.get('rental_start_display') or draft.get('rental_start') or 'Chưa nhập'
    end = draft.get('rental_end_display') or draft.get('rental_end') or 'Chưa nhập'
    dur = (
        f"{pricing['duration_days']} ngày" if pricing and pricing.get('duration_days') is not None
        else draft.get('duration_label') or 'Theo Odoo'
    )
    lines = [
        'Báo giá cho thuê (chờ xác nhận)',
        f"• Cơ hội nguồn: {draft.get('opportunity_name') or draft.get('opportunity_id')} (#{draft.get('opportunity_id')})",
        f"• Khách hàng: {draft.get('partner_label') or 'Chưa chọn'}",
        f"• Bảng giá: {(pricing or {}).get('pricelist_name') or draft.get('pricelist_label') or 'Chưa chọn'}",
        f"• Giai đoạn cho thuê: {start} → {end} ({dur})",
    ]
    plines = (pricing or {}).get('lines') or draft.get('lines') or []
    for idx, ln in enumerate(plines, 1):
        pu = _fmt_vnd(ln.get('price_unit'), (pricing or {}).get('currency') or 'VND') if ln.get('price_unit') is not None else 'Theo Odoo'
        lines.append(f"• Dòng {idx}: {ln.get('product_name')} — SL: {ln.get('quantity')} — Đơn giá: {pu}")
    if pricing and pricing.get('amount_total') is not None:
        cur = pricing.get('currency') or 'VND'
        lines.append(f"• Trước thuế: {_fmt_vnd(pricing.get('amount_untaxed'), cur)} | Thuế: {_fmt_vnd(pricing.get('amount_tax'), cur)} | Tổng: {_fmt_vnd(pricing.get('amount_total'), cur)}")
    return '\n'.join(lines)


def _cancel_rental_confirmations(context, draft: dict[str, Any]) -> None:
    if draft.get('draft_id') and getattr(context, 'user_id', None):
        try:
            confirmation_service.cancel_pending_draft_confirmations(
                user_id=context.user_id,
                chat_id=getattr(context, 'chat_id', 0),
                telegram_binding_id=getattr(context, 'telegram_binding_id', None) or 'default',
                draft_id=draft['draft_id'],
            )
        except Exception:
            pass


async def handle_rental_turn(text: str, context, draft: dict[str, Any]) -> tuple[list[Any], dict[str, Any] | None]:
    """Process one turn inside an active rental_quotation draft. Returns (messages, updated_draft_or_None)."""
    d = copy.deepcopy(draft)
    raw = str(text or '').strip()
    p = plain(raw)
    tz_name = d.get('timezone') or getattr(context, 'timezone', 'Asia/Ho_Chi_Minh') or 'Asia/Ho_Chi_Minh'
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo('Asia/Ho_Chi_Minh')

    # Cancel and return to the linked CRM opportunity cleanly
    if re.fullmatch(r'(?:huy(?:\s+(?:bo|nhap|cho\s+thue|bao\s+gia\s+cho\s+thue))?|quay\s+lai\s+crm|dung\s+lai)', p):
        _cancel_rental_confirmations(context, d)
        from app.business.crm_collector import return_to_crm_opportunity
        card_msgs, _ = await return_to_crm_opportunity(context, opportunity_id=d.get('opportunity_id'))
        return ['Đã hủy nháp báo giá cho thuê và quay lại cơ hội CRM. Không có thay đổi nào trên Odoo.'] + card_msgs, None

    # Disambiguation selection by number
    if d.get('pending_pick') and p.isdigit():
        pick = d['pending_pick']
        cands = pick.get('items') or []
        idx = int(p)
        if 1 <= idx <= len(cands):
            chosen = cands[idx - 1]
            d['pending_pick'] = None
            _cancel_rental_confirmations(context, d)
            d['version'] = int(d.get('version') or 1) + 1
            if pick['kind'] == 'products':
                d.setdefault('lines', []).append({
                    'product_id': chosen['id'],
                    'product_name': chosen.get('display_name') or chosen.get('name'),
                    'quantity': pick.get('quantity', 1),
                    'price_unit': pick.get('price_unit'),
                })
            elif pick['kind'] == 'pricelists':
                d['pricelist_id'] = chosen['id']
                d['pricelist_label'] = chosen.get('display_name') or chosen.get('name')
        else:
            return [f'Danh sách hiện có {len(cands)} lựa chọn; vui lòng chọn từ 1 đến {len(cands)}.'], d

    # Duration adjustment ("đổi thành 3 ngày")
    m_dur = re.search(r'\b(?:doi|chuyen)\s+(?:thanh|sang)\s+(\d+)\s+ngay\b', p)
    if m_dur and d.get('rental_start'):
        days = max(1, int(m_dur.group(1)))
        s_dt = datetime.fromisoformat(d['rental_start']).astimezone(tz)
        e_dt = s_dt + timedelta(days=days)
        _cancel_rental_confirmations(context, d)
        d['version'] = int(d.get('version') or 1) + 1
        d['rental_end'] = e_dt.isoformat()
        d['rental_end_display'] = e_dt.strftime('%d/%m/%Y %H:%M')
        d['duration_label'] = f'{days} ngày'

    # Parse period range ("từ 15h 25/12 đến 15h 26/12")
    s_dt, e_dt = parse_rental_period_vn(raw, tz_name)
    if s_dt and e_dt:
        if e_dt <= s_dt:
            return ['Thời điểm kết thúc cho thuê phải sau thời điểm bắt đầu. Vui lòng nhập lại kỳ thuê.'], d
        _cancel_rental_confirmations(context, d)
        d['version'] = int(d.get('version') or 1) + 1
        d['rental_start'] = s_dt.isoformat()
        d['rental_end'] = e_dt.isoformat()
        d['rental_start_display'] = s_dt.strftime('%d/%m/%Y %H:%M')
        d['rental_end_display'] = e_dt.strftime('%d/%m/%Y %H:%M')
        days = max(1, int(((e_dt - s_dt).total_seconds() + 86399) // 86400))
        d['duration_label'] = f'{days} ngày'

    # Parse manual unit price ("đơn giá 5.000.000đ" / "giá 5 triệu")
    manual_price = None
    m_price = re.search(r'(?:don\s+gia|gia)\s*:?\s*(\d+(?:[.,]\d+)?\s*(?:ty|trieu|tr|nghin|ngan|k|dong|vnd|d)|\d{1,3}(?:\.\d{3})+|\d+)', p)
    if m_price and 'bang gia' not in p[max(0, m_price.start() - 5):m_price.start() + 8]:
        manual_price = parse_money_vnd(m_price.group(1))
        if manual_price is not None and d.get('lines') and not re.search(r'\b\d+\s+(?!trieu|tr|ty|k|nghin|ngan|ngay|gio|h\b)', p):
            _cancel_rental_confirmations(context, d)
            d['version'] = int(d.get('version') or 1) + 1
            d['lines'][-1]['price_unit'] = manual_price

    # Parse pricelist ("bảng giá mặc định", "bảng giá Default (VND)")
    m_pl = re.search(r'\b(?:bảng|bang)\s+(?:giá|gia)\s*:?\s*([^,\n]+)', raw, re.I)
    if not m_pl and ('default' in p or 'mac dinh' in p):
        pl_q = 'Default'
    else:
        pl_q = m_pl.group(1).strip(' .') if m_pl else None
    if pl_q:
        res_pl = await gw_request(context, 'POST', 'business/crm/rental/options', {
            'kind': 'pricelists', 'query': '' if plain(pl_q) in ('mac dinh', 'default') else pl_q,
            'limit': 10, 'company_id': d.get('company_id'),
        })
        if res_pl.get('status') != 'ok':
            return [str(res_pl.get('message') or 'Chưa tải được danh sách bảng giá cho thuê.')], d
        items_pl = res_pl.get('items') or []
        if plain(pl_q) in ('mac dinh', 'default'):
            default_hits = [x for x in items_pl if 'default' in plain(x.get('name') or '') or 'mac dinh' in plain(x.get('name') or '')]
            chosen_pl = default_hits[0] if len(default_hits) == 1 else (items_pl[0] if len(items_pl) == 1 else None)
        else:
            chosen_pl = items_pl[0] if len(items_pl) == 1 else None
        if chosen_pl:
            _cancel_rental_confirmations(context, d)
            d['version'] = int(d.get('version') or 1) + 1
            d['pricelist_id'] = chosen_pl['id']
            d['pricelist_label'] = chosen_pl.get('display_name') or chosen_pl.get('name')
        elif items_pl:
            d['pending_pick'] = {'kind': 'pricelists', 'items': items_pl}
            opts = '\n'.join(f"{i}. {x.get('display_name') or x.get('name')}" for i, x in enumerate(items_pl, 1))
            return [f"Chọn bảng giá cho báo giá cho thuê:\n{opts}"], d
        else:
            return [f"Không tìm thấy bảng giá “{pl_q}” trên Odoo."], d

    # Parse product + qty lines ("3 bao cuốn tay phụ kiện ...", or multiline)
    for ln in (x.strip() for x in re.split(r'\r?\n', raw) if x.strip()):
        ln_p = plain(ln)
        if re.search(r'\b(?:bang\s+gia|tu\s+\d|doi\s+(?:thanh|sang)\s+\d+\s+ngay|default|mac\s+dinh)\b', ln_p) and not re.match(r'^\d+\s+\D{3,}', ln_p):
            continue
        m_prod = re.match(r'^(\d+)\s+(.+?)(?:\s*,\s*(?:đơn\s+giá|don\s+gia|giá|gia|bảng\s+giá|bang\s+gia|từ|tu\s+).*|$)', ln, re.I)
        if m_prod and not re.search(r'\b(?:ngay|gio|h|trieu|tr|ty|dong|vnd|sao)\b', plain(m_prod.group(2).split()[0])):
            qty = int(m_prod.group(1))
            pq = m_prod.group(2).strip(' ,.')
            if qty > 0 and len(pq) >= 2:
                res_p = await gw_request(context, 'POST', 'business/crm/rental/options', {
                    'kind': 'products', 'query': pq, 'limit': 10, 'company_id': d.get('company_id'),
                })
                if res_p.get('status') != 'ok':
                    return [str(res_p.get('message') or 'Chưa tải được danh sách sản phẩm cho thuê.')], d
                items_p = res_p.get('items') or []
                if len(items_p) == 1:
                    chosen_p = items_p[0]
                    _cancel_rental_confirmations(context, d)
                    d['version'] = int(d.get('version') or 1) + 1
                    d.setdefault('lines', []).append({
                        'product_id': chosen_p['id'],
                        'product_name': chosen_p.get('display_name') or chosen_p.get('name'),
                        'quantity': qty,
                        'price_unit': manual_price,
                    })
                elif items_p:
                    d['pending_pick'] = {'kind': 'products', 'items': items_p, 'quantity': qty, 'price_unit': manual_price}
                    opts = '\n'.join(f"{i}. {x.get('display_name') or x.get('name')}" for i, x in enumerate(items_p, 1))
                    return [f"Tìm thấy nhiều sản phẩm cho thuê khớp “{pq}”. Bạn chọn số nào?\n{opts}"], d
                else:
                    return [f"Không tìm thấy sản phẩm có bật Cho thuê khớp “{pq}” trên Odoo."], d

    # Ask cleanly for whichever required fields are still missing!
    missing = []
    if not d.get('partner_id'):
        missing.append('Khách hàng (cơ hội nguồn chưa có khách hàng liên kết — vui lòng cập nhật khách hàng trên cơ hội trước)')
    if not d.get('lines'):
        missing.append('Sản phẩm cho thuê và số lượng (ví dụ: `3 bao cuốn tay phụ kiện...`)')
    if not (d.get('rental_start') and d.get('rental_end')):
        missing.append('Giai đoạn cho thuê (ví dụ: `từ 15h 25/12 đến 15h 26/12`)')
    if not d.get('pricelist_id'):
        missing.append('Bảng giá (ví dụ: `bảng giá Default`)')
    if missing:
        return [
            format_rental_preview(d) + '\n\nCần bổ sung:\n' + '\n'.join(f'- {m}' for m in missing)
            + '\n(Nhắn “hủy” để bỏ nháp và quay lại CRM.)'
        ], d

    # Ready -> ask Gateway business/prepare (runs read-only Odoo onchange!)
    payload = {
        'company_id': d.get('company_id'),
        'values': {
            'opportunity_id': d['opportunity_id'],
            'partner_id': d['partner_id'],
            'pricelist_id': d['pricelist_id'],
            'rental_start_date': d['rental_start'],
            'rental_return_date': d['rental_end'],
        },
        'lines': [
            {
                'product_id': ln['product_id'],
                'quantity': ln['quantity'],
                **({'price_unit': ln['price_unit']} if ln.get('price_unit') is not None else {}),
            }
            for ln in d['lines']
        ],
    }
    prep = await gw_request(context, 'POST', 'business/prepare', {
        'action': 'business.sales.rental_create',
        'payload': payload,
    })
    if prep.get('status') != 'ready' or not prep.get('prepared_id'):
        return [str(prep.get('message') or 'Chưa chuẩn bị được báo giá cho thuê từ Odoo.')], d
    preview_text = format_rental_preview(d, prep.get('preview'))
    _cancel_rental_confirmations(context, d)
    _, conf = confirmation_service.create_confirmation(
        user_id=context.user_id,
        chat_id=getattr(context, 'chat_id', 0),
        telegram_binding_id=getattr(context, 'telegram_binding_id', None) or 'default',
        action='business.sales.rental_create',
        arguments={'prepared_id': prep['prepared_id']},
        preview_text=preview_text,
        owner_key=getattr(context, 'owner_key', None),
        draft_id=d['draft_id'],
        draft_version=d['version'],
        telegram_user_id=getattr(context, 'telegram_user_id', None),
    )
    conf = ConfirmationPreview(str(conf), conf.confirmation_id, button_labels=('Tạo báo giá cho thuê', 'Hủy'))
    return [conf], d
