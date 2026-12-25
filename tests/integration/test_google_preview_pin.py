"""Exercise real preview, persistence, confirmation and gateway dispatch boundary."""
from dataclasses import asdict, replace
import time
from unittest.mock import AsyncMock

import pytest

from app.domain.gateway_context import GatewayUserContext
from app.domain.intent_schema import IntentAnalysisResult
from app.services.confirmation_service import ConfirmationService
from app.services.unified_executor import unified_executor


@pytest.fixture
def actor(tmp_path, monkeypatch):
    ledger = ConfirmationService(tmp_path / "ledger.db")
    monkeypatch.setattr("app.services.unified_executor.confirmation_service", ledger)
    ctx = GatewayUserContext(user_id=1, tenant="https://erp.example.test", database="company", odoo_uid=2,
                             telegram_user_id=7, chat_id=7, telegram_binding_id="link", google_account_id=11,
                             google_account_email="a@example.test", google_selection_version=3,
                             permissions={"gmail.send", "calendar.write", "workspace.drive.write"})
    client = unified_executor.gateway_client
    monkeypatch.setattr(client, "resolve_identity", AsyncMock(return_value=asdict(ctx)))
    monkeypatch.setattr(client, "execute_action", AsyncMock(return_value={"status": "completed", "result": {"id": "item"}}))
    monkeypatch.setattr(client, "workspace_prepare", AsyncMock(return_value={
        "status": "OK", "arguments": {"_ticket": "signed", "method": "files.create", "body": {"name": "Report"}},
        "executing_account": {"id": 11, "email": "a@example.test", "selection_version": 3},
    }))
    return ctx, client, ledger


async def preview(ctx, tool):
    args = {
        "calendar.events.create": {"summary": "Demo", "start_time": "2030-11-23T10:00:00+07:00",
                                   "attendees": ["b@example.test"]},
        "gmail.messages.send": {"to": "b@example.test", "subject": "Demo", "body": "private-A"},
        "workspace.drive.write": {"method": "files.create", "body": {"name": "Report"}},
    }[tool]
    intent = IntentAnalysisResult(intent_type="prepare_write", tool_name=tool,
                                  parameters={**args, "google_account_id": 99, "google_selection_version": 42})
    messages = await unified_executor._handle_prepare_write(intent, ctx, 7)
    assert hasattr(messages[0], "confirmation_id"), messages
    return messages[0]


async def confirm(ctx, cid):
    return await unified_executor.execute(IntentAnalysisResult(intent_type="action_confirm", confirmation_id=cid),
                                          ctx, 7, 7, {"_decision": ("confirm", cid)}, time.time() + 20, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["gmail.messages.send", "calendar.events.create", "workspace.drive.write"])
@pytest.mark.parametrize("change", [{"google_account_id": 12}, {"google_selection_version": 5},
                                    {"google_account_id": None}, {"permissions": []}])
async def test_changed_selection_rejected_before_dispatch(actor, tool, change):
    ctx, client, ledger = actor
    p = await preview(ctx, tool)
    client.resolve_identity.return_value = asdict(replace(ctx, **change))
    result = await confirm(ctx, p.confirmation_id)
    client.execute_action.assert_not_awaited()
    assert ledger.get_confirmation(p.confirmation_id)["status"] == "failed"
    assert "private-A" not in str(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["gmail.messages.send", "calendar.events.create", "workspace.drive.write"])
async def test_verified_account_survives_restart_and_dispatches_once(actor, tool, monkeypatch):
    ctx, client, ledger = actor
    p = await preview(ctx, tool)
    assert "a@example.test" in p
    if tool != "workspace.drive.write":
        assert "b@example.test" in p and "Demo" in p
    monkeypatch.setattr("app.services.unified_executor.confirmation_service", ConfirmationService(ledger.db_path))
    await confirm(ctx, p.confirmation_id)
    await confirm(ctx, p.confirmation_id)
    client.execute_action.assert_awaited_once()
    sent = client.execute_action.await_args.kwargs
    assert sent["google_account_id"] == 11 and sent["google_selection_version"] == 3
    assert "google_account_id" not in sent["arguments"]
    if tool == "workspace.drive.write":
        assert sent["arguments"]["_ticket"] == "signed"


@pytest.mark.asyncio
async def test_legacy_confirmation_cannot_send(actor):
    ctx, client, ledger = actor
    cid, _ = ledger.create_confirmation(1, 7, "link", "gmail.send", {}, "private-A",
                                        owner_key=ctx.owner_key, telegram_user_id=7)
    result = await confirm(ctx, cid)
    client.execute_action.assert_not_awaited()
    assert "private-A" not in str(result)
    assert ledger.get_confirmation(cid)["status"] == "failed"


@pytest.mark.asyncio
async def test_p04_switch_a1_to_a2_and_revoked_a1_blocks_with_reconnect_guidance(actor):
    """P0.4: switching A1 -> A2 blocks old preview, executes new preview under A2; revoked A1 guides reconnect."""
    ctx_a1, client, ledger = actor
    preview_a1 = await preview(ctx_a1, "gmail.messages.send")
    assert "a@example.test" in str(preview_a1)

    # Switch to A2 (id=12, version=4)
    ctx_a2 = replace(
        ctx_a1,
        google_account_id=12,
        google_account_email="a2@example.test",
        google_selection_version=4,
    )
    client.resolve_identity.return_value = asdict(ctx_a2)
    blocked = await confirm(ctx_a1, preview_a1.confirmation_id)
    client.execute_action.assert_not_awaited()
    assert ledger.get_confirmation(preview_a1.confirmation_id)["status"] == "failed"
    assert "private-A" not in str(blocked)

    # New preview under A2 shows A2 and executes strictly under A2 (by account_id=12, version=4)
    preview_a2 = await preview(ctx_a2, "gmail.messages.send")
    assert "a2@example.test" in str(preview_a2)
    ok = await confirm(ctx_a2, preview_a2.confirmation_id)
    assert "thành công" in str(ok).lower()
    client.execute_action.assert_awaited_once()
    sent = client.execute_action.await_args.kwargs
    assert sent["google_account_id"] == 12
    assert sent["google_selection_version"] == 4

    # Revoked A1 (same account_id=11, version=3, but permissions lost -> must block & instruct reconnect)
    client.execute_action.reset_mock()
    client.resolve_identity.return_value = asdict(ctx_a1)
    preview_revoked = await preview(ctx_a1, "gmail.messages.send")
    client.resolve_identity.return_value = asdict(replace(ctx_a1, permissions=set()))
    revoked_reply = await confirm(ctx_a1, preview_revoked.confirmation_id)
    client.execute_action.assert_not_awaited()
    assert ledger.get_confirmation(preview_revoked.confirmation_id)["status"] == "failed"
    assert "kết nối lại" in str(revoked_reply).lower()
    assert "portal" in str(revoked_reply).lower()
