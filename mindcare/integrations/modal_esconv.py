"""One authenticated JSON request to Modal; never retry model inference."""
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings

from mindcare.chat_contract import (
    DIAGNOSTIC_HEADER, ProviderResult, parse_model_output,
    sanitize_diagnostics, validate_wire_payload,
)
from mindcare.integrations.esconv import ProviderUnavailable, space_error_code


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward proxy credentials or replay inference at another URL.
        return None


def _extract_header_diagnostics(headers):
    if headers is None or not hasattr(headers, 'get'):
        return {}
    raw_header = headers.get(DIAGNOSTIC_HEADER)
    if not raw_header or not isinstance(raw_header, str) or len(raw_header) > 2048:
        return {}
    try:
        return sanitize_diagnostics(json.loads(raw_header))
    except (ValueError, RecursionError):
        return {}


def respond(payload):
    validate_wire_payload(payload)
    endpoint = settings.AI_MODEL_URL.strip()
    parts = urlsplit(endpoint)
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment):
        raise ProviderUnavailable('Configure an HTTPS Modal endpoint.')
    key, secret = settings.MODAL_PROXY_KEY, settings.MODAL_PROXY_SECRET
    if not key or not secret:
        raise ProviderUnavailable('Configure MODAL_PROXY_KEY and MODAL_PROXY_SECRET.')
    wire = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if len(wire) > 65536:
        raise ProviderUnavailable('Modal payload exceeds the wire limit.', code='CONTEXT_TOO_LONG')
    headers = {
        'Content-Type': 'application/json', 'Accept': 'application/json',
        'Modal-Key': key, 'Modal-Secret': secret, 'User-Agent': 'MindCare/2.2 (ESConv)',
    }
    request = Request(endpoint, data=wire, method='POST', headers=headers)
    deadline = time.monotonic() + settings.MINDCARE_ESCONV_TIMEOUT_SECONDS
    opener = build_opener(NoRedirect())
    header_diag = {}
    for attempt in range(5):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('Modal request timed out.')
        try:
            with opener.open(request, timeout=remaining) as response:
                header_diag = _extract_header_diagnostics(getattr(response, 'headers', None))
                raw = response.read(65537)
            break
        except HTTPError as exc:
            # Modal may return 303 after 150 seconds, pointing to the original
            # path with a result query. GET that result, never repeat the POST.
            location = exc.headers.get('Location', '') if exc.headers else ''
            target = urlsplit(urljoin(endpoint, location)) if location else None
            if (exc.code == 303 and attempt < 4 and location and target.query
                    and target.scheme == parts.scheme and target.netloc == parts.netloc
                    and (target.path or '/') == (parts.path or '/') and not target.fragment):
                exc.close()
                request = Request(target.geturl(), headers=headers, method='GET')
                continue
            header_diag = _extract_header_diagnostics(exc.headers)
            with exc:
                raw = exc.read(65537)
            code = space_error_code(raw) if len(raw) <= 65536 else 'MODEL_UNAVAILABLE'
            error = ProviderUnavailable('Modal inference failed.', code=code, diagnostics=header_diag)
            error.status_code = exc.code
            raise error from None
        except URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise TimeoutError('Modal request timed out.') from None
            raise ProviderUnavailable('Modal endpoint is unavailable.') from None
    if len(raw) > 65536:
        raise ProviderUnavailable(
            'Modal result exceeds the wire limit.',
            code='INVALID_MODEL_OUTPUT',
            diagnostics=header_diag,
        )
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        raise ProviderUnavailable(
            'Modal returned invalid JSON.',
            code='INVALID_MODEL_OUTPUT',
            diagnostics=header_diag,
        ) from None
    parsed, parse_meta = parse_model_output(result, settings.MINDCARE_CHAT_MAX_OUTPUT_CHARS)
    merged_diag = {**parse_meta, **header_diag, 'contract_valid': True}
    return ProviderResult(parsed, diagnostics=merged_diag)
