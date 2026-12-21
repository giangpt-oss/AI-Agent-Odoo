"""Regression tests for P0/P1 audit fixes in Module AI - Agent."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_saved_interaction as saved
from app.domain.gateway_context import GatewayUserContext
from app.domain.intent_schema import IntentAnalysisResult, IntentType
from app.services.natural_pipeline import NaturalPipeline
from app.services.request_constraints import constrained_intent


@pytest.mark.parametrize("query", [
    "Liệt kê các báo giá chưa duyệt",
    "Xem đơn mua chưa xác nhận",
    "Phiếu kho nào chưa hoàn tất?",
    "Đơn mua P00012 chưa duyệt phải không?",
    "Tạo báo giá cho khách ABC, chưa gửi vội",
    "Tạo đơn mua cho NCC Hải Minh và gửi phê duyệt",
])
def test_constrained_intent_does_not_hijack_status_queries_or_draft_creation(query):
    assert constrained_intent(query, {}) is None


@pytest.mark.asyncio
async def test_saved_quote_does_not_hijack_active_stock_draft_or_unrelated_questions(monkeypatch):
    gateway = AsyncMock(side_effect=AssertionError("Must not call quotation context API"))
    monkeypatch.setattr(saved, "request", gateway)
    ctx = SimpleNamespace(tenant="t", user_id=1, chat_id=7, telegram_binding_id="b", database="db")
    store = SimpleNamespace(set_pending_clarification=lambda *a, **kw: None)

    # 1. Active stock draft line edit
    stock_session = {
        "active_draft": {"draft_type": "business", "business_action": "business.stock.create"},
        "pending_clarification": None,
    }
    assert await saved.handle("Sửa số lượng dòng 1 thành 7", ctx, stock_session, store, None) is None

    # 2. Unrelated manager question with "tăng" / "giảm"
    assert await saved.handle("Doanh thu tháng này tăng hay giảm?", ctx, {"pending_clarification": None}, store, None) is None

    # 3. Escape from quote_feedback_thread on unrelated slash command / domain
    cleared = []
    thread_store = SimpleNamespace(
        set_pending_clarification=lambda *a, **kw: cleared.append(True),
        clear_pending_clarification=lambda *a, **kw: cleared.append(True),
    )
    thread_session = {
        "pending_clarification": {
            "kind": "quote_feedback_thread", "token": "a" * 24, "name": "S00157", "opened_at": 9999999999.0,
        }
    }
    assert await saved.handle("Tạo phiếu nhập kho từ NCC An Phát", ctx, thread_session, thread_store, None) is None
    assert cleared == [True]
    gateway.assert_not_awaited()


@pytest.mark.asyncio
async def test_color_word_mau_does_not_inject_stale_uploaded_file(monkeypatch):
    pipeline = NaturalPipeline()
    captured_prompts: list[str] = []

    async def fake_gemini(prompt, response_schema=None):
        captured_prompts.append(prompt)
        return '{"action":"start","product_query":"Ghế nhựa màu xanh","quantity":5}'

    monkeypatch.setattr(pipeline, "_call_gemini_raw", fake_gemini)
    ctx = GatewayUserContext(user_id=1, tenant="t", database="d", odoo_uid=1, timezone="Asia/Ho_Chi_Minh")
    session = {
        "active_draft": {"draft_type": "quotation", "draft_id": "q1", "quotation_data": {}, "quotation_hints": {}},
        "last_read": {
            "telegram_uploaded_file": [{"filename": "OldQuote.pdf", "text_content": "SECRET_OLD_UPLOADED_PDF_CONTENT"}]
        },
    }
    res = await pipeline._dispatch_quote_turn("Thêm 5 ghế nhựa màu xanh", ctx, session)
    assert res.tool_name == "sales.quotation.collect"
    assert captured_prompts
    assert "SECRET_OLD_UPLOADED_PDF_CONTENT" not in captured_prompts[0]
