"""Gateway response failures retain enough detail to reconcile a quotation write."""
from types import SimpleNamespace

import httpx
import pytest

from app.business import client as business_client


@pytest.mark.asyncio
@pytest.mark.parametrize('response,expected_status', [
    (httpx.Response(500, text='Internal Server Error'), 'gateway_error'),
    (httpx.Response(200, json=['unexpected']), 'gateway_error'),
    (httpx.Response(200, json={'status': 'in_progress', 'message': 'Đang đối soát.'}), 'in_progress'),
])
async def test_feedback_gateway_response_contract(monkeypatch, response, expected_status):
    captured = []

    def handle(request):
        captured.append(request)
        return response

    native_client = httpx.AsyncClient
    monkeypatch.setattr(business_client.httpx, 'AsyncClient',
                        lambda **kwargs: native_client(transport=httpx.MockTransport(handle), **kwargs))
    monkeypatch.setattr(business_client.gateway_client, 'base_url', 'http://gateway.invalid')
    monkeypatch.setattr(business_client.gateway_client, '_headers', lambda: {'Authorization': 'Bearer fixture'})
    context = SimpleNamespace(user_id=2, telegram_user_id=8, chat_id=8,
                              telegram_binding_id='bound-chat')
    result = await business_client.request(context, 'POST', 'quotations/approval-decision',
        {'token': 'f' * 24, 'feedback': 'đổi số lượng lên 3'})
    assert result['status'] == expected_status
    if response.status_code == 500:
        assert result['http_status'] == 500
    assert captured[0].url.path.endswith('/users/2/quotations/approval-decision')
    assert b'bound-chat' in captured[0].content
