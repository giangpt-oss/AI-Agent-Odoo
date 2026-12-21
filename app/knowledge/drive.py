"""On-demand retrieval from Drive with content-hashed chunk caching and IDF ranking."""
import asyncio
import base64
from collections import OrderedDict
import hashlib
import io
import math
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import BadZipFile, ZipFile

from docx.opc.exceptions import PackageNotFoundError
from lxml.etree import XMLSyntaxError
from openpyxl.utils.exceptions import InvalidFileException
from pypdf.errors import PyPdfError

from app.core.config import get_settings
from app.knowledge.indexing import indexing_service
from app.knowledge.models import SearchResult, SourceType
from app.knowledge.rag import rag_service
from app.knowledge.store import sparse_terms
from app.providers.gemini_retry import GeminiRequestError
from app.services.gateway_client import GatewayServiceError, gateway_client
from app.services.turn_trace import measure_stage

FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}\Z")
KINDS = {".pdf": SourceType.PDF, ".docx": SourceType.DOCX, ".xlsx": SourceType.SPREADSHEET,
         ".csv": SourceType.SPREADSHEET, ".txt": SourceType.DOCUMENT, ".md": SourceType.DOCUMENT}
STOPWORDS = set(
    "cho tôi hỏi vui lòng hãy giúp mình biết là gì như thế nào về của trong có được không và theo từ ra ở các một những để với này đó tôi muốn đọc tệp tài liệu file drive google "
    "bao nhiêu đến thì gồm nào cần phải nên sẽ đang đã khoảng xem nhé nha ạ hay hoặc vì tại sao khi mà nhưng vẫn còn "
    "the a an what is how to of in for".split()
)
INDEXED_DRIVE_FORMAT = "indexed_drive_v1"
LINK_CHANGED_MESSAGE = "Liên kết Google Drive đã thay đổi. Hãy gửi lại câu hỏi để tra cứu trên tài khoản hiện tại."
INDEXED_STATUS_MESSAGES = {
    "no_evidence": "Chưa đủ bằng chứng để trả lời trong phạm vi tài liệu Google Drive đã tra cứu.",
    "not_indexed": "Chưa có chỉ mục Google Drive khả dụng cho tài khoản hiện tại.",
    "connection_error": "Không thể hoàn tất tra cứu Google Drive vì lỗi kết nối hoặc quyền truy cập.",
}
PARTIAL_COVERAGE_MESSAGE = "Lượt tra cứu mới bao phủ một phần tài liệu Google Drive có thể truy cập."


class DriveLinkChanged(Exception):
    """Indexed content no longer belongs to the current Drive connection."""


def drive_reference(question):
    for link in re.findall(r"https?://[^\s<>]+", question):
        try:
            parsed = urlsplit(link.rstrip(").,;]"))
        except ValueError:
            continue
        if parsed.hostname not in {"drive.google.com", "docs.google.com"}:
            continue
        parts = parsed.path.split("/")
        if "folders" in parts:
            return None, True
        candidates = parse_qs(parsed.query).get("id", [])
        if "d" in parts and parts.index("d") + 1 < len(parts):
            candidates.insert(0, parts[parts.index("d") + 1])
        return next((value for value in candidates if FILE_ID.fullmatch(value)), None), True
    return None, False


def drive_query_terms(question: str) -> tuple[str, list[str]]:
    clean = re.sub(r"https?://[^\s<>]+", "", question).strip()
    words = re.findall(r"[A-Za-z][+-]|[^\W_]+(?:[-./_][^\W_]+)*", clean.casefold())
    terms = list(dict.fromkeys(word for word in words if len(word) >= 2 and word not in STOPWORDS))[:8]
    return clean, terms


def resolve_drive_follow_up(question: str, history: list[dict]) -> str:
    """Carry a business reference explicitly supplied in a recent user turn."""
    if drive_reference(question)[1]:
        return question
    reference = re.compile(r"(?<![\w-])[A-Za-z]{2,12}[-_.]?\d{2,}[A-Za-z0-9-]*(?![\w-])")
    cues = {"mã đó", "mã này", "mục đó", "ma do", "ma nay", "muc do"}
    if reference.search(question) or not any(cue in question.casefold() for cue in cues):
        return question
    for turn in reversed(history[-6:]):
        if turn.get("role") != "user" or not isinstance(turn.get("content"), str):
            continue
        clean, _ = drive_query_terms(turn["content"])
        codes = {match.upper() for match in reference.findall(clean)}
        if len(codes) == 1:
            return f"{next(iter(codes))} — {question}"
        if codes:
            break
    return question


_CHUNK_CACHE_MAX_FILES = 32
_CHUNK_CACHE_LOCK = threading.Lock()
_CHUNK_CACHE: OrderedDict[tuple[str, str], list[tuple[object, frozenset[str], str]]] = OrderedDict()


def _get_or_parse_chunks(key: str, suffix: str, raw: bytes, directory: str) -> list[tuple[object, frozenset[str], str]]:
    digest = hashlib.sha256(raw).hexdigest()
    cache_key = (key, digest)
    with _CHUNK_CACHE_LOCK:
        cached = _CHUNK_CACHE.get(cache_key)
        if cached is not None:
            _CHUNK_CACHE.move_to_end(cache_key)
            return cached

    path = Path(directory) / (key + suffix)
    path.write_bytes(raw)
    chunks = indexing_service._sync_parse_and_chunk(str(path), KINDS[suffix], key)
    entries = [
        (chunk, frozenset(sparse_terms(chunk.text)), " ".join(chunk.text.casefold().split()))
        for chunk in chunks
    ]
    if entries:
        with _CHUNK_CACHE_LOCK:
            _CHUNK_CACHE[cache_key] = entries
            _CHUNK_CACHE.move_to_end(cache_key)
            while len(_CHUNK_CACHE) > _CHUNK_CACHE_MAX_FILES:
                _CHUNK_CACHE.popitem(last=False)
    return entries


def extract_evidence(files, question, *, direct=False):
    query_terms = set(sparse_terms(question))
    query_terms -= set(sparse_terms(" ".join(STOPWORDS)))
    clean_phrase = " ".join(
        w for w in re.findall(r"[0-9A-Za-zÀ-ỹ]+", (question or "").casefold())
        if w not in STOPWORDS
    )
    use_phrase = len(clean_phrase.split()) >= 2

    parsed_files: list[tuple[str, str, set[str], list[tuple[object, frozenset[str], str]]]] = []
    failed = 0
    with tempfile.TemporaryDirectory(prefix="agent-drive-") as directory:
        for file in files:
            suffix, key = file.get("suffix"), file.get("id", "")
            if suffix not in KINDS or not FILE_ID.fullmatch(key):
                failed += 1
                continue
            try:
                raw = base64.b64decode(file["content_base64"], validate=True)
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError("File too large")
                if suffix in {".docx", ".xlsx"}:
                    with ZipFile(io.BytesIO(raw)) as archive:
                        if sum(entry.file_size for entry in archive.infolist()) > 40 * 1024 * 1024:
                            raise ValueError("Expanded document too large")
                entries = _get_or_parse_chunks(key, suffix, raw, directory)
            except (ValueError, OSError, KeyError, BadZipFile, PyPdfError,
                    PackageNotFoundError, InvalidFileException, XMLSyntaxError):
                failed += 1
                continue
            if not entries:
                failed += 1
                continue
            title = " ".join(str(file.get("name") or "Tệp Drive").split())[:180]
            parsed_files.append((key, title, set(sparse_terms(title)), entries))

    # Compute IDF weights across all chunks (zero API cost, huge precision boost on 1,000-page PDFs)
    total_chunks = sum(len(entries) for _, _, _, entries in parsed_files)
    df: dict[str, int] = {}
    if query_terms and total_chunks > 0:
        for _, _, _, entries in parsed_files:
            for _, words, _ in entries:
                for term in query_terms & words:
                    df[term] = df.get(term, 0) + 1

    # Preserve short grade/code tokens (e.g. "b+", "a-") that sparse_terms strips
    special_tokens = [tok for tok in re.findall(r"[A-Za-z][+-]", (question or "").casefold())]
    evidence: list[SearchResult] = []
    for key, title, title_terms, entries in parsed_files:
        title_bonus = float(len(query_terms & title_terms))
        for chunk, words, lowered_text in entries:
            matched = query_terms & words
            score = 0.0
            for term in matched:
                idf = math.log((total_chunks + 1) / (df.get(term, 0) + 1)) + 1.0
                weight = 3.0 if term.startswith("id") else 1.0
                score += weight * idf
            for tok in special_tokens:
                if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", lowered_text):
                    score += 5.0
            if use_phrase and clean_phrase in lowered_text:
                score += 4.0
            if matched or (use_phrase and clean_phrase in lowered_text):
                score += title_bonus
            elif title_bonus and direct:
                score += title_bonus
            if score > 0 or direct:
                evidence.append(SearchResult(
                    chunk_id=chunk.chunk_id,
                    source_id=key,
                    title=title,
                    content=chunk.text,
                    score=score,
                    source={
                        "page": chunk.page,
                        "sheet": chunk.sheet,
                        "section": chunk.section,
                        "url": f"https://drive.google.com/open?id={key}",
                    },
                ))
    evidence.sort(key=lambda item: -item.score)
    # Give each matching document a chance before filling the remaining context (top 6 = lower token cost).
    first, remaining, seen = [], [], set()
    for item in evidence:
        (remaining if item.source_id in seen else first).append(item)
        seen.add(item.source_id)
    return (first + remaining)[:6], failed


async def search_drive(question, context):
    file_id, has_link = drive_reference(question)
    if has_link and not file_id:
        return {"status": "FILE_LINK_REQUIRED"}, []
    clean_question, terms = drive_query_terms(question)
    response = await gateway_client.drive_knowledge(context, terms, file_id)
    if response.get("status") != "OK":
        return response, []
    with measure_stage("internal_retrieval_ms"):
        evidence, failed = await asyncio.to_thread(extract_evidence, response.get("files", []), clean_question,
                                                   direct=bool(file_id) or not terms)
    return {"status": "OK", "skipped": response.get("skipped", 0) + failed}, evidence


async def answer_from_drive(question, context, *, documents=None):
    if not question:
        return ["Bạn muốn tra cứu nội dung gì trên Google Drive?"]
    if documents is None and get_settings().DRIVE_INDEX_ENABLED:
        file_id, has_link = drive_reference(question)
        if has_link and not file_id:
            return ["Hãy gửi link một tệp cụ thể hoặc đặt câu hỏi để tôi tìm trên Google Drive."]
        _, terms = drive_query_terms(question)
        indexed = await gateway_client.drive_search(context, question, file_id, terms)
        try:
            return await answer_from_indexed_drive(question, context.user_id, indexed)
        except DriveLinkChanged:
            return [LINK_CHANGED_MESSAGE]
        except GatewayServiceError:
            return [INDEXED_STATUS_MESSAGES["connection_error"]]
    if documents is None:
        status, evidence = await search_drive(question, context)
    else:
        file_id, _ = drive_reference(question)
        clean_question = re.sub(r"https?://[^\s<>]+", "", question).strip()
        with measure_stage("internal_retrieval_ms"):
            evidence, failed = await asyncio.to_thread(extract_evidence, documents.get("files", []),
                                                       clean_question, direct=bool(file_id))
        status = {"status": documents.get("status"), "skipped": documents.get("skipped", 0) + failed}
    code = status.get("status")
    if code != "OK":
        messages = {
            "FILE_LINK_REQUIRED": "Hãy gửi link một tệp cụ thể hoặc đặt câu hỏi để tôi tìm trên Google Drive.",
            "NOT_CONNECTED": "Tài khoản chưa kết nối Google. Hãy mở Portal để liên kết Drive.",
            "RECONNECT_REQUIRED": "Kết nối Google hoặc Telegram cần được xác nhận lại trên Portal.",
            "PERMISSION_DENIED": "Tài khoản chưa có quyền đọc nội dung này trên Google Drive.",
            "NOT_FOUND": "Không tìm thấy tệp trong phạm vi tài khoản Google đã kết nối.",
            "RATE_LIMIT": "Google Drive đang giới hạn lượt đọc. Hãy thử lại sau.",
        }
        return [messages.get(code, "Tạm thời không thể tra cứu Google Drive.")]
    if not evidence:
        if status.get("skipped"):
            return ["Chưa lấy được nội dung phù hợp. Một số tệp bị giới hạn quyền tải, dung lượng hoặc định dạng. Hãy thử gửi link tệp khác."]
        return ["Chưa tìm được tài liệu Drive có nội dung phù hợp. Bạn có thể gửi tên hoặc link tệp để tôi đọc trực tiếp."]
    return await _answer_from_evidence(question, evidence)


def _indexed_evidence(document):
    sources = document.get("sources")
    chunks = document.get("chunks")
    if not isinstance(sources, list) or not isinstance(chunks, list):
        return []
    file_ids = {
        source["file_id"] for source in sources
        if isinstance(source, dict) and isinstance(source.get("file_id"), str)
        and FILE_ID.fullmatch(source["file_id"])
    }
    evidence, seen = [], set()
    for position, chunk in enumerate(chunks):
        if not isinstance(chunk, dict):
            continue
        key = chunk.get("file_id")
        content = chunk.get("content")
        if (not isinstance(key, str) or key not in file_ids
                or not isinstance(content, str) or not content.strip()):
            continue
        if len(seen) == 4 and key not in seen:
            continue
        title = " ".join(str(chunk.get("name") or "Tệp Drive").split())[:180]
        section = chunk.get("page_or_section")
        score = chunk.get("score")
        evidence.append(SearchResult(
            chunk_id=f"{key}:{position}", source_id=key, title=title, content=content,
            score=score if type(score) in (float, int) else 0,
            source={"section": section if isinstance(section, str) else None,
                    "url": f"https://drive.google.com/open?id={key}"},
        ))
        seen.add(key)
        if len(evidence) == 8:
            break
    return evidence


async def answer_from_indexed_drive(question, user_id, document):
    status = document.get("status")
    if status == "link_changed":
        raise DriveLinkChanged
    if status != "ok" or document.get("format") != INDEXED_DRIVE_FORMAT:
        message = INDEXED_STATUS_MESSAGES.get(str(status), INDEXED_STATUS_MESSAGES["connection_error"])
        if status == "no_evidence" and document.get("partial") is True:
            message += f"\n\n{PARTIAL_COVERAGE_MESSAGE}"
        return [message]
    if not question:
        return [INDEXED_STATUS_MESSAGES["connection_error"]]
    link = document.get("link")
    if not isinstance(link, dict):
        raise DriveLinkChanged
    google_sub, version = link.get("google_sub"), link.get("link_version")
    if not isinstance(google_sub, str) or not google_sub or type(version) is not int or version < 1:
        raise DriveLinkChanged
    evidence = _indexed_evidence(document)
    if not evidence:
        return [INDEXED_STATUS_MESSAGES["no_evidence"]]
    verification = document.get("verification")
    if not isinstance(verification, list):
        raise DriveLinkChanged
    files = {
        item["file_id"] for item in verification
        if isinstance(item, dict) and isinstance(item.get("file_id"), str)
        and isinstance(item.get("version"), str) and item["version"]
        and (item.get("drive_id") is None or isinstance(item["drive_id"], str))
    }
    if len(verification) != len(files) or files != {chunk.source_id for chunk in evidence}:
        raise DriveLinkChanged
    if not await gateway_client.drive_link_is_current(user_id, google_sub, version, verification):
        raise DriveLinkChanged
    messages = await _answer_from_evidence(question, evidence)
    if not await gateway_client.drive_link_is_current(user_id, google_sub, version, verification):
        raise DriveLinkChanged
    if document.get("partial") is True:
        messages[0] += f"\n\n{PARTIAL_COVERAGE_MESSAGE}"
    return messages


def _fold_vi_text(text: str) -> str:
    import unicodedata
    s = unicodedata.normalize("NFD", (text or "").replace("đ", "d").replace("Đ", "D"))
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", s.casefold()).strip()


def _drive_link_preference(question: str) -> tuple[bool, bool]:
    """Return (hide_links, links_requested), evaluating natural Vietnamese negations BEFORE positive link cues."""
    folded = _fold_vi_text(question)
    link_noun = r"(?:link|url|lien ket|duong dan|duong link)"
    neg_cue = r"(?:khong|dung|bo|tranh|mien|khoi|chua)"
    hide_re = re.compile(rf"\b{neg_cue}\s+(?:[a-z0-9]+\s+){{0,4}}{link_noun}\b")
    for clause in re.split(r"[,;.!?\n]+", folded):
        if hide_re.search(clause):
            return True, False
    links_requested = bool(re.search(rf"\b{link_noun}\b", folded))
    return False, links_requested


def _strip_urls(text: str) -> str:
    cleaned = re.sub(r"\[([^\]]+)\]\(https?://[^)\s]+\)", r"\1", text)
    cleaned = re.sub(r"\s*\(\s*https?://[^)\s]+\s*\)", "", cleaned)
    cleaned = re.sub(r"https?://[^\s<>]+", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"[ \t]+([.,;:!?])", r"\1", cleaned)
    return cleaned.strip()


async def _answer_from_evidence(question, evidence):
    prompt = re.sub(r"https?://[^\s<>]+", "", question).strip() or "Tóm tắt nội dung tài liệu."
    try:
        with measure_stage("llm_synthesis_ms"):
            answer, results = await rag_service.answer_from_evidence(prompt, evidence)
    except GeminiRequestError as exc:
        if exc.category == "rate_limit":
            return ["Đã đọc được tài liệu Drive. Dịch vụ tạo câu trả lời đang giới hạn lượt, bạn hãy thử lại sau."]
        return ["Đã đọc được tài liệu Drive. Dịch vụ tạo câu trả lời đang gặp lỗi."]
    if answer == "INSUFFICIENT_EVIDENCE":
        return ["Các tài liệu Drive tìm được chưa đủ bằng chứng để trả lời câu hỏi này."]
    citations = dict.fromkeys(int(number) for number in re.findall(r"\[Nguồn\s*\[(\d+)\]", answer, re.IGNORECASE))
    clean_answer = re.sub(r"\s*\[Nguồn\s*\[\d+\][^\]]*\]", "", answer, flags=re.IGNORECASE)
    clean_answer = re.sub(r"[ \t]+([.,;:!?])", r"\1", clean_answer)
    clean_answer = re.sub(r"\n{3,}", "\n\n", clean_answer).strip()
    # Evaluate hide_links BEFORE links_requested and duplicate-title auto-linking.
    hide_links, links_requested = _drive_link_preference(question)
    if hide_links:
        clean_answer = _strip_urls(clean_answer)
    # Only use metadata from evidence returned by the authorized Drive query.
    sources = {}
    for index in citations:
        if not 1 <= index <= len(results):
            continue
        item = results[index - 1]
        _, locations = sources.setdefault(item.source_id, (item.title, []))
        parts = []
        for key, prefix in (("sheet", "Sheet "), ("page", "trang "), ("section", "")):
            value = item.source.get(key)
            if value is not None and str(value).strip():
                parts.append(prefix + " ".join(str(value).split())[:160])
        location = " · ".join(parts)
        if location and location not in locations:
            locations.append(location)
    titles = [title.casefold() for title, _ in sources.values()]
    source_names = []
    for file_id, (title, locations) in sources.items():
        duplicate_title = titles.count(title.casefold()) > 1
        id_suffix = f" (ID: {file_id})" if (hide_links and duplicate_title and re.fullmatch(r"[\w-]+", file_id, re.ASCII)) else ""
        label = title + id_suffix + (" — " + ", ".join(locations) if locations else "")
        if (not hide_links and (links_requested or duplicate_title)
                and re.fullmatch(r"[\w-]+", file_id, re.ASCII)):
            label += f"\nhttps://drive.google.com/open?id={file_id}"
        source_names.append(label)
    if len(source_names) == 1:
        footer = f"\n\nNguồn: {source_names[0]}"
    elif source_names:
        footer = "\n\nNguồn:\n" + "\n".join(f"• {name}" for name in source_names)
    else:
        footer = ""
    return [clean_answer + footer]
