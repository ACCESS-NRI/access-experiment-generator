"""
Configuration file updater.

Every configuration file handled here has a parser with the same interface: `parse(text)` returns a
dict that is edited in place, and `str()` of that dict is the text to write back, unchanged apart from
the edits. That covers the parsers from access-config-utils (YAML, JSON, MOM6 input, NUOPC runconfig and
run sequence, Fortran namelists and FMS field tables), so one updater serves them all: parse the file,
merge the parameters from the YAML input with `update_config_entries`, and write the file back.

YAML edits preserve the original text where the parser can apply them in place. If a local
edit cannot be applied without changing the data, the parser serializes the full YAML document.

A few files need more than that generic merge. Most have a hook that runs on the parsed file first and
says which part of it to merge which changes into:
 - `config.yaml`: `jobname` is forced to be the name of the experiment directory.
 - Fortran namelists: each group is merged on its own, so that a group left empty stays in the file for
   the model to read; CICE's `turning_angle` is converted to `cosw`/`sinw`; and a string written in
   Fortran syntax is converted to the values it stands for.
 - `nuopc.runconfig`: each block (e.g. `ALLCOMP_attributes::`) is merged on its own, so that a block left
   empty stays in the file for NUOPC to read.
 - `MOM_input`: a parameter given at the top level that the file only has in a block is refused.
 - `atmosphere/forcing.json`: each field is looked up in `inputs`, and its perturbations validated.

Two files are not a merge of the parameters at all, so they apply the parameters themselves:
 - `nuopc.runseq`: the parameters are `cpl_dt`, the new value of the first time loop, or `runseq_block`,
   a whole new run sequence.
 - `field_table`: the parameters are laid out by field, model and field type, with the methods of each
   entry as a list, and are merged on that layout before only the lines that changed are written.

A YAML null (~ or null) in the plan is only written to YAML files. Every other file refuses it: each
format has its own idea of a key with no value, and REMOVE and PRESERVE say what is meant instead.
"""

import math
import os
import re
import warnings
from collections.abc import Callable, Collection, Mapping
from copy import deepcopy
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from access.config import (
    Config,
    ConfigBlockList,
    ConfigParser,
    FieldTableParser,
    FortranNMLParser,
    JSONParser,
    MOM6InputParser,
    NUOPCParser,
    NUOPCRunSeqParser,
    YAMLParser,
)
from access.config.config_store import ConfigStore
from access.config.entry_style import probe_entry_style
from access.config.grammar_values import _infer
from access.config.tree_edits import parse_entry_nodes, splice_entry_nodes
from access.config.tree_navigation import AddParent, entries_of, entry_insertion_index, is_comment_line
from access.config.tree_reader import entry_value, read_entries
from lark import Tree
from lark.exceptions import UnexpectedInput

from .common_var import PRESERVED, REMOVED, _is_preserved_str, _is_removed_str, _LiteralString
from .state_store import dumps_state
from .utils import _positional_baseline_key, update_config_entries

# A part of a parsed file, the changes to merge into it, and the path to report them under
MergeTarget = tuple[dict, dict, str]


def _merge_at_root(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    return [(config, params, target_file)]


def _unwrap_broadcast(value):
    """Unwrap a value given once for every experiment branch where a scalar is expected."""
    if isinstance(value, list) and len(value) == 1:
        return value[0]
    return value


def _refuse_none(value, path: str) -> None:
    """
    Refuse ~ (None) in the changes to a file that is not a YAML file.
    """
    if value is None:
        raise ValueError(
            f"\n -- {path}: ~ (no value) can only be written to a YAML file: use REMOVE to remove it "
            "(the model then uses its default) or PRESERVE to keep its value"
        )
    if isinstance(value, dict):
        for key, item in value.items():
            _refuse_none(item, f"{path}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _refuse_none(item, f"{path}[{i}]")


# --- config.yaml ---


def _prepare_yaml(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    """
    Force `jobname` in payu's `config.yaml` to be the name of the experiment directory.
    """
    if Path(target_file).name != "config.yaml":
        return _merge_at_root(config, params, target_file, directory, state)

    if "jobname" in params and params["jobname"] != directory.name:
        warnings.warn(
            f"\n-- jobname must be the same as {directory.name}, hence jobname is forced to be {directory.name}!",
            UserWarning,
        )
    return [(config, {**params, "jobname": directory.name}, target_file)]


# --- Fortran namelists ---

CICE_NAMELISTS = ("cice_in.nml", "ice_in")

# Fortran constants, as they could be written in the YAML input
_FORTRAN_STRING = re.compile(r"""'((?:[^']|'')*)'|"((?:[^"]|"")*)\"""")
_FORTRAN_INTEGER = re.compile(r"[+-]?\d+")
_FORTRAN_REAL = re.compile(r"[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eEdD][+-]?\d+)?")
_FORTRAN_LOGICALS = {".true.": True, ".t.": True, ".false.": False, ".f.": False}
_FORTRAN_REPEAT = re.compile(r"(0*[1-9][0-9]*)\*(.*)", re.DOTALL)
# A quoted character constant, with an optional repeat count, as a separate value in a list
_FORTRAN_QUOTED_ITEM = re.compile(r"""(?:0*[1-9][0-9]*\*)?(?:'(?:[^']|'')*'|"(?:[^"]|"")*")""")
_FORTRAN_BLANK_SEPARATED = re.compile(rf"\s*{_FORTRAN_QUOTED_ITEM.pattern}(?:\s+{_FORTRAN_QUOTED_ITEM.pattern})+\s*")


def _fortran_constant(text: str, as_string: bool = False) -> tuple[bool, object]:
    """
    Convert the text of one Fortran constant to its Python value.

    Returns whether the text is a Fortran constant, and its value if it is. With `as_string`, for a
    variable that holds strings, unquoted text is the string it spells (e.g. `001` or `m`), not a number
    or a logical.
    """
    text = text.strip()
    match = _FORTRAN_STRING.fullmatch(text)
    if match:
        single, double = match.groups()
        quoted = single.replace("''", "'") if single is not None else double.replace('""', '"')
        return True, _LiteralString(quoted)
    if as_string:
        return True, text
    if text.lower() in _FORTRAN_LOGICALS:
        return True, _FORTRAN_LOGICALS[text.lower()]
    if _FORTRAN_INTEGER.fullmatch(text):
        return True, int(text)
    if _FORTRAN_REAL.fullmatch(text):
        return True, float(text.lower().replace("d", "e"))
    return False, text


def _split_fortran_list(text: str) -> list[str]:
    """
    Split the text of a list of Fortran constants at the commas that are not inside quotes.
    """
    items, item, quote = [], "", None
    for char in text:
        if quote:
            # a doubled quote inside a string closes and opens it again
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == ",":
            items.append(item)
            item = ""
            continue
        item += char
    return [*items, item]


def _split_blank_separated(item: str) -> list[str]:
    """
    Split quoted character constants that are separated by blanks, e.g. `'ice' 'atm'`.

    Fortran list-directed input separates values by blanks as well as by commas. A quote inside a
    string is doubled, so a single constant such as `'a'' ''b'` is never split.
    """
    if _FORTRAN_BLANK_SEPARATED.fullmatch(item):
        return _FORTRAN_QUOTED_ITEM.findall(item)
    return [item]


def _holds_strings(current) -> bool:
    """
    Whether the value in the file is a string, or a list of strings.
    """
    if isinstance(current, list):
        return bool(current) and all(isinstance(item, str) for item in current)
    return isinstance(current, str)


# The values a namelist holds besides strings: numbers, logicals (a bool is an int) and complex numbers
_NUMERIC = (int, float, complex)


def _holds_numbers(current) -> bool:
    """
    Whether the value in the file is a number, a logical or a complex number, or a list of them, which
    may have unset positions.
    """
    if isinstance(current, list):
        return any(item is not None for item in current) and all(
            item is None or isinstance(item, _NUMERIC) for item in current
        )
    return isinstance(current, _NUMERIC)


def _parse_numeric_fortran_text(text: str):
    """
    Read numeric Fortran text, such as a blank-separated array or a complex constant, with the namelist
    grammar.

    Returns None if the text is not one or more numbers, logicals or complex numbers.
    """
    if any(delimiter in text for delimiter in "&$/="):
        return None  # The text is more than the right-hand side of one assignment.

    try:
        config = FortranNMLParser().parse(f"&values\n  value = {text}\n/\n")
    except UnexpectedInput:
        return None

    value = config.get("values", {}).get("value")
    if isinstance(value, list) and all(item is None or isinstance(item, _NUMERIC) for item in value):
        return list(value)
    return value if isinstance(value, _NUMERIC) else None


def _numeric_or_text(text: str, current):
    """
    The value(s) of Fortran text that is not a list of constants, or else the text itself.

    Where the file holds numbers, the text must spell numbers too: written as a string, it would leave a
    file that the model cannot read.
    """
    value = _parse_numeric_fortran_text(text)
    if value is not None:
        return value
    if _holds_numbers(current):
        raise ValueError(f"{text!r} is not a Fortran value of the type in the file, which holds {current!r}")
    return text


def _from_fortran_text(value, current=None):
    """
    Convert a string written in Fortran syntax to the value(s) it stands for.

    Namelist values used to be written into the file as given, so the YAML input could hold the Fortran
    text itself, e.g. `fields_in: "'u_flux', 'v_flux'"`, `processor_shape: "'slenderX1'"` or
    `flag: .true.` (which YAML reads as a string). A string that is a Fortran constant, or a
    comma-separated list of them, is converted. Quoted strings can also be separated by blanks
    (e.g. `'ice' 'atm'`), as in the namelist itself. Repeat counts are expanded and a trailing comma
    terminates the list. Explicitly quoted strings keep their literal meaning through the merge.

    `current`, the value in the file, tells a string from a number: where the file holds a string,
    unquoted text is that string (e.g. `001`), and where it holds a list of strings, unquoted items are
    strings (e.g. `m, d, x`). Elsewhere, e.g. for a new variable, numbers, logicals and complex numbers
    are converted, and other text is a string. Where the file holds numbers, logicals or complex
    numbers, text that is none of them raises ValueError.
    """
    if not isinstance(value, str) or _is_removed_str(value) or _is_preserved_str(value):
        return value
    as_string = _holds_strings(current)
    items = _split_fortran_list(value)
    if len(items) > 1 and not items[-1].strip():
        items.pop()
    items = [part for item in items for part in _split_blank_separated(item)]

    repetitions = []
    for item in items:
        item = item.strip()
        repeat = _FORTRAN_REPEAT.fullmatch(item)
        if repeat and (not as_string or _FORTRAN_STRING.fullmatch(repeat[2].strip())):
            repetitions.append((int(repeat[1]), repeat[2].strip()))
        else:
            repetitions.append((1, item))

    if isinstance(current, str) and not all(_FORTRAN_STRING.fullmatch(item) for _, item in repetitions):
        # A character scalar may contain bare commas. Only an explicitly quoted list replaces it.
        return _fortran_constant(value, as_string=True)[1]

    constants = []
    for count, item in repetitions:
        if not item and not as_string and value.strip():
            # An empty item or a repeat count with no value leaves a Fortran position unset.
            constant = None
        else:
            is_constant, constant = _fortran_constant(item, as_string)
            if not is_constant:
                return _numeric_or_text(value, current)
        constants.extend([constant] * count)
    return constants[0] if len(constants) == 1 else constants


def _turning_angle_changes(config: dict, turning_angle) -> dict:
    """
    The changes to `cosw` and `sinw` in CICE's `dynamics_nml` that a `turning_angle` stands for.

    ref: https://github.com/aekiss/ensemble/blob/b27e4b7992683e4308bf630aa16da21730ccb11a/ensemble.py#L63C77-L63C89
    """
    if _is_removed_str(turning_angle):
        return {"cosw": REMOVED, "sinw": REMOVED}

    if _is_preserved_str(turning_angle):
        dyn = config.get("dynamics_nml", {})
        if "cosw" not in dyn and "sinw" not in dyn:
            raise ValueError("Cannot preserve turning_angle: no existing cosw and sinw found in `dynamics_nml`")
        return {}

    is_number = isinstance(turning_angle, (int, float)) and not isinstance(turning_angle, bool)
    if not (is_number and math.isfinite(turning_angle)):
        raise ValueError(f"the turning angle must be a number of degrees, not {turning_angle!r}")
    angle = math.radians(turning_angle)
    return {"cosw": math.cos(angle), "sinw": math.sin(angle)}


def _prepare_namelist(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    """
    Merge each namelist group on its own.

    The groups themselves are never removed, even when all their variables are, because the model
    reading the file expects to find them. A group not in the file yet is added.
    """
    # Reject nulls in the YAML plan before converting legacy text, where None is a Fortran omission.
    _refuse_none(params, target_file)
    targets = []
    for group_name, group_value in params.items():
        if not isinstance(group_value, dict):
            raise ValueError(f"Expected dict for {group_name}, got {type(group_value)}")
        if isinstance(config.get(group_name), ConfigBlockList):
            raise ValueError(
                f"\n -- {target_file}: namelist group '{group_name}' appears more than once in the file, "
                "so it is not clear which one to update!"
            )

        group = config.get(group_name) or {}
        changes = {}
        for var, value in group_value.items():
            try:
                changes[var] = _from_fortran_text(value, group.get(var))
            except ValueError as err:
                raise ValueError(f"\n -- {target_file}.{group_name}.{var}: {err}") from err

        # `turning_angle` is never written itself: in CICE namelists, it sets cosw and sinw instead
        if group_name.lower() == "dynamics_nml":
            names = {name.lower(): name for name in changes}
            angle_key = names.get("turning_angle")
            if angle_key is not None:
                turning_angle = _from_fortran_text(_unwrap_broadcast(changes.pop(angle_key)))
                _refuse_none({angle_key: turning_angle}, f"{target_file}.{group_name}")
                if target_file.endswith(CICE_NAMELISTS):
                    try:
                        derived = _turning_angle_changes(config, turning_angle)
                    except ValueError as err:
                        raise ValueError(f"\n -- {target_file}.{group_name}.{angle_key}: {err}") from err
                    # Explicit namelist variables take precedence regardless of spelling.
                    changes = {**{key: value for key, value in derived.items() if key not in names}, **changes}

        if group_name not in config:
            config[group_name] = {}
        targets.append((config[group_name], changes, f"{target_file}.{group_name}"))

    return targets


# --- nuopc.runconfig ---


def _prepare_runconfig(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    """
    Merge the changes to each block of the file (e.g. `ALLCOMP_attributes::`) on its own.

    A block is never removed for losing its last attribute, as NUOPC expects to find the blocks it reads.
    The other changes, a block not in the file yet included, are merged at the top level.
    """
    top_level = {}
    targets = []
    for key, value in params.items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            targets.append((config[key], value, f"{target_file}.{key}"))
        else:
            top_level[key] = value
    return [(config, top_level, target_file), *targets]


# --- MOM_input ---


def _blocks_holding(config: dict, key: str) -> list[str]:
    """
    The names of the parameter blocks (e.g. `MLE` for `MLE%` ... `%MLE`) that hold `key`.
    """
    return [name for name, block in config.items() if isinstance(block, dict) and key in block]


def _prepare_mom_input(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    """
    Refuse a parameter given at the top level that the file only has in a block.

    A parameter at the top level of the YAML input is a top-level parameter, and the parameters of a
    block are nested under its name, e.g. `MLE: {USE_BODNER23: false}`. The old parser did not read
    the blocks, so YAML inputs written for it give them at the top level, where they would be added
    as new parameters that MOM6 ignores, as they are outside their block.
    """
    for key, value in params.items():
        if isinstance(value, dict) or key in config:
            continue
        blocks = _blocks_holding(config, key)
        if blocks:
            raise ValueError(
                f"\n -- {target_file}: '{key}' is in the {', '.join(f'{b}%' for b in blocks)} "
                f"block{'s' if len(blocks) > 1 else ''}, not at the top level: nest it under its block, "
                f"e.g. `{blocks[0]}: {{{key}: ...}}`"
            )

    return _merge_at_root(config, params, target_file, directory, state)


# --- atmosphere/forcing.json (ACCESS-OM2) ---

ALLOWED_PERTURBATION_TYPES = {"scaling", "offset", "separable", REMOVED, PRESERVED}


def _find_matching_param_index(inputs: list, fieldname: str) -> int | None:
    """
    Locate the index of a parameter in the 'inputs' list by field name.
    """
    for i, base in enumerate(inputs):
        if base.get("fieldname") == fieldname:
            return i
    return None


def _validate_single_perturbation(pert: dict) -> None:
    """
    Validate a single perturbation dict.
    """
    if pert["type"] not in ALLOWED_PERTURBATION_TYPES:
        raise ValueError(f"Invalid perturbation type: {pert['type']}")

    dim = pert["dimension"]
    accepted_dim = (isinstance(dim, str) and dim in {"spatial", "temporal", "constant", "spatiotemporal"}) or (
        isinstance(dim, list) and dim == ["temporal", "spatial"]
    )
    if not accepted_dim:
        raise ValueError(f"Invalid perturbation dimension: {dim}")

    if pert["calendar"] not in {"forcing", "experiment"}:
        raise ValueError(f"Invalid perturbation calendar: {pert['calendar']}")


def _preprocess_perturbations(fieldname: str, updates: dict, has_perturbations: bool) -> None:
    """
    Process `updates["perturbations"]`.
    Warns and removes the key from `updates` if unsuitable.
    """
    perts = updates.get("perturbations")

    # treat empty as "no change"
    if perts in ({}, []):
        warnings.warn(
            f"-- forcing.json '{fieldname}': empty 'perturbations' provided; skipping.",
            UserWarning,
        )
        updates.pop("perturbations", None)
        return

    # accept dict -> wrap it to list[dict]
    if isinstance(perts, dict):
        perts = [perts]
    elif not isinstance(perts, list) or not all(isinstance(pert, dict) for pert in perts):
        raise TypeError(f"-- forcing.json '{fieldname}': 'perturbations' must be a dict or list of dicts")

    cleaned: list[dict | str] = []
    for p in perts:
        # A value given once for every branch arrives as a one-element list, which the merge would
        # unwrap for a key of the file but not inside a new perturbation. No field of a perturbation is
        # a one-element list (a separable one has two dimensions and two files), so unwrap it here.
        q = {key: _unwrap_broadcast(value) for key, value in p.items()}
        t_ = q.get("type")

        if _is_removed_str(t_) or _is_preserved_str(t_):
            if has_perturbations:
                # Keep the slot index for the positional merge.
                cleaned.append(t_)
            continue

        # Drop any fields set to PRESERVE within this perturbation (leave those as-is on disk)
        for k in list(q.keys()):
            if _is_preserved_str(q[k]):
                q.pop(k, None)

        if not isinstance(t_, str) or t_ not in ALLOWED_PERTURBATION_TYPES:
            raise ValueError(
                f"-- forcing.json '{fieldname}': perturbation has invalid type '{t_}'. "
                f"Allowed types: {sorted(ALLOWED_PERTURBATION_TYPES)}"
            )

        _validate_single_perturbation(q)
        cleaned.append(q)

    if not cleaned:
        warnings.warn(
            f"-- forcing.json: all perturbations for field '{fieldname}' are marked for removal; "
            "skipping perturbations.",
            UserWarning,
        )
        # Drop the key so it doesn't carry an empty/removed set forward
        updates.pop("perturbations", None)
        return

    if not all(_is_preserved_str(pert) for pert in cleaned):
        updates["perturbations"] = cleaned
    else:
        updates.pop("perturbations")


def _prepare_forcing(config: dict, params: dict, target_file: str, directory: Path, state: dict) -> list[MergeTarget]:
    """
    Merge the changes for each field into its entry in `inputs`.
    """
    targets = []
    for fieldname, field_updates in params.items():
        idx = _find_matching_param_index(config["inputs"], fieldname)
        if idx is None:
            raise ValueError("Did not find a valid perturbed fieldname!")

        field = config["inputs"][idx]
        field_path = f"{target_file}[{fieldname!r}]"
        updates = dict(field_updates)
        if "perturbations" in updates:
            perts = updates["perturbations"]
            if perts is None:
                # checked here, as an empty set of perturbations is dropped below
                _refuse_none({"perturbations": perts}, f"{target_file}.{fieldname}")
            if _is_preserved_str(perts) or (
                isinstance(perts, list) and len(perts) == 1 and _is_preserved_str(perts[0])
            ):
                # don't touch existing perts for this field
                updates.pop("perturbations")
            else:
                # A previous run may have added rows to an originally empty list.
                base_key = _positional_baseline_key(f"{field_path}.perturbations", state, None)
                baseline = state.get(base_key, field.get("perturbations"))
                _preprocess_perturbations(fieldname, updates, bool(baseline))

        # Drop any top-level keys explicitly marked PRESERVE (do not change this key)
        updates = {k: v for k, v in updates.items() if not _is_preserved_str(v)}

        if "perturbations" in updates:
            existing = field.setdefault("perturbations", [])
            if isinstance(existing, dict):
                # Older generator versions can write one perturbation as an object.
                field["perturbations"] = [existing]

        targets.append((field, updates, field_path))

    return targets


# --- nuopc.runseq ---

_TIME_LOOP = re.compile(r"@\d+(\.\d*)?")
_RUNSEQ_PARAMS = ("cpl_dt", "runseq_block")


def _apply_runseq(config: dict, params: dict, target_file: str, directory: Path, state: dict | None) -> None:
    """
    Replace the whole run sequence by `runseq_block`, or the first time loop by `@<cpl_dt>`.

    Only one of them can be given, as a `runseq_block` has time loops of its own. Nothing changes when
    neither is given, e.g. for a branch whose `cpl_dt` is PRESERVE.
    """
    unknown = [key for key in params if key not in _RUNSEQ_PARAMS]
    if unknown:
        raise ValueError(f"\n -- {target_file}: unknown parameters {unknown}, only {list(_RUNSEQ_PARAMS)} can be set")

    runseq_block = _unwrap_broadcast(params.get("runseq_block", PRESERVED))
    cpl_dt = _unwrap_broadcast(params.get("cpl_dt", PRESERVED))
    if not _is_preserved_str(runseq_block):
        if not _is_preserved_str(cpl_dt):
            raise ValueError(
                f"\n -- {target_file}: give either runseq_block or cpl_dt, not both, as the time loops of "
                "a runseq_block are its own"
            )
        if not isinstance(runseq_block, str):
            raise ValueError(f"\n -- {target_file}: runseq_block must be text")
        lines = [line.strip() for line in runseq_block.splitlines() if line.strip()]
        if len(lines) < 2:
            raise ValueError(f"\n -- {target_file}: runseq_block must have at least two lines")
        config["runSeq"] = lines
        return

    if _is_preserved_str(cpl_dt):
        return
    # the new line has to be a time loop itself, so REMOVE or a negative value are refused
    if not _TIME_LOOP.fullmatch(f"@{cpl_dt}"):
        raise ValueError(f"\n -- {target_file}: cpl_dt must be a number of seconds, not {cpl_dt!r}")

    run_sequence = config["runSeq"]
    index = next(
        (i for i, line in enumerate(run_sequence) if _TIME_LOOP.fullmatch(line.strip())),
        None,
    )
    if index is None:
        raise ValueError("Could not find a line beginning with '@<number>'in nuopc.runseq file")
    run_sequence[index] = f"@{cpl_dt}"


# --- field_table ---


def prune_empty_field_table_config(config: dict, *, keep_empty: Collection[tuple[str, str, str]] = ()) -> None:
    """
    Remove cleared entries, keeping headers that already had no methods in the file.
    """
    # config[field][model][field_type] = {"methods": [...]}
    for field in list(config.keys()):
        field_map = config[field]
        for model in list(field_map.keys()):
            model_map = field_map[model]
            for field_type in list(model_map.keys()):
                block = model_map[field_type]
                methods = block.get("methods", None)

                if not methods and (methods is None or (field, model, field_type) not in keep_empty):
                    del model_map[field_type]

            if not model_map:
                del field_map[model]
        if not field_map:
            del config[field]


def _typed(value):
    """
    Return the value a string spells in a field table, as the field manager and the parser read it (e.g.
    `1` as a number and `'1'` as a string), or the value itself.

    A string it spells is data, even one that reads as a marker once its quotes or blanks are gone, such
    as `'REMOVE'`.
    """
    if not isinstance(value, str) or _is_removed_str(value) or _is_preserved_str(value):
        return value
    typed = _infer(value.strip())
    return _LiteralString(typed) if isinstance(typed, str) else typed


def _typed_input(block):
    """
    Type the values of the methods of an entry in the YAML input as the parser types those in the file.

    Only the input is typed: the methods read from the file already hold what the parser read, and
    typing them again could change a line that the input leaves alone.
    """
    if not isinstance(block, Mapping) or not isinstance(block.get("methods"), list):
        return block
    methods = []
    for method in block["methods"]:
        if isinstance(method, Mapping):
            method = dict(method)
            if "value" in method:
                method["value"] = _typed(method["value"])
            if isinstance(method.get("params"), Mapping):
                method["params"] = {key: _typed(value) for key, value in method["params"].items()}
        methods.append(method)
    return {**block, "methods": methods}


def _written_methods(entry: Config) -> list[tuple[Tree, dict]]:
    """Read each physical row separately, including earlier assignments of a repeated key."""
    store = entry._store
    rows = []
    for node in entries_of(store.tree):
        ((key, ref),) = read_entries(Tree("block", [node]), store.ctx).items()
        value = entry_value(ref)
        if ref.collected:
            record = value[0]
            params = {k: v for k, v in record.items() if k != "value"}
            rows.append((node, {"key": key, "value": record["value"], "params": params}))
        else:
            rows.append((node, {"key": key, "value": value}))
    return rows


def _normalise_methods(methods: list) -> list[dict]:
    """
    Lay out the methods as `_written_methods` reads them, in positional order.

    Raises ValueError for a method that is not a mapping with a key and a value, e.g. a bare string or a
    method whose value is REMOVE.
    """
    if not isinstance(methods, list):
        raise ValueError(f"the methods must be a list, not {methods!r}")
    result = []
    has_params = {}
    for number, method in enumerate(methods, start=1):
        if not isinstance(method, Mapping) or "key" not in method or "value" not in method:
            raise ValueError(
                f"method {number} must be a mapping with a key and a value, not {method!r}: to remove a method, "
                "put REMOVE in its place in the list"
            )
        key, params = str(method["key"]).lower(), method.get("params") or {}
        if not isinstance(params, Mapping):
            raise ValueError(f"the params of method {number} must be a mapping, not {params!r}")
        if has_params.setdefault(key, bool(params)) != bool(params):
            raise ValueError(f"'{key}' is both a method with parameters and one without")
        row = {"key": key, "value": method["value"]}
        if params:
            row["params"] = dict(params)
        result.append(row)
    return result


def _take_method(rows: list[tuple[Tree, dict]], method: dict, *, exact: bool) -> tuple[Tree, dict] | None:
    for index, (_, original) in enumerate(rows):
        if original["key"] == method["key"] and (not exact or original == method):
            return rows.pop(index)
    return None


def _write_method(store: ConfigStore, method: dict, source: Tree | None) -> Tree:
    """Edit or add a single row through the round-trip parser in a temporary block."""
    tree = Tree("block", [deepcopy(source)] if source is not None else [])
    AddParent().visit(tree)
    row_store = ConfigStore(tree, store.ctx)
    style = probe_entry_style(store.tree, store.ctx.reconstructor)
    row_store.fallback_style = store.fallback_style if style.indent is None else style
    row = Config(row_store)
    key, value = method["key"], method["value"]
    if "params" in method:
        value = [{"value": value, **method["params"]}]
    try:
        row[key] = value
    except (TypeError, ValueError):
        if key not in row:
            raise
        # Gaining or losing parameters may require replacing a scalar with a record.
        del row[key]
        row[key] = value
    return entries_of(tree)[0]


def _sync_entry(block: Config, methods: list[dict]) -> None:
    """Write the desired sequence and keep comments and unmodified rows in the source tree."""
    existing = _written_methods(block)
    if [method for _, method in existing] == methods:
        return

    remaining = existing.copy()
    exact = [_take_method(remaining, method, exact=True) for method in methods]
    original_nodes = [node for node, _ in existing]
    updated_nodes = []
    for method, match in zip(methods, exact, strict=True):
        if match is not None:
            node = match[0]
        else:
            donor = _take_method(remaining, method, exact=False)
            source = donor[0] if donor is not None else None
            node = _write_method(block._store, method, source)
        updated_nodes.append(node)

    # A merged field can have several physical headers. Their original bodies own the rows.
    owner, key = block._parent
    bodies = [
        child
        for header in owner._store.refs[key].entry_nodes
        for child in header.children
        if isinstance(child, Tree) and child.data == "block"
    ]
    _replace_method_rows(block._store, bodies, original_nodes, updated_nodes)


def _replace_method_rows(store: ConfigStore, bodies: list[Tree], original: list[Tree], updated: list[Tree]) -> None:
    """Apply ordered edits at source row positions, including across repeated field headers."""
    matcher = SequenceMatcher(None, [id(node) for node in original], [id(node) for node in updated], autojunk=False)
    before = {}
    replacements = {}
    tail = []
    for _, src_start, src_end, dst_start, dst_end in matcher.get_opcodes():
        old, new = original[src_start:src_end], updated[dst_start:dst_end]
        for index, node in enumerate(old):
            replacements[id(node)] = new[index] if index < len(new) else None
        if len(new) > len(old):
            extra = new[len(old) :]
            if src_end < len(original):
                before[id(original[src_end])] = extra
            else:
                tail = extra

    for body in bodies:
        children = []
        for child in body.children:
            children.extend(before.get(id(child), ()))
            replacement = replacements.get(id(child), child)
            if replacement is not None:
                children.append(replacement)
        body.children.clear()
        splice_entry_nodes(body, children, 0)
        if body is bodies[-1]:
            splice_entry_nodes(body, tail, entry_insertion_index(body))
        if body.children and is_comment_line(body.children[-1]):
            closer = body.parent.children[-1].children[0]
            if closer.data == "inline_close":
                # An inline slash needs its own line once a comment becomes the last row.
                newline = parse_entry_nodes(store.ctx.lark, "block", str(closer.children[-1]))
                splice_entry_nodes(body, newline, len(body.children))


def _sync(config: dict, wanted: dict, spelling: dict) -> None:
    """
    Make the headers of the file those of `wanted`: remove the ones that went, change the
    ones that stay, and add the new ones after the last.
    """
    for field_type, model, field in [
        (field_type, model, field)
        for field_type, models in config.items()
        for model, fields in models.items()
        for field in fields
    ]:
        if (field_type, model, field) not in wanted:
            # deleting the last entry of a model or a type takes the empty block with it
            del config[field_type][model][field]

    for field_type, model, field in wanted:
        key = (field_type, model, field)
        type_name, model_name, field_name = spelling.get(key, key)
        if field_type not in config:
            config[type_name] = {model_name: {field_name: {}}}
        elif model not in config[field_type]:
            config[field_type][model_name] = {field_name: {}}
        elif field not in config[field_type][model]:
            config[field_type][model][field_name] = {}

    for (field_type, model, field), methods in wanted.items():
        _sync_entry(config[field_type][model][field], methods)


def _apply_field_table(config: dict, params: dict, target_file: str, directory: Path, state: dict | None) -> None:
    """
    Merge the parameters, laid out as `{field: {model: {field_type: {"methods": [...]}}}}` with each method
    a line of the entry in the order of the file, into the field table.
    """
    # The parser reads the names of a header in lower case, as the field manager does.
    spelling = {}  # the names as written in the input, for a header that is not in the file yet
    changes: dict = {}
    for field, models in params.items():
        for model, field_types in models.items():
            for field_type, block in field_types.items():
                if not (isinstance(block, Mapping) or _is_removed_str(block) or _is_preserved_str(block)):
                    raise ValueError(
                        f"\n -- {target_file}: {field_type}, {model}, {field}: the entry must be a mapping, as "
                        f"{{methods: [...]}}, or REMOVE or PRESERVE, not {block!r}"
                    )
                names = tuple(name.lower() for name in (field, model, field_type))
                spelling[(names[2], names[1], names[0])] = (field_type, model, field)
                changes.setdefault(names[0], {}).setdefault(names[1], {})[names[2]] = _typed_input(block)

    view: dict = {}
    empty_headers = set()
    for field_type, models in config.items():
        for model, fields in models.items():
            for field, entry in fields.items():
                methods = [method for _, method in _written_methods(entry)]
                view.setdefault(field, {}).setdefault(model, {})[field_type] = {"methods": methods}
                if not entry:
                    empty_headers.add((field, model, field_type))

    update_config_entries(view, changes, pop_key=True, path=target_file, state=state)
    prune_empty_field_table_config(view, keep_empty=empty_headers)

    wanted = {}
    for field, models in view.items():
        for model, field_types in models.items():
            for field_type, block in field_types.items():
                try:
                    wanted[(field_type, model, field)] = _normalise_methods(block["methods"])
                except ValueError as err:
                    raise ValueError(f"\n -- {target_file}: {field_type}, {model}, {field}: {err}") from err
    _sync(config, wanted, spelling)


# --- the updater ---


@dataclass(frozen=True)
class _Format:
    matches: Callable[[str], bool]
    parser: type
    prepare: Callable[[dict, dict, str, Path, dict], list[MergeTarget]] = _merge_at_root
    # takes the place of `prepare` and the generic merge, for a file whose parameters are not a merge
    apply: Callable[[dict, dict, str, Path, dict | None], None] | None = None
    # whether ~ (None) can be written, as a null value
    accepts_none: bool = False


def _is_namelist(filename: str) -> bool:
    return filename.endswith("_in") or filename.endswith(".nml") or os.path.basename(filename) == "namelists"


_FORMATS = (
    _Format(_is_namelist, FortranNMLParser, _prepare_namelist),
    _Format(lambda filename: filename.endswith(".yaml"), YAMLParser, _prepare_yaml, accepts_none=True),
    _Format(lambda filename: filename == "nuopc.runconfig", NUOPCParser, _prepare_runconfig),
    _Format(lambda filename: filename == "MOM_input", MOM6InputParser, _prepare_mom_input),
    _Format(lambda filename: filename == "atmosphere/forcing.json", JSONParser, _prepare_forcing),
    _Format(lambda filename: filename == "nuopc.runseq", NUOPCRunSeqParser, apply=_apply_runseq),
    _Format(lambda filename: filename.endswith("field_table"), FieldTableParser, apply=_apply_field_table),
)


def _new_parser(fmt: _Format):
    """A parser for the format, which takes a value of another type where the old one was."""
    return fmt.parser(type_changes="any") if issubclass(fmt.parser, ConfigParser) else fmt.parser()


def _format_for(filename: str) -> _Format | None:
    return next((fmt for fmt in _FORMATS if fmt.matches(filename)), None)


def _configuration_path(directory: Path, filename: str) -> Path:
    """Keep the write destination inside the experiment, including through directory links."""
    relative = Path(filename)
    path = directory / relative
    # The final component may be a shared file link. Saving replaces that link in its parent.
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or not path.parent.resolve().is_relative_to(directory.resolve())
    ):
        raise ValueError(f"{filename}: expected a relative path inside the experiment directory")
    return path


class ConfigFileUpdater:
    """
    Updates any configuration file that one of the parsers can read.
    """

    def __init__(self, directory: Path) -> None:
        """
        Initialise the updater with the experiment directory.
        """
        self.directory = Path(directory)

    @staticmethod
    def parser_for(filename: str):
        """
        Return the parser for a configuration file, or None if there is no parser for it.
        """
        fmt = _format_for(str(filename))
        return None if fmt is None else _new_parser(fmt)

    def update_params(self, param_dict: dict, target_file: str, state: dict | None = None) -> None:
        """
        Update a configuration file with the parameters from the YAML input, and overwrite it.

        Args:
            param_dict (dict): Parameters to update, add or remove ("REMOVE"), nested as in the file.
            target_file (str): Path of the file, relative to the experiment directory.
            state (dict | None): State of positional REMOVE markers, see `update_config_entries`.
        """
        filename = str(target_file)
        fmt = _format_for(filename)
        if fmt is None:
            raise ValueError(f"No parser available for {filename}")

        is_namelist = fmt.parser is FortranNMLParser
        saved_state = state if is_namelist else None
        if saved_state is not None:
            state = saved_state.copy()

        path = _configuration_path(self.directory, filename)
        try:
            config = _new_parser(fmt).load(path)
        except OSError:
            raise
        except Exception as err:
            # reported as the other errors of the updater are, saying that the file is left as it is
            raise ValueError(
                f"\n -- {filename}: {fmt.parser.__name__} cannot read this file, so it is not changed:\n{err}"
            ) from err
        original = path.read_bytes()

        if fmt.apply is not None:
            _refuse_none(param_dict, filename)
            fmt.apply(config, param_dict, filename, self.directory, state)
        else:
            case_insensitive_state_prefix = f"{filename}." if is_namelist else None
            if state is None:
                state = {}
            for base, changes, change_path in fmt.prepare(config, param_dict, filename, self.directory, state):
                # the changes as they will be written, e.g. without the perturbations marked REMOVE
                if not (fmt.accepts_none or is_namelist):
                    _refuse_none(changes, change_path)
                update_config_entries(
                    base,
                    changes,
                    pop_key=True,
                    path=change_path,
                    state=state,
                    case_insensitive_state_prefix=case_insensitive_state_prefix,
                )

        if saved_state is not None:
            try:
                dumps_state(state)
            except TypeError as err:
                raise ValueError(f"\n -- {filename}: cannot save the positional baseline as JSON: {err}") from err

        text = str(config)
        if text.encode("utf-8") != original:
            # Refuse an edit that gives text the parser does not read back, rather than leave a file that
            # the model cannot read. access-config-utils checks what it writes in place, but not the text
            # that a deletion (REMOVE) leaves, which could be unreadable before 1.0 (access-config-utils#113).
            try:
                _new_parser(fmt).parse(text)
            except Exception as err:
                raise ValueError(
                    f"\n -- {filename}: the edited file would not read back, so it is not changed:\n{err}"
                ) from err
            # save writes the text checked above. An edited symlink is replaced by a file of its own,
            # without writing to the file it points to.
            config.save(path, follow_symlinks=False, atomic=True)
        if saved_state is not None:
            saved_state.clear()
            saved_state.update(state)
