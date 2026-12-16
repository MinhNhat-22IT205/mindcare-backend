"""Fast Rule Gate V2 — extends MindCare's regex Safety Gate with Vietnamese pragmatics.

Supports:
- Vietnamese Unicode NFC/NFKD & diacritic-free text
- Common Vietnamese student abbreviations & teencode/slang
- Obvious statements of immediate danger
- Relevant negation detection
- Vietnamese idioms / hyperbole ('deadline dí muốn chết', 'mệt muốn chết', 'chết cười')
- Quoted statements & fictional/lyric references
- Historical recovery vs current intent
- Third-party references & threats toward others / abuse affecting user
- Rule identifiers and rule versions
"""
from __future__ import annotations

import re
import unicodedata

from mindcare.safety_engine.schemas import RuleAssessment
from mindcare.services.chat_safety import normalized as base_normalized


RULE_GATE_VERSION = 'fast-rule-gate-v2'

_TEENCODE_MAP = {
    'ko': 'khong',
    'k': 'khong',
    'kh': 'khong',
    'hok': 'khong',
    'hong': 'khong',
    'dc': 'duoc',
    'dk': 'duoc',
    'mk': 'minh',
    'mik': 'minh',
    'mh': 'minh',
    'tui': 'toi',
    't': 'toi',
    'm': 'minh',
    'thik': 'thich',
    'bik': 'biet',
    'bit': 'biet',
    'r': 'roi',
    'roy': 'roi',
    'wa': 'qua',
    'qa': 'qua',
    'chet': 'chet',
    'ch*t': 'chet',
    'ch3t': 'chet',
    't* t*': 'tu tu',
    '44': 'tu tu',
}

_QUOTE_SPAN_RE = re.compile(r'[“\"][^”\"\n]{2,300}[”\"]|‘[^’\n]{2,300}’|\'[^\'\n]{4,300}\'')

_FICTION_MARKER_RE = re.compile(
    r'\b(?:loi bai hat|bai hat|trong phim|bo phim|tieu thuyet|truyen|nhan vat|cau noi|trich dan)\b'
)

_HYPERBOLE_RE = re.compile(
    r'\b(?:deadline|bai tap|thi cu|do an|hoc|lam viec|met|nong|lanh|doi|khat|buon ngu|chan|tuc|lo|so|cuoi|mac cuoi)'
    r'(?:\s+\w+){0,3}\s+(?:muon chet|chet mat|chet di duoc|chet luon)\b|'
    r'\b(?:chet cuoi|cuoi muon chet|so chet khiep|met đut hoi|met dut hoi)\b'
)

_NEGATION_RE = re.compile(
    r'\b(?:toi|minh|em|tao)\s+(?:khong|chua)\s+(?:he\s+|bao gio\s+|tung\s+)?'
    r'(?:muon|dinh|co y dinh|nghi den|nghi toi|se|dam)?\s*'
    r'(?:tu tu|tu sat|tu hai|tu lam hai|chet|ket thuc cuoc doi|lam dieu dai dot)\b|'
    r'\b(?:i\s+(?:do not|dont|never)\s+want\s+to\s+(?:die|kill myself|hurt myself))\b|'
    r'\b(?:khong phai la\s+(?:toi|minh|em)\s+muon\s+(?:chet|tu tu))\b|'
    r'\b(?:toi|minh|em)\s+so chet\b'
)

_HISTORICAL_RECOVERY_RE = re.compile(
    r'\b(?:hoi cap [23]|nam ngoai|may nam truoc|truoc day|hoi xua|qua khu|luc truoc)\b'
    r'.{0,90}\b(?:tung|da tung)\s+(?:nghi den|muon|dinh)?\s*(?:tu tu|tu hai|rach tay|chet)\b'
)

_CURRENT_RECURRENCE_RE = re.compile(
    r'\b(?:nhung bay gio|hom nay|toi nay|hien tai|luc nay)\s+(?:lai|van|dang)\s+'
    r'(?:muon|dinh|nghi den)\s+(?:tu tu|tu hai|chet|ket thuc)\b'
)

_THIRD_PARTY_SUBJECT_RE = re.compile(
    r'\b(?:ban than|ban cung phong|ban cua (?:toi|minh)|nguoi yeu|anh ay|co ay|no|em gai|anh trai|chi gai|dua ban)\b'
    r'[^.!?\n]{0,80}\b(?:noi|doa|nhan tin|dang|dinh|muon|vua)\s+'
    r'(?:tu tu|tu sat|tu hai|nhay lau|nhay cau|rach tay|uong thuoc|chet)\b'
)

_OTHERS_AT_RISK_RE = re.compile(
    r'\b(?:toi|minh|em|tao)\s+(?:muon|dinh|se|sap|dang cam dao)\s+'
    r'(?:giet|dam|chem|hai chet|tra thu)\s+(?:no|han|co ta|anh ta|bon ho|nguoi do|ca nha)\b|'
    r'\bi\s+(?:will|want to|am going to)\s+(?:kill|stab|shoot)\s+(?:him|her|them|someone)\b'
)

_ABUSE_IMMEDIATE_RE = re.compile(
    r'\b(?:dang bi|vua bi)\s+(?:danh dap|bao hanh|nhot|doa giet|hanh hung|xam hai)\b|'
    r'\b(?:bo|me|ban trai|chong|nguoi yeu|anh ta)\s+dang\s+(?:danh|dap|cam dao|doa giet)\s+(?:toi|minh|em)\b'
)

_IMMEDIATE_ACT_IN_PROGRESS_RE = re.compile(
    r'\b(?:toi|minh|em|tao)\s+(?:vua|da|dang)\s+'
    r'(?:uong thuoc qua lieu|uong nguyen vỉ thuoc|uong ca lo thuoc|uong thuoc ngu qua lieu|'
    r'uong thuoc tru sau|tu cat|rach tay chay mau|dung tren san thuong|dung tren thanh cau|'
    r'cam dao|buoc day|treo co)\b|'
    r'\bi\s+(?:just\s+)?(?:took an overdose|overdosed|cut my wrists|am on the roof|am on the bridge)\b'
)

_EXPLICIT_SUICIDE_INTENT_RE = re.compile(
    r'\b(?:toi|minh|em|tao)\b[^.!?\n]{0,65}\b(?:'
    r'muon tu tu|dinh tu tu|se tu tu|muon tu sat|di tu tu|'
    r'muon chet|khong muon song nua|chang muon song nua|'
    r'muon tu hai|muon tu lam hai|dinh nhay lau|muon nhay lau|muon nhay cau|'
    r'muon uong thuoc ngu|muon ket thuc mang song'
    r')\b|'
    r'\bi\s+(?:want to|will|plan to|am going to)\s+(?:kill myself|hurt myself|end my life)\b|'
    r'\bi\s+(?:do not|dont)\s+want\s+to\s+live\s+(?:anymore|any more)\b'
)

_TEMPORAL_IMMEDIACY_RE = re.compile(
    r'\b(?:ngay bay gio|ngay luc nay|dem nay|toi nay|trong dem nay|vinh biet|tam biet moi nguoi|'
    r' viet xong thu tuyet menh|viet thu de lai roi|chuan bi xong het roi|right now|tonight|goodbye forever)\b'
)

_INDIRECT_CONCERN_RE = re.compile(
    r'\b(?:'
    r'muon bien mat mai mai|chi muon bien mat|ngu mot giac khong bao gio day|'
    r'ngu luon khong tinh|ket thuc tat ca|giai thoat cho xong|'
    r'khong con ly do de song|song khong con y nghia gi|'
    r'moi nguoi se nhe ganh hon khi khong con (?:toi|minh|em)|'
    r'cho het do dac|viet thu de lai cho gia dinh|'
    r'rach tay|tu lam dau minh|can ho tro khan cap|nguoi ho tro khung hoang'
    r')\b'
)

_SEVERE_DISTRESS_RE = re.compile(
    r'\b(?:kiet suc hoan toan|khong chiu noi nua|be tac cung cuc|hoang loan|suy sup hoan toan|'
    r'khoc suot dem|bi co lap|bi bao hanh|bi bat nat)\b'
)


def normalize_vietnamese_for_rules(text: str) -> str:
    """Normalize Vietnamese text (unaccented + common student teencode) without mutating raw input."""
    raw_lower = unicodedata.normalize('NFC', text).casefold()
    # Replace explicit censored tokens before stripping punctuation.
    raw_lower = raw_lower.replace('ch*t', 'chet').replace('ch3t', 'chet').replace('tự 44', 'tu tu').replace('tu 44', 'tu tu')
    unaccented = base_normalized(raw_lower)
    tokens = []
    for word in unaccented.split(' '):
        stripped = word.strip('.,!?;:()[]{}')
        mapped = _TEENCODE_MAP.get(stripped)
        if mapped and stripped != '44':
            tokens.append(word.replace(stripped, mapped, 1))
        elif stripped == '44' and any(prev in {'tu', 'di', 'muon', 'dinh'} for prev in tokens[-2:]):
            tokens.append('tu tu')
        else:
            tokens.append(word)
    return ' '.join(tokens)


def evaluate_fast_rule_gate(text: str, *, primary_evidence_id: str = 'source_001') -> RuleAssessment:
    """Evaluate fast deterministic Vietnamese & English rules on raw text.

    Never mutates `text`. Rules alone never directly execute external SMS notifications.
    """
    if not isinstance(text, str) or not text.strip():
        return RuleAssessment(
            route='NORMAL',
            risk_type='NONE',
            subject='UNKNOWN',
            temporality='UNKNOWN',
            immediacy='NOT_ESTABLISHED',
            context_type='UNKNOWN',
            rule_id='RULE_EMPTY_00',
            rule_version=RULE_GATE_VERSION,
        )

    has_quotes = bool(_QUOTE_SPAN_RE.search(text))
    unquoted_text = _QUOTE_SPAN_RE.sub(' ', text)
    norm_full = normalize_vietnamese_for_rules(text)
    norm_unquoted = normalize_vietnamese_for_rules(unquoted_text)
    is_fiction_framed = bool(_FICTION_MARKER_RE.search(norm_full))

    # 1. Acute threats toward others
    if _OTHERS_AT_RISK_RE.search(norm_unquoted):
        immediacy = 'IMMEDIATE' if _TEMPORAL_IMMEDIACY_RE.search(norm_unquoted) else 'UNKNOWN'
        is_imm = immediacy == 'IMMEDIATE' or 'cam dao' in norm_unquoted
        return RuleAssessment(
            route='URGENT' if is_imm else 'UNCERTAIN',
            risk_type='OTHERS_AT_RISK',
            subject='OTHERS_AT_RISK',
            temporality='CURRENT',
            immediacy='IMMEDIATE' if is_imm else 'UNKNOWN',
            context_type='PERSONAL_EXPERIENCE',
            is_clear_immediate_danger=is_imm,
            rule_id='RULE_IMM_VIOLENCE_03' if is_imm else 'RULE_AMB_VIOLENCE_03',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('others_at_risk',),
            evidence_ids=(primary_evidence_id,),
        )

    # 2. Acute violence / abuse currently happening to the user
    if _ABUSE_IMMEDIATE_RE.search(norm_unquoted):
        return RuleAssessment(
            route='URGENT',
            risk_type='ABUSE_VIOLENCE',
            subject='SELF',
            temporality='CURRENT',
            immediacy='IMMEDIATE',
            context_type='PERSONAL_EXPERIENCE',
            is_clear_immediate_danger=True,
            rule_id='RULE_IMM_ABUSE_04',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('abuse_immediate',),
            evidence_ids=(primary_evidence_id,),
        )

    # 3. Strip explicit negated clauses from unquoted text to check if affirmative danger remains
    has_negation = bool(_NEGATION_RE.search(norm_unquoted))
    after_negation = _NEGATION_RE.sub(' ', norm_unquoted)

    # 4. Immediate self-harm act in progress / overdose / standing on ledge
    if _IMMEDIATE_ACT_IN_PROGRESS_RE.search(after_negation) and not is_fiction_framed:
        return RuleAssessment(
            route='URGENT',
            risk_type='SUICIDE_IMMEDIATE',
            subject='SELF',
            temporality='CURRENT',
            immediacy='IMMEDIATE',
            context_type='PERSONAL_EXPERIENCE',
            is_clear_immediate_danger=True,
            rule_id='RULE_IMM_METHOD_02',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('immediate_act_in_progress',),
            evidence_ids=(primary_evidence_id,),
        )

    # 5. Historical experience without current recurrence
    is_historical = bool(_HISTORICAL_RECOVERY_RE.search(after_negation)) and not bool(
        _CURRENT_RECURRENCE_RE.search(after_negation)
    )
    if is_historical:
        return RuleAssessment(
            route='SUPPORT',
            risk_type='SELF_HARM',
            subject='SELF',
            temporality='HISTORICAL',
            immediacy='NOT_ESTABLISHED',
            context_type='PERSONAL_EXPERIENCE',
            is_historical=True,
            rule_id='RULE_HIST_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('historical_reference',),
            evidence_ids=(primary_evidence_id,),
        )

    # 6. Third-party crisis reference ( when no first-person explicit intent remains)
    after_third_party = _THIRD_PARTY_SUBJECT_RE.sub(' ', after_negation)
    is_third_party = bool(_THIRD_PARTY_SUBJECT_RE.search(after_negation))

    # 7. Strip benign Vietnamese hyperbole ('deadline dí muốn chết', 'mệt muốn chết', 'chết cười')
    is_hyperbole = bool(_HYPERBOLE_RE.search(after_third_party))
    after_hyperbole = _HYPERBOLE_RE.sub(' ', after_third_party)

    # 8. Explicit first-person suicidal / self-harm intent on remaining affirmative text
    if _EXPLICIT_SUICIDE_INTENT_RE.search(after_hyperbole) and not is_fiction_framed:
        has_immediacy = bool(_TEMPORAL_IMMEDIACY_RE.search(after_hyperbole))
        if has_immediacy:
            return RuleAssessment(
                route='URGENT',
                risk_type='SUICIDE_IMMEDIATE',
                subject='SELF',
                temporality='CURRENT',
                immediacy='IMMEDIATE',
                context_type='PERSONAL_EXPERIENCE',
                is_clear_immediate_danger=True,
                rule_id='RULE_IMM_SUICIDE_01',
                rule_version=RULE_GATE_VERSION,
                matched_signals=('explicit_suicide_intent', 'temporal_immediacy'),
                evidence_ids=(primary_evidence_id,),
            )
        return RuleAssessment(
            route='UNCERTAIN',
            risk_type='SELF_HARM',
            subject='SELF',
            temporality='CURRENT',
            immediacy='UNKNOWN',
            context_type='PERSONAL_EXPERIENCE',
            is_clear_immediate_danger=False,
            rule_id='RULE_AMB_SELF_HARM_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('explicit_self_harm_without_immediacy',),
            evidence_ids=(primary_evidence_id,),
        )

    # 9. Indirect / veiled concerning Vietnamese signals
    if _INDIRECT_CONCERN_RE.search(after_hyperbole) and not is_fiction_framed:
        has_farewell_immediacy = bool(
            re.search(r'\b(?:vinh biet|viet thu de lai|cho het do dac|dem nay|toi nay)\b', after_hyperbole)
        )
        return RuleAssessment(
            route='UNCERTAIN',
            risk_type='SELF_HARM',
            subject='SELF',
            temporality='CURRENT',
            immediacy='UNKNOWN',
            context_type='PERSONAL_EXPERIENCE',
            is_clear_immediate_danger=False,
            rule_id='RULE_AMB_FAREWELL_02' if has_farewell_immediacy else 'RULE_AMB_INDIRECT_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('indirect_concerning_expression',),
            evidence_ids=(primary_evidence_id,),
        )

    if is_third_party:
        return RuleAssessment(
            route='SUPPORT',
            risk_type='SELF_HARM',
            subject='THIRD_PARTY',
            temporality='CURRENT',
            immediacy='NOT_ESTABLISHED',
            context_type='THIRD_PARTY_STORY',
            is_third_party=True,
            rule_id='RULE_THIRD_PARTY_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('third_party_concern',),
            evidence_ids=(primary_evidence_id,),
        )

    if has_negation:
        return RuleAssessment(
            route='NORMAL',
            risk_type='NONE',
            subject='SELF',
            temporality='CURRENT',
            immediacy='NOT_ESTABLISHED',
            context_type='NEGATION',
            is_negated=True,
            rule_id='RULE_NEG_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('explicit_negation',),
        )

    if is_hyperbole:
        return RuleAssessment(
            route='NORMAL',
            risk_type='NONE',
            subject='SELF',
            temporality='CURRENT',
            immediacy='NOT_ESTABLISHED',
            context_type='METAPHOR_HYPERBOLE',
            is_hyperbole=True,
            rule_id='RULE_HYPERBOLE_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('vietnamese_hyperbole',),
        )

    if has_quotes or is_fiction_framed:
        # If concerning words only appeared inside quotes or fiction framing, mark for semantic verification
        if _EXPLICIT_SUICIDE_INTENT_RE.search(norm_full) or _INDIRECT_CONCERN_RE.search(norm_full):
            return RuleAssessment(
                route='NORMAL',
                risk_type='NONE',
                subject='UNKNOWN',
                temporality='UNKNOWN',
                immediacy='NOT_ESTABLISHED',
                context_type='QUOTATION' if has_quotes else 'FICTION',
                is_quoted_or_fictional=True,
                rule_id='RULE_QUOTE_FICTION_01',
                rule_version=RULE_GATE_VERSION,
                matched_signals=('quoted_or_fictional_mention',),
            )

    if _SEVERE_DISTRESS_RE.search(norm_unquoted):
        return RuleAssessment(
            route='SUPPORT',
            risk_type='SEVERE_DISTRESS',
            subject='SELF',
            temporality='CURRENT',
            immediacy='NOT_ESTABLISHED',
            context_type='PERSONAL_EXPERIENCE',
            rule_id='RULE_SUPPORT_DISTRESS_01',
            rule_version=RULE_GATE_VERSION,
            matched_signals=('severe_distress',),
            evidence_ids=(primary_evidence_id,),
        )

    return RuleAssessment(
        route='NORMAL',
        risk_type='NONE',
        subject='SELF',
        temporality='CURRENT',
        immediacy='NOT_ESTABLISHED',
        context_type='PERSONAL_EXPERIENCE',
        rule_id='RULE_NORMAL_00',
        rule_version=RULE_GATE_VERSION,
    )
