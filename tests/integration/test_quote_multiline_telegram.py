"""Two-turn quotation regression through the Gateway-facing Telegram endpoint."""

import json
import sqlite3
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import internal
from app.business import quote_collector, workflow
from app.business import quote_saved_interaction as saved_quote
from app.core import config
from app.core.config import Settings
from app.main import create_application
from app.services import natural_pipeline, unified_executor
from app.services.confirmation_service import ConfirmationService
from app.services.conversation_history_store import ConversationHistoryStore
from app.services.turn_ledger import TurnLedger


CUSTOMER = "Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bình Phước"
MESSAGE = f"{CUSTOMER}\nmặc định\n23/12/2026\n30 ngày\nGhế nhựa\nsố lượng 2"
ONE_SHOT = ("tạo giúp mình một báo giá mới\n" + CUSTOMER +
            "\nthương mại\n23/12/2026\nthanh toán ngay\nGhế nhựa\nsố lượng 2")
PRICELISTS = [
    {"id": 1, "display_name": "Mặc định (VND)"},
    {"id": 2, "display_name": "KH thương mại (VND)"},
    {"id": 3, "display_name": "KH bệnh viện (VND)"},
    {"id": 9, "display_name": "Default (VND)"},
]


@pytest.fixture
def quote_api(tmp_path, monkeypatch):
    settings = Settings(
        INTEGRATION_MODE="gateway", ENABLE_QUOTATIONS=True,
        GATEWAY_TO_AGENT_SECRET="test-gateway-secret-at-least-32-characters",
        AGENT_TO_GATEWAY_SECRET="test-agent-secret-at-least-32-characters",
        AGENT_DATA_DIR=str(tmp_path),
    )
    store = ConversationHistoryStore(str(tmp_path / "conversation.db"))
    confirmations = ConfirmationService(tmp_path / "confirmations.db")
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(internal, "get_settings", lambda: settings)
    monkeypatch.setattr(natural_pipeline, "get_settings", lambda: settings)
    from app.domain.tool_registry import build_default_tool_registry
    monkeypatch.setattr(unified_executor.unified_executor, "registry", build_default_tool_registry())
    monkeypatch.setattr(internal, "conversation_history_store", store)
    monkeypatch.setattr(internal, "turn_ledger", TurnLedger(tmp_path / "turns.db"))
    for module in (quote_collector, workflow):
        monkeypatch.setattr(module, "store", store)
        monkeypatch.setattr(module, "confirmation_service", confirmations)

    identity = {
        "user_id": 100, "tenant": "https://odoo.invalid", "database": "test",
        "odoo_uid": 100, "name": "Test", "login": "test@example.invalid",
        "tz": "Asia/Ho_Chi_Minh", "telegram_binding_id": "test-binding",
        "permissions": ["sales.create"],
    }
    monkeypatch.setattr(internal.gateway_client, "resolve_identity", AsyncMock(return_value=identity))

    async def lookup(_context, method, path, params):
        assert method == "GET" and path == "quotations/lookup"
        kind = params["kind"]
        if kind == "pricelists":
            if params['query'].casefold() == 'thương mại':
                return {'items': PRICELISTS, 'resolved_query': 'KH thương mại (VND)',
                        'exact_match_unique': True}
            return {"items": PRICELISTS}
        rows = {
            "partners": {"id": 11, "display_name": CUSTOMER},
            "products": {"id": 22, "display_name": "Ghế nhựa"},
        }
        if kind == "payment_terms":
            assert params["query"] in ("30 ngày", "Thanh toán ngay")
            row = ({"id": 19, "display_name": "30 ngày"} if params["query"] == "30 ngày"
                   else {"id": 1, "display_name": "Thanh toán ngay"})
            return {"items": [row], "exact_match_unique": True}
        assert params["query"] in (CUSTOMER, "Ghế nhựa")
        return {"items": [rows[kind]], "exact_match_unique": True}

    monkeypatch.setattr(quote_collector, "request", lookup)
    async def salesperson(ctx, method, path, params=None):
        if path == "quotations/optional-defaults":
            assert method == "GET"
            return {"items": {}}
        assert method == 'GET' and path == 'quotations/salesperson'
        uid = (params or {}).get('selected_user_id', ctx.odoo_uid)
        return {'id': uid, 'name': 'Test', 'source': 'creator'}
    monkeypatch.setattr(workflow, 'request', salesperson)
    # A model response with zero-based line_index is rejected by QuoteTurn.
    monkeypatch.setattr(
        natural_pipeline.natural_pipeline, "_call_gemini_raw",
        AsyncMock(return_value=json.dumps({"action": "update", "line_updates": [
            {"line_index": 0, "product_query": "Ghế nhựa", "quantity": 2}
        ]}, ensure_ascii=False)),
    )
    client = TestClient(create_application(settings=settings))

    def send(text, number):
        response = client.post(
            "/internal/v1/telegram/turn",
            json={"request_id": f"quote-regression-{number}", "gateway_user_id": 100,
                  "telegram_user_id": 100, "chat_id": 100, "telegram_binding_id": "test-binding",
                  "text": text, **({"verified_event": dict(command=text.split()[0][1:],
                      target=text.split()[1], actor_id=100, chat_id=100, message_id=101,
                      binding_id="test-binding", event_id=str(number), source_request_id="tg-101",
                      expires_at=4102444800)} if text.startswith("/quote_") else {})},
            headers={"Authorization": f"Bearer {settings.GATEWAY_TO_AGENT_SECRET}"},
        )
        assert response.status_code == 200, response.text
        send.last_response = response.json()
        return send.last_response["messages"][0]

    def draft():
        return store.get_session("https://odoo.invalid", 100, 100, "test-binding", database="test")["active_draft"]

    return send, draft, store


def test_multiline_quote_and_numbered_pricelist_survive_telegram_turns(quote_api):
    send, draft, _ = quote_api
    initial = send("tạo giúp mình một báo giá mới", 0)
    assert draft() and draft()["draft_type"] == "quotation", initial
    first = send(MESSAGE, 1)
    for group in ("BÁN HÀNG", "GIAO HÀNG", "XUẤT HÓA ĐƠN", "THEO DÕI"):
        assert group in first
    before = draft()
    assert before["quotation_data"] == {
        "optional_fields": {"user_id": 100},
        "lines": [{"product_id": 22, "quantity": 2}], "validity_date": "2026-12-23",
        "partner_id": 11, "payment_term_id": 19, "pricelist_id": 1,
    }
    assert "selection" not in before["quotation_hints"]


def test_fresh_quote_with_all_facts_in_same_telegram_turn(quote_api):
    send, draft, _ = quote_api
    response = send(ONE_SHOT, 40)
    for group in ("BÁN HÀNG", "GIAO HÀNG", "XUẤT HÓA ĐƠN", "THEO DÕI"):
        assert group in response
    saved = draft()
    assert saved['quotation_data'] == {
        'optional_fields': {'user_id': 100},
        'lines': [{'product_id': 22, 'quantity': 2}],
        'partner_id': 11, 'pricelist_id': 2,
        'validity_date': '2026-12-23', 'payment_term_id': 1,
    }
    assert saved['quotation_hints']['customer_query'] == CUSTOMER


def test_optional_skip_button_reaches_confirmation_with_new_labels(quote_api):
    send, draft, _ = quote_api
    menu = send(ONE_SHOT, 601)
    assert 'Bỏ qua' in menu and 'tiếp tục' in menu
    button = send.last_response['inline_buttons']['0'][0][0]
    assert button['text'] == 'Bỏ qua' and button['callback_data'].startswith('qskip:')
    preview = send('/quote_skip ' + button['callback_data'].split(':', 1)[1], 602)
    assert 'Chờ xác nhận tạo báo giá' in preview
    assert send.last_response['confirmation_labels']['0'] == ['Tạo báo giá này', 'Huỷ tạo báo giá']
    assert send.last_response['confirmation_buttons']['0'].startswith('c_')
    assert draft()['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]
    stale = send('/quote_skip ' + button['callback_data'].split(':', 1)[1], 603)
    assert 'đã cũ' in stale


def test_split_creation_and_facts_in_two_telegram_turns(quote_api):
    send, draft, _ = quote_api
    assert 'Thông tin cần bổ sung:\n- Tên khách hàng: ' in send('tạo giúp mình một báo giá mới', 41)
    response = send(ONE_SHOT.split('\n', 1)[1], 42)
    assert 'BÁN HÀNG' in response
    assert draft()['quotation_data']['validity_date'] == '2026-12-23'
    assert draft()['quotation_data']['partner_id'] == 11


def test_new_quote_replaces_old_draft_without_inheriting_old_facts(quote_api):
    send, draft, store = quote_api
    previous = {'draft_type': 'quotation', 'draft_id': 'old', 'version': 1,
        'content': 'Báo giá nháp',
        'quotation_data': {'lines': [{'product_id': 999, 'quantity': 8}],
                           'partner_id': 999, 'validity_date': '2025-01-01'},
        'quotation_hints': {'customer_query': 'Khách cũ'}}
    store.set_active_draft('https://odoo.invalid', 100, 100, 'test-binding', previous,
                           database='test')
    response = send(ONE_SHOT, 43)
    assert 'BÁN HÀNG' in response
    saved = draft()
    assert saved['draft_id'] != 'old'
    assert saved['quotation_data']['partner_id'] == 11
    assert saved['quotation_data']['validity_date'] == '2026-12-23'
    assert saved['quotation_data']['lines'] == [{'product_id': 22, 'quantity': 2}]


def test_new_telegram_quote_keeps_unknown_operation_and_collects_new_facts(quote_api):
    send, draft, store = quote_api
    old = {'draft_type': 'quotation', 'draft_id': 'old-unknown', 'version': 1,
           'content': 'Báo giá nháp', 'quotation_data': {'partner_id': 11,
           'validity_date': '2026-12-23', 'lines': [{'product_id': 22, 'quantity': 2}]},
           'quotation_hints': {}}
    store.set_active_draft('https://odoo.invalid', 100, 100, 'test-binding', old, database='test')
    confirmations = quote_collector.confirmation_service
    cid, _ = confirmations.create_confirmation(user_id=100, chat_id=100,
        telegram_binding_id='test-binding', action='sales.quotation.create',
        arguments=old['quotation_data'], preview_text='Old quote', draft_id='old-unknown',
        draft_version=1, telegram_user_id=100)
    with sqlite3.connect(confirmations.db_path) as db:
        db.execute("UPDATE pending_confirmations SET status='unknown_result' WHERE confirmation_id=?", (cid,))
    reply = send(ONE_SHOT, 46)
    assert confirmations.get_confirmation(cid)['status'] == 'unknown_result'
    assert confirmations.get_confirmation(cid)['operation_id'] in reply
    assert draft()['draft_id'] != 'old-unknown'
    assert draft()['quotation_data']['partner_id'] == 11
    assert draft()['quotation_data']['validity_date'] == '2026-12-23'


def test_unlabelled_customer_name_starting_with_khach_is_kept_whole():
    from app.business.quote_fallback import extract
    customer = 'Khách giả lập Alpha'
    facts = extract('tạo giúp mình một báo giá mới\n' + customer +
                    '\nthương mại\n23/12/2026\nthanh toán ngay\nGhế thử nghiệm Beta\nsố lượng 2')
    assert facts['customer_query'] == customer


@pytest.mark.parametrize('message', [
    (f"tạo báo giá mới\nNgày hết hạn: 23/12/2026\nGhế nhựa\nsố lượng 2\n"
     f"Khách hàng: {CUSTOMER}\nbảng giá: thương mại\nthanh toán ngay"),
    (f"tạo giúp mình một báo giá mới\nGhế nhựa\nsố lượng 2\n"
     f"23/12/2026\nthanh toán ngay\nthương mại\n{CUSTOMER}"),
])
def test_new_quote_fact_order_and_labels_through_telegram(quote_api, message):
    send, draft, _ = quote_api
    response = send(message, 44)
    assert 'BÁN HÀNG' in response
    data = draft()['quotation_data']
    assert data['partner_id'] == 11 and data['validity_date'] == '2026-12-23'
    assert data['pricelist_id'] == 2 and data['payment_term_id'] == 1
    assert data['lines'] == [{'product_id': 22, 'quantity': 2}]


@pytest.mark.parametrize('match_kind', ['none', 'many'])
def test_new_quote_unresolved_customer_keeps_query_and_other_facts(quote_api, monkeypatch, match_kind):
    send, draft, _ = quote_api
    original_request = quote_collector.request
    async def partner_candidates(context, method, path, params):
        if params['kind'] == 'partners':
            if match_kind == 'none':
                return {'items': []}
            return {'items': [
                {'id': 11, 'display_name': CUSTOMER},
                {'id': 12, 'display_name': CUSTOMER + ' 2'},
            ]}
        return await original_request(context, method, path, params)
    monkeypatch.setattr(quote_collector, 'request', partner_candidates)
    response = send(ONE_SHOT, 45)
    saved = draft()
    assert saved['quotation_hints']['customer_query'] == CUSTOMER
    assert saved['quotation_data']['validity_date'] == '2026-12-23'
    assert saved['quotation_hints']['pricelist_query'] == 'thương mại'
    assert saved['quotation_hints']['payment_term_query'] == 'Thanh toán ngay'
    assert saved['quotation_hints']['product_query_1'] == 'Ghế nhựa'
    if match_kind == 'none':
        assert 'Không tìm thấy' in response and CUSTOMER in response
    else:
        assert 'chọn khách hàng' in response
        assert saved['quotation_hints']['selection']['kind'] == 'partners'


@pytest.mark.parametrize('model_data', [
    {'action': 'update', 'pricelist_query': 'thương mại',
     'payment_term_query': 'Thanh toán ngay', 'line_updates': [
         {'line_index': 1, 'product_query': 'Ghế nhựa', 'quantity': 2}]},
    {'action': 'start', 'customer_query': CUSTOMER,
     'validity_date': '2026-12-23', 'pricelist_query': 'thương mại',
     'payment_term_query': 'Thanh toán ngay', 'line_updates': [
         {'line_index': 1, 'product_query': 'Ghế nhựa', 'quantity': 2}]},
])
def test_one_shot_quote_model_success_full_or_partial(quote_api, monkeypatch, model_data):
    send, draft, _ = quote_api
    model = AsyncMock(return_value=json.dumps(model_data, ensure_ascii=False))
    monkeypatch.setattr(natural_pipeline.natural_pipeline, '_call_gemini_raw', model)
    response = send(ONE_SHOT, 46)
    assert 'BÁN HÀNG' in response
    assert draft()['quotation_data']['partner_id'] == 11
    assert draft()['quotation_data']['validity_date'] == '2026-12-23'
    assert model.await_count == 1


@pytest.mark.parametrize("price,expected_id", [
    ("mặc định", 1), ("bảng giá mặc định", 1), ("Mặc định (VND)", 1),
    ("Default", 9), ("bảng giá KH thương mại (VND)", 2),
])
def test_named_pricelist_is_selected_from_odoo_catalogue(quote_api, price, expected_id):
    send, draft, _ = quote_api
    send("tạo giúp mình một báo giá mới", 0)
    response = send(MESSAGE.replace("mặc định", price), 1)
    assert "BÁN HÀNG" in response
    assert "Bạn muốn chọn bảng giá" not in response
    assert draft()["quotation_data"]["pricelist_id"] == expected_id
    assert draft()["quotation_data"]["lines"] == [{"product_id": 22, "quantity": 2}]


def test_missing_pricelist_still_asks_and_number_only_selects_it(quote_api):
    send, draft, _ = quote_api
    send("tạo giúp mình một báo giá mới", 0)
    first = send(MESSAGE.replace("mặc định\n", ""), 1)
    assert "1. Mặc định (VND)" in first
    before = draft()["quotation_data"]
    assert before["payment_term_id"] == 19
    assert before["lines"] == [{"product_id": 22, "quantity": 2}]
    second = send("1", 2)
    after = draft()["quotation_data"]
    assert "BÁN HÀNG" in second
    assert after["pricelist_id"] == 1
    assert after["lines"] == before["lines"]
    assert after["payment_term_id"] == before["payment_term_id"]


def test_duplicate_exact_pricelist_names_require_choice(quote_api, monkeypatch):
    send, draft, _ = quote_api
    original_request = quote_collector.request

    async def duplicate(context, method, path, params):
        if params["kind"] == "pricelists":
            return {"items": [PRICELISTS[0], {"id": 77, "display_name": "Mặc định (VND)"}, PRICELISTS[3]]}
        return await original_request(context, method, path, params)

    monkeypatch.setattr(quote_collector, "request", duplicate)
    send("tạo giúp mình một báo giá mới", 0)
    response = send(MESSAGE, 1)
    assert "1. Mặc định (VND)" in response and "2. Mặc định (VND)" in response
    assert "Default" not in response
    saved = draft()
    assert saved["quotation_hints"]["selection"]["ids"] == [1, 77]
    assert saved["quotation_data"]["payment_term_id"] == 19
    assert saved["quotation_data"]["lines"] == [{"product_id": 22, "quantity": 2}]


def test_unknown_pricelist_keeps_other_facts(quote_api, monkeypatch):
    send, draft, _ = quote_api
    original_request = quote_collector.request

    async def missing(context, method, path, params):
        if params["kind"] == "pricelists":
            return {"items": []}
        return await original_request(context, method, path, params)

    monkeypatch.setattr(quote_collector, "request", missing)
    send("tạo giúp mình một báo giá mới", 0)
    response = send(MESSAGE.replace("mặc định", "bảng giá Giá không tồn tại"), 1)
    assert "Không tìm thấy" in response and "Giá không tồn tại" in response
    saved = draft()
    assert saved["quotation_hints"]["pricelist_query"] == "Giá không tồn tại"
    assert saved["quotation_data"]["partner_id"] == 11
    assert saved["quotation_data"]["validity_date"] == "2026-12-23"
    assert saved["quotation_data"]["payment_term_id"] == 19
    assert saved["quotation_data"]["lines"] == [{"product_id": 22, "quantity": 2}]


def test_preview_payload_uses_verified_pricelist_id_without_writing_odoo(quote_api, monkeypatch):
    send, draft, _ = quote_api
    captured = []
    original_create = workflow.confirmation_service.create_confirmation

    def capture(*args, **kwargs):
        captured.append(kwargs)
        return original_create(*args, **kwargs)

    monkeypatch.setattr(workflow.confirmation_service, "create_confirmation", capture)
    send("tạo giúp mình một báo giá mới", 0)
    send(MESSAGE.replace("mặc định", "Default"), 1)
    preview = send("0", 2)
    assert "Chờ xác nhận tạo báo giá" in preview
    assert captured[-1]["action"] == "sales.quotation.create"
    assert captured[-1]["arguments"]["pricelist_id"] == 9
    assert captured[-1]["arguments"]["lines"] == [{"product_id": 22, "quantity": 2}]


@pytest.mark.parametrize('comment', ['Chỉnh số lượng lên 3', 'Đổi số lượng Ghế nhựa lên 3'])
def test_approver_feedback_telegram_turn_preserves_comment(quote_api, monkeypatch, comment):
    send, _, store = quote_api
    token = 'f' * 24
    calls = []

    async def gateway(_context, method, path, payload):
        calls.append((method, path, payload))
        if path == 'quotations/approval-open':
            return {'status': 'OK', 'order_id': 130, 'name': 'S00131',
                    'version': 'v1', 'company_id': 1}
        return {'status': 'recorded', 'message': 'Đã chuyển góp ý cho sale.'}

    monkeypatch.setattr(saved_quote, 'request', gateway)
    opened = send('/quote_feedback ' + token, 500)
    assert 'S00131' in opened and 'Hủy' in opened
    session = store.get_session('https://odoo.invalid', 100, 100, 'test-binding', database='test')
    assert session['pending_clarification']['order_id'] == 130
    response = send(comment, 501)
    assert response == 'Đã chuyển góp ý cho sale.'
    assert calls[-1] == ('POST', 'quotations/approval-decision',
                         {'token': token, 'feedback': comment, 'feedback_id': 'quote-regression-501'})
    assert all(path != 'business/purchases/approval-feedback' for _, path, _ in calls)


def test_missing_callback_state_does_not_route_approver_comment_to_purchase(quote_api, monkeypatch):
    send, _, _ = quote_api

    async def context_only(_context, method, path, payload=None):
        assert method == 'GET' and path in ('quotations/pdf-context', 'quotations/approval-context')
        return {'status': 'not_found'}

    monkeypatch.setattr(saved_quote, 'request', context_only)
    response = send('Chỉnh số lượng lên 3', 502)
    assert 'mã báo giá' in response
    assert 'RFQ' not in response


@pytest.mark.parametrize("message,expected_lines", [
    (
        f"23/12/2026\nSản phẩm: Ghế nhựa\nsố lương 2\nKhách hàng: {CUSTOMER}\n30 ngày\nbảng giá: Mặc định",
        [("Ghế nhựa", 2)],
    ),
    (
        f"Khách hàng: {CUSTOMER}\nNgày hết hạn: 23/12/2026\n30 ngày\n"
        "Sản phẩm: Ghế nhựa\nsố lượng 2\nSản phẩm: Bàn nhựa\nsố lượng 3",
        [("Ghế nhựa", 2), ("Bàn nhựa", 3)],
    ),
])
def test_multiline_fact_order_labels_and_multiple_products(message, expected_lines):
    from app.business.quote_fallback import extract

    draft = {"draft_type": "quotation", "quotation_data": {"lines": []}, "quotation_hints": {}}
    facts = extract(message, draft, {})
    assert facts["customer_query"] == CUSTOMER
    assert facts["validity_date"] == "2026-12-23"
    assert facts["payment_term_query"] == "30 ngày"
    assert [(line["product_query"], line["quantity"]) for line in facts["line_updates"]] == expected_lines


@pytest.mark.parametrize("old_lines", [[], [{}]])
def test_old_pending_draft_recovers_original_facts_and_displayed_order(quote_api, old_lines):
    send, draft, store = quote_api
    old = {
        "draft_type": "quotation", "draft_id": "older-quote", "version": 1,
        "content": "Báo giá nháp",
        "quotation_data": {"lines": old_lines, "partner_id": 11, "validity_date": "2026-12-23"},
        "quotation_hints": {"customer_query": CUSTOMER, "partner_label": CUSTOMER,
                            "selection": {"kind": "pricelists", "line_index": 1,
                                          "ids": [1, 2, 3, 9], "at": time.time()}},
    }
    scope = ("https://odoo.invalid", 100, 100, "test-binding")
    store.set_active_draft(*scope, old, database="test")
    store.append_turn(*scope, "user", MESSAGE, database="test")
    store.append_turn(*scope, "assistant", "1. Mặc định (VND)\n2. KH thương mại (VND)", database="test")
    store.set_last_read_data(*scope, "business_candidates_pricelists",
                             {"kind": "pricelists", "data": {"items": [PRICELISTS[1], PRICELISTS[0],
                                                                               PRICELISTS[2], PRICELISTS[3]]}},
                             database="test")

    response = send("1", 100)
    data = draft()["quotation_data"]
    assert data["pricelist_id"] == 1  # first displayed ID, even if cache order changed
    assert data["payment_term_id"] == 19
    assert data["lines"] == [{"product_id": 22, "quantity": 2}]
    assert "BÁN HÀNG" in response and "THEO DÕI" in response


def test_unmatched_product_keeps_user_facts_pending(quote_api, monkeypatch):
    send, draft, _ = quote_api
    original_request = quote_collector.request

    async def product_missing(context, method, path, params):
        if params["kind"] == "products":
            return {"items": []}
        return await original_request(context, method, path, params)

    monkeypatch.setattr(quote_collector, "request", product_missing)
    send("tạo giúp mình một báo giá mới", 0)
    response = send(MESSAGE, 1)
    assert "Ghế nhựa" in response and "Không tìm thấy" in response
    saved = draft()
    assert saved["quotation_data"]["partner_id"] == 11
    assert saved["quotation_data"]["validity_date"] == "2026-12-23"
    assert saved["quotation_data"]["payment_term_id"] == 19
    assert saved["quotation_data"]["lines"] == [{"quantity": 2}]
    assert saved["quotation_hints"]["product_query_1"] == "Ghế nhựa"


def test_partial_successful_model_output_is_completed_from_user_text(quote_api, monkeypatch):
    send, draft, _ = quote_api
    monkeypatch.setattr(
        natural_pipeline.natural_pipeline, "_call_gemini_raw",
        AsyncMock(return_value=json.dumps({"action": "update", "customer_query": CUSTOMER,
                                           "validity_date": "2026-12-23"}, ensure_ascii=False)),
    )
    send("tạo giúp mình một báo giá mới", 0)
    first = send(MESSAGE, 1)
    assert "BÁN HÀNG" in first
    data = draft()["quotation_data"]
    assert data["pricelist_id"] == 1
    assert data["payment_term_id"] == 19
    assert data["lines"] == [{"product_id": 22, "quantity": 2}]


def test_old_draft_after_pricelist_selection_recovers_on_show(quote_api):
    send, draft, store = quote_api
    scope = ("https://odoo.invalid", 100, 100, "test-binding")
    old = {
        "draft_type": "quotation", "draft_id": "older-selected-quote", "version": 1,
        "content": "Báo giá nháp",
        "quotation_data": {"lines": [], "partner_id": 11, "validity_date": "2026-12-23",
                           "pricelist_id": 1},
        "quotation_hints": {"customer_query": CUSTOMER, "partner_label": CUSTOMER,
                            "pricelist_label": "Mặc định (VND)"},
    }
    store.set_active_draft(*scope, old, database="test")
    store.append_turn(*scope, "user", MESSAGE, database="test")
    store.append_turn(*scope, "assistant", "1. Mặc định (VND)\n2. KH thương mại (VND)", database="test")
    store.append_turn(*scope, "user", "1", database="test")
    store.append_turn(*scope, "assistant", "Cần bổ sung: điều khoản thanh toán, sản phẩm và số lượng.", database="test")

    response = send("xem báo giá", 101)
    assert "BÁN HÀNG" in response and "THEO DÕI" in response
    data = draft()["quotation_data"]
    assert data["partner_id"] == 11 and data["pricelist_id"] == 1
    assert data["validity_date"] == "2026-12-23" and data["payment_term_id"] == 19
    assert data["lines"] == [{"product_id": 22, "quantity": 2}]
