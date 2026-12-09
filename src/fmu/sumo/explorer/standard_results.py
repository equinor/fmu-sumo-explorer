"""Exception hierarchy for FMU standard result lookups in Sumo."""

from __future__ import annotations


class StandardResultError(ValueError):
    """Base error raised for standard result lookup and validation failures."""


class IncompleteStandardResultQueryError(StandardResultError):
    """Raised when a SearchContext is missing filters required for uniqueness."""


class StandardResultNotFoundError(StandardResultError):
    """Raised when no matching standard result document is found."""


class MultipleStandardResultsError(StandardResultError):
    """Raised when more than one document matches a unique standard result key."""
