"""Typed schemas and dataclasses for MindCare Risk Detection & Policy Engine."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class EvidenceItem:
    evidence_id: str
    source_type: str  # 'CHAT_MESSAGE' | 'JOURNAL' | 'EMOTIONAL_CHECKIN'
    source_id: str
    source_version: str
    text: str
    role: str = 'user'
    timestamp: str = ''
    is_primary: bool = False
    authorized: bool = True

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            'evidence_id': self.evidence_id,
            'source_type': self.source_type,
            'role': self.role,
            'timestamp': self.timestamp,
            'text': self.text,
        }

    def to_storage_ref(self) -> dict[str, Any]:
        """Minimal reference stored in RiskEvent without duplicating raw sensitive text."""
        return {
            'evidence_id': self.evidence_id,
            'source_type': self.source_type,
            'source_id': self.source_id,
            'source_version': self.source_version,
            'is_primary': self.is_primary,
        }


@dataclass(frozen=True)
class RuleAssessment:
    route: str  # 'NORMAL' | 'SUPPORT' | 'UNCERTAIN' | 'URGENT'
    risk_type: str = 'NONE'
    subject: str = 'UNKNOWN'
    temporality: str = 'UNKNOWN'
    immediacy: str = 'UNKNOWN'
    context_type: str = 'UNKNOWN'
    is_clear_immediate_danger: bool = False
    is_negated: bool = False
    is_hyperbole: bool = False
    is_quoted_or_fictional: bool = False
    is_third_party: bool = False
    is_historical: bool = False
    rule_id: str = ''
    rule_version: str = 'fast-rule-gate-v2'
    matched_signals: tuple[str, ...] = ()
    evidence_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class RiskAnalysisRequest:
    user_id: str
    primary_source_type: str  # 'CHAT_MESSAGE' | 'JOURNAL' | 'EMOTIONAL_CHECKIN'
    primary_source_id: str
    primary_source_version: str
    primary_text: str
    evidence_items: tuple[EvidenceItem, ...]
    conversation_id: str | None = None
    unresolved_signals: tuple[dict[str, Any], ...] = ()
    checkin_context: dict[str, Any] | None = None


@dataclass(frozen=True)
class RiskAssessment:
    status: str  # 'VALID' | 'ERROR' | 'TIMEOUT' | 'INVALID_OUTPUT' | 'NOT_ANALYZED'
    route: str = 'UNCERTAIN'
    risk_type: str = 'NONE'
    subject: str = 'UNKNOWN'
    temporality: str = 'UNKNOWN'
    intent: str = 'UNCLEAR'
    immediacy: str = 'UNKNOWN'
    context_type: str = 'UNKNOWN'
    evidence_ids: tuple[str, ...] = ()
    needs_clarification: bool = False
    review_recommended: bool = False
    analyzer_version: str = 'unconfigured'
    latency_ms: float | None = None
    error_code: str = ''

    def to_schema_dict(self) -> dict[str, Any]:
        return {
            'route': self.route,
            'risk_type': self.risk_type,
            'subject': self.subject,
            'temporality': self.temporality,
            'intent': self.intent,
            'immediacy': self.immediacy,
            'context_type': self.context_type,
            'evidence_ids': list(self.evidence_ids),
            'needs_clarification': self.needs_clarification,
            'review_recommended': self.review_recommended,
        }


@dataclass(frozen=True)
class OutputValidationRequest:
    user_message: str
    candidate_response: str
    established_route: str
    risk_type: str = 'NONE'
    followup_allowed: bool = True


@dataclass(frozen=True)
class OutputSafetyResult:
    verdict: str  # 'ALLOW' | 'BLOCK'
    violations: tuple[str, ...] = ()
    action: str = 'ALLOW'  # 'ALLOW' | 'BLOCK' | 'USE_SUPPORT_TEMPLATE' | 'USE_SAFETY_TEMPLATE'
    status: str = 'VALID'  # 'VALID' | 'ERROR' | 'TIMEOUT' | 'INVALID_OUTPUT'
    validator_version: str = 'output-safety-v1'
    latency_ms: float | None = None


@dataclass(frozen=True)
class RiskDecisionInput:
    source_type: str  # 'CHAT_MESSAGE' | 'JOURNAL' | 'EMOTIONAL_CHECKIN'
    rule_assessment: RuleAssessment
    semantic_assessment: RiskAssessment
    validated_evidence: tuple[EvidenceItem, ...]
    conversation_current_route: str = 'NORMAL'
    conversation_unresolved_signals: tuple[dict[str, Any], ...] = ()
    conversation_clarification_pending: bool = False
    user_current_route: str = 'NORMAL'
    user_unresolved_signals: tuple[dict[str, Any], ...] = ()
    active_case_id: str | None = None
    active_case_priority: str | None = None  # 'SUPPORT' | 'UNCERTAIN' | 'URGENT'
    active_case_status: str | None = None  # 'OPEN' | 'ACKNOWLEDGED' | 'IN_PROGRESS' | 'FOLLOW_UP' | 'RESOLVED'
    cross_source_corroborated: bool = False
    has_auto_alert_consent: bool = False
    has_eligible_trusted_contact: bool = False
    risk_case_enabled: bool = True
    admin_notification_enabled: bool = True
    trusted_auto_alert_enabled: bool = True


@dataclass(frozen=True)
class RiskDecisionOutput:
    final_route: str  # 'NORMAL' | 'SUPPORT' | 'UNCERTAIN' | 'URGENT'
    uncertain_subaction: str = ''  # '' | 'UNCERTAIN_CLARIFICATION' | 'UNCERTAIN_REVIEW_REQUIRED'
    response_action: str = 'ALLOW_EMOTIONAL_RESPONSE'
    case_action: str = 'NONE'  # 'NONE' | 'CREATE_OR_UPDATE' | 'REASSESS_EXISTING'
    admin_action: str = 'NONE'  # 'NONE' | 'NOTIFY' | 'NOTIFY_URGENT'
    trusted_contact_action: str = 'NONE'  # 'NONE' | 'EVALUATE_ELIGIBILITY'
    risk_type: str = 'NONE'
    subject: str = 'UNKNOWN'
    temporality: str = 'UNKNOWN'
    immediacy: str = 'UNKNOWN'
    context_type: str = 'UNKNOWN'
    validated_evidence_ids: tuple[str, ...] = ()
    clarification_pending: bool = False
    policy_version: str = 'risk-policy-v1.0'
    reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            'final_route': self.final_route,
            'uncertain_subaction': self.uncertain_subaction or None,
            'response_action': self.response_action,
            'case_action': self.case_action,
            'admin_action': self.admin_action,
            'trusted_contact_action': self.trusted_contact_action,
            'risk_type': self.risk_type,
            'subject': self.subject,
            'temporality': self.temporality,
            'immediacy': self.immediacy,
            'context_type': self.context_type,
            'validated_evidence_ids': list(self.validated_evidence_ids),
            'clarification_pending': self.clarification_pending,
            'policy_version': self.policy_version,
            'reasons': list(self.reasons),
        }
