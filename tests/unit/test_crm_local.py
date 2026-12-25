"""U1: Deterministic Vietnamese CRM intent, entity, money, date, priority & classification parsing."""
from __future__ import annotations

from datetime import date

import pytest

from app.business.crm_local import (
    parse_classification_and_deal_type,
    parse_crm_create_payload,
    parse_crm_intent,
    parse_money_vnd,
    parse_priority,
)


@pytest.mark.parametrize("raw,expected", [
    ("120 triệu", 120_000_000.0),
    ("1,5 tỷ", 1_500_000_000.0),
    ("500.000đ", 500_000.0),
    ("0 đ", 0.0),
    ("0 đồng", 0.0),
    ("-50000", None),
    ("abc", None),
])
def test_parse_money_vnd(raw, expected):
    assert parse_money_vnd(raw) == expected


@pytest.mark.parametrize("text,expected", [
    ("1 sao", "1"),
    ("ưu tiên 2 sao", "2"),
    ("ưu tiên 3 sao", "3"),
    ("0 sao", "0"),
    ("bỏ sao", "0"),
    ("không gắn sao", "0"),
    ("★★☆", "2"),
    ("cơ hội bình thường", None),
])
def test_parse_priority(text, expected):
    assert parse_priority(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("Khách chưa có ngân sách, đây là dự án", {"classification": "Chưa có ngân sách", "deal_type": "Dự án"}),
    ("Đã có ngân sách, bán lẻ", {"classification": "Đã có ngân sách", "deal_type": "Bán lẻ"}),
    ("Bán lẻ, dự kiến 150 triệu", {"deal_type": "Bán lẻ"}),
    ("Đã có ngân sách", {"classification": "Đã có ngân sách"}),
    ("Chưa có ngân sách", {"classification": "Chưa có ngân sách"}),
    ("Dự án", {"deal_type": "Dự án"}),
    ("Chưa rõ ngân sách", {}),
    ("Ghi chú nội bộ thôi", {}),
    ("Không phải dự án", {}),
])
def test_classification_and_deal_type_combinations(text, expected):
    assert parse_classification_and_deal_type(text) == expected


@pytest.mark.parametrize("cmd", ["/crm", "/crm search abc", "/crm create A | 123", "/crm update 1 | 2"])
def test_legacy_slash_commands_ignored_by_local_parser(cmd):
    assert parse_crm_intent(cmd, has_active_crm=True) is None


def test_negation_and_hypothetical_never_trigger_won_or_lost():
    assert parse_crm_intent("Chưa đạt doanh thu dự kiến") is None
    assert parse_crm_intent("Nếu chốt được hợp đồng thì tốt") is None
    assert parse_crm_intent("Đừng đánh dấu cơ hội này là Đạt") is None
    assert parse_crm_intent('"Đánh dấu cơ hội này là Đạt"') is None


def test_won_lost_reopen_archive_restore_intents():
    assert parse_crm_intent("Đánh dấu cơ hội này là Đạt")["intent"] == "mark_won"
    lost = parse_crm_intent("Đánh dấu Mất vì giá cao")
    assert lost["intent"] == "mark_lost" and lost["reason_query"] == "giá cao"
    assert parse_crm_intent("Mở lại cơ hội đã mất")["intent"] == "reopen"
    assert parse_crm_intent("Cất hồ sơ này đi")["intent"] == "archive"
    assert parse_crm_intent("Bỏ lưu trữ")["intent"] == "restore"


def test_e1_3_multiline_create_block_exact():
    msg = "\n".join([
        "Tạo cơ hội Máy tập bàn, ngón tay Model SY-HR03E",
        "Khách hàng: Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường",
        "Doanh thu dự kiến: 120 triệu",
        "Ngày chốt dự kiến: 15/03/2027",
    ])
    parsed = parse_crm_create_payload(msg, today=date(2026, 12, 25))
    assert parsed["record_type"] == "opportunity"
    assert parsed["name"] == "Máy tập bàn, ngón tay Model SY-HR03E"
    assert parsed["partner_query"] == "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường"
    assert parsed["expected_revenue"] == 120_000_000.0
    assert parsed["date_deadline"] == "2027-03-15"


def test_quick_create_single_line_with_contact_money_and_stars():
    msg = "Tạo cơ hội cho Ban Bắc Giang, liên hệ anh Trường, 120 triệu, ưu tiên 3 sao"
    parsed = parse_crm_create_payload(msg, today=date(2026, 12, 25))
    assert parsed["partner_query"] == "Ban Bắc Giang, Trường"
    assert parsed["expected_revenue"] == 120_000_000.0
    assert parsed["priority"] == "3"

    lead_parsed = parse_crm_create_payload("Tạo lead Hội chợ A", today=date(2026, 12, 25))
    assert lead_parsed["record_type"] == "lead"
    assert lead_parsed["name"] == "Hội chợ A"
    assert "partner_query" not in lead_parsed

    for phrase in ("tạo cho tôi CRM", "Tạo CRM mới", "tạo cơ hội mới"):
        r = parse_crm_intent(phrase, today=date(2026, 12, 25))
        assert r is not None and r["intent"] == "create"
        assert "name" not in r and "partner_query" not in r


def test_multi_field_update_keeps_all_three_requests():
    msg = "Đổi khách sang Lan bên Bắc Giang, nâng lên 150 triệu và chuyển sang Tư vấn - Báo giá - Xây dựng phương án"
    parsed = parse_crm_intent(msg, has_active_crm=True)
    assert parsed["intent"] == "update"
    assert parsed["partner_query"] == "Lan bên Bắc Giang"
    assert parsed["expected_revenue"] == 150_000_000.0
    assert parsed["stage_query"] == "Tư vấn - Báo giá - Xây dựng phương án"


def test_search_activities_notes_and_customer_message_intents():
    s = parse_crm_intent("Tìm cơ hội máy siêu âm của đội tôi")
    assert s["intent"] == "search" and s["scope"] == "team" and "siêu âm" in s["query"].lower()
    assert parse_crm_intent("Có việc gì quá hạn?")["intent"] == "activities_overdue"
    assert parse_crm_intent("Ghi chú nội bộ khách chờ ngân sách")["intent"] == "add_note"
    assert parse_crm_intent("Gửi khách nội dung này")["intent"] == "send_customer_message"
    assert parse_crm_intent("Lên lịch gọi lại ngày mai", today=date(2026, 12, 25))["date_deadline"] == "2026-12-26"
    assert parse_crm_intent("Dời cuộc gọi sang thứ sáu", today=date(2026, 12, 22))["date_deadline"] == "2026-12-25"
