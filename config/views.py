from django.http import JsonResponse
from django.views.decorators.http import require_GET


@require_GET
def healthz(request):
    """Liveness only: deliberately touches no database or external service."""
    return JsonResponse({'status': 'ok'})
