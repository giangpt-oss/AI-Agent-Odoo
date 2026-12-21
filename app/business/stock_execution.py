"""Resolve explicit stock quantities against the latest Gateway lookup."""
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite

from app.business.purchase_local import fold_vi


def _id(value):
    return value[0] if isinstance(value, list) and value else value


def _label(value):
    return value[1] if isinstance(value, list) and len(value) > 1 else ""


def _unit_name(name):
    name = fold_vi(name)
    return "units" if name in ("cai", "chiec", "unit", "units", "pcs", "don vi") else name


def _quantity(item, unit, meta, units):
    value = item.get("quantity")
    if type(value) not in (float, int) or not isfinite(value) or value < 0:
        raise ValueError("Cần số lượng thực tế không âm cho từng dòng.")
    qty = Decimal(str(value))
    if item.get("unit") or item.get("uom_id"):
        requested = _unit_name(item.get("unit") or "")
        if (requested and requested != _unit_name(_label(unit))) or item.get("uom_id", _id(unit)) != _id(unit):
            matches = [u for u in units if (not requested or _unit_name(u.get("name")) == requested)
                       and item.get("uom_id", u["id"]) == u["id"]]
            if len(matches) != 1:
                raise ValueError("Đơn vị không khớp với dòng hàng.")
            qty = _convert(qty, matches[0], meta)
    step = Decimal(str(meta.get("rounding") or "0.000001"))
    if qty % step:
        raise ValueError("Số lượng không đúng bước làm tròn của đơn vị.")
    return qty


def _convert(qty, source, target):
    if source == target:
        return qty
    if (not source.get("factor") or not target.get("factor") or not _id(source.get("category_id"))
            or _id(source["category_id"]) != _id(target.get("category_id"))):
        raise ValueError("Không đủ thông tin quy đổi đơn vị.")
    return qty * Decimal(str(target["factor"])) / Decimal(str(source["factor"]))


def stock_payload(row, params):
    returning = params["action"] == "return"
    if row.get("has_more_lines"):
        raise ValueError("Phiếu có quá nhiều dòng để kiểm tra đầy đủ. Vui lòng thao tác trên Odoo.")
    moves = {m["id"]: m for m in row.get("moves", []) if m.get("state") != "cancel"
             and (m.get("state") == "done") == returning}
    candidates = []
    for mid, move in moves.items():
        rows = [line for line in row.get("move_lines", []) if _id(line.get("move_id")) == mid]
        for line in ([{}] if returning else rows or [{}]):
            candidates.append((move, line))
    labels = ", ".join(
        f"{'Dòng' if line else 'Lệnh'} #{line.get('id', move['id'])} "
        f"{_label(move.get('product_id'))} {_label(line.get('lot_id'))}".strip()
        for move, line in candidates
    )
    requested = params.get("lines")
    if not isinstance(requested, list) or not requested:
        raise ValueError(f"Hãy cho biết số lượng thực tế từng dòng (kể cả 0 khi giao/nhận). {labels}")
    totals, lines, seen, serials = {}, [], set(), set()
    for item in requested:
        if not isinstance(item, dict) or set(item) - {"quantity", "id", "move_id", "lot_id", "lot", "unit", "uom_id", "product_id"}:
            raise ValueError("Dòng hàng không hợp lệ.")
        matches = [
            (m, line) for m, line in candidates
            if item.get("id", line.get("id")) == line.get("id")
            and item.get("move_id", m["id"]) == m["id"]
            and item.get("product_id", _id(m.get("product_id"))) == _id(m.get("product_id"))
            and (not item.get("lot") or fold_vi(item["lot"]) == fold_vi(_label(line.get("lot_id"))))
            and (not item.get("lot_id") or not line.get("lot_id") or item["lot_id"] == _id(line["lot_id"]))
        ]
        if len(matches) != 1:
            raise ValueError(f"Hãy chọn đúng dòng và lô/serial trên phiếu. {labels}")
        move, line = matches[0]
        mid = move["id"]
        key = ("id", line["id"]) if line else ("move_id", mid)
        if key in seen:
            raise ValueError("Một dòng được nhập nhiều lần. Hãy kiểm tra lại.")
        seen.add(key)
        unit = line.get("product_uom_id") or move.get("product_uom")
        target = move.get("uom") or {}
        meta = line.get("uom") or target
        if _id(unit) != _id(move.get("product_uom")) and not line.get("uom"):
            raise ValueError("Thiếu thông tin quy đổi đơn vị.")
        if returning and move.get("return_uom"):
            meta = move["return_uom"]
            unit = [meta["id"], meta.get("name") or meta.get("display_name") or ""]
        qty = _quantity(item, unit, meta, row.get("units", []))
        entry = {key[0]: key[1], "quantity": float(qty)}
        if returning:
            limit = move.get("returnable_quantity")
            if item.get("lot_id") or limit is None or qty <= 0 or qty > Decimal(str(limit)):
                raise ValueError("Kiểm tra số lượng còn có thể trả và lệnh hàng đã hoàn tất.")
        else:
            lot_id = item.get("lot_id") or _id(line.get("lot_id"))
            if lot_id:
                entry["lot_id"] = lot_id
            if move.get("tracking") in ("lot", "serial") and qty and not lot_id:
                raise ValueError("Hãy chọn lô/serial cho dòng hàng.")
            if move.get("tracking") == "serial" and qty:
                if qty != 1 or lot_id in serials:
                    raise ValueError("Mỗi serial chỉ được giao/nhận một lần với số lượng 1.")
                serials.add(lot_id)
            totals[mid] = totals.get(mid, 0) + _convert(qty, meta, target)
        lines.append(entry)
    if returning:
        location = params.get("location_id", _id(row.get("location_id")))
        if type(location) is not int or location <= 0:
            raise ValueError("Hãy chọn vị trí đích để trả hàng.")
        return {"lines": lines, "options": {"location_id": location}}
    if len(seen) != len(candidates):
        raise ValueError(f"Cần chốt số lượng thực tế mọi dòng, kể cả 0. {labels}")
    remaining = []
    for mid, move in moves.items():
        if move.get("product_uom_qty") is None:
            raise ValueError("Chưa xác định được nhu cầu của lệnh hàng.")
        step = Decimal(str((move.get("uom") or {}).get("rounding") or "0.000001"))
        diff = Decimal(str(move["product_uom_qty"])) - totals[mid]
        diff = (diff / step).quantize(Decimal(1), rounding=ROUND_HALF_UP) * step
        if diff > 0:
            remaining.append(f"{float(diff):g}" if len(moves) == 1 else f"#{mid} ({float(diff):g})")
    result = {"lines": lines}
    if remaining:
        choice = params.get("backorder")
        forced = {"always": "create", "never": "cancel"}.get(row.get("create_backorder"))
        if forced and choice != forced:
            rule = "luôn tạo" if forced == "create" else "không tạo"
            raise ValueError(f"Odoo quy định {rule} phiếu cho phần còn lại. Hãy xác nhận cách xử lý này.")
        if choice not in ("create", "cancel"):
            raise ValueError(f"Tạo phiếu cho {', '.join(remaining)} còn lại hay kết thúc phần còn lại?")
        result["options"] = {"backorder": choice}
    return result
