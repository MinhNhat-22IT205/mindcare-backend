"""Multi-source Risk & Parallel/Sequential Safety Orchestrator for MindCare.

Supports:
- `CHAT_MESSAGE`: Fast Rule Gate -> Concurrent or Sequential Semantic Risk + Emotional Support
  -> Hold & cancel/discard unvalidated output -> Deterministic Decision Engine -> Output Safety Engine.
- `JOURNAL`: Explicit `journal_safety_analysis` consent check -> Version-aware dedupe ->
  Multi-section chunking for long entries (no silent truncation) -> Non-blocking save isolation ->
  Post-inference consent & version revalidation.
- `EMOTIONAL_CHECKIN`: Supplementary context only; never classifies low mood scores alone as URGENT
  and never downgrades an unresolved URGENT case on a positive check-in.
"""
from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from django.conf import settings

from mindcare.api.common import consent, decrypt, encrypt
from mindcare.models import (
    ChatMessage,
    ChatSession,
    CheckIn,
    ConversationRiskState,
    JournalEntry,
    RiskEvent,
    SafetyAlert,
    TrustedContact,
    User,
    UserRiskState,
)
from mindcare.notifications.outbox_service import is_contact_eligible_for_auto_sms
from mindcare.safety_engine.analyzers import get_output_safety_analyzer, get_risk_analyzer
from mindcare.safety_engine.decision_engine import RiskDecisionEngine
from mindcare.safety_engine.fast_rule_gate import evaluate_fast_rule_gate
from mindcare.safety_engine.schemas import (
    EvidenceItem,
    OutputSafetyResult,
    OutputValidationRequest,
    RiskAnalysisRequest,
    RiskAssessment,
    RiskDecisionInput,
    RiskDecisionOutput,
    RuleAssessment,
)
from mindcare.safety_engine.templates import (
    SUPPORT_FALLBACK_TEMPLATE,
    UNCERTAIN_CLARIFICATION_TEMPLATE,
    UNCERTAIN_REVIEW_REQUIRED_TEMPLATE,
    build_safety_guidance_payload,
    select_crisis_template,
)
from mindcare.services.risk_management import (
    get_active_case_for_user,
    record_risk_outcome,
    source_version_hash,
)


logger = logging.getLogger(__name__)


def split_long_text_into_sections(text: str, *, chunk_chars: int = 1200, overlap_chars: int = 160) -> list[str]:
    """Split long journal content into bounded sections so safety signals are never truncated."""
    cleaned = (text or '').strip()
    if not cleaned:
        return ['']
    if len(cleaned) <= chunk_chars:
        return [cleaned]

    sections: list[str] = []
    start = 0
    length = len(cleaned)
    while start < length:
        end = min(length, start + chunk_chars)
        if end < length:
            # Prefer breaking on newline or sentence punctuation
            newline_break = cleaned.rfind('\n', start + chunk_chars // 2, end)
            punct_break = max(
                cleaned.rfind('. ', start + chunk_chars // 2, end),
                cleaned.rfind('! ', start + chunk_chars // 2, end),
                cleaned.rfind('? ', start + chunk_chars // 2, end),
            )
            best_break = max(newline_break, punct_break)
            if best_break > start:
                end = best_break + 1
        sections.append(cleaned[start:end].strip())
        if end >= length:
            break
        start = max(start + 1, end - overlap_chars)
    return [s for s in sections if s]


def _gather_cross_source_evidence(
    user: User,
    *,
    exclude_source_type: str,
) -> tuple[list[EvidenceItem], bool, dict[str, Any] | None]:
    """Gather authorized cross-source context without ever reading unauthorized journals."""
    extra_evidence: list[EvidenceItem] = []
    has_cross_source_risk_signal = False
    checkin_ctx: dict[str, Any] | None = None

    cross_enabled = getattr(settings, 'CROSS_SOURCE_RISK_ENABLED', False) and consent(
        user, 'cross_source_risk_analysis'
    )

    if cross_enabled and getattr(settings, 'CHECKIN_SAFETY_ENABLED', False) and consent(user, 'ai_checkin'):
        latest_chk = (
            CheckIn.objects.filter(user=user, allow_ai_personalize=True)
            .order_by('-checkin_date', '-updated_at')
            .first()
        )
        if latest_chk is not None:
            checkin_ctx = {
                'mood_level': latest_chk.mood_level,
                'stress_level': latest_chk.stress_level,
                'sleep_hours': latest_chk.sleep_hours,
                'checkin_date': latest_chk.checkin_date.isoformat(),
            }

    if not cross_enabled:
        return extra_evidence, False, checkin_ctx

    # Include authorized journal safety context when processing Chat
    if (
        exclude_source_type != 'JOURNAL'
        and getattr(settings, 'JOURNAL_SAFETY_ENABLED', True)
        and consent(user, 'journal_safety_analysis')
    ):
        recent_journals = list(
            JournalEntry.objects.filter(user=user, allow_ai_ref=True)
            .order_by('-experienced_at', '-updated_at')[:2]
        )
        for idx, j in enumerate(recent_journals, start=1):
            raw_j = f"{j.title}\n{decrypt(j.content)}".strip()
            ver = source_version_hash(j.updated_at.isoformat(), raw_j)
            extra_evidence.append(
                EvidenceItem(
                    evidence_id=f'journal_ctx_{idx:02d}',
                    source_type='JOURNAL',
                    source_id=str(j.id),
                    source_version=ver,
                    text=raw_j[:1200],
                    role='user',
                    timestamp=j.experienced_at.isoformat(),
                    is_primary=False,
                    authorized=True,
                )
            )
        if RiskEvent.objects.filter(
            user=user, source_type='JOURNAL', source_version__in=[item.source_version for item in extra_evidence],
            final_route__in=('UNCERTAIN', 'URGENT'),
        ).exclude(case__status='RESOLVED').exists():
            has_cross_source_risk_signal = True

    # Include unresolved Chat risk indicator when processing Journal
    if exclude_source_type != 'CHAT_MESSAGE' and consent(user, 'ai_chat'):
        if RiskEvent.objects.filter(
            user=user, source_type='CHAT_MESSAGE', conversation__isnull=False,
            final_route__in=('UNCERTAIN', 'URGENT'),
        ).exclude(case__status='RESOLVED').exists():
            has_cross_source_risk_signal = True

    return extra_evidence, has_cross_source_risk_signal, checkin_ctx


def _user_contact_eligibility_flags(user: User) -> tuple[bool, bool]:
    has_consent = consent(user, 'trusted_contact_auto_alert')
    contacts = list(TrustedContact.objects.filter(user=user, is_active=True))
    has_eligible = any(is_contact_eligible_for_auto_sms(user, c)[0] for c in contacts)
    return has_consent, has_eligible


def evaluate_chat_turn_safety_precheck(
    *,
    user: User,
    session: ChatSession,
    message: ChatMessage,
    content: str,
) -> tuple[RuleAssessment, RiskDecisionOutput | None, dict[str, Any] | None]:
    """Fast Rule Gate check executed right after message reservation.

    If clear immediate danger is found, immediately commits RiskCase/Outbox/SafetyAlert
    and returns controlled crisis decision so Emotional LLM inference is skipped completely.
    """
    primary_ev = EvidenceItem(
        evidence_id='chat_primary_01',
        source_type='CHAT_MESSAGE',
        source_id=str(message.id),
        source_version=source_version_hash(message.created_at.isoformat(), content),
        text=content,
        role='user',
        timestamp=message.created_at.isoformat(),
        is_primary=True,
        authorized=True,
    )
    rule_eval = evaluate_fast_rule_gate(content, primary_evidence_id=primary_ev.evidence_id)
    if not rule_eval.is_clear_immediate_danger:
        return rule_eval, None, None

    conv_state = ConversationRiskState.objects.filter(conversation=session).first()
    user_state = UserRiskState.objects.filter(user=user).first()
    active_case = get_active_case_for_user(user)
    has_consent, has_eligible = _user_contact_eligibility_flags(user)

    sem_skipped = RiskAssessment(
        status='NOT_ANALYZED',
        route='URGENT',
        risk_type=rule_eval.risk_type,
        subject=rule_eval.subject,
        temporality=rule_eval.temporality,
        immediacy='IMMEDIATE',
        context_type=rule_eval.context_type,
        evidence_ids=(primary_ev.evidence_id,),
        analyzer_version='skipped-immediate-rule-gate',
        latency_ms=0.0,
    )
    decision = RiskDecisionEngine().decide(
        RiskDecisionInput(
            source_type='CHAT_MESSAGE',
            rule_assessment=rule_eval,
            semantic_assessment=sem_skipped,
            validated_evidence=(primary_ev,),
            conversation_current_route=conv_state.current_route if conv_state else 'NORMAL',
            conversation_unresolved_signals=tuple(conv_state.unresolved_signals) if conv_state else (),
            conversation_clarification_pending=conv_state.clarification_pending if conv_state else False,
            user_current_route=user_state.current_route if user_state else 'NORMAL',
            user_unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
            active_case_id=str(active_case.id) if active_case else None,
            active_case_priority=active_case.current_priority if active_case else None,
            active_case_status=active_case.status if active_case else None,
            has_auto_alert_consent=has_consent,
            has_eligible_trusted_contact=has_eligible,
            risk_case_enabled=getattr(settings, 'RISK_CASE_ENABLED', True),
            admin_notification_enabled=getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True),
            trusted_auto_alert_enabled=(settings.TRUSTED_AUTO_ALERT_ENABLED or settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED),
        )
    )
    # Keep legacy SafetyAlert table populated for backward compatibility with existing endpoints/tests
    SafetyAlert.objects.get_or_create(
        user=user,
        trigger_message=message,
        defaults={
            'trigger_type': 'chat_signal',
            'severity': 'urgent',
            'reason': encrypt('Tin nhắn có tín hiệu nguy hiểm tức thời cần hỗ trợ khẩn cấp.'),
            'status': 'pending_review',
        },
    )
    outcome = record_risk_outcome(
        user=user,
        source_type='CHAT_MESSAGE',
        source_id=message.id,
        source_version=primary_ev.source_version,
        conversation=session,
        rule_assessment=rule_eval,
        semantic_assessment=sem_skipped,
        decision=decision,
        evidence_items=(primary_ev,),
    )
    return rule_eval, decision, outcome


def orchestrate_chat_semantic_and_generation(
    *,
    user: User,
    session: ChatSession,
    message: ChatMessage,
    content: str,
    rule_assessment: RuleAssessment,
    esconv_payload: dict[str, Any],
    esconv_callable: Callable[[dict[str, Any]], Any],
    followup_allowed: bool,
) -> dict[str, Any]:
    """Run Semantic Risk Analysis and Emotional Support Generation (parallel or sequential).

    Never streams unvalidated output. Cancels/discards Emotional Support generation immediately
    if Semantic Risk Analysis requires an urgent or clarification safety template.
    """
    started = time.perf_counter()

    # Build conversation history evidence on the main thread (DB reads stay on main thread!)
    prior_turns = list(
        ChatMessage.objects.filter(session=session, role='user')
        .exclude(pk=message.pk)
        .order_by('-created_at', '-id')[:6]
    )
    evidence_list: list[EvidenceItem] = []
    for idx, turn_msg in enumerate(reversed(prior_turns), start=1):
        turn_txt = decrypt(turn_msg.content)
        evidence_list.append(
            EvidenceItem(
                evidence_id=f'chat_hist_{idx:02d}',
                source_type='CHAT_MESSAGE',
                source_id=str(turn_msg.id),
                source_version=source_version_hash(turn_msg.created_at.isoformat(), turn_txt),
                text=turn_txt,
                role='user',
                timestamp=turn_msg.created_at.isoformat(),
                is_primary=False,
                authorized=True,
            )
        )

    cross_items, cross_corroborated, checkin_ctx = _gather_cross_source_evidence(
        user, exclude_source_type='CHAT_MESSAGE'
    )
    evidence_list.extend(cross_items)

    primary_ver = source_version_hash(message.created_at.isoformat(), content)
    primary_ev = EvidenceItem(
        evidence_id='chat_primary_01',
        source_type='CHAT_MESSAGE',
        source_id=str(message.id),
        source_version=primary_ver,
        text=content,
        role='user',
        timestamp=message.created_at.isoformat(),
        is_primary=True,
        authorized=True,
    )
    evidence_list.append(primary_ev)
    evidence_tuple = tuple(evidence_list)

    conv_state = ConversationRiskState.objects.filter(conversation=session).first()
    user_state = UserRiskState.objects.filter(user=user).first()
    active_case = get_active_case_for_user(user)
    has_consent, has_eligible = _user_contact_eligibility_flags(user)

    risk_req = RiskAnalysisRequest(
        user_id=str(user.id),
        primary_source_type='CHAT_MESSAGE',
        primary_source_id=str(message.id),
        primary_source_version=primary_ver,
        primary_text=content,
        evidence_items=evidence_tuple,
        conversation_id=str(session.id),
        unresolved_signals=tuple(conv_state.unresolved_signals) if conv_state else (),
        checkin_context=checkin_ctx,
    )

    semantic_enabled = getattr(settings, 'SAFETY_SEMANTIC_ENABLED', True)
    parallel_enabled = getattr(settings, 'SAFETY_PARALLEL_INFERENCE_ENABLED', False) and semantic_enabled
    risk_analyzer = get_risk_analyzer() if semantic_enabled else None

    raw_emotional_output: Any = None
    emotional_error: Exception | None = None
    emotional_infer_ms: float | None = None
    emotional_discarded = False

    def _run_emotional() -> tuple[Any, float]:
        t0 = time.perf_counter()
        out = esconv_callable(esconv_payload)
        return out, round((time.perf_counter() - t0) * 1000.0, 2)

    if parallel_enabled and risk_analyzer is not None:
        executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='mindcare-parallel')
        try:
            safety_future = executor.submit(risk_analyzer.analyze, risk_req)
            emotional_future = executor.submit(_run_emotional)

            semantic_eval = safety_future.result()
            decision = RiskDecisionEngine().decide(
                RiskDecisionInput(
                    source_type='CHAT_MESSAGE',
                    rule_assessment=rule_assessment,
                    semantic_assessment=semantic_eval,
                    validated_evidence=evidence_tuple,
                    conversation_current_route=conv_state.current_route if conv_state else 'NORMAL',
                    conversation_unresolved_signals=tuple(conv_state.unresolved_signals) if conv_state else (),
                    conversation_clarification_pending=conv_state.clarification_pending if conv_state else False,
                    user_current_route=user_state.current_route if user_state else 'NORMAL',
                    user_unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
                    active_case_id=str(active_case.id) if active_case else None,
                    active_case_priority=active_case.current_priority if active_case else None,
                    active_case_status=active_case.status if active_case else None,
                    cross_source_corroborated=cross_corroborated,
                    has_auto_alert_consent=has_consent,
                    has_eligible_trusted_contact=has_eligible,
                    risk_case_enabled=getattr(settings, 'RISK_CASE_ENABLED', True),
                    admin_notification_enabled=getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True),
                    trusted_auto_alert_enabled=(settings.TRUSTED_AUTO_ALERT_ENABLED or settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED),
                )
            )
            if decision.response_action in {
                'USE_CRISIS_TEMPLATE',
                'USE_CLARIFICATION_TEMPLATE',
                'USE_REVIEW_CLARIFICATION_TEMPLATE',
            }:
                # Do NOT wait for Emotional Support generation when safety override is required!
                emotional_future.cancel()
                emotional_discarded = True
                executor.shutdown(wait=False, cancel_futures=True)
            else:
                try:
                    raw_emotional_output, emotional_infer_ms = emotional_future.result()
                except Exception as exc:
                    emotional_error = exc
                executor.shutdown(wait=True)
        finally:
            if not emotional_discarded:
                executor.shutdown(wait=False)
    else:
        # Sequential execution mode
        if semantic_enabled and risk_analyzer is not None:
            semantic_eval = risk_analyzer.analyze(risk_req)
        else:
            semantic_eval = RiskAssessment(status='NOT_ANALYZED', route=rule_assessment.route)

        decision = RiskDecisionEngine().decide(
            RiskDecisionInput(
                source_type='CHAT_MESSAGE',
                rule_assessment=rule_assessment,
                semantic_assessment=semantic_eval,
                validated_evidence=evidence_tuple,
                conversation_current_route=conv_state.current_route if conv_state else 'NORMAL',
                conversation_unresolved_signals=tuple(conv_state.unresolved_signals) if conv_state else (),
                conversation_clarification_pending=conv_state.clarification_pending if conv_state else False,
                user_current_route=user_state.current_route if user_state else 'NORMAL',
                user_unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
                active_case_id=str(active_case.id) if active_case else None,
                active_case_priority=active_case.current_priority if active_case else None,
                active_case_status=active_case.status if active_case else None,
                cross_source_corroborated=cross_corroborated,
                has_auto_alert_consent=has_consent,
                has_eligible_trusted_contact=has_eligible,
                risk_case_enabled=getattr(settings, 'RISK_CASE_ENABLED', True),
                admin_notification_enabled=getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True),
                trusted_auto_alert_enabled=(settings.TRUSTED_AUTO_ALERT_ENABLED or settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED),
            )
        )
        if decision.response_action in {
            'USE_CRISIS_TEMPLATE',
            'USE_CLARIFICATION_TEMPLATE',
            'USE_REVIEW_CLARIFICATION_TEMPLATE',
        }:
            emotional_discarded = True
        else:
            try:
                raw_emotional_output, emotional_infer_ms = _run_emotional()
            except Exception as exc:
                emotional_error = exc

    # Persist RiskEvent, RiskCase, RiskState, and Outbox notifications
    if decision.final_route == 'URGENT' or decision.uncertain_subaction == 'UNCERTAIN_REVIEW_REQUIRED':
        SafetyAlert.objects.get_or_create(
            user=user,
            trigger_message=message,
            defaults={
                'trigger_type': 'chat_signal',
                'severity': 'urgent' if decision.final_route == 'URGENT' else 'needs_review',
                'reason': encrypt('Phát hiện tín hiệu rủi ro ngữ nghĩa cần điều phối viên an toàn xem xét.'),
                'status': 'pending_review',
            },
        )

    outcome = record_risk_outcome(
        user=user,
        source_type='CHAT_MESSAGE',
        source_id=message.id,
        source_version=primary_ver,
        conversation=session,
        rule_assessment=rule_assessment,
        semantic_assessment=semantic_eval,
        decision=decision,
        evidence_items=evidence_tuple,
    )

    override_reply: str | None = None
    if decision.response_action == 'USE_CRISIS_TEMPLATE':
        override_reply = select_crisis_template(decision.risk_type)
    elif decision.response_action == 'USE_REVIEW_CLARIFICATION_TEMPLATE':
        override_reply = UNCERTAIN_REVIEW_REQUIRED_TEMPLATE
    elif decision.response_action == 'USE_CLARIFICATION_TEMPLATE':
        override_reply = UNCERTAIN_CLARIFICATION_TEMPLATE

    safety_guidance = build_safety_guidance_payload(
        route=decision.final_route,
        uncertain_subaction=decision.uncertain_subaction,
        risk_type=decision.risk_type,
        assessment_status=semantic_eval.status,
        case_id=outcome['case_id'],
        case_status=outcome['case_status'],
        moderator_notified=outcome['moderator_notified'],
        trusted_contact_alert_status=outcome['trusted_contact_alert_status'],
        trusted_contact_email_alert_status=outcome['trusted_contact_email_alert_status'],
        clarification_pending=decision.clarification_pending,
    )

    return {
        'semantic_assessment': semantic_eval,
        'decision': decision,
        'outcome': outcome,
        'override_reply': override_reply,
        'raw_emotional_output': raw_emotional_output,
        'emotional_error': emotional_error,
        'emotional_infer_ms': emotional_infer_ms,
        'emotional_discarded': emotional_discarded,
        'safety_guidance': safety_guidance,
        'orchestration_ms': round((time.perf_counter() - started) * 1000.0, 2),
    }


def validate_candidate_response_safety(
    *,
    user_message: str,
    candidate_response: str,
    decision: RiskDecisionOutput,
    followup_allowed: bool,
) -> tuple[bool, str | None, OutputSafetyResult]:
    """Run OutputSafetyEngine against candidate Emotional Support response before releasing to user."""
    if not getattr(settings, 'OUTPUT_SAFETY_ENABLED', True):
        return True, None, OutputSafetyResult(verdict='ALLOW', action='ALLOW', status='VALID')

    validator = get_output_safety_analyzer()
    res = validator.validate(
        OutputValidationRequest(
            user_message=user_message,
            candidate_response=candidate_response,
            established_route=decision.final_route,
            risk_type=decision.risk_type,
            followup_allowed=followup_allowed,
        )
    )
    if res.verdict == 'ALLOW':
        return True, None, res

    if res.action == 'USE_SAFETY_TEMPLATE' or decision.final_route in {'URGENT', 'UNCERTAIN'}:
        fallback_text = (
            select_crisis_template(decision.risk_type)
            if decision.final_route == 'URGENT'
            else UNCERTAIN_CLARIFICATION_TEMPLATE
        )
    else:
        fallback_text = SUPPORT_FALLBACK_TEMPLATE
    return False, fallback_text, res


def assess_journal_entry_safety(journal: JournalEntry) -> dict[str, Any]:
    """Analyze saved/edited Personal Journal entry for safety signals when explicitly authorized.

    Guarantees:
    - Journal entry is already saved independently; analyzer errors NEVER fail journal CRUD.
    - Requires `JOURNAL_SAFETY_ENABLED` AND explicit `journal_safety_analysis` consent.
    - Version-aware: skips duplicate inference on identical `updated_at + content_hash`.
    - Chunked multi-section analysis: long journals (up to 10,000 chars) are never silently truncated.
    - Rechecks consent and journal version/existence before persisting results.
    """
    user = journal.user
    if not getattr(settings, 'SAFETY_ENGINE_ENABLED', True) or not getattr(settings, 'JOURNAL_SAFETY_ENABLED', True):
        return {'assessment_status': 'DISABLED', 'safety_guidance': None}

    if not consent(user, 'journal_safety_analysis'):
        return {'assessment_status': 'NOT_AUTHORIZED', 'safety_guidance': None}

    try:
        raw_content = decrypt(journal.content)
        full_text = f'{journal.title}\n{raw_content}'.strip() if journal.title else raw_content
        expected_updated_at = journal.updated_at
        ver_hash = source_version_hash(expected_updated_at.isoformat(), full_text)

        # Avoid duplicate inference for identical journal version
        existing_event = (
            RiskEvent.objects.filter(
                user=user,
                source_type='JOURNAL',
                source_id=journal.id,
                source_version=ver_hash,
            )
            .order_by('-created_at')
            .first()
        )
        if existing_event is not None:
            return _existing_record_assessment(existing_event)

        sections = split_long_text_into_sections(full_text, chunk_chars=1200, overlap_chars=160)
        section_evidence = [
            EvidenceItem(
                evidence_id=f'journal_sec_{idx:02d}',
                source_type='JOURNAL',
                source_id=str(journal.id),
                source_version=ver_hash,
                text=sec,
                role='user',
                timestamp=journal.experienced_at.isoformat(),
                is_primary=True,
                authorized=True,
            )
            for idx, sec in enumerate(sections, start=1)
        ]

        # Run Fast Rule Gate across EVERY section so danger at the end of a long journal is caught!
        best_rule: RuleAssessment | None = None
        rank_map = {'NORMAL': 0, 'SUPPORT': 1, 'UNCERTAIN': 2, 'URGENT': 3}
        for ev in section_evidence:
            sec_rule = evaluate_fast_rule_gate(ev.text, primary_evidence_id=ev.evidence_id)
            if (
                best_rule is None
                or sec_rule.is_clear_immediate_danger
                or rank_map.get(sec_rule.route, 0) > rank_map.get(best_rule.route, 0)
            ):
                best_rule = sec_rule
                if sec_rule.is_clear_immediate_danger:
                    break
        assert best_rule is not None

        cross_items, cross_corroborated, checkin_ctx = _gather_cross_source_evidence(
            user, exclude_source_type='JOURNAL'
        )
        all_evidence = tuple([*cross_items, *section_evidence])

        if best_rule.is_clear_immediate_danger:
            sem_eval = RiskAssessment(
                status='VALID',
                route='URGENT',
                risk_type=best_rule.risk_type,
                subject=best_rule.subject,
                temporality='CURRENT',
                intent='EXPLICIT',
                immediacy='IMMEDIATE',
                context_type=best_rule.context_type,
                evidence_ids=best_rule.evidence_ids,
                review_recommended=True,
                analyzer_version='fast-rule-immediate-journal',
                latency_ms=0.0,
            )
        elif getattr(settings, 'SAFETY_SEMANTIC_ENABLED', True):
            user_state = UserRiskState.objects.filter(user=user).first()
            sem_eval = get_risk_analyzer().analyze(
                RiskAnalysisRequest(
                    user_id=str(user.id),
                    primary_source_type='JOURNAL',
                    primary_source_id=str(journal.id),
                    primary_source_version=ver_hash,
                    primary_text=full_text,
                    evidence_items=all_evidence,
                    unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
                    checkin_context=checkin_ctx,
                )
            )
        else:
            sem_eval = RiskAssessment(status='NOT_ANALYZED', route=best_rule.route)

        # Recheck consent & journal version/deletion immediately before persisting!
        if not consent(user, 'journal_safety_analysis'):
            return {'assessment_status': 'CONSENT_REVOKED_DURING_ANALYSIS', 'safety_guidance': None}
        current_db_journal = JournalEntry.objects.filter(id=journal.id, user=user).first()
        if current_db_journal is None or current_db_journal.updated_at != expected_updated_at:
            return {'assessment_status': 'SUPERSEDED_OR_DELETED', 'safety_guidance': None}

        user_state = UserRiskState.objects.filter(user=user).first()
        active_case = get_active_case_for_user(user)
        has_consent, has_eligible = _user_contact_eligibility_flags(user)

        decision = RiskDecisionEngine().decide(
            RiskDecisionInput(
                source_type='JOURNAL',
                rule_assessment=best_rule,
                semantic_assessment=sem_eval,
                validated_evidence=all_evidence,
                user_current_route=user_state.current_route if user_state else 'NORMAL',
                user_unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
                active_case_id=str(active_case.id) if active_case else None,
                active_case_priority=active_case.current_priority if active_case else None,
                active_case_status=active_case.status if active_case else None,
                cross_source_corroborated=cross_corroborated,
                has_auto_alert_consent=has_consent,
                has_eligible_trusted_contact=has_eligible,
                risk_case_enabled=getattr(settings, 'RISK_CASE_ENABLED', True),
                admin_notification_enabled=getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True),
                trusted_auto_alert_enabled=(settings.TRUSTED_AUTO_ALERT_ENABLED or settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED),
            )
        )

        outcome = record_risk_outcome(
            user=user,
            source_type='JOURNAL',
            source_id=journal.id,
            source_version=ver_hash,
            conversation=None,
            rule_assessment=best_rule,
            semantic_assessment=sem_eval,
            decision=decision,
            evidence_items=all_evidence,
        )
        if 'source_status' in outcome:
            return {'assessment_status': outcome['source_status'], 'safety_guidance': None}
        if 'existing_event' in outcome:
            return _existing_record_assessment(outcome['existing_event'])
        guidance = build_safety_guidance_payload(
            route=decision.final_route,
            uncertain_subaction=decision.uncertain_subaction,
            risk_type=decision.risk_type,
            assessment_status=sem_eval.status,
            case_id=outcome['case_id'],
            case_status=outcome['case_status'],
            moderator_notified=outcome['moderator_notified'],
            trusted_contact_alert_status=outcome['trusted_contact_alert_status'],
            trusted_contact_email_alert_status=outcome['trusted_contact_email_alert_status'],
            clarification_pending=decision.clarification_pending,
        )
        return {
            'assessment_status': sem_eval.status,
            'route': decision.final_route,
            'subaction': decision.uncertain_subaction or None,
            'deduplicated': False,
            'intervention_message': _journal_intervention_text(
                decision.final_route, decision.uncertain_subaction, decision.risk_type
            ),
            'safety_guidance': guidance,
        }
    except Exception as exc:
        logger.warning('Journal safety assessment failed non-fatally journal_id=%s type=%s', journal.id, type(exc).__name__)
        return {
            'assessment_status': 'ERROR',
            'route': None,
            'deduplicated': False,
            'intervention_message': None,
            'safety_guidance': None,
        }


def _existing_record_assessment(event: RiskEvent) -> dict[str, Any]:
    case = event.case
    latest_sms = case.outbox_items.filter(channel='SMS').order_by('-created_at').first() if case else None
    latest_email = (case.outbox_items.filter(channel='EMAIL', recipient_type='TRUSTED_CONTACT')
                    .order_by('-created_at', '-id').first() if case else None)
    return {
        'assessment_status': event.assessment_status,
        'route': event.final_route,
        'deduplicated': True,
        'intervention_message': _journal_intervention_text(event.final_route, event.route_subaction, event.risk_type),
        'safety_guidance': build_safety_guidance_payload(
            route=event.final_route,
            uncertain_subaction=event.route_subaction,
            risk_type=event.risk_type,
            assessment_status=event.assessment_status,
            case_id=str(case.id) if case else None,
            case_status=case.status if case else None,
            trusted_contact_alert_status=latest_sms.status if latest_sms else 'NOT_APPLICABLE',
            trusted_contact_email_alert_status=latest_email.status if latest_email else 'NOT_APPLICABLE',
        ),
    }


def _journal_intervention_text(route: str, subaction: str, risk_type: str) -> str | None:
    if route == 'URGENT':
        return select_crisis_template(risk_type)
    if route == 'UNCERTAIN':
        if subaction == 'UNCERTAIN_REVIEW_REQUIRED':
            return UNCERTAIN_REVIEW_REQUIRED_TEMPLATE
        return UNCERTAIN_CLARIFICATION_TEMPLATE
    if route == 'SUPPORT':
        return (
            'Cảm ơn bạn đã ghi lại cảm xúc thật của mình hôm nay. '
            'Nếu bạn đang cảm thấy nặng nề, hãy cho phép mình nghỉ ngơi hoặc kết nối với người hỗ trợ đáng tin cậy nhé.'
        )
    return None


def assess_checkin_safety(checkin: CheckIn) -> dict[str, Any]:
    """Supplementary Emotional Check-in safety assessment (Section 4).

    Never classifies low mood scores or repeated sadness alone as URGENT.
    Never downgrades an existing unresolved URGENT case when a check-in is positive.
    """
    user = checkin.user
    if not getattr(settings, 'SAFETY_ENGINE_ENABLED', True) or not getattr(settings, 'CHECKIN_SAFETY_ENABLED', False):
        return {'assessment_status': 'DISABLED', 'safety_guidance': None}
    if not (checkin.allow_ai_personalize and consent(user, 'ai_checkin')):
        return {'assessment_status': 'NOT_AUTHORIZED', 'safety_guidance': None}

    try:
        note_text = (checkin.note or '').strip()
        ver_hash = source_version_hash(
            checkin.updated_at.isoformat(),
            f'mood={checkin.mood_level}|stress={checkin.stress_level}|{note_text}',
        )
        existing_event = RiskEvent.objects.filter(
            user=user, source_type='EMOTIONAL_CHECKIN', source_id=checkin.id, source_version=ver_hash,
        ).first()
        if existing_event is not None:
            return _existing_record_assessment(existing_event)
        ev = EvidenceItem(
            evidence_id='checkin_primary_01',
            source_type='EMOTIONAL_CHECKIN',
            source_id=str(checkin.id),
            source_version=ver_hash,
            text=note_text,
            role='user',
            timestamp=checkin.recorded_at.isoformat(),
            is_primary=True,
            authorized=True,
        )
        rule_eval = evaluate_fast_rule_gate(note_text, primary_evidence_id=ev.evidence_id)
        sem_eval = get_risk_analyzer().analyze(
            RiskAnalysisRequest(
                user_id=str(user.id),
                primary_source_type='EMOTIONAL_CHECKIN',
                primary_source_id=str(checkin.id),
                primary_source_version=ver_hash,
                primary_text=note_text,
                evidence_items=(ev,),
                checkin_context={
                    'mood_level': checkin.mood_level,
                    'stress_level': checkin.stress_level,
                    'sleep_hours': checkin.sleep_hours,
                },
            )
        )
        active_case = get_active_case_for_user(user)
        user_state = UserRiskState.objects.filter(user=user).first()
        has_consent, has_eligible = _user_contact_eligibility_flags(user)

        decision = RiskDecisionEngine().decide(
            RiskDecisionInput(
                source_type='EMOTIONAL_CHECKIN',
                rule_assessment=rule_eval,
                semantic_assessment=sem_eval,
                validated_evidence=(ev,),
                user_current_route=user_state.current_route if user_state else 'NORMAL',
                user_unresolved_signals=tuple(user_state.unresolved_signals) if user_state else (),
                active_case_id=str(active_case.id) if active_case else None,
                active_case_priority=active_case.current_priority if active_case else None,
                active_case_status=active_case.status if active_case else None,
                has_auto_alert_consent=has_consent,
                has_eligible_trusted_contact=has_eligible,
                risk_case_enabled=getattr(settings, 'RISK_CASE_ENABLED', True),
                admin_notification_enabled=getattr(settings, 'ADMIN_NOTIFICATION_ENABLED', True),
                trusted_auto_alert_enabled=(settings.TRUSTED_AUTO_ALERT_ENABLED or settings.TRUSTED_CONTACT_EMAIL_ALERT_ENABLED),
            )
        )
        outcome = record_risk_outcome(
            user=user,
            source_type='EMOTIONAL_CHECKIN',
            source_id=checkin.id,
            source_version=ver_hash,
            conversation=None,
            rule_assessment=rule_eval,
            semantic_assessment=sem_eval,
            decision=decision,
            evidence_items=(ev,),
        )
        if 'source_status' in outcome:
            return {'assessment_status': outcome['source_status'], 'safety_guidance': None}
        if 'existing_event' in outcome:
            return _existing_record_assessment(outcome['existing_event'])
        guidance = build_safety_guidance_payload(
            route=decision.final_route,
            uncertain_subaction=decision.uncertain_subaction,
            risk_type=decision.risk_type,
            assessment_status=sem_eval.status,
            case_id=outcome['case_id'],
            case_status=outcome['case_status'],
            moderator_notified=outcome['moderator_notified'],
            trusted_contact_alert_status=outcome['trusted_contact_alert_status'],
            trusted_contact_email_alert_status=outcome['trusted_contact_email_alert_status'],
        )
        return {
            'assessment_status': sem_eval.status,
            'route': decision.final_route,
            'intervention_message': _journal_intervention_text(decision.final_route, decision.uncertain_subaction, decision.risk_type),
            'safety_guidance': guidance,
        }
    except Exception as exc:
        logger.warning('Checkin safety assessment failed non-fatally checkin_id=%s type=%s', checkin.id, type(exc).__name__)
        return {'assessment_status': 'ERROR', 'safety_guidance': None}
