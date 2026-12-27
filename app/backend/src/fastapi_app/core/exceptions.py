class ESIException(Exception):
    """Base exception for ESI client errors."""
    pass


class ESIRequestFailedError(ESIException):
    """Raised when an ESI request fails: a network error, an unexpected status, or an unusable response."""
    def __init__(self, status_code: int = 0, message: str = ""):
        self.status_code = status_code
        self.message = message
        # All ctor args go to BaseException verbatim so pickle/copy can
        # reconstruct via cls(*args) without corrupting attributes (B042).
        super().__init__(status_code, message)

    def __str__(self):
        return f"ESI request failed with status {self.status_code}: {self.message}"


class ESISweepInconsistentError(ESIRequestFailedError):
    """Raised when the pages of one paginated list came from different generations of it."""


class ESIWorkStoppedError(ESIRequestFailedError):
    """Raised when a limit of our own ended an ESI call. It says nothing about what was asked for."""


class ESIDeadlineExceededError(ESIWorkStoppedError):
    """Raised when an ESI call cannot finish before its caller's deadline."""


class ESIBudgetExhaustedError(ESIWorkStoppedError):
    """Raised when ESI's rate limits leave no room for a call within its caller's patience.

    420 is what ESI itself answers once its error budget is spent.
    """
    def __init__(self, status_code: int = 420, message: str = ""):
        super().__init__(status_code, message)
