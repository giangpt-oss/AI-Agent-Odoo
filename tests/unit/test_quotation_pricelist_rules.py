"""Regression tests for quotation pricelist, quantity, price-per-line, cancel, and pagination rules."""
import time
from types import SimpleNamespace

import pytest

from app.business import quote_collector as collector, quote_fallback, quote_local, quote_schema, workflow
from app.business.quote_schema import QuoteLineFacts
from app.services.conversation_history_store import conversation_history_store as store


def _ctx(user_id=10, chat_id=100, tenant='https://test.odoo.com', db='test_db'):
    return SimpleNamespace(
        user_id=user_id,
        chat_id=chat_id,
        telegram_user_id=user_id,
        telegram_binding_id='bind-pricelist-test',
        tenant=tenant,
        database=db,
        odoo_uid=19,
        owner_key=f'u:{user_id}',
        timezone='Asia/Ho_Chi_Minh',
        has_permission=lambda perm: perm in {'sales.create', 'sales.read'},
    )


def _setup_session(ctx, draft, candidates=None, history=None):
    store.clear_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)
    store.set_active_draft(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, draft, database=ctx.database)
    if candidates:
        for key, value in candidates.items():
            store.set_last_read_data(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, key, value, database=ctx.database)
    return {'history': history or [], 'last_read': candidates or {}}


# ---------------------------------------------------------------------------
# P0 · Quantity parsing (positive integer only, Vietnamese thousands '.')
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('raw,expected', [
    ('1.000', 1000),
    ('2.500', 2500),
    ('10.000.000', 10000000),
    ('1', 1),
    ('10', 10),
    (5, 5),
    (2.0, 2),
    ('một', 1),
    ('hai', 2),
    ('mười', 10),
])
def test_quantity_parser_accepts_positive_integers_and_vn_thousands(raw, expected):
    assert quote_schema.parse_positive_int_quantity(raw) == expected


@pytest.mark.parametrize('raw', ['1,5', '1.5', '2,5', '0', '-5', '-1', 0, -3, 1.5, True, False, 'abc', '1.00,5'])
def test_quantity_parser_rejects_decimals_zero_negative_and_invalid(raw):
    assert quote_schema.parse_positive_int_quantity(raw) is None


def test_schema_rejects_fractional_quantity_even_from_llm():
    with pytest.raises(Exception):
        QuoteLineFacts(product_query='Ghế nhựa', quantity=1.5)
    with pytest.raises(Exception):
        QuoteLineFacts(product_query='Ghế nhựa', quantity=0)
    with pytest.raises(Exception):
        QuoteLineFacts(product_query='Ghế nhựa', quantity=-2)
    ok = QuoteLineFacts(product_query='X200', quantity=1000)
    assert ok.quantity == 1000


def test_local_interpret_thousands_and_rejects_decimal_and_preserves_x200():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q1',
        'version': 1,
        'quotation_data': {'partner_id': 1, 'pricelist_id': 1, 'lines': [{'product_id': 10}]},
        'quotation_hints': {'product_query_1': 'X200'},
    }
    assert quote_local.interpret('1.000', draft)['quantity'] == 1000
    assert quote_local.interpret('2.500', draft)['quantity'] == 2500
    assert quote_local.interpret('số lượng 1.000', draft)['quantity'] == 1000
    assert quote_local.interpret('số lượng 1,5', draft)['action'] == 'invalid_quantity'
    assert quote_local.interpret('số lượng 0', draft)['action'] == 'invalid_quantity'
    assert quote_local.interpret('số lượng -3', draft)['action'] == 'invalid_quantity'
    # Product code X200 must never be parsed as quantity 200
    res = quote_local.interpret('sản phẩm X200 số lượng 5', draft)
    assert res['product_query'] == 'X200'
    assert res['quantity'] == 5


def test_fallback_multiline_keeps_valid_lines_and_flags_bad_quantity():
    draft = {'draft_type': 'quotation', 'quotation_data': {'lines': []}, 'quotation_hints': {}}
    text = "Khách hàng: ABC\nGhế nhựa: 1,5\nBàn gỗ: 2.500"
    facts = quote_fallback.extract(text, draft, {})
    assert facts is not None
    # Valid line kept as 2500, invalid line NOT silently saved as 1.5 or 1
    lines = facts.get('line_updates') or []
    assert any(l.get('quantity') == 2500 for l in lines)
    assert not any(l.get('quantity') in (1.5, 1) for l in lines)
    assert facts.get('invalid_quantities')


# ---------------------------------------------------------------------------
# P1 · Cancel during pricelist selection
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('phrase', ['hủy', 'huỷ', 'dừng lại', 'hủy báo giá', 'huỷ báo giá', 'dừng'])
def test_cancel_commands_beat_pricelist_reply(phrase):
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_cancel',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'lines': [{'product_id': 22, 'quantity': 10}]},
        'quotation_hints': {
            'pricelist_lookup_pending': True,
            'selection': {'kind': 'pricelists', 'line_index': 1, 'ids': [1, 2, 3], 'at': time.time()},
        },
    }
    res = quote_local.interpret(phrase, draft, {'history': [{'role': 'assistant', 'content': 'Bạn muốn dùng bảng giá nào?'}]})
    assert res == {'action': 'cancel'}, f'Expected cancel for {phrase!r}, got {res!r}'


# ---------------------------------------------------------------------------
# P0 · Ordinal-only selection (4 items -> "chọn 9" rejected even if ID 9 exists!)
# ---------------------------------------------------------------------------

def test_ordinal_selection_rejects_internal_id_outside_displayed_range():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_ord',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'lines': [{'product_id': 22, 'quantity': 10}]},
        'quotation_hints': {
            'selection': {
                'kind': 'pricelists',
                'line_index': 1,
                'ids': [1, 2, 3, 9],
                'at': time.time(),
            },
        },
    }
    session = {
        'last_read': {
            'business_candidates_pricelists': {
                'kind': 'pricelists',
                'data': {
                    'items': [
                        {'id': 1, 'name': 'Mặc định', 'display_name': 'Mặc định (VND)'},
                        {'id': 2, 'name': 'Bệnh viện', 'display_name': 'Bệnh viện (VND)'},
                        {'id': 3, 'name': 'Thương mại', 'display_name': 'Thương mại (VND)'},
                        {'id': 9, 'name': 'VIP', 'display_name': 'VIP (VND)'},
                    ],
                },
            },
        },
    }
    # Item 4 has internal ID 9; "chọn 9" and bare "9" must be rejected as out-of-range ordinal!
    for bad in ('chọn 9', '9', 'số 9', 'chọn 0', '5'):
        res = quote_local.interpret(bad, draft, session)
        assert res is not None and res.get('action') == 'invalid_selection', f'Expected invalid_selection for {bad!r}, got {res!r}'
    # Selecting ordinal 4 picks item with internal ID 9
    assert quote_local.interpret('chọn 4', draft, session) == {'action': 'update', 'selected_id': 9}
    assert quote_local.interpret('4', draft, session) == {'action': 'update', 'selected_id': 9}


# ---------------------------------------------------------------------------
# P0 · Pricelist switching vs same pricelist vs first selection
# ---------------------------------------------------------------------------

def test_save_reference_reselect_same_pricelist_keeps_manual_price_and_switch_clears_all():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_switch',
        'version': 1,
        'quotation_data': {
            'partner_id': 11,
            'pricelist_id': 1,
            'lines': [
                {'product_id': 101, 'quantity': 2, 'price_unit': 8_000_000, 'price_confirmed': True},
                {'product_id': 102, 'quantity': 1},
            ],
        },
        'quotation_hints': {'pricelist_label': 'Mặc định (VND)'},
    }
    # Re-selecting the SAME pricelist (id=1) must preserve manual price
    collector.save_reference(draft, 'pricelists', 1, {'id': 1, 'display_name': 'Mặc định (VND)'})
    assert draft['quotation_data']['lines'][0]['price_unit'] == 8_000_000
    assert draft['quotation_data']['lines'][0]['price_confirmed'] is True
    assert not draft['quotation_hints'].get('manual_prices_replaced')

    # Switching to a DIFFERENT pricelist (id=2) must clear ALL manual prices and record replacement notice
    collector.save_reference(draft, 'pricelists', 1, {'id': 2, 'display_name': 'Thương mại (VND)'})
    assert draft['quotation_data']['pricelist_id'] == 2
    assert 'price_unit' not in draft['quotation_data']['lines'][0]
    assert 'price_confirmed' not in draft['quotation_data']['lines'][0]
    assert draft['quotation_hints'].get('manual_prices_replaced') is True


def test_first_pricelist_selection_keeps_manual_price():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_first',
        'version': 1,
        'quotation_data': {
            'partner_id': 11,
            'lines': [
                {'product_id': 101, 'quantity': 10, 'price_unit': 150_000, 'price_confirmed': True},
            ],
        },
        'quotation_hints': {},
    }
    collector.save_reference(draft, 'pricelists', 1, {'id': 1, 'display_name': 'Mặc định (VND)'})
    assert draft['quotation_data']['pricelist_id'] == 1
    assert draft['quotation_data']['lines'][0]['price_unit'] == 150_000
    assert not draft['quotation_hints'].get('manual_prices_replaced')


# ---------------------------------------------------------------------------
# P0 · Pricelist mandatory even if only 1 pricelist returned on unprompted ask
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_ask_pricelist_never_auto_selects_even_with_single_option(monkeypatch):
    ctx = _ctx()
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_single_pl',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'company_id': 1, 'lines': [{'product_id': 22, 'quantity': 10}]},
        'quotation_hints': {'partner_label': 'ABC'},
    }
    _setup_session(ctx, draft)

    async def fake_request(_ctx, method, path, params=None):
        assert path == 'quotations/lookup' and params['kind'] == 'pricelists'
        return {
            'kind': 'pricelists',
            'company_id': 1,
            'items': [{'id': 1, 'name': 'Default', 'display_name': 'Default (VND)'}],
            'has_more': False,
            'offset': 0,
            'limit': 10,
            'total_candidates': 1,
        }

    monkeypatch.setattr(collector, 'request', fake_request)
    msg = await collector.ask_pricelist(ctx, draft)
    assert '1. Default (VND)' in msg
    saved = store.get_session(ctx.tenant, ctx.user_id, ctx.chat_id, ctx.telegram_binding_id, database=ctx.database)['active_draft']
    assert not saved['quotation_data'].get('pricelist_id')
    assert saved['quotation_hints']['selection']['kind'] == 'pricelists'
    assert saved['quotation_hints']['selection']['ids'] == [1]


# ---------------------------------------------------------------------------
# P0 · Pagination hint + "xem tiếp" command
# ---------------------------------------------------------------------------

def test_pagination_commands_recognized_when_selection_has_more():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_page',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'lines': [{'product_id': 22, 'quantity': 10}]},
        'quotation_hints': {
            'selection': {
                'kind': 'pricelists',
                'line_index': 1,
                'ids': list(range(1, 11)),
                'offset': 0,
                'limit': 10,
                'has_more': True,
                'at': time.time(),
            },
        },
    }
    assert quote_local.interpret('xem tiếp', draft) == {'action': 'next_page'}
    assert quote_local.interpret('trang sau', draft) == {'action': 'next_page'}
    assert quote_local.interpret('trang trước', draft) == {'action': 'prev_page'}


# ---------------------------------------------------------------------------
# P0 · Changing pricelist via manual phrase + manual unit price combo
# ---------------------------------------------------------------------------

def test_local_interpret_pricelist_and_manual_price_together():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_combo',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'lines': [{'product_id': 22, 'quantity': 10}]},
        'quotation_hints': {
            'product_query_1': 'ghế nhựa',
            'product_label_1': 'Ghế nhựa',
            'selection': {'kind': 'pricelists', 'line_index': 1, 'ids': [1, 2], 'at': time.time()},
        },
    }
    res = quote_local.interpret('Chọn Mặc định, đơn giá ghế nhựa 150.000đ', draft)
    assert res is not None
    assert res.get('action') == 'update'
    assert res.get('pricelist_query', '').casefold() == 'mặc định'
    assert res.get('price_unit') == 150_000
    assert res.get('price_confirmed') is True


def test_local_interpret_unit_price_vietnamese_million():
    draft = {
        'draft_type': 'quotation',
        'draft_id': 'q_million',
        'version': 1,
        'quotation_data': {'partner_id': 11, 'pricelist_id': 1, 'lines': [{'product_id': 101, 'quantity': 2}]},
        'quotation_hints': {'product_query_1': 'X200', 'product_label_1': 'X200'},
    }
    res = quote_local.interpret('đơn giá X200 8 triệu', draft)
    assert res is not None
    assert res.get('price_unit') == 8_000_000
    assert res.get('price_confirmed') is True
