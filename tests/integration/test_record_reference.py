from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.business import operations
from app.business.purchase_local import interpret_purchase_flow, interpret_purchase_create
from app.domain.gateway_context import GatewayUserContext
from app.services.conversation_history_store import ConversationHistoryStore
from app.services.executor_handlers.prepare_write import PrepareWriteHandler
from app.services.executor_handlers.read import ReadHandler


@pytest.mark.parametrize("text", [
    "Không cần hủy đơn mua P00061", "TOI KHONG MUON DUYET DON MUA P00061",
    "Tôi không muốn duyệt đơn mua P00061", "không duyệt P00061",
    "Chỉ xem thông tin, không xác nhận đơn mua P00061", "Gửi tôi thông tin đơn mua P00061",
    "Tạo đơn mua 3 ghế rồi gửi mail cho tôi",
])
def test_no_negated_or_misdirected_purchase(text):
    assert interpret_purchase_flow(text) is None
    assert interpret_purchase_create(text) is None


def test_no_history_guess():
    result = interpret_purchase_flow("duyệt đơn mua thứ nhất", history=[{"content": "P00001, P00002"}])
    assert not result["purchase_name"]


def actor():
    return GatewayUserContext(user_id=2, chat_id=3, tenant="org", database="db", telegram_binding_id="b",
                              odoo_uid=4, permissions={"crm.read", "crm.write"})


@pytest.mark.asyncio
async def test_purchase_results_preserve_order_and_check_reply(tmp_path, monkeypatch):
    context = actor()
    handler = ReadHandler()
    handler.registry = SimpleNamespace(get_tool=lambda name: SimpleNamespace(required_permission=None))
    history = handler.conversation_history_store = ConversationHistoryStore(str(tmp_path / "history.db"))
    rows = [{"id": n, "name": f"P{n:05}", "company_id": [7, "Company"], "write_date": "v1",
             "state": "to approve"} for n in (1, 2)]
    for key, records in [("old", rows), ("new", rows[::-1])]:
        context.request_id = key
        handler.gateway_client = SimpleNamespace(query_odoo=AsyncMock(return_value={"status": "OK", "items": records}))
        messages = await handler._handle_read(SimpleNamespace(tool_name="odoo.purchases.search", parameters={}),
                                              context, 3, {}, 30)
        assert messages[0].index(records[0]["name"]) < messages[0].index(records[1]["name"])
    session = history.get_session("org", 2, 3, "b", "db")
    assert "purchase_results" in session["last_read"]

    def resolve(text, key=None):
        source = dict(session, reply_to_message_id=23, reply_to_result_key=key) if key else session
        return interpret_purchase_flow(text, last_read=source["last_read"], session_context=source,
                                       owner_key=context.owner_key)

    assert resolve("duyệt đơn mua thứ nhất")["purchase_name"] == "P00002"
    target = resolve("duyệt đơn mua thứ nhất", "old")
    assert target["purchase_name"] == "P00001"
    assert target["target_id"] == 1 and target["company_id"] == 7
    for text, key in [("duyệt đơn mua thứ ba", None), ("duyệt đơn đó", None),
                      ("duyệt P00002 thứ nhất", "old"), ("duyệt P00001", "missing")]:
        assert not resolve(text, key).get("purchase_name")

    monkeypatch.setattr(operations, "allowed_action", lambda *args: True)
    prepare = AsyncMock()
    monkeypatch.setattr(operations, "prepare", prepare)
    for items in [[], [dict(rows[0], id=10)], [dict(rows[0], write_date="v2")]]:
        request = AsyncMock(return_value={"items": items})
        monkeypatch.setattr(operations, "request", request)
        await operations.read("business.purchase_flow", target, context)
        assert request.await_count == 1 and request.await_args.args[2] == "business/lookup"
    prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [[], [21, 22], [21]])
async def test_crm_update_never_turns_into_create(monkeypatch, ids):
    from app.core.config import get_settings
    monkeypatch.setattr(get_settings(), "ENABLE_BUSINESS_ACTIONS", True)
    context = actor()
    handler = PrepareWriteHandler()
    handler.registry = SimpleNamespace(get_tool=lambda name: SimpleNamespace(required_permission="crm.write"))
    handler.crm_provider = SimpleNamespace(search_leads=AsyncMock(return_value=[{"id": i, "name": "ABC"} for i in ids]))
    handler.conversation_history_store = SimpleNamespace(get_session=lambda *args, **kwargs: {})
    intent = SimpleNamespace(tool_name="crm.leads.update", parameters={"name": "ABC", "expected_revenue": 40})
    read = AsyncMock(return_value=[])
    monkeypatch.setattr(operations, "read", read)
    await handler._handle_prepare_write(intent, context, 3)
    if len(ids) != 1:
        read.assert_not_awaited()
    else:
        args = read.await_args.args[1]
        assert args["business_action"] == "business.crm.update"
        assert args["data"] == {"target_id": 21, "values": {"expected_revenue": 40}}
