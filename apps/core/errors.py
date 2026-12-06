"""One error shape for every app: {"detail": str, "code": str, ...fields}."""
from rest_framework.response import Response
from rest_framework.views import exception_handler


def api_exception_handler(exc, context):
    response = exception_handler(exc, context)
    if response is None:
        return None
    data = response.data
    code = getattr(exc, "default_code", "error")
    if isinstance(data, dict) and "detail" in data:
        detail = data["detail"]
        code = getattr(detail, "code", code)
        body = {"detail": str(detail), "code": code}
        extra = {k: v for k, v in data.items() if k != "detail"}
        body.update(extra)
        return Response(body, status=response.status_code, headers=dict(response.items()))
    return Response({"detail": "Validation failed.", "code": "validation_error", "errors": data},
                    status=response.status_code, headers=dict(response.items()))
