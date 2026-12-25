"""Resolve purchases from scoped, ordered, short-lived result pages, never chat prose."""
import re
import time

_ORDINALS = ("nhat", "hai", "ba", "tu", "nam", "sau", "bay", "tam", "chin", "muoi")
_ORDINAL = re.compile(r"\b(?:thu|so|muc)\s+(\d+|" + "|".join(_ORDINALS) + r")\b")
_TTL = 900


def remember_purchases(store, context, chat_id, items):
    args = (context.tenant, context.user_id, chat_id, context.telegram_binding_id)
    category = "purchase_results"
    now = time.time()
    key = getattr(context, "request_id", None)
    pages = store.get_last_read_data(*args, category, database=context.database)
    pages = [p for p in pages if p.get("expires_at", 0) > now and p.get("key") != key]
    records = [{k: row.get(k) for k in ("id", "name", "company_id", "state", "write_date")} for row in items]
    page = {"key": key, "records": records, "expires_at": now + _TTL}
    store.set_last_read_data(*args, category, [page, *pages[:9]], database=context.database, owner_key=context.owner_key)


def resolve_reference(folded, names, last_read, session, owner_key):
    """Intersect all explicit references. An empty result must stop preview preparation."""
    session = session or {}
    replied = session.get("reply_to_message_id") is not None
    key = session.get("reply_to_result_key")
    ordinals = _ORDINAL.findall(folded)
    if len(names) > 1 or len(ordinals) > 1 or (replied and not key):
        return {}
    if names and not ordinals and not replied:
        return {"purchase_name": names[0].upper()}
    pages = last_read.get("purchase_results") or []
    page = next((p for p in pages if not replied or p.get("key") == key), None)
    now = time.time()
    if not page and not replied and not ordinals:
        result = last_read.get("business_action_result") or {}
        record = (result.get("result") or result).get("record") or {}
        if not session and re.fullmatch(r"PO?\d{3,}", str(record.get("name")), re.I):
            return {"purchase_name": record["name"].upper()}
        page = {"records": [record], "expires_at": result.get("_fetched_at", 0) + _TTL,
                "_owner_key": result.get("_owner_key")}
    if not page or page.get("expires_at", 0) <= now or not owner_key or page.get("_owner_key") != owner_key:
        return {}
    records = page["records"]
    if ordinals:
        label = ordinals[0]
        index = int(label) if label.isdigit() and len(label) < 5 else _ORDINALS.index(label) + 1 if label in _ORDINALS else 0
        if not 1 <= index <= len(records):
            return {}
        records = [records[index - 1]]
    if names:
        records = [r for r in records if str(r.get("name")).upper() == names[0].upper()]
    if len(records) != 1:
        return {}
    row = records[0]
    name = str(row.get("name") or "").upper()
    company = row.get("company_id")
    if not re.fullmatch(r"PO?\d{3,}", name) or not row.get("id") or not company or not row.get("write_date"):
        return {}
    return {"purchase_name": name, "target_id": row["id"], "company_id": company[0] if isinstance(company, list) else company,
            "expected_revision": row["write_date"], "expected_state": row.get("state")}
