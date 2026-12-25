"""Permanent regression suite for real 6-line Vietnamese quotation messages (Groups A-E)."""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_collector as collector, quote_fallback, workflow
from app.core import config as core_config
from app.domain.gateway_context import GatewayUserContext
from app.services import natural_pipeline as np_mod
from app.services.confirmation_service import ConfirmationPreview, ConfirmationService
from app.services.conversation_history_store import ConversationHistoryStore
from tests.quote_preview_fixture import make_valid_preview

BG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang"
BG_TRUONG = f"{BG}, Trường"
BN = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Ninh"
HG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hậu Giang"
AG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh An Giang"
HAG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Hà Giang"
TG = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Tiền Giang"
PROD_FULL = "Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E"
PROD_SIMILAR = "Thiết bị hỗ trợ khác, ngón tay Model: SY-HR03E"
SIX_LINES = "\n".join([
    BG_TRUONG,
    "Bảng giá KH thương mại",
    "1/3/2027",
    "45 ngày",
    PROD_FULL,
    "7",
])


@pytest.fixture
def env6(tmp_path, monkeypatch):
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
        chat_id=99,
        telegram_user_id=10,
        telegram_binding_id="bind-6line",
        permissions={"sales.create", "sales.read"},
    )
    pipeline = np_mod.NaturalPipeline()
    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(return_value="{bad json"))

    catalog = {
        "partners": [
            {"id": 11, "name": "Công ty A", "display_name": "Công ty A", "parent_id": False, "is_company": True},
            {"id": 60, "name": BG, "display_name": BG, "parent_id": False, "is_company": True},
            {"id": 61, "name": "Trường", "display_name": BG_TRUONG, "parent_id": [60, BG], "is_company": False, "email": "truong.bg@example.invalid", "phone": "0911000001", "function": "Chuyên viên"},
            {"id": 62, "name": "Lan", "display_name": f"{BG}, Lan", "parent_id": [60, BG], "is_company": False},
            {"id": 70, "name": BN, "display_name": BN, "parent_id": False, "is_company": True},
            {"id": 71, "name": "Trường", "display_name": f"{BN}, Trường", "parent_id": [70, BN], "is_company": False},
            {"id": 80, "name": HG, "display_name": HG, "parent_id": False, "is_company": True},
            {"id": 81, "name": "Trường", "display_name": f"{HG}, Trường", "parent_id": [80, HG], "is_company": False},
            {"id": 82, "name": AG, "display_name": AG, "parent_id": False, "is_company": True},
            {"id": 83, "name": HAG, "display_name": HAG, "parent_id": False, "is_company": True},
            {"id": 84, "name": TG, "display_name": TG, "parent_id": False, "is_company": True},
            {"id": 90, "name": "Bệnh viện Đa khoa Đông Nam", "display_name": "Bệnh viện Đa khoa Đông Nam", "parent_id": False, "is_company": True},
            {"id": 91, "name": "Hoa", "display_name": "Bệnh viện Đa khoa Đông Nam, Hoa", "parent_id": [90, "Bệnh viện Đa khoa Đông Nam"], "is_company": False},
        ],
        "products": [
            {"id": 103, "name": PROD_FULL, "display_name": PROD_FULL, "default_code": "SY-HR03E"},
            {"id": 104, "name": PROD_SIMILAR, "display_name": PROD_SIMILAR, "default_code": "SY-HR03E-B"},
            {"id": 105, "name": "Máy tập vai, tay, cổ chân Model: MK-2026", "display_name": "Máy tập vai, tay, cổ chân Model: MK-2026", "default_code": "MK-2026"},
            {"id": 106, "name": "Ghế nhựa", "display_name": "Ghế nhựa", "default_code": "GHE01"},
            {"id": 107, "name": "Bàn gỗ", "display_name": "Bàn gỗ", "default_code": "BAN01"},
        ],
        "pricelists": [
            {"id": 1, "name": "Default", "display_name": "Default (VND)"},
            {"id": 3, "name": "KH thương mại", "display_name": "Giá cho KH thương mại (VND)"},
        ],
        "payment_terms": [
            {"id": 4, "name": "30 ngày", "display_name": "30 ngày"},
            {"id": 5, "name": "45 ngày", "display_name": "45 ngày"},
        ],
    }
    lookup_log: list[tuple[str, str]] = []
    create_calls: list[dict] = []

    async def fake_request(c, method, path, params=None):
        params = params or {}
        if path == "quotations/lookup":
            kind = params.get("kind")
            q = str(params.get("query") or "").strip()
            lookup_log.append((kind, q))
            qf = q.casefold()
            pool = catalog.get(kind, [])
            if kind == "partners" and "," in q:
                org_q, contact_q = [p.strip() for p in qf.split(",", 1)]
                orgs = [r for r in pool if not r.get("parent_id") and r["name"].casefold() == org_q]
                if len(orgs) == 1:
                    hits = [r for r in pool if isinstance(r.get("parent_id"), list) and r["parent_id"][0] == orgs[0]["id"] and r["name"].casefold() == contact_q]
                else:
                    hits = []
            elif kind == "pricelists":
                q_clean = qf.replace("bảng giá ", "").replace("giá cho ", "").replace("(vnd)", "").strip()
                hits = [r for r in pool if q_clean in r["name"].casefold() or q_clean in r["display_name"].casefold()]
            else:
                hits = [r for r in pool if qf == r["display_name"].casefold() or qf == r["name"].casefold()]
                if not hits:
                    hits = [r for r in pool if qf in r["display_name"].casefold() or qf in r["name"].casefold()]
            return {"items": hits, "exact_match_unique": len(hits) == 1, "unique_query_match": len(hits) == 1, "company_id": 1}
        if path == "quotations/preview":
            return make_valid_preview(params.get("payload") or {}, default_price=350_000.0, price_map={103: 350_000.0, 106: 200_000.0, 107: 500_000.0}, tax_rate=0.0)
        if path == "quotations/salesperson":
            return {"id": c.odoo_uid, "name": "Sale Beta", "source": "creator"}
        if path == "quotations/optional-defaults":
            return {"company_id": 1, "items": {}}
        if path == "quotations/create":
            create_calls.append(copy.deepcopy(params or {}))
            return {"id": 900, "name": "S00900", "state": "draft"}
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

    return SimpleNamespace(
        ctx=ctx, store=store, confs=confs, catalog=catalog, pipeline=pipeline,
        lookup_log=lookup_log, create_calls=create_calls, seed=seed, get_draft=get_draft, send=send,
    )


def _assert_full_six_line_draft(draft, msgs):
    qd = draft["quotation_data"]
    qh = draft["quotation_hints"]
    assert qd["partner_id"] == 61
    assert qh["partner_label"] == BG_TRUONG
    assert qd["pricelist_id"] == 3
    assert qd["validity_date"] == "2027-03-01"
    assert qd["payment_term_id"] == 5
    assert len(qd["lines"]) == 1
    assert qd["lines"][0]["product_id"] == 103
    assert qd["lines"][0]["quantity"] == 7
    assert qh["product_label_1"] == PROD_FULL
    joined = "\n".join(str(m) for m in msgs)
    assert "Bắc Ninh" not in joined and "Hậu Giang" not in joined and "An Giang" not in joined
    assert any(isinstance(m, ConfirmationPreview) for m in msgs)


# ---------------------------------------------------------------------------
# Group A: Exact real 6-line message across entry contexts
# ---------------------------------------------------------------------------

def test_a00_extract_six_lines_exact():
    facts = quote_fallback.extract(SIX_LINES, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {}, today=date(2026, 12, 25))
    assert facts is not None
    assert facts["customer_query"] == BG_TRUONG
    assert "kh thương mại" in facts["pricelist_query"].casefold()
    assert facts["validity_date"] == "2027-03-01"
    assert facts["payment_term_query"] == "45 ngày"
    assert facts["line_updates"] == [{"line_index": 1, "product_query": PROD_FULL, "quantity": 7}]


@pytest.mark.asyncio
async def test_a01_a02_a03_a04_six_lines_contexts(env6):
    # A01: Asking for general quote info
    env6.seed({"draft_type": "quotation", "draft_id": "d_a01", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    env6.store.append_turn(env6.ctx.tenant, env6.ctx.user_id, env6.ctx.chat_id, env6.ctx.telegram_binding_id, "assistant", "Vui lòng gửi thông tin báo giá.", database=env6.ctx.database)
    msgs = await env6.send(SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # A02: Asking for customer name specifically
    env6.seed({"draft_type": "quotation", "draft_id": "d_a02", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    env6.store.append_turn(env6.ctx.tenant, env6.ctx.user_id, env6.ctx.chat_id, env6.ctx.telegram_binding_id, "assistant", "Tên khách hàng là gì?", database=env6.ctx.database)
    msgs = await env6.send(SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # A03: Existing empty draft
    env6.seed({"draft_type": "quotation", "draft_id": "d_a03", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # A04: "Tạo báo giá" + 6 lines
    env6.store.clear_active_draft(env6.ctx.tenant, env6.ctx.user_id, env6.ctx.chat_id, env6.ctx.telegram_binding_id, database=env6.ctx.database)
    msgs = await env6.send("Tạo báo giá\n" + SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)


@pytest.mark.asyncio
async def test_a05_a06_a07_single_line_turn_by_turn_and_crlf(env6):
    # A05: Single line
    env6.seed({"draft_type": "quotation", "draft_id": "d_a05", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    one_line = ", ".join(SIX_LINES.splitlines())
    msgs = await env6.send(one_line)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # A06: Turn by turn
    env6.seed({"draft_type": "quotation", "draft_id": "d_a06", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    for part in [f"Khách hàng: {BG_TRUONG}", "Bảng giá KH thương mại", "Hết hạn 1/3/2027", "Thanh toán 45 ngày", f"Sản phẩm: {PROD_FULL}", "Số lượng 7"]:
        msgs = await env6.send(part)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # A07: CRLF, blank lines, extra whitespace
    env6.seed({"draft_type": "quotation", "draft_id": "d_a07", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    messy = "\r\n\r\n  " + "  \r\n\r\n  ".join(SIX_LINES.splitlines()) + "   \r\n"
    msgs = await env6.send(messy)
    _assert_full_six_line_draft(env6.get_draft(), msgs)


# ---------------------------------------------------------------------------
# Group B: LLM fault tolerance (B01-B08)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["B01", "B02", "B03", "B04", "B05", "B06", "B07", "B08"])
async def test_group_b_llm_fault_tolerance(env6, monkeypatch, case):
    env6.seed({"draft_type": "quotation", "draft_id": f"d_{case}", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    if case == "B01":
        mock = AsyncMock(return_value=json.dumps({
            "action": "update", "customer_query": BG_TRUONG, "pricelist_query": "KH thương mại",
            "validity_date": "2027-03-01", "payment_term_query": "45 ngày",
            "line_updates": [{"line_index": 1, "product_query": PROD_FULL, "quantity": 7}],
        }))
    elif case == "B02":
        mock = AsyncMock(return_value=json.dumps({
            "action": "update", "customer_query": BG, "pricelist_query": "KH thương mại",
            "validity_date": "2027-03-01", "payment_term_query": "45 ngày",
            "line_updates": [{"line_index": 1, "product_query": PROD_FULL, "quantity": 7}],
        }))
    elif case == "B03":
        mock = AsyncMock(return_value=json.dumps({
            "action": "update", "pricelist_query": "KH thương mại",
            "validity_date": "2027-03-01", "payment_term_query": "45 ngày",
            "line_updates": [{"line_index": 1, "product_query": PROD_FULL, "quantity": 7}],
        }))
    elif case == "B04":
        mock = AsyncMock(return_value=json.dumps({
            "action": "update", "customer_query": BG_TRUONG, "pricelist_query": "KH thương mại",
            "validity_date": "2027-03-01", "payment_term_query": "45 ngày",
            "line_updates": [{"line_index": 1, "product_query": "ngón tay Model: SY-HR03E", "quantity": 7}],
        }))
    elif case == "B05":
        mock = AsyncMock(return_value="{not valid json")
    elif case == "B06":
        mock = AsyncMock(side_effect=asyncio.TimeoutError())
    elif case == "B07":
        mock = AsyncMock(side_effect=RuntimeError("LLM unavailable"))
    else:
        mock = AsyncMock(return_value="")
    monkeypatch.setattr(env6.pipeline, "_call_gemini_raw", mock)
    msgs = await env6.send(SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)


# ---------------------------------------------------------------------------
# Group C: Customer disambiguation & safety (C01-C08)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_group_c_customer_cases(env6):
    # C01-C03: Unique Trường at Ban Bắc Giang among many provinces -> picks 61 directly
    env6.seed({"draft_type": "quotation", "draft_id": "d_c1", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES)
    _assert_full_six_line_draft(env6.get_draft(), msgs)

    # C04: Two Trường in Ban Bắc Giang -> asks to distinguish with metadata, no other province
    dup_env_catalog = env6.catalog["partners"]
    dup_env_catalog.append({"id": 64, "name": "Trường", "display_name": BG_TRUONG, "parent_id": [60, BG], "is_company": False, "email": "truong.kt@example.invalid", "phone": "0911000004", "function": "Phó phòng"})
    env6.seed({"draft_type": "quotation", "draft_id": "d_c4", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES)
    txt = str(msgs[0])
    assert "truong.bg@example.invalid" in txt and "truong.kt@example.invalid" in txt
    assert "Bắc Ninh" not in txt and "Hậu Giang" not in txt
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)
    dup_env_catalog.pop()

    # C05: Missing contact under Ban Bắc Giang -> does not select parent or other provinces
    env6.seed({"draft_type": "quotation", "draft_id": "d_c5", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES.replace(", Trường", ", Minh"))
    assert "không tìm thấy" in str(msgs[0]).lower()
    assert env6.get_draft()["quotation_data"].get("partner_id") is None
    assert "Bắc Ninh" not in str(msgs[0])

    # C06: Org only -> selects org 60
    env6.seed({"draft_type": "quotation", "draft_id": "d_c6", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES.replace(BG_TRUONG, BG))
    assert env6.get_draft()["quotation_data"]["partner_id"] == 60

    # C07: Completely different org & contact
    env6.seed({"draft_type": "quotation", "draft_id": "d_c7", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    other_msg = SIX_LINES.replace(BG_TRUONG, "Bệnh viện Đa khoa Đông Nam, Hoa")
    msgs = await env6.send(other_msg)
    assert env6.get_draft()["quotation_data"]["partner_id"] == 91
    assert any(isinstance(m, ConfirmationPreview) for m in msgs)

    # C08: Switch from customer A to org+contact using multiline message
    env6.seed({
        "draft_type": "quotation", "draft_id": "d_c8", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {"partner_id": 11, "pricelist_id": 1, "validity_date": "2027-01-31", "payment_term_id": 4, "company_id": 1, "lines": [{"product_id": 106, "quantity": 2}]},
        "quotation_hints": {"customer_query": "Công ty A", "partner_label": "Công ty A", "pricelist_query": "Default", "pricelist_label": "Default (VND)", "product_query_1": "Ghế nhựa", "product_label_1": "Ghế nhựa"},
    })
    msgs = await env6.send(f"Đổi khách hàng thành {BG_TRUONG}\nSố lượng 5")
    assert env6.get_draft()["quotation_data"]["partner_id"] == 61
    assert env6.get_draft()["quotation_data"]["lines"][0]["quantity"] == 5


# ---------------------------------------------------------------------------
# Group D: Product name commas, models, qty placement & ambiguity (D01-D08)
# ---------------------------------------------------------------------------

def test_group_d_product_parsing():
    # D01-D04: Comma + Model code + qty on separate line
    f1 = quote_fallback.extract(SIX_LINES, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert f1["line_updates"] == [{"line_index": 1, "product_query": PROD_FULL, "quantity": 7}]

    # D02: Multiple commas in product name
    multi_comma_prod = "Máy tập vai, tay, cổ chân Model: MK-2026"
    msg_d2 = "\n".join([BG_TRUONG, "Bảng giá KH thương mại", "1/3/2027", "45 ngày", multi_comma_prod, "4"])
    f2 = quote_fallback.extract(msg_d2, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert f2["line_updates"] == [{"line_index": 1, "product_query": multi_comma_prod, "quantity": 4}]

    # D05: Qty on same line as product
    msg_d5 = "\n".join([BG_TRUONG, "Bảng giá KH thương mại", "1/3/2027", "45 ngày", f"{PROD_FULL}, số lượng 9"])
    f5 = quote_fallback.extract(msg_d5, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert f5["line_updates"] == [{"line_index": 1, "product_query": PROD_FULL, "quantity": 9}]

    # D06: Multiple products and quantities
    msg_d6 = "\n".join([BG_TRUONG, "Bảng giá KH thương mại", "1/3/2027", "45 ngày", PROD_FULL, "7", multi_comma_prod, "3"])
    f6 = quote_fallback.extract(msg_d6, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert f6["line_updates"] == [
        {"line_index": 1, "product_query": PROD_FULL, "quantity": 7},
        {"line_index": 2, "product_query": multi_comma_prod, "quantity": 3},
    ]

    # D03: Pure-digit Model code must NOT become quantity
    digit_model_prod = "Thiết bị đo áp lực, cổ tay Model: 2027"
    msg_d3 = "\n".join([BG_TRUONG, "Bảng giá KH thương mại", "1/3/2027", "45 ngày", digit_model_prod, "5"])
    f3 = quote_fallback.extract(msg_d3, {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}, {})
    assert f3["line_updates"] == [{"line_index": 1, "product_query": digit_model_prod, "quantity": 5}]


@pytest.mark.asyncio
async def test_group_d_similar_and_missing_product(env6):
    # D07: Exact full name wins over similar tail product 104
    env6.seed({"draft_type": "quotation", "draft_id": "d_d7", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES)
    assert env6.get_draft()["quotation_data"]["lines"][0]["product_id"] == 103
    assert any(isinstance(m, ConfirmationPreview) for m in msgs)

    # D08: Non-existent product keeps draft and does not confirm
    env6.seed({"draft_type": "quotation", "draft_id": "d_d8", "version": 1, "content": "Báo giá nháp", "quotation_data": {"lines": []}, "quotation_hints": {}})
    msgs = await env6.send(SIX_LINES.replace(PROD_FULL, "Thiết bị không tồn tại, Model: ZZZ-99"))
    assert "không tìm thấy" in str(msgs[0]).lower()
    assert not any(isinstance(m, ConfirmationPreview) for m in msgs)


# ---------------------------------------------------------------------------
# Group E: Targeted regressions (add, edit qty, lock customer switch, context)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_group_e_regressions(env6):
    # E01 + E02: Add product keeps old line, edit qty hits named line
    env6.seed({
        "draft_type": "quotation", "draft_id": "d_e1", "version": 1, "content": "Báo giá nháp",
        "quotation_data": {"partner_id": 61, "pricelist_id": 3, "validity_date": "2027-03-01", "payment_term_id": 5, "company_id": 1, "lines": [{"product_id": 106, "quantity": 2, "price_unit": 200_000.0, "price_confirmed": True}]},
        "quotation_hints": {"customer_query": BG_TRUONG, "partner_label": BG_TRUONG, "pricelist_query": "KH thương mại", "pricelist_label": "Giá cho KH thương mại (VND)", "product_query_1": "Ghế nhựa", "product_label_1": "Ghế nhựa"},
    })
    await env6.send("thêm 3 Bàn gỗ, chỉnh Ghế nhựa thành 5 cái")
    lines = {ln["product_id"]: ln for ln in env6.get_draft()["quotation_data"]["lines"]}
    assert set(lines) == {106, 107}
    assert lines[106]["quantity"] == 5 and lines[106]["price_unit"] == 200_000.0
    assert lines[107]["quantity"] == 3

    # E03: Failed customer switch locks confirmation
    msgs_fail = await env6.send("đổi khách hàng thành Công ty Không Tồn Tại")
    assert "không tìm thấy" in str(msgs_fail[0]).lower()
    assert env6.get_draft()["quotation_data"]["partner_id"] == 61
    assert not any(isinstance(m, ConfirmationPreview) for m in await workflow.prepare(env6.ctx))
