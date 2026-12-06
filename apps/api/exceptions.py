from rest_framework import status
from rest_framework.exceptions import APIException
from rest_framework.views import exception_handler as drf_exception_handler

from apps.billing.quota import QuotaExceeded
from apps.scraping.services import AupNotAccepted, ConcurrencyLimitReached, JobCreationError


class PaymentRequired(APIException):
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    default_detail = "Quota exhausted. Upgrade your plan to continue."
    default_code = "quota_exceeded"


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "concurrency_limit"


class Forbidden(APIException):
    status_code = status.HTTP_403_FORBIDDEN
    default_code = "aup_not_accepted"


def exception_handler(exc, context):
    if isinstance(exc, QuotaExceeded):
        exc = PaymentRequired(exc.message)
    elif isinstance(exc, ConcurrencyLimitReached):
        exc = Conflict(exc.message)
    elif isinstance(exc, AupNotAccepted):
        exc = Forbidden(exc.message + " Accept it once in the web app.")
    elif isinstance(exc, JobCreationError):
        from rest_framework.exceptions import ValidationError

        exc = ValidationError({"detail": exc.message})
    return drf_exception_handler(exc, context)
