"""Permanent regression suite for all 43 BG conversations (BG-01..BG-43) and 18 quotation scenarios.

Runs through the real NaturalPipeline -> quote_collector -> workflow -> ConfirmationService path
with hostile/invalid LLM output by default (plus timeout in BG-42 and valid line-2 JSON in BG-43)
to guarantee deterministic safety against lost lines, wrong prices, wrong targets, and premature confirms.
"""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_collector as collector, workflow
from app.core import config as core_config
from app.domain.gateway_context import GatewayUserContext
from app.services import natural_pipeline as np_mod
from app.services.confirmation_service import ConfirmationPreview, ConfirmationService, InlineButtonsMessage
from app.services.conversation_history_store import ConversationHistoryStore
from tests.quote_preview_fixture import make_valid_preview


@pytest.fixture
def qenv(tmp_path, monkeypatch):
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
        telegram_binding_id="bind-bg43",
        permissions={"sales.create", "sales.read"},
    )
    pipeline = np_mod.NaturalPipeline()
    state = {
        "partners": [],
        "products": [
            {"id": 101, "name": "Ghế nhựa", "display_name": "Ghế nhựa"},
            {"id": 201, "name": "Ghế X2", "display_name": "Ghế X2"},
            {"id": 202, "name": "Ghế X200", "display_name": "Ghế X200"},
        ],
        "pricelists": [
            {"id": 1, "name": "Default", "display_name": "Default (VND)"},
            {"id": 3, "name": "Giá cho KH thương mại", "display_name": "Giá cho KH thương mại (VND)"},
        ],
        "payment_terms": [
            {"id": 1, "name": "Thanh toán ngay", "display_name": "Thanh toán ngay"},
            {"id": 4, "name": "30 ngày", "display_name": "30 ngày"},
        ],
        "llm_mode": "invalid",  # invalid | timeout | valid_line2
    }

    async def fake_llm(prompt, *a, **kw):
        if state["llm_mode"] == "timeout":
            raise asyncio.TimeoutError("LLM timed out")
        if state["llm_mode"] == "valid_line2":
            return json.dumps({
                "action": "update",
                "line_updates": [
                    {"line_index": 2, "product_query": "Bàn gỗ", "quantity": 3},
                ],
            })
        return "{not valid json"

    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(side_effect=fake_llm))

    async def fake_request(c, method, path, params=None):
        params = params or {}
        if path == "quotations/lookup":
            kind = params.get("kind")
            q = str(params.get("query") or "").strip().casefold()
            pool = state.get(kind, [])
            if kind == "pricelists" and ("mặc định" in q or "mac dinh" in q or "default" in q):
                hits = [r for r in pool if "default" in r["name"].casefold()]
            elif kind == "pricelists" and ("thương mại" in q or "thuong mai" in q):
                hits = [r for r in pool if "thương mại" in r["name"].casefold()]
            else:
                hits = [r for r in pool if q in r["name"].casefold() or q in r["display_name"].casefold()]
            return {"items": hits, "exact_match_unique": len(hits) == 1, "unique_query_match": len(hits) == 1, "company_id": 1}
        if path == "quotations/preview":
            return make_valid_preview(params.get("payload") or {}, default_price=150_000.0, tax_rate=0.08)
        if path == "quotations/salesperson":
            return {"id": c.odoo_uid, "name": "Sale E2E", "source": "creator"}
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

    return SimpleNamespace(ctx=ctx, store=store, confs=confs, state=state, seed=seed, get_draft=get_draft, send=send)


def _group_a_draft():
    return {
        "draft_type": "quotation", "draft_id": "bg_a", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {
            "partner_id": 11, "pricelist_id": 1, "validity_date": "2026-12-23", "payment_term_id": 4,
            "company_id": 1,
            "lines": [{"product_id": 101, "quantity": 2, "price_unit": 200_000.0, "price_confirmed": True}],
        },
        "quotation_hints": {
            "customer_query": "Khách hiện tại", "partner_label": "Khách hiện tại",
            "pricelist_query": "Mặc định", "pricelist_label": "Default (VND)",
            "payment_term_query": "30 ngày", "payment_term_label": "30 ngày",
            "product_query_1": "Ghế nhựa", "product_label_1": "Ghế nhựa",
        },
    }


def _group_b_draft():
    return {
        "draft_type": "quotation", "draft_id": "bg_b", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {
            "partner_id": 11, "pricelist_id": 1, "validity_date": "2026-12-23", "payment_term_id": 4,
            "company_id": 1,
            "lines": [
                {"product_id": 201, "quantity": 2, "tax_ids": [16]},
                {"product_id": 202, "quantity": 4, "tax_ids": [16]},
            ],
        },
        "quotation_hints": {
            "customer_query": "Khách hiện tại", "partner_label": "Khách hiện tại",
            "pricelist_query": "Mặc định", "pricelist_label": "Default (VND)",
            "payment_term_query": "30 ngày", "payment_term_label": "30 ngày",
            "product_query_1": "Ghế X2", "product_label_1": "Ghế X2",
            "product_query_2": "Ghế X200", "product_label_2": "Ghế X200",
        },
    }


def _with_group_c_catalog(state):
    state["partners"].append({"id": 55, "name": "Công ty ABC", "display_name": "Công ty ABC"})
    state["products"].append({"id": 303, "name": "Bàn gỗ", "display_name": "Bàn gỗ"})


# ---------------------------------------------------------------------------
# Group A: BG-01 .. BG-17
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_bg01_payment_term_change(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("đổi điều khoản thanh toán thành Thanh toán ngay")
    assert qenv.get_draft()["quotation_data"]["payment_term_id"] == 1


@pytest.mark.asyncio
async def test_bg02_valid_expiry_date(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("ngày hết hạn 31/12/2026")
    assert qenv.get_draft()["quotation_data"]["validity_date"] == "2026-12-31"


@pytest.mark.asyncio
async def test_bg03_invalid_calendar_date_keeps_old(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("ngày hết hạn 31/02/2027")
    assert qenv.get_draft()["quotation_data"]["validity_date"] == "2026-12-23"
    assert "không hợp lệ" in str(msgs[0]).lower()


@pytest.mark.asyncio
async def test_bg04_no_tax_then_price_and_qty(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("không thuế")
    await qenv.send("giá 150k, lấy 5 cái")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["tax_ids"] == []
    assert line["price_unit"] == 150_000.0
    assert line["quantity"] == 5


@pytest.mark.asyncio
async def test_bg05_price_qty_no_tax_same_turn(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 150k, lấy 5 cái, không thuế")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["tax_ids"] == []
    assert line["price_unit"] == 150_000.0
    assert line["quantity"] == 5


@pytest.mark.asyncio
async def test_bg06_same_pricelist_keeps_manual_price(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("bảng giá mặc định")
    assert qenv.get_draft()["quotation_data"]["pricelist_id"] == 1
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 200_000.0


@pytest.mark.asyncio
async def test_bg07_switch_pricelist_then_back_clears_manual_price(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("bảng giá thương mại")
    assert qenv.get_draft()["quotation_data"]["pricelist_id"] == 3
    assert "price_unit" not in qenv.get_draft()["quotation_data"]["lines"][0]
    await qenv.send("bảng giá mặc định")
    assert qenv.get_draft()["quotation_data"]["pricelist_id"] == 1


@pytest.mark.asyncio
async def test_bg08_delete_last_line_blocks_confirm(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("xóa dòng 1")
    assert qenv.get_draft()["quotation_data"]["lines"] == []
    msgs = await qenv.send("xem báo giá")
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)


@pytest.mark.asyncio
async def test_bg09_new_quote_resets_draft(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("tạo báo giá mới")
    d = qenv.get_draft()
    assert d["quotation_data"].get("partner_id") is None
    msgs = await qenv.send("xem báo giá")
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)


@pytest.mark.asyncio
async def test_bg10_cancel_quote_clears_draft(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("hủy báo giá")
    msgs = await qenv.send("xem báo giá")
    assert qenv.get_draft() is None
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)


@pytest.mark.asyncio
async def test_bg11_missing_customer_preserves_old(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("đổi khách hàng thành Công ty XYZ")
    assert qenv.get_draft()["quotation_data"]["partner_id"] == 11
    assert "không tìm thấy" in str(msgs[0]).lower()


@pytest.mark.asyncio
async def test_bg12_missing_product_preserves_old(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("đổi sản phẩm thành Bàn gỗ")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["product_id"] == 101
    assert line["price_unit"] == 200_000.0
    assert "không tìm thấy" in str(msgs[0]).lower()


@pytest.mark.asyncio
async def test_bg13_conflicting_prices_lock_confirm(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("giá 150k, giá 160k")
    assert "150" in str(msgs[0]) and "160" in str(msgs[0])
    assert qenv.get_draft()["quotation_hints"].get("pending_price_input")
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 200_000.0


@pytest.mark.asyncio
async def test_bg14_negated_price_change_keeps_old(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("không đổi giá 150k nhé")
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 200_000.0


@pytest.mark.asyncio
async def test_bg15_price_with_zero_qty_then_valid_qty(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 150k, lấy 0 cái")
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 150_000.0
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 2
    await qenv.send("5")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["price_unit"] == 150_000.0
    assert line["quantity"] == 5


@pytest.mark.asyncio
async def test_bg16_price_with_decimal_qty_then_valid_qty(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 150k, lấy 2,5 cái")
    await qenv.send("số lượng 3")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["price_unit"] == 150_000.0
    assert line["quantity"] == 3


@pytest.mark.asyncio
async def test_bg17_qty_5_with_zero_price_then_retry_160k(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("đổi thành 5 cái, đơn giá 0 đồng")
    assert isinstance(msgs[0], InlineButtonsMessage)
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5
    await qenv.send("nhập lại giá")
    await qenv.send("160k")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["quantity"] == 5
    assert line["price_unit"] == 160_000.0


# ---------------------------------------------------------------------------
# Group B: BG-18 .. BG-28 (coreference on X2 vs X200)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("followup", [
    "chỉnh số lượng thành 5",
    "à chỉnh số lượng thành 5 luôn nhé",
    "lấy 5 cái",
    "số lượng 5",
    "X200 lấy 5 cái",
    "dòng 2 lấy 5 cái",
])
async def test_bg18_to_21_27_28_followup_qty_targets_x200(qenv, followup):
    qenv.seed(_group_b_draft())
    await qenv.send("X200 giá 150k")
    await qenv.send(followup)
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 2
    assert lines[0]["product_id"] == 201 and lines[0]["quantity"] == 2
    assert lines[1]["product_id"] == 202 and lines[1]["quantity"] == 5
    assert lines[1]["price_unit"] == 150_000.0


@pytest.mark.asyncio
async def test_bg22_followup_no_tax_targets_x200(qenv):
    qenv.seed(_group_b_draft())
    await qenv.send("X200 giá 150k")
    await qenv.send("không thuế")
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert lines[0]["tax_ids"] == [16]
    assert lines[1]["tax_ids"] == []


@pytest.mark.asyncio
async def test_bg23_followup_price_targets_x200(qenv):
    qenv.seed(_group_b_draft())
    await qenv.send("X200 giá 150k")
    await qenv.send("giá 160k")
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert lines[0].get("price_unit") is None
    assert lines[1]["price_unit"] == 160_000.0


@pytest.mark.asyncio
@pytest.mark.parametrize("del_cmd", ["xóa dòng 2", "bỏ X200", "xóa sản phẩm Ghế X200"])
async def test_bg24_to_26_delete_x200_keeps_x2(qenv, del_cmd):
    qenv.seed(_group_b_draft())
    await qenv.send("X200 giá 150k")
    await qenv.send(del_cmd)
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 1
    assert lines[0]["product_id"] == 201
    assert lines[0]["quantity"] == 2


# ---------------------------------------------------------------------------
# Group C & D: BG-29 .. BG-43
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("msg", ["đổi khách hàng thành Công ty ABC", "Khách hàng: Công ty ABC"])
async def test_bg29_30_change_customer_abc(qenv, msg):
    _with_group_c_catalog(qenv.state)
    qenv.seed(_group_a_draft())
    await qenv.send(msg)
    assert qenv.get_draft()["quotation_data"]["partner_id"] == 55


@pytest.mark.asyncio
@pytest.mark.parametrize("msg", ["Sản phẩm: Bàn gỗ", "đổi Ghế nhựa thành Bàn gỗ"])
async def test_bg31_32_replace_product_ban_go(qenv, msg):
    _with_group_c_catalog(qenv.state)
    qenv.seed(_group_a_draft())
    await qenv.send(msg)
    assert qenv.get_draft()["quotation_data"]["lines"][0]["product_id"] == 303


@pytest.mark.asyncio
@pytest.mark.parametrize("msg,llm_mode", [
    ("thêm 3 Bàn gỗ", "invalid"),
    ("Thêm sản phẩm Bàn gỗ số lượng 3", "invalid"),
    ("thêm 3 Bàn gỗ", "invalid"),
    ("thêm 3 bàn gỗ nữa", "invalid"),
    ("thêm 3 Bàn gỗ", "timeout"),
    ("thêm 3 Bàn gỗ", "valid_line2"),
])
async def test_bg33_34_38_40_42_43_add_ban_go_keeps_ghe_nhua(qenv, msg, llm_mode):
    _with_group_c_catalog(qenv.state)
    qenv.state["llm_mode"] = llm_mode
    qenv.seed(_group_a_draft())
    await qenv.send(msg)
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 2
    assert lines[0]["product_id"] == 101 and lines[0]["quantity"] == 2
    assert lines[1]["product_id"] == 303 and lines[1]["quantity"] == 3


@pytest.mark.asyncio
async def test_bg35_36_37_combined_header_and_line_edits(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("Ngày hết hạn 31/12/2026, số lượng 5")
    assert qenv.get_draft()["quotation_data"]["validity_date"] == "2026-12-31"
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5
    await qenv.send("số lượng 5, thanh toán ngay")
    assert qenv.get_draft()["quotation_data"]["payment_term_id"] == 1
    await qenv.send("thanh toán ngay, giá 160k")
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 160_000.0


@pytest.mark.asyncio
async def test_bg39_add_same_product_increments_qty(qenv):
    _with_group_c_catalog(qenv.state)
    qenv.seed(_group_a_draft())
    await qenv.send("thêm 3 Ghế nhựa")
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 1
    assert lines[0]["product_id"] == 101
    assert lines[0]["quantity"] == 5


@pytest.mark.asyncio
async def test_bg41_add_ban_go_with_price_keeps_ghe_nhua(qenv):
    _with_group_c_catalog(qenv.state)
    qenv.seed(_group_a_draft())
    await qenv.send("thêm 3 Bàn gỗ, giá 150k")
    lines = qenv.get_draft()["quotation_data"]["lines"]
    assert len(lines) == 2
    assert lines[0]["product_id"] == 101 and lines[0]["quantity"] == 2
    assert lines[1]["product_id"] == 303 and lines[1]["quantity"] == 3 and lines[1]["price_unit"] == 150_000.0


# ---------------------------------------------------------------------------
# Extra critical audit probes (Situations 3, 4, 5)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_situation3_cho_em_150_nghin_chiec_after_retry(qenv):
    qenv.seed(_group_a_draft())
    msgs = await qenv.send("đơn giá 0 đồng")
    assert isinstance(msgs[0], InlineButtonsMessage)
    await qenv.send("nhập lại giá")
    await qenv.send("cho em 150 nghìn/chiếc ạ")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["product_id"] == 101
    assert line["quantity"] == 2
    assert line["price_unit"] == 150_000.0


@pytest.mark.asyncio
async def test_situation4_decimal_qty_then_new_price_and_qty(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 150k, số lượng 1,5")
    await qenv.send("giá 160k, lấy 5 cái")
    line = qenv.get_draft()["quotation_data"]["lines"][0]
    assert line["quantity"] == 5
    assert line["price_unit"] == 160_000.0


@pytest.mark.asyncio
async def test_situation4_ambiguous_price_then_qty_keeps_lock_then_keep_old(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 150k hay 160k?")
    msgs = await qenv.send("số lượng 5")
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5
    assert qenv.get_draft()["quotation_hints"].get("pending_price_input")
    msgs2 = await qenv.send("thôi giữ nguyên")
    assert any(isinstance(m, ConfirmationPreview) for m in msgs2)
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 200_000.0
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5


@pytest.mark.asyncio
async def test_situation5_two_zero_price_lines_confirmed_separately(qenv):
    qenv.seed(_group_b_draft())
    msgs1 = await qenv.send("X2 giá 0 đồng, X200 giá 0 đồng")
    assert isinstance(msgs1[0], InlineButtonsMessage)
    tok1 = msgs1[0].inline_keyboard[0][0]["callback_data"].split(":", 1)[1]
    msgs2 = await collector.collect({"action": "zero_price_confirm", "zero_price_token": tok1}, qenv.ctx)
    assert isinstance(msgs2[0], InlineButtonsMessage)
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs2)
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 0.0
    assert "price_unit" not in qenv.get_draft()["quotation_data"]["lines"][1]
    tok2 = msgs2[0].inline_keyboard[0][0]["callback_data"].split(":", 1)[1]
    msgs3 = await collector.collect({"action": "zero_price_confirm", "zero_price_token": tok2}, qenv.ctx)
    assert any(isinstance(m, ConfirmationPreview) for m in msgs3)
    assert qenv.get_draft()["quotation_data"]["lines"][1]["price_unit"] == 0.0


@pytest.mark.asyncio
async def test_situation5_zero_price_overridden_by_150k_clears_prompt(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("đơn giá 0 đồng")
    msgs = await qenv.send("giá 150k")
    assert qenv.get_draft()["quotation_data"]["lines"][0]["price_unit"] == 150_000.0
    assert not qenv.get_draft()["quotation_hints"].get("pending_zero_price")
    assert not qenv.get_draft()["quotation_hints"].get("pending_zero_prices")
    assert any(isinstance(m, ConfirmationPreview) for m in msgs)


@pytest.mark.asyncio
async def test_situation4_zero_price_with_bad_qty_then_valid_qty_asks_zero_again(qenv):
    qenv.seed(_group_a_draft())
    await qenv.send("giá 0 đồng, số lượng 1,5")
    msgs = await qenv.send("5")
    assert isinstance(msgs[0], InlineButtonsMessage)
    assert "5" in str(msgs[0])
    assert qenv.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5
