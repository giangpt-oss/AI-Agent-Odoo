"""Finish a reviewed Gateway closure in Agent; no Odoo or Telegram writes."""

import argparse
import asyncio

from app.services.confirmation_service import confirmation_service
from app.services.gateway_client import gateway_client


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--actor', required=True)
    parser.add_argument('--reason', required=True)
    parser.add_argument('--apply', action='store_true', help='Default is read-only preview.')
    args = parser.parse_args()
    conf = confirmation_service.get_confirmation(args.operation_id)
    if not conf or conf['action'] != 'sales.quotation.create':
        raise SystemExit('Không tìm thấy confirmation báo giá phù hợp.')
    remote = await gateway_client.get_action_status(
        user_id=conf['user_id'], operation_id=args.operation_id,
        telegram_user_id=conf['telegram_user_id'], chat_id=conf['chat_id'],
        telegram_binding_id=conf['telegram_binding_id'])
    print({'confirmation_id': conf['confirmation_id'], 'operation_id': args.operation_id,
           'agent_status': conf['status'], 'gateway_status': remote.get('status'), 'apply': args.apply})
    if args.apply:
        changed = confirmation_service.close_manual_unknown_quote(
            user_id=conf['user_id'], chat_id=conf['chat_id'],
            telegram_binding_id=conf['telegram_binding_id'], operation_id=args.operation_id,
            actor=args.actor, reason=args.reason, gateway_status=remote.get('status'))
        if not changed:
            raise SystemExit('Confirmation đã đổi trạng thái; cần đối soát lại.')
        print({'operation_id': args.operation_id, 'agent_status': 'manual_closed_unknown'})


if __name__ == '__main__':
    asyncio.run(main())
