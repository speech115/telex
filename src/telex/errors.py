"""Exit codes live here and nowhere else."""


class TelexError(Exception):
    exit_code = 1
    code = "RUNTIME"

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.details = details


class PolicyError(TelexError):
    exit_code = 2
    code = "BLOCKED"


class ConfigError(TelexError):
    exit_code = 3
    code = "CONFIG"


class NotFoundError(TelexError):
    exit_code = 4
    code = "NOT_FOUND"


class RateLimitError(TelexError):
    exit_code = 5
    code = "FLOOD_WAIT"


class CommandTimeoutError(TelexError):
    """The `--timeout` deadline expired; same taxonomy code as a login timeout."""

    code = "TIMEOUT"


class PartialFailure(TelexError):
    """Command produced a result document but should exit nonzero."""

    code = "PARTIAL"

    def __init__(self, message: str, data: dict, *, cause: TelexError):
        super().__init__(message)
        self.data = data
        self.cause = cause
        self.exit_code = cause.exit_code
