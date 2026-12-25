"""Scope mixed conversation data to the verified identity for this async turn."""
from contextvars import ContextVar

from app.domain.gateway_context import GatewayUserContext

current_actor: ContextVar[GatewayUserContext | None] = ContextVar("current_actor", default=None)
_LOCAL = ("tasks", "odoo.", "crm", "business", "quotation", "purchase_", "stock_")


def scope(actor, local=False):
    owner = [actor.user_id, actor.telegram_user_id, actor.chat_id, actor.telegram_binding_id,
             actor.tenant, actor.database, actor.odoo_uid]
    if local:
        return ["local", *owner]
    return ["google", *owner, actor.google_account_id, actor.google_selection_version,
            sorted(p for p in actor.permissions if p.startswith(("gmail.", "calendar.", "workspace.", "knowledge.")))]


def local_draft(draft):
    return isinstance(draft, dict) and (
        bool(draft.get("business_action")) or draft.get("draft_type") == "task"
        or str(draft.get("draft_type", "")).startswith(_LOCAL)
    )


def stamp(record, local=False, actor=None):
    actor = actor or current_actor.get()
    if not actor or not isinstance(record, dict):
        return record
    return {**record, "_context_scope": scope(actor, local)}


def allowed(record, actor, local=False):
    if not isinstance(record, dict):
        return False
    owner = record.get("_owner_key") or record.get("owner_key")
    if owner and owner != actor.owner_key:
        return False
    source = record.get("_context_scope")
    if source is not None:
        return source == scope(actor, local)
    # Legacy local lists remain usable. Unattributed mixed history cannot follow a selection.
    return local or (actor.google_selection_version is None and actor.google_account_id is None
                     and not record.get("_google_account_id") and not record.get("google_account_id"))


def filter_session(session, actor):
    if not session:
        return session
    out = dict(session)
    out["history"] = [r for r in session.get("history") or [] if allowed(r, actor)]
    for key in ("last_read", "last_read_data"):
        if key not in session:
            continue
        safe = {}
        for category, data in (session[key] or {}).items():
            local = category.startswith(_LOCAL)
            if category.startswith(("knowledge.", "workspace.drive", "workspace.docs",
                                    "workspace.sheets", "workspace.slides")):
                # Documents must be retrieved again under current access rights.
                continue
            if category.startswith(("workspace.", "gmail", "calendar")) and not actor.google_account_id:
                continue
            if isinstance(data, list):
                rows = [r for r in data if allowed(r, actor, local)]
                if rows:
                    safe[category] = rows
            elif allowed(data, actor, local):
                safe[category] = data
        out[key] = safe
    for key in ("active_draft", "pending", "pending_clarification", "summary", "plan", "citations"):
        item = out.get(key)
        if item and not allowed(item, actor, key == "active_draft" and local_draft(item)):
            out[key] = None
    # Telegram's quoted body is free text. Only scoped result keys can identify a record.
    if actor.google_selection_version is not None or actor.google_account_id is not None:
        out.pop("reply_to_text", None)
    return out
