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


@pytest.fixture
def optional_menu_turn(tmp_path, monkeypatch):
    settings = Settings(INTEGRATION_MODE='gateway', ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345')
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
        calls.append((method, path))
        assert method == 'GET'
        if path == 'quotations/salesperson':
            return {'id': 5, 'name': 'Trần Minh Trúc'}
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
            'text': text})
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
                'optional_labels': {'user_id': 'Trần Minh Trúc'}, 'sale_user_source': 'creator',
                'optional': {'phase': phase, 'queue': [], 'button_token': 'old-token'}}},
            database='fixture')
    return send, draft, seed, confirmations, calls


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
    bad_model = json.dumps({'action': 'update', 'customer_query': 'và PK Hoàn Mỹ',
        'line_updates': [{'line_index': 1, 'product_query': 'và PK Hoàn Mỹ', 'quantity': 87.0},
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
            ('partners', '87 và PK Hoàn Mỹ'): {'id': 131494, 'display_name': '87 và PK Hoàn Mỹ'},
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
            'text': text})
        assert response.status_code == 200
        return response.json()

    send(1, 'tạo báo giá mới')
    reply = send(2, '87 và PK Hoàn Mỹ\nThương mại\n07/01/2027\nThanh toán ngay\nBao tay\nSố lượng 3')
    draft = store.get_session('https://odoo.invalid', 42, 77, 'fixture',
                              database='fixture')['active_draft']
    assert reply['messages'] == ['menu placeholder']
    assert draft['quotation_hints']['customer_query'] == '87 và PK Hoàn Mỹ'
    assert draft['quotation_data']['partner_id'] == 131494
    assert draft['quotation_data']['validity_date'] == '2027-01-07'
    assert draft['quotation_data']['payment_term_id'] == 1
    assert draft['quotation_data']['pricelist_id'] == 3
    assert draft['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3.0}]
    assert observed == [('partners', '87 và PK Hoàn Mỹ'), ('payment_terms', 'Thanh toán ngay'),
                        ('products', 'Bao tay'), ('pricelists', 'Thương mại')]
    poisoned = deepcopy(draft)
    poisoned['quotation_data']['lines'] = [{'quantity': 87.0}, {'quantity': 3.0}]
    poisoned['quotation_data'].pop('pricelist_id')
    poisoned['quotation_hints'].update({'product_query_1': 'và PK Hoàn Mỹ',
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
    assert ('products', 'và PK Hoàn Mỹ') not in observed


@pytest.mark.parametrize('phase', ['menu', 'done', 'summary'])
def test_reopen_optional_menu_through_telegram_and_select_number(optional_menu_turn, phase):
    send, draft, seed, _confirmations, calls = optional_menu_turn
    before = seed(phase)
    reply = send(1, 'xem lại menu tùy chọn')
    text = reply['messages'][0]
    assert all(group in text for group in ('BÁN HÀNG', 'GIAO HÀNG', 'XUẤT HÓA ĐƠN', 'THEO DÕI'))
    assert all(f'{number}. ' in text for number in range(1, 20))
    assert '1. Nhân viên sales: Trần Minh Trúc' in text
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
        calls.append((method, path))
        assert method == 'GET'
        if path == 'quotations/salesperson':
            return {'id': 5, 'name': 'Trần Minh Trúc'}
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
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345')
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
        ENABLE_REPORTING=False, GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345')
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
        if params['kind'] == 'partners' and params['query'] == 'Bệnh viện đa khoa TPHCM':
            return {'items': []}
        if params['kind'] == 'pricelists' and params['query'] == 'Giá cho KH bệnh viện (VND)':
            return {'items': []}
        if params['kind'] == 'pricelists' and params['query'].casefold() in ('bệnh viện', 'kh bệnh viện'):
            return {'items': [{'id': 3, 'name': 'KH bệnh viện',
                               'display_name': 'KH bệnh viện (VND)'}], 'exact_match_unique': True}
        rows = {
            'partners': {'id': 11, 'display_name': 'An Nhiên Spa - Đông Y'},
            'products': {'id': 22, 'display_name': 'Bao tay'},
            'payment_terms': {'id': 19, 'display_name': '30 ngày'},
            'pricelists': {'id': 33, 'display_name': 'Thương mại'},
        }
        return {'items': [rows[params['kind']]], 'exact_match_unique': True}
    monkeypatch.setattr(quote_collector, 'request', lookup)
    async def sale_defaults(ctx, method, path, params=None):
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
    missing = send(2, 'Tên khách hàng: Bệnh viện đa khoa TPHCM')
    assert ('partners', 'Bệnh viện đa khoa TPHCM') in observed
    assert 'Không tìm thấy' in missing[0]
    send(3, 'An Nhiên Spa - Đông Y')
    session = store.get_session('https://odoo.invalid', 42, 77, 'fixture', database='fixture')
    assert session['active_draft']['quotation_data']['partner_id'] == 11
    assert session['active_draft']['quotation_hints']['customer_query'] == 'An Nhiên Spa - Đông Y'

    prompt = 'Lên giúp mình báo giá cho An Nhiên Spa - Đông Y, 2 Bao tay, hết hạn ngày 16/12/2026, thanh toán 30 ngày nhé'
    response = send(4, prompt, chat=88)
    assert len(response) == 1 and 'Bạn muốn dùng bảng giá nào trong Odoo?' in response[0]
    assert '1. Thương mại' in response[0]
    before = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert before['quotation_data']['partner_id'] == 11
    assert before['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    assert before['quotation_data']['validity_date'] == '2026-12-16'
    assert before['quotation_data']['payment_term_id'] == 19
    menu = send(5, 'thương mại nhé', chat=88)
    assert 'Đã đủ thông tin bắt buộc' in str(menu)
    after = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert after['draft_id'] == before['draft_id']
    assert after['quotation_data']['pricelist_id'] == 33
    assert after['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    send(6, 'à lấy ba cái thôi', chat=88)
    edited = store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']
    assert edited['draft_id'] == before['draft_id']
    assert edited['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 3}]
    assert edited['quotation_data']['partner_id'] == 11
    assert edited['quotation_data']['validity_date'] == '2026-12-16'
    preview = send(7, '0', chat=88)
    assert 'Chờ xác nhận tạo báo giá' in str(preview)
    assert store.get_session('https://odoo.invalid', 42, 88, 'fixture', database='fixture')['active_draft']['quotation_data']['optional_fields'] == {'user_id': 5}
    send(8, prompt, chat=99)
    price = send(9, 'bệnh viện', chat=99)
    assert 'Đã đủ thông tin bắt buộc' in str(price)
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
        GATEWAY_TO_AGENT_SECRET='test_gateway_secret_for_quote_turn_12345')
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
            return {'items': [{'id': 15, 'display_name': 'Bệnh viện đa khoa TPHCM'}],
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
    send(201, 2, 'Tên khách hàng: Bệnh viện đa khoa TPHCM')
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
            'partner_label': 'Bệnh viện đa khoa TPHCM', 'pricelist_label': 'KH bệnh viện (VND)',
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
