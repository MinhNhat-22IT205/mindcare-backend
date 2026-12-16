"""Eligibility and queueing for the trusted-contact email channel."""
from datetime import timedelta

from django.conf import settings
from django.db.models import Q

from mindcare.api.common import consent
from mindcare.models import AlertOutbox, TrustedContact, UserConsent


EMAIL_ALERT_SCOPE = 'trusted_contact_email_alert'


def contact_email_alert_scope(contact_id):
    return f'auto_email_contact:{contact_id}'


def email_alert_delivery_available():
    if not settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED:
        return False
    if settings.EMAIL_BACKEND == 'django.core.mail.backends.smtp.EmailBackend':
        return True
    return (settings.EMAIL_BACKEND == 'mindcare.notifications.resend_backend.ResendEmailBackend'
            and bool((getattr(settings, 'RESEND_API_KEY', '') or '').strip()))


def safe_alert_contact(contact, risk_type):
    if not contact.is_active or not contact.is_safe_contact or contact.unsafe_reported_at is not None:
        return False
    return risk_type != 'ABUSE_VIOLENCE' or contact.relationship.strip().lower() not in {
        'parent', 'father', 'mother', 'partner', 'spouse', 'bố', 'mẹ', 'cha', 'gia đình', 'người yêu', 'chồng', 'vợ',
    }


def email_alert_eligible(user, contact, *, risk_type=''):
    return bool(
        settings.TRUSTED_CONTACT_ENABLED and email_alert_delivery_available()
        and contact.user_id == user.id and contact.contact_type == 'email'
        and safe_alert_contact(contact, risk_type)
        and contact.verification_status == 'verified' and contact.verified_at
        and contact.recipient_acceptance_status == 'accepted'
        and consent(user, EMAIL_ALERT_SCOPE) and consent(user, contact_email_alert_scope(contact.id))
    )


def current_email_consent(user, scope):
    return UserConsent.objects.filter(user=user, scope=scope).order_by(*UserConsent.EFFECTIVE_ORDER).first()


def enqueue_trusted_email_alerts(case, event, decision, now):
    if not email_alert_delivery_available() or decision.final_route != 'URGENT':
        return 'NOT_APPLICABLE'
    if decision.trusted_contact_action != 'EVALUATE_ELIGIBILITY' or not event.evidence_refs:
        return 'SUPPRESSED_POLICY'
    if not consent(case.user, EMAIL_ALERT_SCOPE):
        return 'SUPPRESSED_NO_CONSENT'
    enrolled_contacts = [contact for contact in TrustedContact.objects.filter(user=case.user, contact_type='email', is_active=True)
                         if email_alert_eligible(case.user, contact)]
    contacts = [contact for contact in enrolled_contacts if safe_alert_contact(contact, event.risk_type)]
    if not contacts:
        return 'SUPPRESSED_RISK_CONTEXT' if enrolled_contacts else 'SUPPRESSED_NO_VERIFIED_CONTACT'
    cutoff = now - timedelta(seconds=settings.SMS_COOLDOWN_SECONDS)
    repeat_per_event = settings.TRUSTED_CONTACT_EMAIL_REPEAT_PER_EVENT
    global_grant = current_email_consent(case.user, EMAIL_ALERT_SCOPE)
    queued = False
    for contact in contacts:
        prior = AlertOutbox.objects.filter(recipient_type='TRUSTED_CONTACT', channel='EMAIL',
                                           recipient_id=contact.id, case__user_id=case.user_id)
        if repeat_per_event:
            if prior.filter(risk_event=event).exists():
                continue
            idempotency_key = f'email:event:{event.id}:contact:{contact.id}'
        else:
            if prior.filter(Q(case=case) | Q(created_at__gte=cutoff)).exists():
                continue
            idempotency_key = f'email:case:{case.id}:contact:{contact.id}'
        contact_grant = current_email_consent(case.user, contact_email_alert_scope(contact.id))
        if not global_grant or not contact_grant:
            continue
        _, created = AlertOutbox.objects.get_or_create(
            idempotency_key=idempotency_key,
            defaults={
                'case': case, 'risk_event': event, 'recipient_type': 'TRUSTED_CONTACT', 'recipient_id': contact.id,
                'channel': 'EMAIL', 'event_type': 'URGENT_TRUSTED_EMAIL', 'delivery_mode': 'LIVE',
                'consent_version': global_grant.policy_version, 'max_attempts': 1, 'next_attempt_at': now,
                'payload_metadata': {'global_grant_id': str(global_grant.id), 'contact_grant_id': str(contact_grant.id)},
            },
        )
        queued = queued or created
    return 'PENDING' if queued else 'SUPPRESSED_COOLDOWN'
