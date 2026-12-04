import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from app.services.confirmation_service import ConfirmationService


def test_uncertain_create_survives_new_draft_and_blocks_matching_confirmation(tmp_path):
    service = ConfirmationService(tmp_path / 'confirmations.db')
    base = {'partner_id': 135626, 'validity_date': '2026-12-23',
            'pricelist_id': 2, 'lines': [{'product_id': 1276, 'quantity': 2}]}
    def preview(draft_id, args):
        return service.create_confirmation(user_id=1, chat_id=7, telegram_binding_id='bound',
            action='sales.quotation.create', arguments=args, preview_text='Báo giá',
            draft_id=draft_id, draft_version=1, telegram_user_id=7)[0]

    old = preview('old', base)
    with sqlite3.connect(service.db_path) as db:
        db.execute("UPDATE pending_confirmations SET status='unknown_result' WHERE confirmation_id=?", (old,))
    uncertain = service.unresolved_quote_confirmations(user_id=1, chat_id=7, telegram_binding_id='bound')
    assert len(uncertain) == 1 and uncertain[0]['confirmation_id'] == old
    assert json.loads(uncertain[0]['arguments_json']) == base

    duplicate = preview('new', {**base, 'lines': [{'product_id': 1276, 'quantity': 3}]})
    ok, message, _ = service.claim_and_validate(duplicate, user_id=1, chat_id=7,
        telegram_binding_id='bound', telegram_user_id=7)
    assert not ok and uncertain[0]['operation_id'] in message
    assert service.get_confirmation(duplicate)['status'] == 'pending'

    distinct = preview('other', {**base, 'partner_id': 42})
    ok, _, claim = service.claim_and_validate(distinct, user_id=1, chat_id=7,
        telegram_binding_id='bound', telegram_user_id=7)
    assert ok and claim['draft_id'] == 'other'
    assert service.get_confirmation(old)['status'] == 'unknown_result'


def test_old_unknown_operation_stops_automatic_polling_without_losing_record(tmp_path):
    service = ConfirmationService(tmp_path / 'confirmations.db')
    cid, _ = service.create_confirmation(user_id=1, chat_id=7, telegram_binding_id='bound',
        action='sales.quotation.create', arguments={'partner_id': 1},
        preview_text='Quote', draft_id='old', draft_version=1, telegram_user_id=7)
    with sqlite3.connect(service.db_path) as db:
        db.execute('UPDATE pending_confirmations SET status=?, created_at=? WHERE confirmation_id=?',
            ('unknown_result', (datetime.now(UTC) - timedelta(minutes=11)).isoformat(), cid))
    assert service.get_expired_confirmations_to_reconcile() == []
    assert service.get_confirmation(cid)['status'] == 'unknown_result'


def test_manual_closure_releases_only_reviewed_operation(tmp_path):
    service = ConfirmationService(tmp_path / 'confirmations.db')
    args = {'partner_id': 135626, 'validity_date': '2026-12-23',
            'lines': [{'product_id': 1276, 'quantity': 2}]}
    def make(draft):
        return service.create_confirmation(user_id=1, chat_id=7, telegram_binding_id='bound',
            action='sales.quotation.create', arguments=args, preview_text='Quote',
            draft_id=draft, draft_version=1, telegram_user_id=7)[0]
    old = make('old')
    with sqlite3.connect(service.db_path) as db:
        db.execute("UPDATE pending_confirmations SET status='unknown_result' WHERE confirmation_id=?", (old,))
    new = make('new')
    ok, _, _ = service.claim_and_validate(new, user_id=1, chat_id=7,
        telegram_binding_id='bound', telegram_user_id=7)
    assert not ok
    with pytest.raises(ValueError):
        service.close_manual_unknown_quote(user_id=1, chat_id=7, telegram_binding_id='bound',
            operation_id=service.get_confirmation(old)['operation_id'], actor='sale owner',
            reason='Manual decision after broad Odoo reconciliation.', gateway_status='unknown_result')
    assert service.close_manual_unknown_quote(user_id=1, chat_id=7, telegram_binding_id='bound',
        operation_id=service.get_confirmation(old)['operation_id'], actor='sale owner',
        reason='Manual decision after broad Odoo reconciliation.', gateway_status='manual_closed_unknown')
    assert service.get_confirmation(old)['status'] == 'manual_closed_unknown'
    assert service.unresolved_quote_confirmations(user_id=1, chat_id=7, telegram_binding_id='bound') == []
    ok, _, claim = service.claim_and_validate(new, user_id=1, chat_id=7,
        telegram_binding_id='bound', telegram_user_id=7)
    assert ok and claim['draft_id'] == 'new'
    ok, _, _ = service.claim_and_validate(old, user_id=1, chat_id=7,
        telegram_binding_id='bound', telegram_user_id=7)
    assert not ok
