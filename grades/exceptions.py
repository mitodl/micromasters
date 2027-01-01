"""Exceptions for the grades app"""


class FreezeGradeFailedException(Exception):
    """
    Custom Exception in case the grade freezing fails for an user.
    """


class FinalGradeUnavailableException(FreezeGradeFailedException):
    """
    The stored grade can't be used as the final grade, and it can no longer be refreshed.
    """
