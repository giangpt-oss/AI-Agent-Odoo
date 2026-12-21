import base64
from unittest.mock import AsyncMock
from time import perf_counter

import pytest

from app.domain.gateway_context import GatewayUserContext
from app.services.natural_pipeline import NaturalPipeline
from app.services.unified_executor import UnifiedExecutor


@pytest.mark.asyncio
async def test_normal_questions_use_drive_evidence_and_greetings_do_not(monkeypatch, caplog):
    from app.core.config import get_settings
    from app.knowledge import drive, rag
    from app.services.turn_trace import request_id

    monkeypatch.setattr(get_settings(), "DRIVE_INDEX_ENABLED", False)

    context = GatewayUserContext(user_id=1, tenant="example", database="test", odoo_uid=1,
        telegram_user_id=7, chat_id=7, telegram_binding_id="binding", permissions={"workspace.drive.read"})
    local_search = AsyncMock(side_effect=AssertionError("Local RAG was queried"))
    monkeypatch.setattr(rag.search_service, "search", local_search)
    download = AsyncMock(return_value={"status": "OK", "files": [{"id": "drive-file", "name": "Kho.txt",
        "suffix": ".txt", "content_base64": base64.b64encode("Tồn kho PN22 là 15 bộ.".encode()).decode()}]})
    monkeypatch.setattr(drive.gateway_client, "drive_knowledge", download)

    async def generate(question, evidence):
        assert [row.content for row in evidence] == ["Tồn kho PN22 là 15 bộ."]
        return "PN22 còn 15 bộ [Nguồn [1]: Kho.txt].", evidence

    monkeypatch.setattr(drive.rag_service, "answer_from_evidence", generate)
    pipeline = NaturalPipeline()
    executor = UnifiedExecutor()
    greeting = await pipeline.analyze_input("Hello!", context, {})
    assert "Xin chào" in (await executor.execute(greeting, context, 7, 7, {}, 9999999999, {}))[0]
    download.assert_not_awaited()

    started = perf_counter()
    intent = await pipeline.analyze_input("PN22 còn bao nhiêu bộ?", context, {})
    print(f"baseline-drive-evidence classification_ms={(perf_counter() - started) * 1000:.3f}")
    assert intent.tool_name == "knowledge.query"
    token = request_id.set("baseline-drive-evidence")
    try:
        with caplog.at_level("INFO", logger="app.services.turn_trace"):
            result = await executor.execute(intent, context, 7, 7, {}, 9999999999, {})
    finally:
        request_id.reset(token)
    assert "request_id=baseline-drive-evidence stage=internal_retrieval_ms" in caplog.text
    assert "request_id=baseline-drive-evidence stage=llm_synthesis_ms" in caplog.text
    for entry in caplog.records:
        if entry.name == "app.services.turn_trace":
            print(entry.getMessage())
    assert "Nguồn: Kho.txt" in result[0]
    assert "https://" not in result[0]
    assert "pn22" in download.await_args.args[1]

    download.return_value = {"status": "OK", "files": []}
    result = await executor.execute(intent, context, 7, 7, {}, 9999999999, {})
    assert "Chưa tìm được tài liệu Drive" in result[0]
    local_search.assert_not_awaited()


@pytest.mark.asyncio
async def test_model_direct_answer_is_routed_to_drive(monkeypatch):
    pipeline = NaturalPipeline()
    monkeypatch.setattr(pipeline, "_call_gemini_raw", AsyncMock(return_value=(
        '{"intent_type":"reply","reply_text":"Một câu trả lời chưa có nguồn."}'
    )))
    context = GatewayUserContext(user_id=1, tenant="example", database="test", odoo_uid=1,
        telegram_user_id=7, chat_id=7, telegram_binding_id="binding", permissions={"workspace.drive.read"})
    question = "Sản phẩm PN22 có xuất xứ ở đâu"
    intent = await pipeline.analyze_input(question, context, {})

    assert intent.tool_name == "knowledge.query"
    assert intent.parameters == {"query": question}
    assert intent.reply_text is None


def test_only_google_file_urls_supply_ids():
    from app.knowledge.drive import drive_reference

    assert drive_reference("https://docs.google.com/spreadsheets/d/file_123/edit") == ("file_123", True)
    assert drive_reference("https://drive.google.com/drive/folders/folder123") == (None, True)
    assert drive_reference("https://drive.google.com.invalid/file/d/file123") == (None, False)


@pytest.mark.asyncio
async def test_information_question_queues_drive_with_original_question(monkeypatch):
    from app.core.config import get_settings
    from app.knowledge import drive
    from app.services.turn_trace import request_id

    context = GatewayUserContext(user_id=1, tenant="example", database="test", odoo_uid=1,
        telegram_user_id=7, chat_id=7, telegram_binding_id="binding", permissions={"workspace.drive.read"})
    monkeypatch.setattr(get_settings(), "WORKSPACE_BACKGROUND_READS", True)
    queue = AsyncMock(return_value={"status": "queued", "job_id": "drive-job-test"})
    monkeypatch.setattr(drive.gateway_client, "create_workspace_job", queue)
    monkeypatch.setattr(drive.gateway_client, "drive_knowledge", AsyncMock(side_effect=AssertionError("Synchronous Drive call")))
    question = "PN22 còn bao nhiêu bộ?"
    intent = await NaturalPipeline().analyze_input(question, context, {})
    token = request_id.set("drive-turn-test")
    try:
        messages = await UnifiedExecutor().execute(intent, context, 7, 7, {}, 9999999999, {})
    finally:
        request_id.reset(token)
    assert "drive-job-test" in messages[0]
    assert queue.await_args.args == (1, "drive-turn-test", "drive", "knowledge.search")
    assert queue.await_args.kwargs["body"] == {"question": question}
    assert queue.await_args.kwargs["deadline_seconds"] == 300
    assert queue.await_args.kwargs["wait_seconds"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("status, expected_text", [
    ("no_evidence", "Chưa đủ bằng chứng"),
    ("not_indexed", "Chưa có chỉ mục"),
    ("connection_error", "lỗi kết nối hoặc quyền truy cập"),
])
async def test_indexed_drive_reports_search_states_without_reading_raw_files(monkeypatch, status, expected_text):
    from app.core.config import get_settings
    from app.knowledge import drive

    context = GatewayUserContext(
        user_id=1, tenant="example", database="test", odoo_uid=1, telegram_user_id=7,
        chat_id=7, telegram_binding_id="binding", permissions={"workspace.drive.read"},
    )
    monkeypatch.setattr(get_settings(), "DRIVE_INDEX_ENABLED", True)
    monkeypatch.setattr(get_settings(), "WORKSPACE_BACKGROUND_READS", False)
    search = AsyncMock(return_value={"format": drive.INDEXED_DRIVE_FORMAT, "status": status, "partial": True})
    legacy_read = AsyncMock()
    synthesis = AsyncMock()
    monkeypatch.setattr(drive.gateway_client, "drive_search", search)
    monkeypatch.setattr(drive.gateway_client, "drive_knowledge", legacy_read)
    monkeypatch.setattr(drive.rag_service, "answer_from_evidence", synthesis)

    question = "PN22 còn bao nhiêu bộ?"
    intent = await NaturalPipeline().analyze_input(question, context, {})
    reply = await UnifiedExecutor().execute(intent, context, 7, 7, {}, 9999999999, {})
    assert expected_text in reply[0]
    if status == "no_evidence":
        assert drive.PARTIAL_COVERAGE_MESSAGE in reply[0]
    assert search.await_args.args[:3] == (context, question, None)
    assert "pn22" in search.await_args.args[3]
    legacy_read.assert_not_awaited()
    synthesis.assert_not_awaited()


@pytest.mark.asyncio
async def test_p13_drive_duplicate_titles_no_link_page_section_and_revoked_cache_isolation(monkeypatch):
    """P1.3: duplicate-title files with distinct IDs, 'không gửi link', page/section citations, and revoked file never served from cache."""
    from app.core.config import get_settings
    from app.knowledge import drive
    from app.knowledge.models import SearchResult

    context = GatewayUserContext(
        user_id=1, tenant="example", database="test", odoo_uid=1,
        telegram_user_id=7, chat_id=7, telegram_binding_id="binding",
        permissions={"workspace.drive.read"},
    )

    # 1. Two files with identical title "Hợp đồng.pdf" and different IDs + page/section citations
    dup_rows = [
        SearchResult(
            chunk_id="c1", source_id="file_dup_1", title="Hợp đồng.pdf",
            content="Điều khoản bảo hành 12 tháng.", score=1.0,
            source={"page": 3, "section": "Điều 5", "url": "https://drive.google.com/open?id=file_dup_1"},
        ),
        SearchResult(
            chunk_id="c2", source_id="file_dup_2", title="Hợp đồng.pdf",
            content="Điều khoản bảo hành 24 tháng.", score=0.9,
            source={"page": 7, "section": "Điều 8", "url": "https://drive.google.com/open?id=file_dup_2"},
        ),
    ]
    monkeypatch.setattr(
        drive.rag_service,
        "answer_from_evidence",
        AsyncMock(return_value=("Bản 1 bảo hành 12 tháng [Nguồn [1]], bản 2 bảo hành 24 tháng [Nguồn [2]].", dup_rows)),
    )

    # Default question: disambiguates duplicate titles with both distinct IDs/links and preserves page & section
    with_dup_links, = await drive._answer_from_evidence("Điều khoản bảo hành trong Hợp đồng", dup_rows)
    assert "trang 3" in with_dup_links and "Điều 5" in with_dup_links
    assert "trang 7" in with_dup_links and "Điều 8" in with_dup_links
    assert "open?id=file_dup_1" in with_dup_links
    assert "open?id=file_dup_2" in with_dup_links

    # Explicit "không gửi link" + natural Vietnamese negations (accented & accentless):
    # MUST suppress ALL URLs in BOTH body and source list while preserving page/section & duplicate IDs!
    monkeypatch.setattr(
        drive.rag_service,
        "answer_from_evidence",
        AsyncMock(return_value=(
            "Bản 1 bảo hành 12 tháng (https://drive.google.com/open?id=file_dup_1) [Nguồn [1]], "
            "bản 2 bảo hành 24 tháng [Nguồn [2]].",
            dup_rows,
        )),
    )
    for neg_question in (
        "Điều khoản bảo hành trong Hợp đồng, không gửi link",
        "Điều khoản bảo hành trong Hợp đồng. Không cần gửi link",
        "Tóm tắt bảo hành trong Hợp đồng, đừng đưa đường dẫn",
        "Dieu khoan bao hanh trong Hop dong, khong can gui link",
        "Tom tat bao hanh trong Hop dong, dung dua duong dan",
        "Xem bảo hành trong Hợp đồng nhưng bỏ đường dẫn nhé",
    ):
        no_link, = await drive._answer_from_evidence(neg_question, dup_rows)
        assert "http://" not in no_link and "https://" not in no_link, f"URL leaked for {neg_question!r}: {no_link}"
        assert "trang 3" in no_link and "Điều 5" in no_link
        assert "trang 7" in no_link and "Điều 8" in no_link
        assert "file_dup_1" in no_link and "file_dup_2" in no_link

    # Explicit request to include links (even when an earlier clause has a negation) still includes URLs
    explicit_link, = await drive._answer_from_evidence(
        "Điều khoản không có phạt phải không, gửi kèm link giúp tôi", dup_rows,
    )
    assert "https://drive.google.com/open?id=file_dup_1" in explicit_link
    assert "https://drive.google.com/open?id=file_dup_2" in explicit_link

    # 2. Revoked file must NEVER be served from chunk cache (both on-demand and indexed paths)
    monkeypatch.setattr(get_settings(), "DRIVE_INDEX_ENABLED", False)
    secret_payload = "MẬT: Doanh thu nội bộ REVOKED_SECRET_99."
    download = AsyncMock(return_value={
        "status": "OK",
        "files": [{
            "id": "revoked_file_id",
            "name": "NoiBo.txt",
            "suffix": ".txt",
            "content_base64": base64.b64encode(secret_payload.encode()).decode(),
        }],
    })
    monkeypatch.setattr(drive.gateway_client, "drive_knowledge", download)
    monkeypatch.setattr(
        drive.rag_service,
        "answer_from_evidence",
        AsyncMock(side_effect=lambda q, ev: (f"Nội dung: {ev[0].content} [Nguồn [1]]", ev)),
    )
    first_reply = await drive.answer_from_drive("Xem doanh thu nội bộ", context)
    assert "REVOKED_SECRET_99" in first_reply[0]

    # Permission revoked: Gateway now returns PERMISSION_DENIED (or empty files) -> cached chunks NEVER leaked!
    download.return_value = {"status": "PERMISSION_DENIED", "files": []}
    revoked_reply = await drive.answer_from_drive("Xem doanh thu nội bộ", context)
    assert "REVOKED_SECRET_99" not in revoked_reply[0]
    assert "quyền" in revoked_reply[0].lower()

    download.return_value = {"status": "OK", "files": []}
    empty_reply = await drive.answer_from_drive("Xem doanh thu nội bộ", context)
    assert "REVOKED_SECRET_99" not in empty_reply[0]

    # Indexed Drive path: drive_link_is_current returns False after permission revoked -> NEVER leaks content!
    monkeypatch.setattr(get_settings(), "DRIVE_INDEX_ENABLED", True)
    indexed_doc = {
        "format": drive.INDEXED_DRIVE_FORMAT,
        "status": "ok",
        "link": {"google_sub": "sub_1", "link_version": 1},
        "verification": [{"file_id": "revoked_file_id", "version": "1", "drive_id": None}],
        "chunks": [{"file_id": "revoked_file_id", "name": "NoiBo.txt", "page_or_section": "Trang 2",
                    "content": secret_payload, "score": 0.9}],
        "sources": [{"file_id": "revoked_file_id", "name": "NoiBo.txt"}],
    }
    monkeypatch.setattr(drive.gateway_client, "drive_search", AsyncMock(return_value=indexed_doc))
    monkeypatch.setattr(drive.gateway_client, "drive_link_is_current", AsyncMock(return_value=False), raising=False)
    indexed_revoked = await drive.answer_from_drive("Xem doanh thu nội bộ", context)
    assert "REVOKED_SECRET_99" not in indexed_revoked[0]
    assert indexed_revoked == [drive.LINK_CHANGED_MESSAGE]
