"""Stress tests for messy real-world Vietnamese quotation inputs (casing, missing/extra chars, synonyms, internal commas)."""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from app.business import quote_collector
from app.business.quote_fallback import extract
from app.business.quote_local import _extract_payment_term_phrase, interpret
from app.domain.gateway_context import GatewayUserContext
from app.services.natural_pipeline import NaturalPipeline


ACTIVE_EMPTY_QUOTE = {
    'draft_type': 'quotation',
    'draft_id': 'quote_test_1',
    'version': 1,
    'quotation_data': {'lines': []},
    'quotation_hints': {},
}


@pytest.mark.parametrize(
    'text,expected_customer,expected_pl_sub,expected_date,expected_pt,expected_prod_sub,expected_qty',
    [
        (
            'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường,Bảng giá KH thương mại,10/3/2027,Ngay lập tức,Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E, 8',
            'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường',
            'KH thương mại',
            '2027-03-10',
            'Thanh toán ngay',
            'SY-HR03E',
            8,
        ),
        (
            'ban bao ve cham soc suc khoe can bo tinh bac giang,truong,bg kh thuong mai,10-3-2027,ngay lap tuc,dung cu tap co ban,ngon tay model:sy-hr03e,8',
            'ban bao ve cham soc suc khoe can bo tinh bac giang,truong',
            'thuong mai',
            '2027-03-10',
            'Thanh toán ngay',
            'sy-hr03e',
            8,
        ),
        (
            'BAN BẢO VỆ CHĂM SÓC SỨC KHỎE CÁN BỘ TỈNH BẮC GIANG, TRƯỜNG | KH thương mại | 2027-03-10 | 30ngày | Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E | 8',
            'BAN BẢO VỆ CHĂM SÓC SỨC KHỎE CÁN BỘ TỈNH BẮC GIANG, TRƯỜNG',
            'KH thương mại',
            '2027-03-10',
            '30 ngày',
            'SY-HR03E',
            8,
        ),
        (
            'Ban bảo vệ chăm sóc sức khoẻ cán bộ tỉnh Bắc Giang, Trường; Bảng giá: KH thương mại; 10.3.27; cuối tháng sau; Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E; SL: 12',
            'Ban bảo vệ chăm sóc sức khoẻ cán bộ tỉnh Bắc Giang, Trường',
            'KH thương mại',
            '2027-03-10',
            'Cuối tháng kế tiếp',
            'SY-HR03E',
            12,
        ),
        (
            'ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh bắc giang trường bảng giá kh thương mại 10/3/2027 ngay lập tức dụng cụ tập cơ bàn ngón tay model sy-hr03e 8',
            'ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh bắc giang trường',
            'kh thương mại',
            '2027-03-10',
            'Thanh toán ngay',
            'sy-hr03e',
            8,
        ),
        (
            'ban bao ve cham soc suc khoe can bo tinh bac giang truong bang gia kh thuong mai 10/3/2027 ngay lap tuc dung cu tap co ban ngon tay model sy-hr03e 8',
            'ban bao ve cham soc suc khoe can bo tinh bac giang truong',
            'kh thuong mai',
            '2027-03-10',
            'Thanh toán ngay',
            'sy-hr03e',
            8,
        ),
        (
            'ban bao ve cham soc suc khoe can bo tinh bac giang truong bang gia kh thuong mai 10 3 2027 ngay lap tuc dung cu tap co ban ngon tay model sy hr03e 8',
            'ban bao ve cham soc suc khoe can bo tinh bac giang truong',
            'kh thuong mai',
            '2027-03-10',
            'Thanh toán ngay',
            'sy hr03e',
            8,
        ),
    ],
)
def test_fallback_extract_handles_comma_containing_names_and_messy_variants(
    text, expected_customer, expected_pl_sub, expected_date, expected_pt, expected_prod_sub, expected_qty
):
    facts = extract(text, ACTIVE_EMPTY_QUOTE, {})
    assert facts is not None
    assert facts.get('customer_query') == expected_customer
    assert expected_pl_sub.casefold() in (facts.get('pricelist_query') or '').casefold()
    assert facts.get('validity_date') == expected_date
    assert facts.get('payment_term_query') == expected_pt
    assert facts.get('line_updates')
    assert len(facts['line_updates']) == 1
    assert expected_prod_sub.casefold() in facts['line_updates'][0]['product_query'].casefold()
    assert facts['line_updates'][0]['quantity'] == expected_qty


def test_local_payment_term_and_date_variants():
    draft_with_line = {
        **ACTIVE_EMPTY_QUOTE,
        'quotation_data': {'lines': [{'product_id': 619, 'quantity': 8.0}]},
    }
    for raw, expected in [
        ('Ngay lập tức', 'Thanh toán ngay'),
        ('ngay lap tuc', 'Thanh toán ngay'),
        ('thanh toan ngay', 'Thanh toán ngay'),
        ('THANH TOÁN NGAY LẬP TỨC', 'Thanh toán ngay'),
        ('cuoi thang sau', 'Cuối tháng kế tiếp'),
        ('net 30', '30 ngày'),
        ('thanh toan 30ngay', '30 ngày'),
    ]:
        term, rest = _extract_payment_term_phrase(raw, draft_with_line)
        assert term == expected, f'Expected {expected!r} for {raw!r}, got {term!r}'
        assert rest == ''

    assert interpret('10-3-2027', draft_with_line, {}) == {'action': 'update', 'validity_date': '2027-03-10'}
    assert interpret('2027-03-10', draft_with_line, {}) == {'action': 'update', 'validity_date': '2027-03-10'}
    assert interpret('10.03.27', draft_with_line, {}) == {'action': 'update', 'validity_date': '2027-03-10'}


@pytest.mark.asyncio
async def test_dispatch_quote_turn_preserves_normalized_payment_term_and_spaced_names():
    pipeline = NaturalPipeline()
    raw_user = 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang,Trường,KH thương mại,10/3/2027,Ngay lập tức,Dụng cụ tập cơ bàn,ngón tay Model:SY-HR03E,8'
    llm_payload = {
        'action': 'update',
        'customer_query': 'Ban bảo vệ chăm sóc sức khỏe cán bộ tỉnh Bắc Giang, Trường',
        'pricelist_query': 'KH thương mại',
        'validity_date': '2027-03-10',
        'payment_term_query': 'Thanh toán ngay',
        'line_updates': [
            {'line_index': 1, 'product_query': 'Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E', 'quantity': 8},
        ],
    }
    pipeline._call_gemini_raw = AsyncMock(return_value=json.dumps(llm_payload, ensure_ascii=False))
    ctx = GatewayUserContext(user_id=2, tenant='t', database='d', odoo_uid=27, permissions={'sales.create'})

    res = await pipeline._dispatch_quote_turn(raw_user, ctx, {'active_draft': ACTIVE_EMPTY_QUOTE})
    assert res.tool_name == 'sales.quotation.collect'
    assert res.parameters['customer_query'] == llm_payload['customer_query']
    assert res.parameters['pricelist_query'] == 'KH thương mại'
    assert res.parameters['validity_date'] == '2027-03-10'
    assert res.parameters['payment_term_query'] == 'Thanh toán ngay'
    assert res.parameters['line_updates'][0]['product_query'] == 'Dụng cụ tập cơ bàn, ngón tay Model: SY-HR03E'
    assert res.parameters['line_updates'][0]['quantity'] == 8


@pytest.mark.asyncio
async def test_dispatch_quote_turn_keeps_contact_suffix_and_blocks_hallucinated_catalog_price():
    pipeline = NaturalPipeline()
    raw_user = 'ban bao ve cham soc suc khoe can bo tinh bac giang truong bang gia kh thuong mai 10/3/2027 ngay lap tuc dung cu tap co ban ngon tay model sy-hr03e 8'
    llm_payload = {
        'action': 'update',
        'customer_query': 'ban bao ve cham soc suc khoe can bo tinh bac giang',  # dropped 'truong'!
        'pricelist_query': 'KH thương mại',
        'validity_date': '2027-03-10',
        'payment_term_query': 'Thanh toán ngay',
        'line_updates': [
            {'line_index': 1, 'product_query': 'dung cu tap co ban ngon tay model sy-hr03e', 'quantity': 8, 'use_catalog_price': True},
        ],
    }
    pipeline._call_gemini_raw = AsyncMock(return_value=json.dumps(llm_payload, ensure_ascii=False))
    ctx = GatewayUserContext(user_id=2, tenant='t', database='d', odoo_uid=27, permissions={'sales.create'})

    res = await pipeline._dispatch_quote_turn(raw_user, ctx, {'active_draft': ACTIVE_EMPTY_QUOTE})
    assert res.tool_name == 'sales.quotation.collect'
    assert res.parameters['customer_query'] == 'ban bao ve cham soc suc khoe can bo tinh bac giang truong'
    assert res.parameters['line_updates'][0].get('use_catalog_price') is None



@pytest.mark.asyncio
async def test_lookup_reference_retries_payment_terms_when_not_exact_unique(monkeypatch):
    calls = []

    async def fake_request(_ctx, _method, _path, params):
        calls.append(params['query'])
        if params['query'] == 'Thanh toán ngay':
            return {'items': [{'id': 1, 'name': 'Thanh toán ngay'}], 'exact_match_unique': True}
        return {
            'items': [{'id': 1, 'name': 'Thanh toán ngay'}, {'id': 2, 'name': '15 ngày'}],
            'exact_match_unique': False,
        }

    monkeypatch.setattr(quote_collector, 'request', fake_request)
    ctx = GatewayUserContext(user_id=2, tenant='t', database='d', odoo_uid=27, permissions={'sales.create'})
    data = await quote_collector.lookup_reference(ctx, 'payment_terms', 'Ngay lập tức', {})
    assert data['exact_match_unique'] is True
    assert data['items'] == [{'id': 1, 'name': 'Thanh toán ngay'}]
    assert calls == ['Ngay lập tức', 'Thanh toán ngay']
