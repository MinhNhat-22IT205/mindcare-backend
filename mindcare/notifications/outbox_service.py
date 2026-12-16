"""Transactional Outbox Engine, Automatic Emergency SMS Eligibility Policy, & Webhook Receiver.

Key guarantees:
- Independent processing of Moderator notifications vs Trusted Contact SMS.
- Atomic worker lease claiming (`PENDING`/`RETRY_PENDING` or expired `DISPATCHING` leases).
- Consent & contact safety revalidation immediately prior to dispatch.
- Rolling episode cooldown (`ALERT_EPISODE_COOLDOWN_SECONDS`) + unique `idempotency_key`.
- Safe handling of `DELIVERY_UNKNOWN` (no blind retries when provider acceptance is uncertain).
- HMAC-SHA256 signed webhook verification for delivery receipts.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
from smtplib import SMTPResponseException
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError, connections, transaction
from django.db.models import F, Q
from django.utils import timezone

from mindcare.api.common import consent, decrypt
from mindcare.models import (
    AlertOutbox,
    Notification,
    RiskActionLog,
    RiskCase,
    RiskEvent,
    TrustedContact,
    User,
    UserConsent,
    UserRiskState,
)
from mindcare.notifications.sms_providers import SMSRequest, get_sms_provider, mask_phone, normalize_sms_phone
from mindcare.notifications.email_alerts import (
    EMAIL_ALERT_SCOPE, contact_email_alert_scope, current_email_consent, email_alert_eligible,
    enqueue_trusted_email_alerts, safe_alert_contact,
)
from mindcare.safety_engine.schemas import RiskDecisionOutput, RuleAssessment
from mindcare.safety_engine.templates import format_emergency_sms


logger = logging.getLogger(__name__)
_trusted_email_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix='trusted-email-outbox')

MODERATOR_ROLES = ('safety_moderator', 'support')


def latest_consent_version(user: User, scope: str) -> str:
    row = UserConsent.objects.filter(user=user, scope=scope).order_by(*UserConsent.EFFECTIVE_ORDER).first()
    if row and row.action == 'grant' and (row.expires_at is None or row.expires_at > timezone.now()):
        return row.policy_version
    return ''


def is_contact_eligible_for_auto_sms(user: User, contact: TrustedContact, *, risk_type: str = '') -> tuple[bool, str]:
    """Check all mandatory Trusted Contact & Consent eligibility rules (Section 12, 13, 14)."""
    if not getattr(settings, 'TRUSTED_CONTACT_ENABLED', True) or not getattr(settings, 'TRUSTED_AUTO_ALERT_ENABLED', True):
        return False, 'FEATURE_DISABLED'
    if not contact.is_active:
        return False, 'CONTACT_INACTIVE'
    if not contact.is_safe_contact or contact.unsafe_reported_at is not None:
        return False, 'CONTACT_MARKED_UNSAFE'
    if contact.contact_type != 'phone':
        return False, 'CONTACT_NOT_SMS_CAPABLE'
    delivery_mode = getattr(settings, 'ALERT_DELIVERY_MODE', 'SANDBOX').upper()
    if delivery_mode == 'TWILIO_TRIAL':
        return False, 'TRIAL_SYNTHETIC_ONLY'
    valid_verifications = {'verified', 'sandbox_verified'} if delivery_mode == 'SANDBOX' else {'verified'}
    if contact.phone_verification_status not in valid_verifications:
        return False, 'PHONE_NOT_VERIFIED'
    if contact.recipient_acceptance_status != 'accepted':
        return False, 'RECIPIENT_NOT_ACCEPTED'
    # Do not assume family/partner is safe during domestic abuse/violence alerts unless explicitly verified safe non-abuser
    if not safe_alert_contact(contact, risk_type):
        return False, 'ABUSE_CONTEXT_RELATIONSHIP_EXCLUDED'

    # Explicit automatic-alert consent check (both global scope and per-contact flag/scope)
    global_auto = consent(user, 'trusted_contact_auto_alert')
    per_contact_scope = consent(user, f'auto_alert_contact:{contact.id}')
    if not (global_auto and contact.consent_auto_alert and per_contact_scope):
        return False, 'AUTO_ALERT_CONSENT_NOT_ACTIVE'
    if contact.consent_revoked_at and (
        not contact.consent_granted_at or contact.consent_revoked_at >= contact.consent_granted_at
    ):
        return False, 'CONTACT_CONSENT_REVOKED'

    if delivery_mode == 'LIVE' and not getattr(settings, 'LIVE_SMS_ENABLED', False):
        return False, 'LIVE_DELIVERY_NOT_AUTHORIZED'
    return True, 'ELIGIBLE'


def _has_recent_cooldown_sms(case: RiskCase, contact: TrustedContact, now, mode: str) -> bool:
    cooldown_sec = settings.SMS_COOLDOWN_SECONDS
    cutoff = now - timedelta(seconds=cooldown_sec)
    return AlertOutbox.objects.filter(
        case__user_id=case.user_id,
        recipient_type='TRUSTED_CONTACT',
        recipient_id=contact.id,
        channel='SMS',
        delivery_mode=mode,
    ).filter(Q(case=case) | Q(created_at__gte=cutoff)).exists()


def enqueue_case_notifications(
    *,
    case: RiskCase,
    risk_event: RiskEvent,
    decision: RiskDecisionOutput,
    rule_assessment: RuleAssessment,
    case_created: bool,
    escalated_to_urgent: bool,
) -> dict[str, Any]:
    """Atomically enqueue eligible Moderator and Trusted Contact notifications inside DB transaction."""
    now = timezone.now()
    delivery_mode = getattr(settings, 'ALERT_DELIVERY_MODE', 'SANDBOX').upper()
    max_attempts = int(getattr(settings, 'ALERT_OUTBOX_MAX_ATTEMPTS', 4))
    moderator_queued = 0
    sms_status = 'NOT_APPLICABLE'

    # --- 1. Safety Moderator Notifications (Independent of SMS) ---
    if decision.admin_action in {'NOTIFY', 'NOTIFY_URGENT'} and getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True):
        moderators = list(
            User.objects.filter(role__in=MODERATOR_ROLES, status='active').order_by('created_at')
        )
        if not moderators:
            RiskActionLog.objects.create(
                case=case,
                user=case.user,
                actor=None,
                actor_role='system',
                action_type='ALERT_ELIGIBILITY_DECIDED',
                details={
                    'recipient_type': 'SAFETY_MODERATOR',
                    'decision': 'NO_MODERATOR_AVAILABLE',
                    'admin_action': decision.admin_action,
                },
            )
        else:
            event_type = (
                'CASE_ESCALATED_URGENT' if (escalated_to_urgent and not case_created) else
                'CASE_CREATED_URGENT' if decision.final_route == 'URGENT' else
                'CASE_REVIEW_REQUIRED'
            )
            # Deduplicate moderator alerts per (case, moderator, channel, event_type) unless escalated
            for mod in moderators:
                channels = ['IN_APP']
                if getattr(settings, 'ADMIN_EMAIL_NOTIFICATION_ENABLED', False) and mod.email:
                    channels.append('EMAIL')
                for channel in channels:
                    idem_key = f'mod:{channel.lower()}:case:{case.id}:mod:{mod.id}:type:{event_type}'
                    if decision.final_route == 'URGENT':
                        idem_key += f':risk:{decision.risk_type}'
                    if AlertOutbox.objects.filter(idempotency_key=idem_key).exists():
                        continue
                    try:
                        with transaction.atomic():
                            AlertOutbox.objects.create(
                                case=case,
                                risk_event=risk_event,
                                recipient_type='SAFETY_MODERATOR',
                                recipient_id=mod.id,
                                channel=channel,
                                event_type=event_type,
                                idempotency_key=idem_key,
                                delivery_mode=delivery_mode,
                                status='PENDING',
                                max_attempts=max_attempts,
                                next_attempt_at=now,
                                payload_metadata={
                                    'priority': case.current_priority,
                                    'risk_type': case.risk_type,
                                    'source_type': risk_event.source_type,
                                },
                            )
                            moderator_queued += 1
                    except IntegrityError:
                        pass

    # --- 2. Automatic Trusted Contact Emergency SMS (Section 14) ---
    if decision.final_route == 'URGENT' and delivery_mode == 'TWILIO_TRIAL':
        sms_status = 'SUPPRESSED_TRIAL'
    elif decision.final_route == 'URGENT':
        if decision.trusted_contact_action != 'EVALUATE_ELIGIBILITY':
            sms_status = 'SUPPRESSED_POLICY'
            RiskActionLog.objects.create(
                case=case,
                user=case.user,
                actor=None,
                actor_role='system',
                action_type='ALERT_ELIGIBILITY_DECIDED',
                details={
                    'recipient_type': 'TRUSTED_CONTACT',
                    'decision': 'SUPPRESSED',
                    'reason': 'POLICY_NOT_AUTHORIZED',
                },
            )
        elif not (
            risk_event.assessment_status == 'VALID' or rule_assessment.is_clear_immediate_danger
        ) or not risk_event.evidence_refs:
            sms_status = 'SUPPRESSED_INSUFFICIENT_EVIDENCE'
            RiskActionLog.objects.create(
                case=case,
                user=case.user,
                actor=None,
                actor_role='system',
                action_type='ALERT_ELIGIBILITY_DECIDED',
                details={
                    'recipient_type': 'TRUSTED_CONTACT',
                    'decision': 'SUPPRESSED',
                    'reason': 'EVIDENCE_OR_ASSESSMENT_NOT_VALIDATED',
                },
            )
        elif not consent(case.user, 'trusted_contact_auto_alert'):
            sms_status = 'SUPPRESSED_NO_CONSENT'
            RiskActionLog.objects.create(
                case=case,
                user=case.user,
                actor=None,
                actor_role='system',
                action_type='ALERT_ELIGIBILITY_DECIDED',
                details={
                    'recipient_type': 'TRUSTED_CONTACT',
                    'decision': 'SUPPRESSED',
                    'reason': 'GLOBAL_AUTO_ALERT_CONSENT_DISABLED',
                },
            )
        else:
            contacts = list(
                TrustedContact.objects.filter(user=case.user, is_active=True).order_by('-verified_at', '-created_at')
            )
            eligible_contacts: list[TrustedContact] = []
            suppression_reasons: list[str] = []
            for contact in contacts:
                ok, code = is_contact_eligible_for_auto_sms(case.user, contact, risk_type=decision.risk_type)
                if ok:
                    eligible_contacts.append(contact)
                else:
                    suppression_reasons.append(code)

            if not eligible_contacts:
                sms_status = (
                    'SUPPRESSED_NO_CONSENT'
                    if 'AUTO_ALERT_CONSENT_NOT_ACTIVE' in suppression_reasons and len(set(suppression_reasons)) == 1
                    else 'SUPPRESSED_NO_VERIFIED_CONTACT'
                )
                RiskActionLog.objects.create(
                    case=case,
                    user=case.user,
                    actor=None,
                    actor_role='system',
                    action_type='ALERT_ELIGIBILITY_DECIDED',
                    details={
                        'recipient_type': 'TRUSTED_CONTACT',
                        'decision': 'SUPPRESSED',
                        'reasons': suppression_reasons or ['NO_CONTACTS_CONFIGURED'],
                    },
                )
            else:
                queued_sms = 0
                cooldown_suppressed = 0
                consent_ver = latest_consent_version(case.user, 'trusted_contact_auto_alert') or 'v1.0'
                for contact in eligible_contacts:
                    if _has_recent_cooldown_sms(case, contact, now, delivery_mode):
                        cooldown_suppressed += 1
                        RiskActionLog.objects.create(
                            case=case,
                            user=case.user,
                            actor=None,
                            actor_role='system',
                            action_type='ALERT_ELIGIBILITY_DECIDED',
                            details={
                                'recipient_type': 'TRUSTED_CONTACT',
                                'contact_id': str(contact.id),
                                'decision': 'SUPPRESSED_COOLDOWN',
                            },
                        )
                        continue

                    idem_key = f'sms:case:{case.id}:contact:{contact.id}:mode:{delivery_mode.lower()}'
                    try:
                        with transaction.atomic():
                            AlertOutbox.objects.create(
                                case=case,
                                risk_event=risk_event,
                                recipient_type='TRUSTED_CONTACT',
                                recipient_id=contact.id,
                                channel='SMS',
                                event_type='URGENT_TRUSTED_ALERT',
                                idempotency_key=idem_key,
                                consent_version=consent_ver,
                                delivery_mode=delivery_mode,
                                status='PENDING',
                                max_attempts=1 + settings.SMS_MAX_RETRIES,
                                next_attempt_at=now,
                                payload_metadata={
                                    'risk_type': decision.risk_type,
                                    'template_version': settings.SMS_ALERT_TEMPLATE_VERSION,
                                },
                            )
                            queued_sms += 1
                            RiskActionLog.objects.create(
                                case=case,
                                user=case.user,
                                actor=None,
                                actor_role='system',
                                action_type='ALERT_ELIGIBILITY_DECIDED',
                                details={
                                    'recipient_type': 'TRUSTED_CONTACT',
                                    'contact_id': str(contact.id),
                                    'decision': 'QUEUED',
                                    'delivery_mode': delivery_mode,
                                },
                            )
                    except IntegrityError:
                        pass

                if queued_sms > 0:
                    sms_status = 'PENDING'
                elif cooldown_suppressed > 0:
                    sms_status = 'SUPPRESSED_COOLDOWN'

    return {
        'moderator_notifications_queued': moderator_queued,
        'trusted_contact_alert_status': sms_status,
        'trusted_contact_email_alert_status': enqueue_trusted_email_alerts(case, risk_event, decision, now),
    }


def _claim_outbox_item(item_id: uuid.UUID, worker_id: str) -> AlertOutbox | None:
    """Atomically acquire lease on an outbox row; race-safe on both PostgreSQL and SQLite."""
    now = timezone.now()
    lease_sec = int(getattr(settings, 'ALERT_OUTBOX_LEASE_SECONDS', 60))
    lease_until = now + timedelta(seconds=lease_sec)

    with transaction.atomic():
        current = AlertOutbox.objects.filter(id=item_id).first()
        if current is None:
            return None
        # If a previous worker crashed while DISPATCHING an SMS, never blindly re-send if attempt already ran!
        if (
            current.status == 'DISPATCHING'
            and current.leased_until is not None
            and current.leased_until < now
            and current.recipient_type == 'TRUSTED_CONTACT'
            and current.channel in {'SMS', 'EMAIL'}
            and current.attempt_count >= 1
        ):
            AlertOutbox.objects.filter(
                id=item_id,
                status='DISPATCHING',
                leased_until__lt=now,
            ).update(
                status='DELIVERY_UNKNOWN',
                last_error_code='WORKER_LEASE_EXPIRED_DURING_DISPATCH',
                lease_owner='',
                leased_until=None,
                updated_at=now,
            )
            return None

        updated = AlertOutbox.objects.filter(
            Q(id=item_id)
            & (
                Q(status__in=('PENDING', 'RETRY_PENDING'), next_attempt_at__lte=now)
                | Q(status='DISPATCHING', leased_until__lt=now)
            )
        ).update(
            status='DISPATCHING',
            lease_owner=worker_id,
            leased_until=lease_until,
            attempt_count=F('attempt_count') + 1,
            last_attempted_at=now,
            updated_at=now,
        )
        if updated != 1:
            return None
        return AlertOutbox.objects.select_related('case__user').get(id=item_id)


def dispatch_outbox_item(item_id: uuid.UUID | str, *, worker_id: str | None = None, sms_provider=None) -> str:
    """Claim and process a single AlertOutbox entry independently."""
    uid = item_id if isinstance(item_id, uuid.UUID) else uuid.UUID(str(item_id))
    owner = worker_id or f'worker-{os.getpid()}-{uuid.uuid4().hex[:8]}'
    item = _claim_outbox_item(uid, owner)
    if item is None:
        return 'SKIPPED'

    now = timezone.now()
    try:
        if item.recipient_type == 'SAFETY_MODERATOR':
            return _dispatch_moderator_item(item, now)
        if item.recipient_type == 'TRUSTED_CONTACT' and item.channel == 'SMS':
            return _dispatch_trusted_contact_sms(item, now, sms_provider=sms_provider)
        if item.recipient_type == 'TRUSTED_CONTACT' and item.channel == 'EMAIL':
            return _dispatch_trusted_contact_email(item)
        item.status = 'FAILED'
        item.last_error_code = 'UNSUPPORTED_CHANNEL'
        item.lease_owner = ''
        item.leased_until = None
        item.save(update_fields=['status', 'last_error_code', 'lease_owner', 'leased_until', 'updated_at'])
        return item.status
    except Exception as exc:
        logger.warning('Outbox dispatch unexpected error outbox_id=%s type=%s', item.id, type(exc).__name__)
        if item.recipient_type == 'TRUSTED_CONTACT' and item.delivery_mode == 'LIVE':
            AlertOutbox.objects.filter(pk=item.pk, status='DISPATCHING', lease_owner=owner).update(
                status='DELIVERY_UNKNOWN', last_error_code='UNEXPECTED_WORKER_ERROR',
                lease_owner='', leased_until=None, updated_at=timezone.now(),
            )
            return 'DELIVERY_UNKNOWN'
        return _schedule_retry_or_dead_letter(item, error_code='UNEXPECTED_WORKER_ERROR')


def _schedule_retry_or_dead_letter(item: AlertOutbox, *, error_code: str) -> str:
    now = timezone.now()
    base_backoff = int(getattr(settings, 'ALERT_OUTBOX_BASE_BACKOFF_SECONDS', 30))
    if item.attempt_count >= item.max_attempts:
        new_status = 'DEAD_LETTER'
        next_try = now
    else:
        delay = base_backoff * (2 ** max(0, item.attempt_count - 1))
        new_status = 'RETRY_PENDING'
        next_try = now + timedelta(seconds=delay)
    item.status = new_status
    item.last_error_code = error_code[:128]
    item.next_attempt_at = next_try
    item.lease_owner = ''
    item.leased_until = None
    item.save(update_fields=['status', 'last_error_code', 'next_attempt_at', 'lease_owner', 'leased_until',
                             'provider_name', 'provider_status', 'masked_recipient', 'updated_at'])
    return new_status


def _dispatch_moderator_item(item: AlertOutbox, now) -> str:
    moderator = User.objects.filter(id=item.recipient_id, role__in=MODERATOR_ROLES, status='active').first()
    if moderator is None:
        item.status = 'SUPPRESSED'
        item.last_error_code = 'MODERATOR_INACTIVE_OR_MISSING'
        item.lease_owner = ''
        item.leased_until = None
        item.save(update_fields=['status', 'last_error_code', 'lease_owner', 'leased_until', 'updated_at'])
        return item.status

    priority = item.payload_metadata.get('priority', item.case.current_priority)
    source = item.payload_metadata.get('source_type', item.case.primary_source_type)
    title = (
        f'[KHẨN CẤP] Hồ sơ rủi ro #{str(item.case_id)[:8]} cần xem xét ngay'
        if priority == 'URGENT'
        else f'[Cần xem xét] Hồ sơ rủi ro #{str(item.case_id)[:8]} ({priority})'
    )
    safe_body = (
        f'Hồ sơ rủi ro mức {priority} từ nguồn {source} đã được ghi nhận/cập nhật. '
        f'Vui lòng mở Trung tâm Quản lý Rủi ro để tiếp nhận và đánh giá.'
    )

    if item.channel == 'IN_APP':
        with transaction.atomic():
            if not AlertOutbox.objects.select_for_update().filter(
                pk=item.pk, status='DISPATCHING', attempt_count=item.attempt_count, lease_owner=item.lease_owner,
            ).first():
                return 'SKIPPED'
            notice = Notification.objects.create(
                user=moderator, notification_type=f'risk_case_{item.event_type.lower()}',
                title=title, safe_message=safe_body,
            )
            item.status = 'DELIVERED'
            item.provider_name = 'IN_APP_DB'
            item.provider_message_id = str(notice.id)
            item.sent_at = now
            item.delivered_at = now
            item.lease_owner = ''
            item.leased_until = None
            item.save(update_fields=[
                'status', 'provider_name', 'provider_message_id', 'sent_at', 'delivered_at',
                'lease_owner', 'leased_until', 'updated_at',
            ])
            RiskActionLog.objects.create(
                case=item.case, user=item.case.user, actor=None, actor_role='system', action_type='ALERT_DISPATCHED',
                details={'outbox_id': str(item.id), 'channel': 'IN_APP', 'recipient_type': 'SAFETY_MODERATOR'},
            )
        return item.status

    if item.channel == 'EMAIL':
        try:
            send_mail(title, safe_body, settings.DEFAULT_FROM_EMAIL, [moderator.email], fail_silently=False)
        except Exception:
            return _schedule_retry_or_dead_letter(item, error_code='EMAIL_SEND_FAILED')
        item.status = 'PROVIDER_ACCEPTED'
        item.provider_name = 'DJANGO_EMAIL'
        item.sent_at = now
        item.lease_owner = ''
        item.leased_until = None
        item.save(update_fields=['status', 'provider_name', 'sent_at', 'lease_owner', 'leased_until', 'updated_at'])
        return item.status

    return _schedule_retry_or_dead_letter(item, error_code='UNKNOWN_MODERATOR_CHANNEL')


def _sms_dispatch_eligibility(item, contact) -> tuple[bool, str]:
    if item.delivery_mode not in {'SANDBOX', 'LIVE'} or item.delivery_mode != settings.ALERT_DELIVERY_MODE:
        return False, 'DELIVERY_MODE_CHANGED'
    if contact is None:
        return False, 'CONTACT_REMOVED'
    if not RiskCase.objects.filter(pk=item.case_id, user__status='active').exclude(status='RESOLVED').exists():
        return False, 'CASE_OR_USER_INACTIVE'
    if item.delivery_mode == 'LIVE':
        event = item.risk_event
        if not (
            event and event.case_id == item.case_id and event.user_id == item.case.user_id
            and event.final_route == 'URGENT' and event.subject == 'SELF'
            and event.temporality == 'CURRENT' and event.immediacy == 'IMMEDIATE'
            and event.evidence_refs and event.decision_trace.get('trusted_contact_action') == 'EVALUATE_ELIGIBILITY'
            and item.event_type == 'URGENT_TRUSTED_ALERT'
        ):
            return False, 'POLICY_NOT_AUTHORIZED'
        if not item.consent_version or item.consent_version != latest_consent_version(item.case.user, 'trusted_contact_auto_alert'):
            return False, 'CONSENT_VERSION_CHANGED'
        if contact.consent_granted_at and contact.consent_granted_at > item.created_at:
            return False, 'CONTACT_CONSENT_CHANGED'
    return is_contact_eligible_for_auto_sms(
        item.case.user, contact, risk_type=str(item.payload_metadata.get('risk_type', item.case.risk_type)),
    )


def _dispatch_trusted_contact_email(item: AlertOutbox) -> str:
    event = item.risk_event
    user = item.case.user
    contact = TrustedContact.objects.filter(pk=item.recipient_id, user=user).first()
    valid_event = (item.delivery_mode == 'LIVE' and item.event_type == 'URGENT_TRUSTED_EMAIL'
                   and event and event.case_id == item.case_id and event.user_id == user.id
                   and event.final_route == 'URGENT' and event.subject == 'SELF' and event.immediacy == 'IMMEDIATE'
                   and event.temporality == 'CURRENT' and event.evidence_refs
                   and event.decision_trace.get('trusted_contact_action') == 'EVALUATE_ELIGIBILITY')
    if (not valid_event or contact is None or not email_alert_eligible(user, contact, risk_type=event.risk_type)
            or not RiskCase.objects.filter(pk=item.case_id, user__status='active').exclude(status='RESOLVED').exists()):
        item.status = 'SUPPRESSED'
        item.last_error_code = 'EMAIL_ELIGIBILITY_CHANGED'
    else:
        owner_grant = current_email_consent(user, EMAIL_ALERT_SCOPE)
        contact_grant = current_email_consent(user, contact_email_alert_scope(contact.id))
        if (not owner_grant or not contact_grant or owner_grant.action != 'grant' or contact_grant.action != 'grant'
                or str(owner_grant.id) != item.payload_metadata.get('global_grant_id')
                or str(contact_grant.id) != item.payload_metadata.get('contact_grant_id')):
            item.status = 'SUPPRESSED'
            item.last_error_code = 'EMAIL_CONSENT_CHANGED'
        else:
            address = decrypt(contact.contact_value_encrypted)
            item.masked_recipient = f'{address[:1]}***@***'
            item.provider_name = ('RESEND' if settings.EMAIL_BACKEND
                                  == 'mindcare.notifications.resend_backend.ResendEmailBackend'
                                  else 'DJANGO_SMTP')
            try:
                accepted = send_mail(
                    'MindCare — Nhờ bạn hỏi thăm người liên hệ', format_emergency_sms(user.display_name),
                    settings.DEFAULT_FROM_EMAIL, [address], fail_silently=False,
                )
            except SMTPResponseException as error:
                item.status = 'FAILED'
                item.last_error_code = f'SMTP_{error.smtp_code}'
            except Exception:
                item.status = 'FAILED'
                item.last_error_code = 'EMAIL_SEND_FAILED'
            else:
                item.status = 'PROVIDER_ACCEPTED' if accepted == 1 else 'FAILED'
                item.provider_status = 'accepted' if accepted == 1 else ''
                item.last_error_code = '' if accepted == 1 else 'EMAIL_NOT_ACCEPTED'
    item.lease_owner = ''
    item.leased_until = None
    item.save(update_fields=[
        'status', 'last_error_code', 'masked_recipient', 'provider_name', 'provider_status',
        'lease_owner', 'leased_until', 'updated_at',
    ])
    RiskActionLog.objects.create(
        case=item.case, user=user, actor_role='system', action_type='ALERT_DISPATCHED',
        details={'outbox_id': str(item.id), 'channel': 'EMAIL', 'outcome': item.status, 'error_code': item.last_error_code},
    )
    return item.status


def _record_sms_sent(item: AlertOutbox) -> None:
    if item.sent_at is not None:
        UserRiskState.objects.filter(user_id=item.case.user_id).filter(
            Q(last_urgent_sms_sent_at__isnull=True) | Q(last_urgent_sms_sent_at__lt=item.sent_at)
        ).update(last_urgent_sms_sent_at=item.sent_at)


def _dispatch_trusted_contact_sms(item: AlertOutbox, now, *, sms_provider=None) -> str:
    user = item.case.user
    contact = TrustedContact.objects.filter(id=item.recipient_id, user=user).first()
    eligible, reason = _sms_dispatch_eligibility(item, contact)
    if not eligible:
        item.status = 'SUPPRESSED'
        item.last_error_code = f'PRE_DISPATCH_{reason}'
    else:
        try:
            phone = normalize_sms_phone(decrypt(contact.contact_value_encrypted))
            item.masked_recipient = mask_phone(phone)
            message = format_emergency_sms(user.display_name, version=item.payload_metadata.get('template_version', 'vi-v1'))
        except ValueError as exc:
            item.status = 'FAILED'
            item.last_error_code = str(exc)
        else:
            provider = sms_provider or get_sms_provider()
            result = provider.send(SMSRequest(
                to_phone=phone, message=message, idempotency_key=item.idempotency_key,
                delivery_mode=item.delivery_mode, purpose='emergency_alert',
            ))
            item.provider_name = result.provider_name
            item.provider_status = result.provider_status
            if result.retryable and result.outcome == 'FAILED' and not result.provider_message_id:
                return _schedule_retry_or_dead_letter(item, error_code=result.error_code or 'PROVIDER_RETRYABLE_ERROR')
            item.status = result.outcome
            item.provider_message_id = result.provider_message_id
            item.last_error_code = result.error_code
            if item.status in {'SENT', 'DELIVERED', 'SENT_SANDBOX'}:
                item.sent_at = timezone.now()
            if item.status in {'DELIVERED', 'SENT_SANDBOX'}:
                item.delivered_at = item.sent_at

    item.lease_owner = ''
    item.leased_until = None
    item.save(update_fields=[
        'status', 'last_error_code', 'provider_name', 'provider_status', 'provider_message_id',
        'masked_recipient', 'sent_at', 'delivered_at', 'lease_owner', 'leased_until', 'updated_at',
    ])
    _record_sms_sent(item)
    RiskActionLog.objects.create(
        case=item.case, user=user, actor=None, actor_role='system', action_type='ALERT_DISPATCHED',
        details={'outbox_id': str(item.id), 'channel': 'SMS', 'outcome': item.status,
                 'provider': item.provider_name, 'delivery_mode': item.delivery_mode, 'error_code': item.last_error_code},
    )
    return item.status


def dispatch_trusted_email_for_event(event_id: uuid.UUID) -> None:
    """Promptly handle only the trusted-contact emails belonging to a committed risk event."""
    try:
        items = AlertOutbox.objects.filter(
            risk_event_id=event_id, recipient_type='TRUSTED_CONTACT', channel='EMAIL',
            status='PENDING', next_attempt_at__lte=timezone.now(),
        ).order_by('id').values_list('id', flat=True)
        for item_id in list(items):
            dispatch_outbox_item(item_id)
    except Exception:
        # The durable outbox worker can still process entries left pending after a local failure.
        logger.warning('Could not drain trusted-contact email for risk_event_id=%s', event_id)
    finally:
        connections.close_all()


def schedule_trusted_email_dispatch(event_id: uuid.UUID) -> None:
    _trusted_email_workers.submit(dispatch_trusted_email_for_event, event_id)


def process_outbox_batch(*, limit: int = 25, worker_id: str | None = None, sms_provider=None) -> dict[str, int]:
    """Process due AlertOutbox rows independently; returns summary counts by resulting status."""
    now = timezone.now()
    due_ids = list(
        AlertOutbox.objects.filter(
            Q(status__in=('PENDING', 'RETRY_PENDING'), next_attempt_at__lte=now)
            | Q(status='DISPATCHING', leased_until__lt=now)
        )
        .order_by('created_at', 'id')
        .values_list('id', flat=True)[:limit]
    )
    counts: dict[str, int] = {}
    owner = worker_id or f'batch-{os.getpid()}-{uuid.uuid4().hex[:6]}'
    for item_id in due_ids:
        outcome = dispatch_outbox_item(item_id, worker_id=owner, sms_provider=sms_provider)
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


def compute_webhook_signature(secret: str, timestamp: str, raw_body: bytes) -> str:
    mac = hmac.new(secret.encode('utf-8'), digestmod=hashlib.sha256)
    mac.update(timestamp.encode('utf-8'))
    mac.update(b'.')
    mac.update(raw_body)
    return mac.hexdigest()


def verify_webhook_signature(*, signature: str, timestamp: str, raw_body: bytes, max_skew_seconds: int = 300) -> bool:
    secret = getattr(settings, 'SMS_WEBHOOK_SIGNING_SECRET', '')
    if not secret or not signature or not timestamp:
        return False
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(int(time.time()) - ts_int) > max_skew_seconds:
        return False
    expected = compute_webhook_signature(secret, timestamp, raw_body)
    cleaned = signature[7:] if signature.startswith('sha256=') else signature
    return hmac.compare_digest(expected, cleaned)


def apply_sms_delivery_receipt(
    *,
    provider_message_id: str,
    delivery_status: str,
    error_code: str = '',
    provider_name: str | None = None,
) -> AlertOutbox | None:
    """Idempotently update AlertOutbox from verified provider delivery receipt webhook."""
    mapped = {
        'delivered': 'DELIVERED',
        'DELIVERED': 'DELIVERED',
        'accepted': 'PROVIDER_ACCEPTED',
        'sent': 'SENT',
        'PROVIDER_ACCEPTED': 'PROVIDER_ACCEPTED',
        'failed': 'FAILED',
        'undelivered': 'UNDELIVERED',
        'FAILED': 'FAILED',
        'unknown': 'DELIVERY_UNKNOWN',
        'DELIVERY_UNKNOWN': 'DELIVERY_UNKNOWN',
    }.get(delivery_status)
    if provider_name == 'TWILIO':
        from mindcare.notifications.twilio_provider import TWILIO_STATUSES

        mapped = TWILIO_STATUSES.get(delivery_status)
    if not mapped or not provider_message_id:
        return None

    with transaction.atomic():
        items = AlertOutbox.objects.select_for_update().filter(
            provider_message_id=provider_message_id, recipient_type='TRUSTED_CONTACT', channel='SMS', delivery_mode='LIVE',
        )
        # Twilio receipts use Twilio signature verification or the authenticated API lookup.
        item = (items.filter(provider_name=provider_name) if provider_name else items.exclude(provider_name='TWILIO')).first()
        if item is None:
            return None
        if item.status == 'DELIVERED':
            return item
        if item.status in {'FAILED', 'UNDELIVERED'} and mapped != 'DELIVERED' and item.status != mapped:
            return item
        if item.status == 'SENT' and mapped in {'PROVIDER_ACCEPTED', 'DELIVERY_UNKNOWN'}:
            return item
        if item.status == 'DELIVERY_UNKNOWN' and mapped == 'PROVIDER_ACCEPTED' and provider_name is None:
            return item
        accepted_order = {'accepted': 1, 'scheduled': 1, 'queued': 2, 'sending': 3}
        if item.status == mapped == 'PROVIDER_ACCEPTED' and accepted_order.get(delivery_status, 0) < accepted_order.get(item.provider_status, 0):
            return item
        raw_status = delivery_status[:32]
        last_error = error_code[:128] if mapped in {'FAILED', 'UNDELIVERED', 'DELIVERY_UNKNOWN'} else ''
        if item.status == mapped and item.provider_status == raw_status and item.last_error_code == last_error:
            return item
        now = timezone.now()
        item.status = mapped
        item.provider_status = raw_status
        if mapped in {'SENT', 'DELIVERED'} and item.sent_at is None:
            item.sent_at = now
        if mapped == 'DELIVERED' and item.delivered_at is None:
            item.delivered_at = now
        item.last_error_code = last_error
        item.save(update_fields=['status', 'provider_status', 'sent_at', 'delivered_at', 'last_error_code', 'updated_at'])
        _record_sms_sent(item)
        RiskActionLog.objects.create(
            case=item.case,
            user=item.case.user,
            actor=None,
            actor_role='webhook',
            action_type='ALERT_DELIVERY_UPDATED',
            details={
                'outbox_id': str(item.id),
                'provider_message_id': provider_message_id,
                'status': mapped,
            },
        )
        return item
