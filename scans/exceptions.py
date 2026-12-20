from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """Ensure every error body is JSON with an actionable message."""
    response = exception_handler(exc, context)
    if response is not None and response.status_code == 405:
        response.data = {"detail": f"Method not allowed. {response.data.get('detail', '')}".strip()}
    return response
