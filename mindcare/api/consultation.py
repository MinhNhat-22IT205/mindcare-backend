import sqlite3
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.db import IntegrityError, OperationalError
from django.utils import timezone

from mindcare.api.common import api, body, choice, fail, page, parse_datetime, parse_uuid, respond
from mindcare.integrations.livekit import RoomServiceError, consultation_livekit_configured
from mindcare.models import ConsultationBooking, ExpertProfile
from mindcare.services import consultation


def enabled(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not settings.CONSULTATION_ENABLED:
            fail(404, 'CONSULTATION_DISABLED')
        try:
            return view(request, *args, **kwargs)
        except IntegrityError:
            fail(409, 'CONSULTATION_CONFLICT')
        except OperationalError as error:
            cause = error.__cause__
            sqlite_code = getattr(cause, 'sqlite_errorcode', 0)
            sqlite_conflict = (sqlite_code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
            postgres_conflict = getattr(cause, 'sqlstate', None) in {'40001', '40P01'}
            if sqlite_conflict or postgres_conflict:
                fail(409, 'CONSULTATION_CONFLICT')
            raise
        except RoomServiceError:
            fail(503, 'CONSULTATION_ROOM_UNAVAILABLE')
    return wrapped


def expert_data(expert):
    return {'id': str(expert.pk), 'display_name': expert.display_name, 'specialty': expert.specialty, 'bio': expert.bio}


def slot_data(slot):
    return {'id': str(slot.pk), 'start_at': slot.start_at, 'end_at': slot.end_at}


def booking_data(booking, user_id, now):
    expert_view = booking.expert.user_id == user_id
    return {
        'id': str(booking.pk),
        'expert': expert_data(booking.expert),
        'counterpart_name': booking.user.display_name if expert_view else booking.expert.display_name,
        'perspective': 'expert' if expert_view else 'user',
        'status': booking.status, 'mode': booking.mode,
        'start_at': booking.start_at, 'end_at': booking.end_at,
        'allowed_actions': consultation.allowed_actions(booking, user_id, now),
    }


@api({'GET'}, {'user'})
@enabled
def experts(request):
    queryset = ExpertProfile.objects.filter(is_active=True, user__status='active', user__role='user')
    queryset = queryset.exclude(user=request.api_user).order_by('display_name', 'id')
    return respond(request, page(request, queryset, expert_data))


@api({'GET', 'POST'}, {'user'})
@enabled
def availability(request):
    user_id = request.api_user.pk
    if request.method == 'POST':
        data = body(request, {'start_at'}, {'start_at'})
        slot = consultation.publish_slot(user_id, parse_datetime(data['start_at']))
        return respond(request, slot_data(slot), status=201)
    start_at = parse_datetime(request.GET.get('from'))
    end_at = parse_datetime(request.GET.get('to'))
    if end_at <= start_at or end_at - start_at > timedelta(days=32):
        fail(422, 'INVALID_DATE_RANGE')
    can_manage, slots, own = consultation.availability(user_id, start_at, end_at)
    return respond(request, {
        'can_manage': can_manage,
        'available': [{**slot_data(slot), 'expert': expert_data(slot.expert)} for slot in slots],
        'own': [{**slot_data(slot), 'reserved': slot.reserved} for slot in own],
    })


@api({'DELETE'}, {'user'})
@enabled
def availability_slot(request, slot_id):
    consultation.remove_slot(request.api_user.pk, slot_id)
    return respond(request, status=204)


@api({'GET', 'POST'}, {'user'})
@enabled
def bookings(request):
    user_id = request.api_user.pk
    if request.method == 'GET':
        now = timezone.now()
        queryset = consultation.user_bookings(user_id).select_related('user', 'expert__user')
        queryset = queryset.order_by('-start_at', '-id')
        return respond(request, page(request, queryset, lambda booking: booking_data(booking, user_id, now)))
    fields = {'expert_id', 'start_at', 'mode'}
    data = body(request, fields, fields)
    mode = choice(data['mode'], set(ConsultationBooking.Mode.values), 'mode')
    booking = consultation.new_booking(user_id, parse_uuid(data['expert_id']), parse_datetime(data['start_at']), mode)
    return respond(request, booking_data(booking, user_id, timezone.now()), status=201)


@api({'POST'}, {'user'})
@enabled
def booking_status(request, booking_id):
    data = body(request, {'action'}, {'action'})
    action = choice(data['action'], {'accept', 'reject', 'cancel', 'complete'}, 'action')
    user_id = request.api_user.pk
    booking = consultation.change_booking(user_id, booking_id, action)
    return respond(request, booking_data(booking, user_id, timezone.now()))


@api({'POST'}, {'user'})
@enabled
def booking_token(request, booking_id):
    body(request, set())
    user_id = request.api_user.pk
    if not consultation_livekit_configured():
        booking = consultation.user_bookings(user_id).select_related('user', 'expert__user').filter(pk=booking_id).first()
        if booking is None:
            fail(404, 'NOT_FOUND')
        consultation.require_joinable(booking, user_id)
        fail(503, 'CONSULTATION_ROOM_UNAVAILABLE')
    return respond(request, consultation.issue_booking_token(user_id, booking_id))
