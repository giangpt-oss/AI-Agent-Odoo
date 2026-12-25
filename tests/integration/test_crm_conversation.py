"""I1: Multi-turn CRM conversation flows with mocked Gateway HTTP boundary."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.business import crm_collector, crm_query
from app.services.confirmation_service import InlineButtonsMessage


BG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
BG_TRUONG = f"{BG}, Trường"


@pytest.mark.asyncio
async def test_i1_search_pick_second_ask_customer_and_clear_filters(monkeypatch):
    ctx = SimpleNamespace(user_id=10, company_id=1)
    sample_items = [
        {"id": 101, "name": "Cơ hội máy X số 1", "partner": {"id": 50, "name": "Công ty A"}, "stage": {"id": 1, "name": "Mới"}, "user": {"id": 10, "name": "Sale"}, "expected_revenue": 50_000_000.0},
        {"id": 102, "name": "Cơ hội máy X số 2", "partner": {"id": 61, "name": BG_TRUONG}, "stage": {"id": 2, "name": "Tư vấn"}, "user": {"id": 10, "name": "Sale"}, "expected_revenue": 120_000_000.0},
    ]

    async def fake_search(c, req):
        if req.get("partner_query") == "Không có":
            return {"status": "ok", "scope_used": "mine", "items": [], "has_more": False, "stages": {"status": "empty", "count": 0}}
        return {"status": "ok", "scope_used": req["scope"], "items": sample_items, "has_more": False}

    async def fake_detail(c, lead_id, company_id=None):
        row = next(r for r in sample_items if r["id"] == lead_id)
        return {
            "status": "ok",
            "record": {**row, "active": True, "outcome": "pending", "url": f"https://test.odoo.invalid/odoo/crm/{lead_id}"},
            "available_actions": {"can_create_quote": True, "can_create_rental": False, "can_mark_won": True, "can_mark_lost": True},
        }

    monkeypatch.setattr(crm_collector, "search_leads", fake_search)
    monkeypatch.setattr(crm_collector, "get_lead_detail", fake_detail)

    msgs, state = await crm_collector.handle_crm_turn("Tìm cơ hội máy X của tôi", ctx, {})
    assert "Cơ hội máy X số 1" in msgs[0] and "Cơ hội máy X số 2" in msgs[0]

    msgs2, state = await crm_collector.handle_crm_turn("xem cái thứ hai", ctx, state)
    assert isinstance(msgs2[-1], InlineButtonsMessage)
    assert "Cơ hội máy X số 2" in str(msgs2[-1])

    msgs3, state = await crm_collector.handle_crm_turn("khách là ai?", ctx, state)
    assert BG_TRUONG in msgs3[0]

    msgs4, state = await crm_collector.handle_crm_turn("bỏ lọc", ctx, state)
    assert "Cơ hội máy X số 1" in msgs4[0]


@pytest.mark.asyncio
async def test_i1_quick_create_e1_3_block_and_missing_contact_never_picks_parent(monkeypatch):
    ctx = SimpleNamespace(user_id=10, company_id=1)

    async def fake_options(c, kind, query="", parent_partner_id=None, **kwargs):
        if kind == "partners":
            return {"status": "ok", "items": [{"id": 60, "name": BG, "display_name": BG}]}
        if kind == "contacts":
            assert parent_partner_id == 60
            if query.casefold() == "trường":
                return {"status": "ok", "items": [{"id": 61, "name": "Trường", "display_name": BG_TRUONG, "email": "truong@bg.invalid", "phone": "0911000001"}]}
            return {"status": "ok", "items": []}
        return {"status": "ok", "items": []}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)

    msg = "\n".join([
        "Tạo cơ hội Máy tập bàn, ngón tay Model SY-HR03E",
        f"Khách hàng: {BG_TRUONG}",
        "Doanh thu dự kiến: 120 triệu",
        "Ngày chốt dự kiến: 15/03/2027",
    ])
    msgs, state = await crm_collector.handle_crm_turn(msg, ctx, {})
    assert "Xem trước tạo cơ hội mới:" in msgs[0]
    assert BG_TRUONG in msgs[0]
    assert "120.000.000 đ" in msgs[0]
    assert "2027-03-15" in msgs[0]
    assert state["create_draft"]["partner_id"] == 61

    # Missing contact MUST NOT auto-select parent org 60!
    msgs_missing, state_missing = await crm_collector.handle_crm_turn(msg.replace(", Trường", ", Minh"), ctx, {})
    assert "không tự chọn công ty mẹ" in msgs_missing[0].lower()
    assert state_missing["create_draft"].get("partner_id") is None


@pytest.mark.asyncio
async def test_i1_send_customer_message_refused_and_cancel_clears_draft():
    ctx = SimpleNamespace(user_id=10, company_id=1)
    msgs, _ = await crm_collector.handle_crm_turn("Gửi khách nội dung này", ctx, {"active": True})
    assert "đang tạm tắt" in msgs[0].lower()

    msgs_c, state_c = await crm_collector.handle_crm_turn("hủy", ctx, {"active": True, "create_draft": {"name": "X"}})
    assert "Đã hủy nháp CRM" in msgs_c[0]
    assert state_c == {}


@pytest.mark.asyncio
async def test_i1_create_crm_asks_company_not_phone_email_and_autofills_from_odoo(monkeypatch):
    ctx = SimpleNamespace(user_id=10, company_id=1)

    async def fake_options(c, kind, query="", parent_partner_id=None, **kwargs):
        if kind == "partners" and "tân dân" in query.casefold():
            return {
                "status": "ok",
                "has_more": False,
                "items": [{
                    "id": 900,
                    "name": "Bệnh viện đa khoa tư nhân Tân Dân",
                    "display_name": "Bệnh viện đa khoa tư nhân Tân Dân",
                    "email": "contact@tandan.invalid",
                    "phone": "02373000111",
                }],
            }
        return {"status": "ok", "has_more": False, "items": []}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)

    m1, state = await crm_collector.handle_crm_turn("tạo cho tôi CRM", ctx, {})
    assert "công ty khách hàng" in m1[0].lower()
    assert "tự động lấy từ hồ sơ liên hệ" in m1[0].lower()
    assert state["create_draft"]["step"] == "awaiting_company"

    m2, state = await crm_collector.handle_crm_turn("Bệnh viện đa khoa tư nhân tân dân\n23217393", ctx, state)
    assert "Xem trước tạo cơ hội mới:" in m2[0]
    assert "contact@tandan.invalid" in m2[0]
    assert "02373000111" in m2[0]
    assert "23.217.393 đ" in m2[0]
    assert state["create_draft"]["partner_id"] == 900
    assert state["create_draft"]["email_from"] == "contact@tandan.invalid"
    assert state["create_draft"]["phone"] == "02373000111"
    assert state["create_draft"]["expected_revenue"] == 23_217_393.0


@pytest.mark.asyncio
async def test_i1_awaiting_company_inline_comma_revenue_not_treated_as_contact(monkeypatch):
    ctx = SimpleNamespace(user_id=10, company_id=1)

    async def fake_options(c, kind, query="", parent_partner_id=None, **kwargs):
        if kind == "partners" and "bệnh viện e" in query.casefold():
            return {
                "status": "ok",
                "has_more": False,
                "items": [{
                    "id": 910,
                    "name": "Bệnh viện E",
                    "display_name": "Bệnh viện E",
                    "email": "info@bve.invalid",
                    "phone": "02437543650",
                }],
            }
        return {"status": "ok", "has_more": False, "items": []}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)

    _, state = await crm_collector.handle_crm_turn("tạo crm mới", ctx, {})
    msgs, state = await crm_collector.handle_crm_turn("Bệnh viện E, doanh thu 32193102", ctx, state)
    assert "Xem trước tạo cơ hội mới:" in msgs[0]
    assert "32.193.102 đ" in msgs[0]
    assert state["create_draft"]["partner_id"] == 910
    assert state["create_draft"]["expected_revenue"] == 32_193_102.0

    # Also verify "doanh thu ..." prefix works after company is already chosen!
    msgs2, state = await crm_collector.handle_crm_turn("doanh thu 45000000", ctx, state)
    assert "45.000.000 đ" in msgs2[0]
    assert state["create_draft"]["expected_revenue"] == 45_000_000.0


@pytest.mark.asyncio
async def test_i1_awaiting_company_separates_phone_from_contact_and_revenue(monkeypatch):
    ctx = SimpleNamespace(user_id=10, company_id=1)
    seen_contacts = []

    async def fake_options(c, kind, query="", parent_partner_id=None, **kwargs):
        if kind == "partners" and "bệnh viện c" in query.casefold():
            return {"status": "ok", "has_more": False, "items": [{"id": 920, "name": "Bệnh viện C", "display_name": "Bệnh viện C"}]}
        if kind == "contacts":
            seen_contacts.append(query)
            return {"status": "ok", "has_more": False, "items": [{"id": 921, "name": "Lam", "display_name": "Bệnh viện C, Lam", "email": "lam@bvc.invalid", "phone": "0241111222"}]}
        return {"status": "ok", "has_more": False, "items": []}

    monkeypatch.setattr(crm_collector, "get_crm_options", fake_options)

    _, state = await crm_collector.handle_crm_turn("tạo crm mới", ctx, {})
    msgs, state = await crm_collector.handle_crm_turn("Bệnh viện C, Lam, 0912345678", ctx, state)
    assert seen_contacts == ["Lam"]
    assert state["create_draft"]["partner_id"] == 921
    assert state["create_draft"]["phone"] == "0912345678"
    assert state["create_draft"]["expected_revenue"] == 0.0
    assert "0912345678" in msgs[0]

    _, state2 = await crm_collector.handle_crm_turn("tạo crm mới", ctx, {})
    msgs2, state2 = await crm_collector.handle_crm_turn("Bệnh viện C, Lam, SĐT: +84 912 345 678, 31321321", ctx, state2)
    assert state2["create_draft"]["partner_id"] == 921
    assert state2["create_draft"]["phone"] == "+84 912 345 678"
    assert state2["create_draft"]["expected_revenue"] == 31_321_321.0
    assert "31.321.321 đ" in msgs2[0]
