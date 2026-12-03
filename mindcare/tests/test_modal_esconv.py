import json
from io import BytesIO, StringIO
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from django.test import SimpleTestCase, override_settings
from django.core.management import call_command, CommandError

from mindcare.chat_contract import InvalidChatOutput, PROMPT_VERSION, format_messages
from mindcare.integrations.esconv import ProviderUnavailable
from mindcare.integrations.modal_esconv import NoRedirect, respond


@override_settings(AI_MODEL_URL='https://test-modal.us-east.modal.run',
                   MODAL_PROXY_KEY='test-key', MODAL_PROXY_SECRET='test-secret',
                   MINDCARE_ESCONV_TIMEOUT_SECONDS=300, MINDCARE_CHAT_MAX_OUTPUT_CHARS=4000)
class ModalTransportTests(SimpleTestCase):
    def setUp(self):
        self.payload = {'messages': format_messages('Xin chào', True), 'prompt_version': PROMPT_VERSION}
        self.reply = {'stage': 'comforting', 'strategy': 'reflection_of_feelings',
                      'response': 'Mình hiểu bạn đang mệt.'}
        self.patcher = patch('mindcare.integrations.modal_esconv.build_opener')
        self.opened = self.patcher.start().return_value.open
        self.addCleanup(self.patcher.stop)

    def test_single_post_with_direct_json_and_proxy_headers(self):
        self.opened.return_value = BytesIO(json.dumps(self.reply).encode())
        self.assertEqual(respond(self.payload), self.reply)
        self.opened.assert_called_once()
        request = self.opened.call_args.args[0]
        self.assertEqual(request.full_url, 'https://test-modal.us-east.modal.run')
        self.assertEqual(request.method, 'POST')
        self.assertEqual(json.loads(request.data), self.payload)
        self.assertEqual(request.get_header('Modal-key'), 'test-key')
        self.assertEqual(request.get_header('Modal-secret'), 'test-secret')
        self.assertIsNone(request.get_header('Authorization'))
        self.assertGreater(self.opened.call_args.kwargs['timeout'], 299)
        self.assertLessEqual(self.opened.call_args.kwargs['timeout'], 300)

    def test_missing_credentials_fail_before_network(self):
        for fields in ({'MODAL_PROXY_KEY': ''}, {'MODAL_PROXY_SECRET': ''}):
            with self.subTest(fields=fields), override_settings(**fields):
                with self.assertRaises(ProviderUnavailable):
                    respond(self.payload)
        self.opened.assert_not_called()

    def test_invalid_endpoint_fails_before_network(self):
        for url in ('http://example.com', 'https://user:pass@example.com', 'https://example.com?q=1', ''):
            with self.subTest(url=url), override_settings(AI_MODEL_URL=url):
                with self.assertRaises(ProviderUnavailable):
                    respond(self.payload)
        self.opened.assert_not_called()

    def test_http_errors_are_allowlisted_and_never_retried(self):
        for status, body, expected in (
            (503, b'{"error":"ESCONV_GPU_MEMORY_EXHAUSTED"}', 'GPU_MEMORY_EXHAUSTED'),
            (400, b'{"error":"ESCONV_CONTEXT_TOO_LONG"}', 'CONTEXT_TOO_LONG'),
            (401, b'private credentials diagnostic', 'MODEL_UNAVAILABLE'),
            (502, b'{"error":"ESCONV_MODEL_OUTPUT_TRUNCATED"}', 'MODEL_OUTPUT_TRUNCATED'),
        ):
            with self.subTest(status=status):
                self.opened.reset_mock()
                self.opened.side_effect = HTTPError('https://test-modal.us-east.modal.run', status, 'Error', {}, BytesIO(body))
                with self.assertRaises(ProviderUnavailable) as caught:
                    respond(self.payload)
                self.assertEqual(caught.exception.code, expected)
                self.assertNotIn('private', str(caught.exception))
                self.opened.assert_called_once()

    def test_timeouts_never_retry(self):
        for error in (TimeoutError(), URLError(TimeoutError())):
            with self.subTest(error=type(error).__name__):
                self.opened.reset_mock()
                self.opened.side_effect = error
                with self.assertRaises(TimeoutError):
                    respond(self.payload)
                self.opened.assert_called_once()

    def test_connection_failure_is_sanitized(self):
        self.opened.side_effect = URLError('private transport detail')
        with self.assertRaises(ProviderUnavailable) as caught:
            respond(self.payload)
        self.assertNotIn('private', str(caught.exception))
        self.opened.assert_called_once()

    def test_invalid_and_oversized_response_rejected(self):
        for raw in (b'not json', b'\xff', b'x' * 65537):
            with self.subTest(size=len(raw)):
                self.opened.return_value = BytesIO(raw)
                with self.assertRaises(ProviderUnavailable) as caught:
                    respond(self.payload)
                self.assertEqual(caught.exception.code, 'INVALID_MODEL_OUTPUT')
        self.opened.return_value = BytesIO(b'{"response":"missing labels"}')
        with self.assertRaises(InvalidChatOutput):
            respond(self.payload)

    def test_redirect_handler_refuses_credential_forwarding(self):
        self.assertIsNone(NoRedirect().redirect_request(None, None, 307, '', {}, 'https://elsewhere.example'))

    def test_modal_result_redirect_only_gets_same_invocation(self):
        self.opened.side_effect = [
            HTTPError('https://test-modal.us-east.modal.run', 303, '',
                      {'Location': 'https://test-modal.us-east.modal.run/?result_id=123'}, BytesIO()),
            BytesIO(json.dumps(self.reply).encode()),
        ]
        self.assertEqual(respond(self.payload), self.reply)
        post, get = [call.args[0] for call in self.opened.call_args_list]
        self.assertEqual(post.method, 'POST')
        self.assertEqual(get.method, 'GET')
        self.assertIsNone(get.data)
        self.assertEqual(get.full_url, 'https://test-modal.us-east.modal.run/?result_id=123')
        self.assertLessEqual(self.opened.call_args_list[1].kwargs['timeout'],
                             self.opened.call_args_list[0].kwargs['timeout'])

    def test_unsafe_redirects_never_receive_credentials_or_replay_post(self):
        for target in ('https://other.example?result_id=123', '/another?result_id=123',
                       'http://test-modal.us-east.modal.run?result_id=123',
                       'https://test-modal.us-east.modal.run'):
            with self.subTest(target=target):
                self.opened.reset_mock()
                self.opened.side_effect = HTTPError('https://test-modal.us-east.modal.run', 303, '',
                                                   {'Location': target}, BytesIO())
                with self.assertRaises(ProviderUnavailable):
                    respond(self.payload)
                self.opened.assert_called_once()

    def test_deadline_includes_result_redirect_wait(self):
        self.opened.side_effect = HTTPError('https://test-modal.us-east.modal.run', 303, '',
                                           {'Location': '?result_id=123'}, BytesIO())
        with patch('mindcare.integrations.modal_esconv.time.monotonic', side_effect=[0, 1, 301]):
            with self.assertRaises(TimeoutError):
                respond(self.payload)
        self.opened.assert_called_once()

    @override_settings(MINDCARE_CHAT_RESPONDER='mindcare.integrations.modal_esconv.respond')
    def test_smoke_command_checks_real_adapter_without_printing_content(self):
        self.opened.return_value = BytesIO(json.dumps(self.reply).encode())
        output = StringIO()
        call_command('check_esconv', stdout=output)
        self.assertIn('ESConv OK: stage=comforting', output.getvalue())
        self.assertNotIn(self.reply['response'], output.getvalue())
        self.assertNotIn('test-secret', output.getvalue())
        self.opened.assert_called_once()

    @override_settings(MINDCARE_CHAT_RESPONDER='mindcare.integrations.modal_esconv.respond')
    def test_smoke_command_reports_failure_instead_of_fallback_success(self):
        self.opened.side_effect = HTTPError('https://test-modal.us-east.modal.run', 401, '', {},
                                           BytesIO(b'private provider message'))
        with self.assertRaises(CommandError) as caught:
            call_command('check_esconv', stdout=StringIO())
        self.assertIn('MODEL_UNAVAILABLE', str(caught.exception))
        self.assertNotIn('private', str(caught.exception))
