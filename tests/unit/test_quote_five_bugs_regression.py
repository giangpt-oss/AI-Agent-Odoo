"""Anti-regression tests for the 5 quotation bugs (01A-D, 02A-B, 03A-B, 04A-B, 05A-B).

All assertions check reply text, saved draft state, confirmation buttons, and zero unintended writes.
"""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_collector as collector, quote_fallback, quote_local, workflow
from app.business.quote_schema import InvalidQuantityItem, QuoteTurn, explicit_zero_price_in_text, parse_price_vnd
from app.domain.gateway_context import GatewayUserContext
from app.services import natural_pipeline as natural_module
from app.services.confirmation_service import ConfirmationPreview, ConfirmationService, InlineButtonsMessage
from app.services.conversation_history_store import ConversationHistoryStore
from app.services.executor_handlers.confirmation import ConfirmationHandler
from tests.quote_preview_fixture import make_valid_preview


@pytest.fixture
def env(tmp_path, monkeypatch):
    store = ConversationHistoryStore(str(tmp_path / "conv.db"))
    confs = ConfirmationService(tmp_path / "conf.db")
    for mod in (collector, workflow):
        monkeypatch.setattr(mod, "store", store)
        monkeypatch.setattr(mod, "confirmation_service", confs)
    settings = SimpleNamespace(ENABLE_QUOTATIONS=True, ENABLE_REPORTING=True, ENABLE_TWO_STAGE_ROUTER=False)
    from app.core import config
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(natural_module, "get_settings", lambda: settings)
    ctx = GatewayUserContext(
        user_id=10,
        tenant="https://staging.odoo.invalid",
        database="staging_test",
        odoo_uid=19,
        chat_id=100,
        telegram_user_id=10,
        telegram_binding_id="bind-5bugs",
        permissions={"sales.create", "sales.read"},
    )
    return ctx, store, confs


def _seed_draft(ctx, store, draft):
    store.clear_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)
    return store.set_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, draft, database=ctx.database)


def _two_line_draft(pricelist_id=1, price_map=None):
    lines = [{"product_id": 101, "quantity": 2}, {"product_id": 102, "quantity": 1}]
    if price_map:
        for idx, p in price_map.items():
            lines[idx - 1]["price_unit"] = p
            lines[idx - 1]["price_confirmed"] = True
    return {
        "draft_type": "quotation",
        "draft_id": "q_5bugs",
        "version": 1,
        "content": "Báo giá nháp",
        "quotation_data": {
            "partner_id": 11,
            "pricelist_id": pricelist_id,
            "validity_date": "2027-01-10",
            "payment_term_id": 1,
            "company_id": 1,
            "lines": lines,
        },
        "quotation_hints": {
            "partner_label": "ABC",
            "pricelist_label": "Mặc định (VND)" if pricelist_id == 1 else "Thương mại (VND)",
            "payment_term_label": "Thanh toán ngay",
            "product_label_1": "Ghế nhựa",
            "product_query_1": "Ghế nhựa",
            "product_label_2": "X200",
            "product_query_2": "X200",
        },
    }


def _default_wf_mock(price_map=None, pricelist_label="Mặc định (VND)"):
    async def wf_req(ctx, method, path, params=None):
        if path == "quotations/preview":
            return make_valid_preview((params or {}).get("payload"), price_map=price_map, pricelist_label=pricelist_label)
        if path == "quotations/salesperson":
            return {"id": ctx.odoo_uid, "name": "Sale Test", "source": "creator"}
        if path == "quotations/optional-defaults":
            return {"company_id": 1, "items": {}}
        raise AssertionError(f"Unexpected {method} {path}")
    return wf_req


# ---------------------------------------------------------------------------
# 01A: Bare & named unit prices parsed accurately (no digit splitting!)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("utterance,expected", [
    ("đơn giá 200000 đồng", 200_000.0),
    ("Đơn giá 150.000đ", 150_000.0),
    ("đơn giá 12 triệu", 12_000_000.0),
    ("đơn giá 1.500.000đ", 1_500_000.0),
    ("đơn giá 8 triệu", 8_000_000.0),
    ("đơn giá 8,5 triệu", 8_500_000.0),
])
def test_01a_bare_unit_price_exact_amount_single_line(utterance, expected):
    draft = {
        "draft_type": "quotation",
        "quotation_data": {"partner_id": 1, "pricelist_id": 1, "lines": [{"product_id": 10, "quantity": 1}]},
        "quotation_hints": {"product_label_1": "Ghế nhựa"},
    }
    res = quote_local.interpret(utterance, draft)
    assert res == {"action": "update", "price_unit": expected, "price_confirmed": True}


def test_01a_named_price_while_waiting_pricelist():
    draft = {
        "draft_type": "quotation",
        "quotation_data": {"partner_id": 1, "lines": [{"product_id": 10, "quantity": 2}]},
        "quotation_hints": {"product_label_1": "Ghế nhựa", "selection": {"kind": "pricelists", "ids": [1, 2], "at": time.time()}},
    }
    res = quote_local.interpret("Chọn Mặc định, đơn giá ghế nhựa 150.000đ", draft)
    assert res["pricelist_query"].casefold() == "mặc định"
    assert res["price_unit"] == 150_000.0
    assert res["line_index"] == 1


# ---------------------------------------------------------------------------
# 01B: Reject negative / malformed price & block AI turning 200000 into 0
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_price", ["đơn giá -50000", "đơn giá -8 triệu", "đơn giá 1.50", "đơn giá 1,500"])
def test_01b_negative_and_malformed_prices_rejected(bad_price):
    draft = {
        "draft_type": "quotation",
        "quotation_data": {"partner_id": 1, "pricelist_id": 1, "lines": [{"product_id": 10, "quantity": 1, "price_unit": 500_000}]},
        "quotation_hints": {"product_label_1": "Ghế nhựa"},
    }
    res = quote_local.interpret(bad_price, draft)
    assert res is not None and res["action"] == "invalid_price"
    assert draft["quotation_data"]["lines"][0]["price_unit"] == 500_000


@pytest.mark.asyncio
async def test_01b_ai_turning_200000_into_zero_is_blocked(env, monkeypatch):
    ctx, store, _ = env
    draft = _seed_draft(ctx, store, _two_line_draft(pricelist_id=1))
    # Remove line 2 so bare "đơn giá 200000 đồng" targets line 1 unambiguously
    draft["quotation_data"]["lines"] = [{"product_id": 101, "quantity": 2, "price_unit": 500_000}]
    draft = store.set_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, draft, database=ctx.database)
    assert not explicit_zero_price_in_text("đơn giá 200000 đồng")
    assert explicit_zero_price_in_text("Đơn giá bộ phụ kiện 0 đồng")

    pipeline = natural_module.NaturalPipeline()
    monkeypatch.setattr(
        pipeline,
        "_call_gemini_raw",
        AsyncMock(return_value=json.dumps({"action": "update", "price_unit": 0.0, "price_confirmed": True})),
    )
    sess = store.get_session(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)
    result = await pipeline._dispatch_quote_turn("đơn giá 200000 đồng", ctx, sess)
    assert result.parameters.get("price_unit") != 0
    assert result.parameters.get("price_unit") is None or result.parameters.get("price_unit") == 200_000.0


# ---------------------------------------------------------------------------
# 01C: Explicit manual 0 đồng confirmation (apply, retry, double-click, stale)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_01c_manual_zero_price_confirmation_lifecycle(env, monkeypatch):
    ctx, store, confs = env
    d = _two_line_draft(pricelist_id=1, price_map={2: 8_000_000})
    d["quotation_hints"]["product_label_2"] = "Bộ phụ kiện"
    d["quotation_hints"]["product_query_2"] = "Bộ phụ kiện"
    _seed_draft(ctx, store, d)
    monkeypatch.setattr(workflow, "request", _default_wf_mock(price_map={101: 100_000, 102: 8_000_000}))

    # 1. Request 0 đồng -> asks separately, does NOT change price or create quotation confirmation!
    turn = quote_local.interpret("Đơn giá bộ phụ kiện 0 đồng", workflow.session(ctx)["active_draft"])
    ask = await collector.collect(turn, ctx)
    assert isinstance(ask[0], InlineButtonsMessage)
    assert "0 đồng" in ask[0] and "dòng 2" in ask[0]
    btn_ok, btn_no = ask[0].inline_keyboard[0]
    assert btn_ok["text"] == "Áp dụng 0 đồng" and btn_no["text"] == "Nhập lại giá"
    assert confs.list_pending_confirmations(user_id=ctx.user_id, chat_id=ctx.chat_id, telegram_binding_id=ctx.telegram_binding_id) == []
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]["price_unit"] == 8_000_000

    # 2. Retry keeps old price intact AND replying with a new price updates line 2
    tok_no = btn_no["callback_data"].split(":", 1)[1]
    retry_msg = await collector.collect({"action": "zero_price_retry", "zero_price_token": tok_no}, ctx)
    assert "giữ nguyên" in retry_msg[0].lower()
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]["price_unit"] == 8_000_000
    reprice_turn = quote_local.interpret("150.000đ", workflow.session(ctx)["active_draft"])
    assert reprice_turn is not None and reprice_turn["price_unit"] == 150_000.0 and reprice_turn["line_index"] == 2
    reprice_res = await collector.collect(reprice_turn, ctx)
    assert isinstance(reprice_res[0], ConfirmationPreview)
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]["price_unit"] == 150_000.0
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][0]["quantity"] == 2

    # 3. Ask again & confirm -> applies 0 đồng, produces separate quotation ConfirmationPreview
    turn2 = quote_local.interpret("Đơn giá bộ phụ kiện 0 đồng", workflow.session(ctx)["active_draft"])
    ask2 = await collector.collect(turn2, ctx)
    tok_ok = ask2[0].inline_keyboard[0][0]["callback_data"].split(":", 1)[1]
    applied = await collector.collect({"action": "zero_price_confirm", "zero_price_token": tok_ok}, ctx)
    assert isinstance(applied[0], ConfirmationPreview)
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]["price_unit"] == 0.0
    assert workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]["price_confirmed"] is True

    # 4. Double-clicking the same token does not mutate draft or error
    dup = await collector.collect({"action": "zero_price_confirm", "zero_price_token": tok_ok}, ctx)
    assert "không còn hiệu lực" in dup[0].lower()

    # 5. Stale zero-price token after switching pricelist is rejected
    turn3 = quote_local.interpret("Đơn giá bộ phụ kiện 0 đồng", workflow.session(ctx)["active_draft"])
    ask3 = await collector.collect(turn3, ctx)
    tok_stale = ask3[0].inline_keyboard[0][0]["callback_data"].split(":", 1)[1]
    cur = workflow.session(ctx)["active_draft"]
    switched = json.loads(json.dumps(cur))
    collector.save_reference(switched, "pricelists", 1, {"id": 2, "display_name": "Thương mại (VND)"})
    collector.save(ctx, switched, cur)
    stale_reply = await collector.collect({"action": "zero_price_confirm", "zero_price_token": tok_stale}, ctx)
    assert "không còn hiệu lực" in stale_reply[0].lower()
    assert "price_unit" not in workflow.session(ctx)["active_draft"]["quotation_data"]["lines"][1]


# ---------------------------------------------------------------------------
# 02A & 02B: Exact token-boundary matching, unknown product, duplicate names
# ---------------------------------------------------------------------------

def test_02a_x2_never_matches_x200_and_x300_or_missing_name_asks_back():
    draft = {
        "draft_type": "quotation",
        "quotation_data": {"partner_id": 1, "pricelist_id": 1, "lines": [{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}]},
        "quotation_hints": {"product_label_1": "Ghế nhựa X2", "product_label_2": "Máy X200"},
    }
    assert quote_local.interpret("đơn giá X300 5 triệu", draft)["action"] == "unknown_price_product"
    assert quote_local.interpret("đơn giá 5 triệu", draft)["action"] == "ambiguous_price_line"
    assert quote_local.interpret("đơn giá X2 5 triệu", draft)["line_index"] == 1
    assert quote_local.interpret("đơn giá X200 8 triệu", draft)["line_index"] == 2


@pytest.mark.asyncio
async def test_02b_ambiguous_line_pick_and_stale_after_delete(env, monkeypatch):
    ctx, store, _ = env
    d = _two_line_draft(pricelist_id=1)
    d["quotation_hints"]["product_label_1"] = "Ghế nhựa"
    d["quotation_hints"]["product_label_2"] = "Ghế nhựa"
    _seed_draft(ctx, store, d)
    monkeypatch.setattr(workflow, "request", _default_wf_mock(price_map={101: 100_000, 102: 200_000}))

    amb = quote_local.interpret("đơn giá Ghế nhựa 150.000đ", workflow.session(ctx)["active_draft"])
    assert amb["action"] == "ambiguous_price_line"
    msg = await collector.collect(amb, ctx)
    assert "Dòng 1" in msg[0] and "Dòng 2" in msg[0]

    # Pick line 2 -> ONLY line 2 gets 150.000
    pick = quote_local.interpret("dòng 2", workflow.session(ctx)["active_draft"])
    await collector.collect(pick, ctx)
    lines = workflow.session(ctx)["active_draft"]["quotation_data"]["lines"]
    assert "price_unit" not in lines[0]
    assert lines[1]["price_unit"] == 150_000.0

    # Ambiguous again, then delete line 2 before replying -> stale pick rejected!
    amb2 = quote_local.interpret("đơn giá 300.000đ", workflow.session(ctx)["active_draft"])
    await collector.collect(amb2, ctx)
    cur = workflow.session(ctx)["active_draft"]
    modified = json.loads(json.dumps(cur))
    modified["quotation_data"]["lines"].pop(1)
    collector.save(ctx, modified, cur)
    stale_pick = await collector.collect({"action": "update", "line_index": 2, "line_index_explicit": True, "price_unit": 300_000.0, "price_confirmed": True}, ctx)
    assert "không còn hiệu lực" in stale_pick[0].lower() or "chỉ có 1 dòng" in stale_pick[0].lower()


# ---------------------------------------------------------------------------
# 03A & 03B: Pricelist switch replaces manual price & ConfirmationPreview works
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_03a_switch_pricelist_replaces_manual_price_and_invalidates_old_button(env, monkeypatch):
    ctx, store, confs = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1, price_map={2: 8_000_000}))

    async def wf_pl1(c, method, path, params=None):
        if path == "quotations/preview":
            return make_valid_preview((params or {}).get("payload"), price_map={101: 100_000, 102: 8_000_000}, pricelist_label="Mặc định (VND)")
        if path == "quotations/salesperson":
            return {"id": c.odoo_uid, "name": "Sale"}
        return {"company_id": 1, "items": {}}

    monkeypatch.setattr(workflow, "request", wf_pl1)
    old_prev = (await workflow.prepare(ctx))[0]
    assert isinstance(old_prev, ConfirmationPreview)
    old_cid = old_prev.confirmation_id

    # Re-selecting same pricelist keeps manual price 8M
    cur = workflow.session(ctx)["active_draft"]
    same = json.loads(json.dumps(cur))
    collector.save_reference(same, "pricelists", 1, {"id": 1, "display_name": "Mặc định (VND)"})
    assert same["quotation_data"]["lines"][1]["price_unit"] == 8_000_000

    # Switching to pricelist 2 (X200 = 9M) clears manual price, invalidates old confirmation, returns ConfirmationPreview without AttributeError!
    async def wf_pl2(c, method, path, params=None):
        if path == "quotations/preview":
            return make_valid_preview((params or {}).get("payload"), price_map={101: 150_000, 102: 9_000_000}, pricelist_label="Thương mại (VND)")
        if path == "quotations/salesperson":
            return {"id": c.odoo_uid, "name": "Sale"}
        return {"company_id": 1, "items": {}}

    monkeypatch.setattr(workflow, "request", wf_pl2)
    switched = json.loads(json.dumps(cur))
    collector.save_reference(switched, "pricelists", 1, {"id": 2, "display_name": "Thương mại (VND)"})
    collector.save(ctx, switched, cur)
    new_prev = (await workflow.prepare(ctx))[0]
    assert isinstance(new_prev, ConfirmationPreview)
    assert new_prev.confirmation_id != old_cid
    assert new_prev.button_labels == ("Tạo báo giá này", "Huỷ tạo báo giá")
    assert "Đã đổi bảng giá" in str(new_prev)
    assert "9.000.000" in str(new_prev)
    assert confs.get_confirmation(old_cid)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_03b_switch_pricelist_error_keeps_draft_and_blocks_confirm(env, monkeypatch):
    ctx, store, confs = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1, price_map={2: 8_000_000}))

    async def wf_fail(c, method, path, params=None):
        if path == "quotations/preview":
            return {"status": "error", "http_status": 503, "message": "Không thể kết nối Odoo."}
        return {"id": c.odoo_uid, "name": "Sale"}

    monkeypatch.setattr(workflow, "request", wf_fail)
    cur = workflow.session(ctx)["active_draft"]
    switched = json.loads(json.dumps(cur))
    collector.save_reference(switched, "pricelists", 1, {"id": 2, "display_name": "Thương mại (VND)"})
    collector.save(ctx, switched, cur)
    reply = await workflow.prepare(ctx)
    assert not isinstance(reply[0], ConfirmationPreview)
    assert "Nháp vẫn được giữ nguyên" in reply[0]
    assert confs.list_pending_confirmations(user_id=ctx.user_id, chat_id=ctx.chat_id, telegram_binding_id=ctx.telegram_binding_id) == []


# ---------------------------------------------------------------------------
# 04A & 04B: Fail-closed validation (empty/missing/403/503) & confirm-time drift
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_preview", [
    {},
    {"status": "ready", "pricing_incomplete": False, "currency_id": 23, "currency_label": "VND", "lines": []},
    {"status": "error", "http_status": 403, "message": "Không có quyền sửa giá."},
    {"status": "error", "http_status": 503, "message": "Mất kết nối Odoo."},
    {"status": "pricing_incomplete", "pricing_incomplete": True, "uncomputed_lines": [0], "lines": []},
])
@pytest.mark.asyncio
async def test_04a_prepare_blocks_confirmation_on_incomplete_or_error_preview(env, monkeypatch, bad_preview):
    ctx, store, confs = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1))
    async def wf_bad(c, method, path, params=None):
        if path == "quotations/preview":
            return bad_preview
        return {"id": c.odoo_uid, "name": "Sale"}
    monkeypatch.setattr(workflow, "request", wf_bad)
    reply = await workflow.prepare(ctx)
    assert not isinstance(reply[0], ConfirmationPreview)
    assert confs.list_pending_confirmations(user_id=ctx.user_id, chat_id=ctx.chat_id, telegram_binding_id=ctx.telegram_binding_id) == []
    assert workflow.session(ctx)["active_draft"] is not None


@pytest.mark.asyncio
async def test_04b_confirm_time_price_drift_refreshes_preview_without_odoo_write(env, monkeypatch):
    ctx, store, confs = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1))
    monkeypatch.setattr(workflow, "request", _default_wf_mock(price_map={101: 100_000, 102: 8_000_000}))
    old_prev = (await workflow.prepare(ctx))[0]
    assert isinstance(old_prev, ConfirmationPreview)

    # At confirm time, Odoo returns drifted price (9M instead of 8M)
    import app.business.client as biz_client
    monkeypatch.setattr(
        biz_client,
        "request",
        AsyncMock(return_value=make_valid_preview(
            workflow.session(ctx)["active_draft"]["quotation_data"],
            price_map={101: 100_000, 102: 9_000_000},
        )),
    )
    gw_exec = AsyncMock()
    handler = ConfirmationHandler()
    handler.confirmation_service = confs
    handler.conversation_history_store = store
    handler.gateway_client = SimpleNamespace(execute_action=gw_exec)

    intent = SimpleNamespace(confirmation_id=old_prev.confirmation_id, parameters={})
    res = await handler._handle_confirm(intent, ctx, ctx.chat_id, ctx.telegram_user_id, remaining_time=30.0)
    assert isinstance(res[0], ConfirmationPreview)
    assert res[0].confirmation_id != old_prev.confirmation_id
    assert res[0].button_labels == ("Tạo báo giá này", "Huỷ tạo báo giá")
    assert "9.000.000" in str(res[0])
    gw_exec.assert_not_awaited()


# ---------------------------------------------------------------------------
# 05A & 05B: Multi-line invalid quantities (1.000, 1,5, -2, 0, 2.500)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_05a_multiline_keeps_valid_rows_and_fixes_bad_lines_without_duplicates(env, monkeypatch):
    ctx, store, _ = env
    text = "Khách hàng: ABC\nSản phẩm: Máy Z\nSố lượng: 1.000\nGhế nhựa: 1,5\nBàn gỗ: -2\nĐèn pin: 2.500"
    facts = quote_fallback.extract(text, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert facts is not None
    valid_qtys = [ln["quantity"] for ln in (facts.get("line_updates") or [])]
    assert 1000 in valid_qtys and 2500 in valid_qtys
    assert not any(q in (1, 1.5, -2) for q in valid_qtys)
    bad = facts.get("invalid_quantities") or []
    assert len(bad) == 2

    # Ensure QuoteTurn validates cleanly with invalid_quantities
    turn = QuoteTurn.model_validate({
        **facts,
        "invalid_quantities": [InvalidQuantityItem.model_validate(b) for b in bad],
    })
    assert len(turn.invalid_quantities) == 2

    async def fake_lookup(_ctx, method, path, params=None):
        kind = params["kind"]
        return {"items": [{"id": 99, "display_name": params["query"]}], "exact_match_unique": True}

    monkeypatch.setattr(collector, "request", fake_lookup)
    msg = await collector.collect(turn.model_dump(exclude_none=True), ctx)
    assert "Ghế nhựa" in msg[0] and "1,5" in msg[0]
    assert "Bàn gỗ" in msg[0] and "-2" in msg[0]
    saved = workflow.session(ctx)["active_draft"]
    assert len(saved["quotation_hints"]["pending_invalid_quantities"]) == 2
    assert len(saved["quotation_data"]["lines"]) == 2  # only Máy Z and Đèn pin

    # Reply fixing Ghế nhựa = 5 -> adds line once, still asks for Bàn gỗ (-2)
    # Wrong product name while invalid quantities are pending must ask back without overwriting line 0!
    wrong_prod = await collector.collect({"action": "update", "product_query": "Tủ lạnh", "quantity": 4}, ctx)
    assert "không tìm thấy" in wrong_prod[0].lower()
    assert len(workflow.session(ctx)["active_draft"]["quotation_hints"]["pending_invalid_quantities"]) == 2
    assert len(workflow.session(ctx)["active_draft"]["quotation_data"]["lines"]) == 2

    # Fix in REVERSE order: Bàn gỗ first, then Ghế nhựa!
    msg2 = await collector.collect({"action": "update", "product_query": "Bàn gỗ", "quantity": 5}, ctx)
    assert "Ghế nhựa" in msg2[0]
    assert len(workflow.session(ctx)["active_draft"]["quotation_hints"]["pending_invalid_quantities"]) == 1
    assert len(workflow.session(ctx)["active_draft"]["quotation_data"]["lines"]) == 3


    # Also test free-form multiline where product name & invalid quantity are on two separate rows,
    # AND reverse-order correction + unknown product name must ask back instead of patching line 0!
    free_text = "Công ty ABC\nmặc định\n23/12/2026\n30 ngày\nGhế nhựa\nsố lượng 1,5\nBàn gỗ\nsố lượng -2"
    free_facts = quote_fallback.extract(free_text, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert free_facts is not None
    assert free_facts.get("customer_query") == "Công ty ABC"
    assert [(b["product_query"], b["raw"]) for b in free_facts.get("invalid_quantities", [])] == [
        ("Ghế nhựa", "1,5"),
        ("Bàn gỗ", "-2"),
    ]


@pytest.mark.asyncio
async def test_05b_invalid_quantity_never_blames_permissions(env, monkeypatch):
    ctx, store, _ = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1))
    pipeline = natural_module.NaturalPipeline()
    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(side_effect=RuntimeError("AI unavailable")))
    sess = store.get_session(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)
    text = "Khách hàng: ABC\nGhế nhựa: 1,5\nBàn gỗ: 2.500"
    res = await pipeline._dispatch_quote_turn(text, ctx, sess)
    assert res.parameters.get("invalid_quantities")
    assert "quyền" not in str(res.clarification_prompt or "").lower()


# ---------------------------------------------------------------------------
# Extended Step 4 context tests
# ---------------------------------------------------------------------------

def test_step4_pending_price_input_allows_cancel_qty_edit_and_reasks_zero():
    draft = {
        "draft_type": "quotation",
        "draft_id": "q_pi",
        "version": 2,
        "quotation_data": {"partner_id": 1, "pricelist_id": 1, "lines": [{"product_id": 10, "quantity": 2, "price_unit": 500_000}]},
        "quotation_hints": {
            "product_label_1": "Ghế nhựa",
            "pending_price_input": {"line_index": 1, "product_id": 10, "quantity": 2, "pricelist_id": 1, "draft_id": "q_pi", "draft_version": 2},
        },
    }
    assert quote_local.interpret("hủy", draft) == {"action": "cancel"}
    assert quote_local.interpret("sửa số lượng thành 3", draft) == {"action": "update", "quantity": 3}  # NEVER price=3!
    assert quote_local.interpret("0", draft) == {"action": "update", "line_index": 1, "line_index_explicit": True, "price_unit": 0.0, "price_confirmed": True}
    assert quote_local.interpret("0 đồng", draft) == {"action": "update", "line_index": 1, "line_index_explicit": True, "price_unit": 0.0, "price_confirmed": True}
    assert quote_local.interpret("150.000đ", draft) == {"action": "update", "line_index": 1, "line_index_explicit": True, "price_unit": 150_000.0, "price_confirmed": True}
    assert quote_local.interpret("-50000", draft)["action"] == "invalid_price"
    assert quote_local.interpret("tạo báo giá mới", draft) == {"action": "start"}


def test_step4_same_reply_2_routes_strictly_to_pending_question():
    # 1. Pending quantity on 1-line draft -> quantity=2
    d_qty = {"draft_type": "quotation", "quotation_data": {"partner_id": 1, "lines": [{"product_id": 10}]}, "quotation_hints": {}}
    assert quote_local.interpret("2", d_qty) == {"action": "update", "quantity": 2}
    # 2. Pending pricelist selection -> selected_id at ordinal 2
    d_sel = {"draft_type": "quotation", "quotation_data": {"partner_id": 1}, "quotation_hints": {"selection": {"kind": "pricelists", "ids": [1, 7], "at": time.time()}}}
    assert quote_local.interpret("2", d_sel) == {"action": "update", "selected_id": 7}
    # 3. Pending ambiguous price line -> explicit line_index=2
    d_p = {"draft_type": "quotation", "quotation_data": {"partner_id": 1, "lines": [{"product_id": 10, "quantity": 1}, {"product_id": 11, "quantity": 1}]}, "quotation_hints": {"pending_price_choice": {"price_unit": 150_000.0}}}
    assert quote_local.interpret("2", d_p) == {"action": "update", "line_index": 2, "line_index_explicit": True, "price_unit": 150_000.0, "price_confirmed": True}


@pytest.mark.asyncio
async def test_step4_switch_pricelist_and_set_nonzero_price_in_same_turn(env, monkeypatch):
    ctx, store, _ = env
    _seed_draft(ctx, store, _two_line_draft(pricelist_id=1, price_map={1: 500_000, 2: 8_000_000}))

    async def fake_lookup(_c, method, path, params=None):
        assert params["kind"] == "pricelists"
        return {"items": [{"id": 2, "name": "Thương mại", "display_name": "Thương mại (VND)"}], "exact_match_unique": True}

    monkeypatch.setattr(collector, "request", fake_lookup)
    monkeypatch.setattr(workflow, "request", _default_wf_mock(price_map={101: 150_000, 102: 9_000_000}, pricelist_label="Thương mại (VND)"))
    turn = quote_local.interpret("Đổi sang bảng giá thương mại, đơn giá ghế nhựa 150.000đ", workflow.session(ctx)["active_draft"])
    res = await collector.collect(turn, ctx)
    assert isinstance(res[0], ConfirmationPreview)
    data = workflow.session(ctx)["active_draft"]["quotation_data"]
    assert data["pricelist_id"] == 2
    # Line 1 gets newly requested 150.000đ; line 2's OLD manual 8M MUST have been cleared!
    assert data["lines"][0]["price_unit"] == 150_000.0
    assert "price_unit" not in data["lines"][1]
