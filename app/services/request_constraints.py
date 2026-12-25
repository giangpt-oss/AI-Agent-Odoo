"""Explicit constraints in the original request take precedence over shortcuts."""
import re

from app.business.purchase_local import fold_vi
from app.domain.intent_schema import DraftPayload, IntentAnalysisResult


_NEGATED = re.compile(
    r"\b(?:khong|chua|dung)(?: can| muon| duoc| phai)? "
    r"(?:huy|xac nhan|phe duyet|duyet|gui|tu choi|hoan tat|tao|xoa|sua)\b"
)


def constrained_intent(text, session=None):
    if not text or text.startswith("/"):
        return None
    folded = fold_vi(text)
    codes = set(re.findall(r"\bp\d{3,}\b", folded))
    if codes and re.search(r"\b(?:chi xem|gui (?:cho )?(?:toi|minh|em) (?:xem|thong tin)|xem thong tin)\b", folded):
        if len(codes) != 1:
            return IntentAnalysisResult(intent_type="clarify", clarification_prompt="Bạn muốn xem đơn nào?")
        return IntentAnalysisResult(intent_type="read", tool_name="odoo.purchases.search",
                                    parameters={"query": next(iter(codes)).upper()})
    if (
        re.search(r"\b(?:don mua|ton kho)\b", folded)
        and re.search(r"\b(?:roi|va|sau do) gui\b", folded)
        and not re.search(r"\b(?:roi|va|sau do) gui (?:phe duyet|duyet|bao cao)\b", folded)
    ):
        return IntentAnalysisResult(intent_type="clarify", clarification_prompt=(
            "Bạn muốn xử lý phần mua hàng hoặc tồn kho trước rồi mới soạn thư phải không? Chưa gửi thư."))
    if not _NEGATED.search(folded):
        return None
    if "?" in text or re.match(
        r"^(?:liet ke|danh sach|xem|tim|tim kiem|kiem tra|tra cuu|hoi|co bao nhieu|dem|thong ke|bao cao|cho (?:toi|minh|em) (?:xem|biet))\b",
        folded,
    ):
        return None
    if re.search(
        r"\b(?:bao gia|don mua|rfq|don|phieu|phieu kho|chung tu|hang|muc|nao|dang)\s+chua\s+(?:duyet|phe duyet|xac nhan|gui|hoan tat)\b",
        folded,
    ):
        return None
    if re.match(r"^(?:tao|lap|len)\s+(?:1\s+|mot\s+)?(?:bao gia|don mua|rfq|phieu)\b", folded) and re.search(
        r"\b(?:khong|chua|dung)(?: can| muon)? gui\b", folded
    ):
        return None
    active = (session or {}).get("active_draft") or {}
    if re.search(r"\b(?:email|mail|thu)\b", folded) or active.get("draft_type") == "email":
        edit = re.search(r"(?:đổi sang|doi sang|đổi thành|doi thanh)\s+([^,;]+)", text, re.I)
        compose = re.search(r"(?:soạn|soan|viết|viet)\s+(?:email|mail|thư|thu)\s+cho\s+([^,;:]+)", text, re.I)
        if (edit and active.get("draft_type") == "email") or compose:
            if active and (compose or active.get("draft_type") != "email"):
                return IntentAnalysisResult(intent_type="clarify", clarification_prompt="Bạn muốn giữ hay thay nháp đang có?")
            recipient = (edit or compose).group(1).strip().rstrip(".")
            body = active.get("content") or active.get("body") or ""
            if compose:
                body = re.split(r"[,;]?\s*(?:đừng|dung|không|khong|chưa|chua)\s+(?:gửi|gui)", text[compose.end():], flags=re.I)[0].strip(" ,:;")
            return IntentAnalysisResult(intent_type="draft", draft=DraftPayload(
                draft_type="email", draft_action="update" if active else "create",
                expected_version=active.get("version"), expected_draft_id=active.get("draft_id"),
                recipient=recipient, subject=active.get("subject"), content=body))
    if codes or re.search(r"\b(?:don mua|phieu|bao gia|duyet|gui|xac nhan)\b", folded):
        return IntentAnalysisResult(intent_type="reply", reply_text="Tôi giữ nguyên trạng thái và không thực hiện thao tác này.")
    return None
