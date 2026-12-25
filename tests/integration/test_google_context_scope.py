"""Capture real model inputs and reject stale Workspace callbacks."""
from dataclasses import asdict, replace
import time
from unittest.mock import AsyncMock

import pytest

from app.api.v1 import internal
from app.domain.gateway_context import GatewayUserContext
from app.services.conversation_history_store import ConversationHistoryStore
from app.services.natural_pipeline import natural_pipeline
from app.services.react_loop import ReactAgentLoop
from app.services.turn_router import TurnRouter, _extract_valid_lists


def actor():
    return GatewayUserContext(user_id=1, chat_id=7, telegram_user_id=7, telegram_binding_id="bound",
                              tenant="company", database="db", odoo_uid=4, google_account_id=12,
                              google_selection_version=3, permissions={"tasks.read", "calendar.read", "gmail.read"})


@pytest.mark.asyncio
async def test_all_model_inputs_and_candidates(monkeypatch):
    ctx = actor()
    session = {"history": [{"role": "assistant", "content": "secret-A-history"}],
               "active_draft": {"draft_type": "gmail", "body": "secret-A-draft"},
               "reply_to_text": "secret-A-reply", "_use_uploaded_file": True,
               "last_read": {"gmail": [{"subject": "secret-A-mail"}],
                             "calendar": [{"summary": "secret-A-event", "_google_account_id": 11}],
                             "telegram_uploaded_file": [{"content": "secret-A-file"}],
                             "tasks": [{"title": "Gọi An"}]}}
    calls = [AsyncMock(return_value='{"mode":"clarify"}'),
             AsyncMock(return_value='{"intent_type":"clarify","clarification_prompt":"?"}'),
             AsyncMock(return_value='{"decision":"reply","reply":"OK"}')]
    await TurnRouter(llm_call=calls[0]).route("tra cứu", ctx, session)
    monkeypatch.setattr(natural_pipeline, "_call_gemini_raw", calls[1])
    await natural_pipeline._dispatch_with_llm("tra cứu", ctx, session)
    await ReactAgentLoop(llm_caller=calls[2]).run(
        user_text="tra cứu", context=ctx, session_context=session, registry=natural_pipeline.registry,
        execute_read=AsyncMock(), execute_prepare_write=AsyncMock(),
        initial_steps=[("tasks.list", {}, ["OK"])], deadline=time.time() + 20)
    for call in calls:
        assert call.await_count and "Gọi An" in str(call.await_args)
        assert "secret-A" not in str(call.await_args)
    assert set(_extract_valid_lists(session, ctx)) == {"tasks"}


@pytest.mark.asyncio
async def test_late_callback_has_no_reply_or_history(monkeypatch, tmp_path):
    ctx = actor()
    store = ConversationHistoryStore(str(tmp_path / "history.db"))
    monkeypatch.setattr(internal, "conversation_history_store", store)
    monkeypatch.setattr(internal.gateway_client, "resolve_identity", AsyncMock(return_value=asdict(ctx)))
    payload = internal.WorkspaceJobCompletedPayload(
        job_id="job", request_id="req", user_id=1, service="gmail", operation="read",
        status="failed", error_message="secret-A-error", telegram_chat_id=7, telegram_user_id=7,
        telegram_binding_id="bound", google_account_id=11, google_selection_version=2)
    result = await internal.workspace_job_completed_webhook(payload)
    assert result["status"] == "withheld" and result["messages"] == []
    assert "secret-A" not in str(store.get_session("company", 1, 7, "bound", "db"))


@pytest.mark.parametrize("change", [{"google_account_id": 13}, {"google_selection_version": 5},
                                    {"google_account_id": None}, {"permissions": {"tasks.read"}}])
def test_restart_isolates_google_keeps_local_records(tmp_path, change):
    from app.services.context_scope import current_actor

    db = str(tmp_path / "history.db")
    store = ConversationHistoryStore(db)
    ctx = actor()
    args = ("company", 1, 7, "bound")
    token = current_actor.set(ctx)
    try:
        store.append_turn(*args, "assistant", "secret-A-history", database="db")
        store.set_active_draft(*args, {"draft_type": "gmail", "body": "secret-A-draft",
                                       "updated_at": time.time()}, database="db")
        for category in ("gmail", "calendar", "telegram_uploaded_file"):
            store.set_last_read_data(*args, category, [{"name": "secret-A-" + category}], database="db")
        store.set_last_read_data(*args, "tasks", [{"title": "Gọi An"}], database="db")
        store.set_last_read_data(*args, "odoo.partners", [{"name": "ACME"}], database="db")
        before = store.get_session(*args, database="db")
        assert "secret-A-history" in str(before) and "secret-A-draft" in str(before)
        assert "secret-A-gmail" in str(before)
        current_actor.set(replace(ctx, **change))
        restarted = ConversationHistoryStore(db)
        after = restarted.get_session(*args, database="db")
        assert "secret-A" not in str(after)
        assert "Gọi An" in str(after) and "ACME" in str(after)
    finally:
        current_actor.reset(token)


@pytest.mark.asyncio
async def test_turn_replay_after_account_change(tmp_path, monkeypatch):
    import hashlib
    import json
    from fastapi import Request
    from app.services.context_scope import scope
    from app.services.turn_ledger import TurnLedger

    ledger = TurnLedger(tmp_path / "turns.db")
    monkeypatch.setattr(internal, "turn_ledger", ledger)
    ledger.record_turn_start("retry", 1, 7, 7, "bound", hashlib.sha256(b"Hello").hexdigest())
    ledger.record_turn_completed("retry", ["secret-A-response"], json.dumps(scope(actor())))
    identity = AsyncMock(return_value=asdict(actor()))
    monkeypatch.setattr(internal.gateway_client, "resolve_identity", identity)
    req = internal.TelegramTurnRequest(request_id="retry", gateway_user_id=1, telegram_user_id=7,
                                       chat_id=7, telegram_binding_id="bound", text="Hello")
    request = Request({"type": "http"})
    assert (await internal.handle_telegram_turn(req, request)).messages == ["secret-A-response"]
    identity.return_value = asdict(replace(actor(), google_account_id=13, google_selection_version=4))
    assert "secret-A" not in str((await internal.handle_telegram_turn(req, request)).messages)
