class ClockinError(Exception):
    pass


class ActiveSessionError(ClockinError):
    pass


class NoActiveSessionError(ClockinError):
    pass


class NoCanceledSessionError(ClockinError):
    pass


class NoStoppedSessionError(ClockinError):
    pass


class NoSessionError(ClockinError):
    pass


class InvalidConfigurationError(ClockinError):
    pass


class NoSuchSessionError(ClockinError):
    pass
