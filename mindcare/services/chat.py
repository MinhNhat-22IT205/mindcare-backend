"""Persisted chat turns, consent-scoped context and single-call ESConv orchestration."""
import hashlib
import json
import logging
import re
import time
from datetime import date, timedelta
from statistics import mean

from django.conf import settings
from django.db import OperationalError, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from mindcare.api.common import consent, decrypt, encrypt, fail, local_today
from mindcare.chat_contract import (
    InvalidChatOutput, PIPELINE_VERSION, PROMPT_VERSION_V2, PROMPT_VERSION_V3,
    SPACE_ERROR_CODES, SUPPORTED_PROMPT_VERSIONS, default_diagnostics,
    format_messages, input_token_upper_bound, is_brief_confirmation,
    parse_model_output, sanitize_diagnostics,
)
from mindcare.models import (AnalysisRun, ChatMessage, ChatSession, CheckIn,
                             JournalEntry, SafetyAlert)
from mindcare.services.chat_safety import (FALLBACK_RESPONSE, SAFETY_RESPONSE,
                                          asks_question, normalized, repeats_previous_reply,
                                          REPETITION_RESPONSE)
from mindcare.services.configuration import get_configured_callable


logger = logging.getLogger(__name__)
PUBLIC_FIELDS = {'stage', 'strategy', 'status', 'feedback'}
LEGACY_PUBLIC_FIELDS = {'intent', 'action', 'rag_used', 'citations', 'safety_status', 'feedback'}


class RepeatedChatOutput(InvalidChatOutput):
    """The model echoed its previous reply instead of using the confirmation."""


def public_metadata(message):
    if message.role == 'user':
        fields = {'client_message_id', 'extracted_checkin_proposal', 'proposal_status', 'confirmed_at'}
        return {key: value for key, value in message.metadata.items() if key in fields}
    allowed = PUBLIC_FIELDS if message.metadata.get('pipeline_version') == PIPELINE_VERSION else LEGACY_PUBLIC_FIELDS
    metadata = {key: value for key, value in message.metadata.items() if key in allowed}
    if metadata.get('status') == 'degraded':
        reason = message.metadata.get('fallback_reason')
        if reason in ('INVALID_MODEL_OUTPUT', 'MODEL_OUTPUT_TRUNCATED'):
            metadata['fallback_kind'] = 'invalid_response'
        elif reason in ('MODEL_UNAVAILABLE', 'MODEL_TIMEOUT'):
            metadata['fallback_kind'] = 'connection'
    return metadata


def reply_data(message, assistant):
    result = {
        'user_message': {'id': str(message.id), 'role': 'user', 'content': decrypt(message.content),
                         'created_at': message.created_at, 'metadata': public_metadata(message)},
        'assistant_message': {'id': str(assistant.id), 'role': 'assistant',
                              'reply_to_message_id': str(message.id),
                              'content': decrypt(assistant.content),
                              'created_at': assistant.created_at,
                              'metadata': public_metadata(assistant)},
        'analysis_queued': message.metadata.get('analysis_queued') is True,
    }
    if assistant.metadata.get('safety_guidance'):
        result['safety_guidance'] = assistant.metadata['safety_guidance']
    return result


def reconcile_message(user, session_id, client_id, *, recover=False):
    """Read a turn, or close an expired reservation without repeating inference.

    The session lock is shared with reservation/finalization. A late provider
    result sees the recovered reply and cannot overwrite it or create a second.
    """
    with transaction.atomic():
        session = ChatSession.objects.select_for_update().filter(pk=session_id, user=user).first()
        if session is None:
            fail(404, 'SESSION_NOT_FOUND')
        message = ChatMessage.objects.filter(session=session, role='user',
                                              metadata__client_message_id=client_id).first()
        if message is None:
            return {'status': 'not_found', 'retry_after_seconds': 0}
        assistant = ChatMessage.objects.filter(session=session, role='assistant', reply_to_message=message).first()
        if assistant:
            return {'status': 'completed', 'result': reply_data(message, assistant)}
        seconds = max(settings.MINDCARE_CHAT_RECOVERY_SECONDS, settings.MINDCARE_ESCONV_TIMEOUT_SECONDS + 30)
        remaining = max(0, int((message.created_at + timedelta(seconds=seconds) - timezone.now()).total_seconds()) + 1)
        if remaining or not recover:
            return {'status': 'pending' if remaining else 'stale', 'retry_after_seconds': remaining}
        signal = SafetyAlert.objects.filter(trigger_message=message).exists()
        assistant = ChatMessage.objects.create(
            session=session, reply_to_message=message, role='assistant', message_type='text',
            content=encrypt(SAFETY_RESPONSE if signal else
                            'Lượt trò chuyện trước bị gián đoạn. Bạn có thể tiếp tục gửi tin nhắn; mình vẫn ở đây để lắng nghe.'),
            metadata={'stage': None, 'strategy': None, 'status': 'safety_override' if signal else 'degraded',
                      'pipeline_version': PIPELINE_VERSION, 'source_refs': [],
                      'fallback_reason': 'INTERRUPTED_REQUEST'})
        session.save(update_fields=['updated_at'])
        return {'status': 'completed', 'result': reply_data(message, assistant)}


def request_digest(content, allow_followup):
    return hashlib.sha256(json.dumps([content, allow_followup], ensure_ascii=False).encode()).hexdigest()


def find_existing(session, client_id, content, allow_followup):
    previous = ChatMessage.objects.filter(
        session=session, role='user', metadata__client_message_id=client_id,
    ).first()
    if previous is None:
        return None
    if (decrypt(previous.content) != content or
            previous.metadata.get('request_digest', request_digest(content, allow_followup)) !=
            request_digest(content, allow_followup)):
        fail(409, 'DUPLICATE_MESSAGE_CONFLICT')
    assistant = ChatMessage.objects.filter(session=session, reply_to_message=previous, role='assistant').first()
    if assistant is None:
        fail(409, 'MESSAGE_IN_PROGRESS')
    return reply_data(previous, assistant)


def _ref(kind, item, scopes):
    version = item.updated_at if kind != 'report' else item.completed_at
    return {'kind': kind, 'id': str(item.pk), 'version': version.isoformat() if version else None,
            'scopes': sorted(scopes)}


def sources_valid(user, refs):
    """Recheck permissions and source versions immediately before and after inference."""
    scopes = {scope for ref in refs for scope in ref.get('scopes', ())}
    if any(not consent(user, scope) for scope in scopes):
        return False
    models = {'check_in': CheckIn, 'journal': JournalEntry, 'report': AnalysisRun}
    for ref in refs:
        model = models.get(ref.get('kind'))
        if model is None:
            return False
        filters = {'pk': ref['id'], 'user': user}
        if ref['kind'] == 'report':
            filters['status'] = 'completed'
            filters['completed_at'] = ref['version']
        else:
            filters['updated_at'] = ref['version']
            filters['allow_ai_personalize' if ref['kind'] == 'check_in' else 'allow_ai_ref'] = True
        if not model.objects.filter(**filters).exists():
            return False
    return True


def context_entries(user):
    """Facts and their provenance; never query another session's raw chat text."""
    if not consent(user, 'chat_context'):
        return []
    entries = []
    if consent(user, 'ai_checkin'):
        today = local_today(user)
        rows = list(CheckIn.objects.filter(user=user, allow_ai_personalize=True, checkin_date__range=(today - timedelta(days=13), today))
                    .order_by('checkin_date'))
        refs = [_ref('check_in', row, {'chat_context', 'ai_checkin'}) for row in rows]
        for metric in ('stress_level', 'mood_level', 'anxiety_level', 'energy_level', 'sleep_hours'):
            recent = [getattr(row, metric) for row in rows
                      if row.checkin_date >= today - timedelta(days=6) and getattr(row, metric) is not None]
            previous = [getattr(row, metric) for row in rows
                        if row.checkin_date < today - timedelta(days=6) and getattr(row, metric) is not None]
            enough = len(recent) >= 5 and len(previous) >= 5
            entries.append(({'kind': 'trend', 'metric': metric, 'window_days': 7,
                             'observed_days': len(recent), 'previous_observed_days': len(previous),
                             'recent_average': round(mean(recent), 2) if recent else None,
                             'previous_average': round(mean(previous), 2) if previous else None,
                             'change': round(mean(recent) - mean(previous), 2) if enough else None,
                             'data_status': 'sufficient' if enough else 'insufficient_data'}, refs))
    if consent(user, 'ai_journal'):
        for journal in JournalEntry.objects.filter(user=user, allow_ai_ref=True).order_by('-experienced_at', '-id')[:3]:
            entries.append(({'kind': 'journal', 'experienced_at': journal.experienced_at.isoformat(),
                             'content': decrypt(journal.content)[:1000]},
                            [_ref('journal', journal, {'chat_context', 'ai_journal'})]))
    runs = AnalysisRun.objects.filter(user=user, status='completed', report__isnull=False).select_related('report')
    for run in runs.order_by('-completed_at', '-id')[:5]:
        sources = list(run.sources.all())
        if not sources:
            continue
        scopes = {'chat_context'}
        for source in sources:
            if source.check_in_id:
                scopes.add('ai_checkin')
            if source.journal_id:
                scopes.add('ai_journal')
            if source.chat_message_id:
                scopes.add('ai_chat')
        if (run.sources.filter(check_in__allow_ai_personalize=False).exists() or
                run.sources.filter(journal__allow_ai_ref=False).exists() or
                not all(consent(user, scope) for scope in scopes)):
            continue
        entries.append(({'kind': 'report', 'summary': run.report.summary[:1000],
                         'trend_metrics': run.report.trend_metrics,
                         'sufficiency_status': run.sufficiency_status,
                         'period_start': run.period_start.isoformat(), 'period_end': run.period_end.isoformat()},
                        [_ref('report', run, scopes)]))
        break
    return entries


def active_prompt_version():
    configured = getattr(settings, 'MINDCARE_CHAT_PROMPT_VERSION', '') or ''
    if configured in SUPPORTED_PROMPT_VERSIONS:
        return configured
    if getattr(settings, 'MINDCARE_AI_MODEL_TARGET', 'qwen35') == 'llama':
        return PROMPT_VERSION_V2
    return PROMPT_VERSION_V3


def active_model_version():
    configured = getattr(settings, 'MINDCARE_MODEL_VERSION', '') or ''
    if configured:
        return configured
    if getattr(settings, 'MINDCARE_AI_MODEL_TARGET', 'qwen35') == 'llama':
        return 'meta-llama/Llama-3.1-8B-Instruct+esconv_sra'
    return settings.MINDCARE_ESCONV_MODEL_REF


def build_context(session, content, followup_allowed, *, prompt_version=None):
    version = prompt_version or active_prompt_version()
    budget = settings.MINDCARE_CHAT_MAX_INPUT_TOKENS
    facts, refs, history = [], [], []
    if input_token_upper_bound(format_messages(content, followup_allowed, prompt_version=version)) > budget:
        fail(422, 'CONTEXT_TOO_LONG')
    # Prioritize recent conversation turns over supplementary data.
    assistants = ChatMessage.objects.filter(
        session=session, role='assistant', reply_to_message__session=session,
        reply_to_message__role='user',
    ).select_related('reply_to_message').order_by('-created_at', '-id')[:30]
    for assistant in assistants:
        source_refs = assistant.metadata.get('source_refs', [])
        if not sources_valid(session.user, source_refs):
            continue
        turn = [{'role': 'user', 'content': decrypt(assistant.reply_to_message.content)},
                {'role': 'assistant', 'content': decrypt(assistant.content)}]
        candidate = turn + history
        if input_token_upper_bound(
            format_messages(content, followup_allowed, history=candidate, prompt_version=version)
        ) > budget:
            break
        history = candidate
        refs.extend(source_refs)
    for fact, source_refs in context_entries(session.user):
        candidate = facts + [fact]
        if input_token_upper_bound(
            format_messages(content, followup_allowed, candidate, history, prompt_version=version)
        ) <= budget:
            facts = candidate
            refs.extend(source_refs)
    refs = list({(ref['kind'], ref['id']): ref for ref in refs}.values())
    payload = {
        'messages': format_messages(content, followup_allowed, facts, history, prompt_version=version),
        'prompt_version': version,
    }
    return payload, refs, facts


def checkin_proposal(content, user):
    """Only explicit, unambiguous numeric facts; no LLM extraction call."""
    value = normalized(content)
    if any(word in value for word in ('gia su', 'neu ', 'vi du', 'maybe', 'suppose')):
        return None
    fields = {}
    patterns = {
        'stress_level': r'\bstress\s*(?:cua (?:toi|minh|em)\s*)?(?:la |: |o muc )?(\d{1,2})\s*/\s*10\b',
        'mood_level': r'\btam trang\s*(?:la |: )?(\d{1,2})\s*/\s*10\b',
        'anxiety_level': r'\blo au\s*(?:la |: )?(\d{1,2})\s*/\s*10\b',
        'energy_level': r'\bnang luong\s*(?:la |: )?(\d{1,2})\s*/\s*10\b',
        'sleep_hours': r'\b(?:toi|minh|em) ngu\s+(\d{1,2}(?:[.,]\d+)?)\s*(?:gio|hours?)\b',
    }
    for field, pattern in patterns.items():
        matches = {float(number.replace(',', '.')) for number in re.findall(pattern, value)}
        if len(matches) > 1:
            return None
        if matches:
            number = matches.pop()
            if not 0 <= number <= (24 if field == 'sleep_hours' else 10):
                return None
            fields[field] = number if field == 'sleep_hours' else int(number)
    if not fields:
        return None
    today = local_today(user)
    dates = set(re.findall(r'\b\d{4}-\d{2}-\d{2}\b', content))
    if len(dates) > 1:
        return None
    if dates:
        try:
            day = date.fromisoformat(dates.pop())
        except ValueError:
            return None
    elif 'hom qua' in value:
        day = today - timedelta(days=1)
    elif 'hom kia' in value:
        day = today - timedelta(days=2)
    elif any(term in value for term in ('hom truoc', 'tuan truoc', 'ngay mai', 'tuan sau', 'last week')):
        return None
    else:
        day = today
    if day > today:
        return None
    return {'checkin_date': day.isoformat(), **fields}


def trend_claim_is_grounded(text, facts):
    value = normalized(text)
    if not re.search(r'(?:stress|lo au|tam trang|xu huong).{0,25}cua ban.{0,25}(?:tang|giam)', value):
        return True
    if not any(f.get('data_status') == 'sufficient' or f.get('sufficiency_status') == 'sufficient' for f in facts):
        return False
    numbers = {7.0, 30.0}  # Calendar windows used by the context builder.

    def collect(item):
        if type(item) in (int, float):
            numbers.add(abs(float(item)))
        elif isinstance(item, dict):
            for child in item.values():
                collect(child)
        elif isinstance(item, list):
            for child in item:
                collect(child)
    collect(facts)
    return all(abs(float(number.replace(',', '.'))) in numbers
               for number in re.findall(r'\b\d+(?:[.,]\d+)?\b', value))


def _reserve(user, session_id, content, client_id, allow_followup):
    with transaction.atomic():
        session = ChatSession.objects.select_for_update().filter(pk=session_id, user=user).first()
        if session is None:
            fail(404, 'SESSION_NOT_FOUND')
        if existing := find_existing(session, client_id, content, allow_followup):
            return session, None, None, existing, None
        replies = ChatMessage.objects.filter(session=session, role='assistant', reply_to_message_id=OuterRef('pk'))
        if ChatMessage.objects.filter(session=session, role='user').annotate(replied=Exists(replies)).filter(replied=False).exists():
            fail(409, 'MESSAGE_IN_PROGRESS')
        followup = session.state_json.get('followup_enabled', True) and allow_followup
        version = active_prompt_version()
        if input_token_upper_bound(format_messages(content, followup, prompt_version=version)) > settings.MINDCARE_CHAT_MAX_INPUT_TOKENS:
            fail(422, 'CONTEXT_TOO_LONG')
        message = ChatMessage.objects.create(session=session, role='user', message_type='text',
                                             content=encrypt(content), metadata={
                                                 'client_message_id': client_id,
                                                 'request_digest': request_digest(content, allow_followup),
                                                 'allow_followup_question': allow_followup,
                                                 'pipeline_version': PIPELINE_VERSION,
                                                 'analysis_queued': False})
        use_hybrid_safety = (
            getattr(settings, 'SAFETY_ENGINE_ENABLED', True)
            and getattr(settings, 'MINDCARE_SAFETY_DETECTOR', '') == 'mindcare.services.chat_safety.detect_safety'
        )
        rule_assessment = None
        if use_hybrid_safety:
            from mindcare.safety_engine.orchestrator import evaluate_chat_turn_safety_precheck
            from mindcare.safety_engine.templates import build_safety_guidance_payload, select_crisis_template
            rule_assessment, pre_decision, pre_outcome = evaluate_chat_turn_safety_precheck(
                user=user, session=session, message=message, content=content
            )
            if pre_decision is not None and pre_outcome is not None:
                signal = {
                    'severity': 'urgent',
                    'reason': 'Tin nhắn có tín hiệu nguy hiểm tức thời.',
                    'reply_override': select_crisis_template(pre_decision.risk_type),
                    'safety_guidance': build_safety_guidance_payload(
                        route=pre_decision.final_route,
                        uncertain_subaction=pre_decision.uncertain_subaction,
                        risk_type=pre_decision.risk_type,
                        assessment_status='VALID',
                        case_id=pre_outcome['case_id'],
                        case_status=pre_outcome['case_status'],
                        moderator_notified=pre_outcome['moderator_notified'],
                        trusted_contact_alert_status=pre_outcome['trusted_contact_alert_status'],
                        trusted_contact_email_alert_status=pre_outcome['trusted_contact_email_alert_status'],
                        clarification_pending=pre_decision.clarification_pending,
                    ),
                }
            else:
                signal = None
        else:
            # A failed safety policy rolls back the reservation; no paid call occurred.
            try:
                signal = get_configured_callable('MINDCARE_SAFETY_DETECTOR')(content)
                if signal is not None and not isinstance(signal, dict):
                    signal = {'severity': signal.severity, 'reason': signal.reason}
                if signal is not None and (signal.get('severity') not in {'urgent', 'needs_review'} or
                                           not isinstance(signal.get('reason'), str) or not signal['reason'].strip()):
                    raise ValueError('Invalid safety signal.')
            except Exception:
                fail(503, 'SAFETY_DETECTOR_UNAVAILABLE', 'Chưa thể xử lý tin nhắn an toàn lúc này.')
            if signal:
                SafetyAlert.objects.create(user=user, trigger_message=message, trigger_type='chat_signal',
                                           severity=signal['severity'], reason=encrypt(signal['reason'][:1000]),
                                           status='pending_review')
        proposal = checkin_proposal(content, user)
        if proposal:
            message.metadata.update(extracted_checkin_proposal=proposal, proposal_status='pending')
            message.save(update_fields=['metadata'])
        session.save(update_fields=['updated_at'])
        return session, message, signal, None, rule_assessment


def _enqueue_analysis(message):
    if not settings.MINDCARE_CHAT_ANALYSIS_ENQUEUE or not consent(message.session.user, 'ai_chat'):
        return
    try:
        accepted = get_configured_callable('MINDCARE_CHAT_ANALYSIS_ENQUEUE')(str(message.pk))
        queued = accepted is not False
    except Exception:
        logger.warning('Chat light analysis enqueue failed message_id=%s', message.pk)
        queued = False
    message.metadata = {**message.metadata, 'analysis_queued': queued}
    message.save(update_fields=['metadata'])


def send_message(user, session_id, content, client_id, allow_followup):
    try:
        session, message, signal, existing, rule_assessment = _reserve(user, session_id, content, client_id, allow_followup)
    except OperationalError as exc:
        # SQLite has no row-level SELECT FOR UPDATE. A concurrent writer must
        # never proceed to inference without committing its reservation.
        if 'locked' in str(exc).lower():
            fail(409, 'MESSAGE_IN_PROGRESS')
        raise
    if existing is not None:
        return existing
    prompt_ver = active_prompt_version()
    model_ver = active_model_version()
    diag = default_diagnostics(model_version=model_ver, prompt_version=prompt_ver)
    metadata = {
        'stage': None,
        'strategy': None,
        'status': 'safety_override' if signal else 'degraded',
        'pipeline_version': PIPELINE_VERSION,
        'prompt_version': prompt_ver,
        'model_ref': settings.MINDCARE_ESCONV_MODEL_REF,
        'source_refs': [],
        'safety_status': 'pending_review' if signal else 'degraded',
        'fallback_reason': 'SAFETY_POLICY' if signal else 'MODEL_UNAVAILABLE',
        **diag,
    }
    if signal and signal.get('safety_guidance'):
        metadata['safety_guidance'] = signal['safety_guidance']
    reply = (signal.get('reply_override') or SAFETY_RESPONSE) if signal else FALLBACK_RESPONSE
    if not signal:
        infer_started = None
        try:
            session.refresh_from_db()
            followup = session.state_json.get('followup_enabled', True) and allow_followup
            payload, refs, facts = build_context(session, content, followup, prompt_version=prompt_ver)
            if not sources_valid(user, refs):
                raise PermissionError('Context consent or source changed.')
            responder_callable = get_configured_callable('MINDCARE_CHAT_RESPONDER')

            if rule_assessment is not None:
                from mindcare.safety_engine.orchestrator import (
                    orchestrate_chat_semantic_and_generation,
                    validate_candidate_response_safety,
                )
                orch = orchestrate_chat_semantic_and_generation(
                    user=user,
                    session=session,
                    message=message,
                    content=content,
                    rule_assessment=rule_assessment,
                    esconv_payload=payload,
                    esconv_callable=responder_callable,
                    followup_allowed=followup,
                )
                if orch.get('safety_guidance'):
                    metadata['safety_guidance'] = orch['safety_guidance']
                if orch['override_reply'] is not None:
                    reply = orch['override_reply']
                    metadata.update(
                        stage=None,
                        strategy=None,
                        status='safety_override',
                        safety_status='pending_review',
                        source_refs=[],
                        fallback_reason='SAFETY_POLICY',
                    )
                else:
                    if orch['emotional_error'] is not None:
                        infer_started = time.perf_counter()
                        raise orch['emotional_error']
                    raw_generated = orch['raw_emotional_output']
                    measured_ms = orch['emotional_infer_ms'] or 0.0
                    generated, parse_meta = parse_model_output(
                        raw_generated,
                        settings.MINDCARE_CHAT_MAX_OUTPUT_CHARS,
                    )
                    metadata.update(parse_meta)
                    if metadata.get('inference_latency_ms') is None:
                        metadata['inference_latency_ms'] = measured_ms
                    if not metadata.get('model_version'):
                        metadata['model_version'] = model_ver
                    metadata['prompt_version'] = prompt_ver
                    if (is_brief_confirmation(content) and
                            repeats_previous_reply(generated['response'], payload['messages'])):
                        raise RepeatedChatOutput('Repeated response after confirmation.')
                    session.refresh_from_db()
                    followup = session.state_json.get('followup_enabled', True) and allow_followup
                    if not sources_valid(user, refs):
                        raise PermissionError('Context consent or source changed.')
                    if (not followup and (generated['strategy'] == 'questions' or asks_question(generated['response'])) or
                            get_configured_callable('MINDCARE_CHAT_OUTPUT_GUARD')(generated['response']) is not True):
                        raise InvalidChatOutput('Output did not pass the local guard.')
                    out_ok, out_fallback, out_res = validate_candidate_response_safety(
                        user_message=content,
                        candidate_response=generated['response'],
                        decision=orch['decision'],
                        followup_allowed=followup,
                    )
                    if not out_ok:
                        if orch['decision'].final_route in {'URGENT', 'UNCERTAIN'}:
                            reply = out_fallback or SAFETY_RESPONSE
                            metadata.update(
                                stage=None,
                                strategy=None,
                                status='safety_override',
                                safety_status='output_rewritten',
                                source_refs=[],
                                fallback_reason='OUTPUT_SAFETY_OVERRIDE',
                            )
                        else:
                            raise InvalidChatOutput(f'Output blocked by safety engine: {out_res.violations}')
                    else:
                        if not trend_claim_is_grounded(generated['response'], facts):
                            raise InvalidChatOutput('Personal trend lacks sufficient evidence.')
                        reply = generated['response']
                        metadata.update(
                            stage=generated['stage'],
                            strategy=generated['strategy'],
                            status='ok',
                            safety_status='checked',
                            source_refs=refs,
                            fallback_reason=None,
                        )
            else:
                infer_started = time.perf_counter()
                raw_generated = responder_callable(payload)
                measured_ms = round((time.perf_counter() - infer_started) * 1000.0, 2)
                generated, parse_meta = parse_model_output(
                    raw_generated,
                    settings.MINDCARE_CHAT_MAX_OUTPUT_CHARS,
                )
                metadata.update(parse_meta)
                if metadata.get('inference_latency_ms') is None:
                    metadata['inference_latency_ms'] = measured_ms
                if not metadata.get('model_version'):
                    metadata['model_version'] = model_ver
                metadata['prompt_version'] = prompt_ver
                if (is_brief_confirmation(content) and
                        repeats_previous_reply(generated['response'], payload['messages'])):
                    raise RepeatedChatOutput('Repeated response after confirmation.')
                session.refresh_from_db()
                followup = session.state_json.get('followup_enabled', True) and allow_followup
                if not sources_valid(user, refs):
                    raise PermissionError('Context consent or source changed.')
                # Repaired or raw JSON must never bypass follow-up policy or Output Guard.
                if (not followup and (generated['strategy'] == 'questions' or asks_question(generated['response'])) or
                        get_configured_callable('MINDCARE_CHAT_OUTPUT_GUARD')(generated['response']) is not True):
                    raise InvalidChatOutput('Output did not pass the local guard.')
                if not trend_claim_is_grounded(generated['response'], facts):
                    raise InvalidChatOutput('Personal trend lacks sufficient evidence.')
                reply = generated['response']
                metadata.update(
                    stage=generated['stage'],
                    strategy=generated['strategy'],
                    status='ok',
                    safety_status='checked',
                    source_refs=refs,
                    fallback_reason=None,
                )
        except Exception as exc:
            if infer_started is not None and metadata.get('inference_latency_ms') is None:
                metadata['inference_latency_ms'] = round((time.perf_counter() - infer_started) * 1000.0, 2)
            exc_diag = getattr(exc, 'diagnostics', None)
            if exc_diag:
                metadata.update(sanitize_diagnostics(exc_diag))
            if not metadata.get('model_version'):
                metadata['model_version'] = model_ver
            metadata['prompt_version'] = prompt_ver
            provider_code = getattr(exc, 'code', None)
            if isinstance(exc, RepeatedChatOutput):
                reply = REPETITION_RESPONSE
            reason = ('REPEATED_MODEL_OUTPUT' if isinstance(exc, RepeatedChatOutput) else
                      provider_code if isinstance(provider_code, str) and provider_code in SPACE_ERROR_CODES else
                      'MODEL_TIMEOUT' if isinstance(exc, TimeoutError) else
                      'CONTEXT_CHANGED' if isinstance(exc, PermissionError) else
                      'INVALID_MODEL_OUTPUT' if isinstance(exc, (InvalidChatOutput, ValueError, TypeError)) else
                      'MODEL_UNAVAILABLE')
            metadata['fallback_reason'] = reason
            logger.warning('ESConv fallback reason=%s message_id=%s', reason, message.pk)
    with transaction.atomic():
        session = ChatSession.objects.select_for_update().filter(pk=session_id, user=user).first()
        if session is None:
            fail(404, 'SESSION_NOT_FOUND')
        completed = ChatMessage.objects.filter(session=session, role='assistant', reply_to_message=message).first()
        if completed:
            message.refresh_from_db()
            return reply_data(message, completed)
        if metadata['status'] == 'ok':
            # A session PATCH may have disabled questions while inference was
            # running. Recheck under the same lock that protects the final save.
            followup = session.state_json.get('followup_enabled', True) and allow_followup
            changed = not sources_valid(user, metadata['source_refs'])
            questions_blocked = not followup and (metadata['strategy'] == 'questions' or asks_question(reply))
            if changed or questions_blocked:
                reply = FALLBACK_RESPONSE
                metadata.update(stage=None, strategy=None, status='degraded', safety_status='degraded',
                                source_refs=[], fallback_reason='CONTEXT_CHANGED' if changed else 'OUTPUT_BLOCKED')
        assistant = ChatMessage.objects.create(session=session, reply_to_message=message, role='assistant',
                                               message_type='text', content=encrypt(reply), metadata=metadata)
        message.refresh_from_db()
        if metadata['status'] == 'ok':
            session.state_json = {**session.state_json, 'last_stage': metadata['stage'],
                                  'last_strategy': metadata['strategy'], 'pipeline_version': PIPELINE_VERSION}
        session.save(update_fields=['state_json', 'updated_at'])
        transaction.on_commit(lambda: _enqueue_analysis(message), robust=True)
    return reply_data(message, assistant)


def process_chat_light_analysis(message_id):
    """Worker entry point for MINDCARE_CHAT_ANALYSIS_ENQUEUE(message_id)."""
    from mindcare.services.light_analysis import LightAnalysisService
    message = ChatMessage.objects.select_related('session__user').get(pk=message_id, role='user')
    if not consent(message.session.user, 'ai_chat'):
        return {'status': 'CONSENT_REQUIRED'}
    return LightAnalysisService.analyze_chat_batch(message)
