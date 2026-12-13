import json
from dataclasses import dataclass
from pathlib import Path
from .common_var import REMOVE_STATE_DIR

# JSON has no complex numbers, which a namelist can hold, so the state writes one as an object with this
# key alone, holding its real and imaginary parts
_COMPLEX = "__complex__"


def _encode(value):
    """
    Write a complex number as an object that `_decode` reads back.
    """
    if isinstance(value, complex):
        return {_COMPLEX: [value.real, value.imag]}
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _decode(obj: dict):
    """
    Read back an object written by `_encode`, and leave any other object as it is.
    """
    if obj.keys() == {_COMPLEX}:
        real, imag = obj[_COMPLEX]
        return complex(real, imag)
    return obj


def dumps_state(state: dict, **kwargs) -> str:
    """
    Write the state as JSON, including the complex numbers in it.
    """
    return json.dumps(state, default=_encode, **kwargs)


def loads_state(text: str) -> dict:
    """
    Read the state from JSON written by `dumps_state`.
    """
    return json.loads(text, object_hook=_decode)


@dataclass
class RemoveStateStore:
    """
    Record REMOVE values for each positional REMOVE marker under a specific path.
    Hence a rerun removes the same items as before.
    """

    root_dir: Path
    remove_state_dirname: str = REMOVE_STATE_DIR

    def _state_dir(self) -> Path:
        """
        State directory path.
        """
        d = self.root_dir / self.remove_state_dirname
        d.mkdir(parents=True, exist_ok=True)
        return d

    def state_path(self, branch_name: str) -> Path:
        """
        State file path for a given branch name.
        """
        return self._state_dir() / f"{branch_name}.json"

    def load_state(self, branch_name: str) -> dict:
        """
        Load state for a given branch from a file.
        """
        fpath = self.state_path(branch_name)
        if not fpath.exists():
            return {}
        return loads_state(fpath.read_text())

    def save_state(self, branch_name: str, state: dict) -> None:
        """
        Save state for a given branch to a file.
        """
        fpath = self.state_path(branch_name)
        fpath.write_text(dumps_state(state, indent=2))
