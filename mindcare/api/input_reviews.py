from mindcare.api.common import api, body, choice, respond, text_value
from mindcare.models import AnalysisRun
from mindcare.services.input_analysis import answer_review, review_data, source_current


@api({'GET'}, {'user'})
def pending_reviews(request):
    runs = AnalysisRun.objects.filter(user=request.api_user, analysis_type='light', status='completed',
        data_quality__input_review__response_status='pending').order_by('-created_at', '-id')
    # Newest questions first, bounded for a returning user. Never re-open stale input.
    return respond(request, {'items': [review_data(run) for run in runs[:30] if source_current(run)]})


@api({'POST'}, {'user'})
def clarification(request, run_id):
    data = body(request, {'action', 'answer'}, {'action'})
    action = choice(data['action'], {'answer', 'skip'}, 'action')
    answer = text_value(data.get('answer', ''), 'answer', 2000, blank=action == 'skip')
    if action == 'skip' and answer:
        from mindcare.api.common import fail
        fail(422, 'VALIDATION_ERROR')
    return respond(request, answer_review(request.api_user, run_id, action, answer))
