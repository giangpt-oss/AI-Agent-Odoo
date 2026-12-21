from unittest.mock import AsyncMock, Mock

import pytest

from app.business import operations as ops, workflow
from app.business.slot_extractor import try_pair_pending_product
from app.domain.gateway_context import GatewayUserContext
from app.services.conversation_history_store import ConversationHistoryStore


@pytest.fixture(params=['purchases', 'stock'])
def draft(request, tmp_path, monkeypatch):
    store = ConversationHistoryStore(str(tmp_path / 'test.db'))
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(ops, 'store', store)
    monkeypatch.setattr(ops, 'allowed_action', lambda *args: True)
    monkeypatch.setattr(ops, 'invalidate', Mock())
    monkeypatch.setattr(ops, 'prepare', AsyncMock(return_value=['preview']))
    async def lookup(ctx, kind, query, *args, **kwargs):
        return (None, 'D trùng tên') if query == 'D' else (ord(query[0]), None)
    monkeypatch.setattr(ops, '_resolve_purchase_lookup', lookup)
    ctx = GatewayUserContext(1, chat_id=2, request_id='msg1')
    store.set_active_draft(None, 1, 2, None, {
        'draft_type': 'business', 'draft_id': 'test', 'version': 1,
        'business_action': f'business.{request.param}.create',
        'business_data': {'values': {'picking_type_id': 1, 'move_type': 'direct'},
                          'lines': [{'product_id': ord(c), 'quantity': 1} for c in 'AB']}})
    return ctx, ops.prepare_purchase_draft if request.param == 'purchases' else ops.prepare_stock_draft


def active(ctx):
    return ops.session(ctx)['active_draft']


@pytest.mark.asyncio
async def test_missing_target(draft):
    ctx, run = draft
    before = active(ctx)
    await run(try_pair_pending_product('Sửa số lượng thành 7', before), ctx)
    assert active(ctx) == before
    ops.prepare.assert_not_called()
    ops.invalidate.assert_not_called()


@pytest.mark.asyncio
async def test_append_replay_remove_edit_replace(draft):
    ctx, run = draft
    patch = try_pair_pending_product('Thêm 3 C', active(ctx))
    await run(patch, ctx)
    saved = active(ctx)
    assert len(saved['business_data']['lines']) == 3
    await run(patch, ctx)
    assert active(ctx) == saved
    assert ops.prepare.call_count == 1
    ctx.request_id = 'msg2'
    await run(dict(patch, expected_revision=saved['version']-1), ctx)
    assert active(ctx) == saved
    a, b, c = saved['line_ids']
    await run(try_pair_pending_product('Xóa dòng 2', active(ctx)), ctx)
    assert active(ctx)['line_ids'] == [a, c]
    ctx.request_id = 'msg3'
    await run({'action': 'update', 'line_id': a, 'revise_quantity': 7}, ctx)
    assert [l['quantity'] for l in active(ctx)['business_data']['lines']] == [7, 3]
    ctx.request_id = 'msg4'
    ctx.user_text = 'Thay toàn bộ bằng 3 C'
    await run(try_pair_pending_product(ctx.user_text, active(ctx)), ctx)
    assert len(active(ctx)['business_data']['lines']) == 1


@pytest.mark.asyncio
async def test_partial_resolution(draft):
    ctx, run = draft
    patch = {'action': 'update', 'lines': [{'product_query': q, 'quantity': 3} for q in 'CD']}
    await run(patch, ctx)
    saved = active(ctx)
    assert len(saved['business_data']['lines']) == 3
    ops.prepare.assert_not_called()
    ctx.request_id = 'msg2'
    await run({'action': 'update', 'lines': [{'product_query': 'D2', 'quantity': 3}]}, ctx)
    await run(patch, ctx)
    assert [l['product_id'] for l in active(ctx)['business_data']['lines']] == list(map(ord, 'ABCD'))
    assert ops.prepare.call_count == 1


@pytest.mark.asyncio
async def test_choose_duplicate_by_identity_and_replay(draft, monkeypatch):
    ctx, run = draft
    choices = ['D [ID 4]', 'D [ID 5]']
    async def lookup(ctx, kind, query, *args, **kwargs):
        if query == 'D':
            return None, ops.OptionButtonsMessage('Chọn D', choices)
        return (5 if query == choices[1] else 3), None
    monkeypatch.setattr(ops, '_resolve_purchase_lookup', lookup)
    patch = try_pair_pending_product('Thêm 3 C và 2 D', active(ctx))
    await run(patch, ctx)
    ops.prepare.assert_not_called()
    ctx.request_id = 'choice'
    await run(try_pair_pending_product(choices[1], active(ctx)), ctx)
    saved = active(ctx)
    assert saved['business_data']['lines'][2:] == [{'product_id': 3, 'quantity': 3}, {'product_id': 5, 'quantity': 2}]
    assert not saved['pending_lines']
    ctx.request_id = 'msg1'
    await run(patch, ctx)
    assert saved == active(ctx)
    assert ops.prepare.call_count == 1


@pytest.mark.asyncio
async def test_saved_duplicate_product_requires_line_id(monkeypatch):
    lines = [{'id': i, 'product_id': [4, 'A'], 'price_unit': i, 'date_planned': f'2026-12-0{i}'} for i in (1, 2)]
    monkeypatch.setattr(ops, 'request', AsyncMock(return_value={'items': [{'id': 5, 'name': 'P1', 'lines': lines}]}))
    monkeypatch.setattr(ops, '_resolve_purchase_lookup', AsyncMock(return_value=(4, None)))
    monkeypatch.setattr(ops, 'read', AsyncMock())
    params = {'purchase_name': 'P1', 'lines': [{'product_query': 'A', 'quantity': 7}]}
    await ops.prepare_purchase_update(params, None)
    ops.read.assert_not_called()
    params['lines'][0]['id'] = 2
    await ops.prepare_purchase_update(params, None)
    assert ops.read.call_args.args[1]['data']['lines'][0]['id'] == 2
