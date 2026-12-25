"""V1.0 Beta acceptance tests for B1, B2, B3 (R01, R02, R03, R06)."""
from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_collector as collector, workflow
from app.core import config as core_config
from app.domain.gateway_context import GatewayUserContext
from app.services import natural_pipeline as np_mod
from app.services.confirmation_service import ConfirmationPreview, ConfirmationService
from app.services.conversation_history_store import ConversationHistoryStore
from tests.quote_preview_fixture import make_valid_preview


@pytest.fixture
def beta_env(tmp_path, monkeypatch):
    store = ConversationHistoryStore(str(tmp_path / "conv.db"))
    confs = ConfirmationService(tmp_path / "conf.db")
    for mod in (collector, workflow):
        monkeypatch.setattr(mod, "store", store)
        monkeypatch.setattr(mod, "confirmation_service", confs)
    settings = SimpleNamespace(ENABLE_QUOTATIONS=True, ENABLE_REPORTING=False, ENABLE_TWO_STAGE_ROUTER=False)
    monkeypatch.setattr(core_config, "get_settings", lambda: settings)
    monkeypatch.setattr(np_mod, "get_settings", lambda: settings)

    ctx = GatewayUserContext(
        user_id=10,
        tenant="https://staging.odoo.invalid",
        database="staging_test",
        odoo_uid=19,
        chat_id=77,
        telegram_user_id=10,
        telegram_binding_id="bind-beta",
        permissions={"sales.create", "sales.read"},
    )
    pipeline = np_mod.NaturalPipeline()
    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(return_value="{bad json"))

    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    bn = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh"
    hg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hậu Giang"
    bv_dn = "Bệnh viện Đa khoa Đông Nam"
    catalog = {
        "partners": [
            {"id": 11, "name": "Công ty A", "display_name": "Công ty A", "parent_id": False, "is_company": True},
            {"id": 22, "name": "Công ty B", "display_name": "Công ty B", "parent_id": False, "is_company": True},
            {"id": 60, "name": bg, "display_name": bg, "parent_id": False, "is_company": True},
            {"id": 61, "name": "Trường", "display_name": f"{bg}, Trường", "parent_id": [60, bg], "is_company": False, "email": "truong.bg@example.invalid", "phone": "0911000001", "function": "Chuyên viên"},
            {"id": 62, "name": "Lan", "display_name": f"{bg}, Lan", "parent_id": [60, bg], "is_company": False, "email": "lan.bg@example.invalid", "phone": "0911000002", "function": "Kế toán"},
            {"id": 70, "name": bn, "display_name": bn, "parent_id": False, "is_company": True},
            {"id": 71, "name": "Trường", "display_name": f"{bn}, Trường", "parent_id": [70, bn], "is_company": False, "email": "truong.bn@example.invalid"},
            {"id": 80, "name": hg, "display_name": hg, "parent_id": False, "is_company": True},
            {"id": 81, "name": "Trường", "display_name": f"{hg}, Trường", "parent_id": [80, hg], "is_company": False, "email": "truong.hg@example.invalid"},
            {"id": 90, "name": bv_dn, "display_name": bv_dn, "parent_id": False, "is_company": True},
            {"id": 91, "name": "Hoa", "display_name": f"{bv_dn}, Hoa", "parent_id": [90, bv_dn], "is_company": False, "email": "hoa.dn@example.invalid", "phone": "0988000001", "function": "Trưởng khoa"},
        ],
        "products": [
            {"id": 101, "name": "Ghế nhựa", "display_name": "Ghế nhựa"},
            {"id": 303, "name": "Bàn gỗ", "display_name": "Bàn gỗ"},
            {"id": 201, "name": "Ghế X2", "display_name": "Ghế X2"},
            {"id": 202, "name": "Ghế X200", "display_name": "Ghế X200"},
        ],
        "pricelists": [
            {"id": 1, "name": "Default", "display_name": "Default (VND)"},
        ],
        "payment_terms": [
            {"id": 4, "name": "30 ngày", "display_name": "30 ngày"},
        ],
    }

    async def fake_request(c, method, path, params=None):
        params = params or {}
        if path == "quotations/lookup":
            kind = params.get("kind")
            q = str(params.get("query") or "").strip().casefold()
            pool = catalog.get(kind, [])
            if kind == "pricelists" and ("mặc định" in q or "mac dinh" in q or "default" in q):
                hits = [r for r in pool if "default" in r["name"].casefold()]
            elif kind == "partners" and "," in q:
                org_q, contact_q = [p.strip() for p in q.split(",", 1)]
                orgs = [r for r in pool if not r.get("parent_id") and (r["name"].casefold() == org_q or org_q in r["name"].casefold())]
                if len(orgs) == 1:
                    hits = [r for r in pool if isinstance(r.get("parent_id"), list) and r["parent_id"][0] == orgs[0]["id"] and r["name"].casefold() == contact_q]
                else:
                    hits = []
            else:
                hits = [r for r in pool if q in r["name"].casefold() or q in r["display_name"].casefold()]
            return {"items": hits, "exact_match_unique": len(hits) == 1, "unique_query_match": len(hits) == 1, "company_id": 1}
        if path == "quotations/preview":
            return make_valid_preview(params.get("payload") or {}, default_price=150_000.0, price_map={303: 500_000.0}, tax_rate=0.0)
        if path == "quotations/salesperson":
            return {"id": c.odoo_uid, "name": "Sale Beta", "source": "creator"}
        if path == "quotations/optional-defaults":
            return {"company_id": 1, "items": {}}
        return {"status": "error", "message": f"Unexpected {path}"}

    monkeypatch.setattr(collector, "request", fake_request)
    monkeypatch.setattr(workflow, "request", fake_request)

    def seed(draft):
        store.clear_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)
        return store.set_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, draft, database=ctx.database)

    def get_draft():
        sess = store.get_session(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database) or {}
        return sess.get("active_draft")

    async def send(text):
        sess = store.get_session(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database) or {}
        intent = await pipeline.analyze_input(text, ctx, copy.deepcopy(sess))
        if intent.tool_name == "sales.quotation.collect":
            return await collector.collect(intent.parameters, ctx)
        if intent.tool_name == "sales.quotation.draft":
            return await workflow.edit_quote(intent.parameters, ctx)
        if intent.clarification_prompt:
            return [intent.clarification_prompt]
        if intent.reply_text:
            return [intent.reply_text]
        return [f"INTENT:{intent.intent_type.value}:{intent.tool_name}"]

    return SimpleNamespace(ctx=ctx, store=store, confs=confs, catalog=catalog, pipeline=pipeline, seed=seed, get_draft=get_draft, send=send)


def _chair_draft():
    return {
        "draft_type": "quotation", "draft_id": "beta_b1", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {
            "partner_id": 11, "pricelist_id": 1, "validity_date": "2027-01-31", "payment_term_id": 4,
            "company_id": 1,
            "lines": [{"product_id": 101, "quantity": 2, "price_unit": 200_000.0, "price_confirmed": True}],
        },
        "quotation_hints": {
            "customer_query": "Công ty A", "partner_label": "Công ty A",
            "pricelist_query": "Default", "pricelist_label": "Default (VND)",
            "payment_term_query": "30 ngày", "payment_term_label": "30 ngày",
            "product_query_1": "Ghế nhựa", "product_label_1": "Ghế nhựa",
        },
    }


def _two_line_draft():
    return {
        "draft_type": "quotation", "draft_id": "beta_b2", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {
            "partner_id": 11, "pricelist_id": 1, "validity_date": "2027-01-31", "payment_term_id": 4,
            "company_id": 1,
            "lines": [
                {"product_id": 201, "quantity": 2, "tax_ids": [16]},
                {"product_id": 202, "quantity": 4, "tax_ids": [16]},
            ],
        },
        "quotation_hints": {
            "customer_query": "Công ty A", "partner_label": "Công ty A",
            "pricelist_query": "Default", "pricelist_label": "Default (VND)",
            "payment_term_query": "30 ngày", "payment_term_label": "30 ngày",
            "product_query_1": "Ghế X2", "product_label_1": "Ghế X2",
            "product_query_2": "Ghế X200", "product_label_2": "Ghế X200",
        },
    }


# ---------------------------------------------------------------------------
# B1 (R01): Add and edit in same message keeps BOTH lines & manual price
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("msg", [
    "thêm 3 Bàn gỗ, chỉnh Ghế nhựa thành 5 cái",
    "chỉnh Ghế nhựa thành 5 cái, thêm 3 Bàn gỗ",
    "thêm 3 Bàn gỗ, lấy 5 Ghế nhựa",
])
async def test_b1_add_and_edit_same_turn_keeps_both_lines(beta_env, msg):
    beta_env.seed(_chair_draft())
    await beta_env.send(msg)
    lines = beta_env.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 2
    by_pid = {ln["product_id"]: ln for ln in lines}
    assert by_pid[101]["quantity"] == 5
    assert by_pid[101]["price_unit"] == 200_000.0
    assert by_pid[303]["quantity"] == 3
    assert "price_unit" not in by_pid[303]


# ---------------------------------------------------------------------------
# B2 (R02 & R03): Target right product; never pick last-looked-up product
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("followup", ["số lượng 5", "không thuế"])
async def test_b2_r02_multi_product_creation_asks_which_line(beta_env, followup):
    await collector.collect({
        "action": "start",
        "customer_query": "Công ty A",
        "pricelist_query": "Default",
        "payment_term_query": "30 ngày",
        "validity_date": "2027-01-31",
        "line_updates": [
            {"line_index": 1, "product_query": "Ghế X2", "quantity": 2},
            {"line_index": 2, "product_query": "Ghế X200", "quantity": 4},
        ],
    }, beta_env.ctx)
    d_before = beta_env.get_draft()
    assert len(d_before["quotation_data"]["lines"]) == 2
    assert not d_before["quotation_hints"].get("last_referenced")
    await beta_env.send(followup)
    d_after = beta_env.get_draft()
    assert d_after["quotation_data"]["lines"][0]["quantity"] == 2
    assert d_after["quotation_data"]["lines"][1]["quantity"] == 4
    assert d_after["quotation_data"]["lines"][0].get("tax_ids") is None
    assert d_after["quotation_data"]["lines"][1].get("tax_ids") is None


@pytest.mark.asyncio
async def test_b2_r03_doi_so_luong_dong_2_thanh_5_and_multi_line_edits(beta_env):
    beta_env.seed(_two_line_draft())
    await beta_env.send("đổi số lượng dòng 2 thành 5")
    lines = beta_env.get_draft()["quotation_data"]["lines"]
    assert lines[0]["product_id"] == 201 and lines[0]["quantity"] == 2
    assert lines[1]["product_id"] == 202 and lines[1]["quantity"] == 5

    beta_env.seed(_two_line_draft())
    await beta_env.send("dòng 2 giá 150k, dòng 1 lấy 3 cái")
    lines2 = beta_env.get_draft()["quotation_data"]["lines"]
    assert lines2[0]["product_id"] == 201 and lines2[0]["quantity"] == 3
    assert lines2[1]["product_id"] == 202 and lines2[1]["quantity"] == 4
    assert lines2[1]["price_unit"] == 150_000.0


# ---------------------------------------------------------------------------
# B3 (R06): Failed customer switch keeps A, locks confirm, until B or keep A
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_b3_failed_customer_switch_locks_confirm_until_b(beta_env):
    beta_env.seed(_chair_draft())
    msgs_fail = await beta_env.send("đổi khách hàng thành Công ty XYZ")
    assert "không tìm thấy" in str(msgs_fail[0]).lower()
    assert beta_env.get_draft()["quotation_data"]["partner_id"] == 11
    assert beta_env.get_draft()["quotation_hints"].get("pending_customer_change")

    msgs_qty = await beta_env.send("số lượng 5")
    assert beta_env.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5
    assert beta_env.get_draft()["quotation_data"]["partner_id"] == 11
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs_qty)

    msgs_show = await beta_env.send("xem báo giá")
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs_show)

    msgs_b = await beta_env.send("đổi khách hàng thành Công ty B")
    assert beta_env.get_draft()["quotation_data"]["partner_id"] == 22
    assert not beta_env.get_draft()["quotation_hints"].get("pending_customer_change")
    assert any(isinstance(m, ConfirmationPreview) for m in msgs_b)


@pytest.mark.asyncio
async def test_b3_failed_customer_switch_then_keep_old_a(beta_env):
    beta_env.seed(_chair_draft())
    await beta_env.send("đổi khách hàng thành Công ty XYZ")
    assert beta_env.get_draft()["quotation_hints"].get("pending_customer_change")
    msgs_blocked = await workflow.prepare(beta_env.ctx)
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs_blocked)

    msgs_keep = await beta_env.send("giữ khách hàng cũ")
    assert beta_env.get_draft()["quotation_data"]["partner_id"] == 11
    assert not beta_env.get_draft()["quotation_hints"].get("pending_customer_change")
    assert any(isinstance(m, ConfirmationPreview) for m in msgs_keep)


# ---------------------------------------------------------------------------
# B3a / B3b / B3c: Org + child contact parsing, disambiguation & safety
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("org,contact,expected_id,phrase", [
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", "Trường", 61, "{org}, {contact}"),
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", "Trường", 61, "Khách hàng là: {org}, {contact}"),
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", "Trường", 61, "Khách hàng: {org}, {contact}"),
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", "Trường", 61, "Tạo báo giá cho {org}, {contact}"),
    ("Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang", "Trường", 61, "Đổi khách hàng thành {org}, {contact}"),
    ("Bệnh viện Đa khoa Đông Nam", "Hoa", 91, "Đổi khách hàng thành {org}, {contact}"),
    ("Bệnh viện Đa khoa Đông Nam", "Hoa", 91, "Khách hàng: {org}, {contact}"),
])
async def test_b3a_b3b_customer_org_and_contact_phrasings(beta_env, org, contact, expected_id, phrase):
    full = f"{org}, {contact}"
    text = phrase.format(org=org, contact=contact)
    if phrase.startswith("{org}"):
        beta_env.seed({
            "draft_type": "quotation", "draft_id": "beta_b3a_ask", "version": 1, "content": "Báo giá nháp",
            "quotation_data": {"lines": []}, "quotation_hints": {},
        })
        beta_env.store.append_turn(
            beta_env.ctx.tenant, beta_env.ctx.user_id, beta_env.ctx.chat_id,
            beta_env.ctx.telegram_binding_id, "assistant", "Tên khách hàng là gì?",
            database=beta_env.ctx.database,
        )
    elif phrase.startswith("Đổi khách hàng"):
        beta_env.seed(_chair_draft())
    else:
        beta_env.seed({
            "draft_type": "quotation", "draft_id": "beta_b3a_new", "version": 1, "content": "Báo giá nháp",
            "quotation_data": {"lines": []}, "quotation_hints": {},
        })
    await beta_env.send(text)
    d = beta_env.get_draft()
    assert d["quotation_data"]["partner_id"] == expected_id
    assert d["quotation_hints"]["partner_label"] == full


@pytest.mark.asyncio
async def test_b3a_trailing_quantity_splits_without_dropping_contact(beta_env):
    bg_truong = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường"
    beta_env.seed(_chair_draft())
    msgs = await beta_env.send(f"Đổi khách hàng thành {bg_truong}, số lượng 5")
    d = beta_env.get_draft()
    assert d["quotation_data"]["partner_id"] == 61
    assert d["quotation_hints"]["partner_label"] == bg_truong
    assert d["quotation_data"]["lines"][0]["quantity"] == 5
    assert any(isinstance(m, ConfirmationPreview) for m in msgs)


@pytest.mark.asyncio
async def test_b3a_llm_truncates_contact_still_keeps_full_org_and_contact(beta_env, monkeypatch):
    import json
    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    full = f"{bg}, Trường"
    monkeypatch.setattr(
        beta_env.pipeline,
        "_call_gemini_raw",
        AsyncMock(return_value=json.dumps({"action": "start", "customer_query": bg})),
    )
    await beta_env.send(f"Tạo báo giá cho {full}")
    d = beta_env.get_draft()
    assert d["quotation_data"]["partner_id"] == 61
    assert d["quotation_hints"]["partner_label"] == full


@pytest.mark.asyncio
async def test_b3c_duplicate_contacts_ask_with_metadata_and_no_other_province(beta_env):
    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    beta_env.catalog["partners"].append({
        "id": 64, "name": "Trường", "display_name": f"{bg}, Trường",
        "parent_id": [60, bg], "is_company": False,
        "email": "truong.kt@example.invalid", "phone": "0911000004", "function": "Phó phòng",
    })
    beta_env.seed(_chair_draft())
    msgs = await beta_env.send(f"Đổi khách hàng thành {bg}, Trường")
    text = str(msgs[0])
    assert "truong.bg@example.invalid" in text and "truong.kt@example.invalid" in text
    assert "Bắc Ninh" not in text and "Hậu Giang" not in text
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)
    assert beta_env.get_draft()["quotation_hints"]["selection"]["ids"] == [61, 64]

    msgs2 = await beta_env.send("2")
    assert beta_env.get_draft()["quotation_data"]["partner_id"] == 64
    assert any(isinstance(m, ConfirmationPreview) for m in msgs2)


@pytest.mark.asyncio
async def test_b3c_missing_contact_locks_confirmation_and_keeps_customer_a(beta_env):
    bg = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
    beta_env.seed(_chair_draft())
    msgs = await beta_env.send(f"Đổi khách hàng thành {bg}, Minh")
    assert "không tìm thấy" in str(msgs[0]).lower()
    assert "Bắc Ninh" not in str(msgs[0]) and "Hậu Giang" not in str(msgs[0])
    d = beta_env.get_draft()
    assert d["quotation_data"]["partner_id"] == 11
    assert d["quotation_hints"].get("pending_customer_change")
    msgs_blocked = await workflow.prepare(beta_env.ctx)
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs_blocked)
