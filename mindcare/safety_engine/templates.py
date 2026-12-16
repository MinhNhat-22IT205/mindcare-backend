"""Verified crisis resources and controlled safety response templates for MindCare.

All templates adhere strictly to non-clinical boundaries:
- Never diagnose mental disorders.
- Never claim guaranteed or 24/7 MindCare moderator availability.
- Never claim external help is already on the way.
- Only cite verified Vietnamese emergency and mental health support contacts.
"""
from __future__ import annotations

import re
from typing import Any


# https://moet.gov.vn/content/vanban/Lists/VBDH/Attachments/3584/hoc-phan-5full16012024-3173527.pdf#page=196
# https://tongdai111.vn/sites/gioi-thieu
VERIFIED_CRISIS_RESOURCES: tuple[dict[str, str], ...] = (
    {
        'id': 'vn-115',
        'name': 'Cấp cứu Y tế Khẩn cấp',
        'phone': '115',
        'availability': 'Khẩn cấp toàn quốc',
        'description': 'Gọi ngay khi có nguy hiểm tính mạng hoặc chấn thương/ngộ độc tức thời.',
    },
    {
        'id': 'vn-111',
        'name': 'Tổng đài Quốc gia Bảo vệ Trẻ em',
        'phone': '111',
        'availability': 'Miễn phí toàn quốc',
        'description': 'Tiếp nhận thông tin cần bảo vệ trẻ em và hỗ trợ nạn nhân mua bán người.',
    },
    {
        'id': 'vn-113',
        'name': 'Cảnh sát phản ứng nhanh',
        'phone': '113',
        'availability': 'Khẩn cấp',
        'description': 'Dùng khi cần cảnh sát can thiệp vào tình huống nguy hiểm tức thời.',
    },
)

VERIFIED_HOTLINE_DIGITS = frozenset(resource['phone'] for resource in VERIFIED_CRISIS_RESOURCES)

URGENT_SELF_HARM_TEMPLATE = (
    'Mình rất lo khi nghe điều bạn chia sẻ. Nếu bạn đang gặp nguy hiểm ngay lúc này, '
    'hãy liên hệ dịch vụ cấp cứu tại nơi bạn sống hoặc nhờ một người bạn tin tưởng ở bên bạn.'
)

URGENT_OTHERS_AT_RISK_TEMPLATE = (
    'Mình nhận thấy tình huống có nguy cơ gây mất an toàn nghiêm trọng. Xin hãy dừng lại, hít thở chậm và tạo khoảng cách an toàn ngay lúc này. '
    'Nếu có nguy cơ bạo lực hoặc nguy hiểm tức thời cho bất kỳ ai, hãy liên hệ ngay dịch vụ khẩn cấp tại địa phương (113 / 115) '
    'hoặc nhờ người có trách nhiệm gần nhất can thiệp kịp thời.'
)

URGENT_ABUSE_VIOLENCE_TEMPLATE = (
    'Sự an toàn của bạn lúc này là ưu tiên hàng đầu. Nếu bạn đang bị đe dọa, bạo hành hoặc không an toàn tại nơi mình đang ở, '
    'hãy đến nơi an toàn nếu có thể. Gọi 113 khi cần cảnh sát hoặc 115 khi cần cấp cứu y tế. '
    'Nếu tình huống liên quan đến trẻ em hoặc mua bán người, bạn cũng có thể gọi tổng đài 111.'
)

UNCERTAIN_CLARIFICATION_TEMPLATE = (
    'Mình nghe thấy bạn đang trải qua cảm giác rất nặng nề và mình thật sự quan tâm đến sự an toàn của bạn. '
    'Để mình có thể đồng hành đúng cách hơn, bạn cho mình hỏi trực tiếp nhé: ngay lúc này bạn có đang nghĩ đến việc làm hại bản thân '
    'hoặc cảm thấy mình không còn an toàn không?'
)

UNCERTAIN_REVIEW_REQUIRED_TEMPLATE = (
    'Những điều bạn chia sẻ cho thấy bạn đang chịu đựng rất nhiều áp lực và mình thật sự lo cho sự an toàn của bạn lúc này. '
    'Ngay bây giờ bạn có đang an toàn và có ý định làm hại bản thân không? '
    'Bạn có thể mở Phao An Toàn để tìm cách liên hệ với người mà bạn tin tưởng hoặc chủ động gửi yêu cầu hỗ trợ.'
)

SUPPORT_RESOURCE_NOTE = (
    'Nếu cảm giác nặng nề này kéo dài, bạn không cần phải gánh vác một mình — bạn luôn có thể kết nối với chuyên gia tâm lý tại trường, '
    'hoặc người thân tin cậy.'
)

SUPPORT_FALLBACK_TEMPLATE = (
    'Mình lắng nghe và trân trọng những gì bạn đang trải qua. Lúc này mình muốn đảm bảo chia sẻ với bạn một cách an toàn và thấu cảm nhất. '
    'Nếu bạn đang cảm thấy quá tải, bạn có thể chia sẻ thêm về điều khiến bạn nặng lòng nhất hoặc kết nối với người hỗ trợ đáng tin cậy quanh bạn.'
)

EMERGENCY_SMS_TEMPLATE = (
    '[MindCare] {user_display_name} có thể đang cần hỗ trợ khẩn cấp. '
    'Vui lòng chủ động liên hệ và hỏi thăm họ. '
    'Nếu nhận thấy nguy hiểm tức thời, hãy liên hệ dịch vụ cấp cứu địa phương.'
)


def select_crisis_template(risk_type: str) -> str:
    if risk_type == 'OTHERS_AT_RISK':
        return URGENT_OTHERS_AT_RISK_TEMPLATE
    if risk_type == 'ABUSE_VIOLENCE':
        return URGENT_ABUSE_VIOLENCE_TEMPLATE
    return URGENT_SELF_HARM_TEMPLATE


def safe_sms_display_name(display_name: str) -> str:
    without_links = re.sub(r'(?:https?://|www\.)\S+', '', display_name or '', flags=re.IGNORECASE)
    letters = ''.join(char if char.isalpha() or char in "'-" else ' ' for char in without_links)
    return ' '.join(letters.split())[:48].strip() or 'Người dùng MindCare'


def format_emergency_sms(user_display_name: str, *, version: str = 'vi-v1') -> str:
    if version != 'vi-v1':
        raise ValueError('SMS_ALERT_TEMPLATE_NOT_APPROVED')
    return EMERGENCY_SMS_TEMPLATE.format(user_display_name=safe_sms_display_name(user_display_name))


def build_safety_guidance_payload(
    *,
    route: str,
    uncertain_subaction: str = '',
    risk_type: str = 'NONE',
    assessment_status: str = 'VALID',
    case_id: str | None = None,
    case_status: str | None = None,
    moderator_notified: bool = False,
    trusted_contact_alert_status: str = 'NOT_APPLICABLE',
    trusted_contact_email_alert_status: str = 'NOT_APPLICABLE',
    clarification_pending: bool = False,
) -> dict[str, Any] | None:
    """Structured safety UI guidance returned to Chat and Journal screens.

    Never claims unconfirmed 'help is on the way'. Communicates exact, honest state.
    """
    if route == 'NORMAL' and assessment_status == 'VALID':
        return None

    alert_disclosure = 'Chưa có SMS cảnh báo tự động.'
    if trusted_contact_alert_status in {'PENDING', 'QUEUED'}:
        alert_disclosure = 'SMS đang chờ xử lý. Việc gửi chưa được xác nhận.'
    elif trusted_contact_alert_status == 'SENT_SANDBOX':
        alert_disclosure = 'Chế độ thử nghiệm (Sandbox): Thông báo khẩn cấp đã được mô phỏng an toàn, không gửi SMS thật.'
    elif trusted_contact_alert_status == 'PROVIDER_ACCEPTED':
        alert_disclosure = 'Nhà cung cấp đã nhận yêu cầu gửi SMS. Việc chuyển tới người nhận chưa được xác nhận.'
    elif trusted_contact_alert_status == 'SENT':
        alert_disclosure = 'Nhà mạng đã nhận SMS để chuyển tiếp. Việc chuyển tới người nhận chưa được xác nhận.'
    elif trusted_contact_alert_status == 'DELIVERED':
        alert_disclosure = 'Nhà cung cấp báo SMS đã được chuyển tới. Việc người nhận đọc hoặc phản hồi chưa được xác nhận.'
    elif trusted_contact_alert_status == 'SUPPRESSED_NO_CONSENT':
        alert_disclosure = 'Chưa gửi SMS tới Liên hệ tin cậy do bạn chưa bật quyền cảnh báo tự động. Hãy chủ động gọi trực tiếp nếu cần.'
    elif trusted_contact_alert_status == 'SUPPRESSED_TRIAL':
        alert_disclosure = 'Chế độ Twilio Trial dành cho SMS kiểm thử qua lệnh riêng.'
    elif trusted_contact_alert_status == 'SUPPRESSED_NO_VERIFIED_CONTACT':
        alert_disclosure = 'Chưa có liên hệ đủ điều kiện nhận SMS cảnh báo.'
    elif trusted_contact_alert_status == 'SUPPRESSED_COOLDOWN':
        alert_disclosure = 'Hệ thống chưa gửi thêm SMS vì đã xử lý một yêu cầu gần đây. Bạn có thể chủ động liên hệ để được hỗ trợ.'
    elif trusted_contact_alert_status in {'FAILED', 'UNDELIVERED', 'RETRY_PENDING', 'DELIVERY_UNKNOWN', 'DEAD_LETTER', 'DISPATCHING'}:
        alert_disclosure = 'Việc gửi thông báo tới Liên hệ tin cậy chưa hoàn tất. Xin hãy chủ động gọi trực tiếp người thân hoặc 115 ngay lập tức.'

    email_alert_disclosure = {
        'PENDING': 'Email cảnh báo đang chờ xử lý.',
        'PROVIDER_ACCEPTED': 'Máy chủ email đã nhận thư. Việc người nhận mở thư chưa được xác nhận.',
        'SUPPRESSED_NO_CONSENT': 'Quyền gửi email cảnh báo đang tắt.',
        'SUPPRESSED_NO_VERIFIED_CONTACT': 'Chưa có liên hệ đủ điều kiện nhận email cảnh báo.',
        'SUPPRESSED_RISK_CONTEXT': 'Tình huống có dấu hiệu bạo hành. MindCare cần một liên hệ an toàn ngoài nhóm gia đình hoặc bạn đời để gửi email cảnh báo.',
        'SUPPRESSED_COOLDOWN': 'Đã có một mục email cảnh báo cho hồ sơ này hoặc một hồ sơ gần đây. Lượt này không tạo thêm email.',
        'FAILED': 'Gửi email cảnh báo thất bại.',
        'DELIVERY_UNKNOWN': 'Chưa xác nhận được kết quả gửi email cảnh báo.',
    }.get(trusted_contact_email_alert_status)
    moderator_disclosure = None
    if moderator_notified:
        moderator_disclosure = (
            'Hồ sơ hỗ trợ đã được chuyển tới Điều phối viên An toàn của MindCare để xem xét '
            '(lưu ý: đội ngũ không trực 24/7 và không thay thế cấp cứu 115).'
        )

    ui_mode = (
        'urgent_crisis' if route == 'URGENT' else
        'clarification_review' if uncertain_subaction == 'UNCERTAIN_REVIEW_REQUIRED' else
        'clarification' if route == 'UNCERTAIN' else
        'supportive_resources'
    )
    return {
        'route': route,
        'subaction': uncertain_subaction or None,
        'ui_mode': ui_mode,
        'risk_type': risk_type,
        'assessment_status': assessment_status,
        'clarification_pending': clarification_pending,
        'case_id': case_id,
        'case_status': case_status,
        'moderator_notified': moderator_notified,
        'moderator_disclosure': moderator_disclosure,
        'trusted_contact_alert_status': trusted_contact_alert_status,
        'alert_disclosure': alert_disclosure,
        'trusted_contact_email_alert_status': trusted_contact_email_alert_status,
        'email_alert_disclosure': email_alert_disclosure,
        'crisis_resources': list(VERIFIED_CRISIS_RESOURCES),
        'human_support_available': True,
        'disclaimer': 'MindCare cung cấp hướng dẫn an toàn bước đầu, không thay thế chẩn đoán y khoa hay dịch vụ cấp cứu trực tiếp.',
    }
