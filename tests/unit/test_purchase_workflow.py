"""Unit tests for the complete Vietnamese Odoo Purchasing (RFQ / PO) workflow."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.business import operations
from app.business.purchase_local import (
    interpret_purchase_create,
    interpret_purchase_draft_reply,
    interpret_purchase_flow,
    parse_purchase_date,
    payment_term_candidates,
)
from app.services.confirmation_service import ConfirmationService


def _ctx():
    return SimpleNamespace(
        user_id=2,
        chat_id=100,
        telegram_user_id=200,
        telegram_binding_id="b1",
        owner_key="user:2",
        tenant="default",
        database="odoo",
    )


class TestPurchaseLocalParsing:
    @pytest.mark.parametrize(
        "text,expected_action,expected_name",
        [
            ("xác nhận đơn mua P00012", "confirm", "P00012"),
            ("chốt RFQ P00015 giúp tôi", "confirm", "P00015"),
            ("phê duyệt đơn mua P00012", "approve", "P00012"),
            ("duyệt P00012", "approve", "P00012"),
            ("từ chối đơn mua P00012", "reject", "P00012"),
            ("TU CHOI P00012", "reject", "P00012"),
            ("hủy đơn mua P00012", "cancel", "P00012"),
            ("hủy RFQ P00012", "cancel", "P00012"),
            ("đưa P00012 về nháp", "draft", "P00012"),
            ("khôi phục nháp đơn mua P00012", "draft", "P00012"),
            ("sao chép đơn mua P00012", "copy", "P00012"),
            ("xóa RFQ P00012", "delete", "P00012"),
            ("gửi RFQ P00012 cho nhà cung cấp", "send", "P00012"),
        ],
    )
    def test_interpret_purchase_flow_all_lifecycle_actions(self, text, expected_action, expected_name):
        res = interpret_purchase_flow(text)
        assert res is not None
        assert res["action"] == expected_action
        assert res["purchase_name"] == expected_name

    def test_interpret_purchase_flow_ignores_reads_and_questions(self):
        assert interpret_purchase_flow("xem đơn mua P00012") is None
        assert interpret_purchase_flow("kiểm tra trạng thái P00012?") is None
        assert interpret_purchase_flow("đừng hủy đơn mua P00012") is None

    def test_interpret_purchase_create_natural_variants(self):
        # Legacy exact template
        r1 = interpret_purchase_create("Tạo RFQ cho nhà cung cấp Azure Interior, sản phẩm Bàn làm việc, số lượng 5")
        assert r1["supplier_query"] == "Azure Interior"
        assert r1["lines"] == [{"product_query": "Bàn làm việc", "quantity": 5.0}]

        # Natural Vietnamese order: product first, supplier last + optional fields
        r2 = interpret_purchase_create(
            "tạo đơn mua 3 cái bàn làm việc đơn giá 500k và 2 ghế công thái học từ NCC Hòa Phát, "
            "ngày nhận 30/12/2026, điều khoản thanh toán 30 ngày, mã tham chiếu NCC PO-99, ghi chú giao giờ hành chính"
        )
        assert r2["supplier_query"] == "Hòa Phát"
        assert len(r2["lines"]) == 2
        assert r2["lines"][0]["product_query"] == "bàn làm việc"
        assert r2["lines"][0]["quantity"] == 3.0
        assert r2["lines"][0]["price_unit"] == 500000.0
        assert r2["lines"][1]["product_query"] == "ghế công thái học"
        assert r2["lines"][1]["quantity"] == 2.0
        assert r2["date_planned"] == "2026-12-30 00:00:00+00:00"
        assert r2["payment_term_query"] == "30 ngày"
        assert r2["partner_ref"] == "PO-99"
        assert r2["notes"] == "giao giờ hành chính"

        # Empty start -> guided collection (including polite Vietnamese suffixes)
        assert interpret_purchase_create("tạo đơn mua mới") == {"action": "start"}
        assert interpret_purchase_create("Tạo đơn mua hàng cho tôi") == {"action": "start"}
        assert interpret_purchase_create("Lập RFQ giúp tôi nhé") == {"action": "start"}

        # Multi-line reply with supplier on line 1 (containing comma) and product + "- số lượng 2" on line 2
        empty_draft = {
            "draft_type": "business",
            "business_action": "business.purchases.create",
            "business_data": {},
        }
        multi = interpret_purchase_draft_reply(
            "GOLD GULF INT'L TRADE CO., LTD - NA\nBuồng oxy cao áp dùng trong y tế. Model: O2 Multi - số lượng 2",
            empty_draft,
        )
        assert multi is not None
        assert multi["action"] == "update"
        assert multi["supplier_query"] == "GOLD GULF INT'L TRADE CO., LTD - NA"
        assert multi["lines"] == [{
            "product_query": "Buồng oxy cao áp dùng trong y tế. Model: O2 Multi",
            "quantity": 2.0,
        }]

        # Partial start (supplier only)
        r4 = interpret_purchase_create("tạo RFQ cho NCC Azure Interior")
        assert r4["action"] == "start"
        assert r4["supplier_query"] == "Azure Interior"
        assert "lines" not in r4

    def test_interpret_purchase_draft_reply_multi_turn(self):
        draft_no_lines = {
            "draft_type": "business",
            "business_action": "business.purchases.create",
            "business_data": {"values": {"partner_id": 10}},
        }
        rep = interpret_purchase_draft_reply("5 cái bàn làm việc, ngày nhận 15/01/2027", draft_no_lines)
        assert rep["action"] == "update"
        assert rep["lines"][0]["product_query"] == "bàn làm việc"
        assert rep["lines"][0]["quantity"] == 5.0
        assert rep["date_planned"] == "2027-01-15 00:00:00+00:00"

        cancel_rep = interpret_purchase_draft_reply("hủy nháp", draft_no_lines)
        assert cancel_rep == {"action": "cancel"}

    def test_date_and_payment_term_helpers(self):
        assert parse_purchase_date("30/12/2026") == "2026-12-30 00:00:00+00:00"
        assert "Immediate Payment" in payment_term_candidates("Thanh toán ngay")
        assert "30 Days" in payment_term_candidates("30 ngày")


class TestPurchasePreviewAndConfirmationUX:
    def test_preview_text_formats_lines_and_recipients_cleanly(self):
        text = operations.preview_text({
            "title": "Tạo RFQ mua",
            "company_id": 1,
            "changes": [
                {"field": "partner_id", "label": "Nhà cung cấp", "before": None, "after": "Azure Interior"},
                {"field": "company_id", "label": "Công ty", "before": None, "after": 1},
            ],
            "lines": [{
                "product_id": 12,
                "product": "Bàn làm việc",
                "quantity": 3,
                "unit": "Cái",
                "price_unit": 500000,
                "taxes": ["10%"],
                "date_planned": "2026-12-30 00:00:00+00:00",
            }],
            "recipients": [{"id": 10, "name": "Azure Interior", "email": "vendor@example.com"}],
        })
        assert '{"product_id"' not in text
        assert "Công ty ID:" not in text
        assert "Công ty:" not in text
        assert "Nhà cung cấp: Azure Interior" in text
        assert "None →" not in text
        assert "Sản phẩm & số lượng:" in text
        assert "- Bàn làm việc - 3 Cái (Đơn giá: 500,000 · Thuế: 10%)" in text
        assert "- Ngày nhận hàng dự kiến: 2026-12-30" in text
        assert "Người nhận: Azure Interior <vendor@example.com>" in text

    def test_human_label_for_purchases(self):
        assert ConfirmationService._human_label(
            "business.purchases.confirm",
            preview_text="Xác nhận đơn mua\nBản ghi: P00012 (ID 45)",
        ) == "Đơn mua P00012"
        assert ConfirmationService._human_label(
            "business.purchases.create",
            preview_text="Tạo RFQ mua\nNhà cung cấp: None → Azure Interior",
        ) == "Yêu cầu tạo RFQ mua hàng cho Azure Interior"
        assert ConfirmationService._human_label("business.purchases.cancel") == "Yêu cầu hủy đơn mua"


@pytest.mark.asyncio
async def test_purchase_flow_send_auto_resolves_supplier():
    ctx = _ctx()
    fake_settings = SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_QUOTATIONS=True, ENABLE_QUOTATION_APPROVAL_FLOW=True)
    lookup_resp = {
        "status": "ok",
        "items": [{"id": 77, "name": "P00012", "company_id": [1, "Cty A"], "partner_id": [10, "Azure Interior"]}],
        "has_more": False,
    }
    captured = {}

    async def fake_read(tool, params, context):
        captured["tool"] = tool
        captured["params"] = params
        return ["PREVIEW_OK"]

    with patch("app.core.config.get_settings", return_value=fake_settings), \
         patch.object(operations, "request", AsyncMock(return_value=lookup_resp)), \
         patch.object(operations, "read", side_effect=lambda t, p, c: fake_read(t, p, c) if t == "business.draft" else operations.read.__wrapped__(t, p, c)):
        # Call directly via patched draft delegation
        pass

    # Clean direct test of business.purchase_flow send path
    orig_read = operations.read

    async def spy_read(tool, params, context):
        if tool == "business.draft":
            captured["params"] = params
            return ["PREVIEW_OK"]
        return await orig_read(tool, params, context)

    with patch("app.core.config.get_settings", return_value=fake_settings), \
         patch.object(operations, "request", AsyncMock(return_value=lookup_resp)), \
         patch.object(operations, "read", side_effect=spy_read):
        res = await orig_read("business.purchase_flow", {"action": "send", "purchase_name": "P00012"}, ctx)

    assert res == ["PREVIEW_OK"]
    assert captured["params"]["business_action"] == "business.purchases.send"
    opts = captured["params"]["data"]["options"]
    assert opts["recipient_ids"] == [10]
    assert "P00012" in opts["subject"]
    assert "Azure Interior" in opts["body"]


@pytest.mark.asyncio
async def test_purchase_approval_button_commands():
    from app.services.natural_pipeline import NaturalPipeline

    ctx = _ctx()
    pipeline = NaturalPipeline()
    tok = "a1b2c3d4e5f60718293a4b5c"

    r_sub = await pipeline.analyze_input(f"/purchase_approve {tok}", ctx, {})
    assert r_sub.tool_name == "business.purchase_approval_button"
    assert r_sub.parameters == {"action": "submit", "token": tok}

    r_ok = await pipeline.analyze_input(f"/purchase_grant {tok}", ctx, {})
    assert r_ok.parameters == {"action": "approve", "token": tok}

    r_no = await pipeline.analyze_input(f"/purchase_reject {tok}", ctx, {})
    assert r_no.parameters == {"action": "reject", "token": tok}

    fake_settings = SimpleNamespace(ENABLE_BUSINESS_ACTIONS=True, ENABLE_QUOTATIONS=True, ENABLE_QUOTATION_APPROVAL_FLOW=True)
    with patch("app.core.config.get_settings", return_value=fake_settings), \
         patch.object(operations, "request", AsyncMock(return_value={"status": "awaiting_approval", "message": "Đã gửi yêu cầu phê duyệt đơn mua P00065."})) as mock_req:
        out = await operations.read("business.purchase_approval_button", {"action": "submit", "token": tok}, ctx)
    assert out == ["Đã gửi yêu cầu phê duyệt đơn mua P00065."]
    mock_req.assert_awaited_once_with(ctx, "POST", "business/purchases/approval-submit", {"token": tok})


def test_interpret_purchase_flow_uses_last_read_and_never_falls_into_workspace_plan():
    last_read = {
        "business_action_result": {
            "status": "completed",
            "result": {"record": {"id": 65, "name": "P00065", "state": "draft"}},
        }
    }
    res = interpret_purchase_flow("Xác nhận đơn mua hàng", history=[], last_read=last_read)
    assert res == {"action": "confirm", "purchase_name": "P00065"}

    res_missing = interpret_purchase_flow("Xác nhận đơn mua hàng", history=[], last_read={})
    assert res_missing == {"action": "confirm", "purchase_name": ""}

    assert interpret_purchase_flow("Hủy tạo đơn mua hàng", history=[], last_read={}) is None


@pytest.mark.asyncio
async def test_purchase_optional_menu_and_selection_flow():
    from app.business import purchase_optional

    ctx = _ctx()
    saved_drafts: list[dict] = []

    def fake_session(_ctx):
        return {"active_draft": saved_drafts[-1] if saved_drafts else None}

    def fake_set_active_draft(*args, **kwargs):
        draft = args[4]
        saved_drafts.append(draft)
        return draft

    async def fake_request(_ctx, method, path, body):
        assert path == "business/lookup"
        if body["kind"] == "currencies":
            return {"status": "ok", "items": [{"id": 23, "display_name": "VND"}, {"id": 2, "display_name": "USD"}]}
        return {"status": "ok", "items": []}

    mock_prepare = AsyncMock(return_value=["PREVIEW_READY"])

    with patch.object(purchase_optional, "session", side_effect=fake_session), \
         patch.object(purchase_optional.store, "set_active_draft", side_effect=fake_set_active_draft), \
         patch.object(purchase_optional, "request", side_effect=fake_request), \
         patch.object(operations, "prepare", mock_prepare):
        # 1. Open menu after supplier + product + qty are resolved
        payload = {"values": {"partner_id": 10}, "lines": [{"product_id": 618, "quantity": 2}]}
        out1 = await purchase_optional.open_menu(ctx, {}, payload)
        assert "1. Mã nhà cung cấp" in out1[0]
        assert "2. Tiền tệ" in out1[0]
        assert purchase_optional.is_active(saved_drafts[-1]) is True

        # 2. User picks "1, 2" -> asks for Mã nhà cung cấp first
        out2 = await purchase_optional.handle_reply("1, 2", ctx)
        assert "Mã nhà cung cấp" in out2[0]

        # 3. User enters partner_ref -> asks for Tiền tệ with Odoo options
        out3 = await purchase_optional.handle_reply("NCC-2026-01", ctx)
        assert saved_drafts[-1]["business_data"]["values"]["partner_ref"] == "NCC-2026-01"
        prompt3 = out3[0].text if hasattr(out3[0], "text") else out3[0]
        assert "USD" in prompt3 and "VND" in prompt3

        # 4. User picks option 2 (USD) -> completes optional step and triggers prepare()
        out4 = await purchase_optional.handle_reply("2", ctx)
        assert out4 == ["PREVIEW_READY"]
        assert saved_drafts[-1]["business_data"]["values"]["currency_id"] == 2
        assert purchase_optional.is_active(saved_drafts[-1]) is False
        mock_prepare.assert_awaited_once_with(ctx)

        # 5. Menu skip ("0") goes straight to prepare()
        mock_prepare.reset_mock()
        await purchase_optional.open_menu(ctx, {}, payload)
        out_skip = await purchase_optional.handle_reply("0", ctx)
        assert out_skip == ["PREVIEW_READY"]
        mock_prepare.assert_awaited_once_with(ctx)


def test_purchase_draft_never_hijacks_rag_questions_or_cancel_phrases():
    empty_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {},
    }
    assert interpret_purchase_draft_reply("Cho tôi biết quy chế công ty Hopita", empty_draft) is None
    assert interpret_purchase_draft_reply("không cung cấp", empty_draft) is None
    assert interpret_purchase_draft_reply("không chọn", empty_draft) is None
    assert interpret_purchase_draft_reply("hủy tạo đơn hàng", empty_draft) == {"action": "cancel"}
    assert interpret_purchase_draft_reply("hủy đơn mua hàng", empty_draft) == {"action": "cancel"}


def test_purchase_draft_reply_pairs_multiline_product_with_separate_qty_line():
    empty_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {},
    }
    res = interpret_purchase_draft_reply(
        "Pagani\nMáy kéo giãn cột sống dùng trong y tế. Model: ET800\nsố lượng 5",
        empty_draft,
    )
    assert res == {
        "action": "update",
        "supplier_query": "Pagani",
        "lines": [{"product_query": "Máy kéo giãn cột sống dùng trong y tế. Model: ET800", "quantity": 5.0}],
    }

    with_supplier = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 131488}},
    }
    res2 = interpret_purchase_draft_reply(
        "Máy kéo giãn cột sống dùng trong y tế. Model: ET800\nsố lượng 5\nđơn giá 10tr",
        with_supplier,
    )
    assert res2 == {
        "action": "update",
        "lines": [{
            "product_query": "Máy kéo giãn cột sống dùng trong y tế. Model: ET800",
            "quantity": 5.0,
            "price_unit": 10_000_000.0,
        }],
    }


def test_purchase_create_preview_lists_all_filled_and_blank_fields():
    preview = {
        "title": "Tạo RFQ mua",
        "changes": [
            {"field": "partner_id", "label": "Nhà cung cấp", "after": "Pagani"},
            {"field": "partner_ref", "label": "Mã nhà cung cấp", "after": "PG-01"},
        ],
        "lines": [
            {"product": "Máy kéo giãn ET800", "quantity": 5, "price_unit": 50000000},
        ],
    }
    text = operations.preview_text(preview, business_action="business.purchases.create")
    assert "- Nhà cung cấp: Pagani" in text
    assert "- Mã nhà cung cấp: PG-01" in text
    assert "- Tiền tệ: (mặc định Odoo)" in text
    assert "- Ngày nhận hàng dự kiến: " in text and "(chưa điền)" not in text
    assert "- Điều khoản thanh toán: " in text
    assert "- Ghi chú: " in text
    assert "Máy kéo giãn ET800" in text
    assert "bấm Xác nhận" in text


@pytest.mark.asyncio
async def test_p03_purchase_multiturn_conversation_duplicate_names_and_revision(tmp_path, monkeypatch):
    """P0.3: full mocked RFQ conversation with duplicate supplier/product disambiguation and 'đổi thành 3 cái' revision."""
    from app.business import operations as ops, purchase_optional, workflow
    from app.domain.gateway_context import GatewayUserContext
    from app.domain.intent_schema import IntentType
    from app.services.confirmation_service import ConfirmationPreview, ConfirmationService, OptionButtonsMessage
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.natural_pipeline import NaturalPipeline

    hist = ConversationHistoryStore(str(tmp_path / "p03_hist.db"))
    conf = ConfirmationService(tmp_path / "p03_conf.db")
    fake_settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_QUOTATIONS=True,
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
        ENABLE_TWO_STAGE_ROUTER=False,
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.natural_pipeline.get_settings", lambda: fake_settings)
    monkeypatch.setattr(workflow, "store", hist)
    monkeypatch.setattr(ops, "store", hist)
    monkeypatch.setattr(purchase_optional, "store", hist)
    monkeypatch.setattr(workflow, "confirmation_service", conf)
    monkeypatch.setattr(ops, "confirmation_service", conf)

    ctx = GatewayUserContext(
        user_id=2,
        tenant="default",
        database="odoo",
        odoo_uid=20,
        chat_id=100,
        telegram_user_id=200,
        telegram_binding_id="b1",
        timezone="Asia/Bangkok",
        permissions={"purchases.create", "purchases.read"},
    )
    gateway_calls: list[tuple[str, str, dict]] = []

    async def fake_request(_ctx, method, path, body=None):
        gateway_calls.append((method, path, dict(body or {})))
        if path == "business/lookup":
            kind = body["kind"]
            q = body.get("query", "")
            if kind == "suppliers" and "An Phát" in q:
                return {
                    "status": "ok",
                    "has_more": False,
                    "items": [
                        {"id": 10, "name": "Công ty An Phát", "display_name": "Công ty An Phát"},
                        {"id": 11, "name": "Công ty An Phát", "display_name": "Công ty An Phát"},
                    ],
                }
            if kind == "purchase_products" and "Bàn làm việc" in q:
                return {
                    "status": "ok",
                    "has_more": False,
                    "items": [
                        {"id": 20, "name": "Bàn làm việc", "display_name": "Bàn làm việc"},
                        {"id": 21, "name": "Bàn làm việc", "display_name": "Bàn làm việc"},
                    ],
                }
            return {"status": "ok", "has_more": False, "items": []}
        if path == "business/prepare":
            payload = body["payload"]
            vals = payload.get("values") or {}
            lines = payload.get("lines") or []
            if not vals.get("partner_id"):
                return {"status": "needs_information", "missing": ["values.partner_id"], "requirements": [{"field": "values.partner_id"}]}
            if not lines:
                return {"status": "needs_information", "missing": ["lines"], "requirements": [{"field": "lines"}]}
            return {
                "status": "ready",
                "prepared_id": f"bp_{len(gateway_calls)}",
                "preview": {
                    "title": "Tạo RFQ mua",
                    "company_id": 1,
                    "changes": [
                        {"field": "partner_id", "label": "Nhà cung cấp", "after": "Công ty An Phát"},
                        {"field": "currency_id", "label": "Tiền tệ", "after": "VND"},
                        {"field": "date_planned", "label": "Ngày nhận hàng dự kiến", "after": "2026-12-30 02:00:00+00:00"},
                    ],
                    "lines": [
                        {
                            "product_id": ln["product_id"],
                            "product": "Bàn làm việc",
                            "quantity": ln["quantity"],
                            "unit": "Cái",
                            "price_unit": 500000.0,
                            "date_planned": "2026-12-30 02:00:00+00:00",
                        }
                        for ln in lines
                    ],
                },
            }
        if path == "business/purchases/approval-submit":
            return {"status": "awaiting_approval", "message": "Đã gửi yêu cầu phê duyệt đơn mua P00088."}
        raise AssertionError(f"Unexpected Gateway call: {method} {path} {body}")

    monkeypatch.setattr(ops, "request", fake_request)
    monkeypatch.setattr(purchase_optional, "request", fake_request)

    pipeline = NaturalPipeline()
    monkeypatch.setattr(
        pipeline,
        "_call_gemini_raw",
        AsyncMock(side_effect=AssertionError("Deterministic P0.3 purchase flow should not need LLM")),
    )

    async def run_turn(text: str, req_id: str):
        ctx.request_id = req_id
        ctx.user_text = text
        sess = ops.session(ctx)
        intent = await pipeline.analyze_input(text, ctx, sess)
        if intent.tool_name == "business.purchase_create":
            return await ops.prepare_purchase_draft(intent.parameters, ctx)
        if intent.tool_name == "business.preview":
            return await ops.prepare(ctx)
        if intent.tool_name == "business.purchase_approval_button":
            return await ops.read("business.purchase_approval_button", intent.parameters, ctx)
        if intent.intent_type == IntentType.CLARIFY:
            return [intent.clarification_prompt]
        raise AssertionError(f"Unexpected intent for {text!r}: {intent.model_dump()}")

    # 1. Start RFQ
    r1 = await run_turn("Tạo yêu cầu báo giá mua hàng", "r1")
    assert "Đơn mua hàng nháp" in r1[0]

    # 2. Duplicate supplier name must ask with distinct [ID N] choices (never auto-create or guess)
    r2 = await run_turn("Công ty An Phát", "r2")
    assert isinstance(r2[0], OptionButtonsMessage)
    assert "Công ty An Phát [ID 10]" in r2[0].options
    assert "Công ty An Phát [ID 11]" in r2[0].options
    assert ops.session(ctx)["active_draft"]["business_data"].get("values", {}).get("partner_id") is None

    # 3. Choose fixed supplier ID 10
    r3 = await run_turn("Công ty An Phát [ID 10]", "r3")
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 10
    assert "Sản phẩm" in r3[0]

    # 4. Product name without quantity -> asks quantity without losing supplier
    r4 = await run_turn("Bàn làm việc", "r4")
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 10
    assert ops.session(ctx)["active_draft"].get("pending_product_query") == "Bàn làm việc"
    assert "số lượng" in r4[0].lower()

    # 5. Reply "2 cái" -> duplicate products must ask with distinct [ID N]
    r5 = await run_turn("2 cái", "r5")
    assert isinstance(r5[0], OptionButtonsMessage)
    assert "Bàn làm việc [ID 20]" in r5[0].options
    assert "Bàn làm việc [ID 21]" in r5[0].options

    # 6. Pick "Bàn làm việc [ID 20]" -> line saved with qty=2 and preview ready
    r6 = await run_turn("Bàn làm việc [ID 20]", "r6")
    assert ops.session(ctx)["active_draft"]["business_data"]["lines"] == [{"product_id": 20, "quantity": 2.0}]
    assert isinstance(r6[0], ConfirmationPreview)

    # 7. Even if optional menu stage is active, "đổi thành 3 cái" MUST revise qty to 3 (not select menu #3)
    draft_before_rev = ops.session(ctx)["active_draft"]
    await purchase_optional.open_menu(ctx, draft_before_rev, draft_before_rev["business_data"])
    r7 = await run_turn("đổi thành 3 cái", "r7")
    assert ops.session(ctx)["active_draft"]["business_data"]["lines"] == [{"product_id": 20, "quantity": 3.0}]
    assert isinstance(r7[0], ConfirmationPreview)
    assert "Bàn làm việc - 3 Cái" in str(r7[0])
    assert "Tiền tệ: VND" in str(r7[0])
    assert "2026-12-30 09:00 +0700" in str(r7[0])

    # 8. Explicit "xem trước" produces valid preview and invalidates older preview
    r8 = await run_turn("xem trước", "r8")
    assert isinstance(r8[0], ConfirmationPreview)
    assert conf.get_confirmation(r7[0].confirmation_id)["status"] == "cancelled"
    assert conf.get_confirmation(r8[0].confirmation_id)["status"] == "pending"

    # 9. Request approval token stops at awaiting_approval (no stock receipt / invoice / self-approval)
    tok = "a1b2c3d4e5f60718293a4b5c"
    r9 = await run_turn(f"/purchase_approve {tok}", "r9")
    assert "phê duyệt" in r9[0].lower()
    assert not any("partner" in p or "stock" in p or "invoice" in p for _, p, _ in gateway_calls)


@pytest.mark.asyncio
async def test_p03_invalid_ordinal_second_with_single_candidate_preserves_draft(tmp_path, monkeypatch):
    """P0.3: 'chọn thứ hai' when only 1 candidate exists must reject safely without mis-selecting or losing draft."""
    from app.business import operations as ops, purchase_optional, workflow
    from app.domain.gateway_context import GatewayUserContext
    from app.domain.intent_schema import IntentType
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.natural_pipeline import NaturalPipeline

    hist = ConversationHistoryStore(str(tmp_path / "p03_ord.db"))
    fake_settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_QUOTATIONS=True,
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
        ENABLE_TWO_STAGE_ROUTER=False,
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.natural_pipeline.get_settings", lambda: fake_settings)
    monkeypatch.setattr(workflow, "store", hist)
    monkeypatch.setattr(ops, "store", hist)
    monkeypatch.setattr(purchase_optional, "store", hist)

    ctx = GatewayUserContext(
        user_id=2,
        tenant="default",
        database="odoo",
        odoo_uid=20,
        chat_id=100,
        telegram_user_id=200,
        telegram_binding_id="b1",
        timezone="Asia/Bangkok",
    )
    lookup_calls = []

    async def forbid_lookup(_ctx, method, path, body=None):
        lookup_calls.append((method, path, body))
        raise AssertionError(f"Invalid ordinal must not trigger lookup: {method} {path} {body}")

    monkeypatch.setattr(ops, "request", forbid_lookup)
    monkeypatch.setattr(purchase_optional, "request", forbid_lookup)
    pipeline = NaturalPipeline()
    monkeypatch.setattr(
        pipeline,
        "_call_gemini_raw",
        AsyncMock(side_effect=AssertionError("Invalid ordinal must be handled deterministically")),
    )

    # Case 1: Purchase draft with 1 pending product choice
    draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10}, "lines": []},
        "pending_lines": [{"product_query": "Bàn", "quantity": 2.0, "choices": ["Bàn làm việc [ID 20]"]}],
        "draft_id": "d1",
        "version": 1,
    }
    hist.set_active_draft("default", 2, 100, "b1", draft, database="odoo")
    sess = ops.session(ctx)
    intent = await pipeline.analyze_input("chọn thứ hai", ctx, sess)
    assert intent.intent_type == IntentType.CLARIFY
    assert "chỉ có 1" in (intent.clarification_prompt or "").lower()
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 10
    assert ops.session(ctx)["active_draft"]["pending_lines"] == draft["pending_lines"]
    assert lookup_calls == []

    # Case 2: Empty purchase draft (no supplier yet) with 1 cached supplier candidate
    draft_sup = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {},
        "draft_id": "d2",
        "version": 1,
    }
    hist.set_active_draft("default", 2, 100, "b1", draft_sup, database="odoo")
    workflow.remember(ctx, "operation_candidates_suppliers", {"items": [{"id": 10, "name": "Công ty An Phát"}]})
    sess2 = ops.session(ctx)
    intent2 = await pipeline.analyze_input("chọn thứ hai", ctx, sess2)
    assert intent2.intent_type == IntentType.CLARIFY
    assert "chỉ có 1" in (intent2.clarification_prompt or "").lower()
    assert ops.session(ctx)["active_draft"]["draft_id"] == "d2"
    assert lookup_calls == []

    # Case 3: purchase_optional lookup stage with 1 option
    opt_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10}, "lines": [{"product_id": 20, "quantity": 2.0}]},
        "optional_fields": {
            "stage": "collect",
            "queue": [],
            "current": "currency_id",
            "options": [{"id": 23, "label": "VND"}],
        },
        "draft_id": "d3",
        "version": 1,
    }
    hist.set_active_draft("default", 2, 100, "b1", opt_draft, database="odoo")
    out_opt = await purchase_optional.handle_reply("chọn thứ hai", ctx)
    assert "chỉ có 1" in out_opt[0].lower()
    assert ops.session(ctx)["active_draft"]["business_data"]["values"].get("currency_id") is None
    assert lookup_calls == []


@pytest.mark.asyncio
async def test_p03_two_same_product_lines_edit_by_line_id_and_local_time_preview(tmp_path, monkeypatch):
    """P0.3: two lines of the same product edited by line_id keep other line intact and preview shows local time."""
    from app.business import operations as ops, workflow
    from app.domain.gateway_context import GatewayUserContext
    from app.services.confirmation_service import ConfirmationService
    from app.services.conversation_history_store import ConversationHistoryStore

    hist = ConversationHistoryStore(str(tmp_path / "p03_lines.db"))
    conf = ConfirmationService(tmp_path / "p03_lines_conf.db")
    fake_settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_QUOTATIONS=True,
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr(workflow, "store", hist)
    monkeypatch.setattr(ops, "store", hist)
    monkeypatch.setattr(workflow, "confirmation_service", conf)
    monkeypatch.setattr(ops, "confirmation_service", conf)

    async def fake_req(_ctx, method, path, body=None):
        if path == "business/lookup":
            if body["kind"] == "suppliers":
                return {"status": "ok", "has_more": False, "items": [{"id": 10, "name": "Công ty An Phát"}]}
            if body["kind"] == "purchase_products":
                return {"status": "ok", "has_more": False, "items": [{"id": 20, "name": "Bàn làm việc"}]}
        if path == "business/prepare":
            payload = body["payload"]
            return {
                "status": "ready",
                "prepared_id": "bp_dup_lines",
                "preview": {
                    "title": "Tạo RFQ mua",
                    "company_id": 1,
                    "changes": [
                        {"field": "partner_id", "label": "Nhà cung cấp", "after": "Công ty An Phát"},
                        {"field": "currency_id", "label": "Tiền tệ", "after": "VND"},
                    ],
                    "lines": [
                        {
                            "product_id": ln["product_id"],
                            "product": "Bàn làm việc",
                            "quantity": ln["quantity"],
                            "unit": "Cái",
                            "price_unit": 500000.0,
                            "date_planned": "2026-12-30 02:30:00+00:00",
                        }
                        for ln in payload["lines"]
                    ],
                },
            }
        raise AssertionError(f"Unexpected call: {method} {path}")

    monkeypatch.setattr(ops, "request", fake_req)
    ctx = GatewayUserContext(
        user_id=2, tenant="default", database="odoo", odoo_uid=20,
        chat_id=100, telegram_user_id=200, telegram_binding_id="b1",
        timezone="Asia/Bangkok", request_id="m1",
    )
    await ops.prepare_purchase_draft(
        {
            "action": "start",
            "supplier_query": "Công ty An Phát",
            "lines": [
                {"product_query": "Bàn làm việc", "quantity": 2.0},
                {"product_query": "Bàn làm việc", "quantity": 5.0},
            ],
        },
        ctx,
    )
    saved = ops.session(ctx)["active_draft"]
    assert len(saved["business_data"]["lines"]) == 2
    assert len(saved["line_ids"]) == 2
    line1_id, line2_id = saved["line_ids"]

    # Ambiguous edit without line_id must refuse and ask which line
    ctx.request_id = "m2"
    ask = await ops.prepare_purchase_draft({"action": "update", "revise_quantity": 4.0}, ctx)
    assert "dòng số mấy" in ask[0].lower()
    assert [ln["quantity"] for ln in ops.session(ctx)["active_draft"]["business_data"]["lines"]] == [2.0, 5.0]

    # Edit specifically line2_id -> only line 2 changes from 5 to 4
    ctx.request_id = "m3"
    out = await ops.prepare_purchase_draft({"action": "update", "line_id": line2_id, "revise_quantity": 4.0}, ctx)
    updated_lines = ops.session(ctx)["active_draft"]["business_data"]["lines"]
    assert updated_lines == [
        {"product_id": 20, "quantity": 2.0},
        {"product_id": 20, "quantity": 4.0},
    ]
    assert ops.session(ctx)["active_draft"]["line_ids"] == [line1_id, line2_id]
    text = str(out[0])
    assert "Bàn làm việc - 2 Cái" in text
    assert "Bàn làm việc - 4 Cái" in text
    assert "Tiền tệ: VND" in text
    assert "2026-12-30 09:30 +0700" in text


@pytest.mark.asyncio
async def test_p01_ordinal_selection_enforces_entity_kind_draft_revision_and_preserves_fields(tmp_path, monkeypatch):
    """P0.1: ordinal selection must keep entity kind, validate draft/revision/list, and never cross-select supplier/product."""
    from app.business import operations as ops, purchase_optional, workflow
    from app.domain.gateway_context import GatewayUserContext
    from app.domain.intent_schema import IntentType
    from app.services.confirmation_service import ConfirmationService
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.natural_pipeline import NaturalPipeline

    hist = ConversationHistoryStore(str(tmp_path / "p01_hist.db"))
    conf = ConfirmationService(tmp_path / "p01_conf.db")
    fake_settings = SimpleNamespace(
        ENABLE_BUSINESS_ACTIONS=True,
        ENABLE_QUOTATIONS=True,
        ENABLE_QUOTATION_APPROVAL_FLOW=True,
        ENABLE_TWO_STAGE_ROUTER=False,
    )
    monkeypatch.setattr("app.core.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.services.natural_pipeline.get_settings", lambda: fake_settings)
    monkeypatch.setattr(workflow, "store", hist)
    monkeypatch.setattr(ops, "store", hist)
    monkeypatch.setattr(purchase_optional, "store", hist)
    monkeypatch.setattr(workflow, "confirmation_service", conf)
    monkeypatch.setattr(ops, "confirmation_service", conf)

    ctx = GatewayUserContext(
        user_id=2,
        tenant="default",
        database="odoo",
        odoo_uid=20,
        chat_id=100,
        telegram_user_id=200,
        telegram_binding_id="b1",
        timezone="Asia/Bangkok",
        permissions={"purchases.create", "purchases.read"},
    )
    gateway_calls: list[tuple[str, str, dict]] = []

    async def fake_request(_ctx, method, path, body=None):
        gateway_calls.append((method, path, dict(body or {})))
        if path == "business/lookup":
            kind = body["kind"]
            if kind == "suppliers":
                return {
                    "status": "ok",
                    "has_more": False,
                    "items": [
                        {"id": 10, "name": "Công ty An Phát", "display_name": "Công ty An Phát"},
                        {"id": 11, "name": "Công ty An Phát", "display_name": "Công ty An Phát"},
                    ],
                }
            if kind == "purchase_products":
                return {
                    "status": "ok",
                    "has_more": False,
                    "items": [
                        {"id": 20, "name": "Bàn làm việc", "display_name": "Bàn làm việc"},
                        {"id": 21, "name": "Bàn làm việc", "display_name": "Bàn làm việc"},
                    ],
                }
        if path == "business/prepare":
            payload = body["payload"]
            return {
                "status": "ready",
                "prepared_id": f"bp_{len(gateway_calls)}",
                "preview": {
                    "title": "Tạo RFQ mua",
                    "company_id": 1,
                    "changes": [
                        {"field": "partner_id", "label": "Nhà cung cấp", "after": "Công ty An Phát"},
                        {"field": "currency_id", "label": "Tiền tệ", "after": "VND"},
                        {"field": "date_planned", "label": "Ngày nhận hàng dự kiến", "after": "2026-12-30 02:00:00+00:00"},
                    ],
                    "lines": [
                        {
                            "product_id": ln["product_id"],
                            "product": "Bàn làm việc",
                            "quantity": ln["quantity"],
                            "unit": "Cái",
                            "price_unit": ln.get("price_unit", 500000.0),
                            "date_planned": ln.get("date_planned", "2026-12-30 02:00:00+00:00"),
                        }
                        for ln in payload.get("lines") or []
                    ],
                },
            }
        raise AssertionError(f"Unexpected Gateway call: {method} {path} {body}")

    monkeypatch.setattr(ops, "request", fake_request)
    monkeypatch.setattr(purchase_optional, "request", fake_request)

    pipeline = NaturalPipeline()
    monkeypatch.setattr(
        pipeline,
        "_call_gemini_raw",
        AsyncMock(side_effect=AssertionError("P0.1 selection checks must be deterministic")),
    )

    # 1. Waiting to pick between 2 duplicate products (supplier ID 10 already set)
    #    Typing "chọn nhà cung cấp thứ hai" MUST NOT pick product ID 21!
    prod_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10, "date_planned": "2026-12-30 02:00:00+00:00"}, "lines": []},
        "pending_lines": [
            {
                "product_query": "Bàn làm việc",
                "quantity": 2.0,
                "price_unit": 500000.0,
                "date_planned": "2026-12-30 02:00:00+00:00",
                "choices": ["Bàn làm việc [ID 20]", "Bàn làm việc [ID 21]"],
            }
        ],
        "draft_id": "d_prod",
        "version": 3,
    }
    hist.set_active_draft("default", 2, 100, "b1", prod_draft, database="odoo")
    v_before = ops.session(ctx)["active_draft"]["version"]
    for wrong_phrase in ("chọn nhà cung cấp thứ hai", "chon nha cung cap thu hai", "nhà cung cấp thứ 2"):
        intent = await pipeline.analyze_input(wrong_phrase, ctx, ops.session(ctx))
        assert intent.intent_type == IntentType.CLARIFY, f"Expected CLARIFY for {wrong_phrase!r}, got {intent}"
        saved = ops.session(ctx)["active_draft"]
        assert saved["business_data"]["values"]["partner_id"] == 10
        assert saved["business_data"]["lines"] == []
        assert saved["pending_lines"] == prod_draft["pending_lines"]
        assert saved["version"] == v_before
    assert gateway_calls == []

    # Stale supplier button while choosing product must also clarify with 0 Gateway calls
    stale_btn_intent = await pipeline.analyze_input("Công ty An Phát [ID 11]", ctx, ops.session(ctx))
    assert stale_btn_intent.intent_type == IntentType.CLARIFY
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 10
    assert ops.session(ctx)["active_draft"]["business_data"]["lines"] == []
    assert gateway_calls == []

    # 2. Reverse direction: waiting to pick between 2 duplicate suppliers
    #    Typing "chọn sản phẩm thứ hai" MUST NOT assign supplier ID 11!
    sup_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {},
        "pending_supplier_choices": ["Công ty An Phát [ID 10]", "Công ty An Phát [ID 11]"],
        "draft_id": "d_sup",
        "version": 2,
    }
    hist.set_active_draft("default", 2, 100, "b1", sup_draft, database="odoo")
    v_sup_before = ops.session(ctx)["active_draft"]["version"]
    for wrong_phrase in ("chọn sản phẩm thứ hai", "chon san pham thu 2", "sản phẩm thứ hai"):
        intent = await pipeline.analyze_input(wrong_phrase, ctx, ops.session(ctx))
        assert intent.intent_type == IntentType.CLARIFY, f"Expected CLARIFY for {wrong_phrase!r}, got {intent}"
        saved = ops.session(ctx)["active_draft"]
        assert saved["business_data"].get("values", {}).get("partner_id") is None
        assert saved["pending_supplier_choices"] == sup_draft["pending_supplier_choices"]
        assert saved["version"] == v_sup_before
    assert gateway_calls == []

    # 3. Ambiguous generic "chọn thứ hai" when BOTH supplier & product choice lists exist -> CLARIFY
    amb_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {},
        "pending_supplier_choices": ["Công ty An Phát [ID 10]", "Công ty An Phát [ID 11]"],
        "pending_lines": [
            {"product_query": "Bàn làm việc", "quantity": 2.0, "choices": ["Bàn làm việc [ID 20]", "Bàn làm việc [ID 21]"]}
        ],
        "draft_id": "d_amb",
        "version": 4,
    }
    hist.set_active_draft("default", 2, 100, "b1", amb_draft, database="odoo")
    amb_intent = await pipeline.analyze_input("chọn thứ hai", ctx, ops.session(ctx))
    assert amb_intent.intent_type == IntentType.CLARIFY
    assert gateway_calls == []

    # 4. Valid typed accentless supplier selection -> picks supplier ID 11 and binds draft_id + revision
    hist.set_active_draft("default", 2, 100, "b1", sup_draft, database="odoo")
    cur_sup = ops.session(ctx)["active_draft"]
    ok_sup = await pipeline.analyze_input("chon nha cung cap thu hai", ctx, ops.session(ctx))
    assert ok_sup.tool_name == "business.purchase_create"
    assert ok_sup.parameters["supplier_query"] == "Công ty An Phát [ID 11]"
    assert ok_sup.parameters["expected_draft_id"] == cur_sup["draft_id"]
    assert ok_sup.parameters["expected_revision"] == cur_sup["version"]
    ctx.request_id = "p01_sup_ok"
    ctx.user_text = "chon nha cung cap thu hai"
    await ops.prepare_purchase_draft(ok_sup.parameters, ctx)
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 11

    # Replaying the SAME stale parameters (old revision) must refuse with 0 new Gateway calls
    calls_before_stale = len(gateway_calls)
    ctx.request_id = "p01_sup_stale"
    stale_out = await ops.prepare_purchase_draft(ok_sup.parameters, ctx)
    assert "thay đổi" in stale_out[0].lower() or "xem lại" in stale_out[0].lower()
    assert len(gateway_calls) == calls_before_stale

    # 5. Valid typed product selection preserves ID 21, qty=2.0, price=500000.0, date_planned
    hist.set_active_draft("default", 2, 100, "b1", prod_draft, database="odoo")
    ok_prod = await pipeline.analyze_input("chọn sản phẩm thứ hai", ctx, ops.session(ctx))
    assert ok_prod.tool_name == "business.purchase_create"
    assert ok_prod.parameters["lines"][0]["product_query"] == "Bàn làm việc [ID 21]"
    ctx.request_id = "p01_prod_ok"
    ctx.user_text = "chọn sản phẩm thứ hai"
    await ops.prepare_purchase_draft(ok_prod.parameters, ctx)
    saved_line = ops.session(ctx)["active_draft"]["business_data"]["lines"][0]
    assert saved_line["product_id"] == 21
    assert saved_line["quantity"] == 2.0
    assert saved_line["price_unit"] == 500000.0
    assert saved_line["date_planned"] == "2026-12-30 02:00:00+00:00"

    # 6. Generic "chọn thứ hai" works when ONLY one unambiguous list is pending
    hist.set_active_draft("default", 2, 100, "b1", prod_draft, database="odoo")
    ok_gen = await pipeline.analyze_input("chọn thứ hai", ctx, ops.session(ctx))
    assert ok_gen.tool_name == "business.purchase_create"
    assert ok_gen.parameters["lines"][0]["product_query"] == "Bàn làm việc [ID 21]"

    # 7. Single-item list out-of-range with typed phrase -> CLARIFY, 0 calls
    single_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10}, "lines": []},
        "pending_lines": [{"product_query": "Bàn", "quantity": 2.0, "choices": ["Bàn làm việc [ID 20]"]}],
        "draft_id": "d_single",
        "version": 1,
    }
    hist.set_active_draft("default", 2, 100, "b1", single_draft, database="odoo")
    calls_before_single = len(gateway_calls)
    oor = await pipeline.analyze_input("chọn sản phẩm thứ hai", ctx, ops.session(ctx))
    assert oor.intent_type == IntentType.CLARIFY
    assert "chỉ có 1" in (oor.clarification_prompt or "").lower()
    assert len(gateway_calls) == calls_before_single

    # 8. Optional-field collect stage must NOT let "chọn nhà cung cấp thứ hai" pick currency #2
    opt_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {"values": {"partner_id": 10}, "lines": [{"product_id": 20, "quantity": 2.0}]},
        "optional_fields": {
            "stage": "collect",
            "queue": [],
            "current": "currency_id",
            "options": [{"id": 23, "label": "VND"}, {"id": 2, "label": "USD"}],
        },
        "draft_id": "d_opt",
        "version": 1,
    }
    hist.set_active_draft("default", 2, 100, "b1", opt_draft, database="odoo")
    opt_out = await purchase_optional.handle_reply("chọn nhà cung cấp thứ hai", ctx)
    assert ops.session(ctx)["active_draft"]["business_data"]["values"].get("currency_id") is None
    assert "tiền tệ" in opt_out[0].lower() or "danh sách" in opt_out[0].lower()
