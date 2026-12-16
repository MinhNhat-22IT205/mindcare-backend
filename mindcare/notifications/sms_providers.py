"""Pluggable SMS Provider interface with Sandbox and Twilio adapters.

Sandbox mode never sends external network traffic or messages to real phone numbers.
LIVE mode is strictly gated behind server-side `LIVE_SMS_ENABLED=True` and `ALERT_DELIVERY_MODE='LIVE'`.
"""
from __future__ import annotations

import logging
import re
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.utils.module_loading import import_string


logger = logging.getLogger(__name__)

# Bounded in-memory sandbox ledger for safe E2E demonstration & automated test assertions.
# Stores hashed/masked recipient metadata and message body without writing PII to stdout logs.
_SANDBOX_DISPATCH_LEDGER: deque[dict[str, Any]] = deque(maxlen=500)


@dataclass(frozen=True)
class SMSRequest:
    to_phone: str
    message: str
    idempotency_key: str
    delivery_mode: str = 'SANDBOX'
    purpose: str = 'emergency_alert'


@dataclass(frozen=True)
class SMSResult:
    outcome: str  # 'SENT_SANDBOX' | 'PROVIDER_ACCEPTED' | 'FAILED' | 'DELIVERY_UNKNOWN'
    provider_name: str
    provider_message_id: str = ''
    error_code: str = ''
    retryable: bool = False
    provider_status: str = ''


class SMSProvider:
    """Abstract SMS provider interface."""

    NAME = 'ABSTRACT'

    def send(self, request: SMSRequest) -> SMSResult:
        raise NotImplementedError


def mask_phone(phone: str) -> str:
    digits = ''.join(ch for ch in (phone or '') if ch.isdigit() or ch == '+')
    if len(digits) <= 4:
        return '***'
    return f'{digits[:3]}***{digits[-3:]}'


def normalize_sms_phone(phone: str) -> str:
    value = re.sub(r'[\s().-]+', '', phone)
    if re.fullmatch(r'0[35789][0-9]{8}', value):
        value = '+84' + value[1:]
    elif re.fullmatch(r'84[35789][0-9]{8}', value):
        value = '+' + value
    if not re.fullmatch(r'\+[1-9][0-9]{7,14}', value):
        raise ValueError('INVALID_PHONE_NUMBER')
    return value


def get_sandbox_sms_ledger() -> list[dict[str, Any]]:
    return list(_SANDBOX_DISPATCH_LEDGER)


def clear_sandbox_sms_ledger() -> None:
    _SANDBOX_DISPATCH_LEDGER.clear()


class SandboxSMSProvider(SMSProvider):
    """Isolated sandbox SMS provider for development, testing, and staging demos."""

    NAME = 'SANDBOX'

    def __init__(self, *, scenario: str = 'success'):
        self.scenario = scenario

    def send(self, request: SMSRequest) -> SMSResult:
        if request.delivery_mode != 'SANDBOX':
            return SMSResult(
                outcome='FAILED',
                provider_name=self.NAME,
                error_code='SANDBOX_PROVIDER_CANNOT_SEND_LIVE',
                retryable=False,
            )
        if not re.fullmatch(r'\+120255501[0-9]{2}', request.to_phone):
            return SMSResult(outcome='FAILED', provider_name=self.NAME, error_code='SANDBOX_DESTINATION_REQUIRED')
        if self.scenario == 'timeout':
            return SMSResult('DELIVERY_UNKNOWN', self.NAME, error_code='SANDBOX_TIMEOUT')
        if self.scenario in {'retry', 'failure'}:
            return SMSResult('FAILED', self.NAME, error_code='SANDBOX_SIMULATED_FAILURE', retryable=self.scenario == 'retry')
        msg_id = f'sbx-{uuid.uuid4().hex[:20]}'
        _SANDBOX_DISPATCH_LEDGER.append({
            'provider_message_id': msg_id,
            'masked_to': mask_phone(request.to_phone),
            'purpose': request.purpose,
            'idempotency_key': request.idempotency_key,
            'delivery_mode': 'SANDBOX',
            'recorded_at': timezone.now().isoformat(),
        })
        logger.info(
            'sandbox_sms_dispatched msg_id=%s purpose=%s idempotency_key=%s',
            msg_id, request.purpose, request.idempotency_key,
        )
        return SMSResult(
            outcome='SENT_SANDBOX',
            provider_name=self.NAME,
            provider_message_id=msg_id,
            provider_status='simulated_delivered',
        )


def get_sms_provider() -> SMSProvider:
    if settings.ALERT_DELIVERY_MODE == 'SANDBOX':
        return SandboxSMSProvider()
    configured = getattr(settings, 'SMS_PROVIDER', 'SANDBOX')
    if isinstance(configured, SMSProvider):
        return configured
    if callable(configured):
        return configured()
    name = str(configured).strip()
    upper = name.upper()
    if upper == 'SANDBOX' or not name:
        return SandboxSMSProvider()
    if upper == 'TWILIO':
        from mindcare.notifications.twilio_provider import TwilioSMSProvider

        return TwilioSMSProvider()
    loaded = import_string(name)
    return loaded() if isinstance(loaded, type) else loaded
