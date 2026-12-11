class ATSError(Exception):
    """An operational error safe to display to the local user."""


class CriteriaSetupBlocked(ATSError):
    """Expected scoring setup outcome, separate from a failed extraction."""

    def __init__(self, outcome, message):
        super().__init__(message)
        self.outcome = outcome
