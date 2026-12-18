import hashlib
import hmac
import json
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import jwt
from django.conf import settings


class RoomServiceError(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def consultation_livekit_configured():
    try:
        url = urlsplit(settings.CONSULTATION_LIVEKIT_URL)
        server = _room_service_url(url)
    except ValueError:
        return False
    return bool(
        settings.CONSULTATION_LIVEKIT_EXPLICIT_ROOMS
        and url.scheme == 'wss' and url.hostname and url.path in {'', '/'}
        and not (url.username or url.password or url.query or url.fragment)
        and server.hostname and server.path in {'', '/'}
        and not (server.username or server.password or server.query or server.fragment)
        and (server.scheme == 'https' or (server.scheme == 'http' and server.hostname in {'127.0.0.1', '::1'}))
        and settings.CONSULTATION_LIVEKIT_API_KEY and settings.CONSULTATION_LIVEKIT_API_SECRET
    )


def _room_service_url(public_url):
    configured = settings.CONSULTATION_LIVEKIT_API_URL
    return urlsplit(configured) if configured else public_url._replace(scheme='https')


def participant_token(room, user_id, mode, *, api_key, secret, expires_at, room_config=None):
    now = int(time.time())
    identity = hmac.new(secret.encode(), f'{room}:{user_id}'.encode(), hashlib.sha256).hexdigest()
    claims = {
        'iss': api_key,
        'sub': identity,
        'nbf': now,
        'exp': expires_at,
        'video': {
            'room': room,
            'roomJoin': True,
            'canPublish': True,
            'canSubscribe': True,
            'canPublishData': False,
            'canPublishSources': ['microphone', 'camera'] if mode == 'VIDEO' else ['microphone'],
            'canUpdateOwnMetadata': False,
        },
    }
    if room_config is not None:
        claims['roomConfig'] = room_config
    return jwt.encode(claims, secret, algorithm='HS256')


def _room_service(method, payload):
    if not consultation_livekit_configured():
        raise RoomServiceError()
    url = _room_service_url(urlsplit(settings.CONSULTATION_LIVEKIT_URL))
    endpoint = urlunsplit((url.scheme, url.netloc, f'/twirp/livekit.RoomService/{method}', '', ''))
    now = int(time.time())
    token = jwt.encode({
        'iss': settings.CONSULTATION_LIVEKIT_API_KEY,
        'nbf': now,
        'exp': now + 30,
        'video': {'roomCreate': True},
    }, settings.CONSULTATION_LIVEKIT_API_SECRET, algorithm='HS256')
    request = Request(endpoint, json.dumps(payload).encode(), method='POST', headers={
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    })
    try:
        with build_opener(_NoRedirect()).open(request, timeout=4):
            return
    except HTTPError as error:
        if method == 'DeleteRoom' and error.code == 404:
            try:
                if json.loads(error.read(8192)).get('code') == 'not_found':
                    return
            except (ValueError, AttributeError, OSError):
                pass
        raise RoomServiceError() from None
    except (URLError, OSError, ValueError):
        raise RoomServiceError() from None


def create_consultation_room(name):
    _room_service('CreateRoom', {
        'name': name,
        'max_participants': 2,
        'empty_timeout': 1800,
        'departure_timeout': 1800,
    })


def delete_consultation_room(name):
    _room_service('DeleteRoom', {'room': name})
