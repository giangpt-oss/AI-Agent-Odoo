from unittest.mock import AsyncMock

import pytest

from app.business.purchase_local import parse_purchase_date
from app.knowledge import drive
from app.knowledge.models import SearchResult
from app.providers.tasks.local import LocalTaskProvider
from app.services.error_handler import ErrorCode, classify_exception


@pytest.mark.parametrize("text,expected", [
    ("2026-12-18T09:00:00+07:00", "2026-12-18 02:00:00+00:00"),
    ("2026-12-18 01:30+0700", "2026-12-17 18:30:00+00:00"),
    ("2026-12-18T23:00:00-05:00", "2026-12-19 04:00:00+00:00"),
    ("2026-12-18T13:00:00+29:00", None),
])
def test_purchase_offset(text, expected):
    assert parse_purchase_date(text) == expected


@pytest.mark.asyncio
async def test_find_open_tasks_before_listing(tmp_path):
    provider = LocalTaskProvider(tmp_path / "tasks.db")
    task = await provider.create_task("Gọi An", owner_key="owner")
    await provider.create_task("Gọi An", owner_key="other")
    async def visible():
        return await provider.list_tasks({"status": "open"}, owner_key="owner")
    assert [t["id"] for t in await visible()] == [task["id"]]
    await provider.update_task(task["id"], {"status": "DONE"}, owner_key="owner")
    assert not await visible()


def test_quotation_endpoint_is_not_a_quota_error():
    assert classify_exception(Exception("Gateway HTTP 404 quotations/optional-defaults"))[0] == ErrorCode.DATA_SOURCE_ERROR
    assert classify_exception(Exception("HTTP 429 quota exceeded"))[0] == ErrorCode.RATE_LIMIT
    assert classify_exception(Exception("request 42951"))[0] != ErrorCode.RATE_LIMIT


@pytest.mark.asyncio
async def test_drive_sources_preserve_distinct_files_and_sections(monkeypatch):
    rows = [SearchResult(chunk_id=str(i), source_id=file_id, title="Kho.txt", content="stock", score=1,
                         source={"section": section, "url": f"https://drive.google.com/open?id={file_id}"})
            for i, (file_id, section) in enumerate([("one", "Hà Nội"), ("two", "HCM"), ("one", "Đà Nẵng")])]
    answer = "Số liệu [Nguồn [1]] [Nguồn [2]] [Nguồn [3]] [Nguồn [1]]."
    monkeypatch.setattr(drive.rag_service, "answer_from_evidence", AsyncMock(return_value=(answer, rows)))
    result, = await drive._answer_from_evidence("Tồn kho", rows)
    for value in ("Hà Nội", "HCM", "Đà Nẵng", "open?id=one", "open?id=two"):
        assert result.count(value) == 1
    monkeypatch.setattr(drive.rag_service, "answer_from_evidence", AsyncMock(return_value=("Có [Nguồn [1]].", rows[:1])))
    with_link, = await drive._answer_from_evidence("Gửi link nguồn", rows[:1])
    assert "https://drive.google.com/open?id=one" in with_link
    without_link, = await drive._answer_from_evidence("Không cần link", rows[:1])
    assert "https://" not in without_link


def test_invalid_ordinal_never_selects_only_remaining_row():
    from app.services.executor_handlers.prepare_write import _resolve_candidate
    match, _ = _resolve_candidate([{"id": 1, "title": "A"}], item_index=2, query="", label_keys=("title",))
    assert match is None


def test_local_purchase_time_and_preview():
    from app.business.operations import preview_text
    value = parse_purchase_date("18/12/2026 01:30", "Asia/Bangkok")
    assert value == "2026-12-17 18:30:00+00:00"
    text = preview_text({"changes": [], "lines": [{"date_planned": value}]},
                        business_action="business.purchases.create", timezone="Asia/Bangkok")
    assert "2026-12-18 01:30" in text
