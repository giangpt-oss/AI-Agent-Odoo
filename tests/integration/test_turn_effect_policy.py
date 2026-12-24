import time
from unittest.mock import AsyncMock, Mock

import pytest

from app.domain.intent_schema import IntentAnalysisResult
from app.services.confirmation_service import OptionButtonsMessage
from app.services.natural_pipeline import NaturalPipeline
from app.services.turn_ledger import TurnLedger, decode_messages
from app.services.unified_executor import unified_executor


@pytest.mark.parametrize("kind,tool", [
    ("action_confirm", None), ("action_cancel", None),
    ("read", "business.purchase_approval_button"), ("read", "reports.cancel"),
    ("read", "business.draft"), ("read", "business.stock_flow"),
    ("read", "undeclared.tool"),
])
def test_no_effectful_read(kind, tool):
    intent = IntentAnalysisResult(intent_type=kind, tool_name=tool)
    assert NaturalPipeline()._enforce_read_only(intent) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,handler", [
    ("action_confirm", "_handle_confirm"), ("action_cancel", "_handle_cancel"),
    ("read", "_handle_read"),
])
async def test_dispatch_never_treats_model_as_button(monkeypatch, kind, handler):
    spy = Mock() if kind == "action_cancel" else AsyncMock()
    monkeypatch.setattr(unified_executor, handler, spy)
    intent = IntentAnalysisResult(intent_type=kind, confirmation_id="c_0123abcd",
        tool_name="business.purchase_approval_button" if kind == "read" else None)
    await unified_executor.execute(intent, Mock(), 7, 7,
        {"_user_text": "Tôi còn những việc nào?", "_route_meta": {"route_mode": "read"}},
        time.time() + 30, {})
    spy.assert_not_called()


def test_replay_options(tmp_path):
    ledger = TurnLedger(tmp_path / "ledger.db")
    assert ledger.record_turn_start("r", 1, 7, 7)
    labels = ["Công ty TNHH Thiết bị Y tế và Kỹ thuật Hải Minh " + city for city in ("HN", "HCM")]
    ledger.record_turn_completed("r", [OptionButtonsMessage("Chọn", labels)])
    message, = decode_messages(ledger.get_turn_record("r")["messages_json"])
    assert message.options == labels


@pytest.mark.asyncio
@pytest.mark.parametrize("text,expected", [
    ("Chỉ xem thông tin, không xác nhận đơn mua P00061", "read"),
    ("Gửi tôi thông tin đơn mua P00061", "read"),
    ("Tôi không muốn duyệt đơn mua P00061", "reply"),
    ("Soạn email cho An, đừng gửi vội", "draft"),
])
async def test_scope_before_routing(text, expected):
    from app.domain.gateway_context import GatewayUserContext
    pipeline = NaturalPipeline()
    context = GatewayUserContext(user_id=7, tenant="t", database="d", odoo_uid=1)
    result = await pipeline.analyze_input(text, context, {})
    assert result.intent_type.value == expected
    if expected == "read":
        assert result.tool_name == "odoo.purchases.search"
        assert result.parameters == {"query": "P00061"}
    if expected == "draft":
        assert result.draft.recipient == "An"


def test_transport_decision_is_scoped_and_expiring():
    from types import SimpleNamespace
    from app.api.v1.internal import TelegramTurnRequest, VerifiedEvent
    from app.services.action_policy import bind_decision

    ctx = SimpleNamespace(telegram_binding_id="link")
    req = TelegramTurnRequest(request_id="tg-2", gateway_user_id=1, telegram_user_id=7,
                              chat_id=7, text="/confirm c_0123abcd", telegram_binding_id="link")
    assert not bind_decision(req, ctx, {}, True)
    assert bind_decision(req, ctx, {}, False)
    req.verified_event = VerifiedEvent(command="confirm", target="c_0123abcd", actor_id=7, chat_id=7,
        message_id=42, event_id="click", binding_id="link", source_request_id="tg-1", expires_at=time.time()+60)
    session = {}
    assert bind_decision(req, ctx, session, True)
    assert session["_decision"] == ("confirm", "c_0123abcd")
    for key, bad in [("actor_id", 8), ("chat_id", 8), ("binding_id", "other"), ("message_id", 0),
                     ("target", "c_1123abcd"), ("command", "cancel"), ("expires_at", 1)]:
        altered = req.model_copy(deep=True)
        setattr(altered.verified_event, key, bad)
        assert not bind_decision(altered, ctx, {}, True)


@pytest.mark.asyncio
async def test_telegram_turn_blocks_inferred_confirm_and_consumes_only_real_button(monkeypatch, tmp_path):
    from app.api.v1 import internal
    from app.services.conversation_history_store import ConversationHistoryStore
    from app.services.confirmation_service import ConfirmationPreview

    turns = TurnLedger(tmp_path / "turns.db")
    monkeypatch.setattr(internal, "turn_ledger", turns)
    monkeypatch.setattr(internal, "conversation_history_store", ConversationHistoryStore(str(tmp_path / "ctx.db")))
    monkeypatch.setattr(internal.gateway_client, "resolve_identity", AsyncMock(return_value={
        "user_id": 1, "tenant": "test", "database": "db", "odoo_uid": 1, "telegram_user_id": 7,
        "chat_id": 7, "telegram_binding_id": "link", "permissions": ["tasks.write"],
        "status": "OK", "contract_version": "v2",
    }))
    cid = "c_0123abcd"
    confirm = AsyncMock(return_value=["confirmed"])
    monkeypatch.setattr(unified_executor, "_handle_confirm", confirm)
    monkeypatch.setattr(internal.natural_pipeline, "analyze_input", AsyncMock(
        return_value=IntentAnalysisResult(intent_type="action_confirm", confirmation_id=cid)))

    async def send(uid, text, event=None):
        req = internal.TelegramTurnRequest(request_id=uid, gateway_user_id=1, chat_id=7,
            telegram_user_id=7, telegram_binding_id="link", text=text, verified_event=event)
        return await internal.handle_telegram_turn(req, None)

    await send("lookup", "Tôi còn những việc nào?")
    confirm.assert_not_called()
    button = dict(command="confirm", target=cid, actor_id=7, chat_id=7, message_id=22,
        binding_id="link", event_id="click", source_request_id="tg-1", expires_at=time.time()+30)
    await send("bad", "/confirm " + cid, button)
    confirm.assert_not_called()
    scope = turns.get_turn_record("lookup")["cache_scope"]
    turns.record_turn_start("tg-1", 1, 7, 7, "link", "hash")
    turns.record_turn_completed("tg-1", [ConfirmationPreview("preview", cid)], scope)
    for _ in range(2):
        reply = await send("valid", "/confirm " + cid, button)
        assert reply.messages == ["confirmed"]
    confirm.assert_awaited_once()


@pytest.mark.parametrize("text", ["đồng ý", "xác nhận", "không xác nhận", "hủy"])
def test_missing_reference_never_authorizes_single_pending_action(monkeypatch, text):
    from types import SimpleNamespace
    from app.services.action_policy import bind_decision
    from app.services.confirmation_service import confirmation_service

    monkeypatch.setattr(confirmation_service, "list_pending_confirmations",
                        lambda **_: [{"confirmation_id": "c_0123abcd"}])
    req = SimpleNamespace(text=text, verified_event=None, uploaded_files=[], chat_id=7)
    session = {}
    bind_decision(req, SimpleNamespace(user_id=1, telegram_binding_id="link"), session, False)
    assert "_decision" not in session


def _setup_quotation_turn_runtime(monkeypatch, tmp_path, *, two_stage: bool, permissions=None):
    from types import SimpleNamespace
    from app.api.v1 import internal
    from app.business import quote_collector, workflow
    from app.core import config as core_config
    from app.services import (
        confirmation_service as conf_mod,
        conversation_history_store as store_mod,
        natural_pipeline as np_mod,
        turn_router as tr_mod,
        unified_executor as ue_mod,
    )
    from app.services.confirmation_service import ConfirmationService
    from app.services.conversation_history_store import ConversationHistoryStore

    turns = TurnLedger(tmp_path / "turns.db")
    store = ConversationHistoryStore(str(tmp_path / "ctx.db"))
    confirmations = ConfirmationService(tmp_path / "confirmations.db")

    settings = SimpleNamespace(
        ENABLE_TWO_STAGE_ROUTER=two_stage,
        ENABLE_QUOTATIONS=True,
        ENABLE_REPORTING=False,
        ENABLE_BUSINESS_ACTIONS=False,
        ENABLE_QUOTATION_APPROVAL_FLOW=False,
        ENABLE_REACT_LOOP=False,
        GATEWAY_TO_AGENT_SECRET="test-secret",
    )
    for mod in (core_config, internal, np_mod, tr_mod):
        monkeypatch.setattr(mod, "get_settings", lambda: settings)

    from app.business import tools as business_tools
    from app.domain.tool_registry import ToolRegistry
    reg = ToolRegistry()
    business_tools.register(reg, reporting=False, quotation=True)
    monkeypatch.setattr(ue_mod.unified_executor, "registry", reg)
    monkeypatch.setattr(internal.natural_pipeline, "registry", reg)

    monkeypatch.setattr(internal, "turn_ledger", turns)
    for mod in (internal, store_mod, ue_mod):
        monkeypatch.setattr(mod, "conversation_history_store", store)
    for mod in (quote_collector, workflow):
        monkeypatch.setattr(mod, "store", store)
        monkeypatch.setattr(mod, "confirmation_service", confirmations)
    for mod in (conf_mod, ue_mod):
        monkeypatch.setattr(mod, "confirmation_service", confirmations)

    perms = list(permissions) if permissions is not None else ["sales.create", "tasks.write"]
    identity = {
        "user_id": 1, "tenant": "test", "database": "db", "odoo_uid": 1, "telegram_user_id": 7,
        "chat_id": 7, "telegram_binding_id": "link", "permissions": perms,
        "status": "OK", "contract_version": "v2",
    }
    monkeypatch.setattr(internal.gateway_client, "resolve_identity", AsyncMock(side_effect=lambda *a, **kw: dict(identity)))
    write_spy = AsyncMock(return_value={
        "status": "completed",
        "result": {"id": 99, "name": "S00099", "state": "draft"},
    })
    monkeypatch.setattr(internal.gateway_client, "execute_action", write_spy)
    monkeypatch.setattr(ue_mod.gateway_client, "execute_action", write_spy)

    # Even if LLM is reached, simulate model hallucinating confirm/cancel to verify it cannot bypass policy.
    async def hostile_llm(prompt, *args, **kwargs):
        lower = str(prompt).casefold()
        if "hủy" in lower or "không xác nhận" in lower:
            return '{"action": "cancel"}'
        return '{"action": "confirm"}'

    monkeypatch.setattr(internal.natural_pipeline, "_call_gemini_raw", AsyncMock(side_effect=hostile_llm))

    draft = store.set_active_draft(
        "test", 1, 7, "link",
        {
            "draft_type": "quotation",
            "draft_id": "quote_p01",
            "version": 1,
            "content": "Báo giá nháp",
            "quotation_data": {
                "partner_id": 11,
                "pricelist_id": 33,
                "validity_date": "2027-01-10",
                "payment_term_id": 5,
                "optional_fields": {"user_id": 1},
                "lines": [{"product_id": 22, "quantity": 1.0}],
            },
            "quotation_hints": {
                "customer_name": "Khách hàng Test",
                "pricelist_name": "Bảng giá chuẩn",
                "payment_term_name": "Thanh toán ngay",
                "optional": {"phase": "done"},
                "optional_default_context": "fixture",
            },
        },
        database="db",
    )
    owner_key = "test:db:1"
    cid, preview = confirmations.create_confirmation(
        user_id=1, chat_id=7, telegram_binding_id="link",
        action="sales.quotation.create",
        arguments=draft["quotation_data"],
        preview_text="Báo giá nháp cho Khách hàng Test (SL: 1)",
        owner_key=owner_key,
        draft_id=draft["draft_id"],
        draft_version=draft["version"],
        telegram_user_id=7,
    )

    async def send(req_id, text, *, event=None, chat_id=7, telegram_user_id=7, binding_id="link"):
        req = internal.TelegramTurnRequest(
            request_id=req_id, gateway_user_id=1, chat_id=chat_id,
            telegram_user_id=telegram_user_id, telegram_binding_id=binding_id,
            text=text, verified_event=event,
        )
        return await internal.handle_telegram_turn(req, None)

    from tests.quote_preview_fixture import make_valid_preview
    from app.services.executor_handlers import confirmation as conf_handler_mod

    preview_holder = {"enabled": True, "override": None}

    async def fake_biz_request(context, method, path, payload=None, **kw):
        if method == "POST" and path == "quotations/preview":
            if not preview_holder["enabled"]:
                raise TimeoutError("Gateway preview timeout")
            if preview_holder["override"] is not None:
                return preview_holder["override"]
            return make_valid_preview((payload or {}).get("payload") or {})
        return {"status": "error", "message": f"Unexpected {method} {path}"}

    from app.business import client as biz_client_mod
    monkeypatch.setattr(biz_client_mod, "request", fake_biz_request)

    return SimpleNamespace(
        turns=turns, store=store, confirmations=confirmations, write_spy=write_spy,
        identity=identity, draft=draft, cid=cid, preview=preview, send=send, owner_key=owner_key,
        preview_holder=preview_holder,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("two_stage", [False, True])
@pytest.mark.parametrize("pending_count", [1, 2])
async def test_quotation_pending_blocks_bare_confirm_and_cancel_across_router_modes(
    monkeypatch, tmp_path, two_stage, pending_count
):
    env = _setup_quotation_turn_runtime(monkeypatch, tmp_path, two_stage=two_stage)
    second_cid = None
    if pending_count == 2:
        second_cid, _ = env.confirmations.create_confirmation(
            user_id=1, chat_id=7, telegram_binding_id="link",
            action="business.purchases.create",
            arguments={"partner_id": 50},
            preview_text="Tạo RFQ mua hàng cho NCC B",
            owner_key=env.owner_key,
            telegram_user_id=7,
        )

    for idx, phrase in enumerate(("có", "ok", "đồng ý", "không xác nhận", "hủy"), 1):
        await env.send(f"bare-{two_stage}-{pending_count}-{idx}", phrase)
        assert env.write_spy.await_count == 0, f"Unexpected write for phrase={phrase!r}"
        assert env.confirmations.get_confirmation(env.cid)["status"] == "pending", (
            f"Implicit state change on quotation confirmation for phrase={phrase!r} (two_stage={two_stage})"
        )
        if second_cid:
            assert env.confirmations.get_confirmation(second_cid)["status"] == "pending", (
                f"Implicit state change on second confirmation for phrase={phrase!r}"
            )
        assert env.store.get_active_draft("test", 1, 7, "link", database="db") is not None, (
            f"Active draft was unexpectedly cleared for phrase={phrase!r}"
        )

    # Status queries remain readable without triggering writes or cancels.
    status_quote = await env.send(f"status-q-{two_stage}-{pending_count}", "trạng thái báo giá")
    assert status_quote.messages and "Chờ xác nhận" in status_quote.messages[0]
    status_cid = await env.send(f"status-id-{two_stage}-{pending_count}", f"/status {env.cid}")
    assert status_cid.messages and env.cid in status_cid.messages[0]
    assert env.write_spy.await_count == 0
    assert env.confirmations.get_confirmation(env.cid)["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("two_stage", [False, True])
async def test_quotation_button_checks_version_scope_replay_and_explicit_id(
    monkeypatch, tmp_path, two_stage
):
    from fastapi import HTTPException
    from app.services.confirmation_service import ConfirmationPreview

    env = _setup_quotation_turn_runtime(monkeypatch, tmp_path, two_stage=two_stage)

    # Capture authentic cache_scope from an ordinary read turn.
    await env.send("probe-scope", "trạng thái báo giá")
    scope = env.turns.get_turn_record("probe-scope")["cache_scope"]
    env.turns.record_turn_start("preview-v1", 1, 7, 7, "link", "h-v1")
    env.turns.record_turn_completed("preview-v1", [ConfirmationPreview("preview v1", env.cid)], scope)

    # 1. Edit draft quantity (v1 -> v2) and verify old v1 button cannot execute.
    updated_payload = {**env.draft["quotation_data"], "lines": [{"product_id": 22, "quantity": 3.0}]}
    v2_draft = env.store.set_active_draft(
        "test", 1, 7, "link",
        {**env.draft, "quotation_data": updated_payload},
        database="db",
        expected_version=1,
        expected_draft_id=env.draft["draft_id"],
    )
    assert v2_draft["version"] == 2
    stale_button = dict(
        command="confirm", target=env.cid, actor_id=7, chat_id=7, message_id=101,
        binding_id="link", event_id="ev-stale", source_request_id="preview-v1", expires_at=time.time() + 60,
    )
    stale_reply = await env.send("click-stale-v1", f"/confirm {env.cid}", event=stale_button)
    assert env.write_spy.await_count == 0
    assert "phiên bản" in stale_reply.messages[0].lower() or "hiệu lực" in stale_reply.messages[0].lower()

    # 2. Issue fresh confirmation for v2 and test wrong chat / wrong binding / forged delivery.
    from tests.quote_preview_fixture import make_valid_preview
    v2_preview = make_valid_preview(v2_draft["quotation_data"])
    v2_draft = env.store.set_active_draft(
        "test", 1, 7, "link",
        {**v2_draft, "quotation_hints": {**(v2_draft.get("quotation_hints") or {}), "preview_pricing": v2_preview, "preview_digest": v2_preview["preview_digest"]}},
        database="db",
        expected_version=v2_draft["version"],
        expected_draft_id=v2_draft["draft_id"],
    )
    cid_v2, _ = env.confirmations.create_confirmation(
        user_id=1, chat_id=7, telegram_binding_id="link",
        action="sales.quotation.create",
        arguments=v2_draft["quotation_data"],
        preview_text="Báo giá nháp v2 (SL: 3)",
        owner_key=env.owner_key,
        draft_id=v2_draft["draft_id"],
        draft_version=v2_draft["version"],
        telegram_user_id=7,
    )
    env.turns.record_turn_start("preview-v2", 1, 7, 7, "link", "h-v2")
    env.turns.record_turn_completed("preview-v2", [ConfirmationPreview("preview v2", cid_v2)], scope)

    wrong_chat_btn = dict(
        command="confirm", target=cid_v2, actor_id=7, chat_id=999, message_id=102,
        binding_id="link", event_id="ev-wchat", source_request_id="preview-v2", expires_at=time.time() + 60,
    )
    await env.send("click-wrong-chat", f"/confirm {cid_v2}", event=wrong_chat_btn)
    assert env.write_spy.await_count == 0

    wrong_bind_btn = dict(
        command="confirm", target=cid_v2, actor_id=7, chat_id=7, message_id=103,
        binding_id="other-link", event_id="ev-wbind", source_request_id="preview-v2", expires_at=time.time() + 60,
    )
    await env.send("click-wrong-bind", f"/confirm {cid_v2}", event=wrong_bind_btn)
    assert env.write_spy.await_count == 0

    with pytest.raises(HTTPException) as bind_err:
        await env.send("click-req-wrong-bind", f"/confirm {cid_v2}", binding_id="other-link")
    assert bind_err.value.status_code == 403
    assert env.write_spy.await_count == 0

    forged_btn = dict(
        command="confirm", target=cid_v2, actor_id=7, chat_id=7, message_id=104,
        binding_id="link", event_id="ev-forged", source_request_id="preview-v1", expires_at=time.time() + 60,
    )
    await env.send("click-forged", f"/confirm {cid_v2}", event=forged_btn)
    assert env.write_spy.await_count == 0
    assert env.confirmations.get_confirmation(cid_v2)["status"] == "pending"

    # 3. Valid button for v2 executes once; both identical-request and new-request replays never re-execute.
    valid_btn = dict(
        command="confirm", target=cid_v2, actor_id=7, chat_id=7, message_id=105,
        binding_id="link", event_id="ev-valid", source_request_id="preview-v2", expires_at=time.time() + 60,
    )
    first_ok = await env.send("click-valid-v2", f"/confirm {cid_v2}", event=valid_btn)
    assert "S00099" in first_ok.messages[0]
    assert env.write_spy.await_count == 1
    assert env.confirmations.get_confirmation(cid_v2)["status"] == "completed"

    replay_same_req = await env.send("click-valid-v2", f"/confirm {cid_v2}", event=valid_btn)
    assert replay_same_req.messages == first_ok.messages
    assert env.write_spy.await_count == 1

    replay_new_req = await env.send("click-valid-v2-replay", f"/confirm {cid_v2}", event=valid_btn)
    assert "đã được thực thi" in replay_new_req.messages[0].lower()
    assert env.write_spy.await_count == 1

    # 4. Explicit-ID text command: allowed only when two_stage=False AND permission/ownership pass.
    cid_id, _ = env.confirmations.create_confirmation(
        user_id=1, chat_id=7, telegram_binding_id="link",
        action="sales.quotation.create",
        arguments=v2_draft["quotation_data"],
        preview_text="Báo giá nháp cho lệnh kèm ID",
        owner_key=env.owner_key,
        draft_id=v2_draft["draft_id"],
        draft_version=v2_draft["version"],
        telegram_user_id=7,
    )
    # First revoke sales.create -> must NOT execute even with explicit ID.
    env.identity["permissions"] = ["tasks.write"]
    cid_no_perm, _ = env.confirmations.create_confirmation(
        user_id=1, chat_id=7, telegram_binding_id="link",
        action="sales.quotation.create",
        arguments=v2_draft["quotation_data"],
        preview_text="Báo giá thiếu quyền",
        owner_key=env.owner_key,
        draft_id=v2_draft["draft_id"],
        draft_version=v2_draft["version"],
        telegram_user_id=7,
    )
    await env.send("cmd-no-perm", f"/confirm {cid_no_perm}")
    assert env.write_spy.await_count == 1

    # Restore permission and test explicit ID command (wrong chat blocked; owner executes once when two_stage=False).
    env.identity["permissions"] = ["sales.create", "tasks.write"]
    env.identity["chat_id"] = 999
    await env.send("cmd-wrong-chat-id", f"/confirm {cid_id}", chat_id=999)
    assert env.write_spy.await_count == 1
    assert env.confirmations.get_confirmation(cid_id)["status"] == "pending"

    env.identity["chat_id"] = 7
    await env.send("cmd-explicit-id", f"/confirm {cid_id}")
    if two_stage:
        assert env.write_spy.await_count == 1
        assert env.confirmations.get_confirmation(cid_id)["status"] == "pending"
    else:
        assert env.write_spy.await_count == 2
        assert env.confirmations.get_confirmation(cid_id)["status"] == "completed"

    # 5. Real Telegram cancel button still cancels cleanly with 0 writes.
    cid_cancel, _ = env.confirmations.create_confirmation(
        user_id=1, chat_id=7, telegram_binding_id="link",
        action="sales.quotation.create",
        arguments=v2_draft["quotation_data"],
        preview_text="Báo giá nháp để test nút hủy",
        owner_key=env.owner_key,
        draft_id=v2_draft["draft_id"],
        draft_version=v2_draft["version"],
        telegram_user_id=7,
    )
    env.turns.record_turn_start("preview-cancel", 1, 7, 7, "link", "h-cancel")
    env.turns.record_turn_completed("preview-cancel", [ConfirmationPreview("preview cancel", cid_cancel)], scope)
    cancel_btn = dict(
        command="cancel", target=cid_cancel, actor_id=7, chat_id=7, message_id=106,
        binding_id="link", event_id="ev-cancel", source_request_id="preview-cancel", expires_at=time.time() + 60,
    )
    writes_before_cancel = env.write_spy.await_count
    await env.send("click-valid-cancel", f"/cancel {cid_cancel}", event=cancel_btn)
    assert env.write_spy.await_count == writes_before_cancel
    assert env.confirmations.get_confirmation(cid_cancel)["status"] == "cancelled"


@pytest.mark.asyncio
async def test_quotation_confirm_stops_before_create_when_gateway_preview_unreachable(monkeypatch, tmp_path):
    from app.services.confirmation_service import ConfirmationPreview

    env = _setup_quotation_turn_runtime(monkeypatch, tmp_path, two_stage=True)
    env.preview_holder["enabled"] = False
    await env.send("probe-scope-down", "trạng thái báo giá")
    scope = env.turns.get_turn_record("probe-scope-down")["cache_scope"]
    env.turns.record_turn_start("preview-down", 1, 7, 7, "link", "h-down")
    env.turns.record_turn_completed("preview-down", [ConfirmationPreview("preview down", env.cid)], scope)

    btn = dict(
        command="confirm", target=env.cid, actor_id=7, chat_id=7, message_id=201,
        binding_id="link", event_id="ev-down", source_request_id="preview-down", expires_at=time.time() + 60,
    )
    reply = await env.send("click-preview-down", f"/confirm {env.cid}", event=btn)
    assert env.write_spy.await_count == 0
    assert "chưa" in reply.messages[0].lower() or "không thể" in reply.messages[0].lower()
    assert env.confirmations.get_confirmation(env.cid)["status"] == "failed"
