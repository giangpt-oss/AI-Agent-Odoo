"""No Odoo writes: verify PDF selection remains bound through the next chat turn."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import quote_saved_interaction as saved
from app.business import quote_optional
from app.business.quote_local import interpret


class Store:
    def __init__(self):
        self.pending = None

    def set_pending_clarification(self, *args, **kwargs):
        self.pending = args[4]

    def clear_pending_clarification(self, *args, **kwargs):
        self.pending = None


@pytest.mark.asyncio
async def test_saved_quote_menu_reads_same_order_values_and_number_opens_current(monkeypatch):
    token = 'f' * 24
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db', timezone='Asia/Ho_Chi_Minh')
    store = Store()
    async def gateway(_context, method, path, payload):
        assert method == 'POST' and path == 'quotations/pdf-open'
        return {'status': 'OK', 'order_id': 97, 'name': 'S00097', 'version': 'v2',
                'lines': [], 'optional_items': {
                    'user_id': {'value': 29, 'label': 'Trần Minh Trúc'},
                    'require_payment': {'value': False, 'label': False},
                    'team_id': {'value': 31, 'label': 'Bán lẻ - HN'}}}
    async def metadata(_context, method, path, params):
        assert method == 'GET' and path == 'quotations/optional-metadata'
        return {'available': True, 'type': 'many2one'}
    monkeypatch.setattr(saved, 'request', gateway)
    monkeypatch.setattr(quote_optional, 'request', metadata)
    menu = (await saved.handle('/quote_edit ' + token, context, {}, store, None))[0]
    assert '1. Nhân viên sales: Trần Minh Trúc' in menu
    assert '2. Bộ phận sales: Bán lẻ - HN' in menu
    assert '4. Thanh toán online: Tắt' in menu
    question = (await saved.handle('2', context, {'pending_clarification': store.pending}, store, None))[0]
    assert 'Giá trị hiện tại của Bộ phận sales: Bán lẻ - HN' in question
    assert store.pending['optional_field'] == 'team_id'


@pytest.mark.asyncio
async def test_telegram_approval_uses_gateway_confirmed_result(monkeypatch):
    token = 'e' * 24
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='binding', database='db')
    calls = []
    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return {'status': 'approved', 'message':
                'Báo giá S00133 đã được phê duyệt và chuyển thành đơn bán hàng.'}
    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('/quote_grant ' + token, context, {}, Store(), None)
    assert reply == ['Báo giá S00133 đã được phê duyệt và chuyển thành đơn bán hàng.']
    assert calls == [('POST', 'quotations/approval-decision', {'token': token})]


@pytest.mark.asyncio
async def test_pdf_button_edit_uses_selected_record_and_line(monkeypatch):
    token = 'a' * 24
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db')
    store = Store()
    observed = []
    async def gateway(_context, _method, path, payload):
        observed.append((path, payload))
        if path == 'quotations/pdf-open':
            return {'status': 'OK', 'order_id': 97, 'name': 'S00097',
                'version': '2026-11-16 10:00:00', 'lines': [
                    {'id': 31, 'product_id': [22, 'Bao tay'], 'product_uom_qty': 2}]}
        return {'status': 'sent', 'order_id': 97, 'name': 'S00097'}
    monkeypatch.setattr(saved, 'request', gateway)
    pipeline = SimpleNamespace(_call_gemini_raw=AsyncMock(side_effect=RuntimeError('offline')))
    opened = await saved.handle('/quote_edit ' + token, context, {}, store, pipeline)
    assert opened == ['Bạn muốn sửa gì trên báo giá S00097?']
    assert store.pending['order_id'] == 97
    result = await saved.handle('Đổi 2 Bao tay thành 3, còn lại giữ nguyên', context,
                                {'pending_clarification': store.pending}, store, pipeline)
    assert result == ['Đã sửa báo giá S00097 trên cùng bản ghi và gửi PDF mới.']
    assert observed[-1] == ('quotations/pdf-edit', {'token': token, 'line_id': 31, 'quantity': 3})
    assert store.pending is None


@pytest.mark.asyncio
async def test_sale_single_line_quantity_change_uses_selected_quote(monkeypatch):
    token = '9' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    store.pending = {'kind': 'saved_quote_edit', 'name': 'S00131', 'token': token,
                     'order_id': 130, 'version': 'v2',
                     'lines': [{'id': 401, 'product_id': [22, 'Ghế nhựa'],
                                'product_uom_qty': 2}]}
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return {'status': 'sent', 'message': 'Đã gửi PDF mới.'}

    monkeypatch.setattr(saved, 'request', gateway)
    result = await saved.handle('đổi số lượng lên 3', context,
                                {'pending_clarification': store.pending}, store,
                                SimpleNamespace(_call_gemini_raw=AsyncMock()))
    assert 'PDF mới' in result[0]
    assert calls == [('POST', 'quotations/pdf-edit',
                      {'token': token, 'line_id': 401, 'quantity': 3})]


@pytest.mark.asyncio
@pytest.mark.parametrize(('message', 'fields'), [
    ('Chỉnh đơn giá lên 1000000', {'price_unit': 1000000.0}),
    ('Chỉnh giá bán lên 1000000', {'price_unit': 1000000.0}),
    ('Chỉnh số lượng lên 4', {'quantity': 4.0}),
    ('Chỉnh đơn giá lên 1000000 và số lượng lên 4',
     {'price_unit': 1000000.0, 'quantity': 4.0}),
])
async def test_sale_line_edit_sends_only_named_fields(monkeypatch, message, fields):
    token = 'p' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    store.pending = {'kind': 'saved_quote_edit', 'name': 'S00179', 'token': token,
        'order_id': 178, 'version': 'v2', 'lines': [
            {'id': 178, 'product_id': [1355, 'Bao cuốn lưng'],
             'product_uom_qty': 4.0, 'price_unit': 0.0}]}
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return {'status': 'sent'}

    monkeypatch.setattr(saved, 'request', gateway)
    llm = AsyncMock(side_effect=AssertionError('The field is explicit'))
    result = await saved.handle(message, context,
        {'pending_clarification': store.pending}, store,
        SimpleNamespace(_call_gemini_raw=llm))
    assert 'PDF mới' in result[0]
    assert calls == [('POST', 'quotations/pdf-edit',
                      {'token': token, 'line_id': 178, **fields})]
    llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_direct_edits_use_current_pdf_and_refresh_context_after_each_edit(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    calls = []
    tokens = iter(['a' * 24, 'b' * 24])

    async def gateway(_context, method, path, payload=None):
        calls.append((method, path, payload))
        if path == 'quotations/pdf-context':
            return {'status': 'OK', 'token': next(tokens), 'name': 'S00179',
                'order_id': 178, 'version': 'v1', 'company_id': 2,
                'lines': [{'id': 178, 'product_id': [1355, 'Bao cuốn lưng'],
                           'product_uom_qty': 4.0, 'price_unit': 0.0}]}
        if path == 'quotations/approval-context':
            return {'status': 'not_found'}
        assert path == 'quotations/pdf-edit'
        return {'status': 'sent'}

    monkeypatch.setattr(saved, 'request', gateway)
    first = await saved.handle('Chỉnh số lượng lên 4', context,
        {'pending_clarification': None}, store, None)
    second = await saved.handle('Chỉnh đơn giá lên 1000000', context,
        {'pending_clarification': None}, store, None)
    assert all('PDF mới' in reply[0] for reply in (first, second))
    assert calls == [
        ('GET', 'quotations/pdf-context', {}),
        ('GET', 'quotations/approval-context', {}),
        ('POST', 'quotations/pdf-edit', {'token': 'a' * 24, 'line_id': 178, 'quantity': 4.0}),
        ('GET', 'quotations/pdf-context', {}),
        ('GET', 'quotations/approval-context', {}),
        ('POST', 'quotations/pdf-edit', {'token': 'b' * 24, 'line_id': 178, 'price_unit': 1000000.0}),
    ]
    assert store.pending is None


@pytest.mark.asyncio
async def test_direct_edit_requires_unambiguous_quote_and_line(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    calls = []
    answer = {'status': 'ambiguous', 'message': 'Bạn muốn sửa báo giá nào?'}

    async def gateway(_context, method, path, payload=None):
        calls.append((path, payload))
        if path == 'quotations/approval-context':
            return {'status': 'not_found'}
        return answer

    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('Chỉnh số lượng lên 4', context,
        {'pending_clarification': None}, store, None)
    assert 'báo giá nào' in reply[0]
    assert calls == [('quotations/pdf-context', {}),
                     ('quotations/approval-context', {})]
    answer = {'status': 'OK', 'token': 'a' * 24, 'name': 'S00179',
        'order_id': 178, 'version': 'v1', 'company_id': 2,
        'lines': [{'id': 178, 'product_id': [1, 'Bao tay'], 'product_uom_qty': 2.0},
                  {'id': 179, 'product_id': [2, 'Ghế nhựa'], 'product_uom_qty': 1.0}]}
    reply = await saved.handle('Chỉnh số lượng lên 4 cho S00179', context,
        {'pending_clarification': None}, store, None)
    assert 'dòng sản phẩm nào' in reply[0]
    assert ('quotations/pdf-context', {'name': 'S00179'}) in calls
    assert not any(path == 'quotations/pdf-edit' for path, _ in calls)
    assert store.pending['name'] == 'S00179'
    answer = {'status': 'sent'}
    selected = await saved.handle('Ghế nhựa', context,
        {'pending_clarification': store.pending}, store, None)
    assert 'PDF mới' in selected[0]
    assert calls[-1] == ('quotations/pdf-edit',
                         {'token': 'a' * 24, 'line_id': 179, 'quantity': 4.0})


@pytest.mark.asyncio
async def test_ambiguous_direct_edit_accepts_quote_code_without_retyping_change(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    calls = []
    async def gateway(_context, method, path, payload=None):
        calls.append((path, payload))
        if path == 'quotations/approval-context':
            return {'status': 'not_found'}
        if path == 'quotations/pdf-context' and not payload:
            return {'status': 'ambiguous', 'message': 'Bạn muốn sửa báo giá nào?'}
        if path == 'quotations/pdf-context':
            return {'status': 'OK', 'token': 'a' * 24, 'name': 'S00179',
                'order_id': 178, 'version': 'v1', 'company_id': 2,
                'lines': [{'id': 178, 'product_id': [1355, 'Bao cuốn lưng'],
                           'product_uom_qty': 4.0, 'price_unit': 0.0}]}
        return {'status': 'sent'}
    monkeypatch.setattr(saved, 'request', gateway)
    first = await saved.handle('Chỉnh đơn giá lên 1000000', context,
        {'pending_clarification': None}, store, None)
    assert 'báo giá nào' in first[0]
    assert store.pending['kind'] == 'saved_quote_select'
    second = await saved.handle('S00179', context,
        {'pending_clarification': store.pending}, store, None)
    assert 'PDF mới' in second[0]
    assert calls == [('quotations/pdf-context', {}),
        ('quotations/approval-context', {}),
        ('quotations/pdf-context', {'name': 'S00179'}),
        ('quotations/pdf-edit', {'token': 'a' * 24, 'line_id': 178,
                                 'price_unit': 1000000.0})]


@pytest.mark.asyncio
async def test_multiple_lines_or_unnamed_field_never_write(monkeypatch):
    token = 'm' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=1, chat_id=7,
        telegram_binding_id='sale-binding', database='db')
    store = Store()
    store.pending = {'kind': 'saved_quote_edit', 'name': 'S00179', 'token': token,
        'lines': [{'id': 178, 'product_id': [1355, 'Bao cuốn lưng'], 'product_uom_qty': 4.0},
                  {'id': 179, 'product_id': [55, 'Ghế nhựa'], 'product_uom_qty': 2.0}]}
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append(payload)
        return {'status': 'sent'}

    monkeypatch.setattr(saved, 'request', gateway)
    llm = AsyncMock(side_effect=AssertionError('No guess allowed'))
    pipeline = SimpleNamespace(_call_gemini_raw=llm)
    unclear_line = await saved.handle('Chỉnh đơn giá lên 1000000', context,
        {'pending_clarification': store.pending}, store, pipeline)
    assert 'dòng sản phẩm nào' in unclear_line[0]
    unclear_field = await saved.handle('Chỉnh lên 1000000', context,
        {'pending_clarification': store.pending}, store, pipeline)
    assert 'số lượng hay đơn giá' in unclear_field[0]
    assert calls == []
    result = await saved.handle('Chỉnh đơn giá Ghế nhựa lên 1000000', context,
        {'pending_clarification': store.pending}, store, pipeline)
    assert 'PDF mới' in result[0]
    assert calls == [{'token': token, 'line_id': 179, 'price_unit': 1000000.0}]
    llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_multiple_lines_need_target_and_feedback_is_verbatim(monkeypatch):
    token = 'b' * 24
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='binding', database='db')
    store = Store()
    observed = []
    async def gateway(_context, _method, path, payload):
        observed.append((path, payload))
        return {'status': 'recorded', 'message': 'Đã chuyển góp ý.'}
    monkeypatch.setattr(saved, 'request', gateway)
    pipeline = SimpleNamespace(_call_gemini_raw=AsyncMock(side_effect=RuntimeError('offline')))
    pending = {'kind': 'saved_quote_edit', 'name': 'S00101', 'token': token,
        'lines': [{'id': 1, 'product_id': [11, 'Bao tay']},
                  {'id': 2, 'product_id': [12, 'Khẩu trang']}]}
    reply = await saved.handle('à lấy ba cái thôi', context,
                               {'pending_clarification': pending}, store, pipeline)
    assert 'sản phẩm nào' in reply[0]
    assert not observed
    comment = 'Đổi lại số lượng vì kho chỉ còn 2 hộp; giữ nguyên giá.'
    store.pending = {'kind': 'quote_approval_feedback', 'token': token, 'name': 'S00101'}
    await saved.handle(comment, context, {'pending_clarification': store.pending}, store, pipeline)
    assert observed[-1] == ('quotations/approval-decision', {'token': token, 'feedback': comment})


@pytest.mark.asyncio
async def test_second_feedback_button_cannot_steal_pending_comment(monkeypatch):
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='binding', database='db')
    store = Store()
    store.pending = {'kind': 'quote_approval_feedback', 'token': 'a' * 24,
                     'name': 'S00097'}
    gateway = AsyncMock(side_effect=AssertionError('Must not open a second target'))
    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('/quote_feedback ' + 'b' * 24, context,
        {'pending_clarification': store.pending}, store, None)
    assert 'S00097' in reply[0]
    assert store.pending['token'] == 'a' * 24
    gateway.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_account_feedback_blocks_sale_button_until_cancelled(monkeypatch):
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db')
    store = Store()
    store.pending = {'kind': 'quote_approval_feedback', 'token': 'a' * 24,
                     'name': 'S00097'}
    gateway = AsyncMock(side_effect=AssertionError('No Gateway operation expected'))
    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('/quote_edit ' + 'b' * 24, context,
        {'pending_clarification': store.pending}, store, None)
    assert 'S00097' in reply[0]
    assert store.pending['kind'] == 'quote_approval_feedback'
    cancelled = await saved.handle('hủy', context,
        {'pending_clarification': store.pending}, store, None)
    assert 'hủy' in cancelled[0] and store.pending is None
    gateway.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('comment', ['Chỉnh số lượng lên 3', 'Đổi số lượng Ghế nhựa lên 3'])
async def test_feedback_button_binds_verbatim_comment_before_business_router(monkeypatch, comment):
    token = 'c' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    store = Store()
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        if path == 'quotations/approval-open':
            return {'status': 'OK', 'order_id': 130, 'name': 'S00131',
                    'version': 'v1', 'company_id': 1}
        return {'status': 'recorded', 'message': 'Đã chuyển góp ý.'}

    monkeypatch.setattr(saved, 'request', gateway)
    opened = await saved.handle('/quote_feedback ' + token, context, {}, store, None)
    assert 'S00131' in opened[0] and 'Hủy' in opened[0]
    assert store.pending['order_id'] == 130 and store.pending['version'] == 'v1'
    reply = await saved.handle(comment, context, {'pending_clarification': store.pending}, store, None)
    assert reply == ['Đã chuyển góp ý.']
    assert calls[-1] == ('POST', 'quotations/approval-decision', {'token': token, 'feedback': comment})
    assert store.pending['kind'] == 'quote_feedback_thread' and store.pending['name'] == 'S00131'


@pytest.mark.asyncio
async def test_approver_can_send_feedback_without_button_or_pending_state(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    calls = []

    async def gateway(_context, method, path, payload=None):
        calls.append((method, path))
        if path == 'quotations/pdf-context':
            return {'status': 'not_found'}
        if path == 'quotations/approval-context':
            return {'status': 'OK', 'token': 'a' * 24, 'name': 'S00131'}
        return {'status': 'recorded', 'message': 'Đã chuyển góp ý.'}

    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('Chỉnh số lượng lên 3', context,
        {'pending_clarification': None}, Store(), None)
    assert reply == ['Đã chuyển góp ý.']
    assert calls == [('GET', 'quotations/pdf-context'),
                     ('GET', 'quotations/approval-context'),
                     ('POST', 'quotations/approval-decision')]


@pytest.mark.asyncio
async def test_two_roles_require_choice_before_any_feedback_or_edit(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='both-roles', database='db')
    store = Store()
    calls = []
    async def gateway(_context, method, path, payload=None):
        calls.append((path, payload))
        if path == 'quotations/pdf-context':
            return {'status': 'OK', 'token': 'a' * 24, 'name': 'S00179',
                'order_id': 178, 'version': 'v1', 'lines': [
                    {'id': 178, 'product_id': [1, 'Bao tay'], 'product_uom_qty': 2}]}
        if path == 'quotations/approval-context':
            return {'status': 'OK', 'token': 'b' * 24, 'name': 'S00179'}
        return {'status': 'recorded', 'message': 'Đã ghi và chuyển góp ý.'}
    monkeypatch.setattr(saved, 'request', gateway)
    first = await saved.handle('Chỉnh số lượng lên 4', context,
        {'pending_clarification': None}, store, None)
    assert 'cả vai' in first[0]
    assert not any(path in ('quotations/approval-decision', 'quotations/pdf-edit')
                   for path, _ in calls)
    second = await saved.handle('góp ý', context,
        {'pending_clarification': store.pending}, store, None)
    assert second == ['Đã ghi và chuyển góp ý.']
    assert calls[-1] == ('quotations/approval-decision',
                         {'token': 'b' * 24, 'feedback': 'Chỉnh số lượng lên 4'})
    assert not any(path == 'quotations/pdf-edit' for path, _ in calls)


@pytest.mark.asyncio
async def test_reject_button_calls_studio_decision_without_feedback(monkeypatch):
    token = 'c' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    calls = []
    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return {'status': 'rejected', 'message': 'Đã từ chối lượt duyệt trên Odoo.'}
    monkeypatch.setattr(saved, 'request', gateway)
    answer = await saved.handle('/quote_reject ' + token, context, {}, Store(), None)
    assert answer == ['Đã từ chối lượt duyệt trên Odoo.']
    assert calls == [('POST', 'quotations/approval-decision',
                      {'token': token, 'reject': True})]


@pytest.mark.asyncio
async def test_feedback_delivery_failure_keeps_same_bound_token_for_retry(monkeypatch):
    token = 'd' * 24
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    store = Store()
    store.pending = {'kind': 'quote_approval_feedback', 'token': token,
                     'name': 'S00131', 'order_id': 130, 'version': 'v1'}
    results = iter([
        {'status': 'recorded_not_delivered', 'message': 'Chưa gửi được Telegram.'},
        {'status': 'recorded', 'message': 'Đã chuyển góp ý.'},
    ])
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return next(results)

    monkeypatch.setattr(saved, 'request', gateway)
    first = await saved.handle('Chỉnh số lượng lên 3', context,
        {'pending_clarification': store.pending}, store, None)
    assert first == ['Chưa gửi được Telegram.'] and store.pending['token'] == token
    second = await saved.handle('Chỉnh số lượng lên 3', context,
        {'pending_clarification': store.pending}, store, None)
    assert second == ['Đã chuyển góp ý.'] and store.pending['kind'] == 'quote_feedback_thread'
    assert calls == [('POST', 'quotations/approval-decision',
                      {'token': token, 'feedback': 'Chỉnh số lượng lên 3'})] * 2


@pytest.mark.asyncio
async def test_feedback_malformed_success_keeps_pending_for_reconciliation(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    store = Store()
    store.pending = {'kind': 'quote_approval_feedback', 'token': 'd' * 24,
                     'name': 'S00132', 'order_id': 131}
    monkeypatch.setattr(saved, 'request', AsyncMock(return_value={'status': 'recorded'}))
    reply = await saved.handle('đổi số lượng lên 3', context,
        {'pending_clarification': store.pending}, store, None)
    assert 'thiếu thông tin' in reply[0]
    assert store.pending['order_id'] == 131


@pytest.mark.asyncio
async def test_feedback_reply_for_other_quote_cannot_retarget(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    pending = {'kind': 'quote_approval_feedback', 'token': 'e' * 24,
               'name': 'S00131', 'order_id': 130, 'version': 'v1'}
    gateway = AsyncMock(side_effect=AssertionError('No Odoo write'))
    monkeypatch.setattr(saved, 'request', gateway)
    result = await saved.handle('Đổi số lượng lên 3', context,
        {'pending_clarification': pending,
         'reply_to_text': 'Anh muốn góp ý gì cho báo giá S00132?'}, Store(), None)
    assert 'S00131' in result[0]
    gateway.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_feedback_prompt_does_not_become_business_command(monkeypatch):
    context = SimpleNamespace(tenant='tenant-a', user_id=2, chat_id=8,
        telegram_binding_id='approver-binding', database='db')
    store = Store()
    store.pending = {'kind': 'quote_approval_feedback', 'token': 'f' * 24,
                     'name': 'S00131', 'order_id': 130, 'opened_at': 1.0}
    gateway = AsyncMock(side_effect=AssertionError('No write after expiry'))
    monkeypatch.setattr(saved, 'request', gateway)
    reply = await saved.handle('Chỉnh số lượng lên 3', context,
        {'pending_clarification': store.pending}, store, None)
    assert 'hết hạn' in reply[0] and store.pending is None
    gateway.assert_not_awaited()


def test_named_pdf_retry_is_not_tied_to_latest_draft():
    assert interpret('Gửi lại PDF S00097', {}) == {'action': 'retry_pdf', 'quotation_name': 'S00097'}


@pytest.mark.asyncio
async def test_older_pdf_a_edit_then_newer_pdf_b_approval_keep_separate_targets(monkeypatch):
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db')
    store = Store()
    a, b = 'a' * 24, 'b' * 24
    calls = []

    async def gateway(_context, _method, path, payload):
        calls.append((path, payload.copy()))
        if path == 'quotations/pdf-open':
            if payload['token'] == a:
                return {'status': 'OK', 'order_id': 101, 'name': 'S00101',
                    'version': 'v1', 'lines': [{'id': 31, 'product_id': [1, 'Bao tay'],
                                              'product_uom_qty': 2}]}
            return {'status': 'OK', 'order_id': 102, 'name': 'S00102',
                'version': 'v1', 'lines': [{'id': 32, 'product_id': [2, 'Máy X'],
                                          'product_uom_qty': 4}]}
        if path == 'quotations/pdf-edit':
            return {'status': 'sent', 'order_id': 101, 'name': 'S00101'}
        return {'status': 'sent', 'message': 'Đã gửi duyệt S00102.'}

    monkeypatch.setattr(saved, 'request', gateway)
    pipeline = SimpleNamespace(_call_gemini_raw=AsyncMock(side_effect=RuntimeError('offline')))
    await saved.handle('/quote_edit ' + a, context, {}, store, pipeline)
    assert store.pending['order_id'] == 101
    await saved.handle('Đổi 2 Bao tay thành 3', context,
                       {'pending_clarification': store.pending}, store, pipeline)
    assert ('quotations/pdf-edit', {'token': a, 'line_id': 31, 'quantity': 3}) in calls
    assert store.pending is None
    await saved.handle('/quote_approve ' + b, context, {}, store, pipeline)
    assert calls[-1] == ('quotations/approval-submit', {'token': b})
    assert not any(path == 'quotations/pdf-edit' and payload['token'] == b
                   for path, payload in calls)


@pytest.mark.asyncio
async def test_payment_term_edit_selects_catalog_row_on_pdf_a_only(monkeypatch):
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db')
    store = Store()
    token_a, token_b = 'a' * 24, 'b' * 24
    calls = []
    async def gateway(_context, method, path, payload):
        calls.append((path, payload.copy()))
        if path == 'quotations/pdf-open':
            return {'status': 'OK', 'order_id': 101, 'name': 'S00101',
                    'version': 'v1', 'lines': []}
        if path == 'quotations/lookup':
            return {'items': [
                {'id': 1, 'name': 'Thanh toán ngay', 'api_name': 'Immediate Payment'},
                {'id': 8, 'name': '30% trả ngay, còn lại trả trong 60 ngày'}],
                'exact_match_unique': False}
        return {'status': 'sent', 'order_id': 101, 'name': 'S00101'}
    monkeypatch.setattr(saved, 'request', gateway)
    pipeline = SimpleNamespace(_call_gemini_raw=AsyncMock(side_effect=RuntimeError('offline')))
    await saved.handle('/quote_edit ' + token_a, context, {}, store, pipeline)
    reply = await saved.handle('đổi điều khoản thành trả ngay', context,
        {'pending_clarification': store.pending}, store, pipeline)
    assert 'Thanh toán ngay' in reply[0] and '30%' in reply[0]
    await saved.handle('1', context, {'pending_clarification': store.pending}, store, pipeline)
    assert calls[-1] == ('quotations/pdf-edit', {'token': token_a, 'payment_term_id': 1})
    assert not any(path == 'quotations/pdf-edit' and payload['token'] == token_b for path, payload in calls)
    assert not any('approval' in path for path, _ in calls)


@pytest.mark.asyncio
async def test_optional_edit_on_selected_pdf_a_preserves_false_and_no_approval(monkeypatch):
    from app.business import quote_optional
    context = SimpleNamespace(tenant='fixture', user_id=1, chat_id=7,
        telegram_binding_id='binding', database='db')
    store = Store()
    token_a, token_b = 'a' * 24, 'b' * 24
    observed = []
    async def gateway(_context, _method, path, payload):
        observed.append((path, payload.copy()))
        if path == 'quotations/pdf-open':
            return {'status': 'OK', 'order_id': 101, 'name': 'S00101',
                'version': 'v1', 'company_id': 3, 'lines': []}
        if path == 'quotations/optional-metadata':
            return {'available': True, 'type': 'boolean', 'options': []}
        return {'status': 'sent', 'order_id': 101, 'name': 'S00101'}
    monkeypatch.setattr(saved, 'request', gateway)
    monkeypatch.setattr(quote_optional, 'request', gateway)
    pipeline = SimpleNamespace(_call_gemini_raw=AsyncMock(side_effect=RuntimeError('offline')))
    await saved.handle('/quote_edit ' + token_a, context, {}, store, pipeline)
    reply = await saved.handle('Đổi chữ ký online thành Không', context,
        {'pending_clarification': store.pending}, store, pipeline)
    assert 'S00101' in reply[0]
    assert ('quotations/pdf-edit', {'token': token_a,
        'optional_fields': {'require_signature': False}}) in observed
    assert not any(path == 'quotations/pdf-edit' and payload['token'] == token_b for path, payload in observed)
    assert not any('approval' in path for path, _ in observed)


@pytest.mark.asyncio
async def test_quote_grant_timeout_returns_inline_retry_button(monkeypatch):
    from app.services.confirmation_service import InlineButtonsMessage

    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='b-boss', database='db')
    token = 'a1b2c3d4' * 3
    monkeypatch.setattr(saved, 'request', AsyncMock(return_value={
        'status': 'in_progress',
        'message': 'Chưa xác minh được quyết định duyệt trên Odoo.',
        'retry_button': {'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'},
    }))
    reply = await saved.handle(f'/quote_grant {token}', context, {}, Store(), None)
    assert len(reply) == 1
    assert isinstance(reply[0], InlineButtonsMessage)
    assert reply[0].inline_keyboard == [[{'text': 'Kiểm tra & hoàn tất duyệt', 'callback_data': f'qgrant:{token}'}]]


@pytest.mark.asyncio
async def test_relative_quantity_reduction_works_with_completed_quote_draft_and_dual_role(monkeypatch):
    from app.business import workflow as wf

    sale_token = '1' * 24
    approver_token = '2' * 24
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='b-dual', database='db')
    store = Store()
    completed_draft = {'draft_type': 'quotation', 'draft_id': 'quote_done_189', 'version': 5}
    monkeypatch.setattr(wf, 'latest_quote_confirmation', lambda _ctx, _d: {'status': 'completed'})

    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        if path == 'quotations/pdf-context':
            return {
                'status': 'OK',
                'token': sale_token,
                'order_id': 188,
                'name': 'S00189',
                'version': 'v1',
                'lines': [{'id': 901, 'product_id': [619, 'Dụng cụ tập cơ bàn'], 'product_uom_qty': 8.0}],
            }
        if path == 'quotations/approval-context':
            return {
                'status': 'OK',
                'token': approver_token,
                'order_id': 188,
                'name': 'S00189',
                'version': 'v1',
            }
        if path == 'quotations/pdf-edit':
            return {'status': 'sent', 'order_id': 188, 'name': 'S00189'}
        return {'status': 'OK'}

    monkeypatch.setattr(saved, 'request', gateway)

    # 1. Completed quotation draft in session MUST NOT block saved-quote edit/feedback!
    res = await saved.handle('Giảm số lượng đi 2', context, {'active_draft': completed_draft}, store, None)
    assert res is not None
    assert 'góp ý' in res[0].lower() and 'sửa' in res[0].lower()
    assert store.pending['kind'] == 'quote_role_select'

    # 2. Choosing 'sửa' computes relative 8 - 2 = 6 and sends quantity=6.0 to pdf-edit!
    edited = await saved.handle('sửa', context, {'active_draft': completed_draft, 'pending_clarification': store.pending}, store, None)
    assert 'S00189' in edited[0] and 'PDF mới' in edited[0]
    assert ('POST', 'quotations/pdf-edit', {'token': sale_token, 'line_id': 901, 'quantity': 6.0}) in calls


@pytest.mark.asyncio
async def test_relative_and_absolute_quantity_edits_on_saved_quote(monkeypatch):
    token = '3' * 24
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='b-sale', database='db')
    base_pending = {
        'kind': 'saved_quote_edit',
        'name': 'S00189',
        'token': token,
        'order_id': 188,
        'version': 'v1',
        'lines': [{'id': 901, 'product_id': [619, 'Dụng cụ tập cơ bàn'], 'product_uom_qty': 8.0}],
    }
    sent = []

    async def gateway(_context, _method, path, payload):
        sent.append((path, payload))
        return {'status': 'sent'}

    monkeypatch.setattr(saved, 'request', gateway)

    # Relative decrease: 8 - 2 = 6
    await saved.handle('Giảm số lượng đi 2', context, {'pending_clarification': dict(base_pending)}, Store(), None)
    assert sent[-1] == ('quotations/pdf-edit', {'token': token, 'line_id': 901, 'quantity': 6.0})

    # Relative increase: 8 + 3 = 11
    await saved.handle('Tăng số lượng thêm 3', context, {'pending_clarification': dict(base_pending)}, Store(), None)
    assert sent[-1] == ('quotations/pdf-edit', {'token': token, 'line_id': 901, 'quantity': 11.0})

    # Absolute decrease: set to 2
    await saved.handle('Giảm số lượng xuống 2', context, {'pending_clarification': dict(base_pending)}, Store(), None)
    assert sent[-1] == ('quotations/pdf-edit', {'token': token, 'line_id': 901, 'quantity': 2.0})

    # Guard against <= 0 result
    err = await saved.handle('Giảm số lượng đi 10', context, {'pending_clarification': dict(base_pending)}, Store(), None)
    assert 'không thể giảm đi 10' in err[0]


@pytest.mark.asyncio
async def test_saved_quote_edit_exits_on_locked_cancel_and_new_quote(monkeypatch):
    token = '4' * 24
    context = SimpleNamespace(tenant='fixture', user_id=2, chat_id=8,
        telegram_binding_id='b-sale', database='db')
    base_pending = {
        'kind': 'saved_quote_edit',
        'name': 'S00189',
        'token': token,
        'order_id': 188,
        'version': 'v1',
        'lines': [{'id': 901, 'product_id': [619, 'Dụng cụ tập cơ bàn'], 'product_uom_qty': 8.0}],
    }

    # 1. Locked response from Gateway must clear pending so user is never trapped!
    store = Store()
    store.pending = dict(base_pending)
    monkeypatch.setattr(saved, 'request', AsyncMock(return_value={
        'status': 'locked',
        'message': 'Báo giá S00189 đang chờ duyệt hoặc đã được duyệt nội bộ nên không thể sửa trực tiếp.',
    }))
    locked_reply = await saved.handle('Giảm số lượng xuống 2', context, {'pending_clarification': store.pending}, store, None)
    assert 'không thể sửa trực tiếp' in locked_reply[0]
    assert store.pending is None

    # 2. Saying "tạo báo giá mới" while inside saved_quote_edit clears pending and returns None to start new quote
    store.pending = dict(base_pending)
    new_q = await saved.handle('tạo báo giá mới', context, {'pending_clarification': store.pending}, store, None)
    assert new_q is None
    assert store.pending is None

    # 3. Saying "hủy báo giá" / "hủy" exits saved_quote_edit cleanly
    store.pending = dict(base_pending)
    cancel_q = await saved.handle('hủy báo giá', context, {'pending_clarification': store.pending}, store, None)
    assert 'Đã thoát chế độ chỉnh sửa' in cancel_q[0]
    assert store.pending is None
