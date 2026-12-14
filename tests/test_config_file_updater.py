import errno
import json
import math
import re
from pathlib import Path
from stat import S_IMODE
from textwrap import dedent
from unittest.mock import patch

import pytest
from access.config import (
    FieldTableParser,
    FortranNMLParser,
    JSONParser,
    MOM6InputParser,
    NUOPCParser,
    NUOPCRunSeqParser,
    YAMLParser,
)

from experiment_generator.common_var import PRESERVED, REMOVED
from experiment_generator.state_store import RemoveStateStore
from experiment_generator import config_file_updater
from experiment_generator.config_file_updater import (
    ConfigFileUpdater,
    _from_fortran_text,
    _validate_single_perturbation,
    prune_empty_field_table_config,
)


@pytest.fixture
def repo_dir(tmp_path):
    repo_dir = tmp_path / "test_repo"
    repo_dir.mkdir()
    return repo_dir


def _write(repo_dir: Path, filename: str, text: str) -> Path:
    path = repo_dir / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def _read(repo_dir: Path, filename: str):
    return ConfigFileUpdater.parser_for(filename).parse((repo_dir / filename).read_text())


# --- dispatch ---


@pytest.mark.parametrize(
    "filename, parser",
    [
        ("config.yaml", YAMLParser),
        ("diagnostic_profiles/diag_table_source.yaml", YAMLParser),
        ("MOM_input", MOM6InputParser),
        ("nuopc.runconfig", NUOPCParser),
        ("ice_in", FortranNMLParser),
        ("ocean/input.nml", FortranNMLParser),
        ("atmosphere/namelists", FortranNMLParser),
        ("atmosphere/forcing.json", JSONParser),
        ("nuopc.runseq", NUOPCRunSeqParser),
        ("ocean/field_table", FieldTableParser),
    ],
)
def test_parser_for(filename, parser):
    assert isinstance(ConfigFileUpdater.parser_for(filename), parser)


@pytest.mark.parametrize("filename", ["other.json", "MOM_override", "nuopc.runseq.bak"])
def test_parser_for_unsupported_file(filename):
    assert ConfigFileUpdater.parser_for(filename) is None


def test_update_params_unsupported_file_raises(repo_dir):
    with pytest.raises(ValueError, match="No parser available"):
        ConfigFileUpdater(repo_dir).update_params({}, "other.json")


@pytest.mark.parametrize("kind", ["absolute", "parent", "directory_link"])
def test_config_file_must_stay_in_experiment_directory(repo_dir, kind):
    shared = repo_dir.parent / "shared"
    shared.mkdir()
    outside = _write(shared, "other.yaml", "queue: normal\n")
    (repo_dir / "linked_dir").symlink_to(shared, target_is_directory=True)
    paths = {"absolute": outside, "parent": "../shared/other.yaml", "directory_link": "linked_dir/other.yaml"}

    with pytest.raises(ValueError, match="experiment directory"):
        ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, paths[kind])

    assert outside.read_text() == "queue: normal\n"


def test_update_params_for_a_missing_file_reports_its_path(repo_dir):
    filename = "missing.yaml"
    path = repo_dir / filename

    with pytest.raises(FileNotFoundError) as err:
        ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, filename)

    assert err.value.filename == str(path)
    assert not path.exists()


def test_update_params_file_the_parser_cannot_read_is_named(repo_dir):
    """
    The parser's own message says where in the file it stopped, but not which file it was reading.
    """
    path = _write(repo_dir, "ice/cice_in.nml", "&grp\n  a = 1\n")  # a group that is never closed

    with pytest.raises(ValueError, match=r"ice/cice_in.nml: FortranNMLParser cannot read this file") as err:
        ConfigFileUpdater(repo_dir).update_params({"grp": {"a": 2}}, "ice/cice_in.nml")

    assert str(err.value.__cause__) in str(err.value)
    assert path.read_text() == "&grp\n  a = 1\n"


def _parsers_failing_on_read_back(calls: list):
    """A stand-in for `_new_parser`: the parser that reads the file works, the one that reads the result fails."""
    real = config_file_updater._new_parser

    class _Unreadable:
        def parse(self, text):
            raise ValueError("Unexpected character")

    def new_parser(fmt):
        calls.append(fmt)
        return real(fmt) if len(calls) == 1 else _Unreadable()

    return new_parser


def test_update_params_refuses_an_edit_that_does_not_read_back(repo_dir):
    """
    The edited text is parsed before it is written, and a file it would not read back from is left alone.
    """
    path = _write(repo_dir, "ice_in", "&grp\n  a = 1\n/\n")
    calls = []

    with patch.object(config_file_updater, "_new_parser", _parsers_failing_on_read_back(calls)):
        with pytest.raises(ValueError, match=r"ice_in: the edited file would not read back") as err:
            ConfigFileUpdater(repo_dir).update_params({"grp": {"a": 2}}, "ice_in")

    assert len(calls) == 2
    assert str(err.value.__cause__) in str(err.value)
    assert path.read_text() == "&grp\n  a = 1\n/\n"


def test_update_params_does_not_read_back_an_unchanged_file(repo_dir):
    path = _write(repo_dir, "ice_in", "&grp\n  a = 1\n/\n")
    calls = []

    with patch.object(config_file_updater, "_new_parser", _parsers_failing_on_read_back(calls)):
        ConfigFileUpdater(repo_dir).update_params({"grp": {"a": 1}}, "ice_in")

    assert len(calls) == 1
    assert path.read_text() == "&grp\n  a = 1\n/\n"


def test_saved_yaml_is_the_text_that_passed_read_back(repo_dir):
    path = _write(repo_dir, "diagnostics.yaml", "g:\n  # before first entry\n  a: 1\n")

    ConfigFileUpdater(repo_dir).update_params({"g": [3, 4]}, path.name)

    assert YAMLParser().load(path)["g"] == [3, 4]
    assert "# before first entry" in path.read_text()


# --- one generic merge for every format: update, add, REMOVE, PRESERVE ---


@pytest.mark.parametrize(
    "filename, original, params, expected",
    [
        pytest.param(
            "config.yaml",
            """# PBS configuration
jobname: test_repo
queue: normal
walltime: "01:00:00"
input:
    - /some/path/to/inputs/mom  # MOM6 inputs
    - /some/path/to/inputs/cice # CICE inputs
""",
            {
                "queue": "express",
                "walltime": "PRESERVE",
                "input": ["/new/path/to/inputs/mom", "PRESERVE"],
                "mem": "8GB",
            },
            """# PBS configuration
jobname: test_repo
queue: express
walltime: "01:00:00"
input:
    - /new/path/to/inputs/mom   # MOM6 inputs
    - /some/path/to/inputs/cice # CICE inputs
mem: 8GB
""",
            id="yaml",
        ),
        pytest.param(
            "MOM_input",
            """DT = 900.0                      !   [s]
                                ! The (baroclinic) dynamics time step.
DT_THERM = 7200.0               !   [s] default = 900.0
                                ! The thermodynamic time step.
INPUTDIR = "INPUT"
KPP%
N_SMOOTH = 1
%KPP
""",
            {"DT": 10, "DT_THERM": "REMOVE", "INPUTDIR": "PRESERVE", "KPP": {"N_SMOOTH": 2}, "USE_KPP": True},
            """DT = 10.0                      !   [s]
                                ! The (baroclinic) dynamics time step.
                                ! The thermodynamic time step.
INPUTDIR = "INPUT"
KPP%
N_SMOOTH = 2
%KPP
USE_KPP = True
""",
            id="mom6",
        ),
        pytest.param(
            "nuopc.runconfig",
            """PELAYOUT_attributes::
     atm_ntasks = 364
     atm_nthreads = 2
::

start_type: startup
stop_n: 1
""",
            {
                "PELAYOUT_attributes": {"atm_ntasks": 150, "atm_nthreads": "REMOVE", "atm_rootpe": 0},
                "start_type": "PRESERVE",
                "stop_n": 5,
            },
            """PELAYOUT_attributes::
     atm_ntasks = 150
     atm_rootpe = 0
::

start_type: startup
stop_n: 5
""",
            id="nuopc",
        ),
        pytest.param(
            "ice_in",
            """&setup_nml
  dt = 1800.0
  diagfreq = 24 ! comment
  runid = 'old'
/
""",
            {"setup_nml": {"dt": 1200, "diagfreq": "REMOVE", "runid": "PRESERVE", "use_leap_years": True}},
            """&setup_nml
  dt = 1200.0
  runid = 'old'
  use_leap_years = .true.
/
""",
            id="namelist",
        ),
        pytest.param(
            "atmosphere/forcing.json",
            json.dumps({"inputs": [{"fieldname": "tas", "filename": "INPUT/tas.nc", "cname": "tair_ai"}]}, indent=2)
            + "\n",
            {"tas": {"filename": "NEW/tas.nc", "cname": "PRESERVE", "comment": "new"}},
            json.dumps(
                {"inputs": [{"fieldname": "tas", "filename": "NEW/tas.nc", "cname": "tair_ai", "comment": "new"}]},
                indent=2,
            )
            + "\n",
            id="json",
        ),
    ],
)
def test_update_params_minimal_diff(repo_dir, filename, original, params, expected):
    path = _write(repo_dir, filename, original)

    # an untouched file is written back exactly as it was
    ConfigFileUpdater(repo_dir).update_params({}, filename, state={})
    if filename != "config.yaml":  # where jobname is always enforced
        assert path.read_text() == original

    ConfigFileUpdater(repo_dir).update_params(params, filename, state={})
    assert path.read_text() == expected
    assert not path.with_name(path.name + ".tmp").exists()


@pytest.mark.parametrize("change, written", [([1, 10, "REMOVE"], "1:10"), ([1, 10, 19, 26], "1:10:19:26")])
def test_update_params_list_length_change(repo_dir, change, written):
    """
    A list of a different length is laid out again, where it is.
    """
    _write(repo_dir, "nuopc.runconfig", "ALLCOMP_attributes::\n  ocn2glc_levels = 1:10:19\n  OCN_model = mom\n::\n")
    ConfigFileUpdater(repo_dir).update_params({"ALLCOMP_attributes": {"ocn2glc_levels": change}}, "nuopc.runconfig")
    assert (repo_dir / "nuopc.runconfig").read_text() == (
        f"ALLCOMP_attributes::\n  ocn2glc_levels = {written}\n  OCN_model = mom\n::\n"
    )


_RUNCONFIG = "DT: 900.0\nDRIVER_attributes::\n  pio_blocksize = -1\n  Verbosity = off\n::\n"
_FORCING = '{\n  "inputs": [\n    {\n      "fieldname": "tas",\n      "filename": "a.nc"\n    }\n  ]\n}\n'
_PERTURBATION = {"type": "scaling", "dimension": "constant", "value": 1, "calendar": "forcing"}


@pytest.mark.parametrize(
    "filename, text, params",
    [
        ("MOM_input", "DT = 900.0\n", {"DT": None}),
        ("nuopc.runconfig", _RUNCONFIG, {"DT": None}),
        ("nuopc.runconfig", _RUNCONFIG, {"DRIVER_attributes": {"pio_blocksize": None}}),
        ("nuopc.runconfig", _RUNCONFIG, {"DRIVER_attributes": {"levels": [1, None]}}),
        ("ice_in", "&grp\n  inner = 1\n/\n", {"grp": {"inner": None}}),
        ("ice_in", "&dynamics_nml\n  cosw = 1.0\n  sinw = 0.0\n/\n", {"dynamics_nml": {"turning_angle": None}}),
        ("atmosphere/forcing.json", _FORCING, {"tas": {"filename": None}}),
        ("atmosphere/forcing.json", _FORCING, {"tas": {"values": [[None]]}}),
        ("atmosphere/forcing.json", _FORCING, {"tas": {"perturbations": None}}),
        ("atmosphere/forcing.json", _FORCING, {"tas": {"perturbations": [{**_PERTURBATION, "comment": None}]}}),
        ("nuopc.runseq", "runSeq::\n@900\n  OCN\n@\n::\n", {"cpl_dt": None}),
        ("nuopc.runseq", "runSeq::\n@900\n  OCN\n@\n::\n", {"runseq_block": None}),
        (
            "field_table",
            '"prog_tracers","ocean_mod","temp"\nrestart_file  = a.nc\n/\n',
            {"temp": {"ocean_mod": {"prog_tracers": {"methods": [{"key": "restart_file", "value": None}]}}}},
        ),
    ],
)
def test_none_is_refused_outside_yaml_files(repo_dir, filename, text, params):
    """
    Each format has its own idea of a key with no value (a compiled default, an attribute NUOPC skips, a parameter
    MOM6 stops on), so ~ is only written to YAML files: REMOVE and PRESERVE say what is meant everywhere else.
    """
    path = _write(repo_dir, filename, text)

    with pytest.raises(ValueError, match="can only be written to a YAML file"):
        ConfigFileUpdater(repo_dir).update_params(params, filename)

    assert path.read_text() == text


def test_yaml_none_is_a_null_value(repo_dir):
    """
    A key with no value, e.g. a field of a diagnostics table.
    """
    _write(repo_dir, "diag_table_source.yaml", "fields:\n  soga:\n  thetaoga:\nmode: on\n")

    ConfigFileUpdater(repo_dir).update_params({"fields": {"total_wfo": None}, "mode": None}, "diag_table_source.yaml")

    assert _read(repo_dir, "diag_table_source.yaml") == {
        "fields": {"soga": None, "thetaoga": None, "total_wfo": None},
        "mode": None,
    }


def test_none_in_forcing_perturbations_marked_remove_is_dropped(repo_dir):
    """
    The values of a perturbation marked REMOVE are never written, so a ~ among them does not matter.
    """
    _write(repo_dir, FORCING_FILE, _FORCING)

    with pytest.warns(UserWarning, match="marked for removal"):
        ConfigFileUpdater(repo_dir).update_params(
            {"tas": {"perturbations": [{"type": REMOVED, "dimension": None, "value": None}]}}, FORCING_FILE
        )


def test_nuopc_set_and_remove(repo_dir):
    _write(repo_dir, "nuopc.runconfig", "DT: 900.0\nDRIVER_attributes::\n  pio_blocksize = -1\n  Verbosity = off\n::\n")
    updater = ConfigFileUpdater(repo_dir)

    updater.update_params({"DRIVER_attributes": {"pio_blocksize": 2}}, "nuopc.runconfig")
    assert _read(repo_dir, "nuopc.runconfig")["DRIVER_attributes"]["pio_blocksize"] == 2

    updater.update_params({"DRIVER_attributes": {"pio_blocksize": "REMOVE"}}, "nuopc.runconfig")
    assert "pio_blocksize" not in _read(repo_dir, "nuopc.runconfig")["DRIVER_attributes"]


def test_nuopc_block_left_empty_stays_in_the_file(repo_dir):
    """
    NUOPC expects to find the blocks it reads, so removing the last attribute of one keeps its header.
    """
    path = _write(repo_dir, "nuopc.runconfig", "DT: 900.0\nALLCOMP_attributes::\n  ocn_cpl_dt = 3600 # s\n::\n")

    ConfigFileUpdater(repo_dir).update_params(
        {"DT": 1800.0, "ALLCOMP_attributes": {"ocn_cpl_dt": "REMOVE"}, "NEW_attributes": {"x": 1}},
        "nuopc.runconfig",
    )

    assert path.read_text() == "DT: 1800.0\nALLCOMP_attributes::\n::\n" + "NEW_attributes::\n  x = 1\n::\n"


def test_nuopc_block_can_be_removed_as_a_whole(repo_dir):
    path = _write(repo_dir, "nuopc.runconfig", "DT: 900.0\nALLCOMP_attributes::\n  ocn_cpl_dt = 3600\n::\n")

    ConfigFileUpdater(repo_dir).update_params({"ALLCOMP_attributes": "REMOVE"}, "nuopc.runconfig")

    assert path.read_text() == "DT: 900.0\n"


# --- config.yaml ---


@pytest.mark.parametrize("line_ending", ["\n", "\r\n"])
def test_payu_yaml_update_keeps_mixed_layout_and_mode(repo_dir, line_ending):
    path = repo_dir / "config.yaml"
    original = line_ending.join(
        [
            "jobname: test_repo",
            "sync:",
            "    enabled: False  # leave intact",
            "    destination: null",
            "manifest:",
            "  reproduce:",
            "    exe: True",
            "base_date: [ 1900, 1, 1 ]",
            "queue: normal",
        ]
    ).encode()
    path.write_bytes(original)
    path.chmod(0o740)
    sibling = _write(repo_dir, "config.yaml.tmp", "existing file\n")

    ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, "config.yaml")

    assert path.read_bytes() == original.replace(b"queue: normal", b"queue: express")
    assert S_IMODE(path.stat().st_mode) == 0o740
    assert sibling.read_text() == "existing file\n"


def test_yaml_no_op_keeps_the_original_file(repo_dir):
    path = repo_dir / "config.yaml"
    original = b"jobname: test_repo\r\nflag: True\r\n"
    path.write_bytes(original)
    before = path.stat()

    ConfigFileUpdater(repo_dir).update_params({"flag": "PRESERVE"}, "config.yaml")

    assert path.read_bytes() == original
    assert path.stat().st_ino == before.st_ino


def test_symlinked_config_is_replaced_by_a_file_and_its_target_left_alone(repo_dir, tmp_path):
    """
    A configuration linked to a file outside the repository gets a file of its own, which the
    branch commits, and the file it pointed to, which other experiments may use, is unchanged.
    """
    shared = tmp_path / "shared" / "config.yaml"
    shared.parent.mkdir()
    shared.write_text("jobname: test_repo\nqueue: normal\n")
    path = repo_dir / "config.yaml"
    path.symlink_to(shared)

    ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, "config.yaml")

    assert not path.is_symlink()
    assert path.read_text() == "jobname: test_repo\nqueue: express\n"
    assert shared.read_text() == "jobname: test_repo\nqueue: normal\n"


def test_config_that_cannot_be_replaced_whole_is_left_as_it_was(repo_dir):
    """
    Where no new file can be made beside it, the file is not written over in place, where a write that
    fails would leave it cut short: the error is raised, and the file keeps its text.
    """
    path = _write(repo_dir, "config.yaml", "jobname: test_repo\nqueue: normal\n")
    before = path.stat()

    with (
        patch("tempfile.mkstemp", side_effect=PermissionError(errno.EACCES, "Permission denied")),
        pytest.raises(PermissionError),
    ):
        ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, "config.yaml")

    assert path.read_text() == "jobname: test_repo\nqueue: normal\n"
    assert path.stat().st_ino == before.st_ino


def test_yaml_jobname_warning(repo_dir):
    _write(repo_dir, "config.yaml", "jobname: existing_job_name\nqueue: normalsr\n")

    with pytest.warns(UserWarning, match="-- jobname must be the same as"):
        ConfigFileUpdater(repo_dir).update_params({"jobname": "test_jobname", "queue": "normal"}, "config.yaml")

    updated = _read(repo_dir, "config.yaml")
    assert updated["jobname"] == "test_repo"
    assert updated["queue"] == "normal"


def test_yaml_jobname_added_without_warning(repo_dir, recwarn):
    _write(repo_dir, "config.yaml", "queue: normal\n")
    ConfigFileUpdater(repo_dir).update_params({"queue": "express"}, Path("config.yaml"), state={})

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    assert (repo_dir / "config.yaml").read_text() == "queue: express\njobname: test_repo\n"


def test_yaml_jobname_matches_no_warning(repo_dir, recwarn):
    _write(repo_dir, "config.yaml", "jobname: test_repo\nqueue: normal\n")
    ConfigFileUpdater(repo_dir).update_params({"jobname": "test_repo", "queue": "express"}, "config.yaml")

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    assert (repo_dir / "config.yaml").read_text() == "jobname: test_repo\nqueue: express\n"


def test_yaml_jobname_only_in_payu_config(repo_dir):
    filename = "diagnostic_profiles/source_yaml_files/diag_table_source.yaml"
    _write(repo_dir, filename, "title: ACCESS-OM3\n")
    ConfigFileUpdater(repo_dir).update_params({"title": "test"}, filename)
    assert (repo_dir / filename).read_text() == "title: test\n"


def test_yaml_remove_top_level_key(repo_dir):
    _write(repo_dir, "config.yaml", "jobname: test_repo\nqueue: normal\ninput: /some/path\n")
    ConfigFileUpdater(repo_dir).update_params({"input": "REMOVE"}, "config.yaml")
    assert (repo_dir / "config.yaml").read_text() == "jobname: test_repo\nqueue: normal\n"


def test_yaml_shorter_list_replaces_the_old_one(repo_dir):
    """
    A list without markers is the whole new value: the old elements it leaves out are not kept.
    """
    _write(repo_dir, "config.yaml", "jobname: test_repo\ninput:\n    - a.nc\n    - b.nc\n    - c.nc\n")
    with pytest.warns(UserWarning, match=r"config\.yaml\.input: the new list .* loses \['b\.nc', 'c\.nc'\] at its end"):
        ConfigFileUpdater(repo_dir).update_params({"input": ["new.nc"]}, "config.yaml", state={})
    assert _read(repo_dir, "config.yaml")["input"] == ["new.nc"]


def test_yaml_shorter_list_with_markers_keeps_the_tail(repo_dir):
    _write(repo_dir, "config.yaml", "jobname: test_repo\ninput:\n  - a.nc\n  - b.nc\n  - c.nc\n")
    ConfigFileUpdater(repo_dir).update_params({"input": ["new.nc", PRESERVED]}, "config.yaml", state={})
    assert _read(repo_dir, "config.yaml")["input"] == ["new.nc", "b.nc", "c.nc"]


# --- Fortran namelists ---


@pytest.mark.parametrize(
    ("assignment", "change", "message"),
    [
        ("v(3:4) = 1.0, 2.0", [1.0, 2.0, 3.0], "array qualifiers"),
        ("v = 3*1.0", [2.0, 1.0, 1.0], "repeat"),
        ("v(1:2) = 1.0, 2.0", ["REMOVE", "PRESERVE"], "array qualifiers"),
        ("v = 2*1.0", ["REMOVE", "PRESERVE"], "repeat"),
    ],
)
def test_namelist_refused_list_edit_keeps_the_original_assignments(repo_dir, assignment, change, message):
    original = f"&grp\n  {assignment} ! keep this assignment\n/\n"
    path = _write(repo_dir, "ice_in", original)
    with pytest.raises(ValueError, match=rf"ice_in\.grp\.v:.*{message}"):
        ConfigFileUpdater(repo_dir).update_params({"grp": {"v": change}}, "ice_in")
    assert path.read_text() == original


@pytest.mark.parametrize(
    ("assignment", "change", "written"),
    [
        ("v = 'a', 'b'", ["REMOVE", "PRESERVE"], "v = 'b'"),
        ("v = 1, 2", [7], "v = 7"),
        ("v = 1, 2, 3", ["REMOVE", "REMOVE", "PRESERVE"], "v = 3"),
        ("v = 1, 2", ["REMOVE"], "v = 2"),
    ],
)
def test_namelist_list_edit_that_leaves_one_value_writes_it_in_place(repo_dir, assignment, change, written):
    """
    A namelist does not tell a list of one value from that value, so the value is written as a scalar,
    where the list was. A second run with the same changes merges them against the list in the file
    before the first, and so leaves the file as it is.
    """
    path = _write(repo_dir, "ice_in", f"&grp\n  {assignment} ! keep this assignment\n  w = 1\n/\n")
    state = {}
    expected = f"&grp\n  {written} ! keep this assignment\n  w = 1\n/\n"

    ConfigFileUpdater(repo_dir).update_params({"grp": {"v": change}}, "ice_in", state)
    assert path.read_text() == expected

    ConfigFileUpdater(repo_dir).update_params({"grp": {"v": change}}, "ice_in", state)
    assert path.read_text() == expected


@pytest.mark.parametrize(
    ("change", "written"),
    [
        (["PRESERVE", "PRESERVE", "PRESERVE"], "v = 1, 2, 3"),
        (["REMOVE", "PRESERVE"], "v = 2, 3"),
        (["REMOVE", "REMOVE", "REMOVE"], None),
        ([5, 6], "v = 5, 6"),
        (8, "v = 8"),
    ],
)
def test_namelist_later_run_merges_against_the_list_before_the_first(repo_dir, change, written):
    """
    After a run that left one value of `v = 1, 2, 3`, the markers of a later run still refer to the
    positions of that list.
    """
    path = _write(repo_dir, "ice_in", "&grp\n  v = 1, 2, 3\n/\n")
    state = {}
    ConfigFileUpdater(repo_dir).update_params({"grp": {"v": ["REMOVE", "REMOVE", "PRESERVE"]}}, "ice_in", state)
    assert path.read_text() == "&grp\n  v = 3\n/\n"

    ConfigFileUpdater(repo_dir).update_params({"grp": {"v": change}}, "ice_in", state)

    assert path.read_text() == ("&grp\n/\n" if written is None else f"&grp\n  {written}\n/\n")


def test_namelist_mixed_list_in_another_order_is_written_in_place(repo_dir):
    """
    A list of mixed types given its values in another order is written where it was, each value with
    its own type. `[True, 1] == [1, True]` in Python, so the text and the types are what is compared.
    """
    path = _write(repo_dir, "ice_in", "&grp\n  v = 1, .true. ! keep this assignment\n/\n")

    ConfigFileUpdater(repo_dir).update_params({"grp": {"v": [True, 1]}}, "ice_in")

    assert path.read_text() == "&grp\n  v = .true., 1 ! keep this assignment\n/\n"
    assert [type(value) for value in FortranNMLParser().parse(path.read_text())["grp"]["v"]] == [bool, int]


def test_namelist_value_of_another_type_keeps_its_place_and_comment(repo_dir):
    """
    A value of another type, here a list for a single string, is written where the old one was.
    """
    path = _write(repo_dir, "input.nml", "&grp\n  fields_in = 'single'  ! the input field\n  other = 1\n/\n")

    ConfigFileUpdater(repo_dir).update_params({"grp": {"fields_in": "'a,b', 'c'"}}, "input.nml")

    assert path.read_text() == "&grp\n  fields_in = 'a,b', 'c'  ! the input field\n  other = 1\n/\n"


def test_yaml_positional_removal_uses_the_same_baseline_on_rerun(repo_dir):
    path = _write(repo_dir, "inputs.yaml", "inputs: [a.nc, b.nc]\n")
    updater = ConfigFileUpdater(repo_dir)
    state = {}
    for _ in range(2):
        updater.update_params({"inputs": ["REMOVE"]}, "inputs.yaml", state=state)
        assert YAMLParser().parse(path.read_text())["inputs"] == ["b.nc"]


def test_namelist_group_value_must_be_dict(repo_dir):
    _write(repo_dir, "dummy.nml", "&grp\n/\n")
    updater = ConfigFileUpdater(repo_dir)

    with pytest.raises(ValueError, match="Expected dict for grp"):
        updater.update_params({"grp": 1}, "dummy.nml")

    updater.update_params({"grp": {"inner": 1}}, "dummy.nml")
    assert _read(repo_dir, "dummy.nml")["grp"]["inner"] == 1


def test_namelist_group_created_and_vars_set(repo_dir):
    _write(repo_dir, "grp.nml", "&dummy\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"ice_nml": {"A": 1, "B": 2}}, "grp.nml")

    parsed = _read(repo_dir, "grp.nml")
    assert parsed["ice_nml"]["A"] == 1
    assert parsed["ice_nml"]["B"] == 2


def test_namelist_set_and_remove(repo_dir):
    _write(repo_dir, "ice_in", "&grp\n  inner = 1\n  other = 2\n/\n")
    updater = ConfigFileUpdater(repo_dir)

    updater.update_params({"grp": {"inner": 2}}, "ice_in")
    assert _read(repo_dir, "ice_in")["grp"]["inner"] == 2

    updater.update_params({"grp": {"inner": "REMOVE"}}, "ice_in")
    assert "inner" not in _read(repo_dir, "ice_in")["grp"]


def test_namelist_group_kept_when_emptied(repo_dir):
    _write(repo_dir, "ice_in", "&grp\n  a = 1\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"grp": {"a": "REMOVE"}}, "ice_in")
    assert _read(repo_dir, "ice_in") == {"GRP": {}}


def test_namelist_keys_are_case_insensitive(repo_dir):
    _write(repo_dir, "ice_in", "&SETUP_NML\n  Diagfreq = 24\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"setup_nml": {"diagfreq": 48}}, "ice_in")
    assert (repo_dir / "ice_in").read_text() == "&SETUP_NML\n  Diagfreq = 48\n/\n"


def test_namelist_positional_remove_can_rerun_with_different_key_case(repo_dir):
    filename = "Input.nml"
    _write(repo_dir, filename, "&grp\n  v = 1, 2, 3, 4\n/\n")
    store = RemoveStateStore(repo_dir)
    updater = ConfigFileUpdater(repo_dir)

    for group, key in (("grp", "v"), ("GRP", "V")):
        state = store.load_state("perturb")
        updater.update_params({group: {key: [REMOVED, PRESERVED]}}, filename, state=state)
        store.save_state("perturb", state)
        assert _read(repo_dir, filename)["grp"]["v"] == [2, 3, 4]

    assert store.load_state("perturb") == {"Input.nml.grp.v::BASE": [1, 2, 3, 4]}


def test_namelist_positional_remove_uses_oldest_saved_case_alias(repo_dir):
    _write(repo_dir, "Input.nml", "&grp\n  v = 3, 4\n/\n")
    store = RemoveStateStore(repo_dir)
    other = {"input.nml.GRP.V::BASE": [9, 8], "config.yaml.Files::BASE": ["a.nc"]}
    store.save_state("perturb", {"Input.nml.GrP.V::BASE": [1, 2, 3, 4], "Input.nml.grp.v::BASE": [2, 3, 4], **other})

    state = store.load_state("perturb")
    ConfigFileUpdater(repo_dir).update_params({"GRP": {"V": [REMOVED, PRESERVED]}}, "Input.nml", state=state)
    store.save_state("perturb", state)

    assert _read(repo_dir, "Input.nml")["grp"]["v"] == [2, 3, 4]
    assert store.load_state("perturb") == {"Input.nml.grp.v::BASE": [1, 2, 3, 4], **other}


def test_namelist_baseline_save_failure_leaves_file_and_state_intact(repo_dir):
    filename = "input.nml"
    original = "&grp\n  v = 1, 2, 3, 4\n/\n"
    path = _write(repo_dir, filename, original)
    baseline = {"input.nml.GRP.V::BASE": [1, 2, 3, 4]}
    state = baseline.copy()

    with (
        patch("experiment_generator.config_file_updater.dumps_state", side_effect=TypeError("unsupported value")),
        pytest.raises(ValueError, match="input.nml: cannot save the positional baseline as JSON"),
    ):
        ConfigFileUpdater(repo_dir).update_params({"grp": {"v": [REMOVED, PRESERVED]}}, filename, state=state)

    assert path.read_text() == original
    assert state == baseline


def test_namelist_repeated_group_raises(repo_dir):
    path = _write(repo_dir, "input.nml", "&grp\n  a = 1\n/\n&grp\n  a = 2\n/\n")
    with pytest.raises(ValueError, match="appears more than once"):
        ConfigFileUpdater(repo_dir).update_params({"grp": {"a": 3}}, "input.nml")
    assert path.read_text() == "&grp\n  a = 1\n/\n&grp\n  a = 2\n/\n"


def test_namelist_fortran_text(repo_dir):
    _write(repo_dir, "input.nml", "&grp\n  fields_in = 'x', 'y'\n  shape = 'square'\n  flag = .false.\n/\n")
    ConfigFileUpdater(repo_dir).update_params(
        {"grp": {"fields_in": "'u_flux', 'v_flux', 'lprec'", "shape": "'slenderX1'", "flag": ".true."}},
        "input.nml",
    )
    parsed = _read(repo_dir, "input.nml")
    assert parsed["grp"]["shape"] == "slenderX1"
    assert parsed["grp"]["flag"] is True
    assert (repo_dir / "input.nml").read_text() == (
        "&grp\n  fields_in = 'u_flux', 'v_flux', 'lprec'\n  shape = 'slenderX1'\n  flag = .true.\n/\n"
    )


@pytest.mark.parametrize(
    ("before", "yaml_value", "expected"),
    [
        ("1, 1, 1", '"3*2"', [2, 2, 2]),
        ("1, 1, 1", "3*2", [2, 2, 2]),
        ("0.0, 0.0, 0.0", '"2*1.0d-1, 3.0,"', [0.1, 0.1, 3.0]),
        ("0, 0, 0", '"1, 2, 3,"', [1, 2, 3]),
        ("1, , 3", '"4, , 6"', [4, None, 6]),
        ("2*, 3", '"2*, 6"', [None, None, 6]),
        ("0, 0, 0", '"2 3 4"', [2, 3, 4]),
        ("'x', 'y', 'z'", "\"'ice' 'atm'\"", ["ice", "atm"]),
        ("'old'", "\"'REMOVE'\"", "REMOVE"),
        ("'old'", "\"'PRESERVE'\"", "PRESERVE"),
        ("'old', 'names', 'here'", "\"2*'REMOVE', 'PRESERVE',\"", ["REMOVE", "REMOVE", "PRESERVE"]),
    ],
)
def test_namelist_legacy_fortran_text_from_yaml(repo_dir, before, yaml_value, expected):
    _write(repo_dir, "input.nml", f"&grp\n  v = {before}\n/\n")
    params = YAMLParser().parse(f"grp:\n  v: {yaml_value}\n")

    ConfigFileUpdater(repo_dir).update_params(params, "input.nml")

    assert _read(repo_dir, "input.nml")["grp"].get("v") == expected


@pytest.mark.parametrize("value", ["4, , 6", "2*, 6", "4, ,"])
def test_namelist_refuses_to_introduce_unsupported_fortran_omissions(repo_dir, value):
    original = "&grp\n  v = 1, 2, 3\n/\n"
    path = _write(repo_dir, "input.nml", original)
    params = YAMLParser().parse(f'grp:\n  v: "{value}"\n')
    state = {}

    with pytest.raises(ValueError, match=r"input\.nml\.grp\.v: cannot write"):
        ConfigFileUpdater(repo_dir).update_params(params, path.name, state=state)

    assert path.read_text() == original
    assert state == {}


@pytest.mark.parametrize("fields_in", ["'u_flux', 'v_flux'", ["u_flux", "v_flux"]])
def test_namelist_shorter_list_replaces_the_old_one(repo_dir, fields_in):
    """
    A list without markers, in Fortran text or as a YAML list, is the whole new value, also over several lines.
    """
    _write(
        repo_dir,
        "input.nml",
        "&grp\n"
        "    fields_in = 'u_flux', 'v_flux', 'lprec',\n"
        "                'fprec', 'salt_flx'\n"
        "    num_fields_in = 5\n"
        "/\n",
    )
    ConfigFileUpdater(repo_dir).update_params({"grp": {"fields_in": fields_in, "num_fields_in": 2}}, "input.nml")
    assert (repo_dir / "input.nml").read_text() == (
        "&grp\n    fields_in = 'u_flux', 'v_flux'\n    num_fields_in = 2\n/\n"
    )


def test_namelist_shorter_list_with_markers_keeps_the_tail(repo_dir):
    _write(repo_dir, "ice_in", "&setup_nml\n    histfreq = 'd', 'm', 'x', 'x', 'x'\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"setup_nml": {"histfreq": ["m", PRESERVED]}}, "ice_in", state={})
    assert (repo_dir / "ice_in").read_text() == "&setup_nml\n    histfreq = 'm', 'm', 'x', 'x', 'x'\n/\n"


@pytest.mark.parametrize(
    "value, expected",
    [
        ("'slenderX1'", "slenderX1"),
        ('"it""s"', 'it"s'),
        ("'it''s, mine'", "it's, mine"),
        ("'a', 'b'", ["a", "b"]),
        ("'a,b', 'c'", ["a,b", "c"]),
        ("'it''s, mine', \"x\"", ["it's, mine", "x"]),
        # blank-separated character constants are separate values, as in a namelist
        ("'ice' 'atm'", ["ice", "atm"]),
        ("'a'  \"b\"\t2*'c'", ["a", "b", "c", "c"]),
        ("'it''s' 'x', 'y'", ["it's", "x", "y"]),
        # a doubled quote or a blank inside one string does not split it
        ("'a'' ''b'", "a' 'b"),
        ("'a b'", "a b"),
        ("1, 2.5, 3d-2, .TRUE., .f.", [1, 2.5, 0.03, True, False]),
        (" 42 ", 42),
        (".false.", False),
        ("cdf5", "cdf5"),
        ("INPUT/file.nc", "INPUT/file.nc"),
        ("a, b", "a, b"),
        ("1 + invalid", "1 + invalid"),
        ("(5.0, 6.0)", 5 + 6j),
        ("(1, 2), (3, 4)", [1 + 2j, 3 + 4j]),
        ("REMOVE", "REMOVE"),
        (5, 5),
        (["'a'"], ["'a'"]),
    ],
)
def test_from_fortran_text(value, expected):
    assert _from_fortran_text(value) == expected


@pytest.mark.parametrize(
    "value, current, expected",
    [
        # a string variable keeps the text, with or without quotes
        ("001", "square-ice", "001"),
        (".true.", "square-ice", ".true."),
        ("a, b", "square-ice", "a, b"),
        ("'slenderX1'", "square-ice", "slenderX1"),
        ("'ice' 'atm'", "ocn", ["ice", "atm"]),
        # a list of strings takes unquoted items as strings
        ("m, d, x", ["d", "m", "x"], ["m", "d", "x"]),
        ("'m,x', 1", ["d", "m"], ["m,x", "1"]),
        # a number, or a variable not in the file yet, is converted as before
        ("001", -1, 1),
        ("001", None, 1),
        ("30, 20", [48, 40], [30, 20]),
        ("(5.0, 6.0)", 1 + 2j, 5 + 6j),
        # a marker is not Fortran text, whatever the file holds
        ("REMOVE", 1.0, "REMOVE"),
        ("PRESERVE", [1, 2], "PRESERVE"),
        # text that is no number is a string where the file holds none
        ("a b", [None, None], "a b"),
    ],
)
def test_from_fortran_text_follows_the_type_in_the_file(value, current, expected):
    assert _from_fortran_text(value, current) == expected


@pytest.mark.parametrize(
    ("before", "value"),
    [
        ("1.0", "1.O"),
        ("1, 2", "1, two"),
        (".true.", "yes"),
        ("(1.0, 2.0)", "(1.0, 2.0"),
        ("1, , 3", "a b"),
        ("1.0", "2.0 / 3"),
    ],
)
def test_namelist_refuses_text_that_is_no_value_of_the_type_in_the_file(repo_dir, before, value):
    """
    Written as a string over a number, a logical or a complex number, the text would leave a file that the
    model cannot read.
    """
    original = f"&grp\n  v = {before}\n/\n"
    path = _write(repo_dir, "input.nml", original)

    with pytest.raises(ValueError, match=r"input\.nml\.grp\.v: .* is not a Fortran value of the type in the file"):
        ConfigFileUpdater(repo_dir).update_params({"grp": {"v": value}}, "input.nml")

    assert path.read_text() == original


def test_namelist_complex_values_from_fortran_text(repo_dir):
    _write(repo_dir, "input.nml", "&grp\n  c = (1.0, 2.0)  ! a complex\n  cs = (1.0, 2.0), (3.0, 4.0)\n/\n")

    ConfigFileUpdater(repo_dir).update_params(
        {"grp": {"c": "(5.0, -6.0)", "cs": "(5.0, 6.0), (7.0, 8.0), (9.0, 0.0)"}}, "input.nml"
    )

    parsed = _read(repo_dir, "input.nml")
    assert parsed["grp"]["c"] == 5 - 6j
    assert parsed["grp"]["cs"] == [5 + 6j, 7 + 8j, 9 + 0j]
    assert "! a complex" in (repo_dir / "input.nml").read_text()


def test_namelist_complex_list_keeps_its_positions_across_a_rerun(repo_dir):
    """
    The baseline of a positional edit is saved as JSON, which has no complex numbers, and read back as them.
    """
    _write(repo_dir, "input.nml", "&grp\n  c = (1.0, 2.0), (3.0, 4.0), (5.0, 6.0)\n/\n")
    store = RemoveStateStore(repo_dir)
    updater = ConfigFileUpdater(repo_dir)

    for _ in range(2):
        state = store.load_state("perturb")
        updater.update_params({"grp": {"c": [REMOVED, PRESERVED, PRESERVED]}}, "input.nml", state=state)
        store.save_state("perturb", state)
        assert _read(repo_dir, "input.nml")["grp"]["c"] == [3 + 4j, 5 + 6j]

    assert store.load_state("perturb") == {"input.nml.grp.c::BASE": [1 + 2j, 3 + 4j, 5 + 6j]}


@pytest.mark.parametrize(
    ("before", "change", "expected"),
    [
        ("'single'", "'a,b', 'c'", ["a,b", "c"]),
        ("'a', 'b'", "001", "001"),
    ],
)
def test_namelist_character_values_can_switch_between_scalar_and_list(repo_dir, before, change, expected):
    _write(repo_dir, "input.nml", f"&grp\n  fields_in = {before}\n/\n")

    ConfigFileUpdater(repo_dir).update_params({"grp": {"fields_in": change}}, "input.nml")

    assert _read(repo_dir, "input.nml")["grp"]["fields_in"] == expected


def test_namelist_text_for_string_variables(repo_dir):
    """
    The type of each variable in the file tells a string from a number, and a quoted comma stays in its string.
    """
    _write(repo_dir, "ice_in", "&grp\n  shape = 'square-ice'\n  freq = 'd', 'm', 'x'\n  n = -1\n/\n")

    ConfigFileUpdater(repo_dir).update_params({"grp": {"shape": "001", "freq": "'m,x', d, x", "n": "5"}}, "ice_in")

    assert (repo_dir / "ice_in").read_text() == "&grp\n  shape = '001'\n  freq = 'm,x', 'd', 'x'\n  n = 5\n/\n"


def test_cice_dynamics_updates_without_a_turning_angle(repo_dir):
    original = "&dynamics_nml\n  cosw = 1.0\n  sinw = 0.0\n/\n"
    path = _write(repo_dir, "ice_in", original)

    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"cosw": 0.5}}, "ice_in")

    assert path.read_text() == original.replace("cosw = 1.0", "cosw = 0.5")


def test_turning_angle_compute_and_deletes_key(repo_dir):
    _write(repo_dir, "ice_in", "&dynamics_nml\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": 30}}, "ice_in")
    parsed = _read(repo_dir, "ice_in")

    assert "turning_angle" not in parsed["dynamics_nml"]
    assert math.isclose(parsed["dynamics_nml"]["cosw"], math.cos(math.radians(30)))
    assert math.isclose(parsed["dynamics_nml"]["sinw"], math.sin(math.radians(30)))


def test_turning_angle_explicit_cos_sin_take_precedence(repo_dir):
    _write(repo_dir, "ice_in", "&dynamics_nml\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": 30, "cosw": 0.5}}, "ice_in")
    parsed = _read(repo_dir, "ice_in")

    assert parsed["dynamics_nml"]["cosw"] == 0.5
    assert math.isclose(parsed["dynamics_nml"]["sinw"], math.sin(math.radians(30)))


def test_turning_angle_is_case_insensitive_and_respects_explicit_cosw(repo_dir):
    _write(repo_dir, "ice_in", "&DYNAMICS_NML\n  COSW = 1.0\n  SINW = 0.0\n/\n")
    params = {"Dynamics_NML": {"TURNING_ANGLE": 30, "COSW": 0.5}}

    ConfigFileUpdater(repo_dir).update_params(params, "ice_in")

    parsed = _read(repo_dir, "ice_in")["dynamics_nml"]
    assert "turning_angle" not in parsed
    assert parsed["cosw"] == 0.5
    assert math.isclose(parsed["sinw"], math.sin(math.radians(30)))


def test_turning_angle_under_other_group_does_not_compute_cos_sin(repo_dir):
    _write(repo_dir, "ice_in", "&grp\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"grp": {"turning_angle": 20}}, "ice_in")
    parsed = _read(repo_dir, "ice_in")

    assert parsed["grp"]["turning_angle"] == 20
    assert "dynamics_nml" not in parsed


def test_turning_angle_remove_only_affects_dynamics_cos_sin(repo_dir):
    _write(repo_dir, "ice_in", "&grp\n  turning_angle = 1\n/\n&dynamics_nml\n  cosw = 0.5\n  sinw = 0.5\n/\n")
    updater = ConfigFileUpdater(repo_dir)

    # REMOVE under grp removes turning_angle there, and leaves cos/sin alone
    updater.update_params({"grp": {"turning_angle": "REMOVE"}}, "ice_in")
    parsed = _read(repo_dir, "ice_in")
    assert "turning_angle" not in parsed["grp"]
    assert parsed["dynamics_nml"] == {"COSW": 0.5, "SINW": 0.5}

    # REMOVE under dynamics_nml drops cos/sin, and keeps the group
    updater.update_params({"dynamics_nml": {"turning_angle": "REMOVE"}}, "ice_in")
    assert _read(repo_dir, "ice_in")["dynamics_nml"] == {}


def test_turning_angle_preserve_requires_existing_cos_sin(repo_dir):
    _write(repo_dir, "ice_in", "&dynamics_nml\n/\n")
    with pytest.raises(ValueError, match=r"ice_in\.dynamics_nml\.turning_angle: Cannot preserve turning_angle"):
        ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": "PRESERVE"}}, "ice_in")


@pytest.mark.parametrize("angle", ["25 deg", True, ".true.", float("nan"), float("inf"), [10, 20]])
def test_turning_angle_that_is_no_number_is_refused(repo_dir, angle):
    original = "&dynamics_nml\n  cosw = 1.0\n  sinw = 0.0\n/\n"
    path = _write(repo_dir, "ice_in", original)

    with pytest.raises(ValueError, match=r"ice_in\.dynamics_nml\.Turning_Angle: the turning angle must be a number"):
        ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"Turning_Angle": angle}}, "ice_in")

    assert path.read_text() == original


def test_turning_angle_preserve_keeps_existing_cos_sin(repo_dir):
    path = _write(repo_dir, "ice_in", "&dynamics_nml\n cosw = 0.1\n  sinw = 0.2\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": "PRESERVE"}}, "ice_in")
    assert path.read_text() == "&dynamics_nml\n cosw = 0.1\n  sinw = 0.2\n/\n"


def test_turning_angle_in_dynamics_non_cice_file_does_not_touch_cos_sin(repo_dir):
    path = _write(repo_dir, "input.nml", "&dynamics_nml\n  turning_angle = 10\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": 30}}, "input.nml")
    # turning_angle is never written, and cos/sin are only for CICE namelists
    assert path.read_text() == "&dynamics_nml\n  turning_angle = 10\n/\n"


def test_turning_angle_remove_when_dynamics_group_missing_is_noop(repo_dir):
    _write(repo_dir, "ice_in", "&grp\n  a = 1\n/\n")
    ConfigFileUpdater(repo_dir).update_params({"dynamics_nml": {"turning_angle": "REMOVE"}}, "ice_in")
    parsed = _read(repo_dir, "ice_in")
    # group is ensured to exist, but cosw/sinw should not appear
    assert parsed["dynamics_nml"] == {}


# --- MOM_input ---


MOM_INPUT = """DT = 900.0
MLE%
USE_BODNER23 = True             !   [Boolean] default = False
CR = 0.0625
%MLE
KPP%
N_SMOOTH = 2
ENHANCE_DIFFUSION = False
%KPP
"""


def test_mom_input_nested_parameter_is_changed_in_its_block(repo_dir, recwarn):
    _write(repo_dir, "MOM_input", MOM_INPUT)
    ConfigFileUpdater(repo_dir).update_params({"MLE": {"USE_BODNER23": False}}, "MOM_input")

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    assert (repo_dir / "MOM_input").read_text() == MOM_INPUT.replace("USE_BODNER23 = True", "USE_BODNER23 = False")


def test_mom_input_nested_parameter_is_added_to_its_block(repo_dir):
    _write(repo_dir, "MOM_input", MOM_INPUT)
    ConfigFileUpdater(repo_dir).update_params({"MLE": {"MLE_FRONT_LENGTH": 500.0}}, "MOM_input")

    assert (repo_dir / "MOM_input").read_text() == MOM_INPUT.replace("%MLE", "MLE_FRONT_LENGTH = 500.0\n%MLE")


@pytest.mark.parametrize(
    "params, message",
    [
        ({"USE_BODNER23": False}, "'USE_BODNER23' is in the MLE% block, not at the top level"),
        ({"N_SMOOTH": REMOVED}, "'N_SMOOTH' is in the KPP% block, not at the top level"),
        ({"USE_BODNER23": False, "MLE": {"USE_BODNER23": True}}, "'USE_BODNER23' is in the MLE% block"),
    ],
)
def test_mom_input_flat_parameter_held_by_a_block_is_refused(repo_dir, params, message):
    """
    Inputs written for the old parser give the parameters of a block at the top level, where MOM6 would ignore
    them: they are refused, and the file is left as it is.
    """
    path = _write(repo_dir, "MOM_input", MOM_INPUT)
    with pytest.raises(ValueError, match=message):
        ConfigFileUpdater(repo_dir).update_params(params, "MOM_input")
    assert path.read_text() == MOM_INPUT


def test_mom_input_flat_parameter_at_the_top_level_or_new_stays_there(repo_dir, recwarn):
    _write(repo_dir, "MOM_input", MOM_INPUT)
    ConfigFileUpdater(repo_dir).update_params({"DT": 1800, "NEW_PARAM": 3}, "MOM_input")

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    parsed = _read(repo_dir, "MOM_input")
    assert (parsed["DT"], parsed["NEW_PARAM"]) == (1800.0, 3)
    assert "NEW_PARAM" not in parsed["MLE"] and "NEW_PARAM" not in parsed["KPP"]


def test_mom_input_flat_parameter_in_a_block_and_at_the_top_level_is_the_top_level_one(repo_dir, recwarn):
    _write(repo_dir, "MOM_input", "CR = 1.0\nMLE%\nCR = 0.0625\n%MLE\n")
    ConfigFileUpdater(repo_dir).update_params({"CR": 2.0}, "MOM_input")

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]
    assert (repo_dir / "MOM_input").read_text() == "CR = 2.0\nMLE%\nCR = 0.0625\n%MLE\n"


def test_mom_input_flat_parameter_in_several_blocks_is_refused(repo_dir):
    text = "MLE%\nCR = 0.0625\n%MLE\nKPP%\nCR = 1.0\n%KPP\n"
    path = _write(repo_dir, "MOM_input", text)
    with pytest.raises(ValueError, match="'CR' is in the MLE%, KPP% blocks, not at the top level"):
        ConfigFileUpdater(repo_dir).update_params({"CR": 2.0}, "MOM_input")
    assert path.read_text() == text


# --- atmosphere/forcing.json ---

FORCING_FILE = "atmosphere/forcing.json"


@pytest.fixture
def forcing_path(repo_dir):
    inputs = {
        "inputs": [
            {"fieldname": "tas", "filename": "INPUT/tas.nc", "cname": "tair_ai"},
            {"fieldname": "uas", "filename": "INPUT/uas.nc", "cname": "uwnd_ai"},
        ]
    }
    return _write(repo_dir, FORCING_FILE, json.dumps(inputs, indent=2) + "\n")


def _forcing_field(forcing_path: Path, fieldname: str) -> dict:
    (field,) = [f for f in json.loads(forcing_path.read_text())["inputs"] if f["fieldname"] == fieldname]
    return field


def _pert(**kwargs) -> dict:
    return {
        "type": "scaling",
        "dimension": "temporal",
        "value": "../tas.nc",
        "calendar": "forcing",
        "comment": "x",
    } | kwargs


def test_forcing_single_perturbation_is_written_as_list(repo_dir, forcing_path):
    ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": _pert()}}, FORCING_FILE)
    assert _forcing_field(forcing_path, "tas")["perturbations"] == [_pert()]


def test_forcing_value_given_for_every_branch_is_written_as_the_value(repo_dir, forcing_path):
    """
    A field given once for every branch reaches the updater as a one-element list, e.g. `dimension: [spatial]`,
    while the two dimensions and the two files of a separable perturbation stay lists.
    """
    broadcast = {k: [v] for k, v in _pert(dimension="spatial").items()}
    separable = _pert(type="separable", dimension=["temporal", "spatial"], value=["t.nc", "s.nc"])

    ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": [broadcast, separable]}}, FORCING_FILE)

    assert _forcing_field(forcing_path, "tas")["perturbations"] == [_pert(dimension="spatial"), separable]


def test_forcing_update_fields(repo_dir, forcing_path):
    params = {
        "tas": {
            "filename": "NEW/tas_{{year}}.nc",
            "perturbations": _pert(comment="scale up"),
        },
        "uas": {
            "filename": "NEW/uas_{{year}}.nc",
            "perturbations": [
                _pert(
                    type="offset",
                    dimension=["temporal", "spatial"],
                    value=["../temporal.uas.nc", "../spatial.uas.nc"],
                    calendar="experiment",
                )
            ],
        },
    }
    ConfigFileUpdater(repo_dir).update_params(params, FORCING_FILE, state={})

    tas = _forcing_field(forcing_path, "tas")
    assert tas["filename"] == "NEW/tas_{{year}}.nc"
    assert tas["cname"] == "tair_ai"
    assert tas["perturbations"] == [_pert(comment="scale up")]
    uas = _forcing_field(forcing_path, "uas")
    assert uas["filename"] == "NEW/uas_{{year}}.nc"
    assert uas["perturbations"][0]["dimension"] == ["temporal", "spatial"]
    assert forcing_path.read_text().startswith('{\n  "inputs": [\n')


def test_forcing_list_state_is_isolated_per_field(repo_dir, forcing_path):
    for field in ("tas", "uas"):
        ConfigFileUpdater(repo_dir).update_params(
            {field: {"perturbations": [_pert(value=f"{field}-1.nc"), _pert(value=f"{field}-2.nc")]}},
            FORCING_FILE,
        )

    state = {}
    updates = {field: {"perturbations": _pert(value=f"{field}-new.nc")} for field in ("tas", "uas")}
    for _ in range(2):
        ConfigFileUpdater(repo_dir).update_params(updates, FORCING_FILE, state=state)
        for field in ("tas", "uas"):
            assert [p["value"] for p in _forcing_field(forcing_path, field)["perturbations"]] == [
                f"{field}-new.nc",
                f"{field}-2.nc",
            ]


@pytest.mark.parametrize("marker", ["PRESERVE", "REMOVE"])
def test_forcing_type_marker_keeps_its_position(repo_dir, forcing_path, marker):
    first, second = _pert(value="first.nc"), _pert(value="second.nc")
    updater = ConfigFileUpdater(repo_dir)
    updater.update_params({"tas": {"perturbations": [first, second]}}, FORCING_FILE)

    replacement = _pert(type="offset", value="new-second.nc")
    updates = {"tas": {"perturbations": [_pert(type=marker), replacement]}}
    state = {}
    for _ in range(2):
        updater.update_params(updates, FORCING_FILE, state=state)
        expected = [first, replacement] if marker == "PRESERVE" else [replacement]
        assert _forcing_field(forcing_path, "tas")["perturbations"] == expected


@pytest.mark.parametrize("marker", [REMOVED, PRESERVED])
def test_forcing_rerun_uses_originally_empty_perturbations(repo_dir, forcing_path, marker):
    # As in Example_om2_forcing.yaml, perturb_2 keeps the offset and skips the other two rows.
    offset = _pert(type="offset", dimension="spatial", value="uas.nc")
    params = {"uas": {"perturbations": [offset, {"type": marker}, {"type": marker}]}}
    store = RemoveStateStore(repo_dir)
    updater = ConfigFileUpdater(repo_dir)

    state = store.load_state("perturb_2")
    updater.update_params(params, FORCING_FILE, state=state)
    store.save_state("perturb_2", state)
    assert _forcing_field(forcing_path, "uas")["perturbations"] == [offset]
    first = forcing_path.read_bytes()

    updater.update_params(params, FORCING_FILE, state=store.load_state("perturb_2"))
    assert forcing_path.read_bytes() == first


def test_forcing_updates_legacy_single_object_as_a_list(repo_dir, forcing_path):
    original = json.loads(forcing_path.read_text())
    original["inputs"][0]["perturbations"] = _pert(comment="existing annotation")
    forcing_path.write_text(json.dumps(original))

    updates = {"tas": {"perturbations": _pert(value="new.nc", comment="PRESERVE")}}
    ConfigFileUpdater(repo_dir).update_params(updates, FORCING_FILE)
    assert _forcing_field(forcing_path, "tas")["perturbations"] == [
        _pert(value="new.nc", comment="existing annotation")
    ]


def test_forcing_fieldname_not_found_raises(repo_dir, forcing_path):
    original = forcing_path.read_text()
    with pytest.raises(ValueError, match="Did not find a valid perturbed fieldname"):
        ConfigFileUpdater(repo_dir).update_params({"not_in_file": {"filename": "x.nc"}}, FORCING_FILE)
    assert forcing_path.read_text() == original


def test_forcing_all_removed_perturbations_warn_and_skip(repo_dir, forcing_path):
    params = {
        "tas": {
            "filename": "NEW/tas.nc",
            "perturbations": [
                {"type": "REMOVE", "dimension": "REMOVE", "value": "REMOVE", "calendar": "REMOVE", "comment": "REMOVE"},
                # 'type' alone being REMOVE is enough
                _pert(type="REMOVE"),
            ],
        }
    }
    with pytest.warns(UserWarning, match="are marked for removal"):
        ConfigFileUpdater(repo_dir).update_params(params, FORCING_FILE)

    tas = _forcing_field(forcing_path, "tas")
    assert tas["filename"] == "NEW/tas.nc"
    assert "perturbations" not in tas


@pytest.mark.parametrize("empty", [{}, []])
def test_forcing_empty_perturbations_warn_and_skip(repo_dir, forcing_path, empty):
    with pytest.warns(UserWarning, match="empty 'perturbations'"):
        ConfigFileUpdater(repo_dir).update_params({"tas": {"filename": "x.nc", "perturbations": empty}}, FORCING_FILE)

    tas = _forcing_field(forcing_path, "tas")
    assert tas["filename"] == "x.nc"
    assert "perturbations" not in tas


@pytest.mark.parametrize("invalid", [42, "oops", [1, 2], [{"type": "scaling"}, "invalid"]])
def test_forcing_invalid_perturbations_type_raises(repo_dir, forcing_path, invalid):
    original = forcing_path.read_text()
    with pytest.raises(TypeError, match="must be a dict or list of dicts"):
        ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": invalid}}, FORCING_FILE)
    assert forcing_path.read_text() == original


@pytest.mark.parametrize(
    "pert",
    [
        pytest.param(_pert(type=None), id="no-type"),
        pytest.param(_pert(type=42), id="int-type"),
        pytest.param(_pert(type="nonsense"), id="wrong-type"),
        pytest.param(_pert(dimension=123), id="int-dimension"),
        pytest.param(_pert(dimension="space"), id="wrong-dimension"),
        pytest.param(_pert(dimension=["temporal", "spatial", "x"]), id="long-dimension"),
        pytest.param(_pert(calendar=""), id="empty-calendar"),
        pytest.param(_pert(calendar=None), id="no-calendar"),
        pytest.param(_pert(calendar="weird"), id="wrong-calendar"),
    ],
)
def test_forcing_invalid_perturbation_raises(repo_dir, forcing_path, pert):
    original = forcing_path.read_text()
    with pytest.raises(ValueError, match="(?i)invalid perturbation|invalid type"):
        ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": [pert]}}, FORCING_FILE)
    assert forcing_path.read_text() == original


def test_validate_single_perturbation_wrong_type():
    with pytest.raises(ValueError, match="Invalid perturbation type"):
        _validate_single_perturbation(_pert(type="nonsense"))


@pytest.mark.parametrize("preserved", ["PRESERVE", ["PRESERVE"]])
def test_forcing_preserved_perturbations_are_untouched(repo_dir, forcing_path, preserved):
    ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": [_pert()]}}, FORCING_FILE)
    ConfigFileUpdater(repo_dir).update_params({"tas": {"filename": "tas.nc", "perturbations": preserved}}, FORCING_FILE)

    tas = _forcing_field(forcing_path, "tas")
    assert tas["filename"] == "tas.nc"
    assert tas["perturbations"] == [_pert()]


def test_forcing_preserved_top_level_keys_are_untouched(repo_dir, forcing_path):
    params = {"tas": {"filename": "PRESERVE", "cname": "new_cname", "perturbations": _pert()}}
    ConfigFileUpdater(repo_dir).update_params(params, FORCING_FILE)

    tas = _forcing_field(forcing_path, "tas")
    assert tas["filename"] == "INPUT/tas.nc"
    assert tas["cname"] == "new_cname"
    assert tas["perturbations"] == [_pert()]


def test_forcing_preserves_every_existing_perturbation_by_type(repo_dir, forcing_path):
    updater = ConfigFileUpdater(repo_dir)
    perts = [_pert(value="first.nc"), _pert(value="second.nc")]
    updater.update_params({"tas": {"perturbations": perts}}, FORCING_FILE)
    original = forcing_path.read_bytes()

    updater.update_params({"tas": {"perturbations": [_pert(type=PRESERVED), _pert(type=PRESERVED)]}}, FORCING_FILE)

    assert forcing_path.read_bytes() == original


def test_forcing_perturbation_with_preserved_type_is_skipped(repo_dir, forcing_path):
    params = {
        "tas": {
            "perturbations": [
                _pert(type="PRESERVE"),
                _pert(type="offset", dimension="spatial", value="../keep.nc", calendar="experiment", comment="keep"),
            ]
        }
    }
    ConfigFileUpdater(repo_dir).update_params(params, FORCING_FILE)

    (pert,) = _forcing_field(forcing_path, "tas")["perturbations"]
    assert pert["type"] == "offset"
    assert pert["dimension"] == "spatial"
    assert pert["calendar"] == "experiment"


def test_forcing_preserved_fields_within_perturbation_are_dropped(repo_dir, forcing_path):
    ConfigFileUpdater(repo_dir).update_params({"tas": {"perturbations": [_pert(comment="PRESERVE")]}}, FORCING_FILE)

    (pert,) = _forcing_field(forcing_path, "tas")["perturbations"]
    assert "comment" not in pert
    assert pert["type"] == "scaling"
    assert pert["dimension"] == "temporal"
    assert pert["calendar"] == "forcing"


def test_forcing_no_perturbations_key(repo_dir, forcing_path):
    ConfigFileUpdater(repo_dir).update_params({"tas": {"filename": "NEW/tas.nc"}}, FORCING_FILE)

    tas = _forcing_field(forcing_path, "tas")
    assert tas == {"fieldname": "tas", "filename": "NEW/tas.nc", "cname": "tair_ai"}


def test_forcing_keeps_the_layout_of_its_lists(repo_dir):
    """
    A hand-formatted forcing.json keeps the lists it wrote on one line.
    """
    text = (
        '{\n  "inputs": [\n    {\n      "fieldname": "tas",\n      "filename": "INPUT/tas.nc",\n'
        '      "cname": "tair_ai",\n      "bounds": [1, 2]\n    }\n  ]\n}\n'
    )
    path = _write(repo_dir, FORCING_FILE, text)

    ConfigFileUpdater(repo_dir).update_params({"tas": {"cname": "tair_ai2"}}, FORCING_FILE)

    assert path.read_text() == text.replace("tair_ai", "tair_ai2")


# --- nuopc.runseq ---

RUNSEQ = "# the sequence\nrunSeq::\n@1100   \n  MED do_something   \n\n  @550\n    OCN\n  @\n@\n::\n"


def test_runseq_cpl_dt_rewrites_only_the_first_time_loop(repo_dir):
    """
    Comments, blank lines, the other lines and the trailing spaces are written as they were.
    """
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    ConfigFileUpdater(repo_dir).update_params({"cpl_dt": 10}, "nuopc.runseq")

    assert path.read_text() == RUNSEQ.replace("@1100", "@10")


@pytest.mark.parametrize("params", [{}, {"cpl_dt": PRESERVED}])
def test_runseq_without_a_change_is_left_as_it_is(repo_dir, params):
    """
    The generator gives no cpl_dt to a branch whose value is PRESERVE.
    """
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    ConfigFileUpdater(repo_dir).update_params(params, "nuopc.runseq")

    assert path.read_text() == RUNSEQ


@pytest.mark.parametrize("cpl_dt", [REMOVED, "fast", -5, True])
def test_runseq_cpl_dt_that_is_not_a_time_is_refused(repo_dir, cpl_dt):
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    with pytest.raises(ValueError, match="cpl_dt must be a number of seconds"):
        ConfigFileUpdater(repo_dir).update_params({"cpl_dt": cpl_dt}, "nuopc.runseq")

    assert path.read_text() == RUNSEQ


def test_runseq_unknown_parameter_is_refused(repo_dir):
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    with pytest.raises(ValueError, match=r"unknown parameters \['cpl_dtt'\]"):
        ConfigFileUpdater(repo_dir).update_params({"cpl_dtt": 1800}, "nuopc.runseq")

    assert path.read_text() == RUNSEQ


def test_runseq_without_a_time_loop_raises(repo_dir):
    _write(repo_dir, "nuopc.runseq", "runSeq::\n  MED do_something\n  OCN do_something\n@\n::\n")

    with pytest.raises(ValueError, match="Could not find a line beginning"):
        ConfigFileUpdater(repo_dir).update_params({"cpl_dt": 10}, "nuopc.runseq")


def test_runseq_block_replaces_the_whole_sequence(repo_dir):
    path = _write(repo_dir, "nuopc.runseq", "runSeq::\n@1100\n  MED do_something\n  OCN do_something\n@\n::\n")
    block = dedent("""
        @1.0
          MED do_something2
          OCN
        @
        """)

    ConfigFileUpdater(repo_dir).update_params({"runseq_block": block}, "nuopc.runseq")

    assert path.read_text() == "runSeq::\n@1.0\n  MED do_something2\n  OCN\n@\n::\n"


@pytest.mark.parametrize("cpl_dt", [1800, [1800]])
def test_runseq_block_and_cpl_dt_together_are_refused(repo_dir, cpl_dt):
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    with pytest.raises(ValueError, match="nuopc.runseq: give either runseq_block or cpl_dt, not both"):
        ConfigFileUpdater(repo_dir).update_params(
            {"runseq_block": "@3600\n  OCN\n@\n", "cpl_dt": cpl_dt}, "nuopc.runseq"
        )

    assert path.read_text() == RUNSEQ


def test_runseq_block_with_cpl_dt_preserved(repo_dir):
    _write(repo_dir, "nuopc.runseq", RUNSEQ)

    ConfigFileUpdater(repo_dir).update_params(
        {"runseq_block": "@3600\n  OCN\n@\n", "cpl_dt": [PRESERVED]}, "nuopc.runseq"
    )

    assert [line.strip() for line in _read(repo_dir, "nuopc.runseq")["runSeq"]] == ["@3600", "OCN", "@"]


@pytest.mark.parametrize("block", ["", "@1\n"])
def test_runseq_block_of_less_than_two_lines_is_refused(repo_dir, block):
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    with pytest.raises(ValueError, match="nuopc.runseq: runseq_block must have at least two lines"):
        ConfigFileUpdater(repo_dir).update_params({"runseq_block": block}, "nuopc.runseq")

    assert path.read_text() == RUNSEQ


def test_runseq_block_must_be_text(repo_dir):
    path = _write(repo_dir, "nuopc.runseq", RUNSEQ)

    with pytest.raises(ValueError, match="nuopc.runseq: runseq_block must be text"):
        ConfigFileUpdater(repo_dir).update_params({"runseq_block": 1800}, "nuopc.runseq")

    assert path.read_text() == RUNSEQ


# --- field_table ---


def test_field_table_updates_wombatlite_and_preserves_its_global_header(repo_dir):
    original = (
        "# WOMBATlite field table\n"
        '"namelists","ocean_mod","generic_wombatlite/*global*"\n'
        "/\n"
        '"namelists","ocean_mod","generic_wombatlite"\n'
        "no3_src_var_record = 1\n"
        "/\n"
    )
    path = _write(repo_dir, "field_table", original)
    updater = ConfigFileUpdater(repo_dir)
    updater.update_params({}, "field_table")
    assert path.read_text() == original

    methods = [{"key": "no3_src_var_record", "value": 3}]
    updates = {"generic_wombatlite": {"ocean_mod": {"namelists": {"methods": methods}}}}
    updater.update_params(updates, "field_table")

    assert path.read_text() == original.replace("no3_src_var_record = 1", "no3_src_var_record = 3")
    fields = _read(repo_dir, "field_table")["namelists"]["ocean_mod"]
    assert fields["generic_wombatlite/*global*"] == {}
    assert fields["generic_wombatlite"]["no3_src_var_record"] == 3


def test_field_table_adds_a_field_under_an_existing_type_and_model(repo_dir):
    original = '"prog_tracers","ocean_mod","temp"\n  restart_file = temp.nc\n/\n'
    path = _write(repo_dir, "field_table", original)
    methods = [{"key": "restart_file", "value": "salt.nc"}]
    update = {"salt": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    ConfigFileUpdater(repo_dir).update_params(update, "field_table")

    assert path.read_text().startswith(original)
    fields = _read(repo_dir, "field_table")["prog_tracers"]["ocean_mod"]
    assert fields["salt"]["restart_file"] == "salt.nc"


def test_field_table_positional_updates_follow_interleaved_methods(repo_dir):
    original = (
        '"prog_tracers","ocean_mod","temp"\n'
        '  "rayleigh", "A", "itable=1"\n'
        "  restart_file = old.nc\n"
        '  "rayleigh", "B", "itable=2"\n'
        "/\n"
    )
    path = _write(repo_dir, "field_table", original)
    methods = [PRESERVED, {"key": "restart_file", "value": "new.nc"}]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    ConfigFileUpdater(repo_dir).update_params(update, "field_table")

    assert path.read_text() == original.replace("old.nc", "new.nc")


def test_field_table_removing_first_record_keeps_interleaved_method_in_place(repo_dir):
    original = (
        '"prog_tracers","ocean_mod","temp"\n'
        '  "rayleigh", "A", "itable=1"\n'
        "# the restart file stays before the surviving record\n"
        "  restart_file = old.nc\n"
        '  "rayleigh", "B", "itable=2" /\n'
    )
    methods = [REMOVED, PRESERVED, {"value": "C"}]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, update, text=original)

    assert updated == original.replace('  "rayleigh", "A", "itable=1"\n', "").replace('"B"', '"C"')


def test_field_table_can_reorder_interleaved_methods(repo_dir):
    header = '"prog_tracers","ocean_mod","temp"\n'
    first = '  "rayleigh", "A", "itable=1"\n'
    second = '  "rayleigh", "B", "itable=2"\n'
    restart = "  restart_file = old.nc\n"
    methods = [
        {"key": "rayleigh", "value": "B", "params": {"itable": 2}},
        {"key": "rayleigh", "value": "A", "params": {"itable": 1}},
        {"key": "restart_file", "value": "old.nc", "params": REMOVED},
    ]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, update, text=header + first + restart + second + "/\n")

    assert updated == header + second + first + restart + "/\n"


@pytest.mark.parametrize("closer", [" /\n", "\n/\n"])
def test_field_table_keeps_a_trailing_comment_when_removing_the_last_method(repo_dir, closer):
    prefix = '"prog_tracers","ocean_mod","temp"\n  limit = 1\n# keep this comment\n'
    methods = [PRESERVED, REMOVED]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, update, text=prefix + "  runoff = 2" + closer)

    assert updated == prefix + closer.lstrip("\n")
    assert _read(repo_dir, "field_table")["prog_tracers"]["ocean_mod"]["temp"] == {"limit": 1}


def test_field_table_updates_the_first_of_two_scalar_methods_with_the_same_key(repo_dir):
    original = '"prog_tracers","ocean_mod","temp"\n  limit = 1\n  restart_file = old.nc\n  limit = 2\n/\n'
    methods = [{"value": 5}]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    assert _update_field_table(repo_dir, update, text=original) == original.replace("limit = 1", "limit = 5")


def test_field_table_adds_repeated_scalar_methods_in_the_requested_order(repo_dir):
    original = '"prog_tracers","ocean_mod","temp"\n  restart_file = temp.nc\n/\n'
    methods = [
        {"key": "limit", "value": 1},
        {"key": "restart_file", "value": "salt.nc"},
        {"key": "limit", "value": 2},
    ]
    update = {"salt": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, update, text=original)

    new_entry = '"prog_tracers","ocean_mod","salt"\n  limit = 1\n  restart_file = salt.nc\n  limit = 2\n/\n'
    assert updated == original + new_entry


def test_field_table_repeated_headers_keep_scalar_rows_across_a_rerun(repo_dir):
    header = '"prog_tracers","ocean_mod","temp"\n'
    original = header + "  limit = 1\n/\n" + header + "  limit = 2 /\n"
    path = _write(repo_dir, "field_table", original)
    methods = [REMOVED, PRESERVED, {"key": "limit", "value": 3}]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}
    updater = ConfigFileUpdater(repo_dir)
    state = {}

    for _ in range(2):
        updater.update_params(update, "field_table", state)
        assert path.read_text() == header + "/\n" + header + "  limit = 2\n  limit = 3 /\n"


def test_field_table_unwritable_new_method_leaves_file_intact(repo_dir):
    original = '"prog_tracers","ocean_mod","temp"\n  restart_file = temp.nc /\n'
    path = _write(repo_dir, "field_table", original)
    methods = [PRESERVED, {"key": "thresholds", "value": [1]}]
    update = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    with pytest.raises(ValueError, match="A new list needs at least two elements"):
        ConfigFileUpdater(repo_dir).update_params(update, "field_table")

    assert path.read_text() == original


def test_field_table_keeps_unrelated_scalar_list_methods(repo_dir):
    original = '"prog_tracers","ocean_mod","temp"\n  thresholds = 1, 2\n  restart_file = old.nc\n/\n'
    path = _write(repo_dir, "field_table", original)
    update = {
        "temp": {"ocean_mod": {"prog_tracers": {"methods": [PRESERVED, {"key": "restart_file", "value": "new.nc"}]}}}
    }

    ConfigFileUpdater(repo_dir).update_params(update, "field_table")

    assert path.read_text() == original.replace("old.nc", "new.nc")


FIELD_TABLE = """# header comment
"prog_tracers","ocean_mod","temp"
horizontal-advection-scheme = mdppm
restart_file  = ocean_temp_salt.res.nc
/

# the atmosphere
 "TRACER", "atmos_mod", "sphum"
           "longname",     "specific humidity"
       "profile_type", "fixed", "surface_value=3.e-6" /
"rayleigh_damp_table","ocean_mod","rayleigh_damp_table"
"rayleigh","Lombok","itable=36,jtable=112"
"rayleigh","Ombai","itable=44,jtable=111"
"rayleigh","Torres","itable=62,jtable=106"/
"""


def _update_field_table(repo_dir, params, text=FIELD_TABLE, state=None):
    _write(repo_dir, "field_table", text)
    ConfigFileUpdater(repo_dir).update_params(params, "field_table", {} if state is None else state)
    return (repo_dir / "field_table").read_text()


def test_the_same_update_twice_changes_nothing_more(repo_dir):
    """
    The state of the positional markers makes a second run with the same input leave the file as it is.
    """
    path = _write(
        repo_dir,
        "field_table",
        """
"prog_tracers","ocean_mod","temp"
horizontal-advection-scheme = mdppm
vertical-advection-scheme = mdppm
restart_file  = ocean_temp_salt.res.nc
ppm_hlimiter = 3
ppm_vlimiter = 3
/
# added by FRE: sphum must be present in atmos
# specific humidity for moist runs
 "TRACER", "atmos_mod", "sphum"
           "longname",     "specific humidity"
           "units",        "kg/kg"
       "profile_type", "fixed", "surface_value=3.e-6" /

"rayleigh_damp_table","ocean_mod","rayleigh_damp_table"
"rayleigh","Lombok","itable=36,jtable=112,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"
"rayleigh","Ombai","itable=44,jtable=111,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"
"rayleigh","Torres","itable=62,jtable=106,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"
"rayleigh","Torres","itable=62,jtable=107,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"
"rayleigh","Torres","itable=62,jtable=108,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"
"rayleigh","Torres","itable=62,jtable=109,ktable_1=1,ktable_2=50,rayleigh_damp_table=5400"/
""",
    )

    params = {
        "temp": {
            "ocean_mod": {
                "prog_tracers": {
                    "methods": [
                        PRESERVED,
                        PRESERVED,
                        {
                            "key": "restart_file",
                            "value": "ocean_temp_salt2.res.nc",
                        },
                        {
                            "key": "ppm_hlimiter",
                            "value": "4",
                        },
                    ]
                }
            }
        },
        "sphum": {
            "atmos_mod": {
                "TRACER": {
                    "methods": [
                        PRESERVED,
                        PRESERVED,
                        {
                            "key": "profile_type",
                            "value": "fixed",
                            "params": {"surface_value": "1.e-6"},
                        },
                    ]
                }
            }
        },
        "rayleigh_damp_table": {
            "ocean_mod": {
                "rayleigh_damp_table": {
                    "methods": [
                        PRESERVED,
                        PRESERVED,
                        PRESERVED,
                        REMOVED,
                        {
                            "key": "rayleigh",
                            "value": "Ombai",
                            "params": {
                                "itable": "0",
                                "jtable": "0",
                                "ktable_1": "0",
                                "ktable_2": "0",
                                "rayleigh_damp_table": "0",
                            },
                        },
                    ]
                }
            }
        },
    }

    state = {}

    ConfigFileUpdater(repo_dir).update_params(params, "field_table", state)
    after_first = path.read_text()

    ConfigFileUpdater(repo_dir).update_params(params, "field_table", state)

    assert path.read_text() == after_first
    assert any(key.endswith("::BASE") for key in state)


def test_prune_empty_field_table_config_deletes_empty_entries():
    config = {
        "rayleigh_damp_table": {
            "ocean_mod": {
                "rayleigh_damp_table": {"methods": []},  # now should be deleted
            }
        },
        "temp": {
            "ocean_mod": {
                "prog_tracers": {"methods": [{"key": "k", "value": "v"}]},
            }
        },
    }

    prune_empty_field_table_config(config)

    assert "rayleigh_damp_table" not in config
    assert "temp" in config
    assert "ocean_mod" in config["temp"]
    assert "prog_tracers" in config["temp"]["ocean_mod"]


def test_only_the_changed_lines_are_rewritten(repo_dir):
    """
    Comments, blank lines and the layout of the lines that stay are kept, a value in the notation of its line.
    """
    params = {
        "temp": {"ocean_mod": {"prog_tracers": {"methods": [PRESERVED, {"key": "restart_file", "value": "new.nc"}]}}},
    }

    assert _update_field_table(repo_dir, params) == FIELD_TABLE.replace("ocean_temp_salt.res.nc", "new.nc")


def test_a_method_is_removed_and_a_record_changed(repo_dir):
    params = {
        "temp": {"ocean_mod": {"prog_tracers": {"methods": [REMOVED, PRESERVED]}}},
        "rayleigh_damp_table": {
            "ocean_mod": {
                "rayleigh_damp_table": {
                    "methods": [
                        PRESERVED,
                        {"key": "rayleigh", "value": "Ombai", "params": {"itable": 45}},
                        REMOVED,
                    ]
                }
            }
        },
    }

    updated = _update_field_table(repo_dir, params)

    records = FieldTableParser().parse(updated)["rayleigh_damp_table"]["ocean_mod"]["rayleigh_damp_table"]["rayleigh"]
    assert records == [
        {"value": "Lombok", "itable": 36, "jtable": 112},
        {"value": "Ombai", "itable": 45, "jtable": 111},
    ]
    assert "horizontal-advection-scheme" not in updated
    assert updated.startswith("# header comment\n")
    assert "# the atmosphere" in updated
    assert updated.endswith('"rayleigh","Ombai","itable=45,jtable=111"/\n')


def test_a_new_entry_is_added_after_the_others(repo_dir):
    params = {"age": {"ocean_mod": {"prog_tracers": {"methods": [{"key": "restart_file", "value": "age.nc"}]}}}}

    updated = _update_field_table(repo_dir, params)

    # after the last entry of its type, written like the entry before it
    new_entry = '"prog_tracers","ocean_mod","age"\nrestart_file  = age.nc\n/\n'
    assert updated == FIELD_TABLE.replace("/\n\n# the atmosphere", "/\n" + new_entry + "\n# the atmosphere")


def test_an_entry_left_with_no_methods_is_removed(repo_dir):
    params = {"temp": {"ocean_mod": {"prog_tracers": {"methods": [REMOVED, REMOVED]}}}}

    updated = _update_field_table(repo_dir, params)

    assert "temp" not in updated
    assert "# the atmosphere" in updated
    assert "prog_tracers" not in FieldTableParser().parse(updated)


def test_a_header_is_found_in_any_case(repo_dir):
    methods = [PRESERVED, PRESERVED, {"key": "units", "value": "kg/kg"}]
    params = {"SPHUM": {"ATMOS_MOD": {"tracer": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, params)

    assert FieldTableParser().parse(updated)["tracer"]["atmos_mod"]["sphum"]["units"] == "kg/kg"
    assert updated.count('"TRACER"') == 1


def test_a_value_of_another_type_is_written_anew(repo_dir):
    params = {"temp": {"ocean_mod": {"prog_tracers": {"methods": [PRESERVED, {"key": "restart_file", "value": 5}]}}}}

    updated = _update_field_table(repo_dir, params)

    assert FieldTableParser().parse(updated)["prog_tracers"]["ocean_mod"]["temp"]["restart_file"] == 5
    assert "ocean_temp_salt.res.nc" not in updated


@pytest.mark.parametrize(
    ("before", "params", "after", "expected"),
    [
        ("", {"surface_value": 0.25}, ', "surface_value=0.25"', [{"value": "fixed", "surface_value": 0.25}]),
        (', "surface_value=0.25"', REMOVED, "", "fixed"),
    ],
)
def test_field_table_method_can_gain_or_lose_parameters(repo_dir, before, params, after, expected):
    original = '"TRACER","atmos_mod","sphum"\n  "longname", "specific humidity"\n'
    method = '  "profile_type", "fixed"'
    first = original + method + before + " /\n"
    methods = [PRESERVED, {"params": params}]
    updates = {"sphum": {"atmos_mod": {"TRACER": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, updates, text=first)

    assert updated == original + method + after + " /\n"
    assert FieldTableParser().parse(updated)["tracer"]["atmos_mod"]["sphum"]["profile_type"] == expected


def test_values_from_the_yaml_input_are_written(repo_dir):
    """
    The YAML input is loaded round-trip, so a float in it, as a method's value or as one of its parameters, is
    ruamel.yaml's ScalarFloat rather than a float.
    """
    params = YAMLParser().parse(
        "temp:\n"
        "  ocean_mod:\n"
        "    prog_tracers:\n"
        "      methods: [PRESERVE, PRESERVE, {key: min_tracer_limit, value: 0.5}]\n"
        "sphum:\n"
        "  atmos_mod:\n"
        "    TRACER:\n"
        "      methods: [PRESERVE, {key: profile_type, value: fixed, params: {surface_value: 1e-6}}]\n"
    )

    updated = _update_field_table(repo_dir, params)

    assert FieldTableParser().parse(updated)["prog_tracers"]["ocean_mod"]["temp"]["min_tracer_limit"] == 0.5
    assert '"profile_type", "fixed", "surface_value=1.e-6" /' in updated


@pytest.mark.parametrize(
    ("value", "written", "expected"),
    [
        ("12", "12", 12),
        (" 12 ", "12", 12),
        ("1e-6", "1e-6", 1e-6),
        ("'12'", "'12'", "12"),
        ("true", ".true.", True),
        ("nan", "nan", "nan"),
        ("Infinity", "Infinity", "Infinity"),
        ("1_0", "1_0", "1_0"),
        ("'REMOVE'", "REMOVE", "REMOVE"),
        (" REMOVE ", "REMOVE", "REMOVE"),
        ("'PRESERVE'", "PRESERVE", "PRESERVE"),
    ],
)
def test_strings_from_the_yaml_input_are_read_as_the_field_manager_reads_them(repo_dir, value, written, expected):
    """
    A string in the YAML input, as a method's value or as one of its parameters, stands for what the same
    text means in the file: `12` is a number and `'12'` a string, while `nan` is a string too. A marker in
    quotes is a string as well.
    """
    original = (
        '"TRACER","atmos_mod","sphum"\n  "longname", "humidity"\n  "profile_type", "fixed", "surface_value=0.25"\n'
    )
    methods = [{"key": "longname", "value": value}, {"params": {"surface_value": value}}]
    updates = {"sphum": {"atmos_mod": {"TRACER": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, updates, text=original + "/\n")

    assert updated == (
        f'"TRACER","atmos_mod","sphum"\n  "longname", "{written}"\n'
        f'  "profile_type", "fixed", "surface_value={written}"\n/\n'
    )
    entry = FieldTableParser().parse(updated)["tracer"]["atmos_mod"]["sphum"]
    assert entry["longname"] == expected
    assert entry["profile_type"] == [{"value": "fixed", "surface_value": expected}]


def test_an_update_leaves_the_other_entries_as_they_are(repo_dir):
    """
    The methods read from the file are written back as they are: `nan`, `Infinity` or `1_0` are strings to
    the field manager, even though Python reads them as numbers.
    """
    other = '"TRACER","atmos_mod","other"\n  "a", "nan"\n  "b", "1_0"\n  "c", "Infinity", "p=inf"\n/\n'
    methods = [PRESERVED, {"key": "restart_file", "value": "new.nc"}]
    params = {"temp": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}

    updated = _update_field_table(repo_dir, params, text=FIELD_TABLE + other)

    assert updated == FIELD_TABLE.replace("ocean_temp_salt.res.nc", "new.nc") + other


@pytest.mark.parametrize("block", ["REMOVE", {"methods": "REMOVE"}])
def test_field_table_removes_an_entry(repo_dir, block):
    updated = _update_field_table(repo_dir, {"sphum": {"atmos_mod": {"TRACER": block}}})

    removed = """ "TRACER", "atmos_mod", "sphum"
           "longname",     "specific humidity"
       "profile_type", "fixed", "surface_value=3.e-6" /
"""
    assert removed in FIELD_TABLE
    assert updated == FIELD_TABLE.replace(removed, "")


@pytest.mark.parametrize(
    ("field", "model", "field_type"),
    [("liq_wat", "atmos_mod", "TRACER"), ("liq_wat", "new_mod", "TRACER"), ("x", "ocean_mod", "diag_tables")],
)
def test_a_new_header_with_part_of_its_path_in_the_file(repo_dir, field, model, field_type):
    params = {field: {model: {field_type: {"methods": [{"key": "longname", "value": "cloud"}]}}}}

    updated = _update_field_table(repo_dir, params)

    assert FieldTableParser().parse(updated)[field_type][model][field] == {"longname": "cloud"}
    assert FieldTableParser().parse(updated)["prog_tracers"]["ocean_mod"]["temp"]


def test_a_method_with_and_without_parameters_is_refused(repo_dir):
    methods = [{"key": "a", "value": "x"}, {"key": "a", "value": "y", "params": {"p": 1}}]
    params = {"new": {"ocean_mod": {"prog_tracers": {"methods": methods}}}}
    methods.insert(0, {"key": "a", "value": "z", "params": {"p": 2}})

    with pytest.raises(ValueError, match="prog_tracers, ocean_mod, new: 'a' is both a method with parameters and one"):
        _update_field_table(repo_dir, params)


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"methods": [PRESERVED, "new.nc"]}, "method 2 must be a mapping with a key and a value, not 'new.nc'"),
        (
            {"methods": [PRESERVED, {"key": "restart_file", "value": REMOVED}]},
            "method 2 must be a mapping with a key and a value, not {'key': 'restart_file'}: to remove a method, put",
        ),
        ({"methods": [PRESERVED, PRESERVED, {"value": "x"}]}, "method 3 must be a mapping with a key and a value"),
        (
            {"methods": [PRESERVED, PRESERVED, {"key": "a", "value": "b", "params": [1]}]},
            "the params of method 3 must be",
        ),
        ({"methods": "x"}, "the methods must be a list, not 'x'"),
    ],
)
def test_field_table_malformed_methods_are_refused(repo_dir, block, message):
    """
    The error names the file and the entry, and the file is left as it is.
    """
    path = _write(repo_dir, "field_table", FIELD_TABLE)

    with pytest.raises(ValueError, match=rf"field_table: prog_tracers, ocean_mod, temp: {re.escape(message)}"):
        ConfigFileUpdater(repo_dir).update_params({"temp": {"ocean_mod": {"prog_tracers": block}}}, "field_table")

    assert path.read_text() == FIELD_TABLE


def test_field_table_preserved_entry_is_left_as_it_is(repo_dir):
    updated = _update_field_table(repo_dir, {"sphum": {"atmos_mod": {"TRACER": PRESERVED}}})

    assert updated == FIELD_TABLE


@pytest.mark.parametrize("block", [5, [{"key": "a", "value": "b"}]])
def test_field_table_entry_that_is_no_mapping_is_refused(repo_dir, block):
    path = _write(repo_dir, "field_table", FIELD_TABLE)

    with pytest.raises(ValueError, match="field_table: TRACER, atmos_mod, sphum: the entry must be a mapping"):
        ConfigFileUpdater(repo_dir).update_params({"sphum": {"atmos_mod": {"TRACER": block}}}, "field_table")

    assert path.read_text() == FIELD_TABLE
