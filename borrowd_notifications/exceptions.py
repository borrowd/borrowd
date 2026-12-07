from borrowd.exceptions import BorrowdException


class NativePushUnavailable(BorrowdException):
    """Native push can't be sent because Firebase isn't set up or its key is unusable."""
