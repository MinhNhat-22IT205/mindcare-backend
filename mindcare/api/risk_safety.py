"""API endpoints for MindCare Intelligent Risk Management & Emergency Alert System V1.

Covers:
- `/api/v1/safety/trusted-contacts` & `/verify` & `/report-unsafe`
- `/api/v1/safety/consent` (5 independent granular permissions)
- `/api/v1/safety/notifications`
- `/api/v1/admin/risk-cases` (Dashboard metrics, queue, detail, acknowledge, assign, update, resolve, reopen)
- `/api/v1/webhooks/sms/delivery` (HMAC-SHA256 signed SMS delivery receipt webhook)
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from mindcare.api.common import (
    api,
    body,
    boolean,
    choice,
    consent,
    decrypt,
    encrypt,
    fail,
    owned,
    page,
    parse_uuid,
    rate_limit,
    respond,
    text_value,
)
from mindcare.models import (
    AlertOutbox,
    AnalysisRun,
    Notification,
    RiskActionLog,
    RiskCase,
    TrustedContact,
    User,
    UserConsent,
)
from mindcare.notifications.outbox_service import (
    MODERATOR_ROLES,
    apply_sms_delivery_receipt,
    is_contact_eligible_for_auto_sms,
    verify_webhook_signature,
)
from mindcare.notifications.sms_providers import SMSRequest, get_sms_provider, mask_phone, normalize_sms_phone
from mindcare.notifications.email_alerts import EMAIL_ALERT_SCOPE, contact_email_alert_scope, email_alert_delivery_available, email_alert_eligible
from mindcare.safety_engine.templates import safe_sms_display_name
from mindcare.services.risk_management import (
    CASE_STATUSES,
    RESOLUTION_CODES,
    acknowledge_case,
    assign_case,
    compute_dashboard_metrics,
    reopen_case,
    resolve_case,
    serialize_case_detail,
    serialize_case_summary,
    update_case_progress,
)


SAFETY_CONSENT_MAPPING = {
    'ai_journal_personalization': 'ai_journal',
    'journal_safety_analysis': 'journal_safety_analysis',
    'cross_source_risk_analysis': 'cross_source_risk_analysis',
    'trusted_contact_auto_alert': 'trusted_contact_auto_alert',
    EMAIL_ALERT_SCOPE: EMAIL_ALERT_SCOPE,
    'human_review_disclosure': 'human_review_disclosure',
}

DATA_SHARED_DISCLOSURE = (
    'Khi cảnh báo khẩn cấp tự động được kích hoạt và đủ toàn bộ điều kiện an toàn, '
    'Liên hệ tin cậy CHỈ nhận được tên hiển thị của bạn và lời nhắn đề nghị chủ động hỏi thăm. '
    'Hệ thống TUYỆT ĐỐI KHÔNG gửi nội dung nhật ký, lịch sử tin nhắn trò chuyện hay bất kỳ nhận định y khoa nào.'
)


def normalize_phone_number(raw: str) -> str:
    try:
        return normalize_sms_phone(text_value(raw, 'phone_number', 32))
    except ValueError:
        fail(422, 'INVALID_PHONE_NUMBER', 'Số điện thoại không hợp lệ (hỗ trợ định dạng Việt Nam 09x/03x/+84 hoặc E.164).')


def _otp_digest(contact_id, otp_code: str) -> str:
    secret = settings.SECRET_KEY.encode('utf-8')
    return hmac.new(secret, f'contact-otp:{contact_id}:{otp_code}'.encode('utf-8'), hashlib.sha256).hexdigest()


def _suppress_pending_outbox_for_contact(contact: TrustedContact, reason: str) -> int:
    return AlertOutbox.objects.filter(
        recipient_type='TRUSTED_CONTACT',
        recipient_id=contact.id,
        channel='SMS',
        status__in=('PENDING', 'RETRY_PENDING'),
    ).update(status='SUPPRESSED', last_error_code=reason[:128], updated_at=timezone.now())


def _suppress_all_pending_alerts_for_user(user: User, reason: str, *, channel='SMS') -> int:
    return AlertOutbox.objects.filter(
        case__user=user,
        recipient_type='TRUSTED_CONTACT',
        channel=channel,
        status__in=('PENDING', 'RETRY_PENDING'),
    ).update(status='SUPPRESSED', last_error_code=reason[:128], updated_at=timezone.now())


def serialize_safety_contact(item: TrustedContact) -> dict:
    raw_val = decrypt(item.contact_value_encrypted)
    is_phone = item.contact_type == 'phone'
    acceptance = item.recipient_acceptance_status
    effective_auto_alert, _ = is_contact_eligible_for_auto_sms(item.user, item)
    return {
        'id': str(item.id),
        'contact_name': item.display_name,
        'display_name': item.display_name,
        'relationship': item.relationship,
        'contact_type': item.contact_type,
        'phone_number': raw_val if is_phone else '',
        'phone_number_masked': mask_phone(raw_val) if is_phone else raw_val,
        'contact_value': raw_val,
        'verification_status': item.verification_status,
        'phone_verification_status': item.phone_verification_status,
        'recipient_acceptance_status': acceptance,
        'consent_auto_alert': item.consent_auto_alert,
        'effective_auto_alert': effective_auto_alert,
        'consent_auto_email_alert': consent(item.user, contact_email_alert_scope(item.id)),
        'effective_auto_email_alert': email_alert_eligible(item.user, item),
        'consent_version': item.consent_version or None,
        'consent_granted_at': item.consent_granted_at,
        'consent_revoked_at': item.consent_revoked_at,
        'is_active': item.is_active,
        'is_safe_contact': item.is_safe_contact,
        'unsafe_reported_at': item.unsafe_reported_at,
        'verified_at': item.verified_at,
        'created_at': item.created_at,
        'updated_at': item.updated_at,
        'data_shared_disclosure': DATA_SHARED_DISCLOSURE,
    }


def _apply_contact_auto_alert_consent(user: User, item: TrustedContact, enable: bool, policy_version: str = 'safety-v1.0') -> None:
    now = timezone.now()
    scope = f'auto_alert_contact:{item.id}'
    if enable:
        valid_verifications = {'verified'}
        if settings.ALERT_DELIVERY_MODE == 'SANDBOX':
            valid_verifications.add('sandbox_verified')
        phone_ok = item.contact_type == 'phone' and item.phone_verification_status in valid_verifications
        accepted_ok = item.recipient_acceptance_status == 'accepted'
        if not (phone_ok and accepted_ok):
            fail(409, 'CONTACT_NOT_VERIFIED', 'Vui lòng xác minh số điện thoại và xác nhận đồng ý của người liên hệ trước khi bật cảnh báo tự động.')
        if not item.is_safe_contact or not item.is_active:
            fail(409, 'CONTACT_NOT_ELIGIBLE', 'Liên hệ này đang bị vô hiệu hóa hoặc đã được báo cáo không còn phù hợp.')
        if not consent(user, 'trusted_contact_auto_alert'):
            fail(409, 'AUTO_ALERT_CONSENT_REQUIRED', 'Hãy bật quyền cảnh báo tự động trong Cài đặt trước.')
        item.consent_auto_alert = True
        item.consent_version = policy_version
        item.consent_granted_at = now
        item.consent_revoked_at = None
        UserConsent.objects.create(user=user, scope=scope, action='grant', policy_version=policy_version)
    else:
        was_enabled = item.consent_auto_alert or consent(user, scope)
        item.consent_auto_alert = False
        item.consent_revoked_at = now
        if consent(user, scope):
            UserConsent.objects.create(user=user, scope=scope, action='revoke', policy_version=policy_version)
        suppressed = _suppress_pending_outbox_for_contact(item, 'CONTACT_AUTO_ALERT_REVOKED')
        if was_enabled or suppressed:
            RiskActionLog.objects.create(
                case=None,
                user=user,
                actor=user,
                actor_role='user',
                action_type='CONSENT_REVOKED',
                details={'contact_id': str(item.id), 'suppressed_outbox_count': suppressed},
            )


def _apply_contact_email_alert_consent(user: User, item: TrustedContact, enable: bool) -> None:
    scope = contact_email_alert_scope(item.id)
    if enable:
        if not consent(user, EMAIL_ALERT_SCOPE):
            fail(409, 'EMAIL_ALERT_CONSENT_REQUIRED', 'Hãy bật quyền gửi email cảnh báo trong Cài đặt.')
        if (item.contact_type != 'email' or item.verification_status != 'verified' or not item.verified_at
                or item.recipient_acceptance_status != 'accepted'):
            fail(409, 'EMAIL_CONTACT_ACCEPTANCE_REQUIRED', 'Người liên hệ cần xác nhận đồng ý nhận email cảnh báo.')
        if not item.is_active or not item.is_safe_contact:
            fail(409, 'CONTACT_NOT_ELIGIBLE')
    if consent(user, scope) != enable:
        UserConsent.objects.create(user=user, scope=scope, action='grant' if enable else 'revoke', policy_version='email-alert-v1')
    if not enable:
        AlertOutbox.objects.filter(recipient_type='TRUSTED_CONTACT', recipient_id=item.id, channel='EMAIL',
            status__in=('PENDING', 'RETRY_PENDING')).update(status='SUPPRESSED', last_error_code='EMAIL_CONTACT_CONSENT_REVOKED',
                                                          updated_at=timezone.now())


@api({'GET', 'POST'}, {'user'})
def safety_trusted_contacts(request):
    if not getattr(settings, 'TRUSTED_CONTACT_ENABLED', True):
        fail(503, 'FEATURE_DISABLED')
    user = request.api_user
    if request.method == 'GET':
        rows = TrustedContact.objects.filter(user=user).order_by('-is_active', '-created_at')
        return respond(request, {
            'items': [serialize_safety_contact(c) for c in rows],
            'global_auto_alert_consent': consent(user, 'trusted_contact_auto_alert'),
            'global_auto_email_alert_consent': consent(user, EMAIL_ALERT_SCOPE),
            'email_alert_available': email_alert_delivery_available(),
            'email_alert_repeat_per_event': settings.TRUSTED_CONTACT_EMAIL_REPEAT_PER_EVENT,
            'delivery_mode': getattr(settings, 'ALERT_DELIVERY_MODE', 'SANDBOX'),
            'data_shared_disclosure': DATA_SHARED_DISCLOSURE,
        })

    rate_limit(request, 'safety-contact-create', 15, 3600, str(user.id))
    data = body(
        request,
        {'contact_name', 'display_name', 'relationship', 'phone_number', 'contact_type', 'contact_value'},
    )
    if TrustedContact.objects.filter(user=user).count() >= 10:
        fail(409, 'CONTACT_LIMIT_REACHED')
    raw_name = data.get('contact_name') if 'contact_name' in data else data.get('display_name')
    if raw_name is None:
        fail(422, 'VALIDATION_ERROR', 'Missing contact_name.')
    name = text_value(raw_name, 'contact_name', 255)
    rel = text_value(data.get('relationship', ''), 'relationship', 64)
    kind = choice(data.get('contact_type', 'phone'), {'phone', 'email'}, 'contact_type')

    raw_addr = data.get('phone_number') if 'phone_number' in data else data.get('contact_value')
    if raw_addr is None:
        fail(422, 'VALIDATION_ERROR', 'Missing phone_number.')
    if kind == 'phone':
        address = normalize_phone_number(raw_addr)
    else:
        from mindcare.api.safety import contact_value
        address = contact_value('email', raw_addr)

    for existing in TrustedContact.objects.filter(user=user, contact_type=kind):
        if decrypt(existing.contact_value_encrypted) == address:
            fail(409, 'CONTACT_ALREADY_EXISTS')

    item = TrustedContact.objects.create(
        user=user,
        display_name=name,
        relationship=rel,
        contact_type=kind,
        contact_value_encrypted=encrypt(address),
        verification_status='pending',
        phone_verification_status='unverified',
        recipient_acceptance_status='pending',
        consent_auto_alert=False,
        is_active=True,
        is_safe_contact=True,
    )
    return respond(request, serialize_safety_contact(item), 201)


@api({'PATCH', 'DELETE'}, {'user'})
def safety_trusted_contact_detail(request, contact_id):
    if not getattr(settings, 'TRUSTED_CONTACT_ENABLED', True):
        fail(503, 'FEATURE_DISABLED')
    user = request.api_user
    if request.method == 'DELETE':
        with transaction.atomic():
            from mindcare.api.safety import revoke_contact

            item = owned(TrustedContact, user, contact_id, for_update=True)
            revoke_contact(item)
            item.delete()
        return respond(request, status=204)

    data = body(
        request,
        {
            'contact_name',
            'display_name',
            'relationship',
            'phone_number',
            'contact_value',
            'consent_auto_alert',
            'consent_auto_email_alert',
            'consent_version',
            'is_active',
            'is_safe_contact',
        },
    )
    if not data:
        fail(422, 'VALIDATION_ERROR')

    with transaction.atomic():
        item = owned(TrustedContact, user, contact_id, for_update=True)
        if 'contact_name' in data or 'display_name' in data:
            raw_name = data.get('contact_name') if 'contact_name' in data else data.get('display_name')
            item.display_name = text_value(raw_name, 'contact_name', 255)
        if 'relationship' in data:
            item.relationship = text_value(data['relationship'], 'relationship', 64)

        if 'phone_number' in data or 'contact_value' in data:
            raw_addr = data.get('phone_number') if 'phone_number' in data else data.get('contact_value')
            from mindcare.api.safety import contact_value, revoke_contact

            new_addr = normalize_phone_number(raw_addr) if item.contact_type == 'phone' else contact_value('email', raw_addr)
            old_addr = decrypt(item.contact_value_encrypted)
            if new_addr != old_addr:
                for other in TrustedContact.objects.filter(user=user, contact_type=item.contact_type).exclude(pk=item.pk):
                    if decrypt(other.contact_value_encrypted) == new_addr:
                        fail(409, 'CONTACT_ALREADY_EXISTS')
                revoke_contact(item)
                item.contact_value_encrypted = encrypt(new_addr)
                item.verification_status = 'pending'
                item.verified_at = None
                item.phone_verification_status = 'unverified'
                item.recipient_acceptance_status = 'pending'
                item.otp_code_hash = ''
                item.otp_expires_at = None
                item.otp_attempt_count = 0

        if 'is_safe_contact' in data:
            safe_flag = boolean(data['is_safe_contact'], 'is_safe_contact')
            if not safe_flag:
                _mark_contact_unsafe(user, item)
            else:
                item.is_safe_contact = True
                item.unsafe_reported_at = None

        if 'is_active' in data:
            active_flag = boolean(data['is_active'], 'is_active')
            if active_flag and not item.is_safe_contact:
                fail(409, 'CONTACT_MARKED_UNSAFE', 'Không thể kích hoạt lại liên hệ đã được báo cáo không an toàn.')
            item.is_active = active_flag
            if not active_flag:
                _apply_contact_auto_alert_consent(user, item, False)
                _apply_contact_email_alert_consent(user, item, False)

        if 'consent_auto_alert' in data:
            want_auto = boolean(data['consent_auto_alert'], 'consent_auto_alert')
            ver = text_value(data.get('consent_version', 'safety-v1.0'), 'consent_version', 64)
            _apply_contact_auto_alert_consent(user, item, want_auto, ver)
        if 'consent_auto_email_alert' in data:
            _apply_contact_email_alert_consent(user, item, boolean(data['consent_auto_email_alert'], 'consent_auto_email_alert'))

        item.save()
    return respond(request, serialize_safety_contact(item))


def _mark_contact_unsafe(user, item):
    from mindcare.api.safety import revoke_contact

    if not item.is_safe_contact:
        return
    item.is_safe_contact = False
    item.unsafe_reported_at = timezone.now()
    item.is_active = False
    revoke_contact(item)
    RiskActionLog.objects.create(
        user=user, actor=user, actor_role='user', action_type='CONTACT_UNSAFE_REPORTED',
        details={'contact_id': str(item.id)},
    )


@api({'POST'}, {'user'})
def safety_trusted_contact_report_unsafe(request, contact_id):
    if not settings.TRUSTED_CONTACT_ENABLED:
        fail(503, 'FEATURE_DISABLED')
    body(request, set())
    with transaction.atomic():
        item = owned(TrustedContact, request.api_user, contact_id, for_update=True)
        _mark_contact_unsafe(request.api_user, item)
        item.save()
    return respond(request, serialize_safety_contact(item))


@api({'POST'}, {'user'})
def safety_trusted_contact_verify(request, contact_id):
    """Two-step phone OTP & recipient acceptance verification flow."""
    if not getattr(settings, 'TRUSTED_CONTACT_ENABLED', True):
        fail(503, 'FEATURE_DISABLED')
    user = request.api_user
    rate_limit(request, 'safety-contact-verify', 8, 3600, str(user.id))
    data = body(request, {'action', 'otp_code', 'recipient_accepted'}, {'action'})
    action = choice(data['action'], {'send_otp', 'confirm_otp'}, 'action')
    delivery_mode = settings.ALERT_DELIVERY_MODE
    if delivery_mode == 'TWILIO_TRIAL':
        fail(503, 'PHONE_VERIFICATION_UNAVAILABLE_IN_TRIAL')
    sandbox = delivery_mode == 'SANDBOX'
    challenge_status = 'sandbox_otp_sent' if sandbox else 'otp_sent'
    confirmed_status = 'sandbox_verified' if sandbox else 'verified'

    if action == 'confirm_otp':
        if 'otp_code' not in data or 'recipient_accepted' not in data:
            fail(422, 'VALIDATION_ERROR', 'Cần mã xác minh và quyết định của người liên hệ.')
        supplied_code = text_value(data['otp_code'], 'otp_code', 12)
        accepted = boolean(data['recipient_accepted'], 'recipient_accepted')

    invalid_code = False
    locked_out = False
    with transaction.atomic():
        item = TrustedContact.objects.select_for_update().filter(pk=parse_uuid(contact_id), user=user).first()
        if item is None:
            fail(404, 'NOT_FOUND')
        if item.contact_type != 'phone':
            fail(422, 'PHONE_CONTACT_REQUIRED')
        if not item.is_safe_contact or not item.is_active:
            fail(409, 'CONTACT_NOT_ELIGIBLE')
        now = timezone.now()

        if action == 'send_otp':
            if item.recipient_acceptance_status == 'accepted' and (
                item.phone_verification_status == 'verified'
                or (sandbox and item.phone_verification_status == 'sandbox_verified')
            ):
                fail(409, 'PHONE_ALREADY_VERIFIED')
            otp_code = f'{secrets.randbelow(900000) + 100000:06d}'
            ttl = settings.TRUSTED_CONTACT_OTP_TTL_SECONDS
            stored_phone = decrypt(item.contact_value_encrypted)
            phone = normalize_phone_number(stored_phone)
            if phone != stored_phone and any(
                decrypt(other.contact_value_encrypted) == phone
                for other in TrustedContact.objects.filter(user=user, contact_type='phone').exclude(pk=item.pk)
            ):
                fail(409, 'CONTACT_ALREADY_EXISTS')
            result = get_sms_provider().send(SMSRequest(
                to_phone=phone,
                message=(
                    f'[MindCare] Ma xac minh Lien he tin cay cho {safe_sms_display_name(user.display_name)[:32]} la {otp_code} '
                    f'(hieu luc {ttl // 60} phut). Chia se ma nay dong nghia ban dong y nhan tin nhan khi ho can ho tro.'
                ),
                idempotency_key=f'otp:{item.id}:{secrets.token_hex(12)}',
                delivery_mode=delivery_mode,
                purpose='contact_verification',
            ))
            accepted_outcomes = {'SENT_SANDBOX'} if sandbox else {'PROVIDER_ACCEPTED', 'SENT', 'DELIVERED'}
            if result.outcome not in accepted_outcomes:
                if result.error_code == 'SANDBOX_DESTINATION_REQUIRED':
                    fail(422, 'SANDBOX_DESTINATION_REQUIRED', 'Hãy dùng số thử nghiệm +12025550100 đến +12025550199.')
                fail(503, 'SMS_PROVIDER_UNAVAILABLE', 'Không thể gửi mã xác minh lúc này.')
            _apply_contact_auto_alert_consent(user, item, False)
            if phone != stored_phone:
                item.contact_value_encrypted = encrypt(phone)
            item.otp_code_hash = _otp_digest(item.id, otp_code)
            item.otp_expires_at = now + timedelta(seconds=ttl)
            item.otp_attempt_count = 0
            item.phone_verification_status = challenge_status
            item.save()
            RiskActionLog.objects.create(
                user=user, actor=user, actor_role='user', action_type='CONTACT_OTP_REQUESTED',
                details={'contact_id': str(item.id), 'delivery_mode': delivery_mode, 'provider': result.provider_name},
            )
            payload = {
                'contact_id': str(item.id),
                'phone_verification_status': challenge_status,
                'delivery_mode': delivery_mode,
                'expires_in_seconds': ttl,
            }
            if sandbox:
                payload['sandbox_otp_preview'] = otp_code
            return respond(request, payload, 202)

        if (item.phone_verification_status != challenge_status or not item.otp_code_hash
                or not item.otp_expires_at or item.otp_expires_at <= now):
            fail(400, 'OTP_EXPIRED_OR_NOT_REQUESTED', 'Mã xác minh đã hết hạn hoặc chưa được yêu cầu.')
        invalid_code = not hmac.compare_digest(item.otp_code_hash, _otp_digest(item.id, supplied_code))
        if invalid_code:
            item.otp_attempt_count += 1
            locked_out = item.otp_attempt_count >= settings.TRUSTED_CONTACT_OTP_MAX_ATTEMPTS
            if locked_out:
                item.phone_verification_status = 'failed'
                item.otp_code_hash = ''
                item.otp_expires_at = None
        else:
            item.phone_verification_status = confirmed_status
            item.recipient_acceptance_status = 'accepted' if accepted else 'declined'
            if not sandbox:
                item.verification_status = 'verified' if accepted else 'declined'
                item.verified_at = now if accepted else None
            item.otp_code_hash = ''
            item.otp_expires_at = None
            item.otp_attempt_count = 0
            if not accepted:
                _apply_contact_auto_alert_consent(user, item, False)
        item.save()

    if locked_out:
        fail(429, 'OTP_MAX_ATTEMPTS_EXCEEDED', 'Đã nhập sai quá số lần cho phép. Vui lòng gửi lại mã mới.')
    if invalid_code:
        fail(400, 'INVALID_OTP_CODE', 'Mã xác minh không chính xác.')
    return respond(request, serialize_safety_contact(item))


def _serialize_safety_consents(user: User) -> dict:
    permissions = {}
    for public_key, scope in SAFETY_CONSENT_MAPPING.items():
        latest = UserConsent.objects.filter(user=user, scope=scope).order_by(*UserConsent.EFFECTIVE_ORDER).first()
        enabled = bool(
            latest
            and latest.action == 'grant'
            and (latest.expires_at is None or latest.expires_at > timezone.now())
        )
        permissions[public_key] = {
            'enabled': enabled,
            'scope': scope,
            'policy_version': latest.policy_version if latest else None,
            'updated_at': latest.recorded_at if latest else None,
        }
    return {
        'permissions': permissions,
        'flat': {k: v['enabled'] for k, v in permissions.items()},
        'data_shared_disclosure': DATA_SHARED_DISCLOSURE,
    }


@api({'GET', 'PATCH'}, {'user'})
def safety_consent(request):
    user = request.api_user
    if request.method == 'GET':
        return respond(request, _serialize_safety_consents(user))

    allowed_keys = set(SAFETY_CONSENT_MAPPING.keys()) | {'policy_version'}
    data = body(request, allowed_keys)
    updates = {k: v for k, v in data.items() if k in SAFETY_CONSENT_MAPPING}
    if not updates:
        fail(422, 'VALIDATION_ERROR', 'At least one consent flag is required.')
    policy_version = text_value(data.get('policy_version', 'safety-privacy-v1.0'), 'policy_version', 64)

    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        for public_key, raw_val in updates.items():
            enable = boolean(raw_val, public_key)
            scope = SAFETY_CONSENT_MAPPING[public_key]
            action = 'grant' if enable else 'revoke'
            UserConsent.objects.create(
                user=user,
                scope=scope,
                action=action,
                policy_version=policy_version,
            )
            if not enable:
                if scope == 'ai_journal':
                    AnalysisRun.objects.filter(
                        user=user, status='completed', sources__journal__isnull=False
                    ).update(status='outdated')
                if scope in {'trusted_contact_auto_alert', EMAIL_ALERT_SCOPE}:
                    channel = 'EMAIL' if scope == EMAIL_ALERT_SCOPE else 'SMS'
                    suppressed = _suppress_all_pending_alerts_for_user(user, 'GLOBAL_AUTO_ALERT_CONSENT_REVOKED', channel=channel)
                    RiskActionLog.objects.create(
                        case=None,
                        user=user,
                        actor=user,
                        actor_role='user',
                        action_type='CONSENT_REVOKED',
                        details={'scope': scope, 'suppressed_outbox_count': suppressed},
                    )
                elif scope in {'journal_safety_analysis', 'cross_source_risk_analysis', 'human_review_disclosure'}:
                    RiskActionLog.objects.create(
                        case=None,
                        user=user,
                        actor=user,
                        actor_role='user',
                        action_type='CONSENT_REVOKED',
                        details={'scope': scope},
                    )
    return respond(request, _serialize_safety_consents(user))


@api({'GET'}, {'user', 'support', 'safety_moderator', 'admin'})
def safety_notifications(request):
    user = request.api_user
    qs = Notification.objects.filter(user=user).order_by('-created_at', '-id')
    if request.GET.get('unread_only', 'false') == 'true':
        qs = qs.filter(is_read=False)
    paged = page(
        request,
        qs,
        lambda n: {
            'id': str(n.id),
            'notification_type': n.notification_type,
            'title': n.title,
            'safe_message': n.safe_message,
            'is_read': n.is_read,
            'created_at': n.created_at,
        },
    )
    paged['unread_count'] = Notification.objects.filter(user=user, is_read=False).count()
    if user.role == 'user':
        recent_outbox = AlertOutbox.objects.filter(
            case__user=user,
            recipient_type='TRUSTED_CONTACT',
            channel__in=('SMS', 'EMAIL'),
        ).order_by('-created_at')[:10]
        paged['trusted_contact_alerts'] = [
            {
                'id': str(o.id),
                'channel': o.channel,
                'status': o.status,
                'delivery_mode': o.delivery_mode,
                'created_at': o.created_at,
                'sent_at': o.sent_at,
                'delivered_at': o.delivered_at,
            }
            for o in recent_outbox
        ]
    return respond(request, paged)


# --- Admin & Safety Moderator Risk Management Center Endpoints ---

@api({'GET'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_cases(request):
    viewer = request.api_user
    qs = RiskCase.objects.select_related('user', 'assigned_moderator').order_by('-created_at', '-id')

    if status := request.GET.get('status'):
        if status == 'ACTIVE':
            qs = qs.exclude(status='RESOLVED')
        else:
            qs = qs.filter(status=choice(status, set(CASE_STATUSES), 'status'))
    if priority := request.GET.get('priority'):
        qs = qs.filter(current_priority=choice(priority, {'SUPPORT', 'UNCERTAIN', 'URGENT'}, 'priority'))
    if assigned := request.GET.get('assigned'):
        if assigned == 'me':
            qs = qs.filter(assigned_moderator=viewer)
        elif assigned == 'unassigned':
            qs = qs.filter(assigned_moderator__isnull=True)
    if request.GET.get('overdue') == 'true':
        overdue_min = int(getattr(settings, 'RISK_CASE_OVERDUE_ACK_MINUTES', 15))
        qs = qs.filter(
            status='OPEN',
            acknowledged_at__isnull=True,
            created_at__lte=timezone.now() - timedelta(minutes=overdue_min),
        )

    paged = page(request, qs, lambda c: serialize_case_summary(c, viewer), default_limit=20)
    paged['metrics'] = compute_dashboard_metrics()
    paged['available_moderators'] = [
        {'id': str(m.id), 'display_name': m.display_name, 'role': m.role}
        for m in User.objects.filter(role__in=MODERATOR_ROLES, status='active').order_by('display_name')
    ]
    paged['viewer_role'] = viewer.role
    return respond(request, paged)


@api({'GET', 'PATCH'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_detail(request, case_id):
    viewer = request.api_user
    cid = parse_uuid(case_id)
    if request.method == 'GET':
        case = RiskCase.objects.select_related('user', 'assigned_moderator').filter(id=cid).first()
        if case is None:
            fail(404, 'NOT_FOUND')
        return respond(request, serialize_case_detail(case, viewer))

    return _update_risk_case(request, cid)


@api({'GET'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_metrics(request):
    return respond(request, compute_dashboard_metrics())


@api({'PATCH'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_update(request, case_id):
    return _update_risk_case(request, parse_uuid(case_id))


def _update_risk_case(request, cid):
    viewer = request.api_user
    data = body(request, {'status', 'moderator_note', 'support_action'})
    if not data:
        fail(422, 'VALIDATION_ERROR')
    new_status = data.get('status')
    if new_status is not None:
        choice(new_status, {'ACKNOWLEDGED', 'IN_PROGRESS', 'FOLLOW_UP'}, 'status')
    mod_note = (
        text_value(data['moderator_note'], 'moderator_note', 4000, blank=True)
        if 'moderator_note' in data
        else None
    )
    sup_action = (
        text_value(data['support_action'], 'support_action', 500)
        if data.get('support_action')
        else None
    )
    updated = update_case_progress(
        cid,
        viewer,
        new_status=new_status,
        moderator_note=mod_note,
        support_action=sup_action,
    )
    return respond(request, serialize_case_detail(updated, viewer))


@api({'POST'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_acknowledge(request, case_id):
    body(request, set())
    case = acknowledge_case(parse_uuid(case_id), request.api_user)
    return respond(request, serialize_case_detail(case, request.api_user))


@api({'POST'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_assign(request, case_id):
    data = body(request, {'moderator_id'}, {'moderator_id'})
    case = assign_case(parse_uuid(case_id), parse_uuid(data['moderator_id']), request.api_user)
    return respond(request, serialize_case_detail(case, request.api_user))


@api({'POST'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_resolve(request, case_id):
    data = body(request, {'resolution_code', 'resolution_note'}, {'resolution_code'})
    code = choice(data['resolution_code'], set(RESOLUTION_CODES), 'resolution_code')
    note = text_value(data.get('resolution_note', ''), 'resolution_note', 2000, blank=True)
    case = resolve_case(parse_uuid(case_id), request.api_user, resolution_code=code, resolution_note=note)
    return respond(request, serialize_case_detail(case, request.api_user))


@api({'POST'}, {'safety_moderator', 'support', 'admin'})
def admin_risk_case_reopen(request, case_id):
    body(request, set())
    case = reopen_case(parse_uuid(case_id), request.api_user)
    return respond(request, serialize_case_detail(case, request.api_user))


@api({'POST'})
def sms_delivery_webhook(request):
    """Signed webhook endpoint for asynchronous SMS provider delivery receipts."""
    raw_bytes = request.body
    signature = request.headers.get('X-MindCare-Webhook-Signature', '')
    timestamp = request.headers.get('X-MindCare-Webhook-Timestamp', '')
    if not verify_webhook_signature(signature=signature, timestamp=timestamp, raw_body=raw_bytes):
        fail(401, 'INVALID_WEBHOOK_SIGNATURE', 'Webhook signature verification failed.')

    data = body(request, {'provider_message_id', 'status', 'error_code'}, {'provider_message_id', 'status'})
    msg_id = text_value(data['provider_message_id'], 'provider_message_id', 192)
    status_str = text_value(data['status'], 'status', 32)
    err_code = text_value(data.get('error_code', ''), 'error_code', 128, blank=True)

    updated = apply_sms_delivery_receipt(
        provider_message_id=msg_id,
        delivery_status=status_str,
        error_code=err_code,
    )
    if updated is None:
        fail(404, 'MESSAGE_NOT_FOUND')
    return respond(request, {'outbox_id': str(updated.id), 'status': updated.status})
