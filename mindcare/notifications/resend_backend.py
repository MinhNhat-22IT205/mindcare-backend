"""Django email backend that sends through the Resend HTTPS API.

Draft prepared 2026-12-16 for MindCare (Render Free blocks outbound SMTP).
Intended home in the repo: mindcare/notifications/resend_backend.py
Stdlib only, matching the existing integrations (urllib, no new dependency).
"""
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend


class ResendEmailBackend(BaseEmailBackend):
    api_url = 'https://api.resend.com/emails'

    def send_messages(self, email_messages):
        sent = 0
        for message in email_messages:
            try:
                self._send(message)
            except Exception:
                if not self.fail_silently:
                    raise
            else:
                sent += 1
        return sent

    def _send(self, message):
        api_key = getattr(settings, 'RESEND_API_KEY', '').strip()
        if not api_key:
            raise RuntimeError('RESEND_API_KEY is not configured')
        if not message.to:
            raise ValueError('Email message has no recipients')

        payload = {
            'from': message.from_email,
            'to': list(message.to),
            'subject': message.subject,
            'text': message.body,
        }
        if message.cc:
            payload['cc'] = list(message.cc)
        if message.bcc:
            payload['bcc'] = list(message.bcc)
        if message.reply_to:
            payload['reply_to'] = list(message.reply_to)
        for content, mimetype in getattr(message, 'alternatives', []):
            if mimetype == 'text/html':
                payload['html'] = content
                break

        request = Request(
            self.api_url,
            data=json.dumps(payload).encode('utf-8'),
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json',
            },
            method='POST',
        )
        timeout = float(getattr(settings, 'EMAIL_TIMEOUT', 10) or 10)
        try:
            with urlopen(request, timeout=timeout) as response:
                status = response.status
                response.read()
        except HTTPError as error:
            # Status only: never surface the provider body (may echo recipients).
            raise RuntimeError(f'Resend API returned HTTP {error.code}') from None
        except URLError as error:
            raise RuntimeError(f'Resend API unreachable: {error.reason}') from None
        if status not in (200, 201):
            raise RuntimeError(f'Resend API returned HTTP {status}')
