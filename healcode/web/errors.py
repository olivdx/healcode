"""Exceptions handled at app level for server-rendered pages."""

LOGIN_PATH = "/app/login"


class UiRedirect(Exception):
    def __init__(self, location: str = LOGIN_PATH) -> None:
        self.location = location


class UiError(Exception):
    """Raised from UI dependencies/routes to render error.html with a status code."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message
