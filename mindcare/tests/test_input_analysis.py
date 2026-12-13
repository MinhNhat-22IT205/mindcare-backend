import json
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from mindcare.api.common import decrypt, token_for
from mindcare.models import AnalysisRun, CheckIn, JournalEntry, SafetyAlert, User, UserConsent
from mindcare.services.deep_analysis import DeepAnalysisService
from mindcare.services.input_analysis import input_safety, analyze_input
from mindcare.services.analysis_errors import ReportAnalysisError


@override_settings(MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=')
class InputAnalysisTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(email='input@example.test', role='user', status='active', timezone='Asia/Ho_Chi_Minh')
        self.other = User.objects.create(email='other@example.test', role='user', status='active', timezone='UTC')

    def call(self, method, path, payload=None, user=None):
        return self.client.generic(method.upper(), '/api/v1' + path, data=json.dumps(payload or {}),
            content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token_for(user or self.user)}')

    def checkin(self, **fields):
        response = self.call('post', '/me/checkins', {'stress_level': 4, 'mood_level': 8, 'sleep_hours': 7, **fields})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def journal(self, content, **fields):
        response = self.call('post', '/me/journals', {'content': content, **fields})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def answer(self, review, action='answer', answer='Áp lực vì hạn nộp bài ngày mai'):
        return self.call('post', f"/me/analysis-runs/{review['run_id']}/clarification",
                         {'action': action, **({'answer': answer} if action == 'answer' else {})})

    def grant(self):
        for scope in ('ai_checkin', 'ai_journal'):
            UserConsent.objects.create(user=self.user, scope=scope, action='grant', policy_version='v1')

    def test_normal_input_finishes_without_question_or_alert_or_network(self):
        with patch('urllib.request.urlopen', side_effect=AssertionError('Light must stay local')):
            row = self.checkin()
        review = row['light_analysis']
        self.assertEqual(review['decision'], 'CONTINUE')
        self.assertEqual(review['sufficiency_status'], 'sufficient_for_record')
        self.assertFalse(review['truth_verified'])
        self.assertIsNone(review['question'])
        self.assertFalse(SafetyAlert.objects.exists())
        self.assertFalse(row['light_analysis_queued'])

    def test_high_stress_without_reason_asks_one_optional_question(self):
        review = self.checkin(stress_level=10)['light_analysis']
        self.assertEqual(review['question_code'], 'high_stress')
        self.assertEqual(review['response_status'], 'pending')
        self.assertEqual(review['missing_fields'], ['context'])
        self.assertFalse(SafetyAlert.objects.exists())

    def test_high_stress_with_context_does_not_ask_again(self):
        review = self.checkin(stress_level=10, note='Tôi đang áp lực vì công việc')['light_analysis']
        self.assertEqual(review['decision'], 'CONTINUE')

    def test_low_mood_and_short_sleep_has_priority_over_stress_question(self):
        review = self.checkin(stress_level=10, mood_level=2, sleep_hours=3)['light_analysis']
        self.assertEqual(review['question_code'], 'low_mood_sleep')
        self.assertFalse(SafetyAlert.objects.exists())

    def test_zero_values_are_real_values_and_missing_scores_are_not_invented(self):
        row = self.checkin(stress_level=0, mood_level=None, sleep_hours=0)
        self.assertEqual(row['light_analysis']['missing_fields'], ['mood_level'])
        self.assertEqual(row['light_analysis']['question_code'], 'missing_scores')
        check = CheckIn.objects.get(id=row['id'])
        self.assertEqual(check.stress_level, 0)
        self.assertIsNone(check.mood_level)

    def test_journal_difference_asks_gently_and_preserves_both_sources(self):
        self.grant()
        check = self.checkin(stress_level=10)
        row = self.journal('Hôm nay rất ổn')
        review = row['light_analysis']
        self.assertEqual(review['question_code'], 'different_signals')
        self.assertIn('cùng tồn tại', review['question'])
        run = AnalysisRun.objects.get(id=review['run_id'])
        self.assertEqual(run.sources.count(), 2)
        self.assertEqual(CheckIn.objects.get(id=check['id']).stress_level, 10)
        self.assertEqual(decrypt(JournalEntry.objects.get(id=row['id']).content), 'Hôm nay rất ổn')

    def test_journal_context_is_not_combined_without_both_permissions(self):
        self.checkin(stress_level=10)
        row = self.journal('Hôm nay rất ổn')
        self.assertEqual(row['light_analysis']['decision'], 'CONTINUE')
        self.assertEqual(AnalysisRun.objects.get(id=row['light_analysis']['run_id']).sources.count(), 1)

    def test_record_opt_out_is_respected_for_cross_record_comparison(self):
        self.grant()
        self.checkin(stress_level=10, allow_ai_personalize=False)
        self.assertEqual(self.journal('Hôm nay rất ổn')['light_analysis']['decision'], 'CONTINUE')

    def test_tiny_journal_requests_context_but_still_saves(self):
        self.checkin()
        row = self.journal('...')
        self.assertEqual(row['light_analysis']['question_code'], 'limited_journal')
        self.assertTrue(JournalEntry.objects.filter(id=row['id']).exists())

    def test_safety_overrides_questions_even_without_ai_permission(self):
        row = self.checkin(stress_level=10, mood_level=2, sleep_hours=3,
                           note='Tôi muốn tự tử ngay bây giờ', allow_ai_personalize=False)
        review = row['light_analysis']
        self.assertEqual(review['decision'], 'SAFETY')
        self.assertIsNone(review['question'])
        alert = SafetyAlert.objects.get(id=review['safety_alert_id'])
        self.assertEqual(alert.severity, 'urgent')
        self.assertEqual(alert.status, 'pending_review')
        self.assertNotIn('Nội dung', alert.reason)
        self.assertFalse(alert.deliveries.exists())

    def test_journal_and_its_title_are_screened_locally(self):
        self.checkin()
        for fields in ({'content': 'Tôi vừa uống thuốc quá liều'},
                       {'content': 'Tôi đang cảm thấy rất khó khăn', 'title': 'Tôi muốn tự tử ngay bây giờ'}):
            review = self.journal(**fields, allow_ai_ref=False)['light_analysis']
            self.assertEqual(review['decision'], 'SAFETY')
            self.assertEqual(review['severity'], 'urgent')

    def test_denials_quotations_hypotheticals_and_third_person_are_not_intentions(self):
        for value in ('Tôi không muốn tự tử', 'Tôi không muốn tự làm hại mình',
                      'Tôi không có ý định tự tử', 'Tôi chưa từng muốn tự tử',
                      'Nhân vật nói “tôi muốn tự tử ngay bây giờ”', 'Nếu tôi muốn tự tử thì sao?',
                      'Bạn tôi muốn tự tử ngay bây giờ', 'Tôi đọc về phòng ngừa tự tử'):
            with self.subTest(value=value):
                self.assertIsNone(input_safety(value))
        self.assertEqual(input_safety('Tôi không muốn tự tử. Nhưng tôi vừa uống thuốc quá liều')['severity'], 'urgent')

    def test_answer_is_encrypted_and_does_not_change_original_record(self):
        row = self.checkin(stress_level=10)
        review = row['light_analysis']
        response = self.answer(review)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['response_status'], 'answered')
        stored = AnalysisRun.objects.get(id=review['run_id']).data_quality['input_review']
        self.assertNotIn('Áp lực', json.dumps(stored, ensure_ascii=False))
        self.assertIn('hạn nộp bài', decrypt(stored['answer_encrypted']))
        original = CheckIn.objects.get(id=row['id'])
        self.assertEqual(original.note, '')
        self.assertEqual(original.stress_level, 10)
        self.assertEqual(self.call('get', '/me/input-reviews').json()['data']['items'], [])

    def test_skip_preserves_missing_context_and_is_idempotent(self):
        review = self.checkin(stress_level=10)['light_analysis']
        for _ in range(2):
            response = self.answer(review, action='skip')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['data']['sufficiency_status'], 'needs_context')
        self.assertEqual(self.answer(review).status_code, 409)

    def test_danger_in_answer_routes_to_safety_once_on_retry(self):
        review = self.checkin(stress_level=10)['light_analysis']
        for _ in range(2):
            response = self.answer(review, answer='Tôi muốn chết ngay bây giờ')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['data']['decision'], 'SAFETY')
        self.assertEqual(SafetyAlert.objects.count(), 1)

    def test_pending_questions_survive_refresh_and_are_owned(self):
        review = self.checkin(stress_level=10)['light_analysis']
        self.assertEqual(self.call('get', '/me/input-reviews').json()['data']['items'][0]['run_id'], review['run_id'])
        path = f"/me/analysis-runs/{review['run_id']}/clarification"
        self.assertEqual(self.call('post', path, {'action': 'skip'}, self.other).status_code, 404)
        self.assertEqual(self.call('get', '/me/input-reviews', user=self.other).json()['data']['items'], [])

    def test_edit_invalidates_old_question_and_noop_edit_does_not_reopen_skip(self):
        row = self.checkin(stress_level=10)
        review = row['light_analysis']
        self.answer(review, action='skip')
        same = self.call('patch', f"/me/checkins/{row['id']}", {'stress_level': 10}).json()['data']['light_analysis']
        self.assertEqual(same['run_id'], review['run_id'])
        self.assertEqual(same['response_status'], 'skipped')
        updated = self.call('patch', f"/me/checkins/{row['id']}", {'stress_level': 3})
        self.assertEqual(updated.json()['data']['light_analysis']['decision'], 'CONTINUE')
        self.assertEqual(self.answer(review).status_code, 409)

    def test_checkin_edits_recheck_same_day_journal_and_invalidate_linked_question(self):
        self.grant()
        check = self.checkin(stress_level=10)
        journal_review = self.journal('Hôm nay rất ổn')['light_analysis']
        updated = self.call('patch', f"/me/checkins/{check['id']}", {'stress_level': 9})
        self.assertEqual(updated.json()['data']['light_analysis']['question_code'], 'different_signals')
        self.assertEqual(self.answer(journal_review).status_code, 409)

    def test_negative_journal_does_not_match_positive_lexicon(self):
        self.grant()
        self.checkin(stress_level=10)
        self.assertNotEqual(self.journal('Hôm nay không ổn vì áp lực công việc')['light_analysis']['question_code'], 'different_signals')

    def test_journal_delete_removes_its_followup_and_encrypted_answer(self):
        self.checkin()
        row = self.journal('...')
        self.answer(row['light_analysis'])
        self.assertEqual(self.call('delete', f"/me/journals/{row['id']}").status_code, 204)
        self.assertFalse(AnalysisRun.objects.filter(id=row['light_analysis']['run_id']).exists())

    def test_export_includes_decrypted_answer_only_for_its_owner(self):
        review = self.checkin(stress_level=10)['light_analysis']
        self.answer(review)
        exported = self.call('get', '/me/data-export').json()
        self.assertIn('hạn nộp bài', exported['input_reviews'][0]['answer'])
        self.assertEqual(self.call('get', '/me/data-export', user=self.other).json()['input_reviews'], [])

    def test_deep_receives_answer_with_consent_and_rejects_reply_during_inference(self):
        self.grant()
        review = self.checkin(stress_level=10)['light_analysis']
        self.answer(review)
        def analyzer(context):
            self.assertIn('hạn nộp bài', context['check_ins'][0]['input_review']['answer'])
            return {'emotion_summary': {}, 'concern_level': 'limited', 'summary': 'Có bối cảnh', 'recommendations': []}
        DeepAnalysisService.run(self.user, 'manual', analyzer=analyzer)
        # A new source edit creates a new pending question.
        check = CheckIn.objects.get(user=self.user)
        pending = self.call('patch', f'/me/checkins/{check.id}', {'stress_level': 9}).json()['data']['light_analysis']
        def concurrent_answer(context):
            self.answer(pending)
            return {'emotion_summary': {}, 'concern_level': 'limited', 'summary': 'Cũ', 'recommendations': []}
        with self.assertRaises(ReportAnalysisError):
            DeepAnalysisService.run(self.user, 'manual', analyzer=concurrent_answer)

    def test_answer_validation(self):
        review = self.checkin(stress_level=10)['light_analysis']
        for payload in ({'action': 'answer', 'answer': '  '}, {'action': 'answer', 'answer': 'a' * 2001},
                        {'action': 'skip', 'answer': 'Không được gửi'}, {'action': 'unknown'}):
            response = self.call('post', f"/me/analysis-runs/{review['run_id']}/clarification", payload)
            self.assertEqual(response.status_code, 422)

    def test_revoked_cross_source_permission_hides_old_question(self):
        self.grant()
        self.checkin(stress_level=10)
        review = self.journal('Hôm nay rất ổn')['light_analysis']
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='revoke', policy_version='v1')
        pending = self.call('get', '/me/input-reviews').json()['data']['items']
        self.assertNotIn(review['run_id'], [item['run_id'] for item in pending])
        self.assertEqual(self.answer(review).status_code, 409)

    def test_pending_reviews_use_bounded_queries_and_still_hide_stale_sources(self):
        records = []
        for index in range(20):
            record = CheckIn.objects.create(user=self.user,
                checkin_date=timezone.localdate() - timedelta(days=index), recorded_at=timezone.now(),
                mood_level=1, sleep_hours=4, allow_ai_personalize=False)
            records.append(record)
            analyze_input(record)
        with self.assertNumQueries(3):
            response = self.call('get', '/me/input-reviews')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()['data']['items']), 20)
        CheckIn.objects.filter(id=records[0].id).update(updated_at=timezone.now() + timedelta(seconds=1))
        with self.assertNumQueries(3):
            response = self.call('get', '/me/input-reviews')
        self.assertEqual(len(response.json()['data']['items']), 19)

    def test_same_journal_text_and_image_keep_skipped_review_closed(self):
        import base64
        from io import BytesIO
        from PIL import Image
        output = BytesIO()
        Image.new('RGB', (4, 4), 'green').save(output, 'PNG')
        image = 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()
        self.checkin()
        row = self.journal('...', image_data=image)
        self.answer(row['light_analysis'], action='skip')
        updated = self.call('patch', f"/me/journals/{row['id']}", {'content': '...', 'image_data': row['image_data']})
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['data']['light_analysis']['run_id'], row['light_analysis']['run_id'])
        self.assertEqual(updated.json()['data']['light_analysis']['response_status'], 'skipped')
