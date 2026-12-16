"""Send one synthetic prompt through the configured adapter; no database writes."""
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from mindcare.chat_contract import format_messages, parse_result
from mindcare.services.chat import active_prompt_version
from mindcare.services.configuration import get_configured_callable


class Command(BaseCommand):
    help = 'Check the configured ESConv endpoint with one synthetic message (no retries).'
    requires_system_checks = []

    def handle(self, *args, **options):
        version = active_prompt_version()
        payload = {
            'messages': format_messages('Mình hơi căng thẳng vì bài tập.', True, prompt_version=version),
            'prompt_version': version,
        }
        try:
            reply = get_configured_callable('MINDCARE_CHAT_RESPONDER')(payload)
            result = parse_result(reply, settings.MINDCARE_CHAT_MAX_OUTPUT_CHARS)
        except Exception as exc:
            from mindcare.chat_contract import SPACE_ERROR_CODES
            code = getattr(exc, 'code', None)
            if code not in SPACE_ERROR_CODES:
                code = 'MODEL_TIMEOUT' if isinstance(exc, TimeoutError) else 'MODEL_UNAVAILABLE'
            status = getattr(exc, 'status_code', None)
            detail = f' (HTTP {status})' if isinstance(status, int) else ''
            raise CommandError(f'ESConv check failed: {code}{detail}. Check endpoint configuration and provider logs.') from None
        self.stdout.write(self.style.SUCCESS(
            f"ESConv OK: stage={result['stage']} strategy={result['strategy']} "
            f"response_chars={len(result['response'])}"))
