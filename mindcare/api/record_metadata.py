"""Validated record metadata. AI estimates are server-owned, never client input."""
import base64
import binascii
from io import BytesIO
import re

from PIL import Image, ImageOps, UnidentifiedImageError

from mindcare.api.common import boolean, choice, encrypt, fail, text_value

MAX_IMAGE_BYTES = 4 * 1024 * 1024
JOURNAL_BODY_BYTES = 6 * 1024 * 1024
MAX_IMAGE_PIXELS = 16_000_000
JOURNAL_FIELDS = {'content', 'experienced_at', 'title', 'image_data', 'allow_ai_ref'}


def emotion_list(value):
    if not isinstance(value, list) or len(value) > 12:
        fail(422, 'INVALID_EMOTIONS')
    labels = [text_value(label, 'emotion', 64) for label in value]
    return list(dict.fromkeys(labels))


def image_value(value):
    """Decode and re-encode a bounded raster image, dropping EXIF and other metadata."""
    if value is None or value == '':
        return ''
    if not isinstance(value, str) or len(value) > (MAX_IMAGE_BYTES * 4 // 3 + 128):
        fail(422, 'INVALID_JOURNAL_IMAGE', 'Ảnh cần nhỏ hơn hoặc bằng 4 MB.')
    match = re.fullmatch(r'data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)', value)
    if not match:
        fail(422, 'INVALID_JOURNAL_IMAGE', 'Chỉ chấp nhận ảnh PNG, JPEG hoặc WebP dạng base64.')
    try:
        raw = base64.b64decode(match[2], validate=True)
        if len(raw) > MAX_IMAGE_BYTES:
            fail(422, 'INVALID_JOURNAL_IMAGE')
        with Image.open(BytesIO(raw), formats=['PNG', 'JPEG', 'WEBP']) as source:
            if source.width * source.height > MAX_IMAGE_PIXELS or source.n_frames != 1:
                fail(422, 'INVALID_JOURNAL_IMAGE', 'Ảnh tối đa 16 megapixel và không phải ảnh động.')
            expected = {'png': 'PNG', 'jpeg': 'JPEG', 'webp': 'WEBP'}[match[1]]
            if source.format != expected:
                fail(422, 'INVALID_JOURNAL_IMAGE')
            source.load()
            image = ImageOps.exif_transpose(source).convert('RGBA')
            canvas = Image.new('RGB', image.size, 'white')
            canvas.paste(image, mask=image.getchannel('A'))
            output = BytesIO()
            canvas.save(output, format='JPEG', quality=90)
        encoded = output.getvalue()
        if len(encoded) > MAX_IMAGE_BYTES:
            fail(422, 'INVALID_JOURNAL_IMAGE', 'Ảnh sau xử lý lớn hơn 4 MB.')
        return encrypt('data:image/jpeg;base64,' + base64.b64encode(encoded).decode('ascii'))
    except (ValueError, binascii.Error, OSError, UnidentifiedImageError, Image.DecompressionBombError):
        fail(422, 'INVALID_JOURNAL_IMAGE', 'Không đọc được ảnh nhật ký.')


def journal_metadata(data):
    result = {}
    if 'title' in data:
        result['title'] = text_value(data['title'], 'title', 255, blank=True)
    if 'allow_ai_ref' in data:
        result['allow_ai_ref'] = boolean(data['allow_ai_ref'], 'allow_ai_ref')
    if 'image_data' in data:
        result['image_data'] = image_value(data['image_data'])
    return result


def checkin_metadata(name, value):
    if name in ('mood_label', 'stress_label'):
        return text_value(value, name, 64, blank=True)
    if name == 'sleep_quality':
        return choice(value, {'', 'restless', 'good', 'refreshed'}, name)
    if name == 'emotions':
        return emotion_list(value)
    if name == 'allow_ai_personalize':
        return boolean(value, name)
    return value
