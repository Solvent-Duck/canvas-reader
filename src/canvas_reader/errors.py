class ReaderError(Exception):
    """Safe, deliberate errors; never include upstream response bodies or credentials."""

    def __init__(self, code: str, message: str, *, retryable: bool = False):
        self.code = code
        self.message = message
        self.retryable = retryable
        super().__init__(message)

    def as_dict(self):
        return {"status": self.code, "message": self.message, "retryable": self.retryable, "complete": False}
