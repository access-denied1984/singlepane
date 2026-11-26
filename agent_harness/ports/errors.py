"""Provider-neutral errors carried across a port."""


class PortError(Exception):
    def __init__(self, code, message, write, details, *, kind):
        super().__init__(message)
        self.code = code
        self.message = message
        self.kind = kind
        self.write = write
        self.details = details

    def as_dict(self):
        return {"code": self.code, "message": self.message, "kind": self.kind,
                "write": self.write, "details": self.details}


class Refused(PortError):
    """A refusal before a write."""


class PartialWrite(PortError):
    """A write with confirmed partial effects."""
