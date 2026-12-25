"""Authorization of turn effects. Tool transport ('read') is not an effect."""
import re
from enum import Enum

from app.domain.intent_schema import IntentType


class Effect(Enum):
    READ = "read"
    COLLECT = "collect"
    PREVIEW = "preview"
    EXECUTE = "execute"


EXECUTION = {"business.purchase_approval_button", "business.crm_button", "business.crm_edit", "reports.cancel"}
COLLECT = {"business.draft", "sales.quotation.draft", "sales.quotation.collect"}
PREVIEW = {
    "business.purchase_flow", "business.purchase_create", "business.purchase_update",
    "business.stock_create", "business.stock_flow", "business.quotation_flow",
    "business.quotation_chatter", "business.crm_flow", "business.rental_flow",
}
PURCHASE_COMMAND = {
    "purchase_edit": "edit", "purchase_approve": "submit", "purchase_grant": "approve",
    "purchase_feedback": "feedback", "purchase_reject": "reject",
}


def effect(tool):
    if not tool:
        return None
    if tool.name in EXECUTION:
        return Effect.EXECUTE
    if tool.name in COLLECT:
        return Effect.COLLECT
    if tool.name in PREVIEW or tool.action_type == "write":
        return Effect.PREVIEW
    if tool.action_type == "read":
        return Effect.READ
    return None


def read_only_turn(session):
    return (session.get("_route_meta") or {}).get("route_mode") in {"read", "context", "knowledge"} or bool(
        session.get("_read_only")
    )


def safe_for_model(tool, read_only):
    kind = effect(tool)
    return kind == Effect.READ or (not read_only and kind in (Effect.COLLECT, Effect.PREVIEW))


def allows(intent, registry, session, *, read_only=False):
    read_only = read_only or read_only_turn(session)
    kind = intent.intent_type
    if kind in (IntentType.REPLY, IntentType.CLARIFY, IntentType.UNSUPPORTED):
        return True
    if kind in (IntentType.ACTION_CONFIRM, IntentType.ACTION_CANCEL):
        choice = "confirm" if kind == IntentType.ACTION_CONFIRM else "cancel"
        target = intent.confirmation_id or intent.parameters.get("confirmation_id")
        return bool(not read_only and target and session.get("_decision") == (choice, target))
    if kind == IntentType.ACTION_STATUS:
        return True
    if kind == IntentType.DRAFT:
        return not read_only
    if kind == IntentType.TOOL_PLAN:
        return bool(intent.steps) and all(
            safe_for_model(registry.get_tool(step.tool_name), read_only) for step in intent.steps
        )
    if intent.tool_name == "business.purchase_approval_button":
        params = intent.parameters
        return bool(not read_only and session.get("_purchase_button") == (params.get("action"), params.get("token")))
    if intent.tool_name == "business.crm_button":
        params = intent.parameters
        return bool(not read_only and session.get("_crm_button") == (params.get("action"), params.get("token")))
    if intent.tool_name == "business.crm_edit":
        target = intent.parameters.get("confirmation_id")
        return bool(not read_only and target and session.get("_decision") == ("edit", target))
    if intent.tool_name == "business.crm_flow":
        return not read_only
    if intent.tool_name == "reports.cancel":
        report_id = intent.parameters.get("report_id")
        return bool(not read_only and report_id and session.get("_user_text") == f"/report cancel {report_id}")
    if kind == IntentType.PREPARE_WRITE and read_only:
        return False
    return safe_for_model(registry.get_tool(intent.tool_name), read_only)


CRM_COMMAND = {
    "crm_quote": "quote",
    "crm_rental": "rental",
    "crm_won": "won",
    "crm_lost": "lost",
}

BUTTON_COMMAND = re.compile(
    r"/(confirm|edit|cancel|(?:purchase|quote)_(?:edit|approve|grant|feedback|reject)|quote_skip|quote_zero_ok|quote_zero_retry|quote_accept_diff|quote_recheck|crm_quote|crm_rental|crm_won|crm_lost)"
    r"(?:@\w+)?(?:\s+(\S+))?", re.I
)


def bind_decision(req, context, session, button_only):
    """Mint authority only from authenticated transport, before any LLM or saved workflow."""
    import time

    text = req.text.strip()
    match = BUTTON_COMMAND.fullmatch(text)
    event = req.verified_event
    if event:
        if (event.actor_id != req.telegram_user_id or event.chat_id != req.chat_id
                or event.actor_id != event.chat_id or event.message_id <= 0
                or event.binding_id != context.telegram_binding_id
                or event.expires_at <= time.time() or req.uploaded_files):
            return False
        if event.command == "option":
            return not text.startswith("/") and text == event.target
        if not match or text != f"/{event.command} {event.target}":
            return False
    if not match:
        if not button_only and not req.uploaded_files:
            m_explicit = re.fullmatch(r"(xác nhận|đồng ý|hủy)\s+((?:c|conf)_[a-zA-Z0-9_-]+)", text, re.I)
            if m_explicit:
                verb = "cancel" if m_explicit.group(1).casefold() == "hủy" else "confirm"
                session["_decision"] = (verb, m_explicit.group(2))
                return True
        return not re.match(r"^/(?:quote|purchase)_(?:edit|approve|grant|feedback|reject|skip|zero_ok|zero_retry|accept_diff|recheck)\b|^/crm_(?:quote|rental|won|lost)\b", text, re.I)
    raw_cmd, target = match.groups()
    cmd = raw_cmd.lower()
    if cmd in ("confirm", "edit", "cancel"):
        if not target or not re.fullmatch(r"(?:c|conf)_[a-zA-Z0-9_-]+", target):
            return False
        if not event and (button_only or req.uploaded_files):
            return False
        session["_decision"] = (cmd, target)
        return True
    if not event or not re.fullmatch("[a-f0-9]{24}", target or ""):
        return False
    if cmd in PURCHASE_COMMAND:
        session["_purchase_button"] = (PURCHASE_COMMAND[cmd], target)
    if cmd in CRM_COMMAND:
        session["_crm_button"] = (CRM_COMMAND[cmd], target)
    return True


def matches_delivery(event, ledger, context, cache_scope):
    """A callback must originate from the turn that actually produced this choice."""
    from app.services.confirmation_service import ConfirmationPreview, OptionButtonsMessage
    from app.services.turn_ledger import decode_messages

    if not event or event.command not in ("confirm", "edit", "cancel", "option"):
        return True  # PDF and skip tokens are validated by their dedicated workflows.
    source = ledger.get_turn_record(event.source_request_id)
    if (not source or source["status"] != "completed" or not source.get("messages_json")
            or source["user_id"] != context.user_id or source["chat_id"] != event.chat_id
            or source["telegram_user_id"] != event.actor_id
            or source["telegram_binding_id"] != event.binding_id):
        return False
    messages = decode_messages(source["messages_json"])
    if event.command == "option":
        return source.get("cache_scope") == cache_scope and any(
            isinstance(m, OptionButtonsMessage) and event.target in m.options for m in messages
        )
    return any(isinstance(m, ConfirmationPreview) and m.confirmation_id == event.target for m in messages)
