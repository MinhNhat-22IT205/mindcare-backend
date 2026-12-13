"""Immediate, local input review. Rules request context; they cannot verify truth.

Reviews live in AnalysisRun, with versioned AnalysisSources. Free-text answers are
encrypted and never replace the user's original scores or journal.
"""
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone

from mindcare.api.common import consent, decrypt, encrypt, fail
from mindcare.models import AnalysisRun, AnalysisSource, CheckIn, JournalEntry, SafetyAlert, User
from mindcare.services.chat_safety import detect_safety, normalized


VERSION = 'input-rules-v1'
QUESTIONS = {
    'missing_scores': 'Bạn có muốn bổ sung tâm trạng và mức căng thẳng trong check-in để có thêm thông tin không?',
    'high_stress': 'Bạn đang ghi nhận mức căng thẳng cao. Bạn có muốn chia sẻ điều gì đang khiến mình áp lực không?',
    'low_mood_sleep': 'Tâm trạng của bạn đang thấp và bạn ngủ ít. Bạn có muốn chia sẻ thêm về hôm nay không?',
    'different_signals': 'Bạn viết rằng mình ổn, trong khi mức căng thẳng đang cao. Hai cảm nhận có thể cùng tồn tại. Bạn có muốn nói rõ hơn không?',
    'limited_journal': 'Nhật ký này còn ít thông tin để hiểu bối cảnh. Bạn có muốn chia sẻ thêm về điều đã xảy ra hoặc cảm nhận của mình không?',
}


def has_context(text):
    words = re.findall(r'[^\W\d_]+', text, re.UNICODE)
    return len(words) >= 3 and sum(map(len, words)) >= 10 and normalized(text).strip(' .!?') not in {
        'khong biet nua', 'khong co gi', 'khong muon noi', 'khong muon chia se',
    }


def input_safety(text):
    # Screen clauses separately so a denial/quotation cannot become the speaker's
    # intention. This is conservative pattern matching, not a safety assessment.
    text = re.sub(r'[“\"][^”\"]*[”\"]|‘[^’]*’', ' ', text)
    found = None
    for clause in re.split(r'[.!?\n;]+|\bnhưng\b|\bbut\b', text, flags=re.IGNORECASE):
        value = normalized(clause)
        if re.search(r'\b(?:neu (?:toi|minh|em)|gia su|vi du|if i)\b', value):
            continue
        value = re.sub(r'\b(?:ban|anh|chi|me|bo|em|dong nghiep|nhan vat|nguoi quen) (?:cua )?(?:toi|minh)\b',
                       'nguoi khac', value)
        value = re.sub(r'\b(?:toi|minh|em|tao) (?:khong|chua) (?:he |tung )?(?:(?:co )?y dinh|muon|dinh|se) '
                       r'(?:tu lam hai|tu hai|tu tu|chet|giet)\b', '', value)
        signal = detect_safety(value)
        if signal:
            found = signal
            if signal['severity'] == 'urgent':
                break
    return found


def _positive_statement(text):
    value = normalized(text)
    # A small explicit lexicon, intentionally not a general sentiment classifier.
    value = re.sub(r'\b(?:khong|chang|chua|cha) (?:he )?(?:rat |thuc su )?(?:on|vui|tot|hanh phuc)\b', '', value)
    return bool(re.search(r'\b(?:hom nay (?:rat |thuc su )?on|(?:toi|minh|em) (?:cam thay |thay )?(?:rat |van )?on|'
                          r'hom nay (?:rat )?(?:vui|tot)|everything is (?:fine|great)|i am (?:fine|great))\b', value))


def _permitted(record):
    if isinstance(record, CheckIn):
        return record.allow_ai_personalize and consent(record.user, 'ai_checkin')
    return record.allow_ai_ref and consent(record.user, 'ai_journal')


def review_data(run):
    review = run.data_quality['input_review']
    return {'run_id': str(run.id), 'source_type': review['source_type'], 'source_id': review['source_id'],
            'source_date': review['source_date'],
            'decision': review['decision'], 'question_code': review['question_code'],
            'question': QUESTIONS.get(review['question_code']), 'response_status': review['response_status'],
            'sufficiency_status': run.sufficiency_status, 'missing_fields': run.missing_fields,
            'safety_alert_id': review.get('safety_alert_id'), 'severity': review.get('severity'),
            'rules_version': run.pipeline_version, 'truth_verified': False}


def source_current(run, *, permitted_scopes=None):
    review = run.data_quality.get('input_review', {})
    if not review or run.status != 'completed':
        return False
    versions = review['source_versions']
    sources = (run.current_review_sources if hasattr(run, 'current_review_sources') else
               list(run.sources.select_related('check_in', 'journal')))
    records = [source.check_in or source.journal for source in sources]
    if not records or any(record is None for record in records):
        return False
    if len(records) > 1:
        def permitted(record):
            if permitted_scopes is None:
                return _permitted(record)
            if isinstance(record, CheckIn):
                return record.allow_ai_personalize and permitted_scopes.get('ai_checkin', False)
            return record.allow_ai_ref and permitted_scopes.get('ai_journal', False)
        if not all(permitted(record) for record in records):
            return False
    return {str(record.id): record.updated_at.isoformat() for record in records} == versions


def current_review(record):
    run = AnalysisRun.objects.filter(user=record.user, analysis_type='light', status='completed',
        data_quality__input_review__source_id=str(record.id)).order_by('-created_at', '-id').first()
    return review_data(run) if run and source_current(run) else None


@transaction.atomic
def analyze_input(record):
    """Called inside the save transaction; no queue, model or network required."""
    is_checkin = isinstance(record, CheckIn)
    user = record.user
    source_type = 'check_in' if is_checkin else 'journal'
    content = record.note if is_checkin else decrypt(record.content)
    checkin = record if is_checkin else None
    related = None
    # Reading the submitted input locally is validation. Combining stored sources
    # for personalization additionally requires both source permissions.
    if _permitted(record):
        if is_checkin:
            start = datetime.combine(record.checkin_date, time.min, tzinfo=ZoneInfo(user.timezone))
            journal = JournalEntry.objects.filter(user=user, allow_ai_ref=True, experienced_at__gte=start,
                experienced_at__lt=start + timedelta(days=1)).order_by('-experienced_at', '-id').first()
            if journal and _permitted(journal):
                related = journal
        else:
            day = timezone.localtime(record.experienced_at, ZoneInfo(user.timezone)).date()
            candidate = CheckIn.objects.filter(user=user, checkin_date=day).first()
            if candidate and _permitted(candidate):
                checkin = related = candidate
    signal = input_safety(content if is_checkin else f'{record.title}\n{content}')
    missing = []
    question = None
    if signal is None:
        stress = checkin.stress_level if checkin else None
        positive_text = decrypt(related.content) if is_checkin and isinstance(related, JournalEntry) else content
        if stress is not None and stress >= 8 and _positive_statement(positive_text):
            question = 'different_signals'
        elif is_checkin and checkin.mood_level is not None and checkin.mood_level <= 2 and checkin.sleep_hours is not None and checkin.sleep_hours < 6:
            question = 'low_mood_sleep'
        elif stress is not None and stress >= 8 and not has_context(content):
            question = 'high_stress'
        elif is_checkin and (checkin.mood_level is None or checkin.stress_level is None):
            question = 'missing_scores'
            missing = [field for field in ('mood_level', 'stress_level') if getattr(checkin, field) is None]
        elif not is_checkin and not has_context(content):
            question = 'limited_journal'
    if question and not missing:
        missing = ['context']
    decision = 'SAFETY' if signal else 'ASK_FOLLOWUP' if question else 'CONTINUE'
    sources = [record] + ([related] if related else [])
    now = timezone.now()
    review = {'source_type': source_type, 'source_id': str(record.id),
              'source_date': (record.checkin_date if is_checkin else
                  timezone.localtime(record.experienced_at, ZoneInfo(user.timezone)).date()).isoformat(),
              'source_versions': {str(item.id): item.updated_at.isoformat() for item in sources},
              'decision': decision, 'question_code': question,
              'response_status': 'pending' if question else 'not_required', 'truth_verified': False}
    run = AnalysisRun.objects.create(user=user, analysis_type='light', trigger_source=source_type,
        status='completed', period_start=now, period_end=now, completed_at=now,
        sufficiency_status='needs_context' if question else 'safety_priority' if signal else 'sufficient_for_record',
        missing_fields=missing, data_quality={'input_review': review, 'self_reported': True},
        pipeline_version=VERSION)
    for item in sources:
        AnalysisSource.objects.create(analysis_run=run, **{'check_in' if isinstance(item, CheckIn) else 'journal': item})
    if signal:
        _safety_alert(run, review, signal)
    return review_data(run)


def _safety_alert(run, review, signal):
    alert, _ = SafetyAlert.objects.get_or_create(user=run.user, analysis_run=run, status='pending_review',
        defaults={'trigger_type': f"{review['source_type']}_signal", 'severity': signal['severity'],
                  'reason': encrypt('Nội dung tự nhập có tín hiệu cần người hỗ trợ xem xét.')})
    review.update(decision='SAFETY', safety_alert_id=str(alert.id), severity=signal['severity'])
    run.sufficiency_status = 'safety_priority'
    run.save(update_fields=['data_quality', 'sufficiency_status'])


@transaction.atomic
def answer_review(user, run_id, action, answer=''):
    User.objects.select_for_update().get(id=user.id)
    try:
        run = AnalysisRun.objects.select_for_update().get(id=run_id, user=user, analysis_type='light')
    except AnalysisRun.DoesNotExist:
        fail(404, 'NOT_FOUND')
    if not source_current(run):
        fail(409, 'INPUT_REVIEW_OUTDATED')
    review = run.data_quality['input_review']
    if review['response_status'] != 'pending':
        # Identical retries are harmless; do not create another alert or overwrite.
        same = review['response_status'] == ('answered' if action == 'answer' else 'skipped')
        if same and (action != 'answer' or decrypt(review.get('answer_encrypted', '')) == answer):
            return review_data(run)
        fail(409, 'INPUT_REVIEW_CLOSED')
    review['response_status'] = 'answered' if action == 'answer' else 'skipped'
    review['answered_at'] = timezone.now().isoformat()
    if action == 'answer':
        review['answer_encrypted'] = encrypt(answer)
        signal = input_safety(answer)
        if signal:
            _safety_alert(run, review, signal)
        elif has_context(answer):
            run.sufficiency_status = 'context_provided'
            run.missing_fields = [field for field in run.missing_fields if field != 'context']
    # New context invalidates a report based on the previous version of context.
    source_ids = run.sources.values_list('check_in_id', 'journal_id')
    check_ids, journal_ids = zip(*source_ids)
    from django.db.models import Q
    AnalysisRun.objects.filter(user=user, analysis_type='deep', status='completed').filter(
        Q(sources__check_in_id__in=[key for key in check_ids if key]) |
        Q(sources__journal_id__in=[key for key in journal_ids if key])).distinct().update(status='outdated')
    run.save(update_fields=['data_quality', 'sufficiency_status', 'missing_fields'])
    return review_data(run)


def attach_reviews(user, checkins, journals):
    """Consent-filtered, current review context for Deep; return revision snapshots."""
    from django.db.models import Q
    records = {str(item.id): item for item in [*checkins, *journals]}
    snapshots = {}
    output = {}
    runs = AnalysisRun.objects.filter(user=user, analysis_type='light', status='completed').filter(
        Q(sources__check_in_id__in=[item.id for item in checkins]) |
        Q(sources__journal_id__in=[item.id for item in journals])).distinct().order_by('-created_at', '-id')
    for run in runs:
        review = run.data_quality.get('input_review')
        if not review or review['source_id'] not in records or review['source_id'] in output or not source_current(run):
            continue
        if any(key not in records for key in review['source_versions']):
            continue
        output[review['source_id']] = {'question_code': review['question_code'],
            'response_status': review['response_status'], 'truth_verified': False,
            'answer': decrypt(review['answer_encrypted']) if review.get('answer_encrypted') else None}
        snapshots[run.id] = run.data_quality
    return output, snapshots
