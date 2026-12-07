"""Probe quotation extraction without logging credentials or customer data."""
import asyncio
import json
import re

from app.business.quote_schema import QuoteTurn
from app.core.config import get_settings
from app.services.natural_pipeline import NaturalPipeline


async def main():
    pipeline = NaturalPipeline()
    for label, schema in [('quote_schema', QuoteTurn.model_json_schema()), ('json_only', None)]:
        try:
            response = await pipeline._call_gemini_raw(
                'Tạo báo giá cho Khách Thử, 2 Bút Thử Nghiệm.', response_schema=schema)
            if schema:
                parsed = QuoteTurn.model_validate_json(response)
                valid = parsed.action in ('start', 'update', 'preview')
            else:
                valid = isinstance(json.loads(response), dict)
            print(f'{label}: ok, valid={valid}')
        except Exception as exc:
            message = str(exc).lower()
            clues = {word: word in message for word in (
                'schema', 'invalid_argument', 'model', 'quota', 'required',
                'additionalproperties', 'format', 'thinking', 'not found',
                'api key not valid', 'api key', 'unsupported', 'not supported',
                'permission', 'invalid json payload', 'response_mime_type',
                'response_json_schema', 'billing', 'project', 'expired')}
            key = get_settings().GEMINI_API_KEY or ''
            safe = message.replace(key.lower(), '[redacted]') if key else message
            safe = re.sub(r'[a-z0-9._-]{30,}', '[redacted]', safe)
            print(f'{label}: {type(exc).__name__}, code={getattr(exc, "code", None)}, clues={clues}, detail={safe[:350]}')


if __name__ == '__main__':
    asyncio.run(main())
