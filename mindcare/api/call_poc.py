import time
from urllib.parse import urlsplit
from uuid import UUID

from django.conf import settings

from mindcare.api.common import api, body, choice, fail, respond
from mindcare.integrations.livekit import participant_token


@api(['POST'], roles=['user'])
def issue_token(request):
    if not settings.LIVEKIT_POC_ENABLED or settings.LIVEKIT_POC_ENVIRONMENT not in {'development', 'staging'}:
        fail(404, 'CALL_POC_DISABLED')

    if str(request.api_user.id) not in settings.LIVEKIT_POC_ACCOUNT_IDS:
        fail(403, 'CALL_POC_ACCOUNT_FORBIDDEN')

    payload = body(request, {'mode'}, {'mode'})
    mode = choice(payload['mode'], {'VOICE', 'VIDEO'}, 'mode')
    try:
        namespace = UUID(settings.LIVEKIT_POC_ROOM_NAMESPACE)
        url = urlsplit(settings.LIVEKIT_URL)
    except ValueError:
        fail(503, 'CALL_POC_NOT_CONFIGURED')
    if (
        len(settings.LIVEKIT_POC_ACCOUNT_IDS) != 2
        or url.scheme != 'wss' or not url.hostname or url.username or url.password or url.query or url.fragment
        or not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET
    ):
        fail(503, 'CALL_POC_NOT_CONFIGURED')

    room = f'poc-{namespace.hex}-{mode.lower()}'
    token = participant_token(
        room, request.api_user.id, mode, api_key=settings.LIVEKIT_API_KEY,
        secret=settings.LIVEKIT_API_SECRET, expires_at=int(time.time()) + 120,
        room_config={'name': room, 'maxParticipants': 2, 'emptyTimeout': 60, 'departureTimeout': 15},
    )
    return respond(request, {'url': settings.LIVEKIT_URL, 'token': token})
