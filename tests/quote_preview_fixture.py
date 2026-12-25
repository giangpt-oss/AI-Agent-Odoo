"""Shared realistic preview_form response builder for quotation unit/integration tests."""

import hashlib
import json
from typing import Any


def make_valid_preview(
    payload: dict[str, Any] | None = None,
    *,
    default_price: float = 100_000.0,
    price_map: dict[int, float] | None = None,
    tax_rate: float = 0.08,
    currency_id: int = 23,
    currency_label: str = "VND",
    pricelist_label: str | None = None,
) -> dict[str, Any]:
    data = payload or {}
    raw_lines = data.get("lines") or []
    lines = []
    untaxed_sum = 0.0
    tax_sum = 0.0
    for idx, line in enumerate(raw_lines, 1):
        pid = line.get("product_id")
        qty = line.get("quantity")
        if line.get("price_unit") is not None:
            pu = float(line["price_unit"])
            source = "manual"
        elif price_map and pid in price_map:
            pu = float(price_map[pid])
            source = "odoo_pricelist"
        else:
            pu = float(default_price)
            source = "odoo_pricelist"
        tax_ids = list(line["tax_ids"]) if line.get("tax_ids") is not None else ([16] if tax_rate else [])
        tax_labels = [f"{int(tax_rate * 100)}%"] if tax_ids and tax_rate else []
        sub = round(pu * float(qty or 0), 2)
        ptax = round(sub * tax_rate, 2) if tax_ids else 0.0
        tot = round(sub + ptax, 2)
        untaxed_sum += sub
        tax_sum += ptax
        lines.append({
            "line_index": idx,
            "product_id": pid,
            "product": f"Product {pid}",
            "name": line.get("name") or f"Product {pid}",
            "quantity": qty,
            "uom_id": line.get("uom_id") or 1,
            "uom_name": "Cái",
            "price_unit": pu,
            "price_source": source,
            "tax_ids": tax_ids,
            "tax_labels": tax_labels,
            "price_subtotal": sub,
            "price_tax": ptax,
            "price_total": tot,
        })
    untaxed_sum = round(untaxed_sum, 2)
    tax_sum = round(tax_sum, 2)
    total_sum = round(untaxed_sum + tax_sum, 2)
    digest_body = {
        "company_id": data.get("company_id") or 1,
        "partner_id": data.get("partner_id"),
        "pricelist_id": data.get("pricelist_id"),
        "currency_id": currency_id,
        "payment_term_id": data.get("payment_term_id"),
        "validity_date": data.get("validity_date"),
        "lines": lines,
        "amount_untaxed": untaxed_sum,
        "amount_tax": tax_sum,
        "amount_total": total_sum,
    }
    digest = hashlib.sha256(
        json.dumps(digest_body, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return {
        "status": "ready",
        "pricing_incomplete": False,
        "uncomputed_lines": [],
        "company_id": data.get("company_id") or 1,
        "partner_id": data.get("partner_id"),
        "pricelist_id": data.get("pricelist_id"),
        "pricelist_label": pricelist_label,
        "currency_id": currency_id,
        "currency_label": currency_label,
        "payment_term_id": data.get("payment_term_id"),
        "validity_date": data.get("validity_date"),
        "can_edit_price_unit": True,
        "lines": lines,
        "amount_untaxed": untaxed_sum,
        "amount_tax": tax_sum,
        "amount_total": total_sum,
        "missing_fields": [],
        "preview_digest": digest,
    }
