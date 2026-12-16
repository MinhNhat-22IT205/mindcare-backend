import base64
import json
import os
from io import BytesIO
from datetime import datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from PIL import Image
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from mindcare.api.common import decrypt, encrypt, token_for
from mindcare.models import (CheckIn, JournalEntry, User, UserConsent, CommunityPost,
                             CommunityReply, CommunityReport, CommunityPreferences,
                             AnalysisRun, AnalysisSource)
from mindcare.services.chat import context_entries, sources_valid
from mindcare.services.light_analysis import LightAnalysisService
from mindcare.api.insights import report_consent_valid


@override_settings(MINDCARE_DATA_ENCRYPTION_KEY='MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=')
class MetadataCommunityTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create(email='private@example.test', display_name='Private Name', role='user', status='active', timezone='UTC')
        self.other = User.objects.create(email='other@example.test', display_name='Other Name', role='user', status='active', timezone='UTC')
        self.staff = User.objects.create(email='staff@example.test', role='support', status='active', timezone='UTC')

    def call(self, method, path, payload=None, user=None):
        return self.client.generic(method.upper(), '/api/v1' + path, data=json.dumps(payload or {}),
                                   content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token_for(user or self.user)}')

    def post(self, user=None, **fields):
        response = self.call('post', '/community/posts', {'content': 'Một ngày đáng nhớ', 'topic': 'Cảm xúc', **fields}, user)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def journal(self, **fields):
        CheckIn.objects.get_or_create(user=self.user, checkin_date=timezone.localdate(), defaults={
            'recorded_at': timezone.now(), 'mood_level': 0, 'stress_level': 3,
            'mood_label': 'Khó chịu', 'emotions': ['Khó chịu', 'Căng thẳng']})
        response = self.call('post', '/me/journals', {'content': 'Nội dung riêng tư', **fields})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def image(self):
        output = BytesIO()
        Image.new('RGB', (12, 8), 'green').save(output, 'PNG')
        return 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()

    def test_journal_metadata_roundtrip_and_partial_update(self):
        row = self.journal(title='Tiêu đề', allow_ai_ref=False)
        self.assertEqual(row['title'], 'Tiêu đề')
        self.assertEqual(row['mood_score'], 0)
        self.assertFalse(row['allow_ai_ref'])
        self.assertEqual(row['analysis_status'], 'not_analyzed')
        self.assertIsNone(row['ai_estimate_score'])
        response = self.call('patch', f"/me/journals/{row['id']}", {'title': 'Sửa tiêu đề'})
        data = response.json()['data']
        self.assertEqual(data['emotions'], ['Khó chịu', 'Căng thẳng'])
        self.assertEqual(data['content'], 'Nội dung riêng tư')
        self.assertEqual(data['title'], 'Sửa tiêu đề')
        self.assertNotIn('Nội dung riêng tư', JournalEntry.objects.get(id=row['id']).content)

    def test_image_is_decoded_normalized_encrypted_and_explicitly_removable(self):
        row = self.journal(image_data=self.image())
        item = JournalEntry.objects.get(id=row['id'])
        self.assertTrue(row['image_data'].startswith('data:image/jpeg;base64,'))
        self.assertNotIn('data:image', item.image_data)
        self.assertEqual(decrypt(item.image_data), row['image_data'])
        preview = self.call('get', '/me/journals').json()['data']['items'][0]
        self.assertTrue(preview['has_image'])
        self.assertNotIn('image_data', preview)
        self.call('patch', f'/me/journals/{item.id}', {'title': 'Giữ ảnh'})
        item.refresh_from_db()
        self.assertTrue(item.image_data)
        response = self.call('patch', f'/me/journals/{item.id}', {'image_data': None})
        self.assertIsNone(response.json()['data']['image_data'])
        self.assertFalse(response.json()['data']['has_image'])

    def test_journal_list_can_include_full_text_without_loading_image_blobs(self):
        content = ('Nội dung dài có thể tìm kiếm. ' * 20).strip()
        row = self.journal(content=content, image_data=self.image())
        JournalEntry.objects.create(user=self.other, content=encrypt('private other user'), experienced_at=timezone.now())
        with CaptureQueriesContext(connection) as queries:
            response = self.call('get', '/me/journals?include_content=true&limit=100')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(queries), 4)
        items = response.json()['data']['items']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['id'], row['id'])
        self.assertEqual(items[0]['content'], content)
        self.assertEqual(items[0]['preview'], content[:120])
        self.assertTrue(items[0]['has_image'])
        self.assertNotIn('image_data', items[0])
        select = next(query['sql'] for query in queries if 'FROM "journal_entries"' in query['sql'] and 'COUNT(' not in query['sql'])
        self.assertNotIn('"journal_entries"."image_data",', select)
        default = self.call('get', '/me/journals').json()['data']['items'][0]
        self.assertNotIn('content', default)
        self.assertNotIn('image_data', default)
        self.assertEqual(self.call('get', '/me/journals?include_content=invalid').status_code, 422)

    def test_image_rejects_external_svg_mime_spoof_and_broken_data(self):
        for value in ['https://example.com/photo.jpg', 'data:image/svg+xml;base64,PHN2Zy8+', 'data:image/png;base64,AAAA', self.image().replace('image/png', 'image/jpeg')]:
            with self.subTest(value=value[:40]):
                response = self.call('post', '/me/journals', {'content': 'Ảnh', 'image_data': value})
                self.assertEqual(response.status_code, 422)
        self.assertFalse(JournalEntry.objects.exists())

    def test_record_validation_and_server_owned_ai_results(self):
        for fields in [{'ai_estimate_score': 8}, {'mood_score': True}, {'mood_score': 11}, {'emotions': 'vui'}, {'emotions': [None]}, {'allow_ai_ref': 1}, {'title': 'x' * 256}]:
            self.assertEqual(self.call('post', '/me/journals', {'content': 'X', **fields}).status_code, 422)
        for fields in [{'sleep_quality': []}, {'allow_ai_personalize': 'true'}, {'emotions': [1]}, {'mood_label': 'x' * 65}]:
            self.assertEqual(self.call('post', '/me/checkins', {'mood_level': 6, **fields}).status_code, 422)

    def test_checkin_metadata_roundtrip(self):
        fields = {'mood_level': 7, 'stress_level': 3, 'sleep_hours': 7.5, 'mood_label': 'Vui vẻ', 'stress_label': 'Nhẹ', 'sleep_quality': 'refreshed', 'emotions': ['Vui', 'Biết ơn'], 'allow_ai_personalize': False}
        response = self.call('post', '/me/checkins', fields)
        self.assertEqual(response.status_code, 201)
        row = response.json()['data']
        for key, value in fields.items():
            self.assertEqual(row[key], value)
        updated = self.call('patch', f"/me/checkins/{row['id']}", {'note': 'Ghi chú'}).json()['data']
        self.assertEqual(updated['emotions'], fields['emotions'])
        self.assertEqual(self.call('get', f"/me/checkins/{row['id']}", user=self.other).status_code, 404)

    def test_legacy_records_receive_compatible_metadata_defaults(self):
        journal = JournalEntry.objects.create(user=self.user, content=encrypt('Cũ'), experienced_at=timezone.now())
        checkin = CheckIn.objects.create(user=self.user, checkin_date=timezone.localdate(), recorded_at=timezone.now(), mood_level=6)
        self.assertTrue(journal.allow_ai_ref)
        self.assertTrue(checkin.allow_ai_personalize)
        self.assertEqual(self.call('get', f'/me/journals/{journal.id}').json()['data']['emotions'], [])

    def test_record_opt_out_excludes_ai_sources_even_with_global_grants(self):
        for scope in ['ai_checkin', 'ai_journal', 'chat_context']:
            UserConsent.objects.create(user=self.user, scope=scope, action='grant', policy_version='v1')
        journal = JournalEntry.objects.create(user=self.user, content=encrypt('Không cho AI dùng'), experienced_at=timezone.now(), allow_ai_ref=False)
        checkin = CheckIn.objects.create(user=self.user, checkin_date=timezone.localdate(), recorded_at=timezone.now(), mood_level=6, allow_ai_personalize=False)
        entries = context_entries(self.user)
        self.assertFalse(any(data['kind'] == 'journal' for data, refs in entries))
        self.assertFalse(any(refs for data, refs in entries))
        result = LightAnalysisService.analyze(self.user)
        self.assertFalse(result['analysis_run'].sources.exists())
        for kind, item in [('journal', journal), ('check_in', checkin)]:
            self.assertFalse(sources_valid(self.user, [{'kind': kind, 'id': str(item.id), 'version': item.updated_at.isoformat(), 'scopes': []}]))
        AnalysisSource.objects.create(analysis_run=result['analysis_run'], journal=journal)
        self.assertFalse(report_consent_valid(result['analysis_run']))

    def test_journal_opt_out_marks_old_report_outdated(self):
        row = self.journal()
        run = AnalysisRun.objects.create(user=self.user, analysis_type='light', status='completed', period_start=timezone.now(), period_end=timezone.now())
        AnalysisSource.objects.create(analysis_run=run, journal_id=row['id'])
        response = self.call('patch', f"/me/journals/{row['id']}", {'allow_ai_ref': False})
        self.assertEqual(response.json()['data']['affected_reports_marked_outdated'], 1)
        run.refresh_from_db()
        self.assertEqual(run.status, 'outdated')

    def test_metadata_export_and_owner_isolation(self):
        row = self.journal(title='Xuất', image_data=self.image(), allow_ai_ref=False)
        self.assertEqual(self.call('get', f"/me/journals/{row['id']}", user=self.other).status_code, 404)
        self.assertEqual(self.call('patch', f"/me/journals/{row['id']}", {'title': 'X'}, self.other).status_code, 404)
        self.post(title='Công khai')
        export = self.call('get', '/me/data-export').json()
        self.assertEqual(export['journals'][0]['title'], 'Xuất')
        self.assertTrue(export['journals'][0]['image_data'].startswith('data:image/jpeg;base64,'))
        self.assertEqual(export['community_posts'][0]['title'], 'Công khai')

    def test_community_requires_auth_and_does_not_expose_identity(self):
        self.assertEqual(self.client.get('/api/v1/community/posts').status_code, 401)
        row = self.post()
        feed = self.call('get', '/community/posts', user=self.other).json()['data']
        self.assertEqual(feed['total'], 1)
        text = json.dumps(feed)
        self.assertNotIn(self.user.email, text)
        self.assertNotIn(self.user.display_name, text)
        self.assertNotIn(str(self.user.id), text)
        self.assertFalse(feed['items'][0]['is_own'])
        self.assertEqual(row['moderation'], 'not_automatically_assessed')

    def test_post_crud_mine_filter_and_cross_user_permissions(self):
        row = self.post(title='Tiêu đề')
        self.post(self.other)
        self.assertEqual(self.call('get', '/community/posts?mine=true').json()['data']['total'], 1)
        path = f"/community/posts/{row['id']}"
        self.assertEqual(self.call('patch', path, {'title': 'Lén sửa'}, self.other).status_code, 404)
        self.assertEqual(self.call('delete', path, user=self.other).status_code, 404)
        self.assertEqual(self.call('patch', path, {'title': 'Đã sửa'}).json()['data']['title'], 'Đã sửa')
        self.assertEqual(self.call('delete', path).status_code, 204)
        self.assertEqual(self.call('get', path).status_code, 404)

    def test_reply_crud_counts_and_post_reply_permission(self):
        row = self.post()
        path = f"/community/posts/{row['id']}/replies"
        response = self.call('post', path, {'content': 'Mình hiểu'}, self.other)
        self.assertEqual(response.status_code, 201)
        reply = response.json()['data']
        self.assertEqual(self.call('get', f"/community/posts/{row['id']}").json()['data']['reply_count'], 1)
        reply_path = f"/community/replies/{reply['id']}"
        self.assertEqual(self.call('patch', reply_path, {'content': 'Lén sửa'}).status_code, 404)
        self.assertEqual(self.call('patch', reply_path, {'content': 'Đã sửa'}, self.other).json()['data']['content'], 'Đã sửa')
        self.call('patch', f"/community/posts/{row['id']}", {'replies_allowed': False})
        self.assertEqual(self.call('post', path, {'content': 'Khóa'}, self.other).status_code, 409)
        self.assertEqual(self.call('delete', reply_path, user=self.other).status_code, 204)
        self.assertEqual(self.call('get', path).json()['data']['total'], 0)

    def test_inbox_requires_auth_and_only_returns_received_published_replies(self):
        self.assertEqual(self.client.get('/api/v1/community/inbox').status_code, 401)
        self.assertEqual(self.call('get', '/community/inbox', user=self.staff).status_code, 403)
        mine = self.post()
        theirs = self.post(self.other)
        received = CommunityReply.objects.create(
            post_id=mine['id'], user=self.other, alias='Other alias', content='Received reply')
        CommunityReply.objects.create(
            post_id=mine['id'], user=self.user, alias='My alias', content='Self reply')
        CommunityReply.objects.create(
            post_id=mine['id'], user=self.other, alias='Other alias', content='Hidden reply', status='hidden')
        sent = CommunityReply.objects.create(
            post_id=theirs['id'], user=self.user, alias='My alias', content='Sent reply')
        response = self.call('get', '/community/inbox')
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['items'][0]['id'], str(received.id))
        self.assertEqual(data['items'][0]['post_id'], mine['id'])
        self.assertFalse(data['items'][0]['is_own'])
        self.assertEqual(data['items'][0]['post']['reply_count'], 2)
        self.assertTrue(data['items'][0]['post']['is_own'])
        other_inbox = self.call('get', '/community/inbox', user=self.other).json()['data']
        self.assertEqual([item['id'] for item in other_inbox['items']], [str(sent.id)])
        serialized = json.dumps(data)
        for private_value in (self.user.email, self.other.email, self.user.display_name,
                              self.other.display_name, str(self.user.id), str(self.other.id)):
            self.assertNotIn(private_value, serialized)

    def test_inbox_preserves_author_visibility_of_hidden_parent_and_full_post_data(self):
        post = self.post(title='Original title', replies_allowed=False, content_warning='Read gently')
        CommunityPost.objects.filter(pk=post['id']).update(status='hidden')
        reply = CommunityReply.objects.create(
            post_id=post['id'], user=self.other, alias='Other alias', content='Earlier reply')
        inbox = self.call('get', '/community/inbox').json()['data']
        self.assertEqual(inbox['total'], 1)
        self.assertEqual(inbox['items'][0]['id'], str(reply.id))
        expected_post = self.call('get', f"/community/posts/{post['id']}").json()['data']
        self.assertEqual(inbox['items'][0]['post'], expected_post)
        self.assertEqual(inbox['items'][0]['post']['status'], 'hidden')
        self.assertEqual(self.call('get', '/community/inbox', user=self.other).json()['data']['total'], 0)

    def test_inbox_paginates_newest_first_and_validates_pagination(self):
        post = self.post()
        replies = [CommunityReply.objects.create(
            post_id=post['id'], user=self.other, alias='Other alias', content=f'Reply {index}')
            for index in range(5)]
        now = timezone.now()
        for index, reply in enumerate(replies):
            CommunityReply.objects.filter(pk=reply.pk).update(created_at=now + timedelta(seconds=index))
        first = self.call('get', '/community/inbox?limit=2').json()['data']
        second = self.call('get', '/community/inbox?page=2&limit=2').json()['data']
        third = self.call('get', '/community/inbox?page=3&limit=2').json()['data']
        self.assertEqual((first['page'], first['limit'], first['total']), (1, 2, 5))
        self.assertEqual([item['id'] for item in first['items'] + second['items'] + third['items']],
                         [str(reply.id) for reply in reversed(replies)])
        self.assertEqual(self.call('get', '/community/inbox?page=4&limit=2').json()['data']['items'], [])
        for query in ('page=0', 'page=bad', 'limit=0', 'limit=101'):
            self.assertEqual(self.call('get', '/community/inbox?' + query).status_code, 422)

    def test_inbox_query_count_does_not_grow_with_page_size_or_parent_count(self):
        posts = CommunityPost.objects.bulk_create([
            CommunityPost(user=self.user, alias='My alias', content=f'Post {index}', topic='Cuộc sống')
            for index in range(25)])
        CommunityReply.objects.bulk_create([
            CommunityReply(post=post, user=self.other, alias='Other alias', content='Received reply')
            for post in posts])
        for limit in (1, 20):
            with self.assertNumQueries(3):
                response = self.call('get', f'/community/inbox?limit={limit}')
            self.assertEqual(response.status_code, 200)
            data = response.json()['data']
            self.assertEqual((len(data['items']), data['total']), (limit, 25))
            self.assertTrue(all(item['post']['reply_count'] == 1 for item in data['items']))

    def test_reading_community_preferences_returns_defaults_without_creating_row(self):
        with self.assertNumQueries(2):
            response = self.call('get', '/community/preferences')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['blocked_topics'], [])
        self.assertIn('Cuộc sống', response.json()['data']['available_topics'])
        self.assertFalse(CommunityPreferences.objects.filter(user=self.user).exists())

    def test_preferences_and_personal_hide_persist_without_hiding_for_other_users(self):
        row = self.post()
        path = f"/community/posts/{row['id']}/hide"
        self.assertEqual(self.call('post', path, user=self.other).status_code, 204)
        self.assertEqual(self.call('get', '/community/posts', user=self.other).json()['data']['total'], 0)
        self.assertEqual(self.call('get', '/community/posts').json()['data']['total'], 1)
        self.assertEqual(self.call('delete', path, user=self.other).status_code, 204)
        self.call('put', '/community/preferences', {'blocked_topics': ['Cảm xúc']}, self.other)
        self.assertEqual(self.call('get', '/community/posts', user=self.other).json()['data']['total'], 0)
        self.assertEqual(self.call('get', '/community/preferences', user=self.other).json()['data']['blocked_topics'], ['Cảm xúc'])
        self.assertEqual(self.call('put', '/community/preferences', {'blocked_topics': [{}]}).status_code, 422)

    def test_report_deduplication_staff_review_and_manual_hide(self):
        row = self.post()
        report_path = f"/community/posts/{row['id']}/report"
        response = self.call('post', report_path, {'reason': 'Cần xem xét'}, self.other)
        self.assertEqual(response.status_code, 201)
        report_id = response.json()['data']['id']
        self.assertEqual(self.call('post', report_path, {'reason': 'Lần hai'}, self.other).status_code, 200)
        self.assertEqual(CommunityReport.objects.count(), 1)
        self.assertEqual(self.call('get', '/admin/community/reports').status_code, 403)
        self.assertEqual(self.call('patch', f"/admin/community/posts/{row['id']}", {'status': 'hidden', 'reason': 'Quản lý ẩn'}).status_code, 403)
        self.assertEqual(self.call('patch', f"/admin/community/posts/{row['id']}", {'status': 'hidden', 'reason': 'Quản lý ẩn'}, self.staff).status_code, 200)
        self.assertEqual(self.call('get', f"/community/posts/{row['id']}", user=self.other).status_code, 404)
        self.assertEqual(self.call('patch', f"/community/posts/{row['id']}", {'content': 'Sửa'}).json()['data']['status'], 'hidden')
        self.assertEqual(self.call('get', '/community/posts?mine=true').json()['data']['total'], 1)
        reviewed = self.call('patch', f'/admin/community/reports/{report_id}', {'status': 'resolved'}, self.staff)
        self.assertEqual(reviewed.status_code, 200)
        self.assertIsNotNone(reviewed.json()['data']['resolved_at'])
        self.assertEqual(self.call('get', '/admin/community/reports?status=resolved', user=self.staff).json()['data']['total'], 1)

    def test_report_and_moderate_reply_hidden_content_stays_private(self):
        row = self.post()
        reply = self.call('post', f"/community/posts/{row['id']}/replies", {'content': 'Phản hồi'}, self.other).json()['data']
        self.assertEqual(self.call('post', f"/community/replies/{reply['id']}/report", {'reason': 'Xem xét'}).status_code, 201)
        self.call('patch', f"/admin/community/replies/{reply['id']}", {'status': 'hidden', 'reason': 'Ẩn'}, self.staff)
        self.assertEqual(self.call('get', f"/community/posts/{row['id']}/replies").json()['data']['total'], 0)
        self.assertEqual(self.call('get', f"/community/posts/{row['id']}/replies", user=self.other).json()['data']['total'], 1)
        self.assertEqual(self.call('patch', f"/community/replies/{reply['id']}", {'content': 'Sửa'}, self.other).json()['data']['status'], 'hidden')

    def test_community_payload_validation_and_rate_limit(self):
        for fields in [{'topic': []}, {'content': ''}, {'content': 'x' * 5001}, {'replies_allowed': 'false'}, {'status': 'published'}, {'user': str(self.other.id)}]:
            self.assertEqual(self.call('post', '/community/posts', {'content': 'X', 'topic': 'Cảm xúc', **fields}).status_code, 422)
        cache.clear()
        for index in range(10):
            self.post()
        self.assertEqual(self.call('post', '/community/posts', {'content': 'X', 'topic': 'Cảm xúc'}).status_code, 429)

    def test_deleting_account_removes_community_records(self):
        row = self.post()
        self.call('post', f"/community/posts/{row['id']}/replies", {'content': 'Trả lời'}, self.other)
        self.call('post', f"/community/posts/{row['id']}/report", {'reason': 'Xem xét'}, self.other)
        self.user.delete()
        self.assertFalse(CommunityPost.objects.exists())
        self.assertFalse(CommunityReply.objects.exists())
        self.assertFalse(CommunityReport.objects.exists())

    def test_large_valid_image_uses_journal_body_limit_and_oversized_images_fail(self):
        output = BytesIO()
        Image.frombytes('RGB', (256, 256), os.urandom(256 * 256 * 3)).save(output, 'PNG')
        value = 'data:image/png;base64,' + base64.b64encode(output.getvalue()).decode()
        self.assertGreater(len(value), 65536)
        row = self.journal(image_data=value)
        self.assertTrue(row['has_image'])
        response = self.call('post', '/me/journals', {'content': 'X', 'image_data': 'data:image/png;base64,' + 'A' * (4 * 1024 * 1024 * 4 // 3 + 256)})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.call('post', '/community/posts', {'content': 'x' * 70000, 'topic': 'Cảm xúc'}).status_code, 422)

    def test_deep_analysis_excludes_record_opt_out_and_never_auto_grants_consent(self):
        from mindcare.services.deep_analysis import DeepAnalysisService
        for scope in ['ai_checkin', 'ai_journal']:
            UserConsent.objects.create(user=self.user, scope=scope, action='grant', policy_version='v1')
        journal = JournalEntry.objects.create(user=self.user, content=encrypt('Không dùng'), experienced_at=timezone.now(), allow_ai_ref=False)
        CheckIn.objects.create(user=self.user, checkin_date=timezone.localdate(), recorded_at=timezone.now(), mood_level=6, allow_ai_personalize=False)
        seen = []
        def analyzer(context):
            seen.append(context)
            return {'emotion_summary': {}, 'concern_level': 'low', 'summary': 'Thiếu dữ liệu', 'recommendations': []}
        run = DeepAnalysisService.run(self.user, 'manual', analyzer=analyzer)['analysis_run']
        self.assertFalse(run.sources.exists())
        self.assertNotIn('Không dùng', json.dumps(seen, ensure_ascii=False))
        self.assertEqual(UserConsent.objects.filter(user=self.user).count(), 2)

    def test_updating_journal_text_clears_stale_ai_estimate(self):
        row = self.journal()
        JournalEntry.objects.filter(id=row['id']).update(ai_estimate_label='Cũ', ai_estimate_score=7, ai_estimate_model='old-model')
        response = self.call('patch', f"/me/journals/{row['id']}", {'content': 'Nội dung mới'})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['data']['ai_estimate_score'])
        self.assertEqual(response.json()['data']['analysis_status'], 'not_analyzed')

    def test_deep_analysis_discards_result_when_record_permission_changes_during_inference(self):
        from mindcare.services.deep_analysis import DeepAnalysisService
        UserConsent.objects.create(user=self.user, scope='ai_journal', action='grant', policy_version='v1')
        journal = JournalEntry.objects.create(user=self.user, content=encrypt('Ban đầu cho phép'), experienced_at=timezone.now() - timedelta(seconds=1), allow_ai_ref=True)
        def analyzer(context):
            JournalEntry.objects.filter(id=journal.id).update(allow_ai_ref=False)
            return {'emotion_summary': {}, 'concern_level': 'low', 'summary': 'Bỏ kết quả', 'recommendations': []}
        with self.assertRaises(PermissionError):
            DeepAnalysisService.run(self.user, 'manual', analyzer=analyzer)
        self.assertFalse(AnalysisRun.objects.exists())

    def test_journal_requires_same_user_and_same_day_completed_checkin(self):
        response = self.call('post', '/me/journals', {'content': 'Chưa check-in'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error']['code'], 'CHECKIN_REQUIRED')
        CheckIn.objects.create(user=self.other, checkin_date=timezone.localdate(), recorded_at=timezone.now(), mood_level=6, stress_level=4)
        CheckIn.objects.create(user=self.user, checkin_date=timezone.localdate() - timedelta(days=1), recorded_at=timezone.now(), mood_level=6, stress_level=4)
        self.assertEqual(self.call('post', '/me/journals', {'content': 'Không dùng check-in người khác hoặc hôm qua'}).status_code, 409)
        self.assertFalse(JournalEntry.objects.exists())

    def test_daily_gate_handles_partial_checkin_zero_scores_and_no_diary(self):
        day = self.call('get', '/me/checkins?today=true').json()['data']
        self.assertEqual(day['current_date'], timezone.localdate().isoformat())
        self.assertFalse(day['journal_ready'])
        response = self.call('post', '/me/checkins', {'mood_level': 0})
        item_id = response.json()['data']['id']
        self.assertEqual(self.call('post', '/me/journals', {'content': 'Thiếu stress'}).json()['error']['code'], 'CHECKIN_INCOMPLETE')
        self.assertFalse(self.call('get', '/me/checkins?today=true').json()['data']['journal_ready'])
        self.call('patch', f'/me/checkins/{item_id}', {'stress_level': 0})
        self.assertTrue(self.call('get', '/me/checkins?today=true').json()['data']['journal_ready'])
        self.assertFalse(JournalEntry.objects.exists())
        self.assertEqual(self.call('post', '/me/journals', {'content': 'Sau check-in'}).status_code, 201)
        self.assertEqual(self.call('get', '/me/checkins?today=invalid').status_code, 422)
        self.assertEqual(self.call('get', '/me/checkins?today=true&from=2026-01-01').status_code, 422)

    def test_journal_mood_is_read_only_and_follows_checkin_without_duplicate_storage(self):
        row = self.journal(title='Chỉ viết một lần')
        stored = JournalEntry.objects.get(id=row['id'])
        self.assertIsNone(stored.mood_score)
        self.assertEqual(stored.emotions, [])
        self.assertEqual(stored.tag, '')
        self.assertEqual(row['mood_source'], 'check_in')
        self.assertEqual(row['mood_score'], 0)
        for fields in [{'mood_score': 9}, {'emotions': ['Vui']}, {'tag': 'Vui'}]:
            self.assertEqual(self.call('patch', f"/me/journals/{row['id']}", fields).status_code, 422)
            self.assertEqual(self.call('post', '/me/journals', {'content': 'X', **fields}).status_code, 422)
        self.call('patch', f"/me/checkins/{row['checkin_id']}", {'mood_level': 8, 'mood_label': 'Khá ổn', 'emotions': ['Khá ổn']})
        updated = self.call('get', f"/me/journals/{row['id']}").json()['data']
        self.assertEqual(updated['mood_score'], 8)
        self.assertEqual(updated['tag'], 'Khá ổn')
        self.assertEqual(updated['emotions'], ['Khá ổn'])

    def test_editing_old_journal_does_not_require_new_daily_checkin(self):
        old = JournalEntry.objects.create(user=self.user, content=encrypt('Bài cũ'), experienced_at=timezone.now() - timedelta(days=2), mood_score=9, tag='Cũ')
        self.assertFalse(CheckIn.objects.filter(user=self.user).exists())
        response = self.call('patch', f'/me/journals/{old.id}', {'title': 'Sửa bài cũ', 'allow_ai_ref': False})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['data']['allow_ai_ref'])
        self.assertIsNone(response.json()['data']['mood_score'])
        self.assertEqual(response.json()['data']['tag'], '')
        old.refresh_from_db()
        self.assertEqual(old.mood_score, 9)  # Keep legacy data, but never treat it as a new mood input.

    def test_daily_gate_uses_account_timezone_at_midnight(self):
        self.user.timezone = 'Asia/Ho_Chi_Minh'
        self.user.save(update_fields=['timezone'])
        instant = datetime(2026, 11, 23, 17, 15, tzinfo=dt_timezone.utc)
        with patch('django.utils.timezone.now', return_value=instant):
            self.assertEqual(self.call('get', '/me/checkins?today=true').json()['data']['current_date'], '2026-11-24')
            self.call('post', '/me/checkins', {'mood_level': 6, 'stress_level': 4})
            row = self.call('post', '/me/journals', {'content': 'Nhật ký sau nửa đêm'}).json()['data']
            self.assertEqual(row['checkin_date'], '2026-11-24')
            self.assertEqual(row['mood_score'], 6)
            with patch('django.utils.timezone.now', return_value=instant + timedelta(days=1)):
                self.assertFalse(self.call('get', '/me/checkins?today=true').json()['data']['journal_ready'])
                self.assertEqual(self.call('post', '/me/journals', {'content': 'Ngày mới chưa check-in'}).status_code, 409)

    def test_journal_ai_flag_can_be_changed_in_both_directions_independently_of_checkin(self):
        row = self.journal(allow_ai_ref=False)
        for enabled in (True, False):
            response = self.call('patch', f"/me/journals/{row['id']}", {'allow_ai_ref': enabled})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['data']['allow_ai_ref'], enabled)
            self.assertEqual(self.call('get', f"/me/journals/{row['id']}").json()['data']['allow_ai_ref'], enabled)
        self.assertFalse(UserConsent.objects.filter(user=self.user).exists())
