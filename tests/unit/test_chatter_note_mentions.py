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
