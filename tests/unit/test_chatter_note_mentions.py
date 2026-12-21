"""Unit tests for Agent note @mention schema, forwarding, and preview formatting."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.business.chatter_schema import ChatterOptions, ChatterTurn
from app.business.operations import preview_text
from app.domain.intent_schema import IntentType
from app.services.natural_pipeline import NaturalPipeline


def test_chatter_options_accepts_mention_queries_and_ids():
    turn = ChatterTurn(
        quotation_name='S00157',
        action='note',
        options=ChatterOptions(
            body='@Minh kiểm tra giúp đơn này',
            mention_queries=['Minh'],
            mention_ids=[42],
        ),
    )

    assert turn.options is not None
    assert turn.options.mention_queries == ['Minh']
    assert turn.options.mention_ids == [42]


def test_preview_text_renders_note_mentions():
    text = preview_text(
        {
            'title': 'Ghi chú báo giá',
            'target': {'id': 77, 'name': 'S00157'},
            'body': '@Minh kiểm tra giúp đơn này',
            'mentions': ['Nguyễn Văn Minh', 'Giang Phạm Trường'],
            'notice': 'Ghi chú sẽ được lưu trên báo giá và thông báo cho người được tag trên Odoo.',
        },
        business_action='business.sales.note',
    )

    assert 'Tag người liên quan: @Nguyễn Văn Minh, @Giang Phạm Trường' in text
    assert 'Nội dung: @Minh kiểm tra giúp đơn này' in text


def test_dispatch_quote_chatter_forwards_mention_queries():
    async def _run():
        pipeline = NaturalPipeline.__new__(NaturalPipeline)
        extracted = ChatterTurn(
            quotation_name='S00157',
            action='note',
            options=ChatterOptions(
                body='@Minh kiểm tra giúp đơn S00157',
                mention_queries=['Minh'],
            ),
        )
        with patch.object(
            pipeline,
            '_call_gemini_raw',
            new=AsyncMock(return_value=extracted.model_dump_json()),
        ):
            return await pipeline._dispatch_quote_chatter(
                'ghi chú lên báo giá S00157 tag @Minh kiểm tra giúp',
                context=SimpleNamespace(owner_key='u1', company_id=1, timezone='Asia/Ho_Chi_Minh'),
                session_context={},
            )

    result = asyncio.run(_run())
    assert result.intent_type == IntentType.READ
    assert result.tool_name == 'business.quotation_chatter'
    assert result.parameters['action'] == 'note'
    assert result.parameters['options']['mention_queries'] == ['Minh']
    assert result.parameters['options']['body'] == '@Minh kiểm tra giúp đơn S00157'


def test_looks_like_quote_chatter_continues_incomplete_note_draft_and_at_tag():
    from app.business.operations import looks_like_quote_chatter

    incomplete_note_draft = {
        'draft_type': 'business',
        'business_action': 'business.sales.note',
        'business_data': {'target_id': 188, 'options': {}},
    }
    assert looks_like_quote_chatter('Tag Trần Minh Trức với nội dung : hello', incomplete_note_draft) is True
    assert looks_like_quote_chatter('Khách hẹn thứ 6 tuần này giao hàng', incomplete_note_draft) is True
    assert looks_like_quote_chatter('Hủy bản nháp', incomplete_note_draft) is False
    assert looks_like_quote_chatter('Soạn email gửi khách hàng', incomplete_note_draft) is False

    active_quote_draft = {'draft_type': 'quotation', 'draft_id': 'quote_123'}
    assert looks_like_quote_chatter('@tag Trần Minh Trúc với nội dung hello', active_quote_draft) is True


def test_analyze_input_follow_up_note_body_never_becomes_email_draft():
    from app.domain.gateway_context import GatewayUserContext

    async def _run():
        pipeline = NaturalPipeline()
        extracted = ChatterTurn(
            quotation_name='S00188',
            action='note',
            options=ChatterOptions(
                body='hello',
                mention_queries=['Trần Minh Trức'],
            ),
        )
        ctx = GatewayUserContext(
            user_id=2,
            telegram_user_id=5861356771,
            chat_id=5861356771,
            telegram_binding_id='tg_bind_test',
            tenant='https://example.odoo.com',
            database='db1',
            odoo_uid=27,
            permissions=['odoo.read', 'sales.read', 'sales.write', 'gmail.write', 'tasks.write'],
        )
        session_ctx = {
            'active_draft': {
                'draft_type': 'business',
                'business_action': 'business.sales.note',
                'business_data': {'target_id': 188, 'options': {}, 'company_id': 1},
            },
            'last_read': {
                'quotation_chatter_target': {'name': 'S00188', 'company_id': [1, 'Hải Minh']},
            },
            'history': [
                {'role': 'user', 'content': 'Tạo ghi chú cho báo giá S00188'},
                {'role': 'assistant', 'content': 'Cần bổ sung thông tin:\nNội dung\nChưa thay đổi Odoo.'},
            ],
        }
        with patch('app.services.natural_pipeline.get_settings') as mock_settings, patch.object(
            pipeline,
            '_call_gemini_raw',
            new=AsyncMock(return_value=extracted.model_dump_json()),
        ):
            mock_settings.return_value = SimpleNamespace(
                ENABLE_QUOTATIONS=True,
                ENABLE_QUOTATION_APPROVAL_FLOW=True,
                ENABLE_BUSINESS_ACTIONS=True,
                ENABLE_REPORTING=False,
                ENABLE_TWO_STAGE_ROUTER=True,
                GEMINI_API_KEY='test-key',
            )
            return await pipeline.analyze_input(
                'Tag Trần Minh Trức với nội dung : hello',
                context=ctx,
                session_context=session_ctx,
            )

    res = asyncio.run(_run())
    assert res.intent_type == IntentType.READ
    assert res.tool_name == 'business.quotation_chatter'
    assert res.parameters['quotation_name'] == 'S00188'
    assert res.parameters['action'] == 'note'
    assert res.parameters['options']['body'] == 'hello'
    assert res.parameters['options']['mention_queries'] == ['Trần Minh Trức']


def test_cancel_draft_handles_task_business_and_draft_action_cancel(tmp_path):
    from app.domain.gateway_context import GatewayUserContext
    from app.domain.intent_schema import DraftPayload, IntentAnalysisResult
    from app.services.confirmation_service import ConfirmationService
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.executor_handlers.prepare_write import PrepareWriteHandler

    store = ConversationHistoryStore(db_path=str(tmp_path / 'ctx.db'))
    conf_svc = ConfirmationService(db_path=tmp_path / 'conf.db')
    handler = PrepareWriteHandler.__new__(PrepareWriteHandler)
    handler.conversation_history_store = store
    handler.confirmation_service = conf_svc

    ctx = GatewayUserContext(
        user_id=2,
        telegram_user_id=100,
        chat_id=100,
        telegram_binding_id='bind_1',
        tenant='https://example.odoo.com',
        database='db1',
        odoo_uid=27,
        permissions=[],
    )

    saved_q = store.set_active_draft(
        ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id,
        {'draft_type': 'quotation', 'draft_id': 'quote_old', 'version': 21},
        database=ctx.database,
    )
    assert saved_q['version'] == 21

    # Switching draft_type from quotation -> task must mint a fresh draft_id and reset version=1
    saved_t = store.set_active_draft(
        ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id,
        {'draft_type': 'task', 'draft_action': 'create', 'draft_id': None, 'version': 1, 'content': 'Việc thử nghiệm'},
        database=ctx.database,
    )
    assert saved_t['version'] == 1
    assert saved_t['draft_id'] != 'quote_old'

    # draft_action='cancel' in _handle_draft must clear active_draft instead of saving v2
    cancel_intent = IntentAnalysisResult(
        intent_type=IntentType.DRAFT,
        draft=DraftPayload(draft_type='task', draft_action='cancel', content='Việc thử nghiệm'),
    )
    msgs = handler._handle_draft(cancel_intent, ctx, ctx.chat_id)
    assert msgs == ['Đã hủy bản nháp công việc hiện tại.']
    assert store.get_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database) is None
