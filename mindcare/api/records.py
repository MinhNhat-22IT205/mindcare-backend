from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from mindcare.api.common import (api, body, date_range, decrypt, encrypt,
                                 fail, invalidate_sources, local_today, owned, page, choice,
                                 parse_datetime, parse_date, respond, text_value)
from mindcare.api.record_metadata import (JOURNAL_BODY_BYTES, JOURNAL_FIELDS, checkin_metadata, journal_metadata)
from mindcare.models import (AnalysisReport, AnalysisSource, CheckIn,
                             JournalEntry, AnalysisRun, User)
from mindcare.services.light_analysis import LightAnalysisService
from mindcare.services.input_analysis import current_review


SCORES = ('stress_level', 'mood_level', 'anxiety_level', 'energy_level')
CHECKIN_FIELDS = {*SCORES, 'sleep_hours', 'note', 'mood_label', 'stress_label',
                  'sleep_quality', 'emotions', 'allow_ai_personalize'}


def checkin_data(item):
    return {'id': str(item.id), 'checkin_date': item.checkin_date, 'stress_level': item.stress_level,
            'mood_level': item.mood_level, 'anxiety_level': item.anxiety_level,
            'energy_level': item.energy_level, 'sleep_hours': item.sleep_hours,
            'note': item.note, 'mood_label': item.mood_label, 'stress_label': item.stress_label,
            'sleep_quality': item.sleep_quality, 'emotions': item.emotions,
            'allow_ai_personalize': item.allow_ai_personalize,
            'recorded_at': item.recorded_at, 'updated_at': item.updated_at}


def checkin_fields(data):
    result = {}
    for field, value in data.items():
        if field in SCORES:
            if value is not None and (type(value) is not int or not 0 <= value <= 10):
                fail(422, 'INVALID_CHECKIN_SCORE')
        elif field == 'sleep_hours':
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= 24):
                fail(422, 'INVALID_CHECKIN_SCORE')
        elif field == 'note':
            value = text_value(value, field, 2000, blank=True)
        result[field] = checkin_metadata(field, value)
    return result


def nonempty_checkin(data):
    if not any(data.get(field) is not None for field in (*SCORES, 'sleep_hours')) and not data.get('note'):
        fail(422, 'EMPTY_CHECKIN')


@api({'GET', 'POST'}, {'user'})
def checkins(request):
    user = request.api_user
    if request.method == 'GET':
        today = local_today(user)
        today_only = choice(request.GET.get('today', 'false'), {'true', 'false'}, 'today') == 'true'
        if today_only:
            if 'from' in request.GET or 'to' in request.GET:
                fail(422, 'INVALID_DATE_RANGE')
            start = end = today
        else:
            start, end = date_range(request, user, default_days=30, max_days=366)
        queryset = CheckIn.objects.filter(user=user, checkin_date__range=(start, end)).order_by('-checkin_date', '-id')
        result = page(request, queryset, checkin_data, 30)
        result['current_date'] = today
        if today_only:
            result['journal_ready'] = queryset.filter(mood_level__isnull=False, stress_level__isnull=False).exists()
        return respond(request, result)
    data = body(request, CHECKIN_FIELDS | {'checkin_date'})
    day = parse_date(data['checkin_date']) if 'checkin_date' in data else local_today(user)
    if day > local_today(user):
        fail(422, 'INVALID_DATE_RANGE')
    fields = checkin_fields({key: value for key, value in data.items() if key in CHECKIN_FIELDS})
    nonempty_checkin(fields)
    try:
        with transaction.atomic():
            User.objects.select_for_update().get(id=user.id)
            item = CheckIn.objects.create(user=user, checkin_date=day, recorded_at=timezone.now(), **fields)
            review = LightAnalysisService.analyze_input(item)
    except IntegrityError:
        fail(409, 'DUPLICATE_CHECKIN')
    from mindcare.safety_engine.orchestrator import assess_checkin_safety
    safety_eval = assess_checkin_safety(item)
    payload = {**checkin_data(item), 'light_analysis_queued': False, 'light_analysis': review}
    if safety_eval.get('safety_guidance') is not None:
        payload['safety_assessment'] = safety_eval
    return respond(request, payload, 201)


@api({'GET', 'PATCH'}, {'user'})
def checkin_detail(request, checkin_id):
    item = owned(CheckIn, request.api_user, checkin_id)
    if request.method == 'GET':
        return respond(request, checkin_data(item))
    data = body(request, CHECKIN_FIELDS)
    if not data:
        fail(422, 'VALIDATION_ERROR')
    fields = checkin_fields(data)
    changed = any(getattr(item, key) != value for key, value in fields.items())
    for key, value in fields.items():
        setattr(item, key, value)
    nonempty_checkin({field: getattr(item, field) for field in CHECKIN_FIELDS})
    if not changed and (review := current_review(item)):
        return respond(request, {**checkin_data(item), 'affected_reports_marked_outdated': 0, 'light_analysis': review})
    with transaction.atomic():
        User.objects.select_for_update().get(id=request.api_user.id)
        item = owned(CheckIn, request.api_user, checkin_id)
        for key, value in fields.items():
            setattr(item, key, value)
        item.save(update_fields=[*fields, 'updated_at'])
        count = invalidate_sources('check_in', [item.id])
        review = LightAnalysisService.analyze_input(item)
    from mindcare.safety_engine.orchestrator import assess_checkin_safety
    safety_eval = assess_checkin_safety(item)
    payload = {**checkin_data(item), 'affected_reports_marked_outdated': count, 'light_analysis': review}
    if safety_eval.get('safety_guidance') is not None:
        payload['safety_assessment'] = safety_eval
    return respond(request, payload)


def journal_day(user, experienced_at):
    return timezone.localtime(experienced_at, ZoneInfo(user.timezone)).date()


def require_journal_checkin(user, experienced_at):
    day = journal_day(user, experienced_at)
    checkin = CheckIn.objects.filter(user=user, checkin_date=day).first()
    if checkin is None:
        fail(409, 'CHECKIN_REQUIRED', 'Hãy check-in tâm trạng và mức căng thẳng trước khi viết nhật ký.')
    if checkin.mood_level is None or checkin.stress_level is None:
        fail(409, 'CHECKIN_INCOMPLETE', 'Hãy hoàn tất tâm trạng và mức căng thẳng trong check-in.')
    return checkin


def journal_data(item, *, preview=False, include_content=False, checkins_by_day=None):
    # Mood is read from the day's check-in, never copied into a second editable record.
    day = journal_day(item.user, item.experienced_at)
    checkin = (checkins_by_day.get(day) if checkins_by_day is not None else
               CheckIn.objects.filter(user_id=item.user_id, checkin_date=day).first())
    result = {'id': str(item.id), 'title': item.title,
              'checkin_id': str(checkin.id) if checkin else None, 'checkin_date': day,
              'mood_source': 'check_in' if checkin else None,
              'tag': checkin.mood_label if checkin else '',
              'emotions': checkin.emotions if checkin else [],
              'mood_score': checkin.mood_level if checkin else None,
              'allow_ai_ref': item.allow_ai_ref,
              'has_image': item._has_image if hasattr(item, '_has_image') else bool(item.image_data),
              'ai_estimate_label': item.ai_estimate_label,
              'ai_estimate_score': item.ai_estimate_score,
              'ai_estimate_model': item.ai_estimate_model,
              'analysis_status': 'completed' if item.ai_estimate_score is not None else 'not_analyzed',
              'experienced_at': item.experienced_at, 'created_at': item.created_at,
              'updated_at': item.updated_at}
    if preview:
        content = decrypt(item.content)
        result['preview'] = content[:120]
        if include_content:
            result['content'] = content
    else:
        result['content'] = decrypt(item.content)
        result['image_data'] = decrypt(item.image_data) if item.image_data else None
    return result


@api({'GET', 'POST'}, {'user'})
def journals(request):
    user = request.api_user
    if request.method == 'GET':
        start, end = date_range(request, user, default_days=30, max_days=366)
        include_content = choice(request.GET.get('include_content', 'false'), {'true', 'false'}, 'include_content') == 'true'
        # List pages need image presence, not encrypted image blobs from the database.
        queryset = (JournalEntry.objects.select_related('user').defer('image_data')
                    .annotate(_has_image=~Q(image_data=''))
                    .filter(user=user, experienced_at__date__range=(start, end)).order_by('-created_at', '-id'))
        checkins_by_day = {row.checkin_date: row for row in CheckIn.objects.filter(
            user=user, checkin_date__range=(start - timedelta(days=1), end + timedelta(days=1)))}
        return respond(request, page(request, queryset,
            lambda item: journal_data(item, preview=True, include_content=include_content,
                                      checkins_by_day=checkins_by_day), 20))
    data = body(request, JOURNAL_FIELDS, {'content'}, max_bytes=JOURNAL_BODY_BYTES)
    content = text_value(data['content'], 'content', 10000)
    experienced_at = parse_datetime(data['experienced_at']) if data.get('experienced_at') else timezone.now()
    if experienced_at > timezone.now() + timedelta(minutes=5):
        fail(422, 'VALIDATION_ERROR')
    metadata = journal_metadata(data)
    require_journal_checkin(user, experienced_at)
    with transaction.atomic():
        User.objects.select_for_update().get(id=user.id)
        require_journal_checkin(user, experienced_at)
        item = JournalEntry.objects.create(user=user, content=encrypt(content), experienced_at=experienced_at,
                                           **metadata)
        review = LightAnalysisService.analyze_input(item)
    from mindcare.safety_engine.orchestrator import assess_journal_entry_safety
    safety_eval = assess_journal_entry_safety(item)
    return respond(request, {
        **journal_data(item),
        'light_analysis_queued': False,
        'light_analysis': review,
        'safety_assessment': safety_eval,
    }, 201)


@api({'GET', 'PATCH', 'DELETE'}, {'user'})
def journal_detail(request, journal_id):
    item = owned(JournalEntry, request.api_user, journal_id)
    if request.method == 'GET':
        return respond(request, journal_data(item))
    if request.method == 'DELETE':
        with transaction.atomic():
            User.objects.select_for_update().get(id=request.api_user.id)
            item = owned(JournalEntry, request.api_user, journal_id)
            invalidate_sources('journal', [item.id])
            AnalysisRun.objects.filter(user=request.api_user, analysis_type='light',
                data_quality__input_review__source_type='journal',
                data_quality__input_review__source_id=str(item.id)).delete()
            AnalysisReport.objects.filter(analysis_run__sources__journal=item).delete()
            AnalysisSource.objects.filter(journal=item).delete()
            item.delete()
        return respond(request, status=204)
    data = body(request, JOURNAL_FIELDS, max_bytes=JOURNAL_BODY_BYTES)
    if not data:
        fail(422, 'VALIDATION_ERROR')
    metadata_input = data
    if 'image_data' in data and data['image_data'] == (decrypt(item.image_data) if item.image_data else ''):
        # The editor sends the already-normalized image back. Preserve its bytes
        # instead of recompressing JPEG and turning a no-op into a new revision.
        metadata_input = {key: value for key, value in data.items() if key != 'image_data'}
    fields = journal_metadata(metadata_input)
    changed = any((decrypt(item.image_data) if item.image_data else '') != (decrypt(value) if value else '')
                  if key == 'image_data' else getattr(item, key) != value for key, value in fields.items())
    if 'content' in data:
        content = text_value(data['content'], 'content', 10000)
        changed = changed or decrypt(item.content) != content
        item.content = encrypt(content)
        item.ai_estimate_label = ''
        item.ai_estimate_score = None
        item.ai_estimate_model = ''
        fields.update(ai_estimate_label='', ai_estimate_score=None, ai_estimate_model='')
    if 'experienced_at' in data:
        old_time = item.experienced_at
        item.experienced_at = parse_datetime(data['experienced_at'])
        changed = changed or item.experienced_at != old_time
        if item.experienced_at > timezone.now() + timedelta(minutes=5):
            fail(422, 'VALIDATION_ERROR')
        require_journal_checkin(request.api_user, item.experienced_at)
    for field, value in fields.items():
        setattr(item, field, value)
    if not changed and (review := current_review(item)):
        # No-op edits keep an answered/skipped question closed and avoid duplicate safety inference.
        item.refresh_from_db()
        from mindcare.safety_engine.orchestrator import assess_journal_entry_safety
        safety_eval = assess_journal_entry_safety(item)
        return respond(request, {
            **journal_data(item),
            'affected_reports_marked_outdated': 0,
            'light_analysis': review,
            'safety_assessment': safety_eval,
        })
    with transaction.atomic():
        User.objects.select_for_update().get(id=request.api_user.id)
        item.save(update_fields=list(set(data) | set(fields) | {'updated_at'}))
        count = invalidate_sources('journal', [item.id])
        review = LightAnalysisService.analyze_input(item)
    from mindcare.safety_engine.orchestrator import assess_journal_entry_safety
    safety_eval = assess_journal_entry_safety(item)
    return respond(request, {
        **journal_data(item),
        'affected_reports_marked_outdated': count,
        'light_analysis': review,
        'safety_assessment': safety_eval,
    })


@api({'GET'}, {'user'})
def journal_prompts(request):
    prompts = {'stress': [('stress-01', 'Điều gì khiến bạn áp lực hôm nay?')],
               'gratitude': [('gratitude-01', 'Hôm nay bạn biết ơn điều gì?')],
               'reflection': [('reflection-01', 'Điều gì khiến bạn mệt nhất hôm nay?')]}
    category = request.GET.get('category')
    if category and category not in prompts:
        fail(422, 'INVALID_CATEGORY')
    items = [{'id': key, 'text': prompt} for name, values in prompts.items()
             if not category or category == name for key, prompt in values]
    return respond(request, {'items': items})
