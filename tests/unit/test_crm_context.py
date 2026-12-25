"""U1: ALEXANDAVE detail card, quick-create preview, button layout, and rental period validation."""
from __future__ import annotations

from app.business.crm_collector import build_detail_messages, format_quick_create_preview
from app.business.crm_query import format_crm_detail_card, format_crm_search_result
from app.business.rental_collector import format_rental_preview, validate_rental_period
from app.services.confirmation_service import InlineButtonsMessage


def test_detail_card_alexandave_fields_and_zero_preservation():
    rec = {
        "id": 501,
        "name": "ALEXANDAVE",
        "stage": {"id": 1, "name": "Mới"},
        "outcome": "pending",
        "active": True,
        "expected_revenue": 0.0,
        "currency": {"id": 23, "name": "VND"},
        "probability": 0.0,
        "partner": {"id": 61, "name": "Ban Bắc Giang, Trường"},
        "contact_name": "Trường",
        "partner_name": None,  # MUST stay empty — never copied from Liên hệ!
        "email_from": "truong@example.invalid",
        "phone": "+84 911000001",
        "classification": None,
        "deal_type": None,
        "user": {"id": 10, "name": "Sale A"},
        "date_deadline": None,
        "priority": "0",
        "tags": [{"id": 1, "name": "Y tế"}, {"id": 2, "name": "Miền Bắc"}],
        "description_text": "Khách quan tâm gói thiết bị cơ bản.",
        "url": "https://test.odoo.invalid/odoo/crm/501",
    }
    chunks = format_crm_detail_card(rec)
    assert len(chunks) == 1
    card = chunks[0]
    assert "ALEXANDAVE" in card
    assert "Giai đoạn hiện tại: Mới" in card
    assert "0 đ" in card
    assert "0,00%" in card
    assert "Liên hệ: Ban Bắc Giang, Trường" in card
    assert "Tên người: Trường" in card
    assert "Tên công ty: Chưa có thông tin" in card
    assert "+84 911000001" in card
    assert "Phân loại: Chưa chọn" in card
    assert "Loại: Chưa chọn" in card
    assert "Ngày đóng dự kiến: Chưa có ngày dự kiến" in card
    assert "Mức độ ưu tiên: ☆☆☆" in card
    assert "Thẻ: Y tế, Miền Bắc" in card
    assert "Khách quan tâm gói thiết bị cơ bản." in card


def test_long_note_splits_and_places_action_buttons_once_at_end():
    rec = {
        "id": 502,
        "name": "Hồ sơ ghi chú dài",
        "stage": {"id": 1, "name": "Mới"},
        "active": True,
        "outcome": "pending",
        "description_text": "Nội dung dài " * 400,
        "url": "https://test.odoo.invalid/odoo/crm/502",
    }
    msgs, tokens = build_detail_messages(
        rec,
        available_actions={
            "can_create_quote": True,
            "can_create_rental": True,
            "can_mark_won": True,
            "can_mark_lost": True,
        },
    )
    assert len(msgs) >= 2
    assert not any(isinstance(m, InlineButtonsMessage) for m in msgs[:-1])
    assert isinstance(msgs[-1], InlineButtonsMessage)
    all_labels = [b["text"] for row in msgs[-1].inline_keyboard for b in row]
    assert all_labels == ["Báo giá mới", "Cho thuê mới", "Đạt", "Mất", "Mở trên Odoo"]
    assert len(tokens) == 4


def test_quick_create_preview_shows_all_seven_values_never_placeholder():
    preview = format_quick_create_preview({
        "company_label": "Ban Bắc Giang",
        "contact_label": "Ban Bắc Giang, Trường",
        "name": "Máy tập bàn",
        "email_from": "",
        "phone": "",
        "expected_revenue": 120_000_000.0,
        "priority": "3",
        "options": {"classification": "Chưa có ngân sách", "deal_type": "Dự án"},
    })
    assert "Theo dữ liệu Odoo" not in preview
    assert "Ban Bắc Giang" in preview
    assert "Ban Bắc Giang, Trường" in preview
    assert "Máy tập bàn" in preview
    assert "120.000.000 đ" in preview
    assert "★★★" in preview
    assert "Chưa có ngân sách" in preview
    assert "Dự án" in preview


def test_empty_search_shows_filter_message_not_no_stages_yet():
    msg = format_crm_search_result({"status": "ok", "scope_used": "mine", "items": [], "stages": {"status": "empty", "count": 0}})
    assert "No stages yet" not in msg
    assert "Không có cơ hội khớp bộ lọc này" in msg
    assert "bỏ lọc" in msg


def test_rental_period_validation_and_preview():
    ok, _ = validate_rental_period("2026-12-25T15:00:00+07:00", "2026-12-26T15:00:00+07:00")
    assert ok is True
    bad, err = validate_rental_period("2026-12-26T15:00:00+07:00", "2026-12-25T15:00:00+07:00")
    assert bad is False and "sau thời điểm bắt đầu" in err
    txt = format_rental_preview({"opportunity_name": "Opp A", "partner_label": "Khách A", "rental_start": "25/12 15:00", "rental_end": "26/12 15:00", "duration_label": "1 ngày"})
    assert "Giai đoạn cho thuê: 25/12 15:00 → 26/12 15:00 (1 ngày)" in txt
