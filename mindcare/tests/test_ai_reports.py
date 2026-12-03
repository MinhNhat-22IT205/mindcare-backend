import copy
import json
from datetime import timedelta
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from mindcare.api.common import encrypt, token_for
from mindcare.integrations.openrouter_reports import analyze
from mindcare.models import AnalysisReport, AnalysisRun, CheckIn, JournalEntry, User, UserConsent
from mindcare.services.analysis_errors import ReportAnalysisError
from mindcare.services.analysis_jobs import enqueue, fail_abandoned_runs
from mindcare.services.deep_analysis import DeepAnalysisService


MODEL = {'id': 'qwen/test:free', 'pricing': {'prompt': '0', 'completion': '0'},
         'architecture': {'input_modalities': ['text'], 'output_modalities': ['text']},
         'context_length': 32768, 'supported_parameters': ['response_format', 'reasoning']}
REPORT = {'emotion_summary': {'top_label': 'Lo lắng'}, 'concern_level': 'more_information_needed',
          'summary': 'Dữ liệu còn ít để mô tả xu hướng.', 'contributing_factors': ['Áp lực công việc được ghi nhận'],
          'recommendations': [{'type': 'coping', 'text': 'Thử chia nhỏ công việc.'}]}
CONTEXT = {'check_ins': [{'id': 'private-id', 'mood_level': 5, 'stress_level': None}],
           'journals': [], 'chat_messages': [], 'stress_trend': {'daily': [], 'weekly': []}}


def response(payload):
    return BytesIO(json.dumps(payload).encode())


def completion(report=None, **extra):
    return {'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(report or REPORT)}}], **extra}


@override_settings(OPENROUTER_API_KEY='test-key', OPENROUTER_REPORT_MODEL='',
                   OPENROUTER_REPORT_TIMEOUT_SECONDS=30, OPENROUTER_REPORT_MAX_TOKENS=2400)
class OpenRouterReportTests(SimpleTestCase):
    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_free_text_model_json_request_and_validated_result(self, http):
        http.side_effect = [response({'data': [MODEL, {**MODEL, 'id': 'other/model:free'},
                                                {**MODEL, 'id': 'qwen/paid'}]}), response(completion())]
        result = analyze(CONTEXT)
        request = http.call_args_list[1].args[0]
        sent = json.loads(request.data)
        self.assertEqual(sent['model'], MODEL['id'])
        self.assertEqual(sent['provider']['max_price'], {'prompt': 0, 'completion': 0})
        self.assertEqual(sent['response_format'], {'type': 'json_object'})
        self.assertTrue(sent['provider']['require_parameters'])
        self.assertNotIn('private-id', sent['messages'][1]['content'])
        self.assertEqual(request.get_header('Authorization'), 'Bearer test-key')
        self.assertEqual(result['_model_version'], MODEL['id'])
        self.assertEqual(result['emotion_summary']['source_count'], 0)
        self.assertIsNone(json.loads(sent['messages'][1]['content'])['check_ins'][0]['stress_level'])

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_catalog_without_free_text_models_never_calls_completion(self, http):
        http.return_value = response({'data': [{**MODEL, 'id': 'qwen/paid'},
                                               {**MODEL, 'pricing': {'prompt': '0', 'completion': '0.01'}},
                                               {**MODEL, 'id': 'audio/test:free', 'architecture': {
                                                   'input_modalities': ['text'], 'output_modalities': ['audio']}}]})
        with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_MODEL_UNAVAILABLE'):
            analyze(CONTEXT)
        self.assertEqual(http.call_count, 1)

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_pinned_nvidia_model_without_json_mode_is_used_and_output_validated(self, http):
        nvidia = {**MODEL, 'id': 'nvidia/nemotron-3-ultra-550b-a55b:free',
                  'supported_parameters': ['max_tokens', 'temperature', 'reasoning']}
        with override_settings(OPENROUTER_REPORT_MODEL=nvidia['id']):
            http.side_effect = [response({'data': [MODEL, nvidia]}), response(completion())]
            result = analyze(CONTEXT)
        sent = json.loads(http.call_args_list[1].args[0].data)
        self.assertEqual(sent['model'], nvidia['id'])
        self.assertNotIn('response_format', sent)
        self.assertNotIn('require_parameters', sent['provider'])
        self.assertEqual(sent['reasoning'], {'enabled': False})
        self.assertEqual(sent['provider']['max_price'], {'prompt': 0, 'completion': 0})
        self.assertEqual(result['_model_version'], nvidia['id'])

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_pinned_nvidia_is_never_replaced_by_available_qwen(self, http):
        with override_settings(OPENROUTER_REPORT_MODEL='nvidia/nemotron-3-ultra-550b-a55b:free'):
            http.return_value = response({'data': [MODEL]})
            with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_MODEL_UNAVAILABLE'):
                analyze(CONTEXT)
        self.assertEqual(http.call_count, 1)

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_auto_selection_accepts_free_models_from_other_providers(self, http):
        nvidia = {**MODEL, 'id': 'nvidia/test:free'}
        http.side_effect = [response({'data': [nvidia]}), response(completion())]
        self.assertEqual(analyze(CONTEXT)['_model_version'], nvidia['id'])

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_free_suffix_does_not_bypass_price_check_for_pinned_nvidia(self, http):
        nvidia = {**MODEL, 'id': 'nvidia/test:free', 'pricing': {'prompt': '0.001', 'completion': '0'}}
        with override_settings(OPENROUTER_REPORT_MODEL=nvidia['id']):
            http.return_value = response({'data': [nvidia]})
            with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_MODEL_UNAVAILABLE'):
                analyze(CONTEXT)
        self.assertEqual(http.call_count, 1)

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_explicit_missing_model_does_not_fall_back(self, http):
        with override_settings(OPENROUTER_REPORT_MODEL='qwen/missing:free'):
            http.return_value = response({'data': [MODEL]})
            with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_MODEL_UNAVAILABLE'):
                analyze(CONTEXT)
        self.assertEqual(http.call_count, 1)

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_no_key_paid_model_and_empty_sources_never_call_provider(self, http):
        for setting in ({'OPENROUTER_API_KEY': ''}, {'OPENROUTER_REPORT_MODEL': 'qwen/paid'}):
            with self.subTest(setting=setting), override_settings(**setting), self.assertRaises(ReportAnalysisError):
                analyze(CONTEXT)
        with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_NO_DATA'):
            analyze({'check_ins': [], 'journals': [], 'chat_messages': []})
        http.assert_not_called()

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_rate_limit_and_timeout_are_public_codes_without_provider_body(self, http):
        for error, code in [(HTTPError('https://example.test', 429, 'private body', {}, BytesIO(b'private')), 'REPORT_RATE_LIMITED'),
                            (TimeoutError('private context'), 'REPORT_TIMEOUT')]:
            http.side_effect = [response({'data': [MODEL]}), error]
            with self.subTest(code=code), self.assertRaisesRegex(ReportAnalysisError, code) as caught:
                analyze(CONTEXT)
            self.assertNotIn('private', str(caught.exception))

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_malformed_truncated_or_invalid_schema_is_rejected(self, http):
        invalid = [completion({**REPORT, 'summary': ''}), completion({**REPORT, 'recommendations': 'bad'}),
                   completion({**REPORT, 'concern_level': []}), completion({**REPORT, 'emotion_summary': {'top_label': 4}}),
                   {'choices': [{'finish_reason': 'length', 'message': {'content': json.dumps(REPORT)}}]},
                   {'choices': [{'finish_reason': 'stop', 'message': {'content': 'not json'}}]}]
        for output in invalid:
            http.side_effect = [response({'data': [MODEL]}), response(output)]
            with self.subTest(output=output), self.assertRaisesRegex(ReportAnalysisError, 'REPORT_INVALID_OUTPUT'):
                analyze(CONTEXT)

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_text_is_bounded_and_omissions_are_explicit(self, http):
        context = {**CONTEXT, 'journals': [{'content': 'nhật ký ' * 1000} for _ in range(20)]}
        http.side_effect = [response({'data': [{**MODEL, 'context_length': 131072}]}), response(completion())]
        result = analyze(context)
        sent = json.loads(json.loads(http.call_args_list[1].args[0].data)['messages'][1]['content'])
        self.assertEqual(len(sent['journals']), 12)
        self.assertEqual(len(sent['journals'][0]['content']), 1400)
        self.assertEqual(result['emotion_summary']['context_limits']['journals'],
                         {'total': 20, 'included': 12, 'truncated_texts': 12})


@override_settings(MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=',
                   MINDCARE_ANALYSIS_ENQUEUE='mindcare.services.analysis_jobs.enqueue',
                   MINDCARE_DEEP_ANALYZER='mindcare.integrations.openrouter_reports.analyze',
                   OPENROUTER_API_KEY='test-key', OPENROUTER_REPORT_MODEL='')
class ReportWorkflowTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(email='report@example.test', display_name='A',
                                       password_hash='unused', role='user', status='active', timezone='Asia/Ho_Chi_Minh')
        self.headers = {'HTTP_AUTHORIZATION': f'Bearer {token_for(self.user)}'}
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='grant', policy_version='v1')
        self.checkin = CheckIn.objects.create(user=self.user, checkin_date=timezone.now().date() - timedelta(days=2),
                                            recorded_at=timezone.now(), stress_level=5, mood_level=6)

    def create(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post('/api/v1/me/analysis-runs', data=json.dumps({'analysis_type': 'deep', 'window_days': 7}),
                                    content_type='application/json', **self.headers)

    def queued(self):
        return AnalysisRun.objects.create(user=self.user, analysis_type='deep', status='queued',
            period_start=timezone.now() - timedelta(days=7), period_end=timezone.now(), sufficiency_status='pending')

    @patch('mindcare.integrations.openrouter_reports.urlopen')
    def test_api_worker_and_report_card_payload_with_backdated_checkin(self, http):
        http.side_effect = [response({'data': [MODEL]}), response(completion())]
        created = self.create()
        self.assertEqual(created.status_code, 202, created.content)
        http.assert_not_called()
        run = AnalysisRun.objects.get(id=created.json()['data']['run_id'])
        self.assertEqual(run.period_start.astimezone(self.user_zone()).hour, 0)
        self.assertFalse(AnalysisReport.objects.exists())
        call_command('process_analysis_jobs', once=True, stdout=StringIO())
        run.refresh_from_db()
        self.assertEqual(run.status, 'completed')
        self.assertEqual(run.model_version, MODEL['id'])
        self.assertTrue(run.sources.filter(check_in=self.checkin).exists())
        report = self.client.get('/api/v1/me/analysis-reports/latest', **self.headers).json()['data']
        self.assertEqual(report['report']['recommendations'], REPORT['recommendations'])
        self.assertEqual(report['sufficiency']['observed_days'], 1)
        self.assertEqual(report['period']['start'], run.period_start.isoformat().replace('+00:00', 'Z'))
        self.assertEqual(report['report']['trend_metrics']['daily'][0]['date'], self.checkin.checkin_date.isoformat())

    def user_zone(self):
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.user.timezone)

    def test_duplicate_requests_share_one_active_job_and_claim_is_once(self):
        first = self.create()
        self.assertEqual(first.status_code, 202)
        self.assertEqual(self.create().status_code, 409)
        self.assertEqual(AnalysisRun.objects.count(), 1)
        run_id = first.json()['data']['run_id']
        DeepAnalysisService.run_for_queued(run_id, analyzer=lambda _context: copy.deepcopy(REPORT))
        self.assertIsNone(DeepAnalysisService.run_for_queued(run_id, analyzer=lambda _: self.fail('Second inference')))
        self.assertEqual(AnalysisReport.objects.count(), 1)

    @override_settings(OPENROUTER_API_KEY='')
    def test_missing_key_rejected_before_creating_job(self):
        result = self.create()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.json()['error']['code'], 'REPORT_NOT_CONFIGURED')
        self.assertFalse(AnalysisRun.objects.exists())

    def test_invalid_window_and_mixed_period_rejected(self):
        for fields in ({'window_days': 8}, {'window_days': True}, {'window_days': 7, 'period_start': '2026-01-01'}):
            result = self.client.post('/api/v1/me/analysis-runs', data=json.dumps({'analysis_type': 'deep', **fields}),
                                      content_type='application/json', **self.headers)
            self.assertEqual(result.status_code, 422)
        self.assertFalse(AnalysisRun.objects.exists())

    def test_failure_is_persisted_as_safe_code_and_retry_is_possible(self):
        run = self.queued()
        def fail_analysis(_context):
            raise ReportAnalysisError('REPORT_RATE_LIMITED')
        with self.assertRaises(ReportAnalysisError):
            DeepAnalysisService.run_for_queued(run.id, analyzer=fail_analysis)
        result = self.client.get(f'/api/v1/me/analysis-runs/{run.id}', **self.headers).json()['data']
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure_code'], 'REPORT_RATE_LIMITED')
        self.assertFalse(AnalysisReport.objects.exists())
        self.assertEqual(self.create().status_code, 202)

    def test_sources_opt_out_other_users_and_revocation_are_respected(self):
        UserConsent.objects.create(user=self.user, scope='ai_journal', action='grant', policy_version='v1')
        JournalEntry.objects.create(user=self.user, content=encrypt('private excluded'),
                                    experienced_at=timezone.now(), allow_ai_ref=False)
        run = self.queued()
        def analyzer(context):
            self.assertFalse(context['journals'])
            self.assertEqual([row['id'] for row in context['check_ins']], [str(self.checkin.id)])
            return copy.deepcopy(REPORT)
        DeepAnalysisService.run_for_queued(run.id, analyzer=analyzer)
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='revoke', policy_version='v1')
        self.assertIsNone(self.client.get('/api/v1/me/analysis-reports/latest', **self.headers).json()['data'])
        other = User.objects.create(email='other-report@example.test', display_name='B', password_hash='unused',
                                    role='user', status='active')
        self.assertEqual(self.client.get(f'/api/v1/me/analysis-runs/{run.id}/report',
            HTTP_AUTHORIZATION=f'Bearer {token_for(other)}').status_code, 404)

    def test_edit_during_inference_discards_report(self):
        run = self.queued()
        def analyzer(_context):
            self.checkin.note = 'Changed during inference'
            self.checkin.save(update_fields=['note', 'updated_at'])
            return copy.deepcopy(REPORT)
        with self.assertRaisesRegex(ReportAnalysisError, 'REPORT_DATA_CHANGED'):
            DeepAnalysisService.run_for_queued(run.id, analyzer=analyzer)
        self.assertFalse(AnalysisReport.objects.exists())
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')

    def test_consent_revoked_before_worker_prevents_inference(self):
        run = self.queued()
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='revoke', policy_version='v1')
        with self.assertRaises(PermissionError):
            DeepAnalysisService.run_for_queued(run.id, analyzer=lambda _: self.fail('Must not infer'))
        run.refresh_from_db()
        self.assertEqual(run.data_quality['failure_code'], 'CONSENT_REQUIRED')

    def test_crashed_worker_expires_and_allows_new_request(self):
        run = self.queued()
        run.status = 'running'
        run.data_quality = {'started_at': (timezone.now() - timedelta(minutes=11)).isoformat()}
        run.save()
        fail_abandoned_runs()
        run.refresh_from_db()
        self.assertEqual(run.status, 'failed')
        self.assertEqual(run.data_quality['failure_code'], 'REPORT_TIMEOUT')
        self.assertEqual(self.create().status_code, 202)


@override_settings(MINDCARE_ANALYSIS_ENQUEUE='mindcare.services.analysis_jobs.enqueue',
                   MINDCARE_DEEP_ANALYZER='mindcare.integrations.openrouter_reports.analyze',
                   OPENROUTER_API_KEY='test-key', OPENROUTER_REPORT_MODEL='')
class ReportEnqueueRaceTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(email='queue-race@example.test', display_name='A',
                                       password_hash='unused', role='user', status='active', timezone='UTC')
        UserConsent.objects.create(user=self.user, scope='ai_checkin', action='grant', policy_version='v1')

    def create(self):
        return self.client.post('/api/v1/me/analysis-runs',
            data=json.dumps({'analysis_type': 'deep', 'window_days': 7}), content_type='application/json',
            HTTP_AUTHORIZATION=f'Bearer {token_for(self.user)}')

    def test_worker_can_claim_job_before_enqueue_callback_finishes(self):
        def claim_then_enqueue(run_id):
            AnalysisRun.objects.filter(id=run_id).update(status='running')
            enqueue(run_id)
        with patch('mindcare.services.analysis_jobs.enqueue', side_effect=claim_then_enqueue):
            result = self.create()
        self.assertEqual(result.status_code, 202, result.content)
        self.assertEqual(AnalysisRun.objects.get().status, 'running')

    def test_enqueue_failure_does_not_overwrite_claimed_job(self):
        def claim_then_fail(run_id):
            AnalysisRun.objects.filter(id=run_id).update(status='running')
            raise RuntimeError('Private provider information must not be logged')
        with patch('mindcare.services.analysis_jobs.enqueue', side_effect=claim_then_fail):
            with self.assertLogs('mindcare.api', level='WARNING') as logs:
                result = self.create()
        self.assertEqual(result.status_code, 503)
        self.assertEqual(AnalysisRun.objects.get().status, 'running')
        self.assertTrue(any('error_type=RuntimeError' in line for line in logs.output))
        self.assertFalse(any('Private provider information' in line for line in logs.output))
