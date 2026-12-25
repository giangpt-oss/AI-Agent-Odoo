"""The real Telegram turn endpoint must route quotation creation to the collector."""
import json
import sqlite3
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import internal
from app.business import quote_collector, quote_optional, workflow
from app.core.config import Settings
from app.main import create_application
from app.services import natural_pipeline
from app.services.conversation_history_store import ConversationHistoryStore
from app.services.confirmation_service import ConfirmationService
from app.services.turn_ledger import TurnLedger


def _callback(text):
    if not text.startswith("/quote_"):
        return {}
    command, target = text[1:].split()
    return {"verified_event": dict(command=command, target=target, actor_id=77, chat_id=77,
        message_id=42, binding_id="fixture", event_id="test-event", source_request_id="tg-41",
        expires_at=4102444800)}


@pytest.mark.parametrize('model_ok', [True, False])
def test_customer_correction_full_telegram_chain(tmp_path, monkeypatch, model_ok):
    """Reproduce the whole failed conversation, including fresh and stale drafts."""
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)

    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42,
            'name': 'Sale', 'tenant': 'https://odoo.invalid', 'database': 'fixture',
            'odoo_uid': 5, 'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
            'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)

    def model(prompt, **_kwargs):
        if not model_ok:
            raise RuntimeError('model unavailable')
        text = json.loads(prompt[prompt.index('{"draft":'):])['user_text']
        if text == 'tạo báo giá mới':
            result = {'action': 'start'}
        elif '\n' in text:
            result = {'action': 'update', 'customer_query': 'PK Hoàn Mỹ Bệnh Viện',
                'pricelist_query': 'Bệnh Viện', 'validity_date': '2027-01-07',
                'payment_term_query': 'Thanh toán ngay',
                'line_updates': [{'line_index': 1, 'product_query': 'và PK Hoàn Mỹ', 'quantity': 87}]}
        elif text.startswith('Tên khách hàng:'):
            result = {'action': 'update', 'customer_query': '" 87 và PK Mô Phỏng"'}
        elif text == '87 và PK Mô Phỏng':
            result = {'action': 'update', 'customer_query': 'và PK Hoàn Mỹ',
                'product_query': 'và PK Hoàn Mỹ', 'quantity': 87}
        elif text == 'Bệnh viện đa khoa Thành Phố':
            result = {'action': 'update', 'pricelist_query': text}
        else:
            result = {'action': 'update'}
        return json.dumps(result, ensure_ascii=False)
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=model))

    lookups = []
    product_reads = [0]
    async def lookup(_context, method, path, params):
        assert method == 'GET' and path == 'quotations/lookup'
        key = (params['kind'], params['query'])
        lookups.append(key)
        rows = {
            ('partners', '87 và PK Mô Phỏng'): {'id': 131494, 'display_name': '87 và PK Mô Phỏng'},
            ('partners', 'Bệnh viện đa khoa Thành Phố'): {'id': 131495, 'display_name': 'Bệnh viện đa khoa Thành Phố'},
            ('payment_terms', 'Thanh toán ngay'): {'id': 1, 'name': 'Thanh toán ngay'},
            ('products', 'Bao tay'): {'id': 22, 'name': 'Bao tay'},
            ('pricelists', 'Bệnh Viện'): {'id': 3, 'name': 'Bệnh Viện', 'display_name': 'Bệnh Viện (VND)'},
        }
        assert key in rows, f'unexpected Odoo lookup: {key}'
        if key[0] == 'products':
            product_reads[0] += 1
            if product_reads[0] < 3:
                return {'items': []}
        return {'items': [rows[key]], 'exact_match_unique': True, 'unique_query_match': True}
    monkeypatch.setattr(quote_collector, 'request', lookup)
    monkeypatch.setattr(quote_collector, 'resume_quote', AsyncMock(return_value=None))
    monkeypatch.setattr(workflow, 'prepare', AsyncMock(return_value=['menu placeholder']))
    client = TestClient(create_application(settings=settings))

    def send(number, message):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'customer-chain-{model_ok}-{number}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
            'text': message})
        assert response.status_code == 200
        draft = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                                  database='fixture')['active_draft']
        return response.json(), draft

    send(0, 'tạo báo giá mới')
    first, draft = send(1, '87 và PK Mô Phỏng\nBệnh Viện\n07/01/2027\n'
                            'Thanh toán ngay\nBao tay\nSố lượng 4')
    assert draft['quotation_hints']['customer_query'] == '87 và PK Mô Phỏng'
    assert draft['quotation_hints']['product_query_1'] == 'Bao tay'
    assert draft['quotation_data']['lines'] == [{'quantity': 4.0}]
    assert draft['quotation_data']['validity_date'] == '2027-01-07'
    assert lookups == [('partners', '87 và PK Mô Phỏng'),
                       ('payment_terms', 'Thanh toán ngay'), ('products', 'Bao tay'),
                       ('pricelists', 'Bệnh Viện')]

    second, draft = send(2, 'Tên khách hàng: " 87 và PK Mô Phỏng"')
    assert draft['quotation_hints']['customer_query'] == '87 và PK Mô Phỏng'
    assert draft['quotation_data']['partner_id'] == 131494
    assert draft['quotation_hints']['product_query_1'] == 'Bao tay'
    assert ('partners', '" 87 và PK Mô Phỏng"') not in lookups

    third, draft = send(3, '87 và PK Mô Phỏng')
    assert draft['quotation_hints']['customer_query'] == '87 và PK Mô Phỏng'
    assert draft['quotation_hints']['product_query_1'] == 'Bao tay'
    assert draft['quotation_data']['lines'][0]['quantity'] == 4
    assert ('products', 'và PK Hoàn Mỹ') not in lookups

    send(4, 'có mà')
    fifth, draft = send(5, 'Bệnh viện đa khoa Thành Phố')
    assert draft['quotation_hints']['customer_query'] == 'Bệnh viện đa khoa Thành Phố'
    assert draft['quotation_data']['partner_id'] == 131495
    assert draft['quotation_hints']['pricelist_query'] == 'Bệnh Viện'
    assert draft['quotation_data']['lines'][0]['quantity'] == 4
    assert ('partners', 'Bệnh viện đa khoa Thành Phố') in lookups
    assert ('pricelists', 'Bệnh viện đa khoa Thành Phố') not in lookups
    assert ('products', 'và PK Hoàn Mỹ') not in lookups


def test_reviewer_feedback_thread_three_updates_and_switch(tmp_path, monkeypatch):
    from app.business import quote_saved_interaction
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42,
            'name': 'Reviewer', 'tenant': 'https://odoo.invalid', 'database': 'fixture',
            'odoo_uid': 24, 'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
            'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    a, b = 'a' * 24, 'b' * 24
    calls = []
    stale = [False]
    async def gateway(_context, method, path, payload=None):
        calls.append((method, path, payload))
        if path == 'quotations/approval-open':
            return {'status': 'OK', 'token': payload['token'], 'name': 'S00901',
                    'order_id': 901, 'version': 'v1', 'company_id': 2,
                    'message_id': 915}
        if path == 'quotations/approval-context':
            if payload.get('name') == 'S00902':
                return {'status': 'OK', 'token': b, 'name': 'S00902',
                        'order_id': 902, 'version': 'v1', 'company_id': 2,
                        'message_id': 916}
            return {'status': 'ambiguous', 'message': 'Hãy chọn mã báo giá.'}
        if path == 'quotations/pdf-context':
            return {'status': 'not_found'}
        if path == 'quotations/approval-decision':
            if stale[0]:
                return {'status': 'stale', 'message': 'PDF đã thay đổi.'}
            return {'status': 'recorded', 'message': 'Đã chuyển góp ý.'}
        raise AssertionError(path)
    monkeypatch.setattr(quote_saved_interaction, 'request', gateway)
    client = TestClient(create_application(settings=settings))
    def send(number, text):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'reviewer-feedback-{number}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
            'text': text, **_callback(text)})
        assert response.status_code == 200
        return response.json()['messages'][0]
    send(0, '/quote_feedback ' + a)
    for number, text in enumerate(('Chỉnh số lượng lên 4', 'Kiểm tra đơn giá',
                                   'Giữ nguyên sản phẩm'), 1):
        assert 'Đã chuyển góp ý' in send(number, text)
    posts = [payload for method, path, payload in calls
             if method == 'POST' and path == 'quotations/approval-decision']
    assert [p['feedback'] for p in posts] == [
        'Chỉnh số lượng lên 4', 'Kiểm tra đơn giá', 'Giữ nguyên sản phẩm']
    assert [p['feedback_id'] for p in posts] == [f'reviewer-feedback-{n}' for n in (1, 2, 3)]
    assert all(p['token'] == a for p in posts)
    assert 'Đã chuyển góp ý' in send(4, 'S00902: kiểm tra hạn giao hàng')
    assert [p['token'] for _, path, p in calls if path == 'quotations/approval-decision'][-1] == b
    pending = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                                database='fixture')['pending_clarification']
    assert pending['kind'] == 'quote_feedback_thread' and pending['name'] == 'S00902'
    stale[0] = True
    assert 'PDF đã thay đổi' in send(5, 'Kiểm tra tiếp giá bán')
    assert store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                             database='fixture')['pending_clarification'] is None
    stale[0] = False
    assert 'Hãy chọn mã' in send(6, 'Góp ý kiểm tra giá')
    assert store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                             database='fixture')['pending_clarification']['kind'] == 'quote_feedback_select'
    assert 'Đã chuyển góp ý' in send(7, 'S00902')


@pytest.fixture(autouse=True)
def quotation_registry_for_explicit_test_settings(monkeypatch):
    # The process-global registry was built at import time, before each test's
    # explicit Settings(ENABLE_QUOTATIONS=True) is constructed.
    from app.business.tools import register
    from app.domain.tool_registry import ToolRegistry
    from app.services.unified_executor import unified_executor

    registry = ToolRegistry()
    register(registry, reporting=False, quotation=True)
    monkeypatch.setattr(unified_executor, 'registry', registry)


@pytest.mark.parametrize('message,expected', [
    ('Chỉnh đơn giá lên 1000000', {'price_unit': 1000000.0}),
    ('Chỉnh số lượng lên 4', {'quantity': 4.0}),
    ('Chỉnh đơn giá lên 1000000 và số lượng lên 4',
     {'price_unit': 1000000.0, 'quantity': 4.0}),
])
def test_saved_quote_line_edit_from_telegram_turn(tmp_path, monkeypatch, message, expected):
    from app.business import quote_saved_interaction
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42,
            'name': 'Sale', 'tenant': 'https://odoo.invalid', 'database': 'fixture',
            'odoo_uid': 5, 'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
            'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    calls = []
    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        return {'status': 'sent'}
    monkeypatch.setattr(quote_saved_interaction, 'request', gateway)
    store.set_pending_clarification('https://odoo.invalid', 42, 77, 'fixture', {
        'kind': 'saved_quote_edit', 'name': 'S00179', 'token': 'f' * 24,
        'order_id': 178, 'lines': [{'id': 178, 'product_id': [1355, 'Bao cuốn lưng'],
                                  'product_uom_qty': 4.0, 'price_unit': 0.0}]},
        database='fixture')
    client = TestClient(create_application(settings=settings))
    response = client.post('/internal/v1/telegram/turn', headers={
        'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
        'request_id': 'quote-edit-' + str(len(message)) + '-' + message,
        'gateway_user_id': 42, 'telegram_user_id': 77, 'chat_id': 77,
        'telegram_binding_id': 'fixture', 'text': message})
    assert response.status_code == 200
    assert 'PDF mới' in response.json()['messages'][0]
    assert calls == [('POST', 'quotations/pdf-edit',
                      {'token': 'f' * 24, 'line_id': 178, **expected})]


def test_direct_quote_edit_reply_pdf_from_telegram_turn(tmp_path, monkeypatch):
    from app.business import quote_saved_interaction
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42,
            'name': 'Sale', 'tenant': 'https://odoo.invalid', 'database': 'fixture',
            'odoo_uid': 5, 'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
            'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    calls = []
    async def gateway(_context, method, path, payload=None):
        calls.append((method, path, payload))
        if path == 'quotations/pdf-context':
            return {'status': 'OK', 'token': 'a' * 24, 'name': 'S00179',
                'order_id': 178, 'version': 'v1', 'company_id': 2,
                'lines': [{'id': 178, 'product_id': [1355, 'Bao cuốn lưng'],
                           'product_uom_qty': 4.0, 'price_unit': 0.0}]}
        if path == 'quotations/approval-context':
            return {'status': 'not_found'}
        return {'status': 'sent'}
    monkeypatch.setattr(quote_saved_interaction, 'request', gateway)
    client = TestClient(create_application(settings=settings))
    response = client.post('/internal/v1/telegram/turn', headers={
        'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
        'request_id': 'direct-quote-edit-reply', 'gateway_user_id': 42,
        'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
        'reply_to_message_id': 701, 'text': 'Chỉnh đơn giá lên 1000000'})
    assert response.status_code == 200
    assert 'PDF mới' in response.json()['messages'][0]
    assert calls == [('GET', 'quotations/pdf-context', {'reply_to_message_id': 701}),
                     ('GET', 'quotations/approval-context', {'reply_to_message_id': 701}),
                     ('POST', 'quotations/pdf-edit',
                      {'token': 'a' * 24, 'line_id': 178, 'price_unit': 1000000.0})]


@pytest.fixture
def optional_menu_turn(tmp_path, monkeypatch):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    confirmations = ConfirmationService(tmp_path / 'confirmations.db')
    for module in (quote_collector, workflow):
        monkeypatch.setattr(module, 'store', store)
        monkeypatch.setattr(module, 'confirmation_service', confirmations)
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=AssertionError('menu does not need LLM')))
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42, 'name': 'Sale',
                'tenant': 'https://odoo.invalid', 'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    calls = []
    async def odoo_read(ctx, method, path, params=None):
        if path == 'quotations/preview':
            assert method == 'POST'
            from tests.quote_preview_fixture import make_valid_preview
            return make_valid_preview((params or {}).get('payload'))
        calls.append((method, path))
        assert method == 'GET'
        if path == 'quotations/salesperson':
            return {'id': 5, 'name': 'Nhân viên Mô Phỏng'}
        assert path == 'quotations/optional-defaults'
        return {'items': {}}
    async def optional_metadata(_ctx, method, path, params):
        calls.append((method, path))
        assert method == 'GET' and path == 'quotations/optional-metadata'
        return {'available': True, 'type': 'boolean', 'options': []}
    monkeypatch.setattr(workflow, 'request', odoo_read)
    monkeypatch.setattr(quote_optional, 'request', optional_metadata)
    client = TestClient(create_application(settings=settings))
    def send(number, text):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'optional-reopen-{number}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
            'text': text, **_callback(text)})
        assert response.status_code == 200
        return response.json()
    def draft():
        return store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                                 database='fixture')['active_draft']
    def seed(phase):
        return store.set_active_draft('https://odoo.invalid', 42, 77, 'fixture', {
            'draft_type': 'quotation', 'draft_id': 'quote_reopen_fixture', 'version': 1,
            'content': 'Báo giá nháp', 'quotation_data': {
                'partner_id': 11, 'pricelist_id': 33, 'validity_date': '2027-01-06',
                'payment_term_id': 19, 'lines': [{'product_id': 22, 'quantity': 3}],
                'optional_fields': {'user_id': 5, 'require_payment': False}},
            'quotation_hints': {'partner_label': 'Khách giả', 'pricelist_label': 'Thương mại',
                'payment_term_label': 'Thanh toán ngay', 'product_label_1': 'Sản phẩm giả',
                'optional_labels': {'user_id': 'Nhân viên Mô Phỏng'}, 'sale_user_source': 'creator',
                'optional': {'phase': phase, 'queue': [], 'button_token': 'old-token'}}},
            database='fixture')
    return send, draft, seed, confirmations, calls


@pytest.mark.parametrize('prior_draft', ['none', 'other', 'malformed'])
@pytest.mark.parametrize('extractor', ['merged_model', 'fallback'])
def test_customer_row_stops_before_next_pricelist_in_telegram_turn(
        tmp_path, monkeypatch, prior_draft, extractor):
    customer = '87 và PK Mô Phỏng'
    price = 'Bệnh Viện'
    product = 'Thiết bị mô phỏng'
    message = '\n'.join((customer, price, '07/01/2027', 'Thanh toán ngay',
                         product, 'Số lượng 5'))
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    model = json.dumps({'action': 'update', 'customer_query': customer + '\n' + price,
        'pricelist_query': price, 'validity_date': '2027-01-07',
        'payment_term_query': 'Thanh toán ngay', 'product_query': product,
        'quantity': 5}, ensure_ascii=False)
    second = model if extractor == 'merged_model' else RuntimeError('mock model unavailable')
    responses = [second] if prior_draft == 'malformed' else ['{"action":"start"}', second]
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=responses))

    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42,
                'name': 'Sale', 'tenant': 'https://odoo.invalid',
                'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    observed = []
    rows = {
        ('partners', customer): {'id': 131494, 'display_name': customer},
        ('pricelists', price): {'id': 3, 'name': price, 'display_name': price + ' (VND)'},
        ('payment_terms', 'Thanh toán ngay'): {'id': 1, 'name': 'Thanh toán ngay'},
        ('products', product): {'id': 22, 'name': product},
    }
    async def lookup(_context, method, path, params):
        assert method == 'GET' and path == 'quotations/lookup'
        key = (params['kind'], params['query'])
        observed.append(key)
        assert key in rows
        return {'items': [rows[key]], 'exact_match_unique': True,
                'unique_query_match': True}
    monkeypatch.setattr(quote_collector, 'request', lookup)
    monkeypatch.setattr(quote_collector, 'resume_quote', AsyncMock(return_value=None))
    monkeypatch.setattr(workflow, 'prepare', AsyncMock(return_value=['menu placeholder']))
    client = TestClient(create_application(settings=settings))
    def send(number, text):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'customer-boundary-{extractor}-{prior_draft}-{number}',
            'gateway_user_id': 42, 'telegram_user_id': 77, 'chat_id': 77,
            'telegram_binding_id': 'fixture', 'text': text, **_callback(text)})
        assert response.status_code == 200
        return response.json()
    if prior_draft == 'other':
        store.set_active_draft('https://odoo.invalid', 42, 77, 'fixture', {
            'draft_type': 'quotation', 'draft_id': 'old-quote', 'version': 1,
            'content': 'old', 'quotation_data': {'partner_id': 999,
                'pricelist_id': 888, 'validity_date': '2026-12-01',
                'payment_term_id': 777, 'lines': [{'product_id': 666, 'quantity': 9}]},
            'quotation_hints': {'customer_query': 'Khách cũ'}}, database='fixture')
    elif prior_draft == 'malformed':
        store.set_active_draft('https://odoo.invalid', 42, 77, 'fixture', {
            'draft_type': 'quotation', 'draft_id': 'malformed-quote', 'version': 1,
            'content': 'old', 'quotation_data': {'validity_date': '2027-01-07',
                'lines': [{'quantity': 5.0}]},
            'quotation_hints': {'customer_query': customer + '\n' + price,
                'pricelist_query': price, 'payment_term_query': 'Thanh toán ngay',
                'product_query_1': product}}, database='fixture')
    if prior_draft != 'malformed':
        send(1, 'tạo báo giá mới')
    reply = send(2, message)
    draft = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                              database='fixture')['active_draft']
    assert reply['messages'] == ['menu placeholder']
    assert draft['quotation_hints']['customer_query'] == customer
    assert draft['quotation_data']['partner_id'] == 131494
    assert draft['quotation_data']['pricelist_id'] == 3
    assert draft['quotation_data']['validity_date'] == '2027-01-07'
    assert draft['quotation_data']['payment_term_id'] == 1
    assert draft['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 5.0}]
    assert observed == [('partners', customer), ('payment_terms', 'Thanh toán ngay'),
                        ('products', product), ('pricelists', price)]


@pytest.mark.parametrize('model_result', ['success', 'fallback'])
def test_numbered_customer_name_in_multiline_telegram_turn(tmp_path, monkeypatch, model_result):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    bad_model = json.dumps({'action': 'update', 'customer_query': 'và PK Mô Phỏng',
        'line_updates': [{'line_index': 1, 'product_query': 'và PK Mô Phỏng', 'quantity': 87.0},
                         {'line_index': 2, 'product_query': 'Bao tay', 'quantity': 3.0}]}, ensure_ascii=False)
    second = bad_model if model_result == 'success' else RuntimeError('mock model unavailable')
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=['{"action":"start"}', second]))

    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42, 'name': 'Sale',
                'tenant': 'https://odoo.invalid', 'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    observed = []

    async def lookup(_context, method, path, params):
        assert method == 'GET' and path == 'quotations/lookup'
        observed.append((params['kind'], params['query']))
        rows = {
            ('partners', '87 và PK Mô Phỏng'): {'id': 131494, 'display_name': '87 và PK Mô Phỏng'},
            ('payment_terms', 'Thanh toán ngay'): {'id': 1, 'name': 'Thanh toán ngay'},
            ('products', 'Bao tay'): {'id': 22, 'name': 'Bao tay'},
            ('pricelists', 'Thương mại'): {'id': 3, 'name': 'KH thương mại',
                                           'display_name': 'KH thương mại (VND)'},
        }
        assert (params['kind'], params['query']) in rows
        return {'items': [rows[(params['kind'], params['query'])]], 'exact_match_unique': True,
                'unique_query_match': True}

    monkeypatch.setattr(quote_collector, 'request', lookup)
    monkeypatch.setattr(quote_collector, 'resume_quote', AsyncMock(return_value=None))
    monkeypatch.setattr(workflow, 'prepare', AsyncMock(return_value=['menu placeholder']))
    client = TestClient(create_application(settings=settings))

    def send(number, text):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'numeric-customer-{model_result}-{number}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
            'text': text, **_callback(text)})
        assert response.status_code == 200
        return response.json()

    send(1, 'tạo báo giá mới')
    reply = send(2, '87 và PK Mô Phỏng\nThương mại\n07/01/2027\nThanh toán ngay\nBao tay\nSố lượng 3')
    draft = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                              database='fixture')['active_draft']
    assert reply['messages'] == ['menu placeholder']
    assert draft['quotation_hints']['customer_query'] == '87 và PK Mô Phỏng'
    assert draft['quotation_data']['partner_id'] == 131494
    assert draft['quotation_data']['validity_date'] == '2027-01-07'
    assert draft['quotation_data']['payment_term_id'] == 1
    assert draft['quotation_data']['pricelist_id'] == 3
    assert draft['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3.0}]
    assert observed == [('partners', '87 và PK Mô Phỏng'), ('payment_terms', 'Thanh toán ngay'),
                        ('products', 'Bao tay'), ('pricelists', 'Thương mại')]
    poisoned = deepcopy(draft)
    poisoned['quotation_data']['lines'] = [{'quantity': 87.0}, {'quantity': 3.0}]
    poisoned['quotation_data'].pop('pricelist_id')
    poisoned['quotation_hints'].update({'product_query_1': 'và PK Mô Phỏng',
        'product_query_2': 'Bao tay', 'pricelist_lookup_pending': True})
    poisoned['quotation_hints'].pop('product_label_1', None)
    poisoned['quotation_hints'].pop('pricelist_label', None)
    store.set_active_draft('https://odoo.invalid', 42, 77, 'fixture', poisoned,
                           database='fixture', expected_version=draft['version'],
                           expected_draft_id=draft['draft_id'])
    reply = send(3, 'xem báo giá')
    recovered = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                                  database='fixture')['active_draft']
    assert reply['messages'] == ['menu placeholder']
    assert recovered['draft_id'] == draft['draft_id']
    assert recovered['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3.0}]
    assert recovered['quotation_data']['partner_id'] == 131494
    assert recovered['quotation_data']['validity_date'] == '2027-01-07'
    assert recovered['quotation_data']['payment_term_id'] == 1
    assert recovered['quotation_data']['pricelist_id'] == 3
    assert ('products', 'và PK Mô Phỏng') not in observed

    # The real failure kept only the false numeric product and had also
    # overwritten the pending price-list query with a later customer name.
    poisoned = deepcopy(recovered)
    poisoned['quotation_data']['lines'] = [{'quantity': 87.0}]
    poisoned['quotation_data'].pop('pricelist_id')
    poisoned['quotation_hints'].update({'product_query_1': 'và PK Mô Phỏng',
        'pricelist_query': 'Bệnh viện đa khoa Thành Phố', 'pricelist_lookup_pending': True})
    poisoned['quotation_hints'].pop('product_label_1', None)
    store.set_active_draft('https://odoo.invalid', 42, 77, 'fixture', poisoned,
                           database='fixture', expected_version=recovered['version'],
                           expected_draft_id=recovered['draft_id'])
    store.append_turn('https://odoo.invalid', 42, 77, 'fixture', 'user',
                      'Bệnh viện đa khoa Thành Phố', database='fixture')
    store.append_turn('https://odoo.invalid', 42, 77, 'fixture', 'assistant',
                      "Không tìm thấy 'và PK Mô Phỏng' trong Odoo. Hãy cung cấp tên hoặc mã chính xác.",
                      database='fixture')
    send(4, 'xem báo giá')
    repaired = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                                 database='fixture')['active_draft']
    assert repaired['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3.0}]
    assert repaired['quotation_hints']['pricelist_query'] == 'Thương mại'
    assert repaired['quotation_data']['pricelist_id'] == 3


@pytest.mark.parametrize('phase', ['menu', 'done', 'summary'])
def test_reopen_optional_menu_through_telegram_and_select_number(optional_menu_turn, phase):
    send, draft, seed, _confirmations, calls = optional_menu_turn
    before = seed(phase)
    reply = send(1, 'xem lại menu tùy chọn')
    text = reply['messages'][0]
    assert all(group in text for group in ('BÁN HÀNG', 'GIAO HÀNG', 'XUẤT HÓA ĐƠN', 'THEO DÕI'))
    assert all(f'{number}. ' in text for number in range(1, 20))
    assert '1. Nhân viên sales: Nhân viên Mô Phỏng' in text
    assert '4. Thanh toán online: Tắt' in text
    assert reply['inline_buttons']['0'][0][0]['text'] == 'Bỏ qua'
    assert draft()['draft_id'] == before['draft_id']
    assert draft()['quotation_data'] == before['quotation_data']
    question = send(2, '3')
    assert 'Chữ ký online' in question['messages'][0]
    assert draft()['quotation_hints']['optional']['phase'] == 'asking'
    assert draft()['quotation_hints']['optional']['queue'] == ['require_signature']
    assert all(method == 'GET' for method, _ in calls)


def test_reopen_after_pending_confirmation_cancels_old_button_and_skip_keeps_facts(optional_menu_turn):
    send, draft, seed, confirmations, calls = optional_menu_turn
    before = seed('done')
    old_cid, _ = confirmations.create_confirmation(user_id=42, chat_id=77,
        telegram_binding_id='fixture', action='sales.quotation.create',
        arguments=before['quotation_data'], preview_text='Chờ xác nhận tạo báo giá',
        draft_id=before['draft_id'], draft_version=before['version'])
    menu = send(3, 'xem lại menu tùy chọn')
    assert confirmations.get_confirmation(old_cid)['status'] == 'cancelled'
    token = menu['inline_buttons']['0'][0][0]['callback_data'].split(':', 1)[1]
    summary = send(4, '/quote_skip ' + token)
    assert 'Chờ xác nhận tạo báo giá' in str(summary)
    assert draft()['quotation_data'] == before['quotation_data']
    assert all(method == 'GET' for method, _ in calls)


def test_completed_quote_does_not_reopen_old_draft(optional_menu_turn):
    send, draft, seed, confirmations, calls = optional_menu_turn
    before = seed('done')
    cid, _ = confirmations.create_confirmation(user_id=42, chat_id=77,
        telegram_binding_id='fixture', action='sales.quotation.create',
        arguments=before['quotation_data'], preview_text='Chờ xác nhận tạo báo giá',
        draft_id=before['draft_id'], draft_version=before['version'])
    with sqlite3.connect(confirmations.db_path) as db:
        db.execute('update pending_confirmations set status=?, result_json=? where confirmation_id=?',
                   ('completed', json.dumps({'id': 152, 'name': 'S00153'}), cid))
    answer = send(5, 'xem lại menu tùy chọn')
    assert 'S00153 đã được tạo trên Odoo' in str(answer)
    assert 'BÁN HÀNG' not in str(answer)
    assert draft()['version'] == before['version']
    assert calls == []


def test_show_menu_without_active_draft_explains_state(optional_menu_turn):
    send, _draft, _seed, _confirmations, calls = optional_menu_turn
    answer = send(6, 'xem lại menu tùy chọn')
    assert 'Không còn nháp báo giá đang chỉnh sửa' in answer['messages'][0]
    assert answer['inline_buttons'] == {}
    assert calls == []


def test_menu_defaults_edit_skip_and_confirmation_payload_through_telegram(optional_menu_turn, monkeypatch):
    send, draft, seed, confirmations, calls = optional_menu_turn
    seed('menu')
    async def odoo_read(ctx, method, path, params=None):
        if path == 'quotations/preview':
            assert method == 'POST'
            from tests.quote_preview_fixture import make_valid_preview
            return make_valid_preview((params or {}).get('payload'))
        calls.append((method, path))
        assert method == 'GET'
        if path == 'quotations/salesperson':
            return {'id': 5, 'name': 'Nhân viên Mô Phỏng'}
        assert path == 'quotations/optional-defaults'
        assert params['partner_id'] == 11 and params['pricelist_id'] == 33
        assert params['payment_term_id'] == 19 and params['selected_user_id'] == 5
        return {'items': {'team_id': {'value': 31, 'label': 'Đội bán hàng', 'source': 'default'},
                          'warehouse_id': {'value': 8, 'label': 'Kho chính', 'source': 'default'},
                          'require_signature': {'value': True, 'label': True, 'source': 'default'},
                          'require_payment': {'value': True, 'label': True, 'source': 'default'}}}
    monkeypatch.setattr(workflow, 'request', odoo_read)
    menu = send(10, 'xem lại menu tùy chọn')
    text = menu['messages'][0]
    assert '2. Bộ phận sales: Đội bán hàng' in text
    assert '3. Chữ ký online: Bật' in text
    assert '4. Thanh toán online: Tắt' in text  # explicit False wins
    assert '8. Kho hàng: Kho chính' in text
    send(11, '3')
    send(12, 'Không')
    reopened = send(13, 'xem lại menu tùy chọn')
    assert '3. Chữ ký online: Tắt' in reopened['messages'][0]
    token = reopened['inline_buttons']['0'][0][0]['callback_data'].split(':', 1)[1]
    preview = send(14, '/quote_skip ' + token)
    assert 'Chữ ký online: Tắt' in preview['messages'][0]
    assert 'Bộ phận sales: Đội bán hàng' in preview['messages'][0]
    confirmation = confirmations.latest_draft_confirmation(user_id=42, chat_id=77,
        telegram_binding_id='fixture', draft_id=draft()['draft_id'])
    payload = json.loads(confirmation['arguments_json'])['optional_fields']
    assert payload['user_id'] == 5 and payload['team_id'] == 31 and payload['warehouse_id'] == 8
    assert payload['require_signature'] is False and payload['require_payment'] is False
    assert all(method == 'GET' for method, _ in calls)


def test_tao_giup_minh_goes_through_quote_collector(tmp_path, monkeypatch):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=RuntimeError('model unavailable in test')))
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42, 'name': 'Sale',
                'tenant': 'https://odoo.invalid', 'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    captured = []
    async def collect(params, context):
        captured.append(params)
        return ['Đã vào luồng báo giá.']
    monkeypatch.setattr(quote_collector, 'collect', collect)
    client = TestClient(create_application(settings=settings))
    for index, message in enumerate(('Tạo một báo giá', 'Tạo giúp mình một báo giá'), 1):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'quote-route-{index}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': 77, 'telegram_binding_id': 'fixture',
            'text': message})
        assert response.status_code == 200
        assert response.json()['messages'] == ['Đã vào luồng báo giá.']
    assert [item['action'] for item in captured] == ['start', 'start']


def test_customer_retry_and_combined_facts_through_telegram_turn(tmp_path, monkeypatch):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        ENABLE_REPORTING=False, GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=RuntimeError('model unavailable in test')))
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42, 'name': 'Sale',
                'tenant': 'https://odoo.invalid', 'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    observed = []
    async def lookup(_context, _method, path, params):
        assert path == 'quotations/lookup'
        observed.append((params['kind'], params['query']))
        if params['kind'] == 'partners' and params['query'] == 'Bệnh viện đa khoa Thành Phố':
            return {'items': []}
        if params['kind'] == 'pricelists' and params['query'] == 'Giá cho KH bệnh viện (VND)':
            return {'items': []}
        if params['kind'] == 'pricelists' and params['query'].casefold() in ('bệnh viện', 'kh bệnh viện'):
            return {'items': [{'id': 3, 'name': 'KH bệnh viện',
                               'display_name': 'KH bệnh viện (VND)'}], 'exact_match_unique': True}
        rows = {
            'partners': {'id': 11, 'display_name': 'Minh Hoạ Spa - Đông Y'},
            'products': {'id': 22, 'display_name': 'Bao tay'},
            'payment_terms': {'id': 19, 'display_name': '30 ngày'},
            'pricelists': {'id': 33, 'display_name': 'Thương mại'},
        }
        return {'items': [rows[params['kind']]], 'exact_match_unique': True}
    monkeypatch.setattr(quote_collector, 'request', lookup)
    async def sale_defaults(ctx, method, path, params=None):
        if path == 'quotations/preview':
            assert method == 'POST'
            from tests.quote_preview_fixture import make_valid_preview
            return make_valid_preview((params or {}).get('payload'))
        assert method == 'GET'
        if path == 'quotations/salesperson':
            return {'id': ctx.odoo_uid, 'name': 'Sale'}
        assert path == 'quotations/optional-defaults'
        return {'items': {}}
    monkeypatch.setattr(workflow, 'request', sale_defaults)
    client = TestClient(create_application(settings=settings))
    def send(index, message, chat=77):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'quote-context-{index}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': chat, 'telegram_binding_id': 'fixture',
            'text': message})
        assert response.status_code == 200
        return response.json()['messages']
    send(1, 'Tạo giúp mình một báo giá')
    missing = send(2, 'Tên khách hàng: Bệnh viện đa khoa Thành Phố')
    assert ('partners', 'Bệnh viện đa khoa Thành Phố') in observed
    assert 'Không tìm thấy' in missing[0]
    send(3, 'Minh Hoạ Spa - Đông Y')
    session = store.get_session('https://odoo.invalid', 42, 77, 'fixture', database='fixture')
    assert session['active_draft']['quotation_data']['partner_id'] == 11
    assert session['active_draft']['quotation_hints']['customer_query'] == 'Minh Hoạ Spa - Đông Y'

    prompt = 'Lên giúp mình báo giá cho Minh Hoạ Spa - Đông Y, 2 Bao tay, hết hạn ngày 16/12/2026, thanh toán 30 ngày nhé'
    response = send(4, prompt, chat=88)
    assert len(response) == 1 and 'Bạn muốn dùng bảng giá nào trong Odoo?' in response[0]
    assert '1. Thương mại' in response[0]
    before = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert before['quotation_data']['partner_id'] == 11
    assert before['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    assert before['quotation_data']['validity_date'] == '2026-12-16'
    assert before['quotation_data']['payment_term_id'] == 19
    menu = send(5, 'thương mại nhé', chat=88)
    assert 'Chờ xác nhận tạo báo giá' in str(menu)
    after = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert after['draft_id'] == before['draft_id']
    assert after['quotation_data']['pricelist_id'] == 33
    assert after['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    preview = send(6, 'à lấy ba cái thôi', chat=88)
    edited = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert edited['draft_id'] == before['draft_id']
    assert edited['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3}]
    assert edited['quotation_data']['partner_id'] == 11
    assert edited['quotation_data']['validity_date'] == '2026-12-16'
    assert 'Chờ xác nhận tạo báo giá' in str(preview)
    assert store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']['quotation_data']['optional_fields'] == {'user_id': 5}
    send(8, prompt, chat=99)
    price = send(9, 'bệnh viện', chat=99)
    assert 'Chờ xác nhận tạo báo giá' in str(price)
    hospital = store.get_session('https://odoo.invalid', 42, 99, 'fixture', database='fixture')['active_draft']
    assert hospital['quotation_data']['pricelist_id'] == 3
    assert hospital['quotation_hints']['pricelist_label'] == 'KH bệnh viện (VND)'
    assert hospital['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    send(10, 'đổi bảng giá sang Giá cho KH bệnh viện (VND)', chat=99)
    corrected = store.get_session('https://odoo.invalid', 42, 99, 'fixture', database='fixture')['active_draft']
    assert corrected['quotation_data']['pricelist_id'] == 3
    assert corrected['quotation_data']['partner_id'] == 11
    assert corrected['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]


def test_pricelist_answer_never_becomes_product_in_new_or_old_telegram_draft(tmp_path, monkeypatch):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345',
        AGENT_TO_GATEWAY_SECRET='test_agent_secret_for_quote_turn_123456')
    store = ConversationHistoryStore(str(tmp_path / 'conversation.db'))
    monkeypatch.setattr(internal, 'conversation_history_store', store)
    monkeypatch.setattr(workflow, 'store', store)
    monkeypatch.setattr(quote_collector, 'store', store)
    monkeypatch.setattr(internal, 'turn_ledger', TurnLedger(tmp_path / 'turns.db'))
    monkeypatch.setattr(internal, 'get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline, 'get_settings', lambda: settings)
    monkeypatch.setattr('app.core.config.get_settings', lambda: settings)
    monkeypatch.setattr(natural_pipeline.NaturalPipeline, '_call_gemini_raw',
                        AsyncMock(side_effect=RuntimeError('model unavailable in test')))
    async def identity(telegram_user_id, chat_id):
        return {'status': 'OK', 'contract_version': 'v2', 'user_id': 42, 'name': 'Sale',
                'tenant': 'https://odoo.invalid', 'database': 'fixture', 'odoo_uid': 5,
                'telegram_user_id': telegram_user_id, 'chat_id': chat_id,
                'telegram_binding_id': 'fixture', 'permissions': ['sales.create']}
    monkeypatch.setattr(internal.gateway_client, 'resolve_identity', identity)
    calls = []
    async def lookup(_context, method, path, params):
        assert method == 'GET' and path == 'quotations/lookup'
        calls.append((params['kind'], params['query']))
        if params['kind'] == 'partners':
            return {'items': [{'id': 15, 'display_name': 'Bệnh viện đa khoa Thành Phố'}],
                    'exact_match_unique': True}
        if params['kind'] == 'products':
            assert params['query'] == 'Bao tay'
            return {'items': [{'id': 22, 'display_name': 'Bao tay'}], 'exact_match_unique': True}
        if params['query'] == '':
            return {'items': [{'id': 3, 'name': 'KH bệnh viện',
                               'display_name': 'KH bệnh viện (VND)'}]}
        return {'items': [{'id': 3, 'name': 'KH bệnh viện',
                           'display_name': 'KH bệnh viện (VND)'}], 'unique_query_match': True}
    monkeypatch.setattr(quote_collector, 'request', lookup)
    client = TestClient(create_application(settings=settings))
    def send(chat, number, message):
        response = client.post('/internal/v1/telegram/turn', headers={
            'Authorization': 'Bearer test_gateway_secret_for_quote_turn_12345'}, json={
            'request_id': f'price-no-product-{chat}-{number}', 'gateway_user_id': 42,
            'telegram_user_id': 77, 'chat_id': chat, 'telegram_binding_id': 'fixture',
            'text': message})
        assert response.status_code == 200
        return response.json()['messages'][0]
    def draft(chat):
        return store.get_session('https://odoo.invalid', 42, chat, 'fixture',
                                 database='fixture')['active_draft']

    send(201, 1, 'Tạo giúp mình một báo giá')
    send(201, 2, 'Tên khách hàng: Bệnh viện đa khoa Thành Phố')
    prompt = send(201, 3, 'bệnh viện')
    assert draft(201)['quotation_data']['pricelist_id'] == 3
    assert draft(201)['quotation_data']['lines'] == []
    assert 'Bạn muốn báo giá sản phẩm nào và số lượng bao nhiêu?' in prompt
    assert 'Dòng 1: bệnh viện' not in prompt
    send(201, 4, '2 Bao tay')
    assert draft(201)['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]

    store.set_active_draft('https://odoo.invalid', 42, 202, 'fixture', {
        'draft_type': 'quotation', 'draft_id': 'legacy_price', 'version': 1,
        'content': 'Báo giá nháp', 'quotation_data': {'partner_id': 15,
            'pricelist_id': 3, 'lines': [{}]}, 'quotation_hints': {
            'partner_label': 'Bệnh viện đa khoa Thành Phố', 'pricelist_label': 'KH bệnh viện (VND)',
            'pricelist_query': 'bệnh viện', 'product_query_1': 'bệnh viên',
            'product_query_1_needs_confirmation': True}}, database='fixture')
    legacy_prompt = send(202, 1, 'xem nháp báo giá')
    assert 'Thông tin ‘bệnh viên’ trước đó chỉ là bảng giá, đúng không?' in legacy_prompt
    assert 'Dòng 1: bệnh viên' not in legacy_prompt
    assert draft(202)['quotation_data']['lines'] == []
    product_prompt = send(202, 2, 'đúng')
    assert 'Bạn muốn báo giá sản phẩm nào và số lượng bao nhiêu?' in product_prompt
    send(202, 3, '2 Bao tay')
    assert draft(202)['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    assert ('products', 'bệnh viện') not in calls and ('products', 'bệnh viên') not in calls
