from rest_framework.exceptions import ValidationError
from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    """
    Give every error the same shape as the view's own errors: {"error": "..."}.
    Validation errors also keep the per-field messages under "details".
    """
    response = exception_handler(exc, context)
    if response is None:
        return None  # not a DRF error: let Django turn it into a 500

    if isinstance(exc, ValidationError):
        response.data = {"error": "Invalid request.", "details": response.data}
    else:
        message = response.data.get("detail", "Request failed.") if isinstance(response.data, dict) else str(response.data)
        response.data = {"error": str(message)}
    return response
