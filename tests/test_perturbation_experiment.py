import pytest
from pathlib import Path
from conftest import DummyBranch, DummyIndex
import experiment_generator.perturbation_experiment as pert_exp
from experiment_generator.perturbation_experiment import ExperimentDefinition as ed
from experiment_generator.config_file_updater import ConfigFileUpdater
from experiment_generator.experiment_generator import VALID_MODELS


@pytest.fixture
def indata():
    return {
        "repository_directory": "test_repo",
        "control_branch_name": "control_branch",
        "keep_uuid": True,
        "model_type": VALID_MODELS[0],
    }


@pytest.fixture
def checkout_recorder(patch_git, monkeypatch):
    calls = []

    def _recorder(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(pert_exp, "checkout_branch", _recorder, raising=True)
    return calls


def test_manage_control_expt_without_control_warn_skip(tmp_repo_dir, indata, patch_git):
    """
    Test that manage_control_expt skips if control branch is not set.
    """
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    with pytest.warns(UserWarning):
        expt.manage_control_expt()

    assert patch_git.commits == []


def test_manage_perturb_expt_warns_no_perturbation_block(tmp_repo_dir, indata, patch_git):
    """
    Test that manage_perturb_expt raises a warning if no perturbation block is provided.
    """
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    with pytest.warns(UserWarning):
        expt.manage_perturb_expt()

    assert patch_git.commits == []


def test_collect_defs_warns_and_skips_block_without_branches(tmp_repo_dir, indata, patch_git):
    """
    Test that collect_defs warns and skips blocks without branches.
    """
    perturb_block = {
        "Parameter_block1": {
            "config.yaml": {"queue": "normal"},
            "ice_in": {"diagfreq": 720},
        }
    }

    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "Perturbation_Experiment": perturb_block}
    )

    with pytest.warns(UserWarning):
        expt._collect_experiment_definitions(perturb_block)

    assert patch_git.commits == []


@pytest.mark.parametrize(
    ("filename", "original", "params", "expected"),
    [
        ("nuopc.runseq", "runSeq::\n@900\n  OCN\n@\n::\n", {"cpl_dt": [1800]}, "@1800"),
        (
            "nuopc.runseq",
            "runSeq::\n@900\n  OCN\n@\n::\n",
            {"runseq_block": ["@1800\n  ICE\n@"]},
            "ICE",
        ),
        (
            "ice_in",
            "&dynamics_nml\n  cosw = 1.0\n  sinw = 0.0\n/\n",
            {"dynamics_nml": {"turning_angle": [90]}},
            "sinw = 1.0",
        ),
        (
            "input.nml",
            "&grp\n  flag = .true.\n/\n",
            {"grp": {"flag": [".false."]}},
            "flag = .false.",
        ),
        (
            "input.nml",
            "&grp\n  flag = .true.\n/\n",
            {"grp": {"flag": [".false.", ".false."]}},
            "flag = .false.",
        ),
        (
            "input.nml",
            "&grp\n  restart_period = 1, 0, 0\n/\n",
            {"grp": {"restart_period": ["0, 0, 86400"]}},
            "restart_period = 0, 0, 86400",
        ),
        (
            "input.nml",
            "&grp\n  v = 1, 2, 3\n/\n",
            {"grp": {"v": [5]}},
            "v = 5\n",
        ),
        (
            "input.nml",
            "&grp\n  v = 1, 2, 3\n/\n",
            {"grp": {"v": [5, 5]}},
            "v = 5\n",
        ),
        (
            "input.nml",
            "&grp\n  v = .false., .false.\n/\n",
            {"grp": {"v": [True]}},
            "v = .true.\n",
        ),
        (
            "input.nml",
            "&grp\n  labels = 'on', 'off'\n/\n",
            {"grp": {"labels": [[".false.", ".true."]]}},
            "labels = '.false.', '.true.'",
        ),
        (
            "input.nml",
            "&grp\n  v = 1, 2, 3\n/\n",
            {"grp": {"v": [["REMOVE"]]}},
            "v = 2, 3",
        ),
    ],
)
def test_broadcast_scalars_reach_format_specific_hooks(tmp_repo_dir, indata, filename, original, params, expected):
    path = tmp_repo_dir / filename
    perturbations = {"case": {"branches": ["first", "second"], filename: params}}
    experiment = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)

    for definition in experiment._collect_experiment_definitions(perturbations):
        path.write_text(original)
        experiment._apply_updates(definition.file_params)
        assert expected in path.read_text()


@pytest.mark.parametrize("v", ["REMOVE", ["REMOVE"], ["REMOVE", "REMOVE"], ["REMOVE", 5]])
def test_a_branch_given_remove_drops_the_whole_namelist_array(tmp_repo_dir, indata, v):
    """
    REMOVE for a branch drops the variable, whatever the other branches are given: a list of the same
    value for every branch is that value, as a broadcast list is.
    """
    path = tmp_repo_dir / "input.nml"
    perturbations = {"case": {"branches": ["first", "second"], "input.nml": {"grp": {"v": v, "w": 4}}}}
    experiment = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)

    first = experiment._collect_experiment_definitions(perturbations)[0]
    path.write_text("&grp\n  v = 1, 2, 3\n  w = 1\n/\n")
    experiment._apply_updates(first.file_params)

    assert path.read_text() == "&grp\n  w = 4\n/\n"


def test_a_list_of_markers_for_every_branch_edits_the_namelist_array(tmp_repo_dir, indata):
    """
    Given to every branch as a list of lists, a list of markers drops or keeps elements of the array.
    """
    path = tmp_repo_dir / "input.nml"
    perturbations = {"case": {"branches": ["first", "second"], "input.nml": {"grp": {"v": [["REMOVE", "PRESERVE"]]}}}}
    experiment = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)

    for definition in experiment._collect_experiment_definitions(perturbations):
        path.write_text("&grp\n  v = 1, 2, 3\n/\n")
        experiment._apply_updates(definition.file_params)

        assert path.read_text() == "&grp\n  v = 2, 3\n/\n"


@pytest.mark.parametrize(
    ("markers", "expected"),
    [
        (["REMOVE"], [None]),
        (["REMOVE"], [None, None]),
        (["REMOVE", "PRESERVE"], [None, [1, 10, 19]]),
        (["REMOVE", "REMOVE"], [None, None]),
        ([["REMOVE"]], [[10, 19], [10, 19]]),
    ],
)
def test_runconfig_branch_removal_and_positional_removal(tmp_repo_dir, indata, markers, expected):
    path = tmp_repo_dir / "nuopc.runconfig"
    params = {"ALLCOMP_attributes": {"ocn2glc_levels": markers}}
    branches = [f"branch_{i}" for i in range(len(expected))]
    plan = {"case": {"branches": branches, path.name: params}}
    experiment = pert_exp.PerturbationExperiment(tmp_repo_dir, indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)
    parser = ConfigFileUpdater.parser_for(path.name)
    results = []

    for definition in experiment._collect_experiment_definitions(plan):
        path.write_text("ALLCOMP_attributes::\n  ocn2glc_levels = 1:10:19\n::\n")
        experiment._apply_updates(definition.file_params)
        results.append(parser.load(path)["ALLCOMP_attributes"].get("ocn2glc_levels"))

    assert results == expected


@pytest.mark.parametrize(("counts", "expected"), [([240, 480], [240, 480]), (["PRESERVE", 480], [120, 480])])
def test_mixed_submodels_selects_the_ocean_count_for_each_branch(tmp_repo_dir, indata, counts, expected):
    path = tmp_repo_dir / "config.yaml"
    submodels = [["PRESERVE", {"ncpus": counts}, "PRESERVE"]]
    plan = {"case": {"branches": ["first", "second"], path.name: {"submodels": submodels}}}
    experiment = pert_exp.PerturbationExperiment(tmp_repo_dir, indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)
    parser = ConfigFileUpdater.parser_for(path.name)

    definitions = experiment._collect_experiment_definitions(plan)
    for definition, ocean in zip(definitions, expected, strict=True):
        path.write_text("submodels:\n  - ncpus: 1\n  - ncpus: 120\n  - ncpus: 12\n")
        experiment._apply_updates(definition.file_params)
        assert [model["ncpus"] for model in parser.load(path)["submodels"]] == [1, ocean, 12]


def test_per_branch_preserve_keeps_the_original_value(tmp_repo_dir, indata):
    path = tmp_repo_dir / "config.yaml"
    original = f"jobname: {tmp_repo_dir.name}\nqueue: normal\n"
    perturbations = {"case": {"branches": ["first", "second"], "config.yaml": {"queue": ["express", "PRESERVE"]}}}
    experiment = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    experiment.configfileupdater = ConfigFileUpdater(tmp_repo_dir)

    first, second = experiment._collect_experiment_definitions(perturbations)
    path.write_text(original)
    experiment._apply_updates(first.file_params)
    assert path.read_text() == original.replace("normal", "express")

    path.write_text(original)
    experiment._apply_updates(second.file_params)
    assert path.read_text() == original


def test_apply_updates_with_correct_updaters(tmp_repo_dir, patch_updaters, indata):
    config_file_recorder = patch_updaters

    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    state = {}
    expt._apply_updates(
        {
            "ice_in": {"diagfreq": 720},
            "input.nml": {"MOM_input_nml": {"parameter_filename": "MOM_input"}},
            "config.yaml": {"queue": "express"},
            "nuopc.runseq": {"cpl_dt": 20},
            "nuopc.runconfig": {"ALLCOMP_attributes": {"ATM_model": "satm"}},
            "MOM_input": {"DT": 3600.0},
            "atmosphere/forcing.json": {
                "tas": {
                    "perturbations": [
                        {
                            "type": "scaling",
                            "dimension": "temporal",
                            "value": "test_data/temporal.RYF.rsds.1990_1991.nc",
                        }
                    ]
                }
            },
            "field_table": {
                "temp": {
                    "ocean_mod": {
                        "prog_tracers": {
                            "methods": [
                                {
                                    "key": "restart_file",
                                    "value": "ocean_temp_salt2.res.nc",
                                }
                            ]
                        }
                    }
                }
            },
        },
        state=state,
    )

    assert config_file_recorder.calls == [
        ("update_params", {"diagfreq": 720}, "ice_in"),
        ("update_params", {"MOM_input_nml": {"parameter_filename": "MOM_input"}}, "input.nml"),
        ("update_params", {"queue": "express"}, "config.yaml"),
        ("update_params", {"cpl_dt": 20}, "nuopc.runseq"),
        ("update_params", {"ALLCOMP_attributes": {"ATM_model": "satm"}}, "nuopc.runconfig"),
        ("update_params", {"DT": 3600.0}, "MOM_input"),
        (
            "update_params",
            {
                "tas": {
                    "perturbations": [
                        {
                            "type": "scaling",
                            "dimension": "temporal",
                            "value": "test_data/temporal.RYF.rsds.1990_1991.nc",
                        }
                    ]
                }
            },
            "atmosphere/forcing.json",
        ),
        (
            "update_params",
            {
                "temp": {
                    "ocean_mod": {
                        "prog_tracers": {
                            "methods": [
                                {
                                    "key": "restart_file",
                                    "value": "ocean_temp_salt2.res.nc",
                                }
                            ]
                        }
                    }
                }
            },
            "field_table",
        ),
    ]


def test_manage_control_expt_applies_updates_and_commits(tmp_repo_dir, indata, patch_git, checkout_recorder):
    patch_git.repo.branches = [DummyBranch(indata["control_branch_name"])]
    patch_git.repo.index = DummyIndex(
        ["config.yaml", "ice_in", "MOM_input", "nuopc.runseq", "nuopc.runconfig", "atmosphere/forcing.json"]
    )

    control_block = {
        "config.yaml": {"queue": "express"},
        "ice_in": {"diagfreq": 720},
        "MOM_input": {"DT": 3600.0},
        "nuopc.runseq": {"cpl_dt": 20},
        "nuopc.runconfig": {"ALLCOMP_attributes": {"ATM_model": "satm"}},
        "atmosphere/forcing.json": {"tas": {"perturbations": [{"type": "REMOVE"}]}},
    }

    indata = {
        **indata,
        "Control_Experiment": control_block,
        "keep_uuid": False,
        "new_uuid": True,
        "lab_path": "/scratch/lab",
    }
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    expt.manage_control_expt()
    assert checkout_recorder == [
        {
            "branch_name": indata["control_branch_name"],
            "is_new_branch": False,
            "is_new_experiment": True,
            "keep_uuid": False,
            "start_point": indata["control_branch_name"],
            "config_path": tmp_repo_dir / "config.yaml",
            "model_type": indata["model_type"],
            "lab_path": "/scratch/lab",
        }
    ]

    assert len(patch_git.commits) == 1
    msg, files = patch_git.commits[0]
    assert files == ["config.yaml", "ice_in", "MOM_input", "nuopc.runseq", "nuopc.runconfig", "atmosphere/forcing.json"]
    assert "Updated control files" in msg


def test_manage_perturb_expt_creat_branches_applies_updates_and_commits(
    tmp_repo_dir, indata, patch_git, patch_updaters, checkout_recorder
):
    patch_git.repo.branches = []
    patch_git.repo.index = DummyIndex(["config.yaml", "ice_in"])

    perturb_block = {
        "Parameter_block1": {
            "branches": ["perturb_1", "perturb_2"],
            "config.yaml": {"queue": ["express", "expresssr"]},
            "ice_in": {"diagfreq": [360, 720]},
        }
    }

    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "Perturbation_Experiment": perturb_block}
    )

    config_file_recorder = patch_updaters

    expt.manage_perturb_expt()

    assert len(checkout_recorder) == 2
    assert checkout_recorder[0]["branch_name"] == "perturb_1"
    assert checkout_recorder[0]["is_new_branch"] is True
    assert checkout_recorder[1]["branch_name"] == "perturb_2"
    assert checkout_recorder[1]["is_new_branch"] is True

    # two commits (one per branch)
    assert len(patch_git.commits) == 2

    for msg, files in patch_git.commits:
        assert files == ["config.yaml", "ice_in"]
        assert "Updated perturbation files" in msg

    # Updaters receive run-specific params
    assert config_file_recorder.calls == [
        ("update_params", {"queue": "express"}, "config.yaml"),
        ("update_params", {"diagfreq": 360}, "ice_in"),
        ("update_params", {"queue": "expresssr"}, "config.yaml"),
        ("update_params", {"diagfreq": 720}, "ice_in"),
    ]


@pytest.mark.parametrize(
    "param_dict, indx, total, expected",
    [
        # broadcast single list value across branches
        ({"queue": ["normal"]}, 0, 2, {"queue": ["normal"]}),
        ({"queue": ["normal"]}, 1, 2, {"queue": ["normal"]}),
        # broadcast single plain value across branches
        ({"cpl_dt": 3600}, 0, 2, {"cpl_dt": 3600}),
        ({"cpl_dt": 3600}, 1, 2, {"cpl_dt": 3600}),
        # Two 1-layer nested dict for two branches
        ({"metadata": {"enable": [True, False]}}, 0, 2, {"metadata": {"enable": True}}),
        ({"metadata": {"enable": [True, False]}}, 1, 2, {"metadata": {"enable": False}}),
        # Two 2-layers nested dict for two branches
        ({"manifest": {"reproduce": {"exe": ["exe1", "exe2"]}}}, 0, 2, {"manifest": {"reproduce": {"exe": "exe1"}}}),
        ({"manifest": {"reproduce": {"exe": ["exe1", "exe2"]}}}, 1, 2, {"manifest": {"reproduce": {"exe": "exe2"}}}),
        # broadcast single nested dict for two branches
        ({"metadata": {"enable": [True]}}, 0, 2, {"metadata": {"enable": [True]}}),
        ({"metadata": {"enable": [True]}}, 1, 2, {"metadata": {"enable": [True]}}),
        # broadcast single 2-layers nested dict for two branches
        ({"manifest": {"reproduce": {"exe": ["exe1"]}}}, 0, 2, {"manifest": {"reproduce": {"exe": ["exe1"]}}}),
        ({"manifest": {"reproduce": {"exe": ["exe1"]}}}, 1, 2, {"manifest": {"reproduce": {"exe": ["exe1"]}}}),
        # list of lists - single one inner list: broadcast inner list
        ({"modules": {"use": [[["/g/data/vk83/modules"]]]}}, 0, 2, {"modules": {"use": [["/g/data/vk83/modules"]]}}),
        ({"modules": {"use": [[["/g/data/vk83/modules"]]]}}, 1, 2, {"modules": {"use": [["/g/data/vk83/modules"]]}}),
        # list of lists - single inner lists with 2 items: broadcast as above
        ({"modules": {"load": [[["moduleA"], ["moduleB"]]]}}, 0, 2, {"modules": {"load": [["moduleA"], ["moduleB"]]}}),
        ({"modules": {"load": [[["moduleA"], ["moduleB"]]]}}, 1, 2, {"modules": {"load": [["moduleA"], ["moduleB"]]}}),
        # list of lists - two inner lists: pick by index
        (
            {"modules": {"load": [[["moduleA"], ["moduleB"]], [["moduleC"], ["moduleD"]]]}},
            0,
            2,
            {"modules": {"load": [["moduleA"], ["moduleB"]]}},
        ),
        (
            {"modules": {"load": [[["moduleA"], ["moduleB"]], [["moduleC"], ["moduleD"]]]}},
            1,
            2,
            {"modules": {"load": [["moduleC"], ["moduleD"]]}},
        ),
        # _filter_value: _is_remove_str(x)
        ({"queue": "REMOVE"}, 0, 2, {"queue": "REMOVE"}),
        ({"queue": "REMOVE"}, 1, 2, {"queue": "REMOVE"}),
        ({"queue": ["REMOVE"]}, 0, 1, {"queue": ["REMOVE"]}),
        ({"queue": ["REMOVE"]}, 0, 2, {"queue": ["REMOVE"]}),
        # list of empty lists: collapse to empty dict
        ({"queue": [[]]}, 0, 2, {}),
        ({"queue": [[], {"keep": 1}]}, 1, 2, {"queue": {"keep": 1}}),
        ({"modules": {"child": {"a": [[], []]}}}, 0, 2, {}),
        ({"outer": [{"a": [[], []]}, {"b": [[], []]}]}, 0, 2, {}),
        # ({"platform": [{"nodesize": [104, 104]}, {"nodesize": [104, 104]}]}, 0, 2, {"platform": {"nodesize": 104}}),
        (
            {
                "diag_table": [
                    {"A": {"fields": [{"temp_branch1": {None}, "salt_branch1": {None}}, {"temp_branch2": {None}}]}}
                ]
            },
            1,
            2,
            {"diag_table": {"A": {"fields": {"temp_branch2": {None}}}}},
        ),
        (
            {"submodels": [[{"input": ["1.nc", "2.nc"]}, {"input": ["1.nc", "2.nc"]}]]},
            1,
            2,
            {"submodels": [{"input": "2.nc"}, {"input": "2.nc"}]},
        ),
        (
            {"submodels": [[{"input": ["1.nc", "2.nc"]}, {"input": ["3.nc", "4.nc"]}]]},
            1,
            2,
            {"submodels": [{"input": "2.nc"}, {"input": "4.nc"}]},
        ),
        # PRESERVED
        ({"queue": "PRESERVE"}, 0, 2, {"queue": "PRESERVE"}),
        ({"queue": "PRESERVE"}, 1, 2, {"queue": "PRESERVE"}),
        # single-item list [PRESERVE]
        ({"queue2": ["PRESERVE"]}, 0, 2, {"queue2": ["PRESERVE"]}),
        ({"queue2": ["PRESERVE"]}, 1, 2, {"queue2": ["PRESERVE"]}),
        # mapping whose only child is PRESERVE
        ({"outer": {"x": "PRESERVE"}}, 0, 2, {"outer": {"x": "PRESERVE"}}),
        ({"outer": {"x": "PRESERVE"}}, 1, 2, {"outer": {"x": "PRESERVE"}}),
        # list-of-dicts where all children become PRESERVE
        ({"diag_table": [{"A": "PRESERVE"}, {"B": "PRESERVE"}]}, 0, 2, {"diag_table": {"A": "PRESERVE"}}),
        ({"diag_table": [{"A": "PRESERVE"}, {"B": "PRESERVE"}]}, 1, 2, {"diag_table": {"B": "PRESERVE"}}),
        # sequence branch: inner list is [PRESERVE]
        ({"queue3": [["PRESERVE"]]}, 0, 2, {"queue3": ["PRESERVE"]}),
        ({"queue3": [["PRESERVE"]]}, 1, 2, {"queue3": ["PRESERVE"]}),
        # mixed positional list of lists with markers and mappings and scalars
        (
            {"submodels": [["PRESERVE", {}, "foo"]]},
            0,
            2,
            {"submodels": ["PRESERVE", None, "foo"]},
        ),
        (
            {"submodels": [["REMOVE", {}, "foo"]]},
            1,
            2,
            {"submodels": ["REMOVE", None, "foo"]},
        ),
    ],
)
def test_extract_run_specific_params_rules(tmp_repo_dir, indata, param_dict, indx, total, expected):
    # param_dict is the value of a single file
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    result = expt._extract_run_specific_params(param_dict, indx, total)
    assert result == expected


@pytest.mark.parametrize("new_uuid", [False, True])
def test_setup_branch_is_new_branch_false(tmp_repo_dir, indata, patch_git, checkout_recorder, new_uuid):
    patch_git.repo.branches = [DummyBranch("perturb_1")]
    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "new_uuid": new_uuid, "lab_path": "/scratch/lab"}
    )
    expt_def = ed(
        block_name="Parameter_block1",
        branch_name="perturb_1",
        file_params={},
    )

    expt._setup_branch(expt_def, patch_git.local_branches_dict())

    assert len(checkout_recorder) == 1
    call = checkout_recorder[0]
    assert call["branch_name"] == "perturb_1"
    assert call["is_new_branch"] is False
    assert call["start_point"] == "perturb_1"
    assert call["is_new_experiment"] is new_uuid
    assert call["keep_uuid"] is True
    # the same laboratory as when the branch was created
    assert call["model_type"] == indata["model_type"]
    assert call["lab_path"] == "/scratch/lab"


def test_checkout_runs_from_control_directory_and_restores_cwd_on_error(tmp_repo_dir, indata, monkeypatch, tmp_path):
    original_directory = tmp_path / "not_control_directory"
    original_directory.mkdir()
    observed_directories = []

    def failing_checkout(**kwargs):
        observed_directories.append(Path.cwd())
        raise RuntimeError("checkout failed")

    monkeypatch.setattr(pert_exp, "checkout_branch", failing_checkout)
    monkeypatch.chdir(original_directory)
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    with pytest.raises(RuntimeError, match="checkout failed"):
        expt._checkout_existing_branch("perturb_1")

    assert observed_directories == [tmp_repo_dir]
    assert Path.cwd() == original_directory


def test_checkout_existing_branch_in_worktree_runs_there_with_its_control_path(
    tmp_repo_dir, indata, checkout_recorder, monkeypatch, tmp_path
):
    worktree = tmp_path / "perturb_1" / "test_repo"
    worktree.mkdir(parents=True)
    observed_directories = []
    monkeypatch.setattr(
        pert_exp,
        "checkout_branch",
        lambda **kwargs: (observed_directories.append(Path.cwd()), checkout_recorder.append(kwargs)),
    )
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    expt._checkout_existing_branch("perturb_1", worktree)

    assert observed_directories == [worktree]
    assert checkout_recorder[0]["config_path"] == worktree / "config.yaml"
    assert checkout_recorder[0]["control_path"] == worktree


def test_extract_run_specific_params_raises_on_invalid_list_length(tmp_repo_dir, indata):
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    with pytest.raises(ValueError):
        # 2 items in list, but total_exps=3
        expt._extract_run_specific_params({"queue": ["normal", "express"]}, 0, 3)


def test_extract_run_specific_params_raises_on_invalid_outerlen(tmp_repo_dir, indata):
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    with pytest.raises(ValueError):
        # outer list len 2, but total_exps=3
        expt._extract_run_specific_params({"modules": [["A"], ["B"]]}, 0, 3)


def test_extract_run_specific_params_raises_on_list_of_dicts_inconsistent_outer_len_total_exps(tmp_repo_dir, indata):
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    with pytest.raises(ValueError):
        # outer list len 3, but total_exps=2
        expt._extract_run_specific_params(
            {
                "diag_table": [
                    {"A": {"fields": [{"temp_branch1": {None}}, {"temp_branch2": {None}}, {"temp_branch3": {None}}]}}
                ]
            },
            0,
            2,
        )


def test_apply_updates_strips_preserve_top_level_sets_empty_dict(tmp_repo_dir, indata, patch_updaters):
    # a namelist group must be a dict, so a group marked "PRESERVE" is stripped before the updater sees it
    config_file_recorder = patch_updaters

    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)
    state = {}
    expt._apply_updates({"ice/cice_in.nml": {"setup_nml": "PRESERVE"}}, state=state)

    assert config_file_recorder.calls == [
        ("update_params", {}, "ice/cice_in.nml"),
    ]


def test_apply_updates_hits_namelists(tmp_repo_dir, indata, patch_updaters):
    config_file_recorder = patch_updaters
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    # basename == "namelists" -> namelist parser
    expt._apply_updates({"namelists": {"grp": {"x": 1}}}, state={})

    assert config_file_recorder.calls == [("update_params", {"grp": {"x": 1}}, "namelists")]


def test_apply_updates_refuses_a_file_without_parser_before_any_change(tmp_repo_dir, indata, patch_updaters):
    config_file_recorder = patch_updaters
    expt = pert_exp.PerturbationExperiment(directory=tmp_repo_dir, indata=indata)

    with pytest.raises(ValueError, match="No parser available for weird.unknown, config.yml, so nothing can be"):
        expt._apply_updates(
            {"namelists": {"grp": {"x": 1}}, "weird.unknown": {"a": 1}, "config.yml": {"queue": "express"}},
            state={},
        )

    assert config_file_recorder.calls == []


@pytest.mark.parametrize(
    ("control_block", "message"),
    [
        ({"config.yaml": {"queue": "express"}, "MOM_Input": {"DT": 1}}, "No parser available for MOM_Input"),
        ({"config.yaml": {"queue": "express"}, "ice/ice_in": {"g": {"x": 1}}}, "ice/ice_in: not in the repository"),
    ],
)
def test_manage_control_expt_refuses_a_file_it_cannot_change(
    tmp_repo_dir, indata, patch_git, patch_updaters, checkout_recorder, control_block, message
):
    """
    A file of the YAML input that no parser reads, or that is not in the repository, is refused before
    anything changes.
    """
    patch_git.repo.branches = [DummyBranch(indata["control_branch_name"])]
    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "Control_Experiment": control_block}
    )

    with pytest.raises(ValueError, match=message):
        expt.manage_control_expt()

    assert patch_updaters.calls == []
    assert patch_git.commits == []


@pytest.mark.parametrize("control", [True, False])
def test_experiment_rejects_outside_paths_before_any_file_update(
    tmp_repo_dir, indata, patch_git, patch_updaters, control
):
    files = {"config.yaml": {"queue": "express"}, "../other.yaml": {"queue": "wrong"}}
    if control:
        indata["Control_Experiment"] = files
    else:
        indata["Perturbation_Experiment"] = {"case": {"branches": ["a"], **files}}
    experiment = pert_exp.PerturbationExperiment(tmp_repo_dir, indata)

    with pytest.raises(ValueError, match="experiment directory"):
        if control:
            experiment.manage_control_expt()
        else:
            experiment.manage_perturb_expt()

    assert patch_updaters.calls == []
    assert patch_git.commits == []


def test_manage_control_expt_skips_a_file_without_changes(tmp_repo_dir, indata, patch_git, patch_updaters):
    control_block = {"config.yaml": {"queue": "express"}, "absent.yaml": {}}
    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "Control_Experiment": control_block}
    )

    expt.manage_control_expt()

    assert patch_updaters.calls == [("update_params", {"queue": "express"}, "config.yaml")]


def test_manage_perturb_expt_refuses_a_file_without_parser_before_any_branch(
    tmp_repo_dir, indata, patch_git, patch_updaters, checkout_recorder
):
    patch_git.repo.branches = []
    perturb_block = {
        "block1": {"branches": ["perturb_1"], "config.yaml": {"queue": "express"}},
        "block2": {"branches": ["perturb_2"], "ocean/MOM_override": {"DT": 1}},
    }
    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir, indata={**indata, "Perturbation_Experiment": perturb_block}
    )

    with pytest.raises(ValueError, match="No parser available for ocean/MOM_override, so nothing can be changed"):
        expt.manage_perturb_expt()

    assert checkout_recorder == []
    assert patch_updaters.calls == []
    assert patch_git.commits == []


def test_manage_control_expt_control_branch_missing_does_not_checkout(
    tmp_repo_dir, indata, patch_git, checkout_recorder
):
    # control block exists, but repo.branches does NOT contain control branch
    patch_git.repo.branches = []  # <- important: forces the if condition to be False

    # create a real file so rglob finds it
    (tmp_repo_dir / "config.yaml").write_text("jobname: x\n")

    control_block = {"config.yaml": {"queue": "express"}}
    expt = pert_exp.PerturbationExperiment(
        directory=tmp_repo_dir,
        indata={**indata, "Control_Experiment": control_block},
    )

    expt.manage_control_expt()

    # should not call checkout_branch
    assert checkout_recorder == []
