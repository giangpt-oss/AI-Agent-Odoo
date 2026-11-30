"""Unit tests for Universal LLM Structured Slot Extractor & Partial-Slot Memory."""
import json
from unittest.mock import AsyncMock, patch

import pytest

from app.business.slot_extractor import (
    extract_draft_slots,
    try_pair_pending_product,
)


def test_try_pair_pending_product_fast_path():
    draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "pending_product_query": "Máy kéo giãn ET800",
    }
    assert try_pair_pending_product("5", draft) == {
        "action": "update",
        "lines": [{"product_query": "Máy kéo giãn ET800", "quantity": 5.0}],
        "clear_pending_product": True,
    }
    assert try_pair_pending_product("5 cái, giá 10tr nhé", draft) == {
        "action": "update",
        "lines": [{"product_query": "Máy kéo giãn ET800", "quantity": 5.0, "price_unit": 10_000_000.0}],
        "clear_pending_product": True,
    }
    assert try_pair_pending_product("Quy chế công ty là gì?", draft) is None
    assert try_pair_pending_product("5", {"draft_type": "business"}) is None


@pytest.mark.asyncio
async def test_extract_purchase_freeform_vietnamese():
    fake_json = json.dumps({
        "intent": "update",
        "supplier_query": "Pagani",
        "lines": [{"product_query": "ET800", "quantity": 5, "price_unit": 50000000}],
        "date_planned": "2026-12-10",
        "notes": "giao gấp",
    })
    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value=fake_json)):
        res = await extract_draft_slots(
            "purchases",
            "Bên Pagani báo giá con ET800 tầm 50tr, đặt trước 5 con giao 10/12/2026, giao gấp",
            active_draft=None,
        )
    assert res == {
        "action": "start",
        "supplier_query": "Pagani",
        "lines": [{"product_query": "ET800", "quantity": 5.0, "price_unit": 50_000_000.0}],
        "date_planned": "2026-12-10",
        "notes": "giao gấp",
    }


@pytest.mark.asyncio
async def test_extract_purchase_partial_slot_and_revision():
    # Turn 1: product without quantity -> pending_product_query
    fake_partial = json.dumps({
        "intent": "update",
        "pending_product_query": "Máy kéo giãn ET800",
    })
    active = {"draft_type": "business", "business_action": "business.purchases.create", "business_data": {"values": {"partner_id": 10}}}
    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value=fake_partial)):
        res1 = await extract_draft_slots("purchases", "Lấy con Máy kéo giãn ET800 nhé", active_draft=active)
    assert res1 == {"action": "update", "pending_product_query": "Máy kéo giãn ET800"}

    # Revision on existing line: "đổi sang 10 cái nhé"
    active_with_line = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10}, "lines": [{"product_id": 99, "quantity": 5.0}]},
    }
    fake_rev = json.dumps({"intent": "update", "quantity_only": 10})
    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value=fake_rev)):
        res2 = await extract_draft_slots("purchases", "À đổi sang 10 cái nhé", active_draft=active_with_line)
    assert res2 == {"action": "update", "revise_quantity": 10.0}


@pytest.mark.asyncio
async def test_extract_off_topic_and_cancel_and_error_fallback():
    active = {"draft_type": "business", "business_action": "business.purchases.create", "business_data": {}}
    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value='{"intent": "off_topic"}')):
        assert await extract_draft_slots("purchases", "Hôm nay họp lúc mấy giờ", active) == {"action": "off_topic"}

    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value='{"intent": "cancel"}')):
        assert await extract_draft_slots("purchases", "Thôi không đặt nữa đâu", active) == {"action": "cancel"}

    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(side_effect=RuntimeError("LLM down"))):
        assert await extract_draft_slots("purchases", "Đặt 5 cái", active) is None


@pytest.mark.asyncio
async def test_extract_stock_freeform():
    fake_json = json.dumps({
        "intent": "update",
        "operation_type": "outgoing",
        "partner_query": "Bệnh viện Bạch Mai",
        "lines": [{"product_query": "ET800", "quantity": 2}],
        "scheduled_date": "2026-12-05",
    })
    with patch("app.business.slot_extractor.generate_json", new=AsyncMock(return_value=fake_json)):
        res = await extract_draft_slots(
            "stock",
            "Xuất cho Bệnh viện Bạch Mai 2 con ET800 vào ngày 5/12",
            active_draft=None,
        )
    assert res == {
        "action": "start",
        "operation_type": "outgoing",
        "partner_query": "Bệnh viện Bạch Mai",
        "lines": [{"product_query": "ET800", "quantity": 2.0}],
        "scheduled_date": "2026-12-05",
    }
