from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain.gateway_context import GatewayUserContext
from app.services import natural_pipeline as np_mod


def _ctx():
    return GatewayUserContext(
        user_id=2,
        tenant="https://odoo.invalid",
        database="db",
        odoo_uid=27,
        telegram_user_id=5861356771,
        chat_id=5861356771,
        telegram_binding_id="bind",
    )


@pytest.mark.asyncio
async def test_rag_summary_escapes_active_quotation_draft(monkeypatch):
    pipeline = np_mod.NaturalPipeline()
    dispatched = {}

    async def fake_dispatch(text, context, session_context, domains=None):
        dispatched["text"] = text
        dispatched["has_draft"] = "active_draft" in (session_context or {})
        return np_mod.IntentAnalysisResult(
            intent_type=np_mod.IntentType.READ,
            tool_name="knowledge.query",
            parameters={"query": text},
        )

    monkeypatch.setattr(pipeline, "_dispatch_with_llm", fake_dispatch)
    monkeypatch.setattr(pipeline, "_route_two_stage", AsyncMock(return_value=None))
    monkeypatch.setattr(
        np_mod,
        "get_settings",
        lambda: SimpleNamespace(
            ENABLE_BUSINESS_ACTIONS=True,
            ENABLE_QUOTATIONS=True,
            ENABLE_TWO_STAGE_ROUTER=False,
        ),
    )

    session = {
        "active_draft": {
            "draft_type": "quotation",
            "draft_id": "q1",
            "version": 2,
            "quotation_data": {"partner_id": 1},
        },
        "history": [],
    }
    res = await pipeline.analyze_input("Chính sách nghỉ phép của công ty là gì?", _ctx(), session)
    assert res.tool_name == "knowledge.query"
    assert dispatched["text"] == "Chính sách nghỉ phép của công ty là gì?"
    assert dispatched["has_draft"] is False


@pytest.mark.asyncio
async def test_rag_summary_escapes_active_purchase_optional_draft(monkeypatch):
    pipeline = np_mod.NaturalPipeline()
    dispatched = {}

    async def fake_dispatch(text, context, session_context, domains=None):
        dispatched["text"] = text
        dispatched["has_draft"] = "active_draft" in (session_context or {})
        return np_mod.IntentAnalysisResult(
            intent_type=np_mod.IntentType.READ,
            tool_name="knowledge.query",
            parameters={"query": text},
        )

    monkeypatch.setattr(pipeline, "_dispatch_with_llm", fake_dispatch)
    monkeypatch.setattr(pipeline, "_route_two_stage", AsyncMock(return_value=None))
    monkeypatch.setattr(
        np_mod,
        "get_settings",
        lambda: SimpleNamespace(
            ENABLE_BUSINESS_ACTIONS=True,
            ENABLE_QUOTATIONS=True,
            ENABLE_TWO_STAGE_ROUTER=False,
        ),
    )

    session = {
        "active_draft": {
            "draft_type": "business",
            "business_action": "business.purchases.create",
            "optional_stage": "menu",
        },
        "history": [],
    }
    res = await pipeline.analyze_input("Chính sách nghỉ phép của công ty là gì?", _ctx(), session)
    assert res.tool_name == "knowledge.query"
    assert dispatched["has_draft"] is False


@pytest.mark.asyncio
async def test_drive_read_followup_recovers_topic_from_history(monkeypatch):
    pipeline = np_mod.NaturalPipeline()
    monkeypatch.setattr(
        np_mod,
        "get_settings",
        lambda: SimpleNamespace(
            ENABLE_BUSINESS_ACTIONS=True,
            ENABLE_QUOTATIONS=True,
            ENABLE_TWO_STAGE_ROUTER=False,
        ),
    )
    session = {
        "history": [
            {"role": "user", "content": "Tóm tắt nội dung của MAD-FLOW"},
            {"role": "assistant", "content": "Báo giá S00157..."},
            {"role": "user", "content": "không phải báo giá"},
            {"role": "assistant", "content": "Đã rõ! Bạn cần tôi hỗ trợ thêm gì không?"},
        ]
    }
    res = await pipeline.analyze_input("tôi bảo đọc nội dung file drive cơ mà", _ctx(), session)
    assert res.intent_type == np_mod.IntentType.READ
    assert res.tool_name == "knowledge.query"
    assert res.parameters == {"query": "Tóm tắt nội dung của MAD-FLOW"}


@pytest.mark.asyncio
async def test_odoo_product_not_found_falls_back_to_drive_rag(monkeypatch):
    from app.services.executor_handlers.read import ReadHandler

    class _DummyRead(ReadHandler):
        def __init__(self):
            self.registry = SimpleNamespace(
                get_tool=lambda name: SimpleNamespace(required_permission=None),
            )
            self.gateway_client = SimpleNamespace(
                query_odoo=AsyncMock(return_value={"status": "OK", "items": [], "total_count": 0}),
            )
            self.conversation_history_store = SimpleNamespace(set_last_read_data=lambda *a, **k: None)

        def _handle_odoo_query_error(self, res, label):
            return None

        def _format_odoo_products(self, items, query, total_count=0, count_only=False):
            return "Không tìm thấy sản phẩm trên Odoo."

    async def fake_answer_from_drive(question, context):
        assert "sản phẩm A" in question
        return ["Giá sản phẩm A là 15.000.000 VND [Nguồn [1]: BangGia_B.pdf].\n\nTệp nguồn trên Google Drive\n[1] BangGia_B.pdf – https://drive.google.com/open?id=fileB"]

    import app.knowledge.drive as drive_mod

    monkeypatch.setattr(drive_mod, "answer_from_drive", fake_answer_from_drive)
    dummy = _DummyRead()
    intent = np_mod.IntentAnalysisResult(
        intent_type=np_mod.IntentType.READ,
        tool_name="odoo.products.search",
        parameters={"query": "sản phẩm A"},
    )
    msgs = await dummy._handle_read(
        intent,
        _ctx(),
        5861356771,
        {},
        10.0,
        history=[{"role": "user", "content": "Giá của sản phẩm A là bao nhiêu?"}],
    )
    assert len(msgs) == 1
    assert "BangGia_B.pdf" in msgs[0]
    assert "15.000.000 VND" in msgs[0]


@pytest.mark.asyncio
async def test_summarize_named_report_routes_directly_to_knowledge_query(monkeypatch):
    pipeline = np_mod.NaturalPipeline()
    monkeypatch.setattr(
        np_mod,
        "get_settings",
        lambda: SimpleNamespace(
            ENABLE_BUSINESS_ACTIONS=True,
            ENABLE_QUOTATIONS=True,
            ENABLE_TWO_STAGE_ROUTER=False,
        ),
    )
    res = await pipeline.analyze_input("Tóm tắt nội dung báo cáo PPNLKH", _ctx(), {"history": []})
    assert res.intent_type == np_mod.IntentType.READ
    assert res.tool_name == "knowledge.query"
    assert res.parameters == {"query": "Tóm tắt nội dung báo cáo PPNLKH"}


@pytest.mark.asyncio
async def test_drive_answer_formats_single_clean_source_name_without_links(monkeypatch):
    from app.knowledge import drive as drive_mod
    from app.knowledge.models import SearchResult

    evidence = [
        SearchResult(
            chunk_id="c1",
            source_id="f1",
            title="Báo cáo PPNLKH.pdf",
            content="Nội dung 1",
            score=1.0,
            source={"url": "https://drive.google.com/open?id=f1"},
        ),
        SearchResult(
            chunk_id="c2",
            source_id="f1",
            title="Báo cáo PPNLKH.pdf",
            content="Nội dung 2",
            score=0.9,
            source={"url": "https://drive.google.com/open?id=f1"},
        ),
    ]

    async def fake_answer(prompt, ev):
        return (
            "- Mục 1 có giá trị A [Nguồn [1]: Báo cáo PPNLKH.pdf].\n"
            "- Mục 2 có giá trị B [Nguồn [2]: Báo cáo PPNLKH.pdf].",
            ev,
        )

    monkeypatch.setattr(drive_mod.rag_service, "answer_from_evidence", fake_answer)
    msgs = await drive_mod._answer_from_evidence("Tóm tắt báo cáo", evidence)
    assert len(msgs) == 1
    assert "[Nguồn" not in msgs[0]
    assert "https://drive.google.com" not in msgs[0]
    assert msgs[0].endswith("\n\nNguồn: Báo cáo PPNLKH.pdf")


@pytest.mark.asyncio
async def test_odoo_partner_not_found_falls_back_to_drive_rag(monkeypatch):
    from app.services.executor_handlers.read import ReadHandler

    class _DummyRead(ReadHandler):
        def __init__(self):
            self.registry = SimpleNamespace(
                get_tool=lambda name: SimpleNamespace(required_permission=None),
            )
            self.gateway_client = SimpleNamespace(
                query_odoo=AsyncMock(return_value={"status": "OK", "items": [], "total_count": 0}),
            )
            self.conversation_history_store = SimpleNamespace(set_last_read_data=lambda *a, **k: None)

        def _handle_odoo_query_error(self, res, label):
            return None

        def _format_odoo_partners(self, items, query, total_count=0, count_only=False):
            return "Không tìm thấy khách hàng trên Odoo."

    async def fake_answer_from_drive(question, context):
        assert "Lê Giáp" in question
        return ["Địa chỉ khách hàng Lê Giáp: 123 Nguyễn Trãi, Hà Nội.\n\nNguồn: [HM] Contact Templates"]

    import app.knowledge.drive as drive_mod

    monkeypatch.setattr(drive_mod, "answer_from_drive", fake_answer_from_drive)
    dummy = _DummyRead()
    intent = np_mod.IntentAnalysisResult(
        intent_type=np_mod.IntentType.READ,
        tool_name="odoo.partners.search",
        parameters={"query": "Lê Giáp"},
    )
    msgs = await dummy._handle_read(
        intent,
        _ctx(),
        5861356771,
        {},
        10.0,
        history=[{"role": "user", "content": "cho tôi biết thông tin địa chỉ của khách hàng Lê Giáp"}],
    )
    assert len(msgs) == 1
    assert "[HM] Contact Templates" in msgs[0]
    assert "123 Nguyễn Trãi" in msgs[0]




