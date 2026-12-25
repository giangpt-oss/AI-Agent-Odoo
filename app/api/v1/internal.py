import asyncio
import base64
import hashlib
import json
import logging
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from app.core.config import get_settings
from app.domain.gateway_context import GatewayUserContext, build_gateway_user_context
from app.providers.tasks.local import LocalTaskProvider
from app.services.confirmation_service import ConfirmationPreview, InlineButtonsMessage, OptionButtonsMessage
from app.services.conversation_history_store import conversation_history_store
from app.services.context_scope import current_actor, scope, stamp
from app.services.llm_client import last_llm_metrics
from app.services.turn_metrics import turn_metrics_store
from app.services.gateway_client import (
    GatewayContractIncompatibleError,
    GatewayServiceError,
    gateway_client,
)
from app.services.natural_pipeline import natural_pipeline
from app.services.turn_ledger import decode_messages, turn_ledger

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1", tags=["Internal Integration"])

local_task_provider = LocalTaskProvider()


class UploadedFilePayload(BaseModel):
    filename: str
    mime_type: Optional[str] = None
    content_base64: str


class VerifiedEvent(BaseModel):
    command: str
    target: str
    actor_id: int
    chat_id: int
    message_id: int
    event_id: str = Field(min_length=1)
    binding_id: str = Field(min_length=1)
    source_request_id: str = Field(min_length=1)
    expires_at: float = Field(allow_inf_nan=False)


class TelegramTurnRequest(BaseModel):
    verified_event: Optional[VerifiedEvent] = None
    reply_to_result_key: Optional[str] = None
    request_id: str
    gateway_user_id: int
    telegram_user_id: int
    chat_id: int
    text: str
    telegram_binding_id: Optional[str] = None
    received_at: Optional[str] = None
    reply_to_text: Optional[str] = None
    reply_to_message_id: Optional[int] = None
    uploaded_files: List[UploadedFilePayload] = Field(default_factory=list)


_MAX_UPLOAD_FILE_BYTES = 10 * 1024 * 1024


def _parse_uploaded_telegram_files(files: List[UploadedFilePayload]) -> list[dict[str, str]]:
    from app.services.document_parser import document_parser

    parsed_docs: list[dict[str, str]] = []
    with tempfile.TemporaryDirectory(prefix="tg_upload_") as tmp_dir:
        for idx, item in enumerate(files[:3]):
            safe_name = Path(item.filename or f"file_{idx}").name or f"file_{idx}"
            try:
                raw = base64.b64decode(item.content_base64, validate=True)
            except Exception:
                parsed_docs.append({
                    "filename": safe_name,
                    "file_type": "unknown",
                    "summary": f"Không giải mã được dữ liệu tệp {safe_name}.",
                    "text_content": "(Lỗi trích xuất: dữ liệu tệp không hợp lệ)",
                })
                continue
            if not raw or len(raw) > _MAX_UPLOAD_FILE_BYTES:
                parsed_docs.append({
                    "filename": safe_name,
                    "file_type": "unknown",
                    "summary": f"Tệp {safe_name} vượt quá 10 MB hoặc rỗng.",
                    "text_content": "(Lỗi trích xuất: kích thước tệp vượt giới hạn)",
                })
                continue
            target_path = Path(tmp_dir) / safe_name
            target_path.write_bytes(raw)
            res = document_parser.parse_file(str(target_path), safe_name)
            parsed_docs.append({
                "filename": safe_name,
                "file_type": str(res.get("file_type") or "unknown"),
                "summary": str(res.get("summary") or ""),
                "text_content": str(res.get("text_content") or "")[:12000],
            })
    return parsed_docs


class AttachmentDescriptor(BaseModel):
    artifact_id: str
    filename: str
    content_type: str


class TelegramTurnResponse(BaseModel):
    request_id: str
    messages: List[str]
    attachments: List[AttachmentDescriptor] = Field(default_factory=list)
    confirmation_buttons: dict[int, str] = Field(default_factory=dict)
    confirmation_labels: dict[int, List[str]] = Field(default_factory=dict)
    option_buttons: dict[int, List[str]] = Field(default_factory=dict)
    inline_buttons: dict[int, list[list[dict[str, str]]]] = Field(default_factory=dict)


def verify_gateway_secret(
    request: Request,
    authorization: Optional[str] = Header(None),
) -> bool:
    settings = getattr(request.app.state, "settings", None) or get_settings()
    expected = settings.GATEWAY_TO_AGENT_SECRET
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "MISCONFIGURED", "message": "GATEWAY_TO_AGENT_SECRET is not configured"},
        )

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Missing or invalid Bearer token"},
        )

    token = authorization.split("Bearer ", 1)[1].strip()
    if not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Invalid gateway secret"},
        )

    return True


def is_today_briefing_intent(text: str) -> bool:
    lower = text.strip().lower()
    if lower in ["/today", "/briefing"]:
        return True
    phrases = [
        "hôm nay tôi có gì",
        "hôm nay tôi cần làm gì",
        "hôm nay tôi nên làm gì",
        "tôi cần làm gì hôm nay",
        "tôi nên làm gì hôm nay",
        "hôm nay có gì",
        "lịch hôm nay",
        "công việc hôm nay",
        "điểm tin hôm nay",
        "điểm tin",
        "lịch trình hôm nay",
        "kế hoạch hôm nay",
        "việc cần làm hôm nay",
    ]
    return any(p in lower for p in phrases)


def is_greeting_or_help_intent(text: str) -> bool:
    lower = text.strip().lower()
    if lower in ["/help", "/start", "help", "trợ giúp", "hướng dẫn"]:
        return True
    greetings = ["xin chào", "chào bạn", "chào em", "chào bot", "chào", "hello", "hi", "hey"]
    return any(lower == g or lower.startswith(g + " ") for g in greetings)


def is_whoami_intent(text: str) -> bool:
    lower = text.strip().lower()
    phrases = [
        "tôi là ai",
        "thông tin tài khoản",
        "thông tin của tôi",
        "hồ sơ của tôi",
        "hồ sơ",
        "tài khoản của tôi",
        "who am i",
        "whoami",
        "my profile",
    ]
    return any(p in lower for p in phrases)


def is_connection_status_intent(text: str) -> bool:
    lower = text.strip().lower()
    phrases = [
        "trạng thái kết nối",
        "kiểm tra kết nối",
        "tình trạng kết nối",
        "kết nối của tôi",
        "kết nối odoo",
        "kết nối google",
        "connection status",
        "kết nối",
    ]
    return any(p in lower for p in phrases)


def is_task_list_intent(text: str) -> bool:
    lower = text.strip().lower()
    # Loại trừ các hành động cụ thể về task
    action_prefixes = [
        "/task create", "/task update", "/task done", "/task complete", "/task delete",
        "tạo công việc", "tạo việc", "thêm công việc", "thêm task", "tạo task",
        "sửa việc", "sửa task", "hoàn thành việc", "hoàn thành task", "xóa việc", "xóa task",
    ]
    if any(lower.startswith(p) for p in action_prefixes):
        return False

    if lower in ["/task", "/tasks", "task", "tasks", "/task list"]:
        return True

    phrases = [
        "danh sách công việc",
        "công việc của tôi",
        "việc của tôi",
        "xem công việc",
        "nhiệm vụ của tôi",
        "danh sách task",
        "my tasks",
    ]
    return any(p in lower for p in phrases)


def format_whoami(user_info: Any) -> str:
    if not isinstance(user_info, GatewayUserContext):
        ctx = build_gateway_user_context(user_info)
    else:
        ctx = user_info

    lines = [
        "👤 Thông tin tài khoản đã xác minh qua Gateway:",
        f"• Họ và tên: {ctx.name}",
        f"• Email / Đăng nhập: {ctx.login}",
        f"• Mã nhân viên (Odoo UID): {ctx.odoo_uid}",
        f"• Hệ thống Odoo (Tenant): {ctx.tenant}",
        f"• Cơ sở dữ liệu (Database): {ctx.database}",
        f"• Múi giờ: {ctx.timezone}",
        f"• Chức danh: {ctx.display_job_title}",
        f"• Phòng ban: {ctx.display_department}",
    ]

    if ctx.permissions:
        lines.append(f"• Quyền nghiệp vụ: {', '.join(sorted(ctx.permissions))}")
    else:
        lines.append("• Quyền nghiệp vụ: Chưa có quyền bổ sung")

    if ctx.authorization_checked_at:
        lines.append(f"• Thời điểm kiểm tra quyền: {ctx.authorization_checked_at}")

    return "\n".join(lines)


def format_greeting_help() -> str:
    return (
        "👋 Xin chào! Tôi có thể hỗ trợ bạn các công việc sau hoàn toàn bằng tiếng Việt tự nhiên:\n\n"
        "• 👤 Thông tin tài khoản: Xem hồ sơ cá nhân và tài khoản Odoo đã liên kết\n"
        "• 📆 Lịch họp & Email: Xem lịch Google Calendar, kiểm tra thư mới Gmail\n"
        "• 🏢 Dữ liệu Odoo: Tra cứu liên hệ/đối tác, danh mục sản phẩm, đơn bán/mua, phiếu kho, hóa đơn, nhân sự\n"
        "• 📋 Công việc cá nhân: Xem và quản lý các công việc cần làm\n\n"
        "💡 Bạn chỉ cần nhắn tin trò chuyện tự nhiên, tôi sẽ tự động xử lý và hỗ trợ bạn."
    )


def format_connection_status(user_info: dict[str, Any], conns: dict[str, Any]) -> str:
    is_valid_payload = isinstance(conns, dict) and conns.get("status") == "OK"

    # 1. Google Workspace
    google_conn = conns.get("google") if is_valid_payload else None
    if not is_valid_payload or not isinstance(google_conn, dict):
        google_status = "Không thể xác định trạng thái"
        google_email = "Không rõ"
        google_scopes_line = "Quyền: Không thể xác định quyền"
    else:
        g_raw_status = google_conn.get("status")
        google_email = google_conn.get("email") or "Chưa liên kết"
        scopes = google_conn.get("scopes") or []

        if g_raw_status == "OK":
            google_status = "**Đã kết nối**"
            has_cal = any(
                any(token in s for token in ["calendar.events", "calendar.readonly", "calendar"])
                for s in scopes
            )
            cal_scope = "✅ Lịch Google" if has_cal else "❌ Thiếu quyền Lịch"

            has_gmail = any(
                any(token in s for token in ["gmail.readonly", "gmail.modify", "https://mail.google.com/"])
                for s in scopes
            )
            gmail_scope = "✅ Gmail (đọc)" if has_gmail else "❌ Thiếu quyền Gmail"

            google_scopes_line = f"Quyền: {cal_scope} | {gmail_scope}"
        elif g_raw_status == "NOT_CONNECTED":
            google_status = "**Chưa kết nối**"
            google_scopes_line = "Quyền: Chưa cấp quyền (chưa liên kết)"
        elif g_raw_status == "RECONNECT_REQUIRED":
            google_status = "**Cần kết nối lại**"
            google_scopes_line = "Quyền: Cần kết nối lại tài khoản để làm mới quyền truy cập"
        else:
            google_status = "Không thể xác định trạng thái"
            google_scopes_line = "Quyền: Không thể xác định quyền"

    # 2. Hệ thống Odoo ERP
    odoo_conn = conns.get("odoo") if is_valid_payload else None
    if not is_valid_payload or not isinstance(odoo_conn, dict):
        odoo_status = "Không thể xác định trạng thái"
    else:
        odoo_raw = odoo_conn.get("status")
        if odoo_raw == "OK":
            odoo_status = "**Đã kết nối**"
        elif odoo_raw == "NOT_CONNECTED":
            odoo_status = "**Chưa kết nối**"
        else:
            odoo_status = "Không thể xác định trạng thái"

    odoo_uid = (odoo_conn.get("odoo_uid") if isinstance(odoo_conn, dict) else None) or user_info.get("odoo_uid")

    # 3. Telegram Bot
    tele_conn = conns.get("telegram") if is_valid_payload else None
    if not is_valid_payload or not isinstance(tele_conn, dict):
        tele_status = "Không thể xác định trạng thái"
    else:
        tele_raw = tele_conn.get("status")
        if tele_raw == "OK":
            tele_status = "**Đã kết nối**"
        elif tele_raw == "NOT_CONNECTED":
            tele_status = "**Chưa kết nối**"
        elif tele_raw == "BLOCKED":
            tele_status = "**Bị chặn**"
        else:
            tele_status = "Không thể xác định trạng thái"

    lines = [
        "🔗 Trạng thái kết nối dịch vụ ngoại vi:",
        "",
        "1. Google Workspace:",
        f"• Trạng thái: {google_status} ({google_email})",
        f"• {google_scopes_line}",
        "",
        "2. Hệ thống Odoo ERP:",
        f"• Trạng thái: {odoo_status} (Odoo UID: {odoo_uid})",
        f"• Tenant: {user_info.get('tenant')}",
        f"• Database: {user_info.get('database')}",
        "",
        "3. Telegram Bot:",
        f"• Người dùng: {user_info.get('name')}",
        f"• Trạng thái liên kết: {tele_status}",
    ]
    return "\n".join(lines)


TASK_STATUS_MAPPING = {
    "TODO": "📝 Chưa bắt đầu",
    "IN_PROGRESS": "🔄 Đang thực hiện",
    "WAITING": "⏳ Đang chờ",
    "DONE": "✅ Hoàn thành",
    "COMPLETED": "✅ Hoàn thành",
    "CANCELLED": "🚫 Đã hủy",
}


def format_task_list(tasks: list[dict[str, Any]]) -> str:
    if not tasks:
        return "📋 **Danh sách công việc cá nhân:**\nHiện tại bạn không có công việc nào trong danh sách."

    lines = [f"📋 **Danh sách công việc cá nhân ({len(tasks)} việc):**"]
    for i, t in enumerate(tasks, 1):
        raw_status = t.get("status")
        clean_status = str(raw_status).strip().upper() if raw_status is not None else ""
        status_display = TASK_STATUS_MAPPING.get(clean_status, "❔ Không rõ trạng thái")

        priority = str(t.get("priority") or "medium").upper()
        due = t.get("due_at") or "Không có hạn"
        lines.append(f"{i}. {status_display} - **{t.get('title')}** `[{priority}]` - Hạn: {due}")

    return "\n".join(lines)


@router.post(
    "/telegram/turn",
    response_model=TelegramTurnResponse,
    dependencies=[Depends(verify_gateway_secret)],
)
async def handle_telegram_turn(
    req: TelegramTurnRequest,
    request: Request,
):
    turn_start_time = time.time()
    cache_scope = None
    knowledge_turn = False
    quotation_turn = False
    quotation_readonly_turn = False
    turn_budget = 30.0
    turn_deadline = turn_start_time + 30.0

    async def _run_entire_turn() -> list[str]:
        nonlocal cache_scope, knowledge_turn, quotation_turn, quotation_readonly_turn
        nonlocal turn_budget, turn_deadline
        if req.uploaded_files:
            file_hashes = [
                f"{f.filename}:{hashlib.sha256(f.content_base64.encode('ascii', 'ignore')).hexdigest()}"
                for f in req.uploaded_files
            ]
            payload_hash = hashlib.sha256(
                json.dumps({"text": req.text, "files": file_hashes}, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
        else:
            payload_hash = hashlib.sha256(req.text.encode("utf-8")).hexdigest()
        if req.verified_event or req.reply_to_message_id or req.reply_to_result_key:
            payload_hash = hashlib.sha256(json.dumps([
                payload_hash, req.verified_event.model_dump() if req.verified_event else None,
                req.reply_to_message_id, req.reply_to_result_key, req.reply_to_text,
            ], sort_keys=True).encode()).hexdigest()

        # 1. Luôn xác thực danh tính từ Gateway TRƯỚC KHI đọc cache hoặc nhận claim turn (giới hạn 5s)
        try:
            user_info = await asyncio.wait_for(
                gateway_client.resolve_identity(
                    telegram_user_id=req.telegram_user_id,
                    chat_id=req.chat_id,
                ),
                timeout=15.0,
            )
        except GatewayServiceError as e:
            logger.warning("Gateway service error resolving identity for request_id=%s: %s", req.request_id, e)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "GATEWAY_SERVICE_UNAVAILABLE", "message": f"Không thể kết nối đến Gateway để xác thực danh tính: {e}"},
            )
        except GatewayContractIncompatibleError as e:
            logger.error("Gateway contract incompatible: %s", e)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "CONTRACT_INCOMPATIBLE", "message": "Gateway contract version incompatible (contract v2 required)"},
            )
        except asyncio.TimeoutError:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "IDENTITY_TIMEOUT", "message": "Quá thời gian xác thực danh tính từ Gateway (15s)."},
            )

        if not user_info:
            logger.warning(
                "Identity resolution failed for telegram_user_id=%s chat_id=%s",
                req.telegram_user_id,
                req.chat_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "NOT_CONNECTED", "message": "Tài khoản Telegram chưa được liên kết hoặc đã bị ngắt kết nối"},
            )

        if "telegram_user_id" not in user_info or not user_info.get("telegram_user_id"):
            user_info["telegram_user_id"] = req.telegram_user_id
        if "chat_id" not in user_info or not user_info.get("chat_id"):
            user_info["chat_id"] = req.chat_id
        if "telegram_binding_id" not in user_info or not user_info.get("telegram_binding_id"):
            user_info["telegram_binding_id"] = req.telegram_binding_id

        context = build_gateway_user_context(user_info)
        current_actor.set(context)
        cache_scope = json.dumps(scope(context))
        verified_binding_id = context.telegram_binding_id

        if context.user_id != req.gateway_user_id:
            logger.warning(
                "Gateway user ID mismatch: payload=%s, resolved=%s",
                req.gateway_user_id,
                context.user_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "IDENTITY_MISMATCH", "message": "User ID does not match resolved gateway identity"},
            )

        if req.telegram_binding_id and verified_binding_id and req.telegram_binding_id != verified_binding_id:
            logger.warning(
                "Telegram binding ID mismatch: payload=%s, verified=%s",
                req.telegram_binding_id,
                verified_binding_id,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={"code": "BINDING_MISMATCH", "message": "Request binding ID does not match current verified binding"},
            )

        # 2. Idempotency Check
        turn_record = turn_ledger.get_turn_record(req.request_id)
        if turn_record is not None:
            if (
                turn_record["user_id"] != context.user_id
                or turn_record["telegram_user_id"] != req.telegram_user_id
                or turn_record["chat_id"] != req.chat_id
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "IDENTITY_MISMATCH", "message": "Turn identity does not match existing turn record"},
                )

            record_binding = turn_record.get("telegram_binding_id")
            if record_binding and verified_binding_id and record_binding != verified_binding_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail={"code": "BINDING_CHANGED", "message": "Turn was recorded under a different binding ID"},
                )

            if not record_binding or not turn_record.get("payload_hash"):
                return [
                    "⚠️ Bản ghi tin nhắn trước đây thiếu thông tin xác minh binding/hash để tái hiện an toàn. "
                    "Vui lòng gửi tin nhắn mới để đảm bảo không xử lý lặp lại."
                ]

            if turn_record["payload_hash"] != payload_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "PAYLOAD_MISMATCH", "message": "Request ID already used with different payload"},
                )

            if turn_record["status"] == "in_progress":
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={"code": "TURN_IN_PROGRESS", "message": "Turn is currently being processed"},
                )

            if turn_record["status"] == "completed":
                if turn_record.get("cache_scope") != cache_scope:
                    return ["Kết quả cũ không còn xác minh được phạm vi truy cập. Vui lòng gửi yêu cầu mới."]
                cached_msgs = decode_messages(turn_record["messages_json"]) if turn_record.get("messages_json") else []
                return cached_msgs

        # Only authenticated quotation workflows receive the longer RPC budget.
        turn_settings = (
            getattr(getattr(getattr(request, "app", None), "state", None), "settings", None)
            or get_settings()
        )
        session_ctx = conversation_history_store.get_session(
            tenant=context.tenant, user_id=context.user_id, chat_id=req.chat_id,
            binding_id=context.telegram_binding_id, database=context.database)
        if turn_settings.ENABLE_BUSINESS_ACTIONS:
            from app.business.operations import PURCHASE_FLOW_ACTIONS
            from app.services.workspace_tool_plan import detect_domains
            if ((session_ctx.get('active_draft') or {}).get('business_action') in PURCHASE_FLOW_ACTIONS
                    or 'purchases' in detect_domains(req.text)):
                turn_budget = 60.0
                turn_deadline = turn_start_time + turn_budget
                turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))
        if getattr(turn_settings, 'ENABLE_QUOTATION_APPROVAL_FLOW', False) or getattr(turn_settings, 'ENABLE_QUOTATIONS', False):
            from app.business.operations import CHATTER_ACTIONS, QUOTE_FLOW_ACTIONS, interpret_quotation_flow, looks_like_quote_chatter
            active = session_ctx.get('active_draft') or {}
            if (interpret_quotation_flow(req.text) or looks_like_quote_chatter(req.text, active)
                    or (active.get('draft_type') == 'business' and active.get('business_action') in QUOTE_FLOW_ACTIONS | CHATTER_ACTIONS)):
                quotation_turn = True
                turn_budget = 60.0
                turn_deadline = turn_start_time + turn_budget
                turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))
        is_quote_interaction = (
            req.text.startswith(('/quote_edit ', '/quote_approve ', '/quote_grant ', '/quote_feedback ', '/quote_reject ', '/quote_accept_diff ', '/quote_recheck '))
            or (session_ctx.get('pending_clarification') or {}).get('kind') in
            ('saved_quote_edit', 'saved_quote_select', 'quote_role_select',
             'quote_feedback_select', 'quote_approval_feedback')
        )
        if is_quote_interaction:
            quotation_turn = True
        if (is_quote_interaction
                or (turn_settings.ENABLE_QUOTATIONS
                    and re.search(r'\b(?:chỉnh|đổi|sửa|góp ý|giảm|tăng)\b',
                                  req.text, re.I))):
            turn_budget = 110.0
            turn_deadline = turn_start_time + turn_budget
            turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))

        # 3. Claim turn lease trong SQLite để tuần tự hóa các turn cùng session
        lease_token = conversation_history_store.claim_turn_lease(
            tenant=context.tenant,
            user_id=context.user_id,
            chat_id=req.chat_id,
            binding_id=context.telegram_binding_id,
            database=context.database,
            lease_seconds=125.0 if turn_budget > 60.0 else 65.0,
        )
        if not lease_token:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "SESSION_LOCKED", "message": "Phiên hội thoại này đang xử lý một tin nhắn khác, vui lòng chờ giây lát."},
            )

        started = turn_ledger.record_turn_start(
            request_id=req.request_id,
            user_id=context.user_id,
            telegram_user_id=req.telegram_user_id,
            chat_id=req.chat_id,
            telegram_binding_id=verified_binding_id,
            payload_hash=payload_hash,
        )
        if not started:
            conversation_history_store.release_turn_lease(
                tenant=context.tenant,
                user_id=context.user_id,
                chat_id=req.chat_id,
                binding_id=context.telegram_binding_id,
                database=context.database,
            )
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"code": "TURN_IN_PROGRESS", "message": "Turn is currently being processed"},
            )

        clean_text = req.text.strip()
        session_ctx = conversation_history_store.get_session(
            tenant=context.tenant,
            user_id=context.user_id,
            chat_id=req.chat_id,
            binding_id=context.telegram_binding_id,
            database=context.database,
        )

        try:
            # 4. Phân tích ý định duy nhất (NaturalPipeline: fast-path hoặc tối đa 1 LLM call)
            if "knowledge.query" in session_ctx.get("last_read", {}):
                # Legacy answers were cached before the workspace policy was enforced.
                session_ctx["last_read"].pop("knowledge.query")
                session_ctx["history"] = []
            session_ctx['_turn_deadline'] = turn_deadline
            from app.services.action_policy import bind_decision, matches_delivery

            context.request_id = req.request_id
            context.user_text = clean_text
            if req.reply_to_message_id and req.reply_to_result_key:
                session_ctx["reply_to_result_key"] = req.reply_to_result_key
            if (not bind_decision(req, context, session_ctx, turn_settings.ENABLE_TWO_STAGE_ROUTER)
                    or not matches_delivery(req.verified_event, turn_ledger, context, cache_scope)):
                return ["Nút không còn hợp lệ. Hãy mở lại yêu cầu và bấm đúng nút trong Telegram."]
            session_ctx['_user_text'] = clean_text
            session_ctx['_request_id'] = req.request_id
            if getattr(turn_settings, 'ENABLE_REACT_LOOP', False) and turn_budget < 45.0:
                turn_budget = 45.0
                turn_deadline = turn_start_time + turn_budget
                session_ctx['_turn_deadline'] = turn_deadline
                turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))
            if req.reply_to_message_id is not None:
                session_ctx['reply_to_message_id'] = req.reply_to_message_id
            if context.google_selection_version is None and req.reply_to_text and req.reply_to_text.strip():
                session_ctx["reply_to_text"] = req.reply_to_text.strip()[:600]
            if req.uploaded_files:
                parsed_docs = await asyncio.to_thread(_parse_uploaded_telegram_files, req.uploaded_files)
                conversation_history_store.set_last_read_data(
                    context.tenant,
                    context.user_id,
                    req.chat_id,
                    context.telegram_binding_id,
                    "telegram_uploaded_file",
                    parsed_docs,
                    database=context.database,
                    google_account_id=context.google_account_id,
                    owner_key=context.owner_key,
                )
                session_ctx.setdefault("last_read", {})["telegram_uploaded_file"] = [stamp(doc) for doc in parsed_docs]
                session_ctx["_has_uploaded_files"] = True
                if turn_budget < 60.0:
                    turn_budget = 60.0
                    turn_deadline = turn_start_time + turn_budget
                    session_ctx['_turn_deadline'] = turn_deadline
                    turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))
            from app.services.request_constraints import constrained_intent
            restricted = constrained_intent(clean_text, session_ctx)
            if restricted and restricted.intent_type.value == 'read':
                session_ctx['_read_only'] = True
            if (not restricted and turn_settings.ENABLE_QUOTATIONS and not req.uploaded_files
                    and not session_ctx.get("_decision") and not session_ctx.get("_purchase_button")):
                from app.business.quote_saved_interaction import handle as handle_saved_quote
                quote_messages = await handle_saved_quote(clean_text, context, session_ctx,
                    conversation_history_store, natural_pipeline)
                if quote_messages is None:
                    from app.business.quote_optional import handle as handle_optional_quote
                    quote_messages = await handle_optional_quote(clean_text, context, session_ctx)
                if quote_messages is not None:
                    conversation_history_store.append_turn(context.tenant, context.user_id, req.chat_id,
                        context.telegram_binding_id, 'user', clean_text, database=context.database)
                    conversation_history_store.append_turn(context.tenant, context.user_id, req.chat_id,
                        context.telegram_binding_id, 'assistant', quote_messages[0], database=context.database)
                    return quote_messages
            classification_started = time.perf_counter()
            last_llm_metrics.set(None)
            if session_ctx.get("_decision"):
                from app.domain.intent_schema import IntentAnalysisResult, IntentType
                command, cid = session_ctx["_decision"]
                if command == "edit":
                    intent_res = IntentAnalysisResult(intent_type=IntentType.READ, tool_name="business.crm_edit", parameters={"confirmation_id": cid})
                else:
                    intent_res = IntentAnalysisResult(intent_type=f"action_{command}", confirmation_id=cid)
            else:
                intent_res = restricted or await natural_pipeline.analyze_input(clean_text, context, session_ctx)
            classification_ms = (time.perf_counter() - classification_started) * 1000
            route_meta = session_ctx.get("_route_meta") or {}
            llm_m = last_llm_metrics.get()
            turn_metrics_store.record(
                request_id=req.request_id,
                user_id=context.user_id,
                raw_text=clean_text,
                intent_type=intent_res.intent_type.value,
                tool_name=intent_res.tool_name,
                latency_ms=classification_ms,
                route_mode=route_meta.get("route_mode"),
                confidence=route_meta.get("confidence"),
                llm_provider=llm_m.provider if llm_m else "",
                llm_model=llm_m.model if llm_m else "",
                prompt_tokens=llm_m.prompt_tokens if llm_m else 0,
                output_tokens=llm_m.output_tokens if llm_m else 0,
                failover_used=bool(llm_m.failover_used) if llm_m else False,
                fallback_used=bool(route_meta.get("fallback_used", False)),
            )
            logger.info("request_id=%s classification_ms=%.3f tool=%s", req.request_id,
                        classification_ms,
                        intent_res.tool_name)
            knowledge_turn = (intent_res.tool_name or "").startswith("knowledge.")
            if intent_res.tool_name == "knowledge.query":
                turn_budget = 60.0
                turn_deadline = turn_start_time + turn_budget
                turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))
            elif (intent_res.tool_name or "").startswith("sales.quotation."):
                quotation_turn = True
                quotation_readonly_turn = (intent_res.tool_name == "sales.quotation.collect")
                turn_budget = 90.0
                turn_deadline = turn_start_time + turn_budget
                session_ctx['_turn_deadline'] = turn_deadline
                turn_timeout.reschedule(asyncio.get_running_loop().time() + max(0.1, turn_deadline - time.time()))

            # 5. Thực thi trực tiếp qua UnifiedExecutor (không gọi parser phụ lần hai)
            from app.services.unified_executor import unified_executor
            from app.services.turn_trace import request_id as trace_request_id
            trace_token = trace_request_id.set(req.request_id)
            try:
                messages = await unified_executor.execute(
                    intent=intent_res,
                    context=context,
                    chat_id=req.chat_id,
                    telegram_user_id=req.telegram_user_id,
                    session_context=session_ctx,
                    deadline=turn_deadline,
                    user_info=user_info,
                )
            finally:
                trace_request_id.reset(trace_token)

            # Xóa pending_clarification cũ sau khi người dùng đã giải quyết xong (không còn ở trạng thái CLARIFY)
            from app.domain.intent_schema import IntentType as _IntentType
            if session_ctx.get("pending_clarification") and intent_res.intent_type != _IntentType.CLARIFY:
                conversation_history_store.clear_pending_clarification(
                    tenant=context.tenant,
                    user_id=context.user_id,
                    chat_id=req.chat_id,
                    binding_id=context.telegram_binding_id,
                    database=context.database,
                )

            # Lưu lịch sử phiên hội thoại
            conversation_history_store.append_turn(
                context.tenant,
                context.user_id,
                req.chat_id,
                context.telegram_binding_id,
                "user",
                clean_text,
                database=context.database,
            )
            if messages and not intent_res.steps and not (intent_res.tool_name or "").startswith("knowledge."):
                conversation_history_store.append_turn(
                    context.tenant,
                    context.user_id,
                    req.chat_id,
                    context.telegram_binding_id,
                    "assistant",
                    messages[0],
                    database=context.database,
                )

            return messages

        finally:
            if lease_token:
                conversation_history_store.release_turn_lease(
                    tenant=context.tenant,
                    user_id=context.user_id,
                    chat_id=req.chat_id,
                    binding_id=context.telegram_binding_id,
                    database=context.database,
                    lease_token=lease_token,
                )

    try:
        async with asyncio.timeout(30.0) as turn_timeout:
            token = current_actor.set(None)
            try:
                messages = await _run_entire_turn()
            finally:
                current_actor.reset(token)
    except HTTPException:
        raise
    except (asyncio.TimeoutError, asyncio.CancelledError):
        logger.warning("Turn processing timed out after %ss for request_id: %s", turn_budget, req.request_id)
        from app.services.error_handler import ErrorCode, format_error_message
        messages = [format_error_message(ErrorCode.TURN_TIMEOUT)]
        if knowledge_turn:
            messages = ["Tra cứu Google Drive chưa hoàn tất trong thời gian cho phép. Hãy thử hỏi cụ thể hơn hoặc gửi link tệp."]
        elif quotation_readonly_turn:
            messages = ["Tra cứu dữ liệu báo giá từ Odoo bị quá thời gian phản hồi. Chưa có báo giá nào được tạo trên Odoo; thông tin đã nhập vẫn được giữ trong nháp. Bạn vui lòng nhắn “xem trước” hoặc “tiếp tục” để thử lại."]
        elif quotation_turn:
            messages = ['Chưa nhận được kết quả đầy đủ của bước xử lý báo giá. Hãy hỏi trạng thái theo số báo giá; không gửi lại thao tác để tránh thực hiện trùng.']
    except Exception as e:
        logger.error("Error in turn execution: %s", e, exc_info=True)
        from app.services.error_handler import classify_exception
        _, err_msg = classify_exception(e)
        if req.request_id:
            err_msg = f"{err_msg}\n(Mã yêu cầu: {req.request_id})"
        messages = [err_msg]

    cached_messages = ["Yêu cầu kho tri thức đã được xử lý. Hãy gửi câu hỏi mới để tra cứu theo quyền hiện tại."] if knowledge_turn else messages
    turn_ledger.record_turn_completed(req.request_id, cached_messages, cache_scope)
    return TelegramTurnResponse(
        request_id=req.request_id,
        messages=messages,
        confirmation_buttons={index: message.confirmation_id for index, message in enumerate(messages)
                              if isinstance(message, ConfirmationPreview)},
        confirmation_labels={index: list(message.button_labels) for index, message in enumerate(messages)
                             if isinstance(message, ConfirmationPreview) and message.button_labels},
        option_buttons={index: message.options for index, message in enumerate(messages)
                        if isinstance(message, OptionButtonsMessage) and message.options},
        inline_buttons={index: message.inline_keyboard for index, message in enumerate(messages)
                        if isinstance(message, InlineButtonsMessage)},
    )


class WorkspaceReadPlanPayload(BaseModel):
    user_id: int
    telegram_user_id: int
    chat_id: int
    binding_id: str = Field(min_length=1)
    link: dict[str, Any]
    remaining_seconds: float = Field(gt=0, le=300)
    steps: list[dict[str, Any]] = Field(min_length=1, max_length=8)


@router.post("/workspace/read-plan", dependencies=[Depends(verify_gateway_secret)])
async def run_workspace_read_plan(payload: WorkspaceReadPlanPayload):
    from pydantic import ValidationError

    from app.domain.intent_schema import IntentAnalysisResult
    from app.services.unified_executor import unified_executor
    from app.workspace.catalog import SERVICES

    deadline = time.time() + payload.remaining_seconds
    try:
        intent = IntentAnalysisResult(intent_type="tool_plan", steps=payload.steps)
    except ValidationError as exc:
        raise HTTPException(422, "Kế hoạch đọc không hợp lệ.") from exc
    reads = {f"workspace.{service}.read" for service in SERVICES}
    if any(step.tool_name not in reads for step in intent.steps):
        raise HTTPException(422, "Kế hoạch nền chỉ hỗ trợ đọc Google Workspace.")
    identity = await gateway_client.resolve_identity(payload.telegram_user_id, payload.chat_id)
    if (not identity or identity.get("user_id") != payload.user_id
            or identity.get("telegram_binding_id") != payload.binding_id):
        raise HTTPException(403, "Liên kết Telegram đã thay đổi.")
    google_sub = payload.link.get("google_sub")
    version = payload.link.get("link_version")
    if not isinstance(google_sub, str) or not google_sub or type(version) is not int:
        raise HTTPException(422, "Liên kết Google không hợp lệ.")
    if not await gateway_client.drive_link_is_current(payload.user_id, google_sub, version, []):
        raise HTTPException(403, "Liên kết Google đã thay đổi.")
    try:
        return await unified_executor._execute_workspace_plan(
            intent, build_gateway_user_context(identity), payload.chat_id, deadline, background=True,
        )
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc


class WorkspaceJobCompletedPayload(BaseModel):
    google_account_id: Optional[int] = None
    google_selection_version: Optional[int] = None
    job_id: str
    user_id: int
    request_id: str
    status: str
    service: str
    operation: str
    result: Optional[Any] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    telegram_chat_id: Optional[int] = None
    telegram_user_id: Optional[int] = None
    telegram_binding_id: Optional[str] = None


@router.post("/workspace/job-completed", dependencies=[Depends(verify_gateway_secret)])
async def workspace_job_completed_webhook(payload: WorkspaceJobCompletedPayload):
    logger.info("Received workspace job completed callback for job_id=%s, status=%s", payload.job_id, payload.status)
    messages = []
    if payload.telegram_chat_id and payload.telegram_user_id and payload.telegram_binding_id:
        try:
            identity = await gateway_client.resolve_identity(payload.telegram_user_id, payload.telegram_chat_id)
        except GatewayServiceError as exc:
            raise HTTPException(503, "Chưa xác minh được liên kết Telegram") from exc
        if (not identity or identity.get("user_id") != payload.user_id
                or identity.get("telegram_binding_id") != payload.telegram_binding_id):
            return {"status": "withheld", "job_id": payload.job_id, "messages": []}
        if (not payload.google_account_id or not payload.google_selection_version
                or payload.google_account_id != identity.get("google_account_id")
                or payload.google_selection_version != identity.get("google_selection_version")):
            # The originating job and its status remain in Gateway's scoped job ledger.
            return {"status": "withheld", "job_id": payload.job_id, "messages": []}
        drive_search = payload.service == "drive" and payload.operation == "knowledge.search"
        result = payload.result if isinstance(payload.result, dict) else {}
        if (payload.service, payload.operation) == ("workspace", "plan.read") and payload.status == "completed":
            if result.get("format") != "workspace_plan_v1" or result.get("status") == "link_changed":
                return {"status": "withheld", "job_id": payload.job_id, "messages": []}
            for position, step in enumerate(result.get("steps", []), 1):
                messages.append(f"Bước {position} · {step['tool']}\n" + "\n".join(step["messages"]))
            return {"status": "accepted", "job_id": payload.job_id, "messages": messages}
        if payload.status == "completed" and drive_search:
            from app.knowledge.drive import INDEXED_DRIVE_FORMAT, DriveLinkChanged, answer_from_indexed_drive

            if result.get("format") == INDEXED_DRIVE_FORMAT:
                question = result.get("question")
                try:
                    indexed_messages = await answer_from_indexed_drive(
                        question if isinstance(question, str) else "", payload.user_id, result,
                    )
                except DriveLinkChanged:
                    return {"status": "withheld", "job_id": payload.job_id, "messages": []}
                except GatewayServiceError as exc:
                    raise HTTPException(503, "Chưa xác minh được liên kết Google Drive") from exc
                # The reply contains evidence tied to this Google link and must expire with it.
                return {"status": "accepted", "job_id": payload.job_id, "messages": indexed_messages}
        msg_text = ""
        if payload.status == "completed":
            if drive_search and isinstance(result.get("question"), str):
                from app.knowledge.drive import answer_from_drive
                msg_text = "\n\n".join(await answer_from_drive(result["question"], None, documents=result))
            elif (isinstance(payload.result, dict) and payload.result.get("status") == "OK"
                    and payload.service in {"drive", "docs", "sheets", "slides", "calendar", "gmail"}):
                from app.workspace.agent import format_result

                msg_text = "\n\n".join(format_result(payload.service, payload.result))
            elif payload.service == "drive":
                msg_text = f"✅ Tác vụ đọc tài liệu Google Drive (#{payload.job_id}) đã hoàn tất."
            elif payload.service == "calendar":
                msg_text = f"✅ Thao tác Lịch Google (#{payload.job_id}) đã xử lý xong."
            elif payload.service == "gmail":
                msg_text = f"✅ Thao tác Gmail (#{payload.job_id}) đã xử lý xong."
            else:
                msg_text = f"✅ Tác vụ Workspace (#{payload.job_id}) đã hoàn tất."
        elif payload.status == "waiting_confirmation":
            msg_text = f"Tác vụ Workspace (#{payload.job_id}) đang chờ xác nhận."
        else:
            err = payload.error_message or payload.error_code or "Lỗi không xác định"
            msg_text = f"⚠️ Tác vụ Workspace (#{payload.job_id}) không thể hoàn tất: {err}"

        token = current_actor.set(build_gateway_user_context({
            **identity, "chat_id": payload.telegram_chat_id, "telegram_user_id": payload.telegram_user_id,
        }))
        try:
            conversation_history_store.append_turn(
                tenant=identity.get("tenant"),
                user_id=payload.user_id,
                chat_id=payload.telegram_chat_id,
                binding_id=payload.telegram_binding_id,
                database=identity.get("database"),
                role="assistant",
                content=msg_text,
                event_id=f"workspace:{payload.job_id}" + (":unknown_result" if payload.status == "unknown_result" else ""),
            )
        except Exception as exc:
            logger.warning("Could not append callback turn to history: %s", exc)
            raise HTTPException(503, "Chưa lưu được kết quả Workspace") from exc
        finally:
            current_actor.reset(token)
        messages.append(msg_text)

    return {"status": "accepted", "job_id": payload.job_id, "messages": messages}
