"""Read-only session summary for a known quotation customer; no secrets printed."""
import json
import os
import sqlite3
import asyncio
from pathlib import Path

path = Path(os.environ.get('AGENT_DATA_DIR') or '/app/data') / 'conversation_context.db'
uri = 'file:' + str(path) + '?mode=ro'
with sqlite3.connect(uri, uri=True) as db:
    rows = db.execute('SELECT user_id, chat_id, database, tenant, binding_id, active_draft_json, history_json, last_read_json FROM conversation_sessions ORDER BY updated_at DESC LIMIT 200').fetchall()
    for user_id, chat_id, database, tenant, binding_id, draft_json, history_json, last_read_json in rows:
        draft = json.loads(draft_json or '{}')
        hints = draft.get('quotation_hints') or {}
        customer = str(hints.get('customer_query') or '')
        if 'TPHCM' not in customer and 'B\u1ec7nh vi\u1ec7n' not in customer:
            continue
        payload = draft.get('quotation_data') or {}
        history = json.loads(history_json or '[]')
        last_assistant = next((str(item.get('content') or '') for item in reversed(history)
                               if item.get('role') == 'assistant'), '')
        print('user', user_id, 'chat', chat_id, 'database', database,
              'company', payload.get('company_id'), 'partner_id', payload.get('partner_id'),
              'pricelist_id', payload.get('pricelist_id'),
              'pricelist_query', repr(hints.get('pricelist_query')),
              'lookup_pending', hints.get('pricelist_lookup_pending'),
              'product_queries', [(key, value) for key, value in hints.items() if key.startswith('product_query_')],
              'line_count', len(payload.get('lines') or []),
              'line_shapes', [{'product_id': line.get('product_id'), 'quantity': line.get('quantity'),
                               'keys': sorted(line)} for line in payload.get('lines') or []],
              'selection_kind', (hints.get('selection') or {}).get('kind'),
              'last_assistant_mentions_pricelist', 'b\u1ea3ng gi\u00e1' in last_assistant.casefold())
        reads = json.loads(last_read_json or '{}')
        from app.business.quote_local import interpret
        proposal = interpret('b\u1ec7nh vi\u1ec7n', draft, {'history': history, 'last_read': reads})
        print('deployed_local_action', proposal.get('action') if proposal else None,
              'deployed_local_query', repr(proposal.get('pricelist_query')) if proposal else None)
        print('candidate_kinds', [(key, value.get('kind'), len((value.get('data') or {}).get('items') or [])) for key, value in reads.items()
              if key.startswith('business_candidates_') and isinstance(value, dict)])
        for item in history[-16:]:
            content = str(item.get('content') or '')
            if any(token in content.casefold() for token in ('b\u1ec7nh vi\u1ec7n', 'b\u1ea3ng gi\u00e1', 'kh\u00f4ng t\u00ecm th\u1ea5y')):
                print('turn', item.get('role'), repr(content[:180]))
        from app.domain.gateway_context import GatewayUserContext
        from app.business.quote_collector import lookup_reference
        context = GatewayUserContext(user_id=user_id, tenant=tenant, database=database,
            odoo_uid=29, chat_id=chat_id, telegram_user_id=chat_id,
            telegram_binding_id=binding_id, permissions={'sales.create'})
        for label, query in [('short', 'b\u1ec7nh vi\u1ec7n'),
                             ('full', 'Gi\u00e1 cho KH b\u1ec7nh vi\u1ec7n (VND)')]:
            result = asyncio.run(lookup_reference(context, 'pricelists', query, payload))
            print('gateway_path', label, 'status', result.get('status'),
                  'ids', [item['id'] for item in result.get('items') or []],
                  'unique', result.get('unique_query_match'))
