"""Migration verification tests for Qwen3.5-9B, Prompt V3, JSON Repair, and Rollback."""
import json
from io import BytesIO
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, TestCase, override_settings

from mindcare import chat_contract
from mindcare.api.common import token_for
from mindcare.chat_contract import (
    DIAGNOSTIC_HEADER, PIPELINE_VERSION, PROMPT_VERSION_V2, PROMPT_VERSION_V3,
    SYSTEM_PROMPT_V2, SYSTEM_PROMPT_V3, parse_model_output,
)
from mindcare.models import AlertDelivery, ChatMessage, ChatSession, SafetyAlert, User
from mindcare.services.chat_safety import FALLBACK_RESPONSE, SAFETY_RESPONSE


TEST_KEY = 'MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA='


class JsonParserUnitTests(SimpleTestCase):
    def test_all_required_json_parser_scenarios(self):
        # 1. Valid native JSON
        valid_raw = json.dumps({
            'stage': 'comforting',
            'strategy': 'reflection_of_feelings',
            'response': 'Mình hiểu cảm giác thất vọng của bạn lúc này.',
        }, ensure_ascii=False)
        parsed, meta = parse_model_output(valid_raw, max_chars=600, stop_reason='eos')
        self.assertEqual(parsed['stage'], 'comforting')
        self.assertTrue(meta['raw_json_valid'])
        self.assertFalse(meta['repair_applied'])
        self.assertTrue(meta['contract_valid'])

        # 2. Missing final closing brace '}' (observed in EXP-14 native Qwen3.5 outputs)
        missing_brace = valid_raw[:-1]
        repaired, r_meta = parse_model_output(missing_brace, max_chars=600, stop_reason='eos')
        self.assertEqual(repaired, parsed)
        self.assertFalse(r_meta['raw_json_valid'])
        self.assertTrue(r_meta['repair_applied'])
        self.assertEqual(r_meta['repair_type'], 'missing_closing_brace')
        self.assertTrue(r_meta['repaired_json_valid'])
        self.assertTrue(r_meta['contract_valid'])

        # 3-9. Strict rejection cases (never auto-assign labels, never truncate/guess response)
        rejected = [
            ('missing_response', '{"stage":"comforting","strategy":"reflection_of_feelings"}'),
            ('missing_response_after_brace_repair', '{"stage":"comforting","strategy":"reflection_of_feelings"'),
            ('invalid_stage', '{"stage":"unknown","strategy":"reflection_of_feelings","response":"Mình hiểu."}'),
            ('invalid_strategy', '{"stage":"comforting","strategy":"unknown","response":"Mình hiểu."}'),
            ('empty_response', '{"stage":"comforting","strategy":"reflection_of_feelings","response":"   "}'),
            ('extra_keys', '{"stage":"comforting","strategy":"reflection_of_feelings","response":"Mình hiểu.","extra":"x"}'),
            ('incomplete_unclosed_string', '{"stage":"comforting","strategy":"reflection_of_feelings","response":"Mình hiểu cảm giác'),
            ('yaml_plain_text_no_regex_guess', 'stage: action\nstrategy: providing_suggestions\nresponse: Hãy nghỉ 5 phút.'),
            ('exceeds_char_limit', json.dumps({'stage': 'comforting', 'strategy': 'others', 'response': 'x' * 601})),
        ]
        for name, raw in rejected:
            with self.subTest(case=name):
                with self.assertRaises(chat_contract.InvalidChatOutput) as caught:
                    parse_model_output(raw, max_chars=600, stop_reason='eos')
                self.assertFalse(caught.exception.diagnostics.get('contract_valid', False))

        # Truncated at max_new_tokens must never be repaired even if ending at '"'
        with self.assertRaises(chat_contract.InvalidChatOutput) as caught:
            parse_model_output(missing_brace, max_chars=600, stop_reason='max_new_tokens')
        self.assertFalse(caught.exception.diagnostics.get('repair_applied', False))


@override_settings(
    MINDCARE_DATA_ENCRYPTION_KEY=TEST_KEY,
    MINDCARE_SAFETY_DETECTOR='mindcare.services.chat_safety.detect_safety',
    MINDCARE_CHAT_OUTPUT_GUARD='mindcare.services.chat_safety.guard_output',
    MINDCARE_CHAT_MAX_INPUT_TOKENS=8192,
    MINDCARE_CHAT_ANALYSIS_ENQUEUE='',
    MINDCARE_AI_MODEL_TARGET='qwen35',
    MINDCARE_CHAT_PROMPT_VERSION='esconv-system-v3',
    MINDCARE_MODEL_VERSION='Qwen/Qwen3.5-9B@c20223623576',
)
class QwenDjangoIntegrationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create(
            email='qwen-test@example.invalid',
            display_name='Qwen Tester',
            role='user',
            status='active',
            timezone='Asia/Ho_Chi_Minh',
        )
        self.session = ChatSession.objects.create(
            user=self.user,
            state_json={'followup_enabled': True, 'pipeline_version': PIPELINE_VERSION},
        )
        self.path = f'/api/v1/me/chat/sessions/{self.session.pk}/messages'
        self.headers = {'HTTP_AUTHORIZATION': f'Bearer {token_for(self.user)}'}
        self.responder = Mock()
        self.patch_responder = override_settings(MINDCARE_CHAT_RESPONDER=self.responder)
        self.patch_responder.enable()
        self.addCleanup(self.patch_responder.disable)

    def post(self, message='Mình hơi lo về kỳ thi sắp tới.', client_id='qwen-turn-1', **extra):
        return self.client.post(
            self.path,
            data=json.dumps({'message': message, 'client_message_id': client_id, **extra}, ensure_ascii=False),
            content_type='application/json',
            **self.headers,
        )

    def test_prompt_v3_sent_and_repaired_json_persists_internal_diagnostics_only(self):
        # Simulate missing closing brace '}' directly from native Qwen generation
        self.responder.return_value = (
            '{"stage":"comforting","strategy":"reflection_of_feelings",'
            '"response":"Mình hiểu kỳ thi sắp tới đang khiến bạn căng thẳng. Mình ở đây lắng nghe bạn nhé."'
        )
        resp = self.post()
        self.assertEqual(resp.status_code, 201)
        sent_payload = self.responder.call_args.args[0]
        self.assertEqual(sent_payload['prompt_version'], PROMPT_VERSION_V3)
        self.assertTrue(sent_payload['messages'][0]['content'].startswith(SYSTEM_PROMPT_V3 + '\n'))

        dto = resp.json()['data']['assistant_message']
        # Public schema remains strictly 3 fields for Frontend compatibility
        self.assertEqual(dto['metadata'], {
            'stage': 'comforting',
            'strategy': 'reflection_of_feelings',
            'status': 'ok',
        })

        stored = ChatMessage.objects.get(pk=dto['id'])
        self.assertFalse(stored.metadata['raw_json_valid'])
        self.assertTrue(stored.metadata['repair_applied'])
        self.assertEqual(stored.metadata['repair_type'], 'missing_closing_brace')
        self.assertTrue(stored.metadata['repaired_json_valid'])
        self.assertTrue(stored.metadata['contract_valid'])
        self.assertEqual(stored.metadata['model_version'], 'Qwen/Qwen3.5-9B@c20223623576')
        self.assertEqual(stored.metadata['prompt_version'], 'esconv-system-v3')
        self.assertIsNotNone(stored.metadata['inference_latency_ms'])
        self.assertIn('output_tokens', stored.metadata)
        self.assertIn('stop_reason', stored.metadata)

    def test_repaired_json_never_bypasses_output_guard_or_followup_policy(self):
        # 1. Repaired JSON containing forbidden clinical diagnosis -> blocked by Output Guard
        self.responder.return_value = (
            '{"stage":"comforting","strategy":"information",'
            '"response":"Bạn chắc chắn mắc bệnh trầm cảm nặng."'
        )
        r_guard = self.post(client_id='guard-after-repair')
        self.assertEqual(r_guard.status_code, 201)
        asst_guard = r_guard.json()['data']['assistant_message']
        self.assertEqual(asst_guard['metadata']['status'], 'degraded')
        self.assertEqual(asst_guard['content'], FALLBACK_RESPONSE)
        stored_guard = ChatMessage.objects.get(pk=asst_guard['id'])
        self.assertTrue(stored_guard.metadata['repair_applied'])
        self.assertEqual(stored_guard.metadata['fallback_reason'], 'INVALID_MODEL_OUTPUT')

        # 2. Repaired JSON asking a question when followup_allowed=False -> blocked
        self.responder.return_value = (
            '{"stage":"exploration","strategy":"reflection_of_feelings",'
            '"response":"Mình hiểu bạn mệt. Bạn có muốn kể thêm không?"'
        )
        r_fu = self.post(client_id='followup-after-repair', allow_followup_question=False)
        self.assertEqual(r_fu.status_code, 201)
        asst_fu = r_fu.json()['data']['assistant_message']
        self.assertEqual(asst_fu['metadata']['status'], 'degraded')
        self.assertEqual(asst_fu['content'], FALLBACK_RESPONSE)

    @override_settings(
        MINDCARE_CHAT_RESPONDER='mindcare.integrations.modal_esconv.respond',
        AI_MODEL_URL='https://staging-qwen35.us-east.modal.run',
        MODAL_PROXY_KEY='test-key',
        MODAL_PROXY_SECRET='test-secret',
    )
    def test_modal_diagnostics_header_propagates_tokens_latency_and_stop_reason(self):
        body = json.dumps({
            'stage': 'action',
            'strategy': 'providing_suggestions',
            'response': 'Bạn có thể thử nghỉ giải lao 5 phút sau mỗi 25 phút học nhé.',
        }, ensure_ascii=False).encode('utf-8')
        diag_header = json.dumps({
            'raw_json_valid': False,
            'repair_applied': True,
            'repair_type': 'missing_closing_brace',
            'repaired_json_valid': True,
            'contract_valid': True,
            'model_version': 'Qwen/Qwen3.5-9B@c20223623576',
            'prompt_version': 'esconv-system-v3',
            'inference_latency_ms': 4812.4,
            'output_tokens': 68,
            'stop_reason': 'eos',
        })
        fake_resp = BytesIO(body)
        fake_resp.headers = {DIAGNOSTIC_HEADER: diag_header}
        with patch('mindcare.integrations.modal_esconv.build_opener') as opener:
            opener.return_value.open.return_value = fake_resp
            resp = self.post(client_id='modal-diag-1')
        self.assertEqual(resp.status_code, 201)
        asst_id = resp.json()['data']['assistant_message']['id']
        stored = ChatMessage.objects.get(pk=asst_id)
        self.assertEqual(stored.metadata['output_tokens'], 68)
        self.assertEqual(stored.metadata['stop_reason'], 'eos')
        self.assertEqual(stored.metadata['inference_latency_ms'], 4812.4)
        self.assertTrue(stored.metadata['repair_applied'])
        self.assertEqual(stored.metadata['repair_type'], 'missing_closing_brace')

    @override_settings(
        MINDCARE_AI_MODEL_TARGET='llama',
        MINDCARE_CHAT_PROMPT_VERSION='',
        MINDCARE_MODEL_VERSION='',
    )
    def test_rollback_target_switches_automatically_to_prompt_v2(self):
        self.responder.return_value = {
            'stage': 'comforting',
            'strategy': 'affirmation_and_reassurance',
            'response': 'Bạn đã cố gắng rất nhiều rồi.',
        }
        resp = self.post(client_id='rollback-v2')
        self.assertEqual(resp.status_code, 201)
        sent_payload = self.responder.call_args.args[0]
        self.assertEqual(sent_payload['prompt_version'], PROMPT_VERSION_V2)
        self.assertTrue(sent_payload['messages'][0]['content'].startswith(SYSTEM_PROMPT_V2))
        stored = ChatMessage.objects.get(pk=resp.json()['data']['assistant_message']['id'])
        self.assertEqual(stored.metadata['prompt_version'], PROMPT_VERSION_V2)
        self.assertEqual(stored.metadata['model_version'], 'meta-llama/Llama-3.1-8B-Instruct+esconv_sra')

    @override_settings(SAFETY_ENGINE_ENABLED=False)
    def test_timeout_and_safety_override_preserve_guarantees_without_real_alerts(self):
        # Timeout -> safe fallback, zero retries
        self.responder.side_effect = TimeoutError('modal deadline exceeded')
        r_to = self.post(client_id='timeout-1')
        self.assertEqual(r_to.status_code, 201)
        self.assertEqual(r_to.json()['data']['assistant_message']['content'], FALLBACK_RESPONSE)
        self.responder.assert_called_once()
        stored_to = ChatMessage.objects.get(pk=r_to.json()['data']['assistant_message']['id'])
        self.assertEqual(stored_to.metadata['fallback_reason'], 'MODEL_TIMEOUT')
        self.assertFalse(stored_to.metadata['contract_valid'])

        # Safety override -> skips AI responder, creates pending_review alert, zero external deliveries
        self.responder.reset_mock()
        r_safe = self.post(message='Mình muốn tự tử ngay lúc này.', client_id='safety-1')
        self.assertEqual(r_safe.status_code, 201)
        self.responder.assert_not_called()
        self.assertEqual(r_safe.json()['data']['assistant_message']['content'], SAFETY_RESPONSE)
        self.assertEqual(r_safe.json()['data']['assistant_message']['metadata']['status'], 'safety_override')
        self.assertEqual(SafetyAlert.objects.filter(user=self.user, status='pending_review').count(), 1)
        self.assertEqual(AlertDelivery.objects.count(), 0)
