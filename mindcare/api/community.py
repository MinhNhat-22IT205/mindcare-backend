"""Authenticated community publishing and human content management; no AI/risk classification."""
import hashlib
import hmac

from django.conf import settings
from django.db import transaction
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from mindcare.api.common import (api, body, boolean, choice, fail, owned, page, parse_uuid,
                                 rate_limit, respond, text_value)
from mindcare.models import (CommunityHiddenPost, CommunityPost, CommunityPreferences,
                             CommunityReply, CommunityReport)

TOPICS = ('Học tập', 'Cảm xúc', 'Gia đình', 'Định hướng', 'Cuộc sống', 'Công việc')
POST_FIELDS = {'title', 'content', 'topic', 'replies_allowed', 'content_warning'}


def alias_for(user):
    digest = hmac.new(settings.SECRET_KEY.encode(), f'community:{user.id}'.encode(), hashlib.sha256).hexdigest()
    return f'Mầm lá {digest[:8]}'


def posts_with_counts():
    return CommunityPost.objects.annotate(reply_count=Count('replies', filter=Q(replies__status='published')))


def visible_post(user, post_id, *, lock=False):
    queryset = CommunityPost.objects if lock else posts_with_counts()
    if lock:
        queryset = queryset.select_for_update()
    post = queryset.filter(Q(status='published') | Q(user=user), id=parse_uuid(post_id)).first()
    if post is None:
        fail(404, 'NOT_FOUND')
    return post


def post_data(post, user):
    return {'id': str(post.id), 'alias': post.alias, 'title': post.title,
            'content': post.content, 'topic': post.topic, 'replies_allowed': post.replies_allowed,
            'reply_count': getattr(post, 'reply_count', None) if hasattr(post, 'reply_count') else
            post.replies.filter(status='published').count(),
            'status': post.status, 'content_warning': post.content_warning or None,
            'is_own': post.user_id == user.id, 'created_at': post.created_at,
            'updated_at': post.updated_at, 'moderation': 'not_automatically_assessed'}


def reply_data(reply, user):
    return {'id': str(reply.id), 'post_id': str(reply.post_id), 'alias': reply.alias,
            'content': reply.content, 'status': reply.status, 'is_own': reply.user_id == user.id,
            'created_at': reply.created_at, 'updated_at': reply.updated_at}


def post_fields(data):
    result = {}
    for field, value in data.items():
        if field == 'replies_allowed':
            result[field] = boolean(value, field)
        elif field == 'topic':
            result[field] = choice(value, set(TOPICS), field)
        else:
            limits = {'content': 5000, 'title': 160, 'content_warning': 240}
            result[field] = text_value(value, field, limits[field], blank=field != 'content')
    return result


@api({'GET', 'POST'}, {'user'})
def posts(request):
    user = request.api_user
    if request.method == 'POST':
        rate_limit(request, 'community-post', 10, 3600, str(user.id))
        data = body(request, POST_FIELDS, {'content', 'topic'})
        post = CommunityPost.objects.create(user=user, alias=alias_for(user), **post_fields(data))
        return respond(request, post_data(post, user), 201)
    mine = request.GET.get('mine', 'false')
    choice(mine, {'true', 'false'}, 'mine')
    queryset = posts_with_counts().order_by('-created_at', '-id')
    if mine == 'true':
        queryset = queryset.filter(user=user)
    else:
        prefs = CommunityPreferences.objects.filter(user=user).first()
        queryset = queryset.filter(status='published').exclude(hidden_by__user=user)
        if prefs:
            queryset = queryset.exclude(topic__in=prefs.blocked_topics)
    if topic := request.GET.get('topic'):
        queryset = queryset.filter(topic=choice(topic, set(TOPICS), 'topic'))
    return respond(request, page(request, queryset, lambda post: post_data(post, user)))


@api({'GET', 'PATCH', 'DELETE'}, {'user'})
def post_detail(request, post_id):
    user = request.api_user
    if request.method == 'GET':
        return respond(request, post_data(visible_post(user, post_id), user))
    post = owned(CommunityPost, user, post_id)
    if request.method == 'DELETE':
        post.delete()
        return respond(request, status=204)
    data = body(request, POST_FIELDS)
    if not data:
        fail(422, 'VALIDATION_ERROR')
    # Hidden content stays hidden after author edits; only staff can republish it.
    fields = post_fields(data)
    for name, value in fields.items():
        setattr(post, name, value)
    post.save(update_fields=[*fields, 'updated_at'])
    return respond(request, post_data(post, user))


@api({'GET', 'POST'}, {'user'})
def replies(request, post_id):
    user = request.api_user
    if request.method == 'GET':
        post = visible_post(user, post_id)
        queryset = post.replies.filter(Q(status='published') | Q(user=user)).order_by('created_at', 'id')
        return respond(request, page(request, queryset, lambda reply: reply_data(reply, user)))
    rate_limit(request, 'community-reply', 30, 3600, str(user.id))
    data = body(request, {'content'}, {'content'})
    content = text_value(data['content'], 'content', 2000)
    with transaction.atomic():
        post = visible_post(user, post_id, lock=True)
        if not post.replies_allowed or post.status != 'published':
            fail(409, 'REPLIES_DISABLED')
        reply = CommunityReply.objects.create(post=post, user=user, alias=alias_for(user), content=content)
    return respond(request, reply_data(reply, user), 201)


@api({'GET'}, {'user'})
def inbox(request):
    user = request.api_user
    published_reply_counts = (CommunityReply.objects
        .filter(post_id=OuterRef('post_id'), status='published')
        .order_by().values('post_id').annotate(total=Count('id')).values('total'))
    queryset = (CommunityReply.objects
        .filter(post__user=user, status='published').exclude(user=user)
        .select_related('post')
        .annotate(post_reply_count=Coalesce(
            Subquery(published_reply_counts, output_field=IntegerField()), 0))
        .order_by('-created_at', '-id'))

    def serialize(reply):
        # The post author can still read their own hidden posts. Only published
        # replies from other users belong in their received-mail inbox.
        reply.post.reply_count = reply.post_reply_count
        return {**reply_data(reply, user), 'post': post_data(reply.post, user)}

    return respond(request, page(request, queryset, serialize))


@api({'PATCH', 'DELETE'}, {'user'})
def reply_detail(request, reply_id):
    reply = owned(CommunityReply, request.api_user, reply_id)
    if request.method == 'DELETE':
        reply.delete()
        return respond(request, status=204)
    data = body(request, {'content'}, {'content'})
    reply.content = text_value(data['content'], 'content', 2000)
    reply.save(update_fields=['content', 'updated_at'])
    return respond(request, reply_data(reply, request.api_user))


@api({'GET', 'PUT'}, {'user'})
def preferences(request):
    if request.method == 'PUT':
        data = body(request, {'blocked_topics'}, {'blocked_topics'})
        topics = data['blocked_topics']
        if not isinstance(topics, list) or len(topics) > len(TOPICS) or any(topic not in TOPICS for topic in topics):
            fail(422, 'INVALID_TOPIC')
        prefs, _ = CommunityPreferences.objects.get_or_create(user=request.api_user)
        prefs.blocked_topics = list(dict.fromkeys(topics))
        prefs.save(update_fields=['blocked_topics'])
    else:
        prefs = CommunityPreferences.objects.filter(user=request.api_user).first()
    return respond(request, {'blocked_topics': prefs.blocked_topics if prefs else [],
                             'available_topics': list(TOPICS)})


@api({'POST', 'DELETE'}, {'user'})
def hide_post(request, post_id):
    post = visible_post(request.api_user, post_id)
    body(request, set())
    if request.method == 'POST':
        CommunityHiddenPost.objects.get_or_create(user=request.api_user, post=post)
    else:
        CommunityHiddenPost.objects.filter(user=request.api_user, post=post).delete()
    return respond(request, status=204)


def create_report(request, *, post=None, reply=None):
    rate_limit(request, 'community-report', 20, 3600, str(request.api_user.id))
    data = body(request, {'reason'}, {'reason'})
    reason = text_value(data['reason'], 'reason', 1000)
    report, created = CommunityReport.objects.get_or_create(
        user=request.api_user, post=post, reply=reply, defaults={'reason': reason})
    return respond(request, {'id': str(report.id), 'status': report.status,
                             'message': 'Báo cáo đã được ghi nhận để người quản lý xem xét.'}, 201 if created else 200)


@api({'POST'}, {'user'})
def report_post(request, post_id):
    return create_report(request, post=visible_post(request.api_user, post_id))


@api({'POST'}, {'user'})
def report_reply(request, reply_id):
    reply = CommunityReply.objects.filter(id=parse_uuid(reply_id)).filter(
        Q(status='published') | Q(user=request.api_user)).first()
    if not reply:
        fail(404, 'NOT_FOUND')
    visible_post(request.api_user, reply.post_id)
    return create_report(request, reply=reply)


def report_data(report):
    target = report.post or report.reply
    return {'id': str(report.id), 'reason': report.reason, 'status': report.status,
            'target_type': 'post' if report.post_id else 'reply', 'target_id': str(target.id),
            'post_id': str(report.post_id or report.reply.post_id),
            'content': target.content, 'target_status': target.status,
            'created_at': report.created_at, 'resolved_at': report.resolved_at}


@api({'GET'}, {'admin', 'support'})
def reports(request):
    status = choice(request.GET.get('status', 'open'), {'open', 'resolved'}, 'status')
    queryset = CommunityReport.objects.filter(status=status).select_related('post', 'reply').order_by('-created_at', '-id')
    return respond(request, page(request, queryset, report_data))


@api({'PATCH'}, {'admin', 'support'})
def report_detail(request, report_id):
    data = body(request, {'status'}, {'status'})
    status = choice(data['status'], {'open', 'resolved'}, 'status')
    report = CommunityReport.objects.filter(id=parse_uuid(report_id)).first()
    if not report:
        fail(404, 'NOT_FOUND')
    report.status = status
    report.resolved_at = timezone.now() if status == 'resolved' else None
    report.save(update_fields=['status', 'resolved_at'])
    return respond(request, report_data(report))


def moderate(request, model, item_id):
    allowed = {'status', 'reason'} | ({'content_warning'} if model is CommunityPost else set())
    data = body(request, allowed, {'status', 'reason'})
    item = model.objects.filter(id=parse_uuid(item_id)).first()
    if not item:
        fail(404, 'NOT_FOUND')
    item.status = choice(data['status'], {'published', 'hidden'}, 'status')
    item.moderation_note = text_value(data['reason'], 'reason', 1000)
    item.moderated_by = request.api_user
    if 'content_warning' in data:
        item.content_warning = text_value(data['content_warning'], 'content_warning', 240, blank=True)
    item.save(update_fields=['status', 'moderation_note', 'moderated_by', 'updated_at'] +
                     (['content_warning'] if 'content_warning' in data else []))
    return respond(request, {'id': str(item.id), 'status': item.status})


@api({'PATCH'}, {'admin', 'support'})
def moderate_post(request, post_id):
    return moderate(request, CommunityPost, post_id)


@api({'PATCH'}, {'admin', 'support'})
def moderate_reply(request, reply_id):
    return moderate(request, CommunityReply, reply_id)
