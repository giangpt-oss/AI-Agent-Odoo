"""Deterministic Vietnamese parser for natural CRM conversations (zero hardcoded IDs or sample names)."""
from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, timedelta
from typing import Any


def plain(text: str) -> str:
    s = unicodedata.normalize('NFD', str(text or '').casefold().replace('đ', 'd').replace('₫', 'd'))
    return re.sub(r'\s+', ' ', ''.join(c for c in s if unicodedata.category(c) != 'Mn')).strip()


def normalized_with_map(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    offsets: list[int] = []
    for idx, ch in enumerate(text):
        folded = unicodedata.normalize('NFD', ch.casefold().replace('đ', 'd').replace('₫', 'd'))
        for piece in folded:
            if unicodedata.category(piece) != 'Mn':
                chars.append(piece)
                offsets.append(idx)
    return ''.join(chars), offsets


def original_slice(text: str, offsets: list[int], start: int, end: int) -> str:
    return text[offsets[start]:offsets[end - 1] + 1].strip(' \t\r\n,;.!?') if end > start else ''


def parse_money_vnd(raw: str) -> float | None:
    """Parse Vietnamese expected revenue ('120 triệu', '1,5 tỷ', '0 đ', '0 đồng', '500.000đ').

    Returns 0.0 when explicitly zero. Rejects negative numbers and malformed strings.
    """
    if not isinstance(raw, str):
        return None
    s = plain(raw).replace('vn d', 'vnd').strip()
    if not s or s.startswith('-') or re.match(r'^-\s*\d', s):
        return None
    m_mul = re.fullmatch(r'(\d+(?:[.,]\d+)?)\s*(ty|trieu|tr|nghin|ngan|k)(?:\s*(?:dong|vnd|d))?', s)
    if m_mul:
        num = float(m_mul.group(1).replace(',', '.'))
        factor = {'ty': 1_000_000_000, 'trieu': 1_000_000, 'tr': 1_000_000,
                  'nghin': 1_000, 'ngan': 1_000, 'k': 1_000}[m_mul.group(2)]
        val = num * factor
        return val if math.isfinite(val) and val >= 0 else None
    m_abs = re.fullmatch(r'(\d{1,3}(?:\.\d{3})+|\d+)(?:\s*(?:dong|vnd|d))?', s)
    if m_abs:
        val = float(m_abs.group(1).replace('.', ''))
        return val if math.isfinite(val) and val >= 0 else None
    return None


def parse_phone_vn(raw: str) -> str | None:
    """Recognize Vietnamese/international phone numbers without confusing them with VND revenue."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    m_lbl = re.fullmatch(r'(?:sđt|sdt|số\s+điện\s+thoại|so\s+dien\s+thoai|điện\s+thoại|dien\s+thoai|phone|tel)\s*:?\s*(\+?[\d][\d\s.\-()]{6,18})', s, re.I)
    if m_lbl:
        digits = re.sub(r'\D', '', m_lbl.group(1))
        if 8 <= len(digits) <= 13:
            return m_lbl.group(1).strip()
    # Unlabeled phone MUST start with '0' or '+84' / '+' (never bare revenue like 31321321!)
    if re.fullmatch(r'(?:\+\d{1,3}|0)[\d\s.\-]{7,15}', s):
        digits = re.sub(r'\D', '', s)
        if 9 <= len(digits) <= 12:
            return s
    return None


def parse_priority(text: str) -> str | None:
    """Return '0'..'3' only when the user explicitly names star priority."""
    p = plain(text)
    if re.search(r'\b(?:bo\s+sao|khong\s+gan\s+sao|khong\s+uu\s+tien|0\s*sao|muc\s+0)\b', p):
        return '0'
    m = re.search(r'(?:uu\s+tien\s+)?([0-3])\s*sao\b', p)
    if m:
        return m.group(1)
    stars = text.count('★')
    if 1 <= stars <= 3 and '☆' in text:
        return str(stars)
    return None


def parse_classification_and_deal_type(text: str) -> dict[str, str]:
    """Extract independent optional 'Phân loại' and 'Loại' without guessing from revenue or customer."""
    p = plain(text)
    out: dict[str, str] = {}
    # Strictly distinguish "chưa rõ ngân sách" (unknown) from "chưa có ngân sách" (explicit choice)!
    if re.search(r'\bchua\s+co\s+ngan\s+sach\b', p):
        out['classification'] = 'Chưa có ngân sách'
    elif re.search(r'\bda\s+co\s+ngan\s+sach\b', p) and not re.search(r'\b(?:chua|khong)\s+da\s+co\s+ngan\s+sach\b', p):
        out['classification'] = 'Đã có ngân sách'
    if re.search(r'\bdu\s+an\b', p) and not re.search(r'\bkhong\s+phai\s+du\s+an\b', p):
        out['deal_type'] = 'Dự án'
    elif re.search(r'\bban\s+le\b', p) and not re.search(r'\bkhong\s+phai\s+ban\s+le\b', p):
        out['deal_type'] = 'Bán lẻ'
    return out


_WEEKDAYS = {
    'thu hai': 0, 'thu 2': 0, 't2': 0,
    'thu ba': 1, 'thu 3': 1, 't3': 1,
    'thu tu': 2, 'thu 4': 2, 't4': 2,
    'thu nam': 3, 'thu 5': 3, 't5': 3,
    'thu sau': 4, 'thu 6': 4, 't6': 4,
    'thu bay': 5, 'thu 7': 5, 't7': 5,
    'chu nhat': 6, 'cn': 6,
}


def parse_date_vn(text: str, *, today: date | None = None) -> str | None:
    """Parse DD/MM/YYYY, YYYY-MM-DD, 'hôm nay', 'ngày mai', 'thứ sáu', 'tuần sau'."""
    base = today or date.today()
    p = plain(text)
    m_iso = re.search(r'\b(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b', p)
    if m_iso:
        try:
            return date(int(m_iso[1]), int(m_iso[2]), int(m_iso[3])).isoformat()
        except ValueError:
            return None
    m_dmy = re.search(r'\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})\b', p)
    if m_dmy:
        yr = int(m_dmy[3])
        if yr < 100:
            yr += 2000
        try:
            return date(yr, int(m_dmy[2]), int(m_dmy[1])).isoformat()
        except ValueError:
            return None
    if re.search(r'\bhom\s+nay\b', p):
        return base.isoformat()
    if re.search(r'\bngay\s+mai\b', p):
        return (base + timedelta(days=1)).isoformat()
    if re.search(r'\bngay\s+kia\b|\bngay\s+mot\b', p):
        return (base + timedelta(days=2)).isoformat()
    if re.search(r'\btuan\s+sau\b|\btuan\s+toi\b', p):
        return (base + timedelta(days=7)).isoformat()
    for label, target_wd in _WEEKDAYS.items():
        if re.search(rf'\b{re.escape(label)}\b', p):
            delta = (target_wd - base.weekday()) % 7
            if delta == 0:
                delta = 7
            return (base + timedelta(days=delta)).isoformat()
    return None


def _is_negated_or_hypothetical(p: str) -> bool:
    return bool(re.search(
        r'\b(?:chua\s+dat|chua\s+chot|khong\s+dat|dung\s+danh\s+dau|dung\s+tao|khong\s+tao|'
        r'dung\s+xoa|neu\s+|gia\s+su\s+|chac\s+la|hinh\s+nhu|co\s+ve)\b',
        p,
    ))


def _is_quoted_text(text: str) -> bool:
    s = text.strip()
    return len(s) >= 2 and s[0] in ('"', "'", '“') and s[-1] in ('"', "'", '”')


def parse_crm_intent(text: str, *, today: date | None = None, has_active_crm: bool = False) -> dict[str, Any] | None:
    """Interpret natural Vietnamese CRM intents conservatively (never matches /crm slash commands)."""
    raw = str(text or '').strip()
    if not raw or raw.startswith('/'):
        return None
    if _is_quoted_text(raw):
        return None
    p = plain(raw)
    raw_cf = raw.casefold()

    # Return to the linked CRM opportunity (from [Quay lại cơ hội] button or typed phrase)
    if re.fullmatch(r'(?:quay\s+lai|mo\s+lai)\s+co\s+hoi(?:\s+crm)?(?:\s+(?:nhe|nha|a|di))?', p):
        return {'intent': 'return_to_opportunity'}

    # Clear cancellation / keep unchanged inside an active CRM session
    if has_active_crm and re.fullmatch(
        r'(?:huy(?:\s+(?:bo|nhap|tao\s+(?:crm|co\s+hoi|lead)|crm|co\s+hoi|lead))?|dung\s+lai|thoi\s+khong\s+tao\s+nua|bo\s+nhap)(?:\s+(?:nhe|nha|a|di))?',
        p,
    ):
        return {'intent': 'cancel'}

    # Draft stash / reopen commands
    if re.search(r'\b(?:xem\s+nhap\s+da\s+luu|danh\s+sach\s+nhap|nhap\s+dang\s+cat|cac\s+nhap\s+crm)\b', p):
        return {'intent': 'list_saved_drafts'}
    m_reopen_draft = re.match(r'^(?:mo\s+lai|tiep\s+tuc)\s+(?:ban\s+)?nhap\s+(.+?)(?:\s+(?:nhe|nha|a|di))?$', p)
    if m_reopen_draft:
        norm, offs = normalized_with_map(raw)
        mm = re.match(r'^(?:mo\s+lai|tiep\s+tuc)\s+(?:ban\s+)?nhap\s+(.+?)(?:\s+(?:nhe|nha|a|di))?$', norm)
        return {'intent': 'reopen_saved_draft', 'query': original_slice(raw, offs, *mm.span(1)).strip() if mm else ''}

    # Pure negation like "Chưa đạt doanh thu dự kiến" MUST NOT mark won/lost!
    if re.search(r'\bchua\s+dat\b', p) or re.search(r'\bkhong\s+phai\s+(?:dat|mat)\b', p) or re.search(r'\bchua\s+chot\b', p):
        return None

    # List selection / pagination / filter adjustments
    if has_active_crm:
        if re.fullmatch(r'(?:bo\s+loc|xoa\s+loc|tat\s+ca\s+loc|hien\s+tat\s+ca)', p):
            return {'intent': 'clear_filters'}
        if re.fullmatch(r'(?:xem\s+tiep|trang\s+sau|tiep\s+theo|xem\s+them)', p):
            return {'intent': 'next_page'}
        if re.fullmatch(r'(?:trang\s+truoc|quay\s+lai(?:\s+trang\s+truoc)?)', p):
            return {'intent': 'prev_page'}
        if re.fullmatch(r'cua\s+toi(?:\s+thoi)?', p):
            return {'intent': 'refine_filter', 'scope': 'mine'}
        m_only = re.fullmatch(r'chi\s+lay\s+(?:ben\s+|o\s+)?(.+)', p)
        if m_only:
            norm, offs = normalized_with_map(raw)
            mm = re.fullmatch(r'chi\s+lay\s+(?:ben\s+|o\s+)?(.+)', norm)
            return {'intent': 'refine_filter', 'partner_query': original_slice(raw, offs, *mm.span(1))}
        m_pick = re.fullmatch(r'(?:xem|chon|mo)?\s*(?:cai\s+|so\s+|muc\s+|ho\s+so\s+)?(thu\s+)?(nhat|mot|hai|ba|bon|nam|\d+)(?:\s+di|\s+nhe|\s+a)?', p)
        if m_pick:
            word_map = {'nhat': 1, 'mot': 1, 'hai': 2, 'ba': 3, 'bon': 4, 'nam': 5}
            idx_val = word_map.get(m_pick.group(2)) or int(m_pick.group(2))
            return {'intent': 'select_index', 'index': idx_val}
        if re.fullmatch(r'(?:khach(?:\s+hang)?\s+la\s+ai|ai\s+la\s+khach|ten\s+khach\s+la\s+gi)\??', p):
            return {'intent': 'ask_field', 'field': 'partner'}
        if re.fullmatch(r'(?:co\s+hoi\s+nay\s+dang\s+o\s+buoc\s+nao|dang\s+o\s+giai\s+doan\s+nao|giai\s+doan\s+hien\s+tai)\??', p):
            return {'intent': 'ask_field', 'field': 'stage'}

    # Questions asking about a specific customer/stage are READ-ONLY (Issue 01)
    if re.search(r'\bla\s+khach\s+cua\s+ai\b|\bdang\s+o\s+buoc\s+nao\b|\bhom\s+nay\s+toi\s+can\s+cham\s+soc\s+ai\b', p):
        if 'cham soc' in p:
            return {'intent': 'activities_today'}
        return {'intent': 'ask_field', 'field': 'partner' if 'khach' in p else 'stage'}

    # ISSUE 01 FIX: Check read-only SEARCH intents BEFORE ANY write trigger!
    # Check accented verbs ('đổi' != 'đội'!) so "Tìm cơ hội ... của đội tôi" stays read-only search!
    if re.search(r'\b(?:cho\s+toi\s+xem|cho\s+minh\s+xem|xem|tim|liet\s+ke|danh\s+sach|tra\s+cuu)\b', p) and re.search(
        r'\b(?:co\s+hoi|lead|crm|ho\s+so)\b', p,
    ) and not re.search(r'\b(?:tạo|thêm|lập|sửa|đổi|đánh\s+dấu|chốt\s+đạt|xóa)\b', raw_cf):
        return parse_crm_search_payload(raw)

    # Activities & notes (P1.1 / P1.2)
    if re.search(r'\b(?:viec\s+gi\s+qua\s+han|hoat\s+dong\s+qua\s+han|lich\s+nhac\s+qua\s+han)\b', p):
        return {'intent': 'activities_overdue'}
    if re.search(r'\b(?:viec\s+hom\s+nay|lich\s+hom\s+nay|hoat\s+dong\s+hom\s+nay|can\s+cham\s+soc\s+ai)\b', p):
        return {'intent': 'activities_today'}
    if re.match(r'^(?:ghi\s+chu\s+noi\s+bo|them\s+ghi\s+chu|ghi\s+chu)\b', p):
        norm, offs = normalized_with_map(raw)
        m_note = re.match(r'^(?:ghi\s+chu\s+noi\s+bo|them\s+ghi\s+chu|ghi\s+chu)\s*(?:vao\s+day\s+giup\s+(?:anh|toi|minh)\s+)?(?:la\b|:|\s+)\s*(.+)', norm)
        if m_note:
            return {'intent': 'add_note', 'body': original_slice(raw, offs, *m_note.span(1))}
    if re.match(r'^(?:gui\s+khach|gui\s+gia\s+cho\s+khach|nhan\s+cho\s+khach|gui\s+mail\s+cho\s+khach)\b', p):
        return {'intent': 'send_customer_message', 'body': raw}
    if re.search(r'\b(?:doc\s+lich\s+su|xem\s+lich\s+su|xem\s+chatter|lich\s+su\s+trao\s+doi)\b', p):
        return {'intent': 'timeline'}
    if re.search(r'\b(?:len\s+lich|nhac(?:\s+(?:anh|toi|minh|em))?)\s+(?:goi|hop|lien\s+he)\b', p):
        return {
            'intent': 'activity_create',
            'summary': raw,
            'date_deadline': parse_date_vn(raw, today=today),
            'activity_kind': 'call' if 'goi' in p else 'meeting' if 'hop' in p else 'todo',
        }
    if re.search(r'\b(?:doi|chuyen)\s+(?:cuoc\s+goi|lich\s+goi|hoat\s+dong|viec)\s+(?:sang|den)\b', p):
        kind_filter = 'call' if ('cuoc goi' in p or 'lich goi' in p) else None
        return {'intent': 'activity_reschedule', 'date_deadline': parse_date_vn(raw, today=today), 'activity_kind': kind_filter}
    if re.match(r'^(?:(?:anh|toi|minh|em)\s+)?(?:goi\s+xong(?:\s+roi)?|xong\s+roi|da\s+goi\s+xong|hoan\s+tat\s+cuoc\s+goi|da\s+hoan\s+tat)\b', p):
        kind_filter = 'call' if ('goi' in p) else None
        return {'intent': 'activity_done', 'feedback': raw, 'next_date': parse_date_vn(raw, today=today), 'activity_kind': kind_filter}

    # Plain read-only questions ending with '?' must NOT trigger writes!
    if raw.endswith('?') and not re.search(r'\b(?:tao|them|lap)\b', p):
        return None

    # Explicit Won / Lost / Reopen / Archive / Restore (never triggered on negated/hypothetical/search prose!)
    if not _is_negated_or_hypothetical(p):
        if re.search(r'\b(?:danh\s+dau(?:\s+co\s+hoi(?:\s+[^,]+?)?)?(?:\s+la)?\s+dat|da\s+chot(?:\s+duoc)?(?:\s+hop\s+dong)?|chot\s+dat)\b', p) and 'đạt' in raw_cf or re.search(r'\b(?:danh\s+dau.*?\bdat\b|da\s+chot(?:\s+duoc)?\s+hop\s+dong|chot\s+dat)\b', p):
            norm, offs = normalized_with_map(raw)
            m_t = re.search(r'\bdanh\s+dau\s+(?:dat\s+cho\s+)?co\s+hoi\s+(.+?)(?:\s+la\s+dat|$)', norm)
            target_q = original_slice(raw, offs, *m_t.span(1)).strip() if m_t else None
            if target_q and plain(target_q) in {'nay', 'hien tai', 'do'}:
                target_q = None
            return {'intent': 'mark_won', 'raw': raw, 'target_query': target_q}
        m_lost = re.search(r'\bdanh\s+dau(?:\s+co\s+hoi(?:\s+[^,]+?)?)?(?:\s+la)?\s+mat(?:\s+vi\s+(.+))?', p)
        if m_lost and ('mất' in raw_cf or re.search(r'\bdanh\s+dau\b', p)):
            norm, offs = normalized_with_map(raw)
            reason_q = None
            mm_r = re.search(r'\bmat\s+vi\s+(.+)', norm) or re.search(r'\bvi\s+(.+)', norm)
            if mm_r:
                reason_q = original_slice(raw, offs, *mm_r.span(1))
            mm_t = re.search(r'\bdanh\s+dau\s+(?:mat\s+cho\s+)?co\s+hoi\s+(.+?)(?:\s+la\s+mat|\s+vi\b|$)', norm)
            target_q = original_slice(raw, offs, *mm_t.span(1)).strip() if mm_t else None
            if target_q and plain(target_q) in {'nay', 'hien tai', 'do'}:
                target_q = None
            return {'intent': 'mark_lost', 'reason_query': reason_q, 'target_query': target_q}
        if re.search(r'\b(?:mo\s+lai(?:\s+co\s+hoi)?(?:\s+da\s+mat)?|khoi\s+phuc(?:\s+co\s+hoi(?:\s+nay|\s+da\s+mat)?)?)\b', p):
            norm, offs = normalized_with_map(raw)
            mm_t = re.search(r'\b(?:mo\s+lai|khoi\s+phuc)\s+co\s+hoi\s+(.+?)(?:\s+da\s+mat|$)', norm)
            target_q = original_slice(raw, offs, *mm_t.span(1)).strip() if mm_t else None
            if target_q and plain(target_q) in {'nay', 'hien tai', 'da mat'}:
                target_q = None
            return {'intent': 'reopen', 'target_query': target_q}
        if re.search(r'\bbo\s+luu\s+tru\b', p):
            norm, offs = normalized_with_map(raw)
            mm_t = re.search(r'\bbo\s+luu\s+tru\s+co\s+hoi\s+(.+)$', norm)
            target_q = original_slice(raw, offs, *mm_t.span(1)).strip() if mm_t else None
            if target_q and plain(target_q) in {'nay', 'hien tai'}:
                target_q = None
            return {'intent': 'restore', 'target_query': target_q}
        if re.search(r'\b(?:cat\s+ho\s+so(?:\s+nay)?(?:\s+di)?|luu\s+tru(?:\s+co\s+hoi|\s+ho\s+so)?)\b', p):
            norm, offs = normalized_with_map(raw)
            mm_t = re.search(r'\bluu\s+tru\s+co\s+hoi\s+(.+)$', norm)
            target_q = original_slice(raw, offs, *mm_t.span(1)).strip() if mm_t else None
            if target_q and plain(target_q) in {'nay', 'hien tai'}:
                target_q = None
            return {'intent': 'archive', 'target_query': target_q}

    # Multiline or single-line CREATE opportunity / lead / CRM
    if not _is_negated_or_hypothetical(p) and (
        re.search(r'\b(?:tao|them|lap)(?:\s+moi)?(?:\s+(?:cho\s+(?:toi|minh|em)|giup\s+(?:toi|minh|em)))?(?:\s+(?:mot|1))?(?:\s+moi)?\s+(?:co\s+hoi|lead|crm)(?:\s+khac)?\b', p)
        or (has_active_crm and '\n' in raw and re.search(r'\b(?:khach\s+hang|doanh\s+thu|ngay\s+chot)\s*:', p))
    ):
        return parse_crm_create_payload(raw, today=today)

    # Multi-field UPDATE on active opportunity or draft (Issue 11: priority, deadline, name, budget, field-first order!)
    if not _is_negated_or_hypothetical(p) and re.search(
        r'\b(?:doi\s+khach|doi\s+ten|doi\s+cong\s+ty|doi\s+uu\s+tien|cap\s+nhat\s+ngay\s+dong|doi\s+ngay\s+dong|doi\s+ngay\s+chot|'
        r'nang\s+(?:doanh\s+thu\s+)?len|giam\s+(?:doanh\s+thu\s+)?xuong|doi\s+(?:doanh\s+thu|gia\s+tri)|sua\s+(?:doanh\s+thu|gia\s+tri)|'
        r'cap\s+nhat\s+(?:doanh\s+thu|gia\s+tri)|'
        r'(?:doanh\s+thu|gia\s+tri)(?:\s+du\s+kien)?\s+(?:(?:doi|sua|chinh|cap\s+nhat|chuyen|nang|tang|giam|dat)\s+(?:thanh|sang|len|xuong)|thanh|sang|len|xuong)\b|'
        r'(?:doanh\s+thu|gia\s+tri)(?:\s+du\s+kien)?\s*(?::|\bla\b)?\s*\d+|'
        r'(?:ten(?:\s+co\s+hoi)?|khach(?:\s+hang)?|cong\s+ty|uu\s+tien|ngay\s+dong|ngay\s+chot|han\s+chot)(?:\s+du\s+kien)?\s+(?:doi|sua|chinh|cap\s+nhat|chuyen)\s+(?:thanh|sang)\b|'
        r'chuyen\s+sang|duyet\s+ngan\s+sach|da\s+co\s+ngan\s+sach|chua\s+co\s+ngan\s+sach)\b',
        p,
    ):
        return parse_crm_update_payload(raw, today=today)

    return None


def parse_crm_search_payload(text: str) -> dict[str, Any]:
    """Parse CRM search filters preserving Vietnamese tones so 'tháng' != 'thắng' and 'Mắt' != 'Mất' (Issue 10)."""
    p = plain(text)
    raw_cf = str(text or '').casefold()
    scope = 'team' if re.search(r'\b(?:cua\s+doi(?:\s+toi)?|doi\s+toi|nhom\s+toi)\b', p) else 'mine'
    record_type = 'lead' if re.search(r'\blead\b', p) and 'co hoi' not in p else 'opportunity'
    # Strict accented Vietnamese matching for outcome!
    is_lost = bool(re.search(r'\b(?:đã\s+mất|mất)\b', raw_cf)) and not re.search(r'\bmắt\b', raw_cf)
    is_won = bool(re.search(r'\b(?:đã\s+đạt|đã\s+chốt|thắng|đạt)\b', raw_cf))
    outcome = 'lost' if is_lost else 'won' if is_won else 'all'
    active_mode = 'archived' if re.search(r'\blưu\s+trữ\b', raw_cf) and outcome != 'lost' else ('all' if outcome == 'lost' else 'active')
    time_filter = 'this_month' if re.search(r'\btháng\s+này\b', raw_cf) else ('today' if re.search(r'\bhôm\s+nay\b', raw_cf) else None)

    q = ''
    norm, offs = normalized_with_map(text)
    m_q = re.search(r'\b(?:co\s+hoi|lead)\s+(.+?)(?:\s+(?:cua\s+doi|cua\s+toi|dang\s+theo|da\s+mat|da\s+dat|da\s+chot|luu\s+tru|thang\s+nay|hom\s+nay)|$)', norm)
    if m_q:
        cand = original_slice(text, offs, *m_q.span(1)).strip()
        if plain(cand) not in {'dang theo duoi', 'dang mo', 'cua toi', 'cua doi toi', 'ban hang', 'crm', 'da mat', 'da dat', 'da chot', 'luu tru', 'thang nay', 'hom nay'}:
            q = cand
    return {
        'intent': 'search',
        'query': q,
        'record_type': record_type,
        'scope': scope,
        'outcome': outcome,
        'active_mode': active_mode,
        **({'time_filter': time_filter} if time_filter else {}),
    }


def parse_crm_create_payload(text: str, *, today: date | None = None) -> dict[str, Any]:
    p = plain(text)
    record_type = 'lead' if re.search(r'\b(?:tao|them|lap)\s+(?:mot\s+|1\s+|moi\s+)?lead\b', p) else 'opportunity'
    result: dict[str, Any] = {'intent': 'create', 'record_type': record_type}
    if re.search(r'\b(?:co\s+hoi|lead|crm)\s+khac\b', p):
        result['is_new_separate'] = True
    # Classification & deal type (optional, independent)
    extra_opts = parse_classification_and_deal_type(text)
    if extra_opts:
        result['options'] = extra_opts
    prio = parse_priority(text)
    if prio is not None:
        result['priority'] = prio

    if '\n' in text:
        for line in (ln.strip() for ln in re.split(r'\r?\n', text) if ln.strip()):
            nl, ol = normalized_with_map(line)
            if m := re.fullmatch(r'(?:tao|them|lap)\s+(?:mot\s+|1\s+|moi\s+)?(?:co\s+hoi|lead)\s+(.+)', nl):
                result['name'] = original_slice(line, ol, *m.span(1)).strip()
            elif m := re.fullmatch(r'(?:ten\s+)?(?:co\s+hoi|lead)\s*:\s*(.+)', nl):
                result['name'] = original_slice(line, ol, *m.span(1)).strip()
            elif m := re.fullmatch(r'(?:ten\s+)?(?:khach\s+hang|khach|cong\s+ty)\s*:\s*(.+)', nl):
                result['partner_query'] = original_slice(line, ol, *m.span(1)).strip()
            elif m := re.fullmatch(r'(?:doanh\s+thu(?:\s+du\s+kien)?|gia\s+tri)\s*:\s*(.+)', nl):
                rev = parse_money_vnd(original_slice(line, ol, *m.span(1)))
                if rev is not None:
                    result['expected_revenue'] = rev
            elif m := re.fullmatch(r'(?:ngay\s+chot(?:\s+du\s+kien)?|han(?:\s+chot)?)\s*:\s*(.+)', nl):
                dt = parse_date_vn(original_slice(line, ol, *m.span(1)), today=today)
                if dt:
                    result['date_deadline'] = dt
        return result

    # Single-line creation: extract revenue, deadline, contact/partner, and optional name safely.
    norm, offs = normalized_with_map(text)
    m_date = re.search(r'(?:chot|ngay\s+chot|han)\s+(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2})', norm)
    if m_date:
        dt = parse_date_vn(original_slice(text, offs, *m_date.span(1)), today=today)
        if dt:
            result['date_deadline'] = dt

    # Extract explicit revenue (never match phone numbers, model codes, or dates)
    m_rev = re.search(r'(?<![a-z0-9/.-])(\d+(?:[.,]\d+)?\s*(?:ty|trieu|tr|nghin|ngan|k|dong|vnd|d)\b)', norm)
    if m_rev:
        rev = parse_money_vnd(original_slice(text, offs, *m_rev.span(1)))
        if rev is not None:
            result['expected_revenue'] = rev

    # Issue 07 fix: Stop partner_query ONLY before explicit field boundaries (never break "CO., LTD"!).
    m_cust = None
    for cand_m in re.finditer(
        r'\bcho\s+(.+?)(?=\s*,\s*(?:doanh\s+thu|gia\s+tri|\d+(?:[.,]\d+)?\s*(?:ty|trieu|tr|nghin|ngan|k|dong|vnd|d)\b|uu\s+tien|chot|ngay\s+chot|ngay\s+dong|phan\s+loai|loai|du\s+an|ban\s+le|da\s+co|chua\s+co)|$)',
        norm,
    ):
        prep_orig = original_slice(text, offs, cand_m.start(), cand_m.start() + 3).casefold()
        if prep_orig != 'cho':
            continue
        tail_plain = plain(original_slice(text, offs, *cand_m.span(1)))
        if re.fullmatch(r'(?:toi|minh|em)(?:\s+(?:mot|1|moi))?(?:\s+(?:co\s+hoi|lead|crm))?(?:\s+moi)?', tail_plain):
            continue
        m_cust = cand_m
        break
    if m_cust:
        cust_raw = original_slice(text, offs, *m_cust.span(1)).strip(' ,.')
        # Normalize "Ban Bắc Giang, liên hệ anh Trường" -> "Ban Bắc Giang, Trường"
        cust_clean = re.sub(r',\s*(?:liên\s+hệ|lien\s+he)\s+(?:(?:anh|chị|chi|ông|ong|bà|ba|em)\s+)?', ', ', cust_raw, flags=re.I).strip()
        # Strip trailing/inline phone numbers so they never pollute contact name lookup
        protected = re.sub(r'\b(co\.?)\s*,\s*(ltd\b)', r'\1__COMMA__\2', cust_clean, flags=re.I)
        kept_parts: list[str] = []
        for seg in (x.replace('__COMMA__', ', ').strip() for x in protected.split(',') if x.strip()):
            ph = parse_phone_vn(seg)
            if ph:
                result['phone'] = ph
                continue
            kept_parts.append(seg)
        if kept_parts:
            result['partner_query'] = ', '.join(kept_parts)

    # Extract explicit opportunity/lead name before literal "cho " (never turn "mới" into name!)
    m_name_before = None
    if m_cust:
        head_match = re.match(r'^(?:tao|them|lap)\s+(?:mot\s+|1\s+)?(?:co\s+hoi|lead)\s+(.+?)\s+$', norm[:m_cust.start()])
        if head_match:
            cand_n = original_slice(text, offs, *head_match.span(1)).strip()
            if plain(cand_n) not in {'moi', 'khac', 'crm', 'cho toi', 'cho minh', 'giup toi'}:
                m_name_before = head_match
    if m_name_before:
        result['name'] = original_slice(text, offs, *m_name_before.span(1)).strip()
    elif 'partner_query' not in result:
        m_name_only = re.match(r'^(?:tao|them|lap)(?:\s+moi)?(?:\s+(?:cho\s+(?:toi|minh|em)|giup\s+(?:toi|minh|em)))?(?:\s+(?:mot|1))?\s+(?:co\s+hoi|lead|crm)(?:\s+(.+))?$', norm)
        if m_name_only and m_name_only.group(1):
            tail = original_slice(text, offs, *m_name_only.span(1)).strip(' ,.')
            tail = re.sub(r',\s*(?:\d+(?:[.,]\d+)?\s*(?:triệu|tr|tỷ|nghìn|ngàn|k|đồng|đ|vnd)|ưu\s+tiên.*|chốt.*)\s*$', '', tail, flags=re.I).strip()
            if tail and plain(tail) not in {'moi', 'khac', 'crm', 'co hoi', 'co hoi moi', 'lead moi', 'cho toi', 'cho minh', 'giup toi'}:
                result['name'] = tail
    return result


def parse_crm_update_payload(text: str, *, today: date | None = None) -> dict[str, Any]:
    """Parse multi-field CRM updates preserving commas inside 'Công ty, Người liên hệ' (Issues 04, 11)."""
    out: dict[str, Any] = {'intent': 'update'}
    norm, offs = normalized_with_map(text)
    m_name = re.search(
        r'\b(?:doi\s+ten(?:\s+co\s+hoi)?|ten(?:\s+co\s+hoi)?\s+(?:doi|sua|chinh|cap\s+nhat|chuyen))\s+(?:thanh|sang)\s+(.+?)(?=\s*(?:,\s*(?:doanh\s+thu|gia\s+tri|uu\s+tien|ngay|chot|khach|chuyen|phan\s+loai|loai)|va\s+(?:nang|giam|chuyen|doi)|$))',
        norm,
    )
    if m_name:
        out['name'] = original_slice(text, offs, *m_name.span(1)).strip(' ,.')
    # Issue 04 fix: Keep commas in "Ban Bắc Giang, Lan"! Stop ONLY at field boundaries!
    m_cust = re.search(
        r'\b(?:doi\s+(?:khach(?:\s+hang)?|cong\s+ty)|(?:khach(?:\s+hang)?|cong\s+ty)\s+(?:doi|sua|chinh|cap\s+nhat|chuyen))\s+(?:sang|thanh)\s+(.+?)(?=\s*(?:,\s*(?:doanh\s+thu|gia\s+tri|nang\b|giam\b|uu\s+tien|ngay|chot|chuyen|phan\s+loai|loai)|\s+va\s+(?:nang\b|giam\b|chuyen\b|doi\b)|$))',
        norm,
    )
    if m_cust:
        out['partner_query'] = original_slice(text, offs, *m_cust.span(1)).strip(' ,.')
    m_rev = re.search(
        r'\b(?:nang|giam|doi|sua|chinh|cap\s+nhat|tang|dat)(?:\s+(?:doanh\s+thu|gia\s+tri))?\s+(?:len|xuong|thanh|sang)\s+(\d+(?:[.,]\d+)?\s*(?:ty|trieu|tr|nghin|ngan|k|dong|vnd|d)\b|\d{1,3}(?:\.\d{3})+|\d+)',
        norm,
    )
    if not m_rev:
        m_rev = re.search(
            r'\b(?:doanh\s+thu|gia\s+tri)(?:\s+du\s+kien)?\s*(?:(?:doi|sua|chinh|cap\s+nhat|chuyen|nang|tang|giam|dat)\s+)?(?:thanh|sang|len|xuong|la|:)?\s*(\d+(?:[.,]\d+)?\s*(?:ty|trieu|tr|nghin|ngan|k|dong|vnd|d)\b|\d{1,3}(?:\.\d{3})+|\d+)',
            norm,
        )
    if m_rev:
        rev = parse_money_vnd(original_slice(text, offs, *m_rev.span(1)))
        if rev is not None:
            out['expected_revenue'] = rev
    m_date = re.search(
        r'\b(?:(?:cap\s+nhat|doi|sua|chuyen)\s+(?:ngay\s+dong|ngay\s+chot|han)(?:\s+du\s+kien)?|(?:ngay\s+dong|ngay\s+chot|han(?:\s+chot)?)(?:\s+du\s+kien)?\s+(?:cap\s+nhat|doi|sua|chuyen))\s+(?:thanh|sang)\s+(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{4}[/-]\d{1,2}[/-]\d{1,2}|hom\s+nay|ngay\s+mai|tuan\s+sau)',
        norm,
    )
    if m_date:
        dt = parse_date_vn(original_slice(text, offs, *m_date.span(1)), today=today)
        if dt:
            out['date_deadline'] = dt
    m_stage = re.search(r'\bchuyen\s+sang(?:\s+giai\s+doan)?\s+(.+?)(?:\s+(?:nhe|nha|a|di))?$', norm)
    if m_stage:
        out['stage_query'] = original_slice(text, offs, *m_stage.span(1)).strip(' ,.')
    extra_opts = parse_classification_and_deal_type(text)
    if re.search(r'\bduyet\s+ngan\s+sach\b', norm) and 'classification' not in extra_opts:
        extra_opts['classification'] = 'Đã có ngân sách'
    if extra_opts:
        out['options'] = extra_opts
    prio = parse_priority(text)
    if prio is not None:
        out['priority'] = prio
    return out
