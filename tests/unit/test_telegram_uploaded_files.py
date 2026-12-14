import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.api.v1.internal import UploadedFilePayload, _parse_uploaded_telegram_files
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


def test_parse_uploaded_telegram_files_extracts_text_safely():
    content = "BÁO GIÁ MẪU\nSản phẩm: Máy ET800\nSố lượng: 5".encode("utf-8")
    parsed = _parse_uploaded_telegram_files([
        UploadedFilePayload(
            filename="bao_gia.txt",
            mime_type="text/plain",
            content_base64=base64.b64encode(content).decode("ascii"),
        )
    ])
    assert len(parsed) == 1
    assert parsed[0]["filename"] == "bao_gia.txt"
    assert parsed[0]["file_type"] == "text"
    assert "Máy ET800" in parsed[0]["text_content"]


@pytest.mark.asyncio
async def test_uploaded_file_summary_routes_to_telegram_file_read_without_quote_hijack(monkeypatch):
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
        "_has_uploaded_files": True,
        "active_draft": {"draft_type": "quotation", "draft_id": "q_old", "version": 1},
        "last_read": {
            "telegram_uploaded_file": [
                {"filename": "bao_gia_cu.pdf", "text_content": "Khách hàng cũ: ABC\nET800 x 5"}
            ]
        },
        "history": [],
    }
    res = await pipeline.analyze_input("Đọc và tóm tắt nội dung tệp bao_gia_cu.pdf", _ctx(), session)
    assert res.intent_type == np_mod.IntentType.READ
    assert res.tool_name == "telegram.file.read"


@pytest.mark.asyncio
async def test_create_similar_quotation_from_uploaded_file_overrides_customer(monkeypatch):
    pipeline = np_mod.NaturalPipeline()
    captured = {}

    async def fake_llm(prompt, response_schema=None, timeout_seconds=None):
        captured["prompt"] = prompt
        return json.dumps({
            "action": "start",
            "customer_query": "Công ty ABC",
            "pricelist_query": "KH thương mại",
            "payment_term_query": "Thanh toán ngay",
            "line_updates": [{"line_index": 1, "product_query": "Máy kéo giãn ET800", "quantity": 5}],
        })

    monkeypatch.setattr(pipeline, "_call_gemini_raw", fake_llm)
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
        "_has_uploaded_files": True,
        "active_draft": {"draft_type": "quotation", "draft_id": "q_old", "version": 3},
        "last_read": {
            "telegram_uploaded_file": [
                {
                    "filename": "bao_gia_abc.pdf",
                    "text_content": "Khách hàng: Công ty ABC\nBảng giá: KH thương mại\nĐiều khoản: Thanh toán ngay\nSản phẩm: Máy kéo giãn ET800 - Số lượng: 5",
                }
            ]
        },
        "history": [],
    }
    res = await pipeline.analyze_input(
        "tạo báo giá tương tự file này nhưng đổi khách hàng là Pagani",
        _ctx(),
        session,
    )
    assert res.intent_type == np_mod.IntentType.READ
    assert res.tool_name == "sales.quotation.collect"
    assert res.parameters["action"] == "start"
    assert res.parameters["customer_query"] == "Pagani"
    assert res.parameters["line_updates"][0]["product_query"] == "Máy kéo giãn ET800"
    assert res.parameters["line_updates"][0]["quantity"] == 5
    assert "bao_gia_abc.pdf" in captured["prompt"]


@pytest.mark.asyncio
async def test_later_drive_query_does_not_collide_with_previous_uploaded_file(monkeypatch):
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
        "last_read": {
            "telegram_uploaded_file": [
                {"filename": "bao_gia_abc.pdf", "text_content": "Nội dung báo giá cũ"}
            ]
        },
        "history": [],
    }
    res = await pipeline.analyze_input("Tóm tắt nội dung báo cáo PPNLKH", _ctx(), session)
    assert res.tool_name == "knowledge.query"


@pytest.mark.asyncio
async def test_telegram_file_read_handler_returns_clean_source_footer(monkeypatch):
    from app.services.executor_handlers.read import ReadHandler
    import app.knowledge.rag as rag_mod

    class _DummyRead(ReadHandler):
        def __init__(self):
            self.registry = SimpleNamespace(
                get_tool=lambda name: SimpleNamespace(required_permission=None),
            )
            self.conversation_history_store = SimpleNamespace(
                get_session=lambda *a, **k: {
                    "last_read": {
                        "telegram_uploaded_file": [
                            {"filename": "BaoGia_Mau.pdf", "summary": "1 trang", "text_content": "Máy ET800 giá 59.700.000 VND"}
                        ]
                    }
                }
            )

    monkeypatch.setattr(rag_mod, "_configured_provider", lambda s: ("groq", "fake-key"))
    monkeypatch.setattr(rag_mod, "_model_name", lambda s, p, explicit_client=False: "fake-model")
    monkeypatch.setattr(
        rag_mod,
        "_chat_completion",
        AsyncMock(return_value=("- Máy ET800 có đơn giá 59.700.000 VND.", {})),
    )

    dummy = _DummyRead()
    intent = np_mod.IntentAnalysisResult(
        intent_type=np_mod.IntentType.READ,
        tool_name="telegram.file.read",
        parameters={"query": "Tóm tắt file này"},
    )
    msgs = await dummy._handle_read(intent, _ctx(), 5861356771, {}, 10.0)
    assert len(msgs) == 1
    assert "59.700.000 VND" in msgs[0]
    assert msgs[0].endswith("\n\nNguồn: BaoGia_Mau.pdf")
