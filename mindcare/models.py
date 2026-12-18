import uuid

from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


class User(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    display_name = models.CharField(max_length=255)
    email = models.EmailField(unique=True)
    password_hash = models.CharField(max_length=255, blank=True)
    role = models.CharField(max_length=32)
    status = models.CharField(max_length=32)
    timezone = models.CharField(max_length=64)
    reminder_enabled = models.BooleanField(default=False)
    reminder_time = models.CharField(max_length=32, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'users'
        constraints = [models.UniqueConstraint(Lower('email'), name='users_email_lower_unique')]


class UserConsent(models.Model):
    # Revocation takes precedence when two entries have the same database timestamp.
    EFFECTIVE_ORDER = ('-recorded_at', '-action', '-id')

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='consents')
    scope = models.CharField(max_length=64)
    action = models.CharField(max_length=32)
    policy_version = models.CharField(max_length=64)
    recorded_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'user_consents'
        indexes = [models.Index(fields=['user', 'scope', '-recorded_at'], name='consents_user_scope_time')]


class CheckIn(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='check_ins')
    checkin_date = models.DateField()
    stress_level = models.IntegerField(null=True, blank=True)
    mood_level = models.IntegerField(null=True, blank=True)
    anxiety_level = models.IntegerField(null=True, blank=True)
    energy_level = models.IntegerField(null=True, blank=True)
    sleep_hours = models.FloatField(null=True, blank=True)
    note = models.TextField(blank=True)
    mood_label = models.CharField(max_length=64, blank=True)
    stress_label = models.CharField(max_length=64, blank=True)
    sleep_quality = models.CharField(max_length=16, blank=True)
    emotions = models.JSONField(default=list)
    allow_ai_personalize = models.BooleanField(default=True)
    recorded_at = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'check_ins'
        constraints = [
            models.UniqueConstraint(fields=['user', 'checkin_date'], name='checkins_user_date_unique'),
            *[
                models.CheckConstraint(
                    condition=Q(**{f'{field}__gte': 0, f'{field}__lte': 10}) | Q(**{f'{field}__isnull': True}),
                    name=f'checkins_{field}_range',
                )
                for field in ('stress_level', 'mood_level', 'anxiety_level', 'energy_level')
            ],
            models.CheckConstraint(
                condition=Q(sleep_hours__gte=0, sleep_hours__lte=24) | Q(sleep_hours__isnull=True),
                name='checkins_sleep_hours_range',
            ),
        ]


class JournalEntry(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='journal_entries')
    content = models.TextField()
    title = models.CharField(max_length=255, blank=True)
    tag = models.CharField(max_length=64, blank=True)
    emotions = models.JSONField(default=list)
    mood_score = models.PositiveSmallIntegerField(null=True, blank=True)
    image_data = models.TextField(blank=True)  # Encrypted, validated raster data URL.
    allow_ai_ref = models.BooleanField(default=True)
    ai_estimate_label = models.CharField(max_length=128, blank=True)
    ai_estimate_score = models.PositiveSmallIntegerField(null=True, blank=True)
    ai_estimate_model = models.CharField(max_length=128, blank=True)
    experienced_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'journal_entries'
        constraints = [models.CheckConstraint(
            condition=Q(mood_score__isnull=True) | Q(mood_score__gte=0, mood_score__lte=10),
            name='journal_mood_score_range',
        )]


class TrustedContact(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='trusted_contacts')
    display_name = models.CharField(max_length=255)
    relationship = models.CharField(max_length=64)
    contact_type = models.CharField(max_length=32)
    contact_value_encrypted = models.TextField()
    verification_status = models.CharField(max_length=32)
    verified_at = models.DateTimeField(null=True, blank=True)
    phone_verification_status = models.CharField(max_length=32, default='unverified')
    recipient_acceptance_status = models.CharField(max_length=32, default='pending')
    otp_code_hash = models.CharField(max_length=128, blank=True, default='')
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_attempt_count = models.PositiveSmallIntegerField(default=0)
    consent_auto_alert = models.BooleanField(default=False)
    consent_version = models.CharField(max_length=64, blank=True, default='')
    consent_granted_at = models.DateTimeField(null=True, blank=True)
    consent_revoked_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    is_safe_contact = models.BooleanField(default=True)
    unsafe_reported_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'trusted_contacts'


class SafetyPlan(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='safety_plan')
    coping_steps = models.JSONField(default=list)
    personal_notes = models.TextField(blank=True)
    enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'safety_plans'


class ChatSession(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='chat_sessions')
    title = models.CharField(max_length=255, blank=True)
    summary = models.TextField(blank=True)
    state_json = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'chat_sessions'


class ChatMessage(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(ChatSession, on_delete=models.CASCADE, related_name='messages')
    reply_to_message = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL, related_name='replies'
    )
    role = models.CharField(max_length=32)
    message_type = models.CharField(max_length=64)
    content = models.TextField()
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'chat_messages'
        indexes = [models.Index(fields=['session', '-created_at'], name='messages_session_time')]


class AnalysisRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='analysis_runs')
    analysis_type = models.CharField(max_length=64)
    trigger_source = models.CharField(max_length=64, blank=True)
    status = models.CharField(max_length=32)
    period_start = models.DateTimeField()
    period_end = models.DateTimeField()
    sufficiency_status = models.CharField(max_length=32, blank=True)
    missing_fields = models.JSONField(default=list)
    data_quality = models.JSONField(default=dict)
    model_version = models.CharField(max_length=128, blank=True)
    pipeline_version = models.CharField(max_length=128, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'analysis_runs'
        indexes = [models.Index(fields=['user', '-created_at'], name='runs_user_created')]


class AnalysisReport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    analysis_run = models.OneToOneField(
        AnalysisRun, on_delete=models.CASCADE, related_name='report'
    )
    emotion_summary = models.JSONField(default=dict)
    trend_metrics = models.JSONField(default=dict)
    concern_level = models.CharField(max_length=32)
    summary = models.TextField()
    contributing_factors = models.JSONField(default=list)
    recommendations = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'analysis_reports'


class AnalysisSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    analysis_run = models.ForeignKey(
        AnalysisRun, on_delete=models.CASCADE, related_name='sources'
    )
    check_in = models.ForeignKey(
        CheckIn, null=True, blank=True, on_delete=models.SET_NULL, related_name='analysis_sources'
    )
    journal = models.ForeignKey(
        JournalEntry, null=True, blank=True, on_delete=models.SET_NULL, related_name='analysis_sources'
    )
    chat_message = models.ForeignKey(
        ChatMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name='analysis_sources'
    )

    class Meta:
        db_table = 'analysis_sources'
        constraints = [models.CheckConstraint(
            condition=(
                Q(check_in__isnull=False, journal__isnull=True, chat_message__isnull=True)
                | Q(check_in__isnull=True, journal__isnull=False, chat_message__isnull=True)
                | Q(check_in__isnull=True, journal__isnull=True, chat_message__isnull=False)
            ),
            name='analysis_source_exactly_one',
        )]


class SafetyAlert(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='safety_alerts')
    analysis_run = models.ForeignKey(
        AnalysisRun, null=True, blank=True, on_delete=models.SET_NULL, related_name='safety_alerts'
    )
    trigger_message = models.ForeignKey(
        ChatMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name='safety_alerts'
    )
    reviewer_user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='reviewed_safety_alerts'
    )
    trigger_type = models.CharField(max_length=64, blank=True)
    severity = models.CharField(max_length=32)
    reason = models.TextField()
    status = models.CharField(max_length=32)
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'safety_alerts'
        indexes = [models.Index(fields=['reviewer_user', 'status'], name='alerts_reviewer_status')]


class AlertDelivery(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    alert = models.ForeignKey(SafetyAlert, on_delete=models.CASCADE, related_name='deliveries')
    trusted_contact = models.ForeignKey(
        TrustedContact, null=True, blank=True, on_delete=models.SET_NULL, related_name='alert_deliveries'
    )
    recipient_user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='received_alert_deliveries'
    )
    channel = models.CharField(max_length=32)
    delivery_status = models.CharField(max_length=32)
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=64, blank=True)

    class Meta:
        db_table = 'alert_deliveries'
        indexes = [models.Index(fields=['alert', 'delivery_status'], name='deliveries_alert_status')]


class Notification(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    safety_alert = models.ForeignKey(
        SafetyAlert, null=True, blank=True, on_delete=models.SET_NULL, related_name='notifications'
    )
    notification_type = models.CharField(max_length=64)
    title = models.CharField(max_length=255)
    safe_message = models.TextField()
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'notifications'


class CommunityPost(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='community_posts')
    alias = models.CharField(max_length=32)
    title = models.CharField(max_length=160, blank=True)
    content = models.TextField()
    topic = models.CharField(max_length=32)
    replies_allowed = models.BooleanField(default=True)
    status = models.CharField(max_length=16, default='published')
    content_warning = models.CharField(max_length=240, blank=True)
    moderated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='moderated_community_posts')
    moderation_note = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'community_posts'
        indexes = [models.Index(fields=['status', '-created_at'], name='community_posts_feed')]
        constraints = [models.CheckConstraint(condition=Q(status__in=['published', 'hidden']),
                                              name='community_post_status')]


class CommunityReply(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    post = models.ForeignKey(CommunityPost, on_delete=models.CASCADE, related_name='replies')
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='community_replies')
    alias = models.CharField(max_length=32)
    content = models.TextField()
    status = models.CharField(max_length=16, default='published')
    moderated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='moderated_community_replies')
    moderation_note = models.CharField(max_length=1000, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'community_replies'
        indexes = [models.Index(fields=['post', 'created_at'], name='community_replies_post')]
        constraints = [models.CheckConstraint(condition=Q(status__in=['published', 'hidden']),
                                              name='community_reply_status')]


class CommunityPreferences(models.Model):
    user = models.OneToOneField(User, primary_key=True, on_delete=models.CASCADE,
                                related_name='community_preferences')
    blocked_topics = models.JSONField(default=list)

    class Meta:
        db_table = 'community_preferences'


class CommunityHiddenPost(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='hidden_community_posts')
    post = models.ForeignKey(CommunityPost, on_delete=models.CASCADE, related_name='hidden_by')

    class Meta:
        db_table = 'community_hidden_posts'
        constraints = [models.UniqueConstraint(fields=['user', 'post'], name='community_hidden_unique')]


class CommunityReport(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='community_reports')
    post = models.ForeignKey(CommunityPost, null=True, blank=True, on_delete=models.CASCADE,
                             related_name='reports')
    reply = models.ForeignKey(CommunityReply, null=True, blank=True, on_delete=models.CASCADE,
                              related_name='reports')
    reason = models.CharField(max_length=1000)
    status = models.CharField(max_length=16, default='open')
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'community_reports'
        constraints = [
            models.CheckConstraint(condition=(Q(post__isnull=False, reply__isnull=True) |
                                              Q(post__isnull=True, reply__isnull=False)),
                                   name='community_report_one_target'),
            models.UniqueConstraint(fields=['user', 'post'], condition=Q(post__isnull=False),
                                    name='community_post_report_unique'),
            models.UniqueConstraint(fields=['user', 'reply'], condition=Q(reply__isnull=False),
                                    name='community_reply_report_unique'),
            models.CheckConstraint(condition=Q(status__in=['open', 'resolved']),
                                   name='community_report_status'),
        ]


class RiskCase(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='risk_cases')
    current_priority = models.CharField(max_length=32)
    highest_priority = models.CharField(max_length=32)
    risk_type = models.CharField(max_length=32)
    primary_source_type = models.CharField(max_length=32, default='CHAT_MESSAGE')
    status = models.CharField(max_length=32, default='OPEN')
    assigned_moderator = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='assigned_risk_cases'
    )
    moderator_notes = models.TextField(blank=True)  # Fernet-encrypted moderator notes
    support_actions = models.JSONField(default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_code = models.CharField(max_length=32, blank=True)
    resolution_note = models.TextField(blank=True)  # Fernet-encrypted resolution note

    class Meta:
        db_table = 'risk_cases'
        indexes = [
            models.Index(fields=['status', 'current_priority', '-created_at'], name='risk_cases_status_prio'),
            models.Index(fields=['user', 'status'], name='risk_cases_user_status'),
            models.Index(fields=['assigned_moderator', 'status'], name='risk_cases_mod_status'),
        ]


class RiskEvent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='risk_events')
    case = models.ForeignKey(
        RiskCase, null=True, blank=True, on_delete=models.SET_NULL, related_name='events'
    )
    source_type = models.CharField(max_length=32)
    source_id = models.UUIDField()
    source_version = models.CharField(max_length=128)
    conversation = models.ForeignKey(
        ChatSession, null=True, blank=True, on_delete=models.SET_NULL, related_name='risk_events'
    )
    risk_type = models.CharField(max_length=32)
    subject = models.CharField(max_length=32)
    temporality = models.CharField(max_length=32)
    immediacy = models.CharField(max_length=32)
    context_type = models.CharField(max_length=32, default='PERSONAL_EXPERIENCE')
    rule_route = models.CharField(max_length=32)
    rule_id = models.CharField(max_length=64, blank=True)
    rule_version = models.CharField(max_length=64, blank=True)
    semantic_route = models.CharField(max_length=32)
    final_route = models.CharField(max_length=32)
    route_subaction = models.CharField(max_length=32, blank=True)
    assessment_status = models.CharField(max_length=32)
    evidence_refs = models.JSONField(default=list)
    decision_trace = models.JSONField(default=dict)
    analyzer_version = models.CharField(max_length=128)
    policy_version = models.CharField(max_length=64)
    latency_ms = models.FloatField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'risk_events'
        indexes = [
            models.Index(fields=['user', '-created_at'], name='risk_events_user_time'),
            models.Index(fields=['source_type', 'source_id', 'source_version'], name='risk_events_src_ver'),
            models.Index(fields=['case', 'created_at'], name='risk_events_case_time'),
        ]


class ConversationRiskState(models.Model):
    conversation = models.OneToOneField(
        ChatSession, primary_key=True, on_delete=models.CASCADE, related_name='risk_state'
    )
    current_route = models.CharField(max_length=32, default='NORMAL')
    unresolved_signals = models.JSONField(default=list)
    clarification_pending = models.BooleanField(default=False)
    active_case = models.ForeignKey(
        RiskCase, null=True, blank=True, on_delete=models.SET_NULL, related_name='conversation_states'
    )
    last_assessed_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = 'conversation_risk_states'


class UserRiskState(models.Model):
    user = models.OneToOneField(
        User, primary_key=True, on_delete=models.CASCADE, related_name='risk_state'
    )
    current_route = models.CharField(max_length=32, default='NORMAL')
    active_case = models.ForeignKey(
        RiskCase, null=True, blank=True, on_delete=models.SET_NULL, related_name='user_states'
    )
    authorized_source_refs = models.JSONField(default=list)
    unresolved_signals = models.JSONField(default=list)
    last_urgent_sms_sent_at = models.DateTimeField(null=True, blank=True)
    last_assessed_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = 'user_risk_states'


class AlertOutbox(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(RiskCase, on_delete=models.CASCADE, related_name='outbox_items')
    risk_event = models.ForeignKey(
        RiskEvent, null=True, blank=True, on_delete=models.SET_NULL, related_name='outbox_items'
    )
    recipient_type = models.CharField(max_length=32)
    recipient_id = models.UUIDField()
    channel = models.CharField(max_length=32)
    event_type = models.CharField(max_length=64)
    idempotency_key = models.CharField(max_length=192, unique=True)
    consent_version = models.CharField(max_length=64, blank=True)
    delivery_mode = models.CharField(max_length=32, default='SANDBOX')
    status = models.CharField(max_length=32, default='PENDING')
    attempt_count = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=4)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    lease_owner = models.CharField(max_length=128, blank=True)
    leased_until = models.DateTimeField(null=True, blank=True)
    provider_name = models.CharField(max_length=64, blank=True)
    provider_message_id = models.CharField(max_length=192, blank=True)
    provider_status = models.CharField(max_length=32, blank=True)
    masked_recipient = models.CharField(max_length=32, blank=True)
    last_attempted_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=128, blank=True)
    payload_metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'alert_outbox'
        indexes = [
            models.Index(fields=['status', 'next_attempt_at'], name='outbox_status_next_try'),
            models.Index(fields=['case', 'recipient_type', 'channel'], name='outbox_case_recip_chan'),
            models.Index(fields=['provider_message_id'], name='outbox_provider_msg_id'),
        ]


class RiskActionLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    case = models.ForeignKey(
        RiskCase, null=True, blank=True, on_delete=models.SET_NULL, related_name='action_logs'
    )
    user = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='subject_risk_action_logs'
    )
    actor = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name='performed_risk_action_logs'
    )
    actor_role = models.CharField(max_length=32, default='system')
    action_type = models.CharField(max_length=64)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'risk_action_logs'
        indexes = [
            models.Index(fields=['case', 'created_at'], name='risk_logs_case_time'),
            models.Index(fields=['user', '-created_at'], name='risk_logs_user_time'),
        ]


class ExpertProfile(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='expert_profile')
    display_name = models.CharField(max_length=160)
    specialty = models.CharField(max_length=160)
    bio = models.CharField(max_length=800, blank=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        db_table = 'expert_profiles'

    def __str__(self):
        return self.display_name


class ConsultationBooking(models.Model):
    class Status(models.TextChoices):
        REQUESTED = 'REQUESTED'
        CONFIRMED = 'CONFIRMED'
        REJECTED = 'REJECTED'
        CANCELLED = 'CANCELLED'
        COMPLETED = 'COMPLETED'

    class Mode(models.TextChoices):
        VOICE = 'VOICE'
        VIDEO = 'VIDEO'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='consultation_bookings')
    expert = models.ForeignKey(ExpertProfile, on_delete=models.CASCADE, related_name='bookings')
    mode = models.CharField(max_length=8, choices=Mode.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.REQUESTED)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'consultation_bookings'
        indexes = [
            models.Index(fields=['user', 'start_at', 'end_at'], name='consult_booking_user_window'),
            models.Index(fields=['expert', 'start_at', 'end_at'], name='consult_booking_expert_window'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(end_at__gt=models.F('start_at')), name='consult_booking_valid_range'),
            models.CheckConstraint(condition=Q(status__in=[
                'REQUESTED', 'CONFIRMED', 'REJECTED', 'CANCELLED', 'COMPLETED',
            ]), name='consult_booking_valid_status'),
            models.CheckConstraint(condition=Q(mode__in=['VOICE', 'VIDEO']), name='consult_booking_valid_mode'),
        ]


class ConsultationRoom(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Preserve the opaque cleanup record if an account or booking is deleted.
    booking = models.OneToOneField(ConsultationBooking, on_delete=models.SET_NULL,
                                  related_name='room', null=True)
    end_at = models.DateTimeField(db_index=True)
    provisioned = models.BooleanField(default=False)
    last_close_attempt_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'consultation_rooms'

    @property
    def provider_name(self):
        return f'consult-{self.pk.hex}'


class ConsultationSlot(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    expert = models.ForeignKey(ExpertProfile, on_delete=models.CASCADE, related_name='slots')
    start_at = models.DateTimeField(db_index=True)
    end_at = models.DateTimeField()

    class Meta:
        db_table = 'consultation_slots'
        constraints = [
            models.UniqueConstraint(fields=['expert', 'start_at'], name='consult_slot_expert_start_unique'),
            models.CheckConstraint(condition=Q(end_at__gt=models.F('start_at')), name='consult_slot_valid_range'),
        ]
