import pytest

from app.business import operations
from app.business.stock_local import interpret_stock_flow


@pytest.mark.parametrize("text, expected", [
    ("Hủy phiếu nhập kho WH/IN/00018", "cancel"),
    ("XAC NHAN PHIEU NHAP KHO WH/IN/00018", "confirm"),
    ("Xác nhận phiếu nhập kho WH/IN/00018", "confirm"),
    ("khong can huy phieu nhap kho WH/IN/00018", None),
    ("Không cần hủy phiếu nhập kho WH/IN/00018", None),
    ("chỉ xem, không xác nhận phiếu nhập kho WH/IN/00018", None),
    ("tra cứu phiếu nhập kho WH/IN/00018", None),
])
def test_receipt_action(text, expected):
    assert (interpret_stock_flow(text) or {}).get("action") == expected


@pytest.fixture
def stock(monkeypatch):
    picking = {
        "id": 18, "name": "WH/OUT/00018", "company_id": [1, "C1"], "location_id": [12, "Stock"],
        "moves": [{"id": 81, "state": "assigned", "product_id": [5, "A"], "product_uom": [1, "Units"],
                   "product_uom_qty": 10, "returnable_quantity": 10}],
        "move_lines": [{"id": 71, "move_id": [81, "A"], "quantity": 7}],
    }
    drafts = []
    read = operations.read

    async def request(context, method, path, payload):
        assert path == "business/lookup"
        return {"items": [picking]}

    async def draft(tool, params, context):
        assert tool == "business.draft"
        drafts.append(params["data"])
        return ["draft"]

    async def run(text):
        parsed = interpret_stock_flow(text)
        assert parsed
        return " ".join(await read("business.stock_flow", parsed, {}))

    monkeypatch.setattr(operations, "allowed_action", lambda *args: True)
    monkeypatch.setattr(operations, "request", request)
    monkeypatch.setattr(operations, "read", draft)
    return picking, drafts, run


@pytest.mark.asyncio
async def test_actual_delivery_and_explicit_remainder(stock):
    _, drafts, run = stock
    msg = await run("Hoàn tất giao hàng WH/OUT/00018 thực giao 3")
    assert "7 còn lại" in msg and drafts == []
    await run("Hoàn tất giao hàng WH/OUT/00018 thực giao 3, tạo backorder")
    assert drafts == [{"company_id": 1, "target_id": 18, "lines": [{"id": 71, "quantity": 3}],
                       "options": {"backorder": "create"}}]


@pytest.mark.asyncio
async def test_full_without_choice(stock):
    _, drafts, run = stock
    await run("Giao 10 cái WH/OUT/00018")
    assert drafts == [{"company_id": 1, "target_id": 18, "lines": [{"id": 71, "quantity": 10}]}]


@pytest.mark.asyncio
async def test_return_explicit_amount_only(stock):
    row, drafts, run = stock
    row["moves"][0]["state"] = "done"
    for qty in ("", " 11", " -2"):
        await run(f"Trả hàng WH/OUT/00018{qty}")
        assert not drafts
    await run("Trả hàng WH/OUT/00018 2 cái")
    assert drafts == [{"company_id": 1, "target_id": 18, "lines": [{"move_id": 81, "quantity": 2}],
                       "options": {"location_id": 12}}]


@pytest.mark.asyncio
async def test_ambiguous_lines_zero_lot_decimal(stock):
    row, drafts, run = stock
    row["moves"][0].update(tracking="lot", product_uom=[2, "kg"])
    row["move_lines"][0]["lot_id"] = [8, "L-1"]
    row["move_lines"].append({"id": 72, "move_id": [81, "A"], "quantity": 3, "lot_id": [9, "L-2"]})
    for spec in ("", "3", "dòng 71: 3", "dòng 71: 3; dòng 99: 1", "dòng 71: 3 lít; dòng 72: 0"):
        await run(f"Hoàn tất WH/OUT/00018 {spec}, không tạo backorder")
        assert not drafts
    await run("Hoàn tất WH/OUT/00018 lô L-1: 1,5 kg; dòng 72: 0, không tạo backorder")
    assert drafts[0]["lines"] == [{"id": 71, "quantity": 1.5, "lot_id": 8},
                                  {"id": 72, "quantity": 0, "lot_id": 9}]
    assert drafts[0]["options"] == {"backorder": "cancel"}


@pytest.mark.asyncio
async def test_serial_negative_and_missing(stock):
    row, drafts, run = stock
    row["moves"][0].update(tracking="serial")
    row["move_lines"][0]["lot_id"] = [8, "S-1"]
    for spec in ("", "2", "-1", "1 serial S-2"):
        await run(f"Hoàn tất WH/OUT/00018 {spec}, tạo backorder")
        assert not drafts
    await run("Hoàn tất WH/OUT/00018 1 serial S-1, tạo backorder")
    assert drafts[0]["lines"] == [{"id": 71, "quantity": 1, "lot_id": 8}]
