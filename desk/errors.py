"""Failures the desk stops on. None of these carry key material."""


class DeskError(Exception):
    """Base error. Messages are safe to print."""


class HardStop(DeskError):
    """The desk must not plan or record anything else in this process."""


class NoTrade(DeskError):
    """This plan must not become an order."""


class ToolBroken(NoTrade):
    """A public data source failed. No proof, so no trade."""


class TransportError(ToolBroken):
    """The network call did not return a usable body."""


class InvalidTransition(DeskError):
    """The state machine rejected this move."""


class SeparationOfDuties(DeskError):
    """The actor who spotted a plan, or the wrong role, tried to approve it."""


class AlreadySubmitted(DeskError):
    """A signature was already recorded. There is no second submit."""


class ConfigError(DeskError):
    """The settings file is missing a bound or breaks its own caps."""


class JournalCorrupt(DeskError):
    """The append-only journal failed its hash chain."""
