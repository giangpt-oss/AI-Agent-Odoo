import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import get_settings
from app.domain.gateway_context import GatewayUserContext
from app.domain.intent_schema import IntentAnalysisResult
from app.services.natural_pipeline import NaturalPipeline


@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    "Tìm tệp Quy_che_cong_ty_hopita trên drive",
    "Cho tôi biết quy chế công ty Hopita trên drive",
    "Chuẩn bị bản nháp Gmail cho đối tác Trần Minh Trúc trong Odoo",
])
async def test_explicit_workspace_request_leaves_open_quotation(monkeypatch, text):
    monkeypatch.setattr(get_settings(), "ENABLE_QUOTATIONS", True)
    monkeypatch.setattr(get_settings(), "ENABLE_TWO_STAGE_ROUTER", False)
    pipeline = NaturalPipeline()
    expected = IntentAnalysisResult(intent_type="read", tool_name="knowledge.query",
                                    parameters={"query": text})
    general = AsyncMock(return_value=expected)
    quote = AsyncMock(side_effect=AssertionError("New topic reached quotation parser"))
    monkeypatch.setattr(pipeline, "_dispatch_with_llm", general)
    monkeypatch.setattr(pipeline, "_dispatch_quote_turn", quote)
    session = {"active_draft": {"draft_type": "quotation", "draft_id": "saved-quote"}}
    context = GatewayUserContext(user_id=1)

    assert await pipeline.analyze_input(text, context, session) == expected
    general.assert_awaited_once()
    assert not general.await_args.args[2].get("active_draft")
    assert session["active_draft"]["draft_id"] == "saved-quote"


@pytest.mark.asyncio
async def test_workspace_command_uses_fast_path_with_open_quotation(monkeypatch):
    monkeypatch.setattr(get_settings(), "ENABLE_QUOTATIONS", True)
    pipeline = NaturalPipeline()
    dispatch = AsyncMock(side_effect=AssertionError("Slash command reached the model"))
    monkeypatch.setattr(pipeline, "_dispatch_with_llm", dispatch)
    session = {"active_draft": {"draft_type": "quotation", "draft_id": "saved-quote"}}

    result = await pipeline.analyze_input(
        "/workspace drive files.list", GatewayUserContext(user_id=1), session,
    )

    assert result.tool_name == "workspace.drive.read"
    assert result.parameters["method"] == "files.list"
    dispatch.assert_not_called()


@pytest.mark.asyncio
async def test_groq_uses_requested_response_schema(monkeypatch):
    import openai
    from app.business.quote_schema import QuoteTurn
    from app.services import natural_pipeline

    settings = SimpleNamespace(
        DEFAULT_LLM_PROVIDER="groq", GROQ_API_KEY="synthetic",
        OPENAI_API_KEY="", GEMINI_API_KEY="", GROQ_BASE_URL="https://test.invalid",
        INTENT_LLM_MODEL="openai/gpt-oss-120b", DEFAULT_LLM_MODEL="",
    )
    monkeypatch.setattr(natural_pipeline, "get_settings", lambda: settings)
    client = MagicMock()
    client.chat.completions.create.return_value.choices = [
        SimpleNamespace(message=SimpleNamespace(content='{"action":"other"}')),
    ]
    monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: client)
    schema = QuoteTurn.model_json_schema()
    result = await NaturalPipeline()._call_gemini_raw("Extract quotation", schema)

    assert json.loads(result) == {"action": "other"}
    prompt = client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert json.dumps(schema, ensure_ascii=False) in prompt
    assert "intent_type:" not in prompt


@pytest.mark.asyncio
async def test_p13_purchase_draft_drive_detour_and_resume_preserves_state_and_disambiguates_multiple(tmp_path, monkeypatch):
    """P1.3: mid-PO 'tìm hợp đồng trên Drive' does not corrupt PO draft; 'quay lại đơn mua' resumes or prompts if multiple."""
    from app.business import operations as ops, workflow
    from app.services.confirmation_service import ConfirmationService
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.turn_router import _allowed_domains_for_context

    hist = ConversationHistoryStore(str(tmp_path / "p13_hist.db"))
    conf = ConfirmationService(tmp_path / "p13_conf.db")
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
        permissions={"workspace.drive.read", "purchases.create"},
    )
    # TurnRouter domain filter must recognize workspace.drive.* permissions
    assert "drive" in _allowed_domains_for_context(ctx)

    # Seed an active purchase draft with supplier, product, quantity
    po_draft = {
        "draft_type": "business",
        "business_action": "business.purchases.create",
        "business_data": {
            "values": {"partner_id": 10},
            "lines": [{"product_id": 20, "quantity": 3.0}],
        },
        "draft_id": "po_draft_1",
        "version": 2,
    }
    hist.set_active_draft("default", 2, 100, "b1", po_draft, database="odoo")

    pipeline = NaturalPipeline()
    drive_expected = IntentAnalysisResult(
        intent_type="read",
        tool_name="knowledge.query",
        parameters={"query": "tìm hợp đồng trên Drive"},
    )
    general_dispatch = AsyncMock(return_value=drive_expected)
    monkeypatch.setattr(pipeline, "_dispatch_with_llm", general_dispatch)

    # 1. Detour: "tìm hợp đồng trên Drive" -> routes to Drive without turning query into a PO line
    sess1 = ops.session(ctx)
    res_drive = await pipeline.analyze_input("tìm hợp đồng trên Drive", ctx, sess1)
    assert res_drive.tool_name == "knowledge.query"
    general_dispatch.assert_awaited_once()
    assert not general_dispatch.await_args.args[2].get("active_draft")
    # Draft supplier, product, quantity remain intact
    saved_after_detour = ops.session(ctx)["active_draft"]
    assert saved_after_detour["business_data"]["values"]["partner_id"] == 10
    assert saved_after_detour["business_data"]["lines"] == [{"product_id": 20, "quantity": 3.0}]

    # 2. Resume: "quay lại đơn mua" -> deterministically resumes current PO draft (0 LLM calls, preserves data)
    general_dispatch.reset_mock()
    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(side_effect=AssertionError("Resume should not call LLM")))
    res_resume = await pipeline.analyze_input("quay lại đơn mua", ctx, ops.session(ctx))
    assert res_resume.tool_name == "business.preview"
    assert res_resume.intent_type == "prepare_write"
    general_dispatch.assert_not_awaited()
    assert ops.session(ctx)["active_draft"]["business_data"]["values"]["partner_id"] == 10
    assert ops.session(ctx)["active_draft"]["business_data"]["lines"] == [{"product_id": 20, "quantity": 3.0}]

    # 3. Multiple available purchase drafts -> "quay lại đơn mua" MUST prompt user to choose which draft
    conf.create_confirmation(
        user_id=2, chat_id=100, telegram_binding_id="b1",
        action="business.purchases.create", arguments={"prepared_id": "bp_a"},
        preview_text="Tạo RFQ mua\n- Nhà cung cấp: Công ty An Phát",
        owner_key=ctx.owner_key, draft_id="po_draft_1", draft_version=2, telegram_user_id=200,
    )
    conf.create_confirmation(
        user_id=2, chat_id=100, telegram_binding_id="b1",
        action="business.purchases.create", arguments={"prepared_id": "bp_b"},
        preview_text="Tạo RFQ mua\n- Nhà cung cấp: Công ty Bình Minh",
        owner_key=ctx.owner_key, draft_id="po_draft_2", draft_version=1, telegram_user_id=200,
    )
    res_multi = await pipeline.analyze_input("quay lại đơn mua", ctx, ops.session(ctx))
    assert res_multi.intent_type == "clarify"
    assert "chọn" in (res_multi.clarification_prompt or "").lower()
    assert "An Phát" in (res_multi.clarification_prompt or "")
    assert "Bình Minh" in (res_multi.clarification_prompt or "")
