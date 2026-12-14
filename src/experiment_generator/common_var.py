from collections.abc import Sequence

# Experiment specific attributes
BRANCH_KEY = "branches"
REMOVED = "REMOVE"
PRESERVED = "PRESERVE"
# Directory name to store REMOVE state files
REMOVE_STATE_DIR = ".expt_remove_states"


class _LiteralString(str):
    """A string explicitly quoted in the target format, to write as data."""


def _is_removed_str(x) -> bool:
    """
    Check if a value is the explicit delete marker ("REMOVE").

    Explicitly quoted target-format strings remain data.
    """
    return isinstance(x, str) and not isinstance(x, _LiteralString) and x == REMOVED


def _is_preserved_str(x) -> bool:
    """
    Check if a value is the explicit keep marker ("PRESERVE").

    Explicitly quoted target-format strings remain data.
    """
    return isinstance(x, str) and not isinstance(x, _LiteralString) and x == PRESERVED


def _is_seq(x) -> bool:
    """
    Check if a value is a sequence (e.g. list) but not a string.

    Returns True if `x` is a sequence and not a string, otherwise False.
    """
    return isinstance(x, Sequence) and not isinstance(x, str)
