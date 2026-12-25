"""Durable conversation drafts; all Odoo business validation remains at Gateway."""
import copy
import json
import re
import secrets
import time
from typing import Any

from app.business.client import request
from app.services.confirmation_service import ConfirmationPreview, confirmation_service
from app.services.conversation_history_store import conversation_history_store as store


def session(context):
    return store.get_session(context.tenant, context.user_id, context.chat_id,
                             context.telegram_binding_id, database=context.database)


def remember(context, key: str, value: Any) -> None:
    store.set_last_read_data(context.tenant, context.user_id, context.chat_id,
                             context.telegram_binding_id, key, value, database=context.database)


def display(data: dict) -> list[str]:
    if data.get("status") in ("error", "failed", "PERMISSION_DENIED", "SERVICE_ERROR"):
        return ["⚠️ " + str(data.get("message") or data.get("error") or "Không thể hoàn tất yêu cầu.")]
    return [json.dumps(data, ensure_ascii=False, default=str)[:14000]]


def quote_preview(preview: dict, payload: dict | None = None) -> str:
    payload = payload or {}

    def render(value):
        if value is None or value == '':
            return ''
        if isinstance(value, bool):
            return 'Có' if value else 'Không'
        return str(value)

    fields = preview.get('fields')
    if fields is None:
        # Compatibility with validation jobs prepared before the new preview contract.
        labels = {'partner_id': 'Khách hàng', 'validity_date': 'Ngày hết hạn', 'payment_term_id': 'Điều khoản thanh toán',
            'note': 'Điều khoản và ghi chú', 'origin': 'Chứng từ gốc', 'client_order_ref': 'Tham chiếu khách hàng'}
        fields = [{'name': name, 'label': label, 'value': preview.get('customer') if name == 'partner_id' else payload.get(name)} for name, label in labels.items()]
    lines = ['Thông tin báo giá:']
    for field in fields:
        source = ' (theo tài khoản Odoo)' if field.get('source') == 'context' else ''
        lines.append(f"{field['label']}{source}: {render(field.get('value'))}")
    for index, row in enumerate(preview.get('lines') or [], 1):
        supplied = (payload.get('lines') or [])[index - 1] if index <= len(payload.get('lines') or []) else {}
        taxes = row.get('tax_ids')
        tax_text = None if taxes is None else ', '.join(row.get('tax_labels') or map(str, taxes)) if taxes else 'Không thuế'
        values = {'Sản phẩm': row.get('product'), 'Mô tả': row.get('name') or supplied.get('name'), 'Số lượng': row.get('quantity'),
            'Đơn vị tính': row.get('uom_name') or row.get('uom_id'), 'Đơn giá': row.get('price_unit'), 'Thuế': tax_text,
            'Chiết khấu': supplied.get('discount'), 'Thời gian giao hàng (số ngày)': supplied.get('customer_lead'), 'Thành tiền': None}
        lines.append(f'\nDòng {index}:')
        lines.extend(f'{label}: {render(value)}' for label, value in values.items())
        for field in row.get('custom_fields') or []:
            lines.append(f"{field['label']}: {render(field.get('value'))}")
    lines.extend(['\nTiền trước thuế: ', 'Tiền thuế: ', 'Tổng tiền: '])
    lines.append(preview.get("notice") or "Tổng tiền chính thức do Odoo tính sau khi tạo báo giá nháp.")
    return "\n".join(lines)


def missing_prompt(data: dict) -> str:
    missing = data.get("missing_fields") or []
    labels = {"partner_id": "khách hàng", "lines": "ít nhất một dòng sản phẩm",
              "quantity": "số lượng", "product_id": "sản phẩm", "price_unit_confirmed": "đơn giá bạn chốt",
              "tax_ids": "thuế áp dụng (hoặc xác nhận không thuế)", "uom_id": "đơn vị tính",
              "pricelist_id": "bảng giá/tiền tệ", "currency_id": "tiền tệ", "payment_term_id": "điều khoản thanh toán",
              "partner_invoice_id": "Địa chỉ xuất hóa đơn", "partner_shipping_id": "Địa chỉ giao hàng", "customer_lead": "thời gian giao hàng tính bằng số ngày (không phải ngày lịch)"}
    prompts = []
    metadata = data.get("metadata", {}).get("models", {})
    for name in missing:
        parts = name.split(".")
        field = parts[-1]
        model = "sale.order.line" if parts[0] == "lines" and len(parts) > 1 else "sale.order"
        label = (data.get("field_labels") or {}).get(name) or metadata.get(model, {}).get("fields", {}).get(field, {}).get("string")
        if not label or label.casefold() == field.casefold():
            label = labels.get(field, "Trường bắt buộc trên báo giá")
        prefix = f"Dòng {int(parts[1]) + 1}: " if model == "sale.order.line" and parts[1].isdigit() else ""
        prompts.append(prefix + label)
    return "Vui lòng bổ sung: " + ", ".join(dict.fromkeys(prompts)) + "." if prompts else "Đã đủ thông tin. Bạn muốn xem trước báo giá không?"


async def read(tool: str, params: dict, context) -> list[str]:
    from app.core.config import get_settings
    settings = get_settings()
    enabled = settings.ENABLE_REPORTING if tool.startswith("reports.") else settings.ENABLE_QUOTATIONS
    if not enabled:
        return ["Chức năng này chưa được bật trong cấu hình Agent."]
    if tool.startswith('reports.'):
        from app.business.tools import register
        from app.domain.tool_registry import ToolRegistry
        report_registry = ToolRegistry()
        register(report_registry, reporting=True, quotation=False)
        definition = report_registry.get_tool(tool)
        if not definition or set(params) - set(definition.parameter_schema.get('properties', {})):
            return ['Yêu cầu có chỉ tiêu hoặc bộ lọc báo cáo chưa hỗ trợ. Tôi chưa tạo hay gửi lại báo cáo để tránh bỏ sót yêu cầu. Bạn muốn báo cáo những chỉ tiêu nào trong bán hàng, mua hàng, CRM, liên hệ hoặc tồn kho?']
    if tool == "sales.quotation.collect":
        from app.business.quote_collector import collect
        return await collect(params, context)
    if tool == "sales.quotation.status":
        if params.get('quotation_name'):
            from app.business.quote_status import status_by_name
            return [await status_by_name(context, params['quotation_name'], params.get('company_id'))]
        return await prepare(context, status_only=True)
    if tool == "reports.capabilities":
        return display(await request(context, "GET", "odoo/capabilities"))
    if tool in ("reports.lookup", "sales.quotation.lookup"):
        prefix = "reports" if tool.startswith("reports.") else "quotations"
        data = await request(context, "GET", f"{prefix}/lookup", params)
        if data.get("status") not in ("error", "failed", "PERMISSION_DENIED", "SERVICE_ERROR"):
            candidate = {"kind": params.get("kind"), "data": data, "observed_at": time.time()}
            remember(context, "business_candidates", candidate)
            remember(context, f"business_candidates_{params.get('kind')}", candidate)
        if prefix == "quotations" and isinstance(data.get("items"), list):
            if not data["items"]:
                return ["Không tìm thấy kết quả phù hợp. Hãy thử tên hoặc mã khác."]
            lines = ["Các kết quả có thể chọn:"]
            for row in data["items"]:
                extra = []
                for field, label in (("default_code", "mã"), ("list_price", "giá niêm yết"), ("amount", "thuế"), ("currency_id", "tiền tệ")):
                    if row.get(field) is not None:
                        extra.append(f"{label}: {row[field]}")
                suffix = f" ({'; '.join(extra)})" if extra else ""
                lines.append(f"ID {row['id']}: {row.get('display_name') or row.get('name') or row['id']}{suffix}")
            lines.append("Vui lòng chọn ID hoặc tên cụ thể từ danh sách.")
            return ["\n".join(lines)]
        return display(data)
    if tool.startswith("reports."):
        state = session(context).get("last_read") or {}
        previous = state.get("business_report") or {}
        if tool == "reports.create":
            params = dict(params)
            reuse_previous = params.pop("reuse_previous", False)
            previous_request = previous.get("request", {}) if not previous.get("report_id") or reuse_previous else {}
            if params.get("report_type") and params["report_type"] != previous_request.get("report_type"):
                previous_request = {k: v for k, v in previous_request.items() if k == "company_ids"}
            values = {**previous_request, **params}
            if previous.get("report_id"):
                values["output_format"] = params.get("output_format", "auto")
                values["report_purpose"] = params.get("report_purpose", "auto")
            if values.get("report_type") == "inventory" and not (params.get("date_from") or params.get("date_to")):
                values.pop("date_from", None)
                values.pop("date_to", None)
            # Sanitize payload to match Gateway ReportRequest strictly (extra='forbid')
            allowed_report_keys = {
                "report_type", "date_from", "date_to", "company_ids", "partner_id",
                "warehouse_id", "project_id", "assignee_id", "employee_id", "employee_name",
                "product_id", "stage_id", "record_scope", "crm_type", "crm_status",
                "contact_kind", "transfer_type", "task_date_field", "group_by",
                "timezone", "output_format", "report_purpose",
            }
            if "employee_id" in values:
                raw_eid = values.get("employee_id")
                if raw_eid in (None, "", 0):
                    values.pop("employee_id", None)
                elif isinstance(raw_eid, str):
                    if raw_eid.strip().isdigit() and int(raw_eid.strip()) > 0:
                        values["employee_id"] = int(raw_eid.strip())
                    else:
                        if not values.get("employee_name"):
                            values["employee_name"] = raw_eid.strip()
                        values.pop("employee_id", None)
            for id_key in ("partner_id", "warehouse_id", "project_id", "assignee_id", "product_id", "stage_id"):
                if id_key in values:
                    raw_id = values.get(id_key)
                    if raw_id in (None, "", 0):
                        values.pop(id_key, None)
                    elif isinstance(raw_id, str) and raw_id.strip().isdigit() and int(raw_id.strip()) > 0:
                        values[id_key] = int(raw_id.strip())
            for dkey in ("date_from", "date_to"):
                if isinstance(values.get(dkey), str):
                    m_dmy = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", values[dkey].strip())
                    if m_dmy:
                        values[dkey] = f"{m_dmy[3]}-{int(m_dmy[2]):02d}-{int(m_dmy[1]):02d}"
            if values.get("report_type") == "employee_weekly":
                values.pop("group_by", None)
            values = {k: v for k, v in values.items() if k in allowed_report_keys and v is not None}
            if not values.get("report_type"):
                return ["Bạn muốn báo cáo bán hàng/báo giá, mua hàng/RFQ, CRM, liên hệ hay tồn kho/nhập xuất?"]
            if values["report_type"] not in {"inventory", "crm", "contacts", "employee_weekly"} and not (values.get("date_from") and values.get("date_to")):
                remember(context, "business_report", {"request": values})
                return ["Bạn muốn báo cáo từ ngày nào đến ngày nào? Ví dụ: 01/10/2026–31/10/2026."]
            values["timezone"] = context.timezone
            data = await request(context, "POST", "reports", values)
            report_id = data.get("report_id") or data.get("id")
            if report_id:
                remember(context, "business_report", {"request": values, "report_id": report_id})
                return [str(data.get("message") or f"Đã tiếp nhận báo cáo {report_id}.") + "\nTôi sẽ thông báo khi có kết quả. Bạn có thể hỏi tiến độ báo cáo bất cứ lúc nào."]
            return display(data)
        report_id = params.get("report_id") or previous.get("report_id")
        if not report_id or not str(report_id).replace("_", "").replace("-", "").isalnum():
            return ["Vui lòng cung cấp mã báo cáo hợp lệ."]
        if tool == "reports.file":
            data = await request(context, "POST", f"reports/{report_id}/deliver", {k: v for k, v in params.items() if k != "report_id"})
            return [str(data.get("message") or display(data)[0])]
        if tool == "reports.cancel":
            return display(await request(context, "POST", f"reports/{report_id}/cancel"))
        data = await request(context, "GET", f"reports/{report_id}")
        return [f"Báo cáo {report_id}: {data.get('status', 'không rõ')}.\n{data.get('message', '')}\nGiao file: {data.get('delivery_status', 'chưa có')}."] if data.get("status") != "error" else display(data)
    return await edit_quote(params, context)


async def edit_quote(params: dict, context) -> list[str]:
    action = params.get("action", "update")
    current = session(context).get("active_draft")
    if current and current.get("draft_type") != "quotation" and action != "start":
        return ["Chưa có nháp báo giá. Bạn muốn lập báo giá cho khách hàng nào?"]
    if action == "cancel":
        crm_origin = False
        crm_opp_id = None
        if current and current.get("draft_type") == "quotation":
            pending = confirmation_service.list_pending_confirmations(
                user_id=context.user_id,
                chat_id=context.chat_id,
                telegram_binding_id=context.telegram_binding_id or "default",
                owner_key=context.owner_key,
            )
            if any(p.get("draft_id") == current.get("draft_id") for p in pending):
                return ["Báo giá đang có bản xem trước chờ xác nhận. Vui lòng bấm nút Huỷ tạo báo giá trực tiếp trên bản xem trước để hủy yêu cầu."]
            _hints = current.get("quotation_hints") or {}
            if _hints.get("source") == "crm_button":
                crm_origin = True
                crm_opp_id = _hints.get("opportunity_id")
            confirmation_service.cancel_pending_draft_confirmations(user_id=context.user_id,
                chat_id=context.chat_id, telegram_binding_id=context.telegram_binding_id or "default", draft_id=current["draft_id"])
            store.clear_active_draft(context.tenant, context.user_id, context.chat_id,
                                      context.telegram_binding_id, database=context.database)
        if crm_origin:
            from app.business.crm_collector import return_to_crm_opportunity
            card_msgs, _ = await return_to_crm_opportunity(context, opportunity_id=crm_opp_id)
            return ["Đã hủy nháp báo giá và quay lại cơ hội CRM."] + card_msgs
        return ["Đã hủy nháp báo giá cục bộ."]
    if action not in ("start", "update", "add_line", "remove_line"):
        return ["Thao tác nháp không hợp lệ."]
    old = current if current and current.get("draft_type") == "quotation" else None
    payload = copy.deepcopy(old.get("quotation_data", {})) if old and action != "start" else {}
    incoming = copy.deepcopy(params.get("data") or {})
    if not isinstance(incoming, dict):
        return ["Thông tin báo giá phải là một object gồm các trường cần sửa."]
    allowed = {"partner_id", "company_id", "partner_invoice_id", "partner_shipping_id", "currency_id", "pricelist_id", "lines", "validity_date", "payment_term_id", "fiscal_position_id", "client_order_ref", "note", "custom_fields"}
    if set(incoming) - allowed:
        return [f"Trường báo giá chưa hỗ trợ: {', '.join(sorted(set(incoming) - allowed))}"]
    # Application validates that selected partners/products came from a real recent lookup.
    recent = session(context).get("last_read") or {}

    def selected(kind, record_id):
        candidate = recent.get(f"business_candidates_{kind}") or recent.get("business_candidates") or {}
        if candidate.get("kind") != kind or time.time() - candidate.get("observed_at", 0) > 1800:
            return False
        records = (candidate.get("data") or {}).get("items") or []
        return record_id in {row.get("id") for row in records if isinstance(row, dict)}

    if incoming.get("partner_id") and incoming["partner_id"] != payload.get("partner_id"):
        if not selected("partners", incoming["partner_id"]):
            return ["Bạn cho tôi tên hoặc mã khách hàng để tra cứu và chọn đúng bản ghi trước nhé."]
    changed_customer = incoming.get("partner_id") and incoming["partner_id"] != payload.get("partner_id")
    changed_company = incoming.get("company_id") and incoming["company_id"] != payload.get("company_id")
    if changed_customer or changed_company:
        for line in payload.get("lines", []):
            line.pop("tax_ids", None)
            line.pop("use_catalog_price", None)
            line["price_confirmed"] = False
        for field in ("partner_invoice_id", "partner_shipping_id", "pricelist_id", "currency_id", "payment_term_id", "fiscal_position_id"):
            payload.pop(field, None)
    if incoming.get("pricelist_id") and payload.get("pricelist_id") and incoming["pricelist_id"] != payload["pricelist_id"]:
        for line in payload.get("lines", []):
            for field in ("price_unit", "price_confirmed", "use_catalog_price"):
                line.pop(field, None)
    changes = incoming.pop("lines", None)
    lines = payload.setdefault("lines", [])
    if "line_index" in params and (isinstance(params["line_index"], bool) or not isinstance(params["line_index"], int)):
        return ["Số thứ tự dòng hàng phải là số nguyên bắt đầu từ 1."]
    if action == "remove_line":
        index = int(params.get("line_index") or 0) - 1
        if index < 0 or index >= len(lines):
            return ["Số thứ tự dòng hàng không hợp lệ."]
        lines.pop(index)
    if changes is not None:
        if not isinstance(changes, list) or not all(isinstance(x, dict) for x in changes):
            return ["Danh sách dòng hàng không hợp lệ."]
        if "line_index" in params and action != "add_line":
            if len(changes) != 1 or not 1 <= params["line_index"] <= len(lines):
                return ["Khi chọn số thứ tự dòng, hãy sửa đúng một dòng hiện có."]
        for index, change in enumerate(changes):
            if "quantity" in change and change["quantity"] is not None:
                from app.business.quote_schema import parse_positive_int_quantity
                parsed_q = parse_positive_int_quantity(change["quantity"])
                if parsed_q is None:
                    return ["Số lượng phải là số nguyên dương (ví dụ: 10, 1.000, 2.500; không nhận số thập phân hay 0)."]
                change["quantity"] = parsed_q
            line_index = int(params.get("line_index", index + 1)) - 1
            previous = lines[line_index] if action != "add_line" and 0 <= line_index < len(lines) else {}
            if change.get("product_id") and change["product_id"] != previous.get("product_id"):
                if not selected("products", change["product_id"]):
                    return ["Bạn cho tôi tên hoặc mã sản phẩm để tra cứu và chọn đúng bản ghi trước nhé."]
                for dependent in ("tax_ids", "uom_id", "price_unit", "price_confirmed", "use_catalog_price", "name"):
                    previous.pop(dependent, None)
            if "price_unit" in change and "price_confirmed" not in change:
                change["price_confirmed"] = False
            if action != "add_line" and 0 <= line_index < len(lines):
                if isinstance(change.get("custom_fields"), dict):
                    change["custom_fields"] = {**previous.get("custom_fields", {}), **change["custom_fields"]}
                previous.update(change)
            else:
                lines.append(change)
    if isinstance(incoming.get("custom_fields"), dict):
        incoming["custom_fields"] = {**payload.get("custom_fields", {}), **incoming["custom_fields"]}
    payload.update(incoming)
    draft = {"draft_type": "quotation", "draft_id": old["draft_id"] if old and action != "start" else "quote_" + secrets.token_hex(8),
             "version": 1, "content": "Báo giá nháp", "quotation_data": payload}
    saved = store.set_active_draft(context.tenant, context.user_id, context.chat_id,
        context.telegram_binding_id, draft, database=context.database,
        expected_version=current.get("version") if current else None,
        expected_draft_id=current.get("draft_id") if current else None)
    if not saved:
        return ["Nháp đã thay đổi trong lúc xử lý. Vui lòng xem lại nháp mới nhất."]
    if old:
        confirmation_service.cancel_pending_draft_confirmations(user_id=context.user_id,
            chat_id=context.chat_id, telegram_binding_id=context.telegram_binding_id or "default", draft_id=old["draft_id"])
    from app.business.quote_collector import state_prompt
    return [state_prompt(saved)]


def latest_quote_confirmation(context, draft):
    confirmation = confirmation_service.latest_draft_confirmation(user_id=context.user_id, chat_id=context.chat_id,
        telegram_binding_id=context.telegram_binding_id or 'default', draft_id=draft['draft_id'])
    if confirmation and confirmation_service.validate_access(
        confirmation, context.user_id, context.chat_id, context.telegram_binding_id, context.owner_key
    ):
        return confirmation
    return None


async def resolve_quote_salesperson(context, draft):
    """Freeze the Odoo sale user, not the Telegram or Gateway account ID."""
    if type(context.odoo_uid) is not int or context.odoo_uid <= 0:
        return None, 'Không xác định được tài khoản Odoo của người tạo báo giá. Hãy liên kết lại Odoo trước khi xác nhận.'
    options = draft.get('quotation_data', {}).get('optional_fields') or {}
    if not isinstance(options, dict):
        return None, 'Nhân viên sales trong nháp không hợp lệ. Hãy chọn lại.'
    source = draft.get('quotation_hints', {}).get('sale_user_source')
    selected_present = 'user_id' in options and source != 'creator'
    selected = options.get('user_id') if selected_present else None
    if selected_present and (type(selected) is not int or selected <= 0):
        return None, 'Nhân viên sales đã chọn không hợp lệ. Hãy chọn lại mục Nhân viên sales.'
    params = {}
    if selected is not None:
        params['selected_user_id'] = selected
    if draft['quotation_data'].get('company_id'):
        params['company_id'] = draft['quotation_data']['company_id']
    remote = await request(context, 'GET', 'quotations/salesperson', params)
    expected = selected if selected is not None else context.odoo_uid
    if remote.get('status') == 'error' or remote.get('id') != expected or not remote.get('name'):
        detail = str(remote.get('message') or 'Không xác minh được nhân viên sales trong Odoo.')
        if selected is not None:
            return None, 'Nhân viên sales đã chọn không hợp lệ hoặc không có quyền; hãy chọn lại mục Nhân viên sales. ' + detail
        return None, 'Không xác minh được tài khoản Odoo của người tạo để gán nhân viên sales. ' + detail
    updated = copy.deepcopy(draft)
    updated['quotation_data'].setdefault('optional_fields', {})['user_id'] = expected
    hints = updated.setdefault('quotation_hints', {})
    hints.setdefault('optional_labels', {})['user_id'] = remote['name']
    hints['sale_user_source'] = 'selected' if selected is not None else 'creator'
    if updated == draft:
        return draft, None
    from app.business.quote_collector import save
    saved = save(context, updated, draft)
    if not saved:
        return None, 'Nháp vừa thay đổi. Hãy xem lại bản tổng hợp trước khi xác nhận.'
    return saved, None


def quote_confirmation(context, draft):
    from app.business.quote_collector import quote_details

    text = 'Trạng thái: Chờ xác nhận tạo báo giá.\n' + quote_details(draft)
    preview_pricing = (draft.get('quotation_hints') or {}).get('preview_pricing')
    target_snap = {'_confirmed_preview': preview_pricing} if isinstance(preview_pricing, dict) else None
    return confirmation_service.create_confirmation(user_id=context.user_id,
        chat_id=context.chat_id, telegram_binding_id=context.telegram_binding_id or 'default',
        action='sales.quotation.create', arguments=draft['quotation_data'], preview_text=text,
        target_snapshot=target_snap,
        owner_key=context.owner_key, draft_id=draft['draft_id'], draft_version=draft['version'],
        telegram_user_id=context.telegram_user_id)


def changed_fields(before, after, prefix=''):
    if isinstance(before, dict) and after is None:
        after = {}
    if isinstance(after, dict) and before is None:
        before = {}
    if isinstance(before, dict) and isinstance(after, dict):
        return set().union(*(changed_fields(before.get(key), after.get(key), f'{prefix}{key}.')
                             for key in before.keys() | after.keys()))
    if isinstance(before, list) and isinstance(after, list) and prefix == 'lines.' and len(before) == len(after):
        return set().union(*(changed_fields(old, new, f'lines.{index}.')
                             for index, (old, new) in enumerate(zip(before, after, strict=True))))
    return {prefix.rstrip('.')} if before != after else set()


def has_quote_value(payload, path):
    value = payload
    for part in path.split('.'):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return False
    return value is not None and value != ''


def quote_corrections(draft, confirmation):
    if not confirmation or confirmation['status'] != 'failed':
        return None
    details = json.loads(confirmation.get('result_json') or '{}')
    missing = set(details.get('missing_fields') or [])
    if not missing:
        return None
    before = json.loads(confirmation['arguments_json'])
    after = draft['quotation_data']
    changes = changed_fields(before, after)
    price_fields = {path.rsplit('.', 1)[0] + suffix for path in missing if path.endswith('.price_unit')
                    for suffix in ('.price_confirmed', '.use_catalog_price')}
    if changes - missing - price_fields:
        return None
    outstanding = sorted(path for path in missing if path not in changes or not has_quote_value(after, path))
    return {**details, 'missing_fields': outstanding}


def validate_preview_result(preview_res: Any, payload: dict[str, Any]) -> tuple[bool, str]:
    """Fail-closed validation of Gateway POST quotations/preview response.

    Distinguishes valid numeric 0 from missing/None/boolean/error data.
    """
    import math

    if not isinstance(preview_res, dict):
        return False, 'Chưa nhận được kết quả tính giá từ Odoo. Nháp vẫn được giữ nguyên; vui lòng thử lại.'
    status = preview_res.get('status')
    if status in ('PERMISSION_DENIED',) or preview_res.get('http_status') == 403:
        msg = str(preview_res.get('message') or 'Tài khoản không có quyền xem trước hoặc sửa đơn giá trên Odoo.')
        return False, f'Odoo từ chối quyền truy cập: {msg} Nháp vẫn được giữ nguyên.'
    if preview_res.get('http_status') == 429:
        return False, 'Odoo đang giới hạn truy vấn. Nháp vẫn được giữ nguyên; vui lòng chờ rồi thử lại.'
    if status in ('error', 'failed', 'SERVICE_ERROR') or preview_res.get('http_status') in (400, 502, 503, 504):
        msg = str(preview_res.get('message') or 'Không thể kết nối hoặc tính giá trên Odoo.')
        return False, f'Chưa tính được báo giá từ Odoo: {msg} Nháp vẫn được giữ nguyên.'
    if status != 'ready' or preview_res.get('pricing_incomplete') is not False:
        return False, 'Chưa tính đủ giá, thuế hoặc tổng tiền từ Odoo. Nháp vẫn được giữ nguyên; chưa thể xác nhận bản xem trước.'
    if preview_res.get('uncomputed_lines'):
        return False, 'Có dòng hàng chưa tính được giá từ Odoo. Nháp vẫn được giữ nguyên; chưa thể xác nhận bản xem trước.'
    if not isinstance(preview_res.get('preview_digest'), str) or not preview_res['preview_digest'].strip():
        return False, 'Thiếu mã đối chiếu bản xem trước (preview_digest) từ Odoo. Chưa thể xác nhận.'
    cur_id = preview_res.get('currency_id')
    if isinstance(cur_id, bool) or not isinstance(cur_id, int) or cur_id <= 0 or not str(preview_res.get('currency_label') or '').strip():
        return False, 'Thiếu thông tin tiền tệ từ Odoo. Nháp vẫn được giữ nguyên; chưa thể xác nhận.'

    def _is_num(value: Any, *, non_negative: bool = False) -> bool:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if not math.isfinite(float(value)):
            return False
        return float(value) >= 0.0 if non_negative else True

    for total_key in ('amount_untaxed', 'amount_tax', 'amount_total'):
        if not _is_num(preview_res.get(total_key)):
            return False, 'Odoo chưa trả đầy đủ tiền trước thuế, thuế và tổng tiền. Nháp vẫn được giữ nguyên; chưa thể xác nhận.'

    req_lines = payload.get('lines') or []
    p_lines = preview_res.get('lines')
    if not req_lines or not isinstance(p_lines, list) or len(p_lines) != len(req_lines):
        return False, 'Danh sách dòng hàng từ bản xem trước Odoo không khớp với nháp hiện tại. Chưa thể xác nhận.'

    for idx, (req_line, p_line) in enumerate(zip(req_lines, p_lines), 1):
        if not isinstance(p_line, dict):
            return False, f'Dòng {idx}: dữ liệu giá từ Odoo không hợp lệ. Chưa thể xác nhận.'
        if p_line.get('product_id') != req_line.get('product_id'):
            return False, f'Dòng {idx}: sản phẩm tính giá không khớp với nháp hiện tại. Chưa thể xác nhận.'
        if not _is_num(p_line.get('quantity'), non_negative=True) or float(p_line['quantity']) != float(req_line.get('quantity') or 0):
            return False, f'Dòng {idx}: số lượng tính giá không khớp với nháp hiện tại. Chưa thể xác nhận.'
        if p_line.get('price_source') not in ('manual', 'odoo_pricelist'):
            return False, f'Dòng {idx}: thiếu nguồn đơn giá từ Odoo. Chưa thể xác nhận.'
        if not _is_num(p_line.get('price_unit'), non_negative=True):
            return False, f'Dòng {idx}: thiếu đơn giá hợp lệ từ Odoo. Chưa thể xác nhận.'
        if req_line.get('price_unit') is not None and float(p_line['price_unit']) != float(req_line['price_unit']):
            return False, f'Dòng {idx}: đơn giá trên Odoo khác với đơn giá đã nhập tay. Vui lòng xem lại.'
        if not isinstance(p_line.get('tax_ids'), list):
            return False, f'Dòng {idx}: thiếu kết quả tính thuế từ Odoo. Chưa thể xác nhận.'
        for lk in ('price_subtotal', 'price_tax', 'price_total'):
            if not _is_num(p_line.get(lk)):
                return False, f'Dòng {idx}: thiếu thành tiền/thuế từ Odoo. Chưa thể xác nhận.'

    return True, ''


async def resume_quote(context, draft, confirmation):
    corrections = quote_corrections(draft, confirmation)
    if corrections is None:
        return None
    if corrections['missing_fields']:
        return [missing_prompt(corrections)]
    # Route through prepare() so fail-closed preview & digest checks always run before issuing a button.
    return await prepare(context)


def pending_question_prompt(draft: dict | None) -> str | None:
    """Return the unresolved question blocking quotation confirmation, or None if clear."""
    if not isinstance(draft, dict):
        return None
    hints = draft.get('quotation_hints') or {}
    if hints.get('unclassified_product_candidate'):
        text = hints['unclassified_product_candidate'].get('text') or ''
        return f'Thông tin ‘{text}’ trước đó chỉ là bảng giá, đúng không? Trả lời Có hoặc Không.'
    if isinstance(hints.get('pending_customer_change'), dict) and hints['pending_customer_change'].get('query'):
        pc = hints['pending_customer_change']
        old_lbl = pc.get('previous_partner_label') or hints.get('partner_label') or 'khách cũ'
        return f"Chưa đổi được sang khách hàng “{pc['query']}” (không tìm thấy hoặc chưa xác minh được trên Odoo). Tôi vẫn giữ “{old_lbl}” và tạm khóa xác nhận. Hãy nhập tên khách hàng chính xác khác hoặc trả lời “giữ khách hàng cũ”."
    pending_zero_list = hints.get('pending_zero_prices')
    if isinstance(pending_zero_list, list) and pending_zero_list:
        pz = pending_zero_list[0]
        idx = pz.get('line_index')
        lbl = pz.get('product_label') or f'dòng {idx}'
        qty = pz.get('quantity')
        qty_s = f'{int(qty) if isinstance(qty, (int, float)) and float(qty).is_integer() else qty} ' if qty else ''
        more = f' (còn {len(pending_zero_list) - 1} dòng giá 0 đồng khác chờ xác nhận)' if len(pending_zero_list) > 1 else ''
        return f'Đang chờ bạn xác nhận đơn giá 0 đồng cho {qty_s}{lbl} ở dòng {idx}{more} (bấm Áp dụng 0 đồng hoặc Nhập lại giá).'
    if isinstance(hints.get('pending_zero_price'), dict) and hints['pending_zero_price'].get('token'):
        pz = hints['pending_zero_price']
        idx = pz.get('line_index')
        lbl = pz.get('product_label') or f'dòng {idx}'
        qty = pz.get('quantity')
        qty_s = f'{int(qty) if isinstance(qty, (int, float)) and float(qty).is_integer() else qty} ' if qty else ''
        return f'Đang chờ bạn xác nhận đơn giá 0 đồng cho {qty_s}{lbl} ở dòng {idx} (bấm Áp dụng 0 đồng hoặc Nhập lại giá).'
    if isinstance(hints.get('pending_price_input'), dict) and hints['pending_price_input'].get('line_index'):
        pi = hints['pending_price_input']
        idx = pi.get('line_index')
        opts = f" ({pi['options_text']})" if pi.get('options_text') else ''
        old_p = pi.get('old_price_unit')
        keep_hint = (
            f" Hoặc trả lời “thôi giữ nguyên” để giữ giá cũ {int(old_p):,}đ.".replace(',', '.')
            if isinstance(old_p, (int, float)) and not isinstance(old_p, bool) and old_p >= 0
            else ''
        )
        return f'Đang chờ bạn chốt đơn giá{opts} cho dòng {idx}.{keep_hint}'
    if isinstance(hints.get('pending_price_choice'), dict) and hints['pending_price_choice'].get('price_unit') is not None:
        return 'Đang chờ bạn chọn đúng dòng hàng cần áp dụng đơn giá (ví dụ: “dòng 1” hoặc “dòng 2”).'
    bad_qtys = hints.get('pending_invalid_quantities')
    if isinstance(bad_qtys, list) and bad_qtys:
        details = '; '.join(
            f"“{item['product_query']}” ({item['raw']})" if item.get('product_query') else f"({item.get('raw')})"
            for item in bad_qtys
        )
        return f'Số lượng chưa hợp lệ cho: {details}. Chỉ nhận số nguyên dương; vui lòng nhập lại số lượng.'
    return None


async def prepare(context, status_only=False) -> list[str]:
    from datetime import UTC, datetime

    from app.business.quote_collector import ask_pricelist, state_prompt
    from app.business.quote_status import legacy_address_error, status_for
    from app.core.config import get_settings

    if not get_settings().ENABLE_QUOTATIONS:
        return ['Chức năng báo giá chưa được bật trong cấu hình Agent.']
    draft = session(context).get('active_draft') or {}
    if draft.get('draft_type') != 'quotation':
        return ['Chưa có nháp báo giá. Bạn muốn lập báo giá cho khách hàng nào?']
    pending_q = pending_question_prompt(draft)
    if pending_q:
        confirmation_service.cancel_pending_draft_confirmations(
            user_id=context.user_id, chat_id=context.chat_id,
            telegram_binding_id=context.telegram_binding_id or 'default', draft_id=draft['draft_id'],
        )
        from app.business.quote_collector import quote_details
        return [f'{pending_q}\n\n{quote_details(draft, only_filled=True)}']
    latest = latest_quote_confirmation(context, draft)
    if latest:
        if (latest['status'] == 'pending' and latest['draft_version'] == draft['version']
                and datetime.fromisoformat(latest['expires_at']) > datetime.now(UTC)):
            text = latest['preview_text']
            if 'Chờ xác nhận' not in text:
                text = 'Trạng thái: Chờ xác nhận tạo báo giá.\n' + text
            instruction = ('\nKiểm tra thông tin trên, chọn Tạo báo giá này để tạo bản nháp trên Odoo '
                           'hoặc Huỷ tạo báo giá để huỷ yêu cầu.')
            return [ConfirmationPreview(text + instruction, latest['confirmation_id'],
                                        ('Tạo báo giá này', 'Huỷ tạo báo giá'))]
        corrections = quote_corrections(draft, latest)
        if corrections and corrections['missing_fields']:
            return [missing_prompt(corrections)]
        if (status_only or latest['status'] in ('completed', 'executing', 'unknown_result')
                or (latest['status'] == 'failed' and latest['draft_version'] == draft['version']
                    and not legacy_address_error(latest.get('error_message')))):
            lifecycle = await status_for(context, draft, confirmation_service)
            if lifecycle:
                return [lifecycle]
    if status_only:
        return [state_prompt(draft)]
    if not context.has_permission('sales.create'):
        return ['Tài khoản chưa có quyền tạo báo giá trên Odoo.']
    payload = draft['quotation_data']
    if draft.get('quotation_hints', {}).get('unclassified_product_candidate'):
        return [state_prompt(draft)]
    if payload.get('partner_id') and not payload.get('pricelist_id') and not draft.get('quotation_hints', {}).get('pricelist_query'):
        return [await ask_pricelist(context, draft)]
    if not payload.get('partner_id') or not payload.get('pricelist_id') or draft.get('quotation_hints', {}).get('pricelist_lookup_pending') or not payload.get('lines') or any(not line.get('product_id') or not line.get('quantity') for line in payload['lines']):
        return [state_prompt(draft)]
    # Fail-closed unsaved Odoo form preview & computed pricing check (no confirmation on error/incomplete data).
    try:
        preview_res = await request(context, 'POST', 'quotations/preview', {'payload': payload})
    except Exception:
        return ['Chưa kết nối được dịch vụ tính giá Odoo. Nháp vẫn được giữ nguyên; chưa thể xác nhận. Vui lòng thử lại.']
    ok_preview, preview_err = validate_preview_result(preview_res, payload)
    if not ok_preview:
        confirmation_service.cancel_pending_draft_confirmations(
            user_id=context.user_id, chat_id=context.chat_id,
            telegram_binding_id=context.telegram_binding_id or 'default', draft_id=draft['draft_id'],
        )
        return [preview_err]
    updated = copy.deepcopy(draft)
    udata = updated['quotation_data']
    uhints = updated.setdefault('quotation_hints', {})
    if not udata.get('validity_date') and preview_res.get('validity_date'):
        udata['validity_date'] = preview_res['validity_date']
    if not udata.get('payment_term_id') and preview_res.get('payment_term_id'):
        udata['payment_term_id'] = preview_res['payment_term_id']
    if preview_res.get('payment_term_label') and not uhints.get('payment_term_label'):
        uhints['payment_term_label'] = preview_res['payment_term_label']
    if preview_res.get('pricelist_label') and not uhints.get('pricelist_label'):
        uhints['pricelist_label'] = preview_res['pricelist_label']
    uhints['preview_pricing'] = preview_res
    uhints['preview_digest'] = preview_res['preview_digest']
    replaced_notice = bool(uhints.pop('manual_prices_replaced', False))
    uhints.pop('pricelist_switched', None)
    from app.business.quote_collector import save as save_draft
    saved_draft = save_draft(context, updated, draft)
    if saved_draft:
        draft = saved_draft
        payload = draft['quotation_data']
    if not payload.get('validity_date') or not payload.get('payment_term_id'):
        return [state_prompt(draft)]
    notice_prefix = 'Đã đổi bảng giá và tính lại toàn bộ dòng theo bảng mới (đơn giá nhập tay trước đó đã được thay thế).\n' if replaced_notice else ''
    from app.business.quote_optional import default_signature, ensure as ensure_optional, hydrate_defaults
    draft, sale_error = await resolve_quote_salesperson(context, draft)
    if sale_error:
        return [sale_error]
    options = draft['quotation_data'].get('optional_fields') or {}
    signature = default_signature(draft)
    if (draft.get('quotation_hints') or {}).get('optional_default_context') != signature:
        params = {}
        if draft['quotation_data'].get('company_id'):
            params['company_id'] = draft['quotation_data']['company_id']
        if options.get('user_id'):
            params['selected_user_id'] = options['user_id']
        for field in ('partner_id', 'pricelist_id', 'payment_term_id', 'fiscal_position_id'):
            if draft['quotation_data'].get(field):
                params[field] = draft['quotation_data'][field]
        remote = await request(context, 'GET', 'quotations/optional-defaults', params)
        draft, default_error = await hydrate_defaults(context, draft, remote)
        if default_error:
            return [default_error]
    # Skip automatic optional menu when all required info is complete; keep explicit reopen via action='show'.
    if (draft.get('quotation_hints') or {}).get('optional', {}).get('phase') in ('menu', 'asking', 'summary'):
        optional_prompt = await ensure_optional(context, draft)
        if optional_prompt is not None:
            return [optional_prompt]
    if len(json.dumps(payload, ensure_ascii=False)) > 150000:
        return ['Nháp báo giá quá dài. Hãy giảm số dòng hoặc rút ngắn ghi chú.']
    _, preview = quote_confirmation(context, draft)
    if notice_prefix and isinstance(preview, ConfirmationPreview):
        return [ConfirmationPreview(notice_prefix + str(preview), preview.confirmation_id, preview.button_labels)]
    return [preview]
