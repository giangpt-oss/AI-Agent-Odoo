"""Regression tests for Phase D (Agent): stock zero-qty, multi-line move, serial, backorder, and partial return."""
import pytest
from app.business import operations


@pytest.mark.asyncio
async def test_stock_validate_asks_when_actual_qty_missing_and_never_uses_parent_demand(monkeypatch):
    draft_calls = []
    orig_read = operations.read

    async def fake_request(context, method, path, payload=None):
        assert path == "business/lookup"
        return {
            "items": [{
                "id": 10, "name": "WH/OUT/00010", "company_id": [1, "C1"],
                "moves": [{"id": 100, "product_id": [5, "Prod A"], "product_uom_qty": 10.0, "product_uom": [1, "Units"], "state": "assigned"}],
                "move_lines": [
                    {"id": 1001, "move_id": [100, "M1"], "product_id": [5, "Prod A"], "quantity": None, "qty_done": None},
                    {"id": 1002, "move_id": [100, "M1"], "product_id": [5, "Prod A"], "quantity": None, "qty_done": None},
                ],
            }]
        }

    async def wrapped_read(tool, params, context):
        if tool == "business.draft":
            draft_calls.append(params)
            return ["DRAFT_STARTED"]
        return await orig_read(tool, params, context)

    monkeypatch.setattr(operations, "allowed_action", lambda _s, _a=None: True)
    monkeypatch.setattr(operations, "request", fake_request)
    monkeypatch.setattr(operations, "read", wrapped_read)

    res = await orig_read(
        "business.stock_flow",
        {"picking_name": "WH/OUT/00010", "action": "validate"},
        context={},
    )
    assert not draft_calls
    assert any("số lượng thực tế" in msg.lower() for msg in res)


@pytest.mark.asyncio
async def test_stock_validate_preserves_zero_quantity_and_asks_backorder_choice(monkeypatch):
    draft_calls = []
    orig_read = operations.read

    async def fake_request(context, method, path, payload=None):
        return {
            "items": [{
                "id": 10, "name": "WH/OUT/00011", "company_id": [1, "C1"],
                "moves": [{"id": 100, "product_id": [5, "Prod A"], "product_uom_qty": 10.0, "product_uom": [1, "Units"], "state": "assigned"}],
                "move_lines": [
                    {"id": 1001, "move_id": [100, "M1"], "product_id": [5, "Prod A"], "quantity": 6.0},
                    {"id": 1002, "move_id": [100, "M1"], "product_id": [5, "Prod A"], "quantity": 0.0},
                ],
            }]
        }

    async def wrapped_read(tool, params, context):
        if tool == "business.draft":
            draft_calls.append(params)
            return ["DRAFT_STARTED"]
        return await orig_read(tool, params, context)

    monkeypatch.setattr(operations, "allowed_action", lambda _s, _a=None: True)
    monkeypatch.setattr(operations, "request", fake_request)
    monkeypatch.setattr(operations, "read", wrapped_read)

    # Partial delivery (6 + 0 < 10) WITHOUT backorder choice -> must ask user for backorder choice!
    res_ask = await orig_read(
        "business.stock_flow",
        {"picking_name": "WH/OUT/00011", "action": "validate",
         "lines": [{"id": 1001, "quantity": 6}, {"id": 1002, "quantity": 0}]},
        context={},
    )
    assert not draft_calls
    assert any("backorder" in msg.lower() or "phần còn lại" in msg.lower() for msg in res_ask)

    # Partial delivery WITH explicit backorder='cancel' -> preserves 0.0 on line 1002!
    res_ok = await orig_read(
        "business.stock_flow",
        {"picking_name": "WH/OUT/00011", "action": "validate", "backorder": "cancel",
         "lines": [{"id": 1001, "quantity": 6}, {"id": 1002, "quantity": 0}]},
        context={},
    )
    assert res_ok == ["DRAFT_STARTED"]
    lines = draft_calls[0]["data"]["lines"]
    assert lines == [{"id": 1001, "quantity": 6.0}, {"id": 1002, "quantity": 0.0}]
    assert draft_calls[0]["data"]["options"]["backorder"] == "cancel"


@pytest.mark.asyncio
async def test_stock_return_deducts_prior_returned_quantity(monkeypatch):
    draft_calls = []
    orig_read = operations.read

    async def fake_request(context, method, path, payload=None):
        return {
            "items": [{
                "id": 20, "name": "WH/OUT/00020", "company_id": [1, "C1"],
                "location_id": [8, "WH/Stock"],
                "moves": [{
                    "id": 200, "product_id": [5, "Prod A"], "state": "done",
                    "quantity": 10.0, "product_uom_qty": 10.0,
                    "returned_quantity": 4.0, "returnable_quantity": 6.0,
                }],
            }]
        }

    async def wrapped_read(tool, params, context):
        if tool == "business.draft":
            draft_calls.append(params)
            return ["DRAFT_STARTED"]
        return await orig_read(tool, params, context)

    monkeypatch.setattr(operations, "allowed_action", lambda _s, _a=None: True)
    monkeypatch.setattr(operations, "request", fake_request)
    monkeypatch.setattr(operations, "read", wrapped_read)

    res = await orig_read(
        "business.stock_flow",
        {"picking_name": "WH/OUT/00020", "action": "return", "lines": [{"move_id": 200, "quantity": 6}]},
        context={},
    )
    assert res == ["DRAFT_STARTED"]
    assert draft_calls[0]["data"]["lines"] == [{"move_id": 200, "quantity": 6.0}]
