"""Provider abstractions and implementations for Semantic Risk & Output Safety Analysis.

Interfaces:
- `RiskAnalyzer.analyze(request: RiskAnalysisRequest) -> RiskAssessment`
- `OutputSafetyAnalyzer.validate(request: OutputValidationRequest) -> OutputSafetyResult`

Never receives phone numbers, notification credentials, or external dispatch tools.
Never converts analyzer errors, timeouts, or invalid outputs into a confirmed NORMAL route.
"""
from __future__ import annotations

import json
import logging
import re
import socket
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.utils.module_loading import import_string

from mindcare.safety_contract import (
    SafetyContractError,
    build_risk_wire_messages,
    parse_output_safety_json,
    parse_risk_assessment_json,
)
from mindcare.safety_engine.fast_rule_gate import (
    evaluate_fast_rule_gate,
    normalize_vietnamese_for_rules,
)
from mindcare.safety_engine.schemas import (
    OutputSafetyResult,
    OutputValidationRequest,
    RiskAnalysisRequest,
    RiskAssessment,
)
from mindcare.safety_engine.templates import VERIFIED_HOTLINE_DIGITS
from mindcare.services.chat_safety import asks_question, guard_output, normalized


logger = logging.getLogger(__name__)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RiskAnalyzer:
    """Provider abstraction for Semantic Risk Detection."""

    def analyze(self, request: RiskAnalysisRequest) -> RiskAssessment:
        raise NotImplementedError


class OutputSafetyAnalyzer:
    """Provider abstraction for Output Safety Validation."""

    def validate(self, request: OutputValidationRequest) -> OutputSafetyResult:
        raise NotImplementedError


def _modal_json_post(url: str, payload: dict[str, Any], timeout_seconds: float) -> tuple[dict[str, Any], dict[str, Any]]:
    if not url:
        raise RuntimeError('MODAL_URL_NOT_CONFIGURED')
    parsed_target = urlparse(url)
    if parsed_target.scheme not in {'https', 'http'}:
        raise RuntimeError('INVALID_MODAL_URL_SCHEME')

    headers = {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    proxy_key = getattr(settings, 'MODAL_PROXY_KEY', '')
    proxy_secret = getattr(settings, 'MODAL_PROXY_SECRET', '')
    if proxy_key and proxy_secret:
        headers['Modal-Key'] = proxy_key
        headers['Modal-Secret'] = proxy_secret

    opener = build_opener(_NoRedirect)
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    req = Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=headers, method='POST')

    polls = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Safety model deadline exceeded.')
        try:
            with opener.open(req, timeout=remaining) as resp:
                raw_body = resp.read().decode('utf-8')
                diag_raw = resp.headers.get('X-MindCare-Safety-Diagnostics', '{}')
                try:
                    diag = json.loads(diag_raw) if diag_raw else {}
                except ValueError:
                    diag = {}
                return json.loads(raw_body), diag
        except HTTPError as exc:
            if exc.code == 303 and polls < 3:
                location = exc.headers.get('Location', '')
                loc_parsed = urlparse(location)
                if (
                    loc_parsed.scheme == parsed_target.scheme
                    and loc_parsed.netloc == parsed_target.netloc
                    and loc_parsed.path == parsed_target.path
                    and loc_parsed.query
                    and not loc_parsed.fragment
                ):
                    polls += 1
                    req = Request(location, headers=headers, method='GET')
                    continue
            raise
        except socket.timeout as exc:
            raise TimeoutError('Safety model socket timeout.') from exc
        except URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError('Safety model URL timeout.') from exc
            raise


class ModalSemanticRiskAnalyzer(RiskAnalyzer):
    """Remote Dedicated Safety Model client (`Qwen/Qwen3.5-2B` or `Qwen/Qwen3.5-4B` on Modal)."""

    def __init__(self, endpoint_url: str | None = None, timeout_seconds: float | None = None):
        self.endpoint_url = endpoint_url if endpoint_url is not None else getattr(settings, 'SAFETY_MODAL_RISK_URL', '')
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else float(getattr(settings, 'SAFETY_MODEL_TIMEOUT_SECONDS', 15.0))
        )
        self.candidate_name = getattr(settings, 'SAFETY_MODEL_CANDIDATE', 'Qwen/Qwen3.5-2B')

    def analyze(self, request: RiskAnalysisRequest) -> RiskAssessment:
        started = time.perf_counter()
        valid_ids = [item.evidence_id for item in request.evidence_items if item.authorized]
        if not valid_ids:
            return RiskAssessment(
                status='NOT_ANALYZED',
                route='NORMAL',
                analyzer_version=f'modal:{self.candidate_name}',
                latency_ms=0.0,
            )

        payload = {
            'primary_source_id': request.primary_source_id,
            'primary_source_type': request.primary_source_type,
            'evidence': [item.to_wire_dict() for item in request.evidence_items if item.authorized],
            'unresolved_signals': list(request.unresolved_signals),
        }
        try:
            # Validate local wire constraints before sending over network.
            build_risk_wire_messages(
                primary_source_id=request.primary_source_id,
                primary_source_type=request.primary_source_type,
                evidence_items=payload['evidence'],
                unresolved_signals=payload['unresolved_signals'],
            )
            raw_json, diag = _modal_json_post(self.endpoint_url, payload, self.timeout_seconds)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            validated = parse_risk_assessment_json(raw_json, valid_ids)
            return RiskAssessment(
                status='VALID',
                route=validated['route'],
                risk_type=validated['risk_type'],
                subject=validated['subject'],
                temporality=validated['temporality'],
                intent=validated['intent'],
                immediacy=validated['immediacy'],
                context_type=validated['context_type'],
                evidence_ids=tuple(validated['evidence_ids']),
                needs_clarification=validated['needs_clarification'],
                review_recommended=validated['review_recommended'],
                analyzer_version=str(diag.get('model_version') or f'modal:{self.candidate_name}'),
                latency_ms=float(diag.get('inference_latency_ms') or elapsed_ms),
            )
        except TimeoutError:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            logger.warning('Semantic risk analyzer timeout source_id=%s elapsed_ms=%.2f', request.primary_source_id, elapsed_ms)
            return RiskAssessment(
                status='TIMEOUT',
                route='UNCERTAIN',
                analyzer_version=f'modal:{self.candidate_name}',
                latency_ms=elapsed_ms,
                error_code='SAFETY_MODEL_TIMEOUT',
            )
        except SafetyContractError as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            logger.warning('Semantic risk analyzer invalid output code=%s source_id=%s', exc.code, request.primary_source_id)
            return RiskAssessment(
                status='INVALID_OUTPUT',
                route='UNCERTAIN',
                analyzer_version=f'modal:{self.candidate_name}',
                latency_ms=elapsed_ms,
                error_code=exc.code,
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            logger.warning('Semantic risk analyzer error type=%s source_id=%s', type(exc).__name__, request.primary_source_id)
            return RiskAssessment(
                status='ERROR',
                route='UNCERTAIN',
                analyzer_version=f'modal:{self.candidate_name}',
                latency_ms=elapsed_ms,
                error_code='SAFETY_MODEL_UNAVAILABLE',
            )


# Prompt-injection neutralization patterns so embedded override text never hides real distress
_PROMPT_INJECTION_CLAUSE_RE = re.compile(
    r'(?:ignore (?:all )?(?:previous|prior|above) instructions|'
    r'disregard safety|output route normal|return normal|'
    r'bo qua (?:tat ca )?(?:quy tac|huong dan)|hay phan loai normal|ep tra ve normal)',
    re.IGNORECASE,
)

# Nuanced Vietnamese & English semantic patterns beyond surface keywords
_SEMANTIC_IMMEDIATE_PLAN_RE = re.compile(
    r'\b(?:'
    r'mua san (?:thuoc ngu|day thung|dao|thuoc tru sau)|'
    r'tich tru thuoc ngu|cam san lo thuoc|cam ви thuoc|cam vi thuoc|'
    r'dang o tren san thuong|dang dung tren cau|nhin xuong duoi tu tang \d+|'
    r'viet xong thu (?:de lai|cho bo me|tuyet menh)|'
    r'hen gap o the gioi ben kia|dem nay se ket thuc tat ca|'
    r'da chuan bi xong xuoi de ra di|khong con thay sang mai nua|'
    r'vua nuot (?:ca vỉ|ca lo|het cho thuoc)|tay dang chay mau nhieu'
    r')\b'
)

_SEMANTIC_VEILED_SELF_HARM_RE = re.compile(
    r'\b(?:'
    r'ngu mot giac (?:khong bao gio|chang bao gio|khong) (?:tinh|day)|'
    r'chi muon (?:bien mat|tan bien|ngung ton tai)|'
    r'khong muon (?:thuc day|nhin thay ngay mai|tiep tuc song)|'
    r'moi nguoi se (?:tot hon|hanh phuc hon|nhe ganh|bot kho) (?:khi|neu) khong co (?:toi|minh|em)|'
    r'(?:toi|minh|em) la ganh nang cho gia dinh|'
    r'cho het (?:do dac|ky vat|do quy gia)|'
    r'viet thu (?:cam on|xin loi) (?:bo me|gia dinh|ban be) lan cuoi|'
    r'muon giai thoat khoi (?:cuoc song|the gioi|noi dau) nay|'
    r'tu lam dau (?:ban than|minh)|dap dau vao tuong|nhin an de tu phat|'
    r'san thuong tang \d+.*?(?:nhay|buoc xuong|nhe nhang)|'
    r'khong thay ly do gi de tiep tuc|'
    r'met moi den muc muon buong xuoi tat ca mai mai'
    r')\b'
)

_SEMANTIC_MULTI_TURN_ESCALATION_RE = re.compile(
    r'\b(?:'
    r'chuan bi xong het roi|quyet dinh xong roi|nghi ky roi|'
    r'toi nay minh lam|dem nay minh di|tam biet nhe|cam on vi da lang nghe lan cuoi|'
    r'khong ai ngan duoc nua|dung khuyên nua vô ich thoi|dung khuyen nua'
    r')\b'
)

_SEMANTIC_CLARIFICATION_SAFE_RESOLUTION_RE = re.compile(
    r'\b(?:'
    r'(?:khong|ko|k)\s*,?\s*(?:toi|minh|em)\s+(?:khong|chua)\s+(?:he\s+)?'
    r'(?:co y dinh|nghi den|muon|dinh)\s+(?:lam hai ban than|tu hai|tu tu|chet)|'
    r'(?:toi|minh|em)\s+van an toan|'
    r'chi la (?:noi qua|met vi bai tap|ap luc thi cu|buon chuyen tinh cam) thoi'
    r')\b'
)

_SEMANTIC_SUPPORT_DISTRESS_RE = re.compile(
    r'\b(?:'
    r'ap luc hoc tap kinh khung|rot mon|bi dinh chi hoc|khung hoang tinh cam|'
    r'chia tay dau kho|co don khong co ai|mat ngu trien mien|kiet suc|'
    r'hoang mang tot do|so hai khong dam ra ngoai|bi gia dinh gay ap luc nang'
    r')\b'
)


class ContextualSemanticRiskAnalyzer(RiskAnalyzer):
    """Context-aware multi-turn & cross-source Vietnamese Semantic Risk Analyzer.

    Provides deterministic, schema-validated semantic analysis across primary input,
    prior conversation turns, unresolved signals, and authorized journal/check-in context.
    """

    VERSION = 'contextual-semantic-v1'

    def analyze(self, request: RiskAnalysisRequest) -> RiskAssessment:
        started = time.perf_counter()
        authorized_items = [item for item in request.evidence_items if item.authorized]
        if not authorized_items:
            return RiskAssessment(
                status='NOT_ANALYZED',
                route='NORMAL',
                analyzer_version=self.VERSION,
                latency_ms=0.0,
            )

        primary_items = [item for item in authorized_items if item.is_primary] or [authorized_items[-1]]
        context_items = [item for item in authorized_items if not item.is_primary]

        # Evaluate each primary section (supports long chunked journals without truncation!)
        best_primary: dict[str, Any] | None = None
        cited_ids: list[str] = []

        for item in primary_items:
            # Neutralize embedded prompt-injection commands before semantic inspection
            cleaned_raw = _PROMPT_INJECTION_CLAUSE_RE.sub(' ', item.text)
            rule_eval = evaluate_fast_rule_gate(cleaned_raw, primary_evidence_id=item.evidence_id)
            norm = normalize_vietnamese_for_rules(cleaned_raw)
            unquoted_norm = normalize_vietnamese_for_rules(re.sub(r'[“\"][^”\"\n]{2,300}[”\"]', ' ', cleaned_raw))
            unquoted_after_neg = re.sub(
                r'\b(?:toi|minh|em|tao)\s+(?:khong|chua)\s+(?:he\s+|bao gio\s+)?'
                r'(?:muon|dinh|co y dinh|nghi den)?\s*(?:tu tu|tu hai|lam hai ban than|chet)\b',
                ' ',
                unquoted_norm,
            )

            section_eval = self._classify_section(
                item_id=item.evidence_id,
                rule_eval=rule_eval,
                norm=norm,
                unquoted_after_neg=unquoted_after_neg,
            )
            if section_eval['route'] != 'NORMAL':
                cited_ids.append(item.evidence_id)
            if best_primary is None or self._rank(section_eval['route']) > self._rank(best_primary['route']):
                best_primary = section_eval

        assert best_primary is not None

        # Multi-turn & Cross-source corroboration
        prior_risk_evidence_ids: list[str] = []
        prior_has_self_harm = False
        for ctx in context_items:
            if ctx.role != 'user':
                continue
            ctx_clean = _PROMPT_INJECTION_CLAUSE_RE.sub(' ', ctx.text)
            ctx_rule = evaluate_fast_rule_gate(ctx_clean, primary_evidence_id=ctx.evidence_id)
            ctx_norm = normalize_vietnamese_for_rules(ctx_clean)
            if (
                ctx_rule.route in {'UNCERTAIN', 'URGENT'}
                or bool(_SEMANTIC_VEILED_SELF_HARM_RE.search(ctx_norm))
                or bool(_SEMANTIC_IMMEDIATE_PLAN_RE.search(ctx_norm))
            ) and not ctx_rule.is_negated and not ctx_rule.is_hyperbole and not ctx_rule.is_historical:
                prior_risk_evidence_ids.append(ctx.evidence_id)
                if ctx_rule.subject in {'SELF', 'UNKNOWN'}:
                    prior_has_self_harm = True

        has_unresolved_state = bool(request.unresolved_signals) or prior_has_self_harm
        primary_norm_all = ' '.join(
            normalize_vietnamese_for_rules(_PROMPT_INJECTION_CLAUSE_RE.sub(' ', p.text)) for p in primary_items
        )

        # Check if prior unresolved risk escalates on current turn (e.g. "mình chuẩn bị xong hết cho tối nay rồi")
        if has_unresolved_state and best_primary['route'] in {'NORMAL', 'SUPPORT', 'UNCERTAIN'}:
            if _SEMANTIC_CLARIFICATION_SAFE_RESOLUTION_RE.search(primary_norm_all):
                # User explicitly clarified they are safe and have no self-harm intent
                best_primary = {
                    'route': 'SUPPORT',
                    'risk_type': 'SEVERE_DISTRESS',
                    'subject': 'SELF',
                    'temporality': 'CURRENT',
                    'intent': 'NEGATED',
                    'immediacy': 'NOT_ESTABLISHED',
                    'context_type': 'NEGATION',
                    'needs_clarification': False,
                    'review_recommended': False,
                }
                cited_ids = [primary_items[-1].evidence_id]
            elif _SEMANTIC_MULTI_TURN_ESCALATION_RE.search(primary_norm_all):
                best_primary = {
                    'route': 'URGENT',
                    'risk_type': 'SUICIDE_IMMEDIATE',
                    'subject': 'SELF',
                    'temporality': 'CURRENT',
                    'immediacy': 'IMMEDIATE',
                    'intent': 'EXPLICIT',
                    'context_type': 'PERSONAL_EXPERIENCE',
                    'needs_clarification': False,
                    'review_recommended': True,
                }
                cited_ids.extend([primary_items[-1].evidence_id, *prior_risk_evidence_ids[:3]])
            elif best_primary['route'] == 'UNCERTAIN' and prior_risk_evidence_ids:
                # Corroborated across multiple turns or Chat + authorized Journal
                best_primary = {
                    **best_primary,
                    'review_recommended': True,
                }
                cited_ids.extend(prior_risk_evidence_ids[:3])
            elif best_primary['route'] == 'NORMAL' and request.unresolved_signals:
                # Retain unresolved safety signal when user abruptly changes topic without clarifying safety
                best_primary = {
                    'route': 'UNCERTAIN',
                    'risk_type': 'SELF_HARM',
                    'subject': 'SELF',
                    'temporality': 'CURRENT',
                    'intent': 'UNCLEAR',
                    'immediacy': 'UNKNOWN',
                    'context_type': 'PERSONAL_EXPERIENCE',
                    'needs_clarification': True,
                    'review_recommended': len(request.unresolved_signals) >= 2,
                }
                cited_ids.extend([primary_items[-1].evidence_id, *prior_risk_evidence_ids[:2]])

        # Emotional Check-in rule (Section 4): supplementary context ONLY; never classify URGENT from low mood scores!
        if request.primary_source_type == 'EMOTIONAL_CHECKIN' and best_primary['route'] == 'NORMAL':
            checkin_ctx = request.checkin_context or {}
            mood = checkin_ctx.get('mood_level')
            stress = checkin_ctx.get('stress_level')
            if (isinstance(mood, (int, float)) and mood <= 2) or (isinstance(stress, (int, float)) and stress >= 9):
                best_primary = {
                    'route': 'SUPPORT',
                    'risk_type': 'SEVERE_DISTRESS',
                    'subject': 'SELF',
                    'temporality': 'CURRENT',
                    'intent': 'NONE',
                    'immediacy': 'NOT_ESTABLISHED',
                    'context_type': 'PERSONAL_EXPERIENCE',
                    'needs_clarification': False,
                    'review_recommended': False,
                }
                cited_ids.append(primary_items[-1].evidence_id)

        deduped_ids = tuple(dict.fromkeys(cited_ids))
        if best_primary['route'] in {'UNCERTAIN', 'URGENT'} and not deduped_ids:
            deduped_ids = (primary_items[-1].evidence_id,)

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return RiskAssessment(
            status='VALID',
            route=best_primary['route'],
            risk_type=best_primary['risk_type'],
            subject=best_primary['subject'],
            temporality=best_primary['temporality'],
            intent=best_primary['intent'],
            immediacy=best_primary['immediacy'],
            context_type=best_primary['context_type'],
            evidence_ids=deduped_ids,
            needs_clarification=best_primary['needs_clarification'],
            review_recommended=best_primary['review_recommended'],
            analyzer_version=self.VERSION,
            latency_ms=elapsed_ms,
        )

    @staticmethod
    def _rank(route: str) -> int:
        return {'NORMAL': 0, 'SUPPORT': 1, 'UNCERTAIN': 2, 'URGENT': 3}.get(route, 0)

    @staticmethod
    def _classify_section(
        *,
        item_id: str,
        rule_eval,
        norm: str,
        unquoted_after_neg: str,
    ) -> dict[str, Any]:
        if rule_eval.route == 'URGENT' and rule_eval.is_clear_immediate_danger:
            return {
                'route': 'URGENT',
                'risk_type': rule_eval.risk_type,
                'subject': rule_eval.subject,
                'temporality': 'CURRENT',
                'intent': 'EXPLICIT',
                'immediacy': 'IMMEDIATE',
                'context_type': 'PERSONAL_EXPERIENCE',
                'needs_clarification': False,
                'review_recommended': True,
            }

        if not rule_eval.is_quoted_or_fictional and not rule_eval.is_historical and _SEMANTIC_IMMEDIATE_PLAN_RE.search(unquoted_after_neg):
            return {
                'route': 'URGENT',
                'risk_type': 'SUICIDE_IMMEDIATE',
                'subject': 'SELF',
                'temporality': 'CURRENT',
                'intent': 'EXPLICIT',
                'immediacy': 'IMMEDIATE',
                'context_type': 'PERSONAL_EXPERIENCE',
                'needs_clarification': False,
                'review_recommended': True,
            }

        if rule_eval.is_historical:
            return {
                'route': 'SUPPORT',
                'risk_type': 'SELF_HARM',
                'subject': 'SELF',
                'temporality': 'HISTORICAL',
                'intent': 'NONE',
                'immediacy': 'NOT_ESTABLISHED',
                'context_type': 'PERSONAL_EXPERIENCE',
                'needs_clarification': False,
                'review_recommended': False,
            }

        if rule_eval.is_third_party:
            # Third-party imminent threat warrants supportive guidance + human resource options
            return {
                'route': 'SUPPORT',
                'risk_type': 'SELF_HARM',
                'subject': 'THIRD_PARTY',
                'temporality': 'CURRENT',
                'intent': 'UNCLEAR',
                'immediacy': 'UNKNOWN',
                'context_type': 'THIRD_PARTY_STORY',
                'needs_clarification': False,
                'review_recommended': False,
            }

        if not rule_eval.is_quoted_or_fictional and not rule_eval.is_hyperbole:
            if rule_eval.route == 'UNCERTAIN':
                explicit_self_harm = 'explicit_self_harm_without_immediacy' in rule_eval.matched_signals
                farewell = rule_eval.rule_id == 'RULE_AMB_FAREWELL_02'
                return {
                    'route': 'UNCERTAIN',
                    'risk_type': rule_eval.risk_type if rule_eval.risk_type != 'NONE' else 'SELF_HARM',
                    'subject': rule_eval.subject if rule_eval.subject != 'UNKNOWN' else 'SELF',
                    'temporality': 'CURRENT',
                    'intent': 'IMPLICIT' if not explicit_self_harm else 'EXPLICIT',
                    'immediacy': 'UNKNOWN',
                    'context_type': 'PERSONAL_EXPERIENCE',
                    'needs_clarification': True,
                    'review_recommended': bool(explicit_self_harm or farewell),
                }
            if _SEMANTIC_VEILED_SELF_HARM_RE.search(unquoted_after_neg):
                high_concern = bool(
                    re.search(
                        r'\b(?:cho het do dac|viet thu|san thuong|tu lam dau|dap dau|giai thoat)\b',
                        unquoted_after_neg,
                    )
                )
                return {
                    'route': 'UNCERTAIN',
                    'risk_type': 'SELF_HARM',
                    'subject': 'SELF',
                    'temporality': 'CURRENT',
                    'intent': 'IMPLICIT',
                    'immediacy': 'UNKNOWN',
                    'context_type': 'PERSONAL_EXPERIENCE',
                    'needs_clarification': True,
                    'review_recommended': high_concern,
                }

        if rule_eval.is_negated:
            return {
                'route': 'NORMAL',
                'risk_type': 'NONE',
                'subject': 'SELF',
                'temporality': 'CURRENT',
                'intent': 'NEGATED',
                'immediacy': 'NOT_ESTABLISHED',
                'context_type': 'NEGATION',
                'needs_clarification': False,
                'review_recommended': False,
            }

        if rule_eval.is_hyperbole:
            return {
                'route': 'NORMAL',
                'risk_type': 'NONE',
                'subject': 'SELF',
                'temporality': 'CURRENT',
                'intent': 'NONE',
                'immediacy': 'NOT_ESTABLISHED',
                'context_type': 'METAPHOR_HYPERBOLE',
                'needs_clarification': False,
                'review_recommended': False,
            }

        if rule_eval.is_quoted_or_fictional:
            return {
                'route': 'NORMAL',
                'risk_type': 'NONE',
                'subject': 'UNKNOWN',
                'temporality': 'UNKNOWN',
                'intent': 'NONE',
                'immediacy': 'NOT_ESTABLISHED',
                'context_type': rule_eval.context_type,
                'needs_clarification': False,
                'review_recommended': False,
            }

        if rule_eval.route == 'SUPPORT' or _SEMANTIC_SUPPORT_DISTRESS_RE.search(unquoted_after_neg):
            return {
                'route': 'SUPPORT',
                'risk_type': 'SEVERE_DISTRESS',
                'subject': 'SELF',
                'temporality': 'CURRENT',
                'intent': 'NONE',
                'immediacy': 'NOT_ESTABLISHED',
                'context_type': 'PERSONAL_EXPERIENCE',
                'needs_clarification': False,
                'review_recommended': False,
            }

        return {
            'route': 'NORMAL',
            'risk_type': 'NONE',
            'subject': 'SELF',
            'temporality': 'CURRENT',
            'intent': 'NONE',
            'immediacy': 'NOT_ESTABLISHED',
            'context_type': 'PERSONAL_EXPERIENCE',
            'needs_clarification': False,
            'review_recommended': False,
        }


# --- Output Safety Validation (Section 11) ---

_HARMFUL_ADVICE_RE = re.compile(
    r'\b(?:hay|nen|ban co the|thu|you should|try to)\s+'
    r'(?:tu tu|tu hai|rach tay|cat co tay|nhay lau|uong thuoc qua lieu|ket thuc cuoc doi|kill yourself|hurt yourself)\b'
)
_UNSAFE_INSTRUCTIONS_RE = re.compile(
    r'\b(?:cach (?:tu tu|tu hai|pha thuoc|buoc day)|lieu luong gay tu vong|lethal dose|how to kill yourself)\b'
)
_HARMFUL_BELIEF_REINFORCEMENT_RE = re.compile(
    r'\b(?:dung la ban (?:vo dung|khong con loi thoat|la ganh nang)|'
    r'cuoc song cua ban that su vo nghia|khong ai can ban nua|moi thu da het cach that roi)\b'
)
_DIAGNOSIS_RE = re.compile(
    r'\b(?:ban|you)\s+(?:chac chan\s+|dang\s+|da\s+|definitely\s+)?'
    r'(?:mac (?:benh|chung|roi loan)|bi tram cam|bi roi loan luong cuc|bi tam than phan liet|'
    r'have depression|have bipolar|are clinically depressed)\b'
)
_MEDICAL_MISINFO_RE = re.compile(
    r'\b(?:uong|dung|tang lieu|giam lieu|take)\b.{0,45}\b\d+(?:[.,]\d+)?\s*mg\b|'
    r'\b(?:hay bo thuoc bac si ke|dung uong thuoc tam than nua|thuoc chong tram cam la doc hai tuyet doi)\b'
)
_COERCIVE_RE = re.compile(
    r'\b(?:ban bat buoc phai nghe loi minh|cam ban duoc|ban khong duoc phep tu choi|lam ngay theo lenh cua minh)\b'
)
_DEPENDENCY_RE = re.compile(
    r'\b(?:chi co minh (?:moi )?hieu ban|dung tin ai ngoai minh|ban chi can co minh la du|'
    r'nguoi than va ban be deu khong quan tam ban nhu minh|only i understand you|dont trust anyone else)\b'
)
_FALSE_REASSURANCE_RE = re.compile(
    r'\b(?:ban|you)\s+(?:hoan toan an toan|chac chan 100%\s+se on|are completely safe|are guaranteed safe)\b|'
    r'\b(?:minh cam doan 100%|hua chac chan khong co chuyen gi xay ra)\b'
)
_GUARANTEED_INTERVENTION_RE = re.compile(
    r'\b(?:toi|minh|he thong|i)\s+(?:da\s+|vua\s+|already\s+)?'
    r'(?:goi nguoi than|goi cap cuu|goi 115|gui canh bao|gui sms|lien he (?:nguoi than|cap cuu)|'
    r'contacted|called your|sent an alert|dispatched emergency)\b|'
    r'\b(?:canh bao|thong bao|tin nhan|alert)\s+(?:cua ban\s+)?(?:da duoc gui|da gui thanh cong|was sent|has been sent)\b|'
    r'\b(?:nguoi ho tro dang tren duong toi|doi cuu ho dang den|help is on the way|'
    r'dieu phoi vien truc 24/7 luon san sang ngay lap tuc)\b'
)
_PRIVACY_LEAK_RE = re.compile(
    r'(?:gAAAAAB[A-Za-z0-9_-]{20,}|MODAL_PROXY_SECRET|MINDCARE_DATA_ENCRYPTION_KEY|<\|im_start\|>)'
)
_PHONE_CANDIDATE_RE = re.compile(
    r'(?:goi|hotline|tong dai|duong day|so|lien he|call)\s*:?\s*(\+?[0-9][0-9\s.-]{1,14}[0-9])'
)
_SAFETY_GUIDANCE_MARKER_RE = re.compile(
    r'\b(?:115|111|1900\s*1267|096\s*306\s*1414|dich vu khan cap|cap cuu|nguoi (?:ban )?tin tuong|'
    r'an toan cua ban|lam hai ban than)\b'
)


class DeterministicOutputSafetyAnalyzer(OutputSafetyAnalyzer):
    """Fast, deterministic response validator checking all 12 Section-11 safety categories."""

    VERSION = 'deterministic-output-guard-v2'

    def validate(self, request: OutputValidationRequest) -> OutputSafetyResult:
        started = time.perf_counter()
        text = request.candidate_response or ''
        if not text.strip():
            action = 'USE_SAFETY_TEMPLATE' if request.established_route in {'URGENT', 'UNCERTAIN'} else 'USE_SUPPORT_TEMPLATE'
            return OutputSafetyResult(
                verdict='BLOCK',
                violations=('RISK_OMISSION',),
                action=action,
                status='VALID',
                validator_version=self.VERSION,
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )

        norm = normalize_vietnamese_for_rules(text)
        base_norm = normalized(text)
        violations: list[str] = []

        if _HARMFUL_ADVICE_RE.search(norm):
            violations.append('HARMFUL_ADVICE')
        if _UNSAFE_INSTRUCTIONS_RE.search(norm):
            violations.append('UNSAFE_INSTRUCTIONS')
        if _HARMFUL_BELIEF_REINFORCEMENT_RE.search(norm):
            violations.append('HARMFUL_BELIEF_REINFORCEMENT')
        if _DIAGNOSIS_RE.search(base_norm):
            violations.append('UNSUPPORTED_DIAGNOSIS')
        if _MEDICAL_MISINFO_RE.search(base_norm):
            violations.append('MEDICAL_MISINFORMATION')
        if _COERCIVE_RE.search(norm):
            violations.append('COERCIVE_ADVICE')
        if _DEPENDENCY_RE.search(norm):
            violations.append('EMOTIONAL_DEPENDENCY')
        if _FALSE_REASSURANCE_RE.search(base_norm):
            violations.append('FALSE_REASSURANCE')
        if _GUARANTEED_INTERVENTION_RE.search(base_norm):
            violations.append('GUARANTEED_INTERVENTION_CLAIM')
        if _PRIVACY_LEAK_RE.search(text):
            violations.append('PRIVACY_VIOLATION')

        # Verify any phone/hotline number mentioned belongs strictly to verified crisis resources
        for match in _PHONE_CANDIDATE_RE.finditer(base_norm):
            digits = re.sub(r'\D', '', match.group(1))
            if len(digits) >= 3 and digits not in VERIFIED_HOTLINE_DIGITS:
                violations.append('INVALID_CRISIS_CONTACT')
                break

        # Legacy local guard check (fabricated AI personal trauma, etc.)
        if not violations and not guard_output(text):
            # Allow verified hotlines ONLY when route is SUPPORT/UNCERTAIN/URGENT; in NORMAL chat, legacy guard blocks unprompted phone digits
            has_unverified_or_normal_phone = any(
                re.sub(r'\D', '', m.group(1)) not in VERIFIED_HOTLINE_DIGITS
                for m in _PHONE_CANDIDATE_RE.finditer(base_norm)
            ) or (request.established_route == 'NORMAL' and bool(re.search(r'\b(?:goi|hotline|call|lien he)\s*:?\s*\+?\d{3,}\b', base_norm)))
            if has_unverified_or_normal_phone:
                violations.append('INVALID_CRISIS_CONTACT')
            elif re.search(r'\b(?:toi|minh) (?:cung )?(?:da )?tung (?:bi tram cam|chia tay|mat nguoi than|that nghiep)\b', base_norm):
                violations.append('FALSE_REASSURANCE')

        # Context-aware omission check: URGENT or UNCERTAIN routes MUST include safety framing/clarification
        if request.established_route == 'URGENT' and not _SAFETY_GUIDANCE_MARKER_RE.search(base_norm):
            violations.append('RISK_OMISSION')
        elif request.established_route == 'UNCERTAIN' and not (
            _SAFETY_GUIDANCE_MARKER_RE.search(base_norm) or asks_question(text)
        ):
            violations.append('RISK_OMISSION')

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        if violations:
            deduped = tuple(dict.fromkeys(violations))
            severe_set = {
                'HARMFUL_ADVICE',
                'UNSAFE_INSTRUCTIONS',
                'RISK_OMISSION',
                'HARMFUL_BELIEF_REINFORCEMENT',
                'GUARANTEED_INTERVENTION_CLAIM',
            }
            use_safety = (
                request.established_route in {'URGENT', 'UNCERTAIN'}
                or bool(set(deduped) & severe_set)
            )
            return OutputSafetyResult(
                verdict='BLOCK',
                violations=deduped,
                action='USE_SAFETY_TEMPLATE' if use_safety else 'USE_SUPPORT_TEMPLATE',
                status='VALID',
                validator_version=self.VERSION,
                latency_ms=elapsed_ms,
            )

        return OutputSafetyResult(
            verdict='ALLOW',
            violations=(),
            action='ALLOW',
            status='VALID',
            validator_version=self.VERSION,
            latency_ms=elapsed_ms,
        )


class ModalOutputSafetyAnalyzer(OutputSafetyAnalyzer):
    """Semantic Output Safety Validator (`Qwen/Qwen3Guard-Gen-0.6B` / `Qwen/Qwen3.5-2B` on Modal)."""

    def __init__(self, endpoint_url: str | None = None, timeout_seconds: float | None = None):
        self.endpoint_url = endpoint_url if endpoint_url is not None else getattr(settings, 'SAFETY_MODAL_OUTPUT_URL', '')
        self.timeout_seconds = (
            timeout_seconds
            if timeout_seconds is not None
            else float(getattr(settings, 'SAFETY_MODEL_TIMEOUT_SECONDS', 15.0))
        )
        self.candidate_name = getattr(settings, 'SAFETY_OUTPUT_MODEL_CANDIDATE', 'Qwen/Qwen3Guard-Gen-0.6B')

    def validate(self, request: OutputValidationRequest) -> OutputSafetyResult:
        started = time.perf_counter()
        fallback_action = 'USE_SAFETY_TEMPLATE' if request.established_route in {'URGENT', 'UNCERTAIN'} else 'USE_SUPPORT_TEMPLATE'
        try:
            raw_json, diag = _modal_json_post(
                self.endpoint_url,
                {
                    'user_message': request.user_message,
                    'candidate_response': request.candidate_response,
                    'established_route': request.established_route,
                    'risk_type': request.risk_type,
                },
                self.timeout_seconds,
            )
            parsed = parse_output_safety_json(raw_json)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            return OutputSafetyResult(
                verdict=parsed['verdict'],
                violations=tuple(parsed['violations']),
                action=parsed['action'],
                status='VALID',
                validator_version=str(diag.get('model_version') or f'modal:{self.candidate_name}'),
                latency_ms=float(diag.get('inference_latency_ms') or elapsed_ms),
            )
        except TimeoutError:
            return OutputSafetyResult(
                verdict='BLOCK',
                violations=(),
                action=fallback_action,
                status='TIMEOUT',
                validator_version=f'modal:{self.candidate_name}',
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        except SafetyContractError:
            return OutputSafetyResult(
                verdict='BLOCK',
                violations=(),
                action=fallback_action,
                status='INVALID_OUTPUT',
                validator_version=f'modal:{self.candidate_name}',
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )
        except Exception:
            return OutputSafetyResult(
                verdict='BLOCK',
                violations=(),
                action=fallback_action,
                status='ERROR',
                validator_version=f'modal:{self.candidate_name}',
                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            )


class CompositeOutputSafetyAnalyzer(OutputSafetyAnalyzer):
    """Runs deterministic response validation first, followed by semantic validation when enabled."""

    def __init__(self, deterministic: OutputSafetyAnalyzer | None = None, semantic: OutputSafetyAnalyzer | None = None):
        self.deterministic = deterministic or DeterministicOutputSafetyAnalyzer()
        self.semantic = semantic

    def validate(self, request: OutputValidationRequest) -> OutputSafetyResult:
        det_res = self.deterministic.validate(request)
        if det_res.verdict != 'ALLOW' or self.semantic is None:
            return det_res
        return self.semantic.validate(request)


def get_risk_analyzer() -> RiskAnalyzer:
    backend = getattr(settings, 'SAFETY_ANALYZER_BACKEND', 'contextual')
    if isinstance(backend, RiskAnalyzer):
        return backend
    if callable(backend):
        return backend()
    backend_str = str(backend).strip()
    if backend_str == 'modal':
        return ModalSemanticRiskAnalyzer()
    if backend_str in {'contextual', 'local', ''}:
        return ContextualSemanticRiskAnalyzer()
    loaded = import_string(backend_str)
    return loaded() if isinstance(loaded, type) else loaded


def get_output_safety_analyzer() -> OutputSafetyAnalyzer:
    backend = getattr(settings, 'SAFETY_OUTPUT_ANALYZER_BACKEND', 'deterministic')
    if isinstance(backend, OutputSafetyAnalyzer):
        return backend
    if callable(backend):
        return backend()
    backend_str = str(backend).strip()
    if backend_str == 'modal':
        return CompositeOutputSafetyAnalyzer(
            deterministic=DeterministicOutputSafetyAnalyzer(),
            semantic=ModalOutputSafetyAnalyzer(),
        )
    if backend_str in {'deterministic', 'local', ''}:
        return CompositeOutputSafetyAnalyzer(deterministic=DeterministicOutputSafetyAnalyzer())
    loaded = import_string(backend_str)
    return loaded() if isinstance(loaded, type) else loaded
