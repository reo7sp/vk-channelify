class VKError(Exception):
    pass


class VKRequestError(VKError):
    pass


class VKTimeoutError(VKRequestError):
    pass


class VKConnectionError(VKRequestError):
    pass


class VKAPIError(VKError):
    def __init__(self, code: int, message: str, request_params: list[dict[str, object]]) -> None:
        super().__init__()
        self.code = code
        self.message = message
        self.request_params = request_params

    def __str__(self) -> str:
        return f'VKAPIError {self.code}: {self.message} (request_params: {self.request_params})'


class VKWallAccessDeniedError(VKAPIError):
    pass


class VKWallIdentificationError(VKError):
    pass
