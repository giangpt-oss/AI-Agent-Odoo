"""Opt-in live intent-model evaluation with isolated state and a fake Odoo boundary.

Run: python scripts/check_quote_conversation.py --live
Calls only the configured AI model. Never contacts Odoo/Telegram or creates ERP data.
"""
import argparse
import asyncio
import copy
import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.business import quote_collector, quote_optional, workflow  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.domain.gateway_context import GatewayUserContext  # noqa: E402
from app.domain.intent_schema import IntentType  # noqa: E402
from app.services.confirmation_service import ConfirmationService  # noqa: E402
from app.services.conversation_history_store import ConversationHistoryStore  # noqa: E402
from app.services.natural_pipeline import NaturalPipeline  # noqa: E402


async def evaluate(directory, min_interval=13.0, local_only=False):
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    store = ConversationHistoryStore(str(Path(directory) / 'conversation.db'))
    confirmations = ConfirmationService(Path(directory) / 'confirmations.db')
    context = GatewayUserContext(user_id=1, tenant='https://odoo.invalid', database='fixture', odoo_uid=1,
        chat_id=7, telegram_user_id=7, telegram_binding_id='fixture-binding', permissions={'sales.create'})
    calls = []

    async def gateway(ctx, method, path, data=None):
        calls.append((method, path, dict(data or {})))
        if method == 'GET' and path == 'quotations/lookup':
            kind = (data or {}).get('kind')
            if kind == 'partners':
                return {'items': [{'id': 11, 'display_name': 'Công ty Demo'}], 'exact_match_unique': True}
            if kind == 'pricelists':
                return {'items': [{'id': 33, 'display_name': 'Bảng giá Thương mại'}], 'exact_match_unique': True}
            if kind == 'payment_terms':
                return {'items': [{'id': 19, 'display_name': 'Thanh toán ngay'}], 'exact_match_unique': True}
            if kind == 'products':
                return {'items': [{'id': 22, 'display_name': 'Bao tay Demo', 'list_price': 100000}], 'exact_match_unique': True}
            return {'items': []}
        if method == 'GET' and path == 'quotations/salesperson':
            uid = (data or {}).get('selected_user_id', ctx.odoo_uid)
            return {'id': uid, 'name': 'Sale Demo', 'source': 'creator'}
        if method == 'GET' and path == 'quotations/optional-defaults':
            return {'company_id': 1, 'items': {}}
        raise AssertionError('Forbidden provider call: ' + method + ' ' + path)

    turns = [
        'Tạo báo giá mới',
        'Khách là Công ty Demo',
        'Bảng giá Thương mại',
        'Hết hạn ngày 30/12/2026',
        'Thanh toán ngay',
        'Sản phẩm Bao tay Demo',
        'Số lượng là một',
        'Đơn giá 200000 đồng',
        'Không áp dụng thuế',
        'Giao sau 10 ngày',
        'Bỏ qua',
    ]
    observations = []
    pipeline = NaturalPipeline()
    original_call = pipeline._call_gemini_raw
    model_calls = 0

    async def observed_call(prompt, response_schema=None):
        nonlocal model_calls
        model_calls += 1
        if local_only:
            raise AssertionError('Local evaluation must not depend on the AI provider')
        raw = await original_call(prompt, response_schema=response_schema)
        # This evaluation contains synthetic fixtures only; retain model evidence.
        print(json.dumps({'model_response': raw}, ensure_ascii=False), flush=True)
        return raw

    pipeline._call_gemini_raw = observed_call
    with patch.object(quote_collector, 'store', store), patch.object(workflow, 'store', store), \
         patch.object(quote_collector, 'confirmation_service', confirmations), patch.object(workflow, 'confirmation_service', confirmations), \
         patch.object(quote_collector, 'request', gateway), patch.object(workflow, 'request', gateway):
        last_request = None
        for index, text in enumerate(turns, 1):
            if last_request is not None:
                await asyncio.sleep(max(0.0, min_interval - (time.monotonic() - last_request)))
            started = time.monotonic()
            last_request = started
            session = workflow.session(context)
            optional_messages = await quote_optional.handle(text, context, session)
            if optional_messages is not None:
                intent = None
                messages = optional_messages
            else:
                intent = await pipeline.analyze_input(text, context, session)
                if intent.intent_type == IntentType.READ and intent.tool_name == 'sales.quotation.collect':
                    messages = await quote_collector.collect(intent.parameters, context)
                elif intent.tool_name == 'sales.quotation.preview' and intent.intent_type == IntentType.PREPARE_WRITE:
                    messages = await workflow.prepare(context)
                elif intent.intent_type == IntentType.READ and intent.tool_name and intent.tool_name.startswith('sales.quotation.'):
                    messages = await workflow.read(intent.tool_name, intent.parameters, context)
                else:
                    raise AssertionError(f'Turn {index} did not enter the durable quote flow: {intent.model_dump()}')
            store.append_turn(context.tenant, context.user_id, context.chat_id, context.telegram_binding_id, 'user', text, database=context.database)
            store.append_turn(context.tenant, context.user_id, context.chat_id, context.telegram_binding_id, 'assistant', '\n'.join(str(m) for m in messages), database=context.database)
            observation = {'turn': index, 'text': text,
                           'tool': 'sales.quotation.optional' if intent is None else intent.tool_name,
                           'parameters': {} if intent is None else intent.parameters,
                           'elapsed_seconds': round(time.monotonic() - started, 2), 'reply': [str(m) for m in messages]}
            observations.append(observation)
            print(json.dumps(observation, ensure_ascii=False), flush=True)
        draft = workflow.session(context)['active_draft']
        line = draft['quotation_data']['lines'][0]
        assert draft['quotation_data']['partner_id'] == 11
        assert draft['quotation_data']['pricelist_id'] == 33
        assert draft['quotation_data']['payment_term_id'] == 19
        assert draft['quotation_data']['validity_date'] == '2026-12-30'
        assert line['product_id'] == 22 and line['quantity'] == 1
        assert line['price_unit'] == 200000 and line['price_confirmed'] is True
        assert line['tax_ids'] == [] and line['customer_lead'] == 10
        pending = confirmations.list_pending_confirmations(user_id=1, chat_id=7, telegram_binding_id='fixture-binding')
        assert len(pending) == 1
        assert pending[0]['draft_id'] == draft['draft_id']
        assert pending[0]['draft_version'] == draft['version']
        assert not any('prepare-jobs' in path for _, path, _ in calls)
        assert not any('/actions' in path for _, path, _ in calls)
    return {'model': get_settings().INTENT_LLM_MODEL or get_settings().DEFAULT_LLM_MODEL,
            'passed': True, 'model_calls': model_calls, 'turns': observations, 'odoo_calls': 0, 'telegram_messages': 0, 'writes_to_odoo': 0}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Authorize calls to the configured intent model using synthetic data.')
    parser.add_argument('--local', action='store_true', help='Require the full clear-fact conversation to work without any model calls.')
    parser.add_argument('--min-interval', type=float, default=13.0, help='Minimum seconds between model turns, respecting low-RPM API quotas.')
    args = parser.parse_args()
    if not args.live and not args.local:
        parser.error('Pass --live or --local. Odoo/Telegram remain replaced.')
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
        result = asyncio.run(evaluate(directory, 0 if args.local else max(0.0, args.min_interval), args.local))
    output = Path(__file__).resolve().parents[1] / 'data' / 'quote-eval-latest.json'
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(f"PASS: 13-turn natural conversation; model calls={result['model_calls']}; bound confirmation; no Odoo writes or Telegram messages.")


if __name__ == '__main__':
    main()
