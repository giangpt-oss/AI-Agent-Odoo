"""Apply a single line operation to a private draft copy before the SQLite CAS."""
import copy
import math
import re
import uuid

from app.business.purchase_local import fold_vi


def describe(lines):
    descriptions = []
    for n, line in enumerate(lines, 1):
        fields = [f"Dòng {n}", f"ID {line['id']}" if line.get('id') else '',
                  str(line.get('product_id')), f"SL {line.get('quantity', line.get('product_qty', line.get('product_uom_qty')))}"]
        for key, label in [('price_unit', 'giá'), ('date_planned', 'ngày'), ('uom_id', 'đơn vị'),
                           ('product_uom', 'đơn vị'), ('product_uom_id', 'đơn vị'), ('lot_id', 'lô'),
                           ('tax_ids', 'thuế'), ('taxes_id', 'thuế')]:
            if key in line:
                fields.append(f'{label} {line[key]}')
        descriptions.append(' · '.join(filter(None, fields)))
    return '\n'.join(descriptions)


def patch_lines(old, payload, incoming, params, context, pending):
    """Keep IDs, request history and incomplete lookups out of Gateway data."""
    revision = old.get('version')
    expected = params.get('expected_revision', revision)
    if expected != revision:
        raise ValueError('Nháp đã thay đổi. Hãy xem lại trước khi sửa.')
    request_id = getattr(context, 'request_id', None) or params.get('request_id')
    history = list(old.get('line_requests', []))
    if request_id and request_id in history:
        raise ValueError('Yêu cầu này đã được lưu. Không thêm dòng lần nữa.')
    lines = payload.get('lines', [])
    ids = list(old.get('line_ids', []))
    if not ids:
        ids = [uuid.uuid4().hex for _ in lines]
    if len(ids) != len(lines) or len(set(ids)) != len(ids):
        raise ValueError('Danh sách dòng đã thay đổi. Hãy kiểm tra lại nháp.')
    changes = {key: params[arg] for arg, key in [('revise_quantity', 'quantity'), ('revise_price', 'price_unit')]
               if params.get(arg) is not None}
    operation = params.get('line_operation') or ('edit' if changes else 'append')
    text = fold_vi(getattr(context, 'user_text', ''))
    replace = re.match(r'^thay (?:the )?(?:toan bo|tat ca)\b', text)
    if operation == 'replace_all' and (not replace or not incoming or pending):
        raise ValueError('Cần yêu cầu thay toàn bộ và xác định đủ các dòng mới.')
    if operation in ('edit', 'remove'):
        target = params.get('line_id')
        if 'line_number' in params:
            number = params['line_number']
            if type(number) is not int or not 1 <= number <= len(ids) or revision is None or 'expected_revision' not in params:
                raise ValueError('Hãy kiểm tra lại số dòng và phiên bản nháp.')
            target = ids[number - 1]
        if target is None and len(ids) == 1:
            target = ids[0]
        if target not in ids:
            raise ValueError('Bạn muốn sửa dòng số mấy?\n' + describe(lines))
        index = ids.index(target)
        if pending or (operation == 'remove' and (incoming or changes)):
            raise ValueError('Hãy chọn một thao tác cho dòng cần sửa.')
        if operation == 'remove':
            lines.pop(index)
            ids.pop(index)
        else:
            if incoming:
                if len(incoming) != 1 or incoming[0].get('product_id') != lines[index].get('product_id'):
                    raise ValueError('Cần chỉ rõ một dòng cùng sản phẩm để sửa.')
                changes.update(incoming[0])
            if not changes:
                raise ValueError('Bạn muốn sửa gì trên dòng này?')
            lines[index].update(changes)
    elif operation in ('append', 'replace_all'):
        if changes:
            raise ValueError('Hãy chỉ rõ dòng cần sửa số lượng hoặc giá.')
        if operation == 'replace_all':
            lines, ids = [], []
        lines.extend(incoming)
        ids.extend(uuid.uuid4().hex for _ in incoming)
    else:
        raise ValueError('Thao tác dòng chưa được hỗ trợ.')
    if len(lines) + len(pending) > 100:
        raise ValueError('Nháp chỉ hỗ trợ tối đa 100 dòng.')
    for line in lines:
        for key in ('quantity', 'price_unit'):
            if key in line:
                value = line[key]
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0 or (key == 'quantity' and not value):
                    raise ValueError('Hãy kiểm tra lại số lượng và đơn giá.')
    if lines or 'lines' in payload:
        payload['lines'] = lines
    if request_id:
        history.append(request_id)
    return {'line_ids': ids, 'line_requests': history, 'pending_lines': copy.deepcopy(pending)}
