"""Targeted regression tests verifying Hopita CRM review issues 01–19 on Agent."""
from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from app.business import crm_collector
from app.business.crm_local import parse_crm_create_payload, parse_crm_intent, parse_crm_search_payload, parse_crm_update_payload
from app.services.confirmation_service import OptionButtonsMessage


BG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
BG_TRUONG = f"{BG}, Trường"
BG_LAN = f"{BG}, Lan"
TODAY = date(2026, 12, 25)


def test_issue_01_search_never_triggers_write_intents():
    for msg, exp_active, exp_out in (
        ("Tìm cơ hội đã lưu trữ", "archived", "all"),
        ("Cho tôi xem cơ hội đã chốt", "active", "won"),
        ("Tìm cơ hội máy siêu âm của đội tôi", "active", "all"),
        ("Tìm cơ hội phòng khám Mắt Việt", "active", "all"),
        ("Cho tôi xem các cơ hội tháng này", "active", "all"),
    ):
        r = parse_crm_intent(msg, today=TODAY, has_active_crm=True)
        assert r is not None and r["intent"] == "search", msg
        assert r["active_mode"] == exp_active, msg
        assert r["outcome"] == exp_out, msg
    assert parse_crm_search_payload("Cho tôi xem các cơ hội tháng này")["time_filter"] == "this_month"
    assert "mắt việt" in parse_crm_search_payload("Tìm cơ hội phòng khám Mắt Việt")["query"].lower()


def test_issue_02_explicit_target_lead_parsed_for_won_lost_archive():
    assert parse_crm_intent("Đánh dấu Đạt cho cơ hội máy X số 2")["target_query"] == "máy X số 2"
    assert parse_crm_intent("Lưu trữ cơ hội B")["target_query"] == "B"
    r_lost = parse_crm_intent("Đánh dấu Mất cho cơ hội B vì giá cao")
    assert r_lost["intent"] == "mark_lost"
    assert r_lost["target_query"] == "B"
    assert r_lost["reason_query"] == "giá cao"


def test_issue_04_and_07_and_11_preserve_commas_and_company_names():
    p1 = parse_crm_create_payload(f"Tạo cơ hội cho {BG_TRUONG}, doanh thu 150 triệu, ưu tiên 3 sao", today=TODAY)
    assert p1["partner_query"] == BG_TRUONG
    assert p1["expected_revenue"] == 150_000_000.0
    assert p1["priority"] == "3"

    p2 = parse_crm_create_payload("Tạo cơ hội cho ALEXANDAVE INDUSTRIES CO., LTD, doanh thu 150 triệu, bán lẻ nhé", today=TODAY)
    assert p2["partner_query"] == "ALEXANDAVE INDUSTRIES CO., LTD"
    assert p2["expected_revenue"] == 150_000_000.0
    assert p2["options"]["deal_type"] == "Bán lẻ"

    u1 = parse_crm_update_payload(f"Đổi khách hàng thành {BG_LAN}", today=TODAY)
    assert u1["partner_query"] == BG_LAN

    u2 = parse_crm_update_payload("Đổi ưu tiên thành 3 sao", today=TODAY)
    assert u2["priority"] == "3"
    u3 = parse_crm_update_payload("Cập nhật ngày đóng dự kiến thành 10/3/2027", today=TODAY)
    assert u3["date_deadline"] == "2027-03-10"
    u4 = parse_crm_update_payload("Khách vừa được duyệt ngân sách rồi, cập nhật giúp anh", today=TODAY)
    assert u4["options"]["classification"] == "Đã có ngân sách"
    u5 = parse_crm_intent("Khôi phục cơ hội này", has_active_crm=True)
    assert u5["intent"] == "reopen"


@pytest.mark.asyncio
async def test_issue_03_draft_switch_three_choices_and_reopen_stashed_draft(monkeypatch):
    ctx = SimpleNamespace(user_id=10, chat_id=10, telegram_binding_id="b", company_id=1)

    async def fake_options(c, kind, query="", parent_partner_id=None, **kwargs):
        if kind == "partners":
            if "bắc giang" in query.casefold():
                return {"status": "ok", "has_more": False, "items": [{"id": 60, "name": "Bắc Giang", "display_name": "Bắc Giang"}]}
            if "bắc ninh" in query.casefold():
                return {"status": "ok", "has_more": False, "items": [{"id": 70, "name": "Bắc Ninh", "display_name": "Bắc Ninh"}]}
        return {"status": "ok", "has_more": False, "items": []}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)

    _, state = await crm_collector.handle_crm_turn("Tạo cơ hội cho Bắc Giang, doanh thu 120 triệu", ctx, {})
    assert state["create_draft"]["company_label"] == "Bắc Giang"
    assert state["create_draft"]["expected_revenue"] == 120_000_000.0

    # Updating revenue edits B (NOT active_lead!)
    m_edit, state = await crm_collector.handle_crm_turn("đổi doanh thu thành 130 triệu", ctx, {**state, "active_lead": {"id": 999, "name": "Old A"}})
    assert state["create_draft"]["expected_revenue"] == 130_000_000.0
    assert "130.000.000" in str(m_edit[0])

    # Starting draft C while B is active -> asks 3 choices, locks B!
    m_sw, state = await crm_collector.handle_crm_turn("Tạo cơ hội khác cho Bắc Ninh, doanh thu 200 triệu", ctx, state)
    assert isinstance(m_sw[0], OptionButtonsMessage)
    assert len(m_sw[0].options) == 3

    # Bare "hủy" cancels ONLY switch, keeping B!
    m_keep_b, state = await crm_collector.handle_crm_turn("hủy", ctx, state)
    assert state["create_draft"]["company_label"] == "Bắc Giang"
    assert "giữ nguyên" in m_keep_b[0].lower()

    # Re-trigger switch -> choose "Giữ nháp cũ và tạo mới" -> C does NOT inherit B's 130M or Bắc Giang!
    _, state = await crm_collector.handle_crm_turn("Tạo cơ hội khác cho Bắc Ninh, doanh thu 200 triệu", ctx, state)
    _, state = await crm_collector.handle_crm_turn("Giữ nháp cũ và tạo mới", ctx, state)
    assert state["create_draft"]["company_label"] == "Bắc Ninh"
    assert state["create_draft"]["expected_revenue"] == 200_000_000.0
    assert len(state["saved_drafts"]) == 1

    # Reopen stashed Bắc Giang draft
    _, state = await crm_collector.handle_crm_turn("Mở lại nháp Bắc Giang", ctx, state)
    assert state["create_draft"]["company_label"] == "Bắc Giang"
    assert state["create_draft"]["expected_revenue"] == 130_000_000.0


@pytest.mark.asyncio
async def test_issue_14_and_15_never_picks_email_for_call_and_disambiguates_calls(monkeypatch):
    ctx = SimpleNamespace(user_id=10, chat_id=10, telegram_binding_id="b", company_id=1, owner_key="ok")
    state = {"active": True, "active_lead": {"id": 101, "name": "Cơ hội A", "company_id": 1}}

    async def fake_options(c, kind, **kwargs):
        # Email intentionally comes BEFORE Call!
        return {"status": "ok", "items": [{"id": 1, "name": "Email", "category": "default"}]}

    async def fake_lookup(c, method, path, payload):
        return {"status": "ok", "items": [{"id": 100, "model": "crm.lead"}]}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)
    monkeypatch.setattr(crm_collector, "gw_request", fake_lookup)

    msgs, _ = await crm_collector.handle_crm_turn("Lên lịch gọi lại ngày mai", ctx, state)
    assert "không tự chọn loại khác như email" in str(msgs[0]).lower()

    # Issue 15: Email activity cannot satisfy "dời cuộc gọi sang thứ sáu"
    async def fake_tl(c, lead_id, **kwargs):
        return {"status": "ok", "activities": {"items": [
            {"id": 1, "type": {"name": "Email"}, "summary": "Gửi giá", "date_deadline": "2026-12-26"},
        ]}}

    monkeypatch.setattr(crm_collector, "get_crm_timeline", fake_tl)
    msgs2, _ = await crm_collector.handle_crm_turn("Dời cuộc gọi sang thứ sáu", ctx, state)
    assert "không tìm thấy hoạt động loại" in str(msgs2[0]).lower()


@pytest.mark.asyncio
async def test_field_first_revenue_update_before_and_after_edit(monkeypatch):
    for msg, exp in (
        ("Doanh thu đổi thành 456765366", 456_765_366.0),
        ("doanh thu sửa thành 120 triệu", 120_000_000.0),
        ("giá trị cập nhật thành 1,5 tỷ", 1_500_000_000.0),
        ("doanh thu nâng lên 500 triệu", 500_000_000.0),
        ("Doanh thu: 32193102", 32_193_102.0),
    ):
        r = parse_crm_intent(msg, today=TODAY, has_active_crm=True)
        assert r is not None and r["intent"] == "update", msg
        assert r["expected_revenue"] == exp, msg

    # Multi-field field-first update
    mf = parse_crm_intent("Doanh thu đổi thành 456765366, tên cơ hội đổi thành Bệnh viện E VIP", today=TODAY, has_active_crm=True)
    assert mf is not None and mf["intent"] == "update"
    assert mf["expected_revenue"] == 456_765_366.0
    assert mf["name"] == "Bệnh viện E VIP"

    # Read-only questions must NOT trigger update
    assert parse_crm_intent("Doanh thu là bao nhiêu?", today=TODAY, has_active_crm=True) is None
    assert parse_crm_intent("Chưa đạt doanh thu dự kiến", today=TODAY, has_active_crm=True) is None

    # End-to-end inside create_draft (both before and after [Chỉnh sửa])
    ctx = SimpleNamespace(user_id=10, chat_id=10, telegram_binding_id="b", company_id=1, owner_key="ok")

    async def fake_prepare(c, action, payload, **kwargs):
        from app.services.confirmation_service import ConfirmationPreview
        return True, ConfirmationPreview(f"prev:{payload['values']['expected_revenue']}", "cid_test", ("Thêm", "Chỉnh sửa", "Hủy"))

    monkeypatch.setattr(crm_collector, "prepare_crm_action", fake_prepare)
    state = {
        "active": True,
        "create_draft": {
            "draft_id": "crm_revtest",
            "version": 1,
            "record_type": "opportunity",
            "name": "Cơ hội - Bệnh viện E",
            "company_partner_id": 41848,
            "company_label": "Bệnh viện E",
            "partner_id": 41848,
            "expected_revenue": 321_837_219.0,
            "priority": "2",
        },
    }
    msgs_before, state = await crm_collector.handle_crm_turn("Doanh thu đổi thành 456765366", ctx, state)
    assert state["create_draft"]["expected_revenue"] == 456_765_366.0
    assert "456765366" in str(msgs_before[0])

    # After pressing [Chỉnh sửa]
    _, state = await crm_collector.handle_crm_edit_button("cid_test", ctx, state)
    msgs_after, state = await crm_collector.handle_crm_turn("Doanh thu đổi thành 500000000", ctx, state)
    assert state["create_draft"]["expected_revenue"] == 500_000_000.0
    assert "500000000" in str(msgs_after[0])
