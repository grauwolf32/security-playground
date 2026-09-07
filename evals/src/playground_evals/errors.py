class PlaygroundError(RuntimeError):
    """Base class for expected harness failures."""


class ValidationError(PlaygroundError):
    """Repository data is invalid or unsafe."""


class ContractorError(PlaygroundError):
    """Contractor v2 rejected a request or returned an invalid response."""


class TargetError(PlaygroundError):
    """A benchmark target could not be prepared or reached."""


class CageError(PlaygroundError):
    """The pinned CAGE serve protocol failed or returned an invalid response."""
