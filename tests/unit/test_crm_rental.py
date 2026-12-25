"""Unit tests for Hopita Odoo 19 sale_renting rental collector & formatting (Module AI - Agent)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.business import rental_collector
from app.business.operations import ACTIONS, allowed_action, format_result
from app.services.confirmation_service import ConfirmationPreview


def test_rental_create_registered_in_operations_and_formats_result():
    assert "business.sales.rental_create" in ACTIONS
    assert allowed_action(SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True), "business.sales.rental_create") is True
    assert allowed_action(SimpleNamespace(ENABLE_BUSINESS_ACTIONS=False), "business.sales.rental_create") is False

    out = format_result({
        "status": "completed",
        "result": {
            "action": "business.sales.rental_create",
            "message": "Odoo đã xử lý; dữ liệu được đọc lại.",
            "record": {
                "id": 24,
                "name": "S00024",
                "state": "draft",
                "is_rental_order": True,
                "opportunity_id": [19, "Cơ hội thuê"],
                "rental_start_date": "2026-12-25 08:00:00",
                "rental_return_date": "2026-12-26 08:00:00",
                "duration_days": 1,
                "amount_untaxed": 13888889.0,
                "amount_tax": 1111111.0,
                "amount_total": 15000000.0,
                "url": "https://odoo.test.invalid/web#id=24&model=sale.order&view_type=form",
            },
        },
    })[0]
    assert "Báo giá cho thuê" in out
    assert "Cơ hội nguồn: Cơ hội thuê" in out
    assert "Thời gian thuê: 1 ngày" in out
    assert "S00024" in out


@pytest.mark.asyncio
async def test_rental_turn_single_line_duration_change_inverted_period_and_cancel(monkeypatch):
    ctx = SimpleNamespace(
        user_id=10, chat_id=10, telegram_binding_id="b",
        company_id=1, owner_key="ok", telegram_user_id=10, timezone="Asia/Ho_Chi_Minh",
    )
    cancelled: list[str] = []
    created: list[tuple[str, str, tuple[str, ...]]] = []

    class _FakeConfSvc:
        def cancel_pending_draft_confirmations(self, **kwargs):
            cancelled.append(kwargs["draft_id"])

        def create_confirmation(self, **kwargs):
            cid = f"conf_rent_{len(created) + 1}"
            created.append((kwargs["action"], cid, tuple()))
            return True, ConfirmationPreview(kwargs["preview_text"], cid, ("Xác nhận", "Hủy"))

    async def fake_gw(c, method, path, body):
        if path == "business/crm/rental/options":
            if body["kind"] == "products":
                return {
                    "status": "ok",
                    "items": [{"id": 1662, "name": "Bao cuốn tay phụ kiện", "display_name": "Bao cuốn tay phụ kiện"}],
                }
            if body["kind"] == "pricelists":
                return {
                    "status": "ok",
                    "items": [{"id": 1, "name": "Default (VND)", "display_name": "Default (VND)"}],
                }
        if path == "business/prepare":
            vals = body["payload"]["values"]
            assert body["action"] == "business.sales.rental_create"
            assert vals["opportunity_id"] == 19
            assert vals["partner_id"] == 18675
            assert vals["pricelist_id"] == 1
            days = 3 if "28" in vals["rental_return_date"] else 1
            return {
                "status": "ready",
                "prepared_id": f"bp_{days}",
                "preview": {
                    "pricelist_name": "Default (VND)",
                    "currency": "VND",
                    "duration_days": days,
                    "lines": [{"product_name": "Bao cuốn tay phụ kiện", "quantity": 3, "price_unit": 5000000.0}],
                    "amount_untaxed": 13888889.0 * days,
                    "amount_tax": 1111111.0 * days,
                    "amount_total": 15000000.0 * days,
                },
            }
        raise AssertionError(f"Unexpected call: {method} {path} {body}")

    monkeypatch.setattr(rental_collector, "gw_request", fake_gw)
    monkeypatch.setattr(rental_collector, "confirmation_service", _FakeConfSvc())

    draft = rental_collector.build_rental_draft(
        opportunity_id=19,
        opportunity_name="Cơ hội thuê",
        partner_id=18675,
        partner_label="ALEXANDAVE",
        company_id=1,
    )

    # Single-line accented Vietnamese request -> ready ConfirmationPreview!
    msgs, draft = await rental_collector.handle_rental_turn(
        "3 bao cuốn tay, từ 15h 25/12 đến 15h 26/12, bảng giá Default",
        ctx,
        draft,
    )
    assert isinstance(msgs[0], ConfirmationPreview)
    assert msgs[0].button_labels == ("Tạo báo giá cho thuê", "Hủy")
    assert "1 ngày" in str(msgs[0])
    assert "15.000.000 đ" in str(msgs[0])

    # Change duration -> invalidates old confirmation, bumps version, re-previews 3 days!
    ver_before = draft["version"]
    msgs2, draft = await rental_collector.handle_rental_turn("đổi thành 3 ngày", ctx, draft)
    assert draft["version"] > ver_before
    assert draft["draft_id"] in cancelled
    assert isinstance(msgs2[0], ConfirmationPreview)
    assert "3 ngày" in str(msgs2[0])
    assert "45.000.000 đ" in str(msgs2[0])

    # Inverted period -> rejected cleanly, draft preserved!
    msgs3, draft_after = await rental_collector.handle_rental_turn("từ 15h 29/12 đến 15h 25/12", ctx, draft)
    assert "sau thời điểm bắt đầu" in str(msgs3[0])
    assert draft_after["rental_end"] == draft["rental_end"]

    # Cancel -> returns None and cancels pending confirmations!
    cancelled.clear()
    msgs4, cleared = await rental_collector.handle_rental_turn("quay lại CRM", ctx, draft_after)
    assert cleared is None
    assert draft_after["draft_id"] in cancelled
    assert "Đã hủy nháp báo giá cho thuê" in str(msgs4[0])


@pytest.mark.asyncio
async def test_rental_turn_missing_partner_and_disambiguation(monkeypatch):
    ctx = SimpleNamespace(
        user_id=10, chat_id=10, telegram_binding_id="b",
        company_id=1, owner_key="ok", telegram_user_id=10, timezone="Asia/Ho_Chi_Minh",
    )

    async def fake_gw(c, method, path, body):
        if path == "business/crm/rental/options" and body["kind"] == "products":
            return {
                "status": "ok",
                "items": [
                    {"id": 665, "name": "Bàn trị liệu CA100", "display_name": "Bàn trị liệu CA100"},
                    {"id": 666, "name": "Bàn trị liệu CA200", "display_name": "Bàn trị liệu CA200"},
                ],
            }
        raise AssertionError(f"Should not call {path}")

    monkeypatch.setattr(rental_collector, "gw_request", fake_gw)

    draft = rental_collector.build_rental_draft(
        opportunity_id=20,
        opportunity_name="Cơ hội chưa có khách",
        partner_id=None,
        partner_label=None,
        company_id=1,
    )
    msgs, draft = await rental_collector.handle_rental_turn("1 Bàn trị liệu", ctx, draft)
    assert "Tìm thấy nhiều sản phẩm" in str(msgs[0])
    assert draft["pending_pick"]["kind"] == "products"

    msgs2, draft = await rental_collector.handle_rental_turn("1", ctx, draft)
    assert draft["lines"][0]["product_id"] == 665
    assert "Khách hàng" in str(msgs2[0])


@pytest.mark.asyncio
async def test_return_to_crm_only_for_crm_button_origin(monkeypatch):
    from app.business import crm_collector, workflow
    from app.business.crm_local import parse_crm_intent

    assert parse_crm_intent("Quay lại cơ hội", has_active_crm=False) == {"intent": "return_to_opportunity"}
    assert parse_crm_intent("Mở lại cơ hội CRM", has_active_crm=True) == {"intent": "return_to_opportunity"}

    ctx = SimpleNamespace(
        tenant="t", database="db", user_id=10, chat_id=10,
        telegram_binding_id="b", owner_key="ok", company_id=1,
    )
    crm_store: dict = {
        "active": False,
        "active_lead": {"id": 21, "name": "Cơ hội - Bệnh viện E", "url": "https://odoo.test.invalid/odoo/crm/21"},
    }
    monkeypatch.setattr(crm_collector, "load_crm_state", lambda c: dict(crm_store))
    monkeypatch.setattr(crm_collector, "save_crm_state", lambda c, s: crm_store.update(s))

    async def fake_detail(c, opp_id):
        return {
            "status": "ok",
            "record": {"id": opp_id, "name": "Cơ hội - Bệnh viện E", "stage": {"id": 1, "name": "New"}, "url": f"https://odoo.test.invalid/odoo/crm/{opp_id}"},
            "available_actions": {"can_create_quote": True, "can_create_rental": True},
        }

    monkeypatch.setattr(crm_collector, "get_lead_detail", fake_detail)

    # 1. Normal Sales quotation cancel MUST NOT trigger CRM card or activate CRM!
    normal_draft = {"draft_type": "quotation", "draft_id": "q_norm", "quotation_data": {"lines": []}, "quotation_hints": {}}
    monkeypatch.setattr(workflow, "session", lambda c: {"active_draft": normal_draft})
    monkeypatch.setattr(workflow.confirmation_service, "list_pending_confirmations", lambda **kw: [])
    monkeypatch.setattr(workflow.confirmation_service, "cancel_pending_draft_confirmations", lambda **kw: 0)
    monkeypatch.setattr(workflow.store, "clear_active_draft", lambda *a, **kw: None)

    out_norm = await workflow.edit_quote({"action": "cancel"}, ctx)
    assert out_norm == ["Đã hủy nháp báo giá cục bộ."]
    assert crm_store["active"] is False

    # 2. CRM-button quotation cancel restores active=True and re-renders opportunity card!
    crm_draft = {
        "draft_type": "quotation", "draft_id": "q_crm", "quotation_data": {"lines": []},
        "quotation_hints": {"source": "crm_button", "opportunity_id": 21},
    }
    monkeypatch.setattr(workflow, "session", lambda c: {"active_draft": crm_draft})
    out_crm = await workflow.edit_quote({"action": "cancel"}, ctx)
    assert crm_store["active"] is True
    assert "Đã hủy nháp báo giá và quay lại cơ hội CRM." in str(out_crm[0])
    assert any("Cơ hội - Bệnh viện E" in str(m) for m in out_crm)
    assert crm_store.get("card_buttons")

    # 3. Direct [Quay lại cơ hội] restores CRM cleanly!
    crm_store["active"] = False
    back_msgs, back_state = await crm_collector.handle_crm_turn("Quay lại cơ hội", ctx, crm_store)
    assert back_state["active"] is True
    assert any("Cơ hội - Bệnh viện E" in str(m) for m in back_msgs)
