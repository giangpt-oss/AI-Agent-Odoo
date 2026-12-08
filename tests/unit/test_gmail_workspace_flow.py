"""Unit tests for complete Gmail workspace agent validation, previews, and formatting."""
from app.workspace.agent import format_result, preview_text, prompt_hints, validate_tool


def test_validate_tool_autofills_gmail_user_id_and_draft_send_body():
    args = {"method": "users.messages.list", "parameters": {"q": "is:unread"}}
    service, kind = validate_tool("workspace.gmail.read", args)
    assert (service, kind) == ("gmail", "read")
    assert args["parameters"]["userId"] == "me"

    send_draft_args = {"method": "users.drafts.send", "parameters": {"id": "r-999"}}
    service, kind = validate_tool("workspace.gmail.write", send_draft_args)
    assert (service, kind) == ("gmail", "write")
    assert send_draft_args["body"]["id"] == "r-999"
    assert send_draft_args["parameters"] == {"userId": "me"}


def test_gmail_previews_cover_all_write_operations():
    p_send = preview_text("gmail", {
        "method": "users.messages.send",
        "mail": {"to": "a@b.com", "subject": "Chào", "text": "Nội dung"},
    })
    assert "Xem trước gửi thư Gmail" in p_send and "a@b.com" in p_send

    p_draft_upd = preview_text("gmail", {
        "method": "users.drafts.update",
        "parameters": {"userId": "me", "id": "d1"},
        "mail": {"to": "a@b.com", "subject": "Sửa", "text": "Mới"},
    })
    assert "cập nhật bản nháp" in p_draft_upd

    p_trash = preview_text("gmail", {"method": "users.messages.trash", "parameters": {"userId": "me", "id": "m1"}})
    assert "Thùng rác" in p_trash and "Mã thư" not in p_trash

    p_del = preview_text("gmail", {"method": "users.messages.delete", "parameters": {"userId": "me", "id": "m2"}})
    assert "XÓA VĨNH VIỄN" in p_del and "Mã thư" not in p_del

    p_mod = preview_text("gmail", {
        "method": "users.messages.modify",
        "parameters": {"userId": "me", "id": "m3"},
        "body": {"removeLabelIds": ["UNREAD", "INBOX"], "addLabelIds": ["STARRED"]},
    })
    assert "Đánh dấu đã đọc" in p_mod and "Lưu trữ" in p_mod and "Gắn sao" in p_mod


def test_gmail_format_result_reads_and_writes():
    list_out = format_result("gmail", {
        "status": "OK",
        "data": {"messages": [{"id": "m1", "subject": "Họp tuần", "from": "a@b.com", "snippet": "9h sáng", "is_unread": True}]},
    }, method="users.messages.list")
    assert "Họp tuần" in list_out[0] and "a@b.com" in list_out[0] and "🔵" in list_out[0]

    detail_out = format_result("gmail", {
        "status": "OK",
        "data": {"id": "m1", "threadId": "t1", "subject": "Họp tuần", "from": "a@b.com", "body_text": "Chi tiết cuộc họp"},
    }, method="users.messages.get")
    assert "Chi tiết cuộc họp" in detail_out[0] and "Họp tuần" in detail_out[0]

    drafts_out = format_result("gmail", {
        "status": "OK",
        "data": {"drafts": [{"id": "d1", "subject": "Nháp 1", "to": "c@d.com", "snippet": "Xin chào"}]},
    }, method="users.drafts.list")
    assert "Nháp 1" in drafts_out[0] and "Mã nháp" not in drafts_out[0]

    write_out = format_result("gmail", {"status": "OK", "data": {"id": "m9"}}, method="users.messages.trash")
    assert "Thùng rác" in write_out[0] and "m9" not in write_out[0]


def test_prompt_hints_triggers_on_vietnamese_email_keywords():
    hints = prompt_hints("Xóa thư rác và đánh dấu đã đọc email hôm nay")
    assert "users.messages.trash" in hints
    assert "users.messages.modify" in hints
    assert "users.drafts.update" in hints
