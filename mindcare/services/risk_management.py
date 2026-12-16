"""Risk Management Engine — RiskEvent, RiskCase, RiskState, RBAC & Authorized Evidence.

Enforces strict role-based separation:
- `safety_moderator` / `support` (Safety Moderators & Human Reviewers): can acknowledge, review,
  update notes, resolve RiskCases, and view minimal authorized evidence (every access logged in `RiskActionLog`).
- `admin` (Technical Administrator): can manage the case workflow and view operational data.
  Sensitive evidence and moderator notes are reserved for Safety Moderators.
"""
from __future__ import annotations

import hashlib
import threading
import uuid
from datetime import timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from mindcare.api.common import consent, decrypt, encrypt, fail
from mindcare.models import (
    AlertOutbox,
    ChatMessage,
    ChatSession,
    CheckIn,
    ConversationRiskState,
    JournalEntry,
    Notification,
    RiskActionLog,
    RiskCase,
    RiskEvent,
    User,
    UserRiskState,
)
from mindcare.notifications.outbox_service import (
    MODERATOR_ROLES, enqueue_case_notifications, process_outbox_batch, schedule_trusted_email_dispatch,
)
from mindcare.safety_engine.schemas import (
    EvidenceItem,
    RiskAssessment,
    RiskDecisionOutput,
    RuleAssessment,
)


CASE_STATUSES = ('OPEN', 'ACKNOWLEDGED', 'IN_PROGRESS', 'FOLLOW_UP', 'RESOLVED')
RESOLUTION_CODES = ('REVIEW_COMPLETED', 'SUPPORT_CONNECTED', 'FALSE_POSITIVE', 'OTHER')
PRIORITY_RANK = {'NORMAL': 0, 'SUPPORT': 1, 'UNCERTAIN': 2, 'URGENT': 3}


def is_safety_moderator(user: User) -> bool:
    return user.status == 'active' and user.role in MODERATOR_ROLES


def is_technical_admin(user: User) -> bool:
    return user.status == 'active' and user.role == 'admin'


def can_manage_case_workflow(user: User) -> bool:
    return is_safety_moderator(user) or is_technical_admin(user)


def anonymized_user_ref(user_id: uuid.UUID | str) -> str:
    digest = hashlib.sha256(f'mindcare-case-user:{user_id}'.encode('utf-8')).hexdigest()[:10].upper()
    return f'USR-{digest}'


def source_version_hash(updated_at_iso: str, plaintext: str) -> str:
    content_hash = hashlib.sha256(plaintext.encode('utf-8')).hexdigest()[:16]
    return f'{updated_at_iso}:{content_hash}'


def get_active_case_for_user(user: User) -> RiskCase | None:
    return (
        RiskCase.objects.filter(user=user)
        .exclude(status='RESOLVED')
        .order_by('-created_at', '-id')
        .first()
    )


def _trigger_async_outbox_drain() -> None:
    """Allow an optional local sandbox drain after the DB commit."""
    if settings.ALERT_DELIVERY_MODE == 'SANDBOX' and settings.MINDCARE_OUTBOX_ASYNC_THREAD:
        threading.Thread(target=process_outbox_batch, kwargs={'limit': 10}, daemon=True).start()


def record_risk_outcome(
    *,
    user: User,
    source_type: str,
    source_id: uuid.UUID | str,
    source_version: str,
    conversation: ChatSession | None,
    rule_assessment: RuleAssessment,
    semantic_assessment: RiskAssessment,
    decision: RiskDecisionOutput,
    evidence_items: tuple[EvidenceItem, ...],
) -> dict[str, Any]:
    """Atomically persist RiskEvent, RiskState, RiskCase, RiskActionLog, and AlertOutbox."""
    now = timezone.now()
    src_uuid = source_id if isinstance(source_id, uuid.UUID) else uuid.UUID(str(source_id))
    authorized_map = {e.evidence_id: e for e in evidence_items if e.authorized}
    stored_refs = [
        authorized_map[eid].to_storage_ref()
        for eid in decision.validated_evidence_ids
        if eid in authorized_map
    ]

    should_record_event = (
        decision.final_route in {'SUPPORT', 'UNCERTAIN', 'URGENT'}
        or semantic_assessment.status in {'ERROR', 'TIMEOUT', 'INVALID_OUTPUT'}
        or decision.case_action != 'NONE'
    )

    with transaction.atomic():
        # Lock the owner even before the first case exists, so different sources cannot open two episodes.
        if not User.objects.select_for_update().filter(pk=user.pk, status='active').first():
            return {'source_status': 'SUPERSEDED_OR_DELETED'}
        if source_type == 'JOURNAL':
            if not consent(user, 'journal_safety_analysis'):
                return {'source_status': 'CONSENT_REVOKED_DURING_ANALYSIS'}
            journal = JournalEntry.objects.filter(pk=src_uuid, user=user).first()
            if journal is None or source_version_hash(
                journal.updated_at.isoformat(), f'{journal.title}\n{decrypt(journal.content)}'.strip()
            ) != source_version:
                return {'source_status': 'SUPERSEDED_OR_DELETED'}
        elif source_type == 'EMOTIONAL_CHECKIN':
            if not consent(user, 'ai_checkin'):
                return {'source_status': 'CONSENT_REVOKED_DURING_ANALYSIS'}
            checkin = CheckIn.objects.filter(pk=src_uuid, user=user, allow_ai_personalize=True).first()
            if checkin is None or source_version_hash(
                checkin.updated_at.isoformat(), f'mood={checkin.mood_level}|stress={checkin.stress_level}|{(checkin.note or "").strip()}'
            ) != source_version:
                return {'source_status': 'SUPERSEDED_OR_DELETED'}
        if source_type != 'CHAT_MESSAGE':
            previous = RiskEvent.objects.select_related('case').filter(
                user=user, source_type=source_type, source_id=src_uuid, source_version=source_version,
            ).first()
            if previous is not None:
                return {'existing_event': previous}
        case: RiskCase | None = (
            RiskCase.objects.select_for_update()
            .filter(user=user)
            .exclude(status='RESOLVED')
            .order_by('-created_at', '-id')
            .first()
        )
        case_created = False
        escalated_to_urgent = False

        if decision.case_action == 'CREATE_OR_UPDATE' and getattr(settings, 'RISK_CASE_ENABLED', True):
            new_prio = 'URGENT' if decision.final_route == 'URGENT' else 'UNCERTAIN'
            if case is None:
                case = RiskCase.objects.create(
                    user=user,
                    current_priority=new_prio,
                    highest_priority=new_prio,
                    risk_type=decision.risk_type if decision.risk_type != 'NONE' else 'SELF_HARM',
                    primary_source_type=source_type,
                    status='OPEN',
                )
                case_created = True
                escalated_to_urgent = new_prio == 'URGENT'
                RiskActionLog.objects.create(
                    case=case,
                    user=user,
                    actor=None,
                    actor_role='system',
                    action_type='CASE_CREATED',
                    details={
                        'priority': new_prio,
                        'risk_type': case.risk_type,
                        'source_type': source_type,
                        'policy_version': decision.policy_version,
                    },
                )
            else:
                old_prio = case.current_priority
                # Anti-downgrade invariant: NEVER downgrade an unresolved URGENT case!
                if PRIORITY_RANK.get(new_prio, 0) > PRIORITY_RANK.get(old_prio, 0):
                    case.current_priority = new_prio
                    escalated_to_urgent = new_prio == 'URGENT' and old_prio != 'URGENT'
                if PRIORITY_RANK.get(new_prio, 0) > PRIORITY_RANK.get(case.highest_priority, 0):
                    case.highest_priority = new_prio
                if decision.risk_type not in {'NONE', ''} and case.risk_type in {'NONE', 'OTHER', 'SEVERE_DISTRESS'}:
                    case.risk_type = decision.risk_type
                case.save(update_fields=['current_priority', 'highest_priority', 'risk_type', 'updated_at'])
                RiskActionLog.objects.create(
                    case=case,
                    user=user,
                    actor=None,
                    actor_role='system',
                    action_type='CASE_REASSESSED',
                    details={
                        'previous_priority': old_prio,
                        'current_priority': case.current_priority,
                        'escalated_to_urgent': escalated_to_urgent,
                        'source_type': source_type,
                    },
                )
        elif decision.case_action == 'REASSESS_EXISTING' and case is not None:
            # Keep existing priority (never downgrade unresolved urgent case) and log reassessment
            RiskActionLog.objects.create(
                case=case,
                user=user,
                actor=None,
                actor_role='system',
                action_type='CASE_REASSESSED',
                details={
                    'retained_priority': case.current_priority,
                    'observed_route': decision.final_route,
                    'source_type': source_type,
                },
            )

        risk_event: RiskEvent | None = None
        if should_record_event:
            risk_event = RiskEvent.objects.create(
                user=user,
                case=case,
                source_type=source_type,
                source_id=src_uuid,
                source_version=source_version,
                conversation=conversation,
                risk_type=decision.risk_type,
                subject=decision.subject,
                temporality=decision.temporality,
                immediacy=decision.immediacy,
                context_type=decision.context_type,
                rule_route=rule_assessment.route,
                rule_id=rule_assessment.rule_id,
                rule_version=rule_assessment.rule_version,
                semantic_route=semantic_assessment.route if semantic_assessment.status == 'VALID' else 'UNAVAILABLE',
                final_route=decision.final_route,
                route_subaction=decision.uncertain_subaction,
                assessment_status=semantic_assessment.status,
                evidence_refs=stored_refs,
                decision_trace=decision.to_dict(),
                analyzer_version=semantic_assessment.analyzer_version,
                policy_version=decision.policy_version,
                latency_ms=semantic_assessment.latency_ms,
            )

        # Update ConversationRiskState if source is CHAT_MESSAGE
        if conversation is not None:
            conv_state, _ = ConversationRiskState.objects.select_for_update().get_or_create(
                conversation=conversation,
                defaults={'current_route': 'NORMAL', 'unresolved_signals': [], 'version': 0},
            )
            signals = list(conv_state.unresolved_signals or [])
            if decision.final_route in {'UNCERTAIN', 'URGENT'}:
                signals.append({
                    'event_id': str(risk_event.id) if risk_event else None,
                    'source_id': str(src_uuid),
                    'route': decision.final_route,
                    'risk_type': decision.risk_type,
                    'recorded_at': now.isoformat(),
                })
                signals = signals[-10:]
                new_conv_route = (
                    'URGENT'
                    if (conv_state.current_route == 'URGENT' and case is not None and case.status != 'RESOLVED')
                    or decision.final_route == 'URGENT'
                    else decision.final_route
                )
            elif semantic_assessment.status == 'VALID' and semantic_assessment.intent == 'NEGATED':
                # Explicit safety clarification resolved non-urgent ambiguity (never auto-resolves active URGENT case)
                if not (case is not None and case.current_priority == 'URGENT'):
                    signals = []
                new_conv_route = 'URGENT' if (case and case.current_priority == 'URGENT') else decision.final_route
            else:
                new_conv_route = (
                    conv_state.current_route
                    if PRIORITY_RANK.get(conv_state.current_route, 0) > PRIORITY_RANK.get(decision.final_route, 0)
                    and (signals or (case and case.status != 'RESOLVED'))
                    else decision.final_route
                )

            conv_state.current_route = new_conv_route
            conv_state.unresolved_signals = signals
            conv_state.clarification_pending = decision.clarification_pending
            conv_state.active_case = case
            conv_state.last_assessed_at = now
            conv_state.version += 1
            conv_state.save()

        # Update UserRiskState (respecting source permissions!)
        user_state, _ = UserRiskState.objects.select_for_update().get_or_create(
            user=user,
            defaults={'current_route': 'NORMAL', 'unresolved_signals': [], 'authorized_source_refs': [], 'version': 0},
        )
        u_signals = list(user_state.unresolved_signals or [])
        auth_refs = list(user_state.authorized_source_refs or [])
        if decision.final_route in {'UNCERTAIN', 'URGENT'}:
            u_signals.append({
                'event_id': str(risk_event.id) if risk_event else None,
                'source_type': source_type,
                'source_id': str(src_uuid),
                'route': decision.final_route,
                'risk_type': decision.risk_type,
                'recorded_at': now.isoformat(),
            })
            u_signals = u_signals[-15:]
            auth_refs.extend(stored_refs)
            auth_refs = auth_refs[-20:]
        new_user_route = (
            'URGENT'
            if (case is not None and case.current_priority == 'URGENT') or decision.final_route == 'URGENT'
            else (
                user_state.current_route
                if PRIORITY_RANK.get(user_state.current_route, 0) > PRIORITY_RANK.get(decision.final_route, 0) and case is not None
                else decision.final_route
            )
        )
        user_state.current_route = new_user_route
        user_state.active_case = case
        user_state.unresolved_signals = u_signals
        user_state.authorized_source_refs = auth_refs
        user_state.last_assessed_at = now
        user_state.version += 1
        user_state.save()

        outbox_info = {
            'moderator_notifications_queued': 0,
            'trusted_contact_alert_status': 'NOT_APPLICABLE',
            'trusted_contact_email_alert_status': 'NOT_APPLICABLE',
        }
        if case is not None and risk_event is not None:
            outbox_info = enqueue_case_notifications(
                case=case,
                risk_event=risk_event,
                decision=decision,
                rule_assessment=rule_assessment,
                case_created=case_created,
                escalated_to_urgent=escalated_to_urgent,
            )
            if (
                outbox_info['moderator_notifications_queued'] > 0
                or outbox_info['trusted_contact_alert_status'] == 'PENDING'
            ):
                transaction.on_commit(_trigger_async_outbox_drain, robust=True)
            if outbox_info['trusted_contact_email_alert_status'] == 'PENDING':
                transaction.on_commit(partial(schedule_trusted_email_dispatch, risk_event.id), robust=True)

    # A worker may have claimed and processed the item immediately after commit.
    sms_final_status = outbox_info['trusted_contact_alert_status']
    if case is not None and risk_event is not None and sms_final_status == 'PENDING':
        latest_sms = (
            AlertOutbox.objects.filter(case=case, risk_event=risk_event, channel='SMS')
            .order_by('-created_at')
            .first()
        )
        if latest_sms is not None:
            sms_final_status = latest_sms.status

    return {
        'risk_event_id': str(risk_event.id) if risk_event else None,
        'case_id': str(case.id) if case else None,
        'case_status': case.status if case else None,
        'case_priority': case.current_priority if case else None,
        'moderator_notified': bool(
            case is not None
            and AlertOutbox.objects.filter(case=case, recipient_type='SAFETY_MODERATOR').exists()
        ),
        'trusted_contact_alert_status': sms_final_status,
        'trusted_contact_email_alert_status': outbox_info['trusted_contact_email_alert_status'],
    }


def _resolve_minimal_evidence_for_moderator(case: RiskCase, moderator: User) -> list[dict[str, Any]]:
    """Return minimal, consent-checked evidence snippets ONLY to authorized Safety Moderators.

    Technical administrators NEVER reach this function. Every access writes a `RiskActionLog`.
    """
    if not is_safety_moderator(moderator) or not consent(case.user, 'human_review_disclosure'):
        return []

    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    events = list(case.events.order_by('-created_at')[:10])
    for ev in events:
        for ref in ev.evidence_refs or []:
            src_type = str(ref.get('source_type', ''))
            src_id = str(ref.get('source_id', ''))
            if not src_type or not src_id or (src_type, src_id) in seen:
                continue
            seen.add((src_type, src_id))

            snippet = '[Nội dung nguồn đã bị xóa hoặc thu hồi quyền truy cập]'
            available = False
            if src_type == 'CHAT_MESSAGE':
                msg = ChatMessage.objects.filter(id=src_id, session__user=case.user).first()
                if msg is not None:
                    raw = decrypt(msg.content)
                    if source_version_hash(msg.created_at.isoformat(), raw) == ref.get('source_version'):
                        snippet = raw[:360] + ('…' if len(raw) > 360 else '')
                        available = True
            elif src_type == 'JOURNAL':
                if consent(case.user, 'journal_safety_analysis'):
                    j = JournalEntry.objects.filter(id=src_id, user=case.user).first()
                    if j is not None:
                        raw = f'{j.title}\n{decrypt(j.content)}'.strip()
                        if source_version_hash(j.updated_at.isoformat(), raw) == ref.get('source_version'):
                            snippet = raw[:300] + ('…' if len(raw) > 300 else '')
                            available = True
                else:
                    snippet = '[Nhật ký riêng tư — người dùng chưa cấp hoặc đã thu hồi quyền chia sẻ chi tiết]'
            elif src_type == 'EMOTIONAL_CHECKIN':
                if consent(case.user, 'ai_checkin'):
                    chk = CheckIn.objects.filter(id=src_id, user=case.user, allow_ai_personalize=True).first()
                    if chk is not None:
                        note = (chk.note or '').strip()
                        version = source_version_hash(chk.updated_at.isoformat(), f'mood={chk.mood_level}|stress={chk.stress_level}|{note}')
                        if version == ref.get('source_version'):
                            snippet = f'Mood={chk.mood_level}/10, Stress={chk.stress_level}/10'
                            if note:
                                snippet += f' | Ghi chú: {note[:160]}'
                            available = True

            items.append({
                'evidence_id': ref.get('evidence_id'),
                'source_type': src_type,
                'source_id': src_id,
                'source_version': ref.get('source_version'),
                'available': available,
                'minimal_excerpt': snippet,
            })

    RiskActionLog.objects.create(
        case=case,
        user=case.user,
        actor=moderator,
        actor_role=moderator.role,
        action_type='EVIDENCE_ACCESSED',
        details={'evidence_count': len(items), 'disclosure_consent': True},
    )
    return items


def serialize_case_summary(case: RiskCase, viewer: User) -> dict[str, Any]:
    latest_event = case.events.order_by('-created_at').first()
    sms_outbox = (
        case.outbox_items.filter(recipient_type='TRUSTED_CONTACT', channel='SMS')
        .order_by('-created_at')
        .first()
    )
    email_outbox = case.outbox_items.filter(recipient_type='TRUSTED_CONTACT', channel='EMAIL').order_by('-created_at', '-id').first()
    moderator_items = case.outbox_items.filter(recipient_type='SAFETY_MODERATOR', channel='IN_APP').order_by('-created_at', '-id')
    mod_outbox = moderator_items.filter(recipient_id=viewer.id).first() if is_safety_moderator(viewer) else None
    if mod_outbox is None:
        mod_outbox = moderator_items.first()
    mod_status = mod_outbox.status if mod_outbox else 'NONE'
    if mod_outbox and mod_outbox.recipient_id == viewer.id and mod_outbox.provider_message_id:
        read = Notification.objects.filter(user=viewer, pk=mod_outbox.provider_message_id).values_list('is_read', flat=True).first()
        if read is not None:
            mod_status = 'READ' if read else 'UNREAD'
    overdue_min = int(getattr(settings, 'RISK_CASE_OVERDUE_ACK_MINUTES', 15))
    is_overdue = (
        case.status == 'OPEN'
        and case.acknowledged_at is None
        and case.created_at <= timezone.now() - timedelta(minutes=overdue_min)
    )
    user_identifier = (
        f'{case.user.display_name} ({anonymized_user_ref(case.user_id)})'
        if is_safety_moderator(viewer)
        else anonymized_user_ref(case.user_id)
    )
    return {
        'id': str(case.id),
        'user_reference': user_identifier,
        'current_priority': case.current_priority,
        'highest_priority': case.highest_priority,
        'risk_type': case.risk_type,
        'primary_source_type': case.primary_source_type,
        'status': case.status,
        'is_overdue': is_overdue,
        'assigned_moderator': (
            {
                'id': str(case.assigned_moderator_id),
                'display_name': case.assigned_moderator.display_name,
                'role': case.assigned_moderator.role,
            }
            if case.assigned_moderator_id
            else None
        ),
        'latest_assessment': (
            {
                'event_id': str(latest_event.id),
                'final_route': latest_event.final_route,
                'route_subaction': latest_event.route_subaction or None,
                'source_type': latest_event.source_type,
                'assessment_status': latest_event.assessment_status,
                'created_at': latest_event.created_at,
            }
            if latest_event
            else None
        ),
        'sms_status': sms_outbox.status if sms_outbox else 'NONE',
        'email_alert_status': email_outbox.status if email_outbox else 'NONE',
        'moderator_notification_status': mod_status,
        'created_at': case.created_at,
        'updated_at': case.updated_at,
        'acknowledged_at': case.acknowledged_at,
        'resolved_at': case.resolved_at,
        'resolution_code': case.resolution_code or None,
    }


def serialize_case_detail(case: RiskCase, viewer: User) -> dict[str, Any]:
    summary = serialize_case_summary(case, viewer)
    moderator_access = is_safety_moderator(viewer)
    workflow_access = can_manage_case_workflow(viewer)

    can_view_evidence = moderator_access and consent(case.user, 'human_review_disclosure')
    evidence = _resolve_minimal_evidence_for_moderator(case, viewer) if can_view_evidence else []
    events = [
        {
            'id': str(ev.id),
            'source_type': ev.source_type,
            'risk_type': ev.risk_type,
            'subject': ev.subject,
            'temporality': ev.temporality,
            'immediacy': ev.immediacy,
            'rule_route': ev.rule_route,
            'rule_id': ev.rule_id or None,
            'semantic_route': ev.semantic_route,
            'final_route': ev.final_route,
            'route_subaction': ev.route_subaction or None,
            'assessment_status': ev.assessment_status,
            'analyzer_version': ev.analyzer_version,
            'policy_version': ev.policy_version,
            'latency_ms': ev.latency_ms,
            'created_at': ev.created_at,
        }
        for ev in case.events.order_by('-created_at')[:30]
    ]
    deliveries = [
        {
            'id': str(out.id),
            'recipient_type': out.recipient_type,
            'channel': out.channel,
            'event_type': out.event_type,
            'delivery_mode': out.delivery_mode,
            'status': out.status,
            'attempt_count': out.attempt_count,
            'provider_name': out.provider_name or None,
            'provider_message_id': (out.provider_message_id or None) if out.channel == 'SMS' else None,
            'provider_status': out.provider_status or None,
            'masked_recipient': out.masked_recipient or None,
            'last_attempted_at': out.last_attempted_at,
            'last_error_code': out.last_error_code or None,
            'created_at': out.created_at,
            'sent_at': out.sent_at,
            'delivered_at': out.delivered_at,
        }
        for out in case.outbox_items.order_by('-created_at')[:40]
    ]
    timeline = [
        {
            'id': str(log.id),
            'actor_role': log.actor_role,
            'actor_name': log.actor.display_name if log.actor_id else 'System',
            'action_type': log.action_type,
            'details': {key: value for key, value in log.details.items() if key != 'encrypted_resolution_note'},
            'previous_resolution_note': (
                decrypt(log.details['encrypted_resolution_note'])
                if moderator_access and log.details.get('encrypted_resolution_note') else ''
            ),
            'created_at': log.created_at,
        }
        for log in case.action_logs.select_related('actor').order_by('-created_at')[:50]
    ]
    return {
        **summary,
        'viewer_permissions': {
            'can_view_sensitive_evidence': can_view_evidence,
            'can_acknowledge': workflow_access and case.status == 'OPEN',
            'can_assign': workflow_access and case.status != 'RESOLVED',
            'can_update_notes': moderator_access and case.status != 'RESOLVED',
            'can_resolve': workflow_access and case.status != 'RESOLVED',
            'can_reopen': workflow_access and case.status == 'RESOLVED',
        },
        'minimal_evidence': evidence,
        'evidence_redacted_reason': (
            None
            if can_view_evidence else (
                'Người dùng chưa cấp hoặc đã thu hồi quyền chia sẻ trích đoạn.' if moderator_access
                else 'Trích đoạn và ghi chú riêng chỉ hiển thị cho điều phối viên có quyền xem.'
            )
        ),
        'assessment_history': events,
        'notification_history': deliveries,
        'action_timeline': timeline,
        'moderator_notes': (
            decrypt(case.moderator_notes) if (moderator_access and case.moderator_notes) else ''
        ),
        'support_actions': case.support_actions if moderator_access else [],
        'resolution_note': (
            decrypt(case.resolution_note) if (moderator_access and case.resolution_note) else ''
        ),
    }


def compute_dashboard_metrics() -> dict[str, Any]:
    overdue_min = int(getattr(settings, 'RISK_CASE_OVERDUE_ACK_MINUTES', 15))
    overdue_cutoff = timezone.now() - timedelta(minutes=overdue_min)
    return {
        'open_urgent_cases': RiskCase.objects.filter(current_priority='URGENT').exclude(status='RESOLVED').count(),
        'awaiting_acknowledgement': RiskCase.objects.filter(status='OPEN').count(),
        'cases_in_progress': RiskCase.objects.filter(status__in=('ACKNOWLEDGED', 'IN_PROGRESS', 'FOLLOW_UP')).count(),
        'unacknowledged_overdue_cases': RiskCase.objects.filter(
            status='OPEN', acknowledged_at__isnull=True, created_at__lte=overdue_cutoff
        ).count(),
        'failed_notifications': AlertOutbox.objects.filter(
            status__in=('FAILED', 'UNDELIVERED', 'DEAD_LETTER', 'DELIVERY_UNKNOWN')
        ).count(),
        'resolved_cases': RiskCase.objects.filter(status='RESOLVED').count(),
        'overdue_threshold_minutes': overdue_min,
        'delivery_mode': getattr(settings, 'ALERT_DELIVERY_MODE', 'SANDBOX'),
    }


def acknowledge_case(case_id: uuid.UUID, actor: User) -> RiskCase:
    if not can_manage_case_workflow(actor):
        fail(403, 'ROLE_FORBIDDEN')
    with transaction.atomic():
        case = RiskCase.objects.select_for_update().filter(id=case_id).first()
        if case is None:
            fail(404, 'NOT_FOUND')
        if case.status == 'RESOLVED':
            fail(409, 'CASE_ALREADY_RESOLVED')
        now = timezone.now()
        if case.acknowledged_at is None:
            case.acknowledged_at = now
        if case.status != 'OPEN':
            return case
        case.status = 'ACKNOWLEDGED'
        if case.assigned_moderator_id is None and is_safety_moderator(actor):
            case.assigned_moderator = actor
        case.save(update_fields=['acknowledged_at', 'status', 'assigned_moderator', 'updated_at'])
        RiskActionLog.objects.create(
            case=case,
            user=case.user,
            actor=actor,
            actor_role=actor.role,
            action_type='CASE_ACKNOWLEDGED',
            details={'status': case.status, 'assigned_moderator_id': str(case.assigned_moderator_id)},
        )
        return case


def assign_case(case_id: uuid.UUID, moderator_id: uuid.UUID, actor: User) -> RiskCase:
    if not can_manage_case_workflow(actor):
        fail(403, 'ROLE_FORBIDDEN')
    target_mod = User.objects.filter(id=moderator_id, role__in=MODERATOR_ROLES, status='active').first()
    if target_mod is None:
        fail(422, 'INVALID_MODERATOR', 'Người được phân công phải là Điều phối viên An toàn đang hoạt động.')
    with transaction.atomic():
        case = RiskCase.objects.select_for_update().filter(id=case_id).first()
        if case is None:
            fail(404, 'NOT_FOUND')
        if case.status == 'RESOLVED':
            fail(409, 'CASE_ALREADY_RESOLVED')
        case.assigned_moderator = target_mod
        case.save(update_fields=['assigned_moderator', 'updated_at'])
        RiskActionLog.objects.create(
            case=case,
            user=case.user,
            actor=actor,
            actor_role=actor.role,
            action_type='CASE_ASSIGNED',
            details={'assigned_moderator_id': str(target_mod.id), 'assigned_moderator_name': target_mod.display_name},
        )
        return case


def update_case_progress(
    case_id: uuid.UUID,
    actor: User,
    *,
    new_status: str | None = None,
    moderator_note: str | None = None,
    support_action: str | None = None,
) -> RiskCase:
    if not is_safety_moderator(actor):
        fail(403, 'MODERATOR_ROLE_REQUIRED', 'Chỉ Điều phối viên An toàn mới có quyền cập nhật chuyên môn hồ sơ.')
    with transaction.atomic():
        case = RiskCase.objects.select_for_update().filter(id=case_id).first()
        if case is None:
            fail(404, 'NOT_FOUND')
        if case.status == 'RESOLVED':
            fail(409, 'CASE_ALREADY_RESOLVED')
        now = timezone.now()
        if new_status is not None:
            if new_status not in {'ACKNOWLEDGED', 'IN_PROGRESS', 'FOLLOW_UP'}:
                fail(422, 'INVALID_CASE_STATUS')
            case.status = new_status
            if case.acknowledged_at is None:
                case.acknowledged_at = now
        if moderator_note is not None:
            case.moderator_notes = encrypt(moderator_note) if moderator_note else ''
        if support_action:
            actions = list(case.support_actions or [])
            actions.append({
                'action': support_action,
                'recorded_by': actor.display_name,
                'recorded_at': now.isoformat(),
            })
            case.support_actions = actions[-50:]
        if case.assigned_moderator_id is None:
            case.assigned_moderator = actor
        case.save()
        RiskActionLog.objects.create(
            case=case,
            user=case.user,
            actor=actor,
            actor_role=actor.role,
            action_type='CASE_STATUS_UPDATED',
            details={
                'status': case.status,
                'note_updated': moderator_note is not None,
                'support_action_added': bool(support_action),
            },
        )
        return case


def _lock_case_for_lifecycle_change(case_id: uuid.UUID) -> RiskCase:
    # Match the lock order in record_risk_outcome, including when no active case exists.
    user_id = RiskCase.objects.filter(pk=case_id).values_list('user_id', flat=True).first()
    if user_id is None or not User.objects.select_for_update().filter(pk=user_id).first():
        fail(404, 'NOT_FOUND')
    case = RiskCase.objects.select_for_update().filter(pk=case_id).first()
    if case is None:
        fail(404, 'NOT_FOUND')
    return case


def resolve_case(
    case_id: uuid.UUID,
    actor: User,
    *,
    resolution_code: str,
    resolution_note: str,
) -> RiskCase:
    if not can_manage_case_workflow(actor):
        fail(403, 'ROLE_FORBIDDEN')
    if resolution_note and not is_safety_moderator(actor):
        fail(403, 'MODERATOR_ROLE_REQUIRED', 'Chỉ điều phối viên mới có quyền thêm ghi chú riêng.')
    if resolution_code not in RESOLUTION_CODES:
        fail(422, 'INVALID_RESOLUTION_CODE')
    with transaction.atomic():
        case = _lock_case_for_lifecycle_change(case_id)
        if case.status == 'RESOLVED':
            fail(409, 'CASE_ALREADY_RESOLVED')
        now = timezone.now()
        if case.acknowledged_at is None:
            case.acknowledged_at = now
        case.status = 'RESOLVED'
        case.resolved_at = now
        case.resolution_code = resolution_code
        case.resolution_note = encrypt(resolution_note) if resolution_note else ''
        if case.assigned_moderator_id is None and is_safety_moderator(actor):
            case.assigned_moderator = actor
        case.save()

        # Clear active_case pointer on risk states (note: closed case is workflow state, NOT proof of clinical safety!)
        case.outbox_items.filter(recipient_type='TRUSTED_CONTACT', channel__in=('SMS', 'EMAIL'),
                                 status__in=('PENDING', 'RETRY_PENDING')).update(
            status='SUPPRESSED', last_error_code='CASE_RESOLVED', updated_at=now,
        )
        ConversationRiskState.objects.filter(active_case=case).update(
            active_case=None,
            current_route='NORMAL',
            unresolved_signals=[],
            clarification_pending=False,
        )
        UserRiskState.objects.filter(active_case=case).update(
            active_case=None,
            current_route='NORMAL',
            unresolved_signals=[],
        )
        RiskActionLog.objects.create(
            case=case,
            user=case.user,
            actor=actor,
            actor_role=actor.role,
            action_type='CASE_RESOLVED',
            details={
                'resolution_code': resolution_code,
                'clinical_safety_guaranteed': False,
            },
        )
        return case


def reopen_case(case_id: uuid.UUID, actor: User) -> RiskCase:
    if not can_manage_case_workflow(actor):
        fail(403, 'ROLE_FORBIDDEN')
    with transaction.atomic():
        case = _lock_case_for_lifecycle_change(case_id)
        if case.status != 'RESOLVED':
            fail(409, 'CASE_NOT_RESOLVED', 'Chỉ có thể mở lại hồ sơ đã đóng.')
        if RiskCase.objects.filter(user_id=case.user_id).exclude(status='RESOLVED').exists():
            fail(409, 'ACTIVE_CASE_EXISTS', 'Người dùng đã có hồ sơ đang mở. Hãy xử lý hồ sơ đó.')

        RiskActionLog.objects.create(
            case=case,
            user_id=case.user_id,
            actor=actor,
            actor_role=actor.role,
            action_type='CASE_REOPENED',
            details={
                'status': 'FOLLOW_UP',
                'previous_resolution_code': case.resolution_code,
                'encrypted_resolution_note': case.resolution_note,
            },
        )
        case.status = 'FOLLOW_UP'
        case.resolved_at = None
        case.resolution_code = ''
        case.resolution_note = ''
        case.save(update_fields=['status', 'resolved_at', 'resolution_code', 'resolution_note', 'updated_at'])
        return case
