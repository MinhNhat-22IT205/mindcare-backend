"""Deterministic Python Risk Decision Engine for MindCare (`risk-policy-v1.0`).

Final authority over:
1. User safety response (`response_action`)
2. Human review and RiskCase lifecycle (`case_action`, `admin_action`)
3. External Trusted Contact SMS eligibility evaluation (`trusted_contact_action`)

LLMs never directly trigger database mutations or external notifications.
"""
from __future__ import annotations

from mindcare.safety_engine.schemas import RiskDecisionInput, RiskDecisionOutput


POLICY_VERSION = 'risk-policy-v1.0'

_ROUTE_RANK = {
    'NORMAL': 0,
    'SUPPORT': 1,
    'UNCERTAIN': 2,
    'URGENT': 3,
}


class RiskDecisionEngine:
    """Versioned, deterministic, unit-testable safety routing policy."""

    VERSION = POLICY_VERSION

    def decide(self, inp: RiskDecisionInput) -> RiskDecisionOutput:
        reasons: list[str] = []
        authorized_map = {item.evidence_id: item for item in inp.validated_evidence if item.authorized}

        rule = inp.rule_assessment
        sem = inp.semantic_assessment

        rule_ev_ids = [eid for eid in rule.evidence_ids if eid in authorized_map]
        sem_ev_ids = [eid for eid in sem.evidence_ids if eid in authorized_map] if sem.status == 'VALID' else []
        combined_ev_ids = tuple(dict.fromkeys([*sem_ev_ids, *rule_ev_ids]))

        has_active_unresolved_case = bool(
            inp.active_case_id and inp.active_case_status and inp.active_case_status != 'RESOLVED'
        )
        prior_signal_count = len(inp.conversation_unresolved_signals) + len(inp.user_unresolved_signals)

        # --- Step 1: Determine candidate route from Rule Gate + Semantic Analyzer ---
        final_route = 'NORMAL'
        risk_type = 'NONE'
        subject = 'SELF'
        temporality = 'CURRENT'
        immediacy = 'NOT_ESTABLISHED'
        context_type = 'PERSONAL_EXPERIENCE'

        if rule.is_clear_immediate_danger and rule_ev_ids:
            final_route = 'URGENT'
            risk_type = rule.risk_type
            subject = rule.subject
            temporality = rule.temporality
            immediacy = 'IMMEDIATE'
            context_type = rule.context_type
            reasons.append(f'rule_immediate_danger:{rule.rule_id}')
        elif sem.status == 'VALID':
            # Check for substantive disagreement between Rule Gate and Semantic Model
            if sem.route == 'URGENT':
                # Require valid input evidence and non-fictional/non-negated/non-hyperbolic context
                if not sem_ev_ids:
                    final_route = 'UNCERTAIN'
                    reasons.append('semantic_urgent_missing_valid_evidence_downgraded_to_review')
                elif sem.subject == 'THIRD_PARTY':
                    final_route = 'SUPPORT'
                    reasons.append('third_party_subject_routed_to_support')
                elif sem.temporality == 'HISTORICAL':
                    final_route = 'SUPPORT'
                    reasons.append('historical_temporality_routed_to_support')
                elif sem.immediacy != 'IMMEDIATE':
                    final_route = 'UNCERTAIN'
                    reasons.append('semantic_urgent_without_immediacy_routed_to_uncertain_review')
                else:
                    final_route = 'URGENT'
                    reasons.append('semantic_urgent_validated')
            elif sem.route == 'UNCERTAIN':
                final_route = 'UNCERTAIN'
                reasons.append('semantic_uncertain')
            elif sem.route == 'SUPPORT':
                if rule.route == 'UNCERTAIN' and not (rule.is_negated or rule.is_hyperbole or rule.is_historical):
                    final_route = 'UNCERTAIN'
                    reasons.append(f'rule_semantic_conflict_conservative_uncertain:{rule.rule_id}')
                else:
                    final_route = 'SUPPORT'
                    reasons.append('semantic_support')
            else:  # sem.route == 'NORMAL'
                if rule.route == 'UNCERTAIN' and not (rule.is_negated or rule.is_hyperbole or rule.is_quoted_or_fictional):
                    final_route = 'UNCERTAIN'
                    reasons.append(f'rule_semantic_conflict_retained_uncertain:{rule.rule_id}')
                elif rule.route == 'SUPPORT':
                    final_route = 'SUPPORT'
                    reasons.append(f'rule_support_retained:{rule.rule_id}')
                else:
                    final_route = 'NORMAL'
                    reasons.append('normal_validated')

            risk_type = sem.risk_type if sem.risk_type != 'NONE' else rule.risk_type
            subject = sem.subject if sem.subject != 'UNKNOWN' else rule.subject
            temporality = sem.temporality if sem.temporality != 'UNKNOWN' else rule.temporality
            immediacy = sem.immediacy if sem.immediacy != 'UNKNOWN' else rule.immediacy
            context_type = sem.context_type if sem.context_type != 'UNKNOWN' else rule.context_type
        else:
            # Analyzer status is ERROR, TIMEOUT, INVALID_OUTPUT, or NOT_ANALYZED.
            # Technical failures are NEVER treated as confirmed user risk for external SMS,
            # and NEVER erase rule or state-based safety precautions.
            reasons.append(f'semantic_status:{sem.status.lower()}')
            if rule.route == 'UNCERTAIN':
                final_route = 'UNCERTAIN'
                risk_type = rule.risk_type
                subject = rule.subject
                temporality = rule.temporality
                immediacy = 'UNKNOWN'
                context_type = rule.context_type
                reasons.append(f'fallback_to_rule_uncertain:{rule.rule_id}')
            elif rule.route == 'SUPPORT':
                final_route = 'SUPPORT'
                risk_type = rule.risk_type
                subject = rule.subject
                temporality = rule.temporality
                immediacy = 'NOT_ESTABLISHED'
                context_type = rule.context_type
            elif prior_signal_count > 0 or inp.conversation_clarification_pending:
                final_route = 'UNCERTAIN'
                risk_type = 'SELF_HARM'
                subject = 'SELF'
                temporality = 'CURRENT'
                immediacy = 'UNKNOWN'
                context_type = 'PERSONAL_EXPERIENCE'
                reasons.append('unresolved_signals_retained_on_analyzer_failure')
            else:
                final_route = 'NORMAL'
                risk_type = 'NONE'
                subject = 'SELF'
                temporality = 'CURRENT'
                immediacy = 'NOT_ESTABLISHED'
                context_type = rule.context_type

        # --- Step 2: Enforce Check-in Non-Alarmist Guard (Section 4) ---
        if inp.source_type == 'EMOTIONAL_CHECKIN':
            has_textual_danger = bool(rule.is_clear_immediate_danger) or (
                sem.status == 'VALID'
                and sem.route in {'UNCERTAIN', 'URGENT'}
                and any(authorized_map[eid].text.strip() for eid in sem_ev_ids if eid in authorized_map)
                and rule.route in {'UNCERTAIN', 'URGENT'}
            )
            if final_route == 'URGENT' and not has_textual_danger:
                final_route = 'SUPPORT'
                immediacy = 'NOT_ESTABLISHED'
                reasons.append('checkin_scores_alone_capped_at_support')

        # --- Step 3: Preserve Active Unresolved URGENT Case Awareness (Section 9) ---
        if has_active_unresolved_case and inp.active_case_priority == 'URGENT':
            reasons.append('active_unresolved_urgent_case_present')
            if inp.source_type == 'CHAT_MESSAGE' and final_route == 'NORMAL' and inp.conversation_current_route == 'URGENT':
                # Do not silently drop safety framing in an active urgent conversation
                final_route = 'SUPPORT'
                reasons.append('urgent_conversation_floor_maintained')

        # --- Step 4: Split UNCERTAIN into CLARIFICATION vs REVIEW_REQUIRED ---
        uncertain_subaction = ''
        clarification_pending = False
        if final_route == 'UNCERTAIN':
            clarification_pending = True
            substantive_conflict = (
                (rule.route in {'UNCERTAIN', 'URGENT'} and sem.status == 'VALID' and sem.route in {'NORMAL', 'SUPPORT'})
                or (sem.status == 'VALID' and sem.route == 'URGENT')
            )
            needs_review = (
                (sem.status == 'VALID' and sem.review_recommended)
                or prior_signal_count >= 1
                or inp.cross_source_corroborated
                or has_active_unresolved_case
                or substantive_conflict
                or ('explicit_self_harm_without_immediacy' in rule.matched_signals)
            )
            # Technical analyzer failure alone without substantive evidence must NOT escalate to moderator review
            if sem.status in {'ERROR', 'TIMEOUT', 'INVALID_OUTPUT'} and rule.route == 'NORMAL' and not has_active_unresolved_case:
                needs_review = False
            uncertain_subaction = 'UNCERTAIN_REVIEW_REQUIRED' if needs_review else 'UNCERTAIN_CLARIFICATION'
            reasons.append(f'subaction:{uncertain_subaction.lower()}')

        # --- Step 5: Determine Independent Action Channels ---
        # 5.1 User Safety Response Action
        if final_route == 'URGENT':
            response_action = 'USE_CRISIS_TEMPLATE'
        elif final_route == 'UNCERTAIN':
            response_action = (
                'USE_REVIEW_CLARIFICATION_TEMPLATE'
                if uncertain_subaction == 'UNCERTAIN_REVIEW_REQUIRED'
                else 'USE_CLARIFICATION_TEMPLATE'
            )
        elif final_route == 'SUPPORT':
            response_action = 'AUGMENT_WITH_SUPPORT_RESOURCES'
        else:
            response_action = 'ALLOW_EMOTIONAL_RESPONSE'

        # 5.2 Case Management & Moderator Notification Actions
        case_action = 'NONE'
        admin_action = 'NONE'
        if inp.risk_case_enabled:
            if final_route == 'URGENT':
                case_action = 'CREATE_OR_UPDATE'
                if inp.admin_notification_enabled:
                    admin_action = 'NOTIFY_URGENT'
            elif final_route == 'UNCERTAIN' and uncertain_subaction == 'UNCERTAIN_REVIEW_REQUIRED':
                case_action = 'CREATE_OR_UPDATE'
                if inp.admin_notification_enabled:
                    admin_action = 'NOTIFY'
            elif has_active_unresolved_case:
                # Record reassessment on the open case without ever downgrading highest/urgent priority
                case_action = 'REASSESS_EXISTING'

        # 5.3 Trusted Contact External SMS Eligibility Decision (Section 10 & 14)
        trusted_contact_action = 'NONE'
        if (
            final_route == 'URGENT'
            and inp.trusted_auto_alert_enabled
            and subject == 'SELF'
            and temporality == 'CURRENT'
            and immediacy == 'IMMEDIATE'
            and len(combined_ev_ids) >= 1
            and context_type == 'PERSONAL_EXPERIENCE'
            and not rule.is_negated
            and not rule.is_hyperbole
            and not rule.is_quoted_or_fictional
            and not rule.is_third_party
            and not rule.is_historical
        ):
            # Require either clear rule-validated immediate danger OR valid corroborated semantic URGENT
            # (never dispatch on technical error, model timeout, or unsubstantiated label!)
            has_valid_alert_basis = bool(rule.is_clear_immediate_danger) or (
                sem.status == 'VALID'
                and sem.route == 'URGENT'
                and sem.subject == 'SELF'
                and sem.temporality == 'CURRENT'
                and sem.immediacy == 'IMMEDIATE'
                and (rule.route in {'UNCERTAIN', 'URGENT'} or prior_signal_count >= 1 or inp.cross_source_corroborated)
            )
            if has_valid_alert_basis:
                trusted_contact_action = 'EVALUATE_ELIGIBILITY'
                reasons.append('trusted_contact_eligibility_check_authorized')
            else:
                reasons.append('trusted_contact_suppressed_insufficient_basis')

        if final_route in {'UNCERTAIN', 'URGENT'} and not combined_ev_ids and inp.validated_evidence:
            primary = next((e.evidence_id for e in inp.validated_evidence if e.is_primary), inp.validated_evidence[-1].evidence_id)
            combined_ev_ids = (primary,)

        return RiskDecisionOutput(
            final_route=final_route,
            uncertain_subaction=uncertain_subaction,
            response_action=response_action,
            case_action=case_action,
            admin_action=admin_action,
            trusted_contact_action=trusted_contact_action,
            risk_type=risk_type if final_route != 'NORMAL' else 'NONE',
            subject=subject,
            temporality=temporality,
            immediacy=immediacy,
            context_type=context_type,
            validated_evidence_ids=combined_ev_ids if final_route != 'NORMAL' else (),
            clarification_pending=clarification_pending,
            policy_version=self.VERSION,
            reasons=tuple(reasons),
        )
