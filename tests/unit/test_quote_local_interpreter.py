import time

import pytest

from app.business.quote_local import interpret, requests_new_quote


@pytest.mark.parametrize(('text', 'expected'), [
    ('Tạo báo giá mới', {'action': 'start'}),
    ('Khách là Công ty Demo', {'action': 'update', 'customer_query': 'Công ty Demo'}),
    ('sản phẩm là bao tay', {'action': 'update', 'product_query': 'bao tay'}),
    ('Số lượng là một', {'action': 'update', 'quantity': 1.0}),
    ('sử dụng giá bán đang niêm yết đi, không thuế', {'action': 'update', 'use_catalog_price': True, 'tax_ids': []}),
    ('Không thêm dòng nào nữa', {'action': 'finish_lines'}),
    ('Đơn giá 200000 đồng', {'action': 'update', 'price_unit': 200000.0, 'price_confirmed': True}),
    ('nhập là 10 ngày', {'action': 'update', 'customer_lead': 10.0}),
    ('Báo giá kiểm tra xong chưa?', {'action': 'status'}),
    ('không cần xem trước, tạo luôn đi', {'action': 'preview'}),
    ('Tôi xác nhận tạo báo giá theo bản vừa xem', {'action': 'confirm'}),
    ('hết hạn ngày 3/12/2026', {'action': 'update', 'validity_date': '2026-12-03'}),
])
def test_clear_natural_facts_without_model(text, expected):
    assert interpret(text, {'draft_type': 'quotation'}) == expected


def test_no_guesses_or_accidental_starts():
    for text in ['cách tạo báo giá', 'đừng tạo báo giá', 'không', '30 ngày', 'bao tay hay khẩu trang', 'giá khoảng 200 nghìn', 'số lượng 1 và 2']:
        assert interpret(text, {'draft_type': 'quotation'}) is None
    assert interpret('hết hạn 31/2/2026', {'draft_type': 'quotation'}) == {'action': 'invalid_date', 'name': '31/2/2026'}
    assert interpret('1', {}) is None


@pytest.mark.parametrize(('text', 'expected'), [
    ('150.000đ nhé', 150_000.0),
    ('150.000 VNĐ', 150_000.0),
    ('150.000₫', 150_000.0),
    ('150.000 ₫', 150_000.0),
    ('150k ạ', 150_000.0),
    ('cho mình giá 150 nghìn nha', 150_000.0),
    ('giá 8,5 triệu/chiếc', 8_500_000.0),
])
def test_natural_price_variants_are_unit_price_not_quantity(text, expected):
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {
            'partner_id': 1,
            'pricelist_id': 1,
            'lines': [{'product_id': 10, 'quantity': 2}],
        },
        'quotation_hints': {'product_label_1': 'Ghế nhựa'},
    }
    result = interpret(text, draft)
    assert result == {'action': 'update', 'price_unit': expected, 'price_confirmed': True}


def test_price_and_quantity_in_one_message_are_merged_without_overwriting_each_other():
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {
            'partner_id': 1,
            'pricelist_id': 1,
            'lines': [{'product_id': 10, 'quantity': 2}],
        },
        'quotation_hints': {'product_label_1': 'Ghế nhựa'},
    }
    assert interpret('150k nhé, lấy 5 cái', draft) == {
        'action': 'update', 'quantity': 5, 'price_unit': 150_000.0, 'price_confirmed': True,
    }
    assert interpret('5 cái thôi, giá 150k', draft) == {
        'action': 'update', 'quantity': 5, 'price_unit': 150_000.0, 'price_confirmed': True,
    }


def test_ambiguous_price_keeps_draft_unchanged_and_valid_quantity_can_still_be_read():
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {
            'partner_id': 1,
            'pricelist_id': 1,
            'lines': [{'product_id': 10, 'quantity': 2, 'price_unit': 100_000}],
        },
        'quotation_hints': {'product_label_1': 'Ghế nhựa'},
    }
    assert interpret('5 cái, giá 150k hay 160k?', draft) == {
        'action': 'ambiguous_price_value', 'name': '150k hay 160k', 'quantity': 5,
    }
    assert draft['quotation_data']['lines'][0]['quantity'] == 2
    assert draft['quotation_data']['lines'][0]['price_unit'] == 100_000


def test_valid_price_is_preserved_when_quantity_is_invalid():
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {
            'partner_id': 1,
            'pricelist_id': 1,
            'lines': [{'product_id': 10, 'quantity': 2}],
        },
        'quotation_hints': {'product_label_1': 'Ghế nhựa'},
    }
    assert interpret('giá 150k, số lượng 1,5', draft) == {
        'action': 'invalid_quantity', 'name': '1,5', 'price_unit': 150_000.0,
        'price_confirmed': True,
    }


@pytest.mark.parametrize('text', [
    'Đừng đổi giá', '-150.000đ', '150..000', 'khoảng 150k', 'để em xem lại',
])
def test_uncertain_or_negative_price_never_changes_a_quote(text):
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {'lines': [{'product_id': 10, 'quantity': 2, 'price_unit': 120_000}]},
        'quotation_hints': {'product_label_1': 'Ghế nhựa'},
    }
    res = interpret(text, draft)
    assert res is None or res.get('action') in ('invalid_price', 'keep_unchanged')
    assert draft['quotation_data']['lines'][0] == {
        'product_id': 10, 'quantity': 2, 'price_unit': 120_000,
    }


def test_price_choice_does_not_retarget_after_product_code_or_decimal_quantity():
    draft = {
        'draft_type': 'quotation',
        'quotation_data': {'lines': [
            {'product_id': 10, 'quantity': 2}, {'product_id': 11, 'quantity': 1},
        ]},
        'quotation_hints': {'product_label_1': 'Ghế X2', 'product_label_2': 'Ghế X200'},
    }
    assert interpret('X200 giá 8,5 triệu nhé', draft) == {
        'action': 'update', 'line_index': 2, 'line_index_explicit': True,
        'price_unit': 8_500_000.0, 'price_confirmed': True,
    }
    assert interpret('5 cái, giá 150k hay 160k?', draft) == {
        'action': 'ambiguous_price_value', 'name': '150k hay 160k', 'quantity': 5,
    }
    assert interpret('giá 150k, số lượng 1,5', draft) == {
        'action': 'invalid_quantity', 'name': '1,5', 'price_unit': 150_000.0,
        'price_confirmed': True,
    }


@pytest.mark.parametrize('suffix', ['', '\nSố lượng:'])
def test_fallback_keeps_customer_product_and_order_facts_when_quantity_is_missing(suffix):
    from app.business.quote_fallback import extract

    customer = 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bình Phước'
    text = '\n'.join((customer, 'Mặc định', '23/12/2026', '30 ngày', 'Ghế nhựa')) + suffix
    facts = extract(text, {
        'draft_type': 'quotation', 'quotation_data': {'lines': []}, 'quotation_hints': {},
    }, {})
    assert facts['customer_query'] == customer
    assert facts['pricelist_query'] == 'Mặc định'
    assert facts['validity_date'] == '2026-12-23'
    assert facts['payment_term_query'] == '30 ngày'
    assert facts['line_updates'] == [{'line_index': 1, 'product_query': 'Ghế nhựa'}]


@pytest.mark.parametrize('text', [
    'Tạo giúp mình một báo giá', 'Lên báo giá cho An Phát',
    'Lập giúp em báo giá', 'Soạn cho mình báo giá',
    'Tao giup minh mot bao gia',
])
def test_natural_creation_intent(text):
    assert requests_new_quote(text)


@pytest.mark.parametrize('text', [
    'Tìm báo giá của An Phát', 'Cách tạo báo giá thế nào?',
    'Đừng tạo báo giá', 'Không muốn lập báo giá',
])
def test_non_creation_intent(text):
    assert not requests_new_quote(text)


def test_selection_scoped_and_quantity_unambiguous():
    draft = {'draft_type': 'quotation', 'quotation_hints': {'selection': {'ids': [11, 12], 'at': time.time()}}}
    # Explicit Odoo ID is allowed when present in the active selection list.
    assert interpret('Chọn khách hàng ID 11', draft) == {'action': 'update', 'selected_id': 11}
    # Bare numbers are strictly displayed ordinals (1..N), never internal Odoo IDs.
    assert interpret('1', draft) == {'action': 'update', 'selected_id': 11}
    assert interpret('2', draft) == {'action': 'update', 'selected_id': 12}
    assert interpret('11', draft) == {'action': 'invalid_selection'}
    assert interpret('99', draft) == {'action': 'invalid_selection'}
    # Expired selection rejects both ordinal and explicit ID.
    draft['quotation_hints']['selection']['at'] = time.time() - 1900
    assert interpret('1', draft) is None
    assert interpret('11', draft) is None
    assert interpret('Chọn khách hàng ID 11', draft) == {'action': 'invalid_selection'}
    # When internal ID collides with ordinal (e.g. item 1 has id=2, item 2 has id=1), ordinal wins!
    colliding = {'draft_type': 'quotation', 'quotation_hints': {'selection': {'ids': [2, 1], 'at': time.time()}}}
    assert interpret('1', colliding) == {'action': 'update', 'selected_id': 2}
    assert interpret('2', colliding) == {'action': 'update', 'selected_id': 1}
    assert interpret('1', {'draft_type': 'quotation', 'quotation_data': {'partner_id': 11, 'lines': [{'product_id': 22}]}}) == {'action': 'update', 'quantity': 1.0}


def test_names_resolve_only_from_current_candidates_and_actual_question():
    draft = {'draft_type': 'quotation', 'quotation_hints': {'selection': {'kind': 'partners', 'ids': [11], 'at': time.time()}}}
    session = {'last_read': {'business_candidates_partners': {'data': {'items': [{'id': 11, 'display_name': 'Công ty Demo'}]}}}}
    assert interpret('chọn Công ty Demo', draft, session) == {'action': 'update', 'selected_id': 11}
    session['last_read']['business_candidates_partners']['data']['items'].append({'id': 11, 'display_name': 'Công ty Demo'})
    assert interpret('chọn Công ty Demo', draft, session) is None
    question = {'history': [{'role': 'assistant', 'content': 'Cần bổ sung: tên khách hàng; tên sản phẩm và số lượng.'}]}
    assert interpret('nguyễn văn a', {'draft_type': 'quotation'}, question) == {'action': 'update', 'customer_query': 'nguyễn văn a'}
    assert interpret('nguyễn văn a', {'draft_type': 'quotation'}, {}) is None
    assert interpret('không', {'draft_type': 'quotation'}, question) is None


def test_explicit_multiple_facts_preserve_all_values_and_reject_conflicts():
    draft = {'draft_type': 'quotation'}
    assert interpret('Đơn giá 1, xác nhận không thuế', draft) == {'action': 'update', 'price_unit': 1.0, 'price_confirmed': True, 'tax_ids': []}
    assert interpret('sản phẩm là Bao tay, số lượng 2', draft) == {'action': 'update', 'product_query': 'Bao tay', 'quantity': 2.0}
    assert interpret('số lượng 1, số lượng 2', draft) is None
    assert interpret('không thuế, hủy báo giá', draft) is None
