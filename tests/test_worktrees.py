"""
Tests for `use_worktrees`, with a real git repository and the real file updaters.

Most tests use only the Git part of Payu checkout. The real_payu fixture also exercises
the laboratory, metadata and archive symlinks with Payu's local test model.
"""

import os
import shutil
from pathlib import Path
from unittest.mock import Mock

import git
import pytest
from access.config import FortranNMLParser, YAMLParser
from payu.branch import checkout_branch
from payu.git_utils import GitRepository
from payu.laboratory import Laboratory

import experiment_generator.perturbation_experiment as pert_exp
from experiment_generator.config_file_updater import ConfigFileUpdater
from experiment_generator.experiment_generator import ExperimentGenerator

REPO_DIR = "test_repo"
CONTROL_BRANCH = "ctrl"


@pytest.fixture
def test_path(tmp_path: Path) -> Path:
    """
    A test_path holding a control directory on the control branch.
    """
    control_directory = tmp_path / REPO_DIR
    repo = git.Repo.init(control_directory, initial_branch="main")
    with repo.config_writer() as config:
        config.set_value("user", "name", "Test User")
        config.set_value("user", "email", "test@example.com")
        config.set_value("commit", "gpgsign", "false")

    (control_directory / "config.yaml").write_text(f"queue: normal\njobname: {REPO_DIR}\n")
    (control_directory / "ice_in").write_text("&setup_nml\n  diagfreq = 960\n/\n")
    # Supply the UUID that Git-only checkouts would normally inherit from Payu.
    (control_directory / "metadata.yaml").write_text("experiment_uuid: 12345678-1234-4234-8234-123456789abc\n")
    repo.index.add(["config.yaml", "ice_in", "metadata.yaml"])
    repo.index.commit("Initial commit")
    repo.create_head(CONTROL_BRANCH).checkout()

    return tmp_path


@pytest.fixture
def checkout_calls(patch_git, patch_updaters, monkeypatch) -> list[dict]:
    """
    Use payu's real GitRepository and the real file updater that conftest stubs for every test,
    and a checkout that only does the git part of payu's.
    """
    calls = []

    def fake_checkout_branch(**kwargs):
        control_path = kwargs.get("control_path") or Path(kwargs["config_path"]).parent
        # payu reads part of the configuration from the working directory
        assert Path.cwd() == Path(control_path).resolve()
        GitRepository(control_path).checkout_branch(
            kwargs["branch_name"], kwargs["is_new_branch"], kwargs.get("start_point")
        )
        calls.append(kwargs)

    monkeypatch.setattr(pert_exp, "GitRepository", GitRepository)
    monkeypatch.setattr(pert_exp, "ConfigFileUpdater", ConfigFileUpdater)
    monkeypatch.setattr(pert_exp, "checkout_branch", fake_checkout_branch)
    return calls


def make_indata(test_path: Path, branches: list[str], use_worktrees: bool = True) -> dict:
    return {
        "test_path": str(test_path),
        "repository_directory": REPO_DIR,
        "model_type": "test",
        "control_branch_name": CONTROL_BRANCH,
        "keep_uuid": True,
        "use_worktrees": use_worktrees,
        "Perturbation_Experiment": {
            "Parameter_block1": {
                "branches": branches,
                "config.yaml": {"queue": ["express", "expresssr"][: len(branches)]},
                "ice_in": {"setup_nml": {"diagfreq": [360, 720][: len(branches)]}},
            }
        },
    }


def generate(test_path: Path, branches: list[str], use_worktrees: bool = True) -> None:
    """
    Run the perturbation step as a fresh generator run would.
    """
    expt = pert_exp.PerturbationExperiment(test_path / REPO_DIR, make_indata(test_path, branches, use_worktrees))
    expt.manage_perturb_expt()


def branch_heads(test_path: Path) -> dict[str, str]:
    return {head.name: head.commit.hexsha for head in git.Repo(test_path / REPO_DIR).heads}


def test_new_branches_get_their_own_worktree(test_path, checkout_calls, capsys):
    control_repo = git.Repo(test_path / REPO_DIR)
    control_commit = control_repo.head.commit.hexsha

    generate(test_path, ["perturb_1", "perturb_2"])

    for branch, queue, diagfreq in [("perturb_1", "express", 360), ("perturb_2", "expresssr", 720)]:
        directory = test_path / branch / REPO_DIR
        repo = git.Repo(directory)
        assert repo.active_branch.name == branch
        assert not repo.is_dirty()
        assert repo.head.commit.message.startswith("Updated perturbation files")
        assert repo.head.commit.parents[0].hexsha == control_commit

        config = YAMLParser().load(directory / "config.yaml")
        assert config["queue"] == queue
        assert config["jobname"] == REPO_DIR
        assert FortranNMLParser().load(directory / "ice_in")["setup_nml"]["diagfreq"] == diagfreq

    # payu created each branch from the control branch, inside its worktree
    assert [(c["branch_name"], c["is_new_branch"], c["start_point"]) for c in checkout_calls] == [
        ("perturb_1", True, CONTROL_BRANCH),
        ("perturb_2", True, CONTROL_BRANCH),
    ]
    assert [c["control_path"] for c in checkout_calls] == [
        test_path / "perturb_1" / REPO_DIR,
        test_path / "perturb_2" / REPO_DIR,
    ]

    # the control directory is untouched, apart from the untracked REMOVE state store
    assert control_repo.active_branch.name == CONTROL_BRANCH
    assert control_repo.head.commit.hexsha == control_commit
    assert not control_repo.is_dirty(untracked_files=False)

    assert "Perturbation experiment directories" in capsys.readouterr().out


def test_rerun_reuses_worktrees_without_new_commits(test_path, checkout_calls):
    generate(test_path, ["perturb_1", "perturb_2"])
    heads = branch_heads(test_path)
    checkout_calls.clear()

    generate(test_path, ["perturb_1", "perturb_2"])

    assert branch_heads(test_path) == heads
    assert [(c["branch_name"], c["is_new_branch"], c["control_path"]) for c in checkout_calls] == [
        ("perturb_1", False, test_path / "perturb_1" / REPO_DIR),
        ("perturb_2", False, test_path / "perturb_2" / REPO_DIR),
    ]


def test_deleted_worktree_is_recreated(test_path, checkout_calls):
    generate(test_path, ["perturb_1", "perturb_2"])
    heads = branch_heads(test_path)
    shutil.rmtree(test_path / "perturb_1")

    generate(test_path, ["perturb_1", "perturb_2"])

    assert git.Repo(test_path / "perturb_1" / REPO_DIR).active_branch.name == "perturb_1"
    assert branch_heads(test_path) == heads


def test_branches_from_a_run_without_worktrees_are_moved_to_worktrees(test_path, checkout_calls):
    generate(test_path, ["perturb_1", "perturb_2"], use_worktrees=False)
    control_repo = git.Repo(test_path / REPO_DIR)
    # without worktrees, the control directory is left on the last perturbation branch
    assert control_repo.active_branch.name == "perturb_2"
    heads = branch_heads(test_path)

    generate(test_path, ["perturb_1", "perturb_2"])

    assert control_repo.active_branch.name == CONTROL_BRANCH
    for branch in ["perturb_1", "perturb_2"]:
        assert git.Repo(test_path / branch / REPO_DIR).active_branch.name == branch
    assert branch_heads(test_path) == heads


def test_worktree_left_detached_by_an_interrupted_run_is_used(test_path, checkout_calls):
    # an interrupted run can leave the worktree added but the branch not created yet
    control_repo = git.Repo(test_path / REPO_DIR)
    control_repo.git.worktree("add", "--detach", str(test_path / "perturb_1" / REPO_DIR), CONTROL_BRANCH)

    generate(test_path, ["perturb_1"])

    assert git.Repo(test_path / "perturb_1" / REPO_DIR).active_branch.name == "perturb_1"
    assert checkout_calls[0]["is_new_branch"] is True


def test_existing_directory_that_is_not_a_worktree_is_not_overwritten(test_path, checkout_calls):
    directory = test_path / "perturb_1" / REPO_DIR
    directory.mkdir(parents=True)
    (directory / "notes.txt").write_text("keep me")

    with pytest.raises(FileExistsError, match="is not a worktree"):
        generate(test_path, ["perturb_1"])

    assert (directory / "notes.txt").read_text() == "keep me"
    assert "perturb_1" not in branch_heads(test_path)


def test_branch_checked_out_in_another_worktree_is_rejected(test_path, checkout_calls):
    control_repo = git.Repo(test_path / REPO_DIR)
    control_repo.git.worktree("add", "-b", "perturb_1", str(test_path / "elsewhere"), CONTROL_BRANCH)

    with pytest.raises(RuntimeError, match="is checked out at"):
        generate(test_path, ["perturb_1"])


def test_branch_named_like_the_control_directory_is_rejected(test_path, checkout_calls):
    with pytest.raises(ValueError, match="inside the control directory"):
        generate(test_path, [REPO_DIR])

    # nothing was created
    assert len(git.Repo(test_path / REPO_DIR).git.worktree("list").splitlines()) == 1
    assert checkout_calls == []


@pytest.mark.parametrize("branch", ["bad..name", "group/member", CONTROL_BRANCH, "first"])
def test_invalid_plan_is_rejected_before_creating_worktrees(test_path, checkout_calls, branch):
    with pytest.raises(ValueError, match="branch"):
        generate(test_path, ["first", branch])

    assert not (test_path / "first").exists()
    assert checkout_calls == []


def test_worktree_parent_symlink_cannot_redirect_generation(test_path, checkout_calls):
    target = test_path / "other"
    target.mkdir()
    (test_path / "first").symlink_to(target, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        generate(test_path, ["first"])

    assert not (target / REPO_DIR).exists()
    assert checkout_calls == []


def test_rerun_preserves_uncommitted_worktree_edits(test_path, checkout_calls):
    generate(test_path, ["first"])
    heads = branch_heads(test_path)
    ice = test_path / "first" / REPO_DIR / "ice_in"
    original = ice.read_text().replace("360", "123")
    ice.write_text(original)
    checkout_calls.clear()

    with pytest.raises(RuntimeError, match="uncommitted"):
        generate(test_path, ["first"])

    assert ice.read_text() == original
    assert branch_heads(test_path) == heads
    assert checkout_calls == []


def test_worktree_on_another_branch_is_left_alone(test_path, checkout_calls):
    directory = test_path / "first" / REPO_DIR
    git.Repo(test_path / REPO_DIR).git.worktree("add", "-b", "other", str(directory), CONTROL_BRANCH)

    with pytest.raises(RuntimeError, match="other"):
        generate(test_path, ["first"])

    assert git.Repo(directory).active_branch.name == "other"
    assert checkout_calls == []


def test_existing_branch_with_detached_worktree_is_left_alone(test_path, checkout_calls):
    generate(test_path, ["first"])
    repo = git.Repo(test_path / "first" / REPO_DIR)
    repo.git.checkout("--detach")
    checkout_calls.clear()

    with pytest.raises(RuntimeError, match="detached HEAD"):
        generate(test_path, ["first"])

    assert repo.head.is_detached
    assert checkout_calls == []


def test_replaced_worktree_with_its_own_repository_is_left_alone(test_path, checkout_calls):
    generate(test_path, ["first"])
    path = test_path / "first" / REPO_DIR
    path.rename(test_path / "moved")
    git.Repo.init(path)
    checkout_calls.clear()

    with pytest.raises(FileExistsError, match="different repository"):
        generate(test_path, ["first"])

    assert checkout_calls == []


def test_recovery_leaves_unrelated_missing_worktrees_registered(test_path, checkout_calls):
    repo = git.Repo(test_path / REPO_DIR)
    other = test_path / "other"
    repo.git.worktree("add", "-b", "unrelated", str(other), CONTROL_BRANCH)
    other.rename(test_path / "temporarily-away")
    generate(test_path, ["first"])
    shutil.rmtree(test_path / "first")

    generate(test_path, ["first"])

    assert str(other) in repo.git.worktree("list", "--porcelain")
    assert git.Repo(test_path / "first" / REPO_DIR).active_branch.name == "first"


def test_worktree_with_newline_in_parent_path_is_reused(test_path, checkout_calls):
    parent = test_path / "lab\nname"
    parent.mkdir()
    (test_path / REPO_DIR).rename(parent / REPO_DIR)
    generate(parent, ["first"])
    heads = branch_heads(parent)

    generate(parent, ["first"])

    assert branch_heads(parent) == heads


def test_missing_locked_worktree_stays_locked(test_path, checkout_calls):
    generate(test_path, ["first"])
    repo = git.Repo(test_path / REPO_DIR)
    path = test_path / "first" / REPO_DIR
    repo.git.worktree("lock", str(path))
    path.rename(test_path / "away")

    with pytest.raises(git.exc.GitCommandError, match="locked"):
        generate(test_path, ["first"])

    assert not path.exists()
    assert "locked" in repo.git.worktree("list", "--porcelain")


def test_switch_to_worktrees_restores_control_when_plan_changes(test_path, checkout_calls):
    generate(test_path, ["old"], use_worktrees=False)
    heads = branch_heads(test_path)
    checkout_calls.clear()

    generate(test_path, ["new"])

    assert git.Repo(test_path / REPO_DIR).active_branch.name == CONTROL_BRANCH
    assert [call["branch_name"] for call in checkout_calls] == [CONTROL_BRANCH, "new"]
    assert branch_heads(test_path)["old"] == heads["old"]
    assert git.Repo(test_path / "new" / REPO_DIR).head.commit.parents[0].hexsha == heads[CONTROL_BRANCH]


def test_switch_to_worktrees_leaves_dirty_control_checkout_alone(test_path, checkout_calls):
    generate(test_path, ["old"], use_worktrees=False)
    control = test_path / REPO_DIR
    (control / "ice_in").write_text("local edits")
    checkout_calls.clear()

    with pytest.raises(RuntimeError, match="uncommitted"):
        generate(test_path, ["new"])

    assert git.Repo(control).active_branch.name == "old"
    assert (control / "ice_in").read_text() == "local edits"
    assert checkout_calls == []


def test_control_updates_do_not_commit_local_edits_in_worktree_mode(test_path, checkout_calls):
    control = test_path / REPO_DIR
    heads = branch_heads(test_path)
    (control / "ice_in").write_text("local edits")
    plan = make_indata(test_path, ["first"])
    plan["Control_Experiment"] = {}

    with pytest.raises(RuntimeError, match="uncommitted"):
        pert_exp.PerturbationExperiment(control, plan).manage_control_expt()

    assert branch_heads(test_path) == heads
    assert checkout_calls == []


def test_missing_control_branch_cannot_receive_updates_on_another_branch(test_path, checkout_calls):
    control = test_path / REPO_DIR
    heads = branch_heads(test_path)
    plan = make_indata(test_path, ["first"])
    plan["control_branch_name"] = "missing"
    plan["Control_Experiment"] = {"config.yaml": {"queue": "express"}}

    with pytest.raises(ValueError, match="missing"):
        pert_exp.PerturbationExperiment(control, plan).manage_control_expt()

    assert branch_heads(test_path) == heads
    assert checkout_calls == []


def test_detached_control_is_left_alone(test_path, checkout_calls):
    repo = git.Repo(test_path / REPO_DIR)
    repo.git.checkout("--detach")

    with pytest.raises(RuntimeError, match="Check out"):
        generate(test_path, ["first"])

    assert repo.head.is_detached
    assert checkout_calls == []


@pytest.mark.parametrize("value", ["false", "true", 1, None])
def test_worktree_mode_requires_a_yaml_boolean(test_path, checkout_calls, value):
    plan = make_indata(test_path, ["first"])
    plan["use_worktrees"] = value
    with pytest.raises(ValueError, match="use_worktrees"):
        pert_exp.PerturbationExperiment(test_path / REPO_DIR, plan)


def test_branch_string_does_not_create_one_worktree_per_character(test_path, checkout_calls):
    plan = make_indata(test_path, ["first"])
    plan["Perturbation_Experiment"]["Parameter_block1"]["branches"] = "ab"
    with pytest.raises(ValueError, match="branches"):
        pert_exp.PerturbationExperiment(test_path / REPO_DIR, plan).manage_perturb_expt()

    assert checkout_calls == []


def test_missing_worktree_registered_to_another_branch_is_preserved(test_path, checkout_calls):
    repo = git.Repo(test_path / REPO_DIR)
    path = test_path / "first" / REPO_DIR
    repo.git.worktree("add", "-b", "other", str(path), CONTROL_BRANCH)
    path.rename(test_path / "temporarily-away")
    before = repo.git.worktree("list", "--porcelain", "-z")

    with pytest.raises(RuntimeError, match="unexpected branch"):
        generate(test_path, ["first"])

    assert repo.git.worktree("list", "--porcelain", "-z") == before
    assert not path.exists()
    assert checkout_calls == []


@pytest.fixture
def real_payu(test_path, checkout_calls, monkeypatch):
    """Exercise Payu's test model in a local laboratory, without submitting jobs."""
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    monkeypatch.setattr(pert_exp, "checkout_branch", checkout_branch)
    # Template fields are incidental to the real metadata and archive behaviour under test.
    monkeypatch.setattr("payu.metadata.get_schema_from_github", lambda: {"properties": {}})
    control = test_path / REPO_DIR
    config = control / "config.yaml"
    # Isolate Payu's process-wide permission change from the pytest process.
    monkeypatch.setattr("payu.laboratory.os", Mock(wraps=os, environ=os.environ, umask=Mock()))
    config.write_text(config.read_text() + "model: test\n")
    repo = git.Repo(control)
    repo.index.add(["config.yaml"])
    repo.index.commit("Configure the Payu test model")
    plan = make_indata(test_path, ["first", "second"])
    plan.update(
        model_type="test", lab_path=str(test_path / "lab"), new_uuid=True, keep_uuid=False, Control_Experiment={}
    )
    return plan


@pytest.mark.parametrize("environment", [False, True])
def test_relative_laboratory_survives_checkout_and_rerun(test_path, real_payu, environment, monkeypatch):
    plan = real_payu
    if environment:
        monkeypatch.setenv("PAYU_LAB_PATH", "../lab")
        plan["lab_path"] = "../ignored"
    else:
        plan["lab_path"] = "../lab"

    ExperimentGenerator(plan).run()
    heads = branch_heads(test_path)
    plan.update(new_uuid=False, keep_uuid=True)
    ExperimentGenerator(plan).run()

    directories = [test_path / REPO_DIR, test_path / "first" / REPO_DIR, test_path / "second" / REPO_DIR]
    archives = {(path / "archive").resolve(strict=True) for path in directories}
    assert {archive.parent for archive in archives} == {test_path / "lab" / "archive"}
    assert len(archives) == 3
    assert branch_heads(test_path) == heads
    assert os.environ.get("PAYU_LAB_PATH") == ("../lab" if environment else None)


def test_migration_keeps_the_original_relative_laboratory(test_path, real_payu):
    plan = real_payu
    plan.update(use_worktrees=False, lab_path="../lab")
    ExperimentGenerator(plan).run()
    old_archive = (test_path / REPO_DIR / "archive").resolve(strict=True)
    heads = branch_heads(test_path)

    plan.update(use_worktrees=True, new_uuid=False, keep_uuid=True)
    ExperimentGenerator(plan).run()

    assert (test_path / "second" / REPO_DIR / "archive").resolve(strict=True) == old_archive
    assert branch_heads(test_path) == heads


def test_relative_lab_environment_is_restored_on_error(test_path, checkout_calls, monkeypatch):
    monkeypatch.setenv("PAYU_LAB_PATH", "../lab")

    def failed_checkout(**kwargs):
        assert Path(os.environ["PAYU_LAB_PATH"]).resolve() == test_path / "lab"
        raise RuntimeError("checkout failed")

    monkeypatch.setattr(pert_exp, "checkout_branch", failed_checkout)
    with pytest.raises(RuntimeError, match="checkout failed"):
        generate(test_path, ["first"])
    assert os.environ["PAYU_LAB_PATH"] == "../lab"


@pytest.mark.parametrize("settings", ["experiment: shared\n", "metadata:\n  enable: false\n"])
def test_shared_payu_name_is_rejected_before_creating_worktrees(test_path, real_payu, settings):
    control = test_path / REPO_DIR
    config = control / "config.yaml"
    config.write_text(config.read_text() + settings)
    repo = git.Repo(control)
    repo.index.add(["config.yaml"])
    repo.index.commit("Set a shared Payu name")

    with pytest.raises(ValueError, match="ctrl.*first.*archive"):
        ExperimentGenerator(real_payu).run()

    assert not (test_path / "first").exists()
    assert "first" not in branch_heads(test_path)


@pytest.fixture
def shared_lab(test_path, monkeypatch):
    """Use one laboratory even on hosts where Payu defaults to a path under each checkout."""
    lab = test_path / "lab"
    monkeypatch.setenv("PAYU_LAB_PATH", str(lab))
    return lab


@pytest.mark.parametrize(
    "changes, name",
    [
        ({"experiment": ["shared", "shared"]}, "shared"),
        ({"metadata": {"enable": False}}, REPO_DIR),
        ({"metadata": {"enable": [False]}}, REPO_DIR),
    ],
)
def test_planned_config_edits_cannot_merge_experiment_names(test_path, checkout_calls, shared_lab, changes, name):
    plan = make_indata(test_path, ["first", "second"])
    plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"].update(changes)
    with pytest.raises(pert_exp.WorktreeTargetError, match="first.*second.*archive") as exc:
        pert_exp.PerturbationExperiment(test_path / REPO_DIR, plan).manage_perturb_expt()
    assert str(shared_lab / "archive" / name) in str(exc.value)
    assert checkout_calls == []


def test_existing_branches_with_distinct_fixed_names_can_be_reused(test_path, checkout_calls, shared_lab):
    generate(test_path, ["first", "second"])
    for branch in ["first", "second"]:
        directory = test_path / branch / REPO_DIR
        config = directory / "config.yaml"
        config.write_text(config.read_text() + f"experiment: {branch}\n")
        repo = git.Repo(directory)
        repo.index.add(["config.yaml"])
        repo.index.commit("Use a distinct experiment name")
    heads = branch_heads(test_path)
    generate(test_path, ["first", "second"])
    assert branch_heads(test_path) == heads

    config.write_text(config.read_text().replace("experiment: second", "experiment: first"))
    repo.index.add(["config.yaml"])
    repo.index.commit("Reuse the first experiment name")
    with pytest.raises(pert_exp.WorktreeTargetError, match="first.*second.*archive") as exc:
        generate(test_path, ["first", "second"])
    assert str(shared_lab / "archive" / "first") in str(exc.value)


@pytest.mark.parametrize("kind", ["archive", "work"])
def test_resolved_payu_links_must_be_distinct(test_path, checkout_calls, kind):
    generate(test_path, ["first", "second"])
    target = test_path / "shared"
    target.mkdir()
    (test_path / "alias").symlink_to(target)
    (test_path / "first" / REPO_DIR / kind).symlink_to(target)
    (test_path / "second" / REPO_DIR / kind).symlink_to(test_path / "alias")

    with pytest.raises(ValueError, match=f"first.*second.*{kind}"):
        generate(test_path, ["first", "second"])


def test_planned_name_cannot_match_the_control_archive(test_path, real_payu):
    plan = real_payu
    ExperimentGenerator(plan).run()
    name = (test_path / REPO_DIR / "archive").resolve(strict=True).name
    heads = branch_heads(test_path)
    plan.update(new_uuid=False, keep_uuid=True)
    plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]["experiment"] = [name, "different"]

    with pytest.raises(ValueError, match="ctrl.*first.*archive"):
        ExperimentGenerator(plan).run()
    assert branch_heads(test_path) == heads


def test_same_name_in_distinct_laboratories_is_allowed(test_path, checkout_calls, monkeypatch):
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    generate(test_path, ["first", "second"])
    for branch in ["first", "second"]:
        directory = test_path / branch / REPO_DIR
        config = directory / "config.yaml"
        config.write_text(config.read_text() + f"experiment: same\nlaboratory: {test_path / branch / 'lab'}\n")
        repo = git.Repo(directory)
        repo.index.add(["config.yaml"])
        repo.index.commit("Use a separate laboratory")

    heads = branch_heads(test_path)
    generate(test_path, ["first", "second"])
    assert branch_heads(test_path) == heads


def test_relative_shortpath_uses_the_future_checkout_directory(test_path, real_payu):
    control = test_path / REPO_DIR
    config = control / "config.yaml"
    config.write_text(config.read_text() + "experiment: same\nshortpath: ../local\n")
    repo = git.Repo(control)
    repo.index.add(["config.yaml"])
    repo.index.commit("Use a laboratory relative to each checkout")
    real_payu["lab_path"] = None

    ExperimentGenerator(real_payu).run()

    for parent in (test_path, test_path / "first", test_path / "second"):
        archive = (parent / REPO_DIR / "archive").resolve(strict=True)
        assert archive.is_relative_to(parent / "local")


def test_verified_destinations_are_reported_without_work_links(test_path, real_payu, capsys):
    ExperimentGenerator(real_payu).run()

    output = capsys.readouterr().out
    assert "Payu archive and work directories are separate for all 3 experiments in this plan." in output
    for name in ["first", "second"]:
        path = test_path / name / REPO_DIR
        assert not (path / "work").is_symlink()
        assert str(path) in output


def test_missing_work_links_do_not_hide_a_future_collision(test_path, real_payu, capsys):
    ExperimentGenerator(real_payu).run()
    capsys.readouterr()
    # Payu creates a local work link only once its destination exists. Two aliases
    # in the laboratory can already point to the same future work directory.
    work = test_path / "lab" / "work"
    work.mkdir(exist_ok=True)
    shared = work / "shared"
    for branch in ["first", "second"]:
        path = test_path / branch / REPO_DIR
        name = (path / "archive").resolve(strict=True).name
        (work / name).symlink_to(shared, target_is_directory=True)
        assert not (path / "work").is_symlink()

    real_payu.update(new_uuid=False, keep_uuid=True)
    with pytest.raises(ValueError, match="first.*second.*work") as exc:
        ExperimentGenerator(real_payu).run()
    assert str(shared) in str(exc.value)
    assert "rerun" in str(exc.value)
    assert "directories are separate" not in capsys.readouterr().out
    assert not shared.exists()


def test_default_mode_does_not_report_worktree_checks(test_path, checkout_calls, capsys):
    generate(test_path, ["first"], use_worktrees=False)
    assert "directories are separate" not in capsys.readouterr().out


def test_missing_control_uuid_does_not_report_success(test_path, checkout_calls, capsys):
    repo = git.Repo(test_path / REPO_DIR)
    repo.index.remove(["metadata.yaml"], working_tree=True)
    repo.index.commit("Use an uninitialised control checkout")

    with pytest.raises(pert_exp.WorktreeTargetError, match="ctrl.*Control_Experiment"):
        generate(test_path, ["first"])

    assert checkout_calls == []
    assert "directories are separate" not in capsys.readouterr().out


def test_cli_explains_conflict_and_next_step(test_path, checkout_calls, monkeypatch, capsys):
    import sys

    from experiment_generator.main import main

    plan = test_path / "plan.yaml"
    plan.write_text(
        f"""test_path: {test_path}
repository_directory: {REPO_DIR}
model_type: test
use_worktrees: true
keep_uuid: true
lab_path: ../lab
Control_Experiment: {{}}
Perturbation_Experiment:
  block:
    branches: [first, second]
    config.yaml:
      experiment: shared
"""
    )
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    monkeypatch.setattr(sys, "argv", ["experiment-generator", "-i", str(plan)])
    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code != 0
    out, err = capsys.readouterr()
    assert "directories are separate" not in out
    assert "'first' and 'second'" in err
    assert str(test_path / "lab" / "archive" / "shared") in err
    assert "config.yaml" in err and "rerun the generator" in err
    assert "Traceback" not in err


def test_work_and_archive_cannot_share_a_destination_in_one_branch(test_path, real_payu, capsys):
    ExperimentGenerator(real_payu).run()
    capsys.readouterr()
    archive = (test_path / "first" / REPO_DIR / "archive").resolve(strict=True)
    work = test_path / "lab" / "work"
    work.mkdir(exist_ok=True)
    (work / archive.name).symlink_to(archive, target_is_directory=True)

    real_payu.update(new_uuid=False, keep_uuid=True)
    with pytest.raises(pert_exp.WorktreeTargetError, match="first.*archive.*work") as exc:
        ExperimentGenerator(real_payu).run()
    assert str(archive) in str(exc.value)
    assert "directories are separate" not in capsys.readouterr().out


def test_missing_perturbation_uuid_points_to_the_affected_branch(test_path, checkout_calls):
    generate(test_path, ["first"])
    repo = git.Repo(test_path / "first" / REPO_DIR)
    repo.index.remove(["metadata.yaml"], working_tree=True)
    repo.index.commit("Remove perturbation metadata")

    with pytest.raises(pert_exp.WorktreeTargetError, match="first.*metadata.yaml") as exc:
        generate(test_path, ["first"])
    assert "Control_Experiment" not in str(exc.value)


def test_destination_check_does_not_initialise_a_laboratory(test_path, monkeypatch):
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    monkeypatch.setattr(Laboratory, "__init__", lambda *args, **kwargs: pytest.fail("Unexpected Payu initialisation"))
    control = test_path / REPO_DIR
    targets = pert_exp._WorktreeTargets(control, None, "test")
    targets.check_generated(CONTROL_BRANCH, control, keep_uuid=True)
    assert {path.parent.name for path in targets.targets} == {"archive", "work"}


@pytest.mark.parametrize(
    "settings",
    [
        "",
        "project: example\nuser: alice\nlaboratory: ocean\n",
        "shortpath: ../storage\nuser: bob\n",
        "laboratory: /example/absolute/lab\n",
    ],
)
def test_preflight_matches_payu_laboratory_paths(test_path, real_payu, monkeypatch, settings):
    monkeypatch.setenv("PROJECT", "default_project")
    control = test_path / REPO_DIR
    config_path = control / "config.yaml"
    config_path.write_text(config_path.read_text() + settings)
    config = YAMLParser().load(config_path)
    expected = Laboratory("test", config_path).basepath
    targets = pert_exp._WorktreeTargets(control, None, "test")
    assert targets._laboratory(control, config) == control / expected


def test_real_payu_generation_does_not_fetch_the_schema(real_payu, monkeypatch):
    def reject_request(*args, **kwargs):
        pytest.fail("Unexpected HTTP request during local generation")

    monkeypatch.setattr("requests.sessions.Session.request", reject_request)
    ExperimentGenerator(real_payu).run()
    assert (Path(real_payu["test_path"]) / "first" / REPO_DIR / "metadata.yaml").is_file()


@pytest.mark.parametrize("names", [["suite", "suite/member"], ["suite/member", "suite"]])
def test_nested_destinations_are_rejected_in_either_order(test_path, checkout_calls, shared_lab, names):
    plan = make_indata(test_path, ["first", "second"])
    plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]["experiment"] = names
    with pytest.raises(pert_exp.WorktreeTargetError, match="nested") as error:
        pert_exp.PerturbationExperiment(test_path / REPO_DIR, plan).manage_perturb_expt()
    assert str(shared_lab / "archive" / "suite" / "member") in str(error.value)
    assert checkout_calls == []


def test_nested_work_alias_is_rejected(test_path):
    targets = pert_exp._WorktreeTargets(test_path, None, "test")
    (test_path / "alias").symlink_to(test_path / "suite" / "child", target_is_directory=True)
    targets._reserve("first", "work", test_path / "suite")
    with pytest.raises(pert_exp.WorktreeTargetError, match="nested"):
        targets._reserve("second", "work", test_path / "alias")


@pytest.mark.parametrize("source", ["control", "plan", "existing", "inherited"])
def test_worktree_control_cannot_point_outside_its_checkout(test_path, checkout_calls, source):
    control = test_path / REPO_DIR
    plan = make_indata(test_path, ["first"])
    if source == "control":
        plan["Control_Experiment"] = {"config.yaml": {"control": str(test_path / "other")}}
    elif source == "plan":
        plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]["control"] = str(control)
    else:
        directory = control
        if source == "existing":
            generate(test_path, ["first"])
            directory = test_path / "first" / REPO_DIR
            checkout_calls.clear()
        config = directory / "config.yaml"
        config.write_text(config.read_text() + f"control: {control}\n")
        repo = git.Repo(directory)
        repo.index.add(["config.yaml"])
        repo.index.commit("Pin the control directory")

    before = branch_heads(test_path)
    experiment = pert_exp.PerturbationExperiment(control, plan)
    with pytest.raises(pert_exp.WorktreeTargetError, match="control.*config.yaml"):
        if source == "control":
            experiment.manage_control_expt()
        else:
            experiment.manage_perturb_expt()
    assert checkout_calls == []
    assert branch_heads(test_path) == before


@pytest.mark.parametrize("source, victim", [("second", "first"), ("first", "second"), ("ctrl", "first")])
def test_archive_alias_fails_before_payu_can_copy_metadata(test_path, real_payu, monkeypatch, source, victim):
    ExperimentGenerator(real_payu).run()
    directories = {name: test_path / name / REPO_DIR for name in ("first", "second")}
    directories[CONTROL_BRANCH] = test_path / REPO_DIR
    archives = {name: (path / "archive").resolve(strict=True) for name, path in directories.items()}
    archives[source].rename(test_path / "original")
    archives[source].symlink_to(archives[victim], target_is_directory=True)
    metadata = archives[victim] / "metadata.yaml"
    original = metadata.read_bytes()
    heads = branch_heads(test_path)
    checkout = Mock(wraps=checkout_branch)
    monkeypatch.setattr(pert_exp, "checkout_branch", checkout)

    real_payu.update(new_uuid=False, keep_uuid=True)
    with pytest.raises(pert_exp.WorktreeTargetError, match="archive"):
        ExperimentGenerator(real_payu).run()

    assert metadata.read_bytes() == original
    assert branch_heads(test_path) == heads
    checkout.assert_not_called()


def test_archive_owned_by_an_omitted_branch_is_not_overwritten(test_path, real_payu):
    ExperimentGenerator(real_payu).run()
    first = (test_path / "first" / REPO_DIR / "archive").resolve(strict=True)
    second = (test_path / "second" / REPO_DIR / "archive").resolve(strict=True)
    first.rename(test_path / "original")
    first.symlink_to(second, target_is_directory=True)
    metadata = second / "metadata.yaml"
    before = metadata.read_bytes()
    real_payu.update(new_uuid=False, keep_uuid=True)
    block = real_payu["Perturbation_Experiment"]["Parameter_block1"]
    block.clear()
    block["branches"] = ["first"]

    with pytest.raises(pert_exp.WorktreeTargetError, match="archive.*UUID"):
        ExperimentGenerator(real_payu).run()
    assert metadata.read_bytes() == before


@pytest.mark.parametrize("redirect, by_name", [(True, False), (False, False), (False, True)])
def test_fresh_clone_checks_the_selected_start_before_payu(test_path, checkout_calls, monkeypatch, redirect, by_name):
    import payu.branch
    import experiment_generator.experiment_generator as generator

    monkeypatch.setattr(generator, "clone", payu.branch.clone)
    monkeypatch.setattr(payu.branch, "checkout_branch", pert_exp.checkout_branch)
    source = test_path / REPO_DIR
    repo = git.Repo(source)
    config = source / "config.yaml"
    if redirect:
        config.write_text(config.read_text() + f"control: {source}\n")
    else:
        config.write_text(config.read_text() + "ncpus: 4\n")
    repo.index.add(["config.yaml"])
    selected = repo.index.commit("Select a non-default start")
    plan = make_indata(test_path / "new", ["first"])
    plan.update(
        repository_url=str(source),
        existing_branch="main",
        control_branch_name="trial",
        start_point=CONTROL_BRANCH if by_name else selected.hexsha,
    )
    experiment = ExperimentGenerator(plan)
    experiment._create_test_path()
    if redirect:
        with pytest.raises(pert_exp.WorktreeTargetError, match="control.*config.yaml"):
            experiment._clone_repository()
        assert checkout_calls == []
        assert not experiment.directory.exists()
    else:
        experiment._clone_repository()
        assert git.Repo(experiment.directory).active_branch.name == "trial"
        assert git.Repo(experiment.directory).head.commit.hexsha == selected.hexsha


def test_new_branch_with_inherited_uuid_checks_archive_before_checkout(test_path, real_payu):
    real_payu.update(new_uuid=False, keep_uuid=True)
    lab = test_path / "lab"
    victim = lab / "archive" / "other"
    victim.mkdir(parents=True)
    metadata = victim / "metadata.yaml"
    metadata.write_text("experiment_uuid: another-experiment\n")
    alias = victim.parent / f"{REPO_DIR}-first-12345678"
    alias.symlink_to(victim, target_is_directory=True)
    with pytest.raises(pert_exp.WorktreeTargetError, match="archive.*UUID"):
        ExperimentGenerator(real_payu).run()
    assert metadata.read_text() == "experiment_uuid: another-experiment\n"
    assert "first" not in branch_heads(test_path)


def test_new_prefix_is_ready_for_normal_payu_and_default_reruns(test_path, real_payu):
    from payu.metadata import Metadata

    plan = real_payu
    changes = plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]
    changes["experiment_prefix"] = ["ice", "ocean"]
    ExperimentGenerator(plan).run()
    heads = branch_heads(test_path)
    for branch, prefix in [("first", "ice"), ("second", "ocean")]:
        directory = test_path / branch / REPO_DIR
        metadata = Metadata(test_path / "lab" / "archive", config_path=directory / "config.yaml")
        metadata.set_experiment_name()
        assert metadata.experiment_name.startswith(f"{prefix}-{branch}-")
        assert (directory / "archive").resolve(strict=True) == metadata.lab_archive_path / metadata.experiment_name

    plan.update(new_uuid=False, keep_uuid=False)
    ExperimentGenerator(plan).run()
    assert branch_heads(test_path) == heads


def test_rename_respects_existing_uuid_policy(test_path, real_payu, capsys):
    plan = real_payu
    ExperimentGenerator(plan).run()
    capsys.readouterr()
    first = test_path / "first" / REPO_DIR
    heads = branch_heads(test_path)
    original = (first / "config.yaml").read_bytes()
    uuid = YAMLParser().load(first / "metadata.yaml")["experiment_uuid"]
    changes = plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]
    changes["experiment_prefix"] = "renamed"
    plan.update(new_uuid=False, keep_uuid=False)

    with pytest.raises(pert_exp.WorktreeTargetError, match="first.*archive"):
        ExperimentGenerator(plan).run()
    assert "directories are separate" not in capsys.readouterr().out
    assert branch_heads(test_path) == heads
    assert (first / "config.yaml").read_bytes() == original

    plan["keep_uuid"] = True
    ExperimentGenerator(plan).run()
    assert (first / "archive").resolve(strict=True).name == f"renamed-first-{uuid[:8]}"
    assert YAMLParser().load(first / "metadata.yaml")["experiment_uuid"] == uuid


def test_control_prefix_is_applied_before_payu_checkout(test_path, real_payu):
    plan = real_payu
    plan["Control_Experiment"] = {"config.yaml": {"experiment_prefix": "base"}}
    ExperimentGenerator(plan).run()
    for branch, parent in [(CONTROL_BRANCH, test_path), ("first", test_path / "first")]:
        archive = (parent / REPO_DIR / "archive").resolve(strict=True)
        assert archive.name.startswith(f"base-{branch}-")
    heads = branch_heads(test_path)
    plan.update(new_uuid=False, keep_uuid=False)
    ExperimentGenerator(plan).run()
    assert branch_heads(test_path) == heads


@pytest.mark.parametrize("environment", [False, True])
def test_launch_command_preserves_the_verified_lab(test_path, real_payu, monkeypatch, capsys, environment):
    import argparse
    import shlex

    from payu.cli import set_env_vars
    from payu.subcommands.args import laboratory

    relative = "../user's lab"
    if environment:
        monkeypatch.setenv("PAYU_LAB_PATH", relative)
        real_payu["lab_path"] = "../ignored"
    else:
        real_payu["lab_path"] = relative
    ExperimentGenerator(real_payu).run()
    lines = capsys.readouterr().out.splitlines()
    commands = [line.strip() for line in lines if "payu run --laboratory" in line]
    assert len(commands) == 1
    words = shlex.split(commands[0])
    assert words[:5] == ["env", "-u", "PAYU_LAB_PATH", "payu", "run"]
    parser = argparse.ArgumentParser()
    parser.add_argument(*laboratory["flags"], **laboratory["parameters"])
    lab_path = parser.parse_args(words[5:]).lab_path
    assert lab_path == str(test_path / "user's lab")
    assert set_env_vars(lab_path=lab_path)["PAYU_LAB_PATH"] == lab_path

    # Emulate the command's environment and directory without submitting a job.
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    for branch in ["first", "second"]:
        directory = test_path / branch / REPO_DIR
        monkeypatch.chdir(directory)
        lab = Laboratory("test", directory / "config.yaml", lab_path)
        assert Path(lab.archive_path) == (directory / "archive").resolve(strict=True).parent


def test_new_uuid_does_not_replace_an_unrelated_fixed_archive(test_path, real_payu):
    archive = test_path / "lab" / "archive" / "existing"
    archive.mkdir(parents=True)
    metadata = archive / "metadata.yaml"
    metadata.write_text("experiment_uuid: another-experiment\n")
    changes = real_payu["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]
    changes["experiment"] = ["existing", "other"]

    with pytest.raises(pert_exp.WorktreeTargetError, match="existing.*UUID"):
        ExperimentGenerator(real_payu).run()

    assert metadata.read_text() == "experiment_uuid: another-experiment\n"
    assert "first" not in branch_heads(test_path)


def test_fresh_control_prefix_uses_default_uuid_policy(test_path, real_payu, monkeypatch):
    source = test_path / REPO_DIR
    # Keep commits in the temporary clone under the local fixture's test identity.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(source / ".git" / "config"))
    real_payu.update(
        test_path=str(test_path / "new"),
        repository_url=str(source),
        control_branch_name="trial",
        new_uuid=False,
        keep_uuid=False,
        Control_Experiment={"config.yaml": {"experiment_prefix": "base"}},
    )
    ExperimentGenerator(real_payu).run()
    control = test_path / "new" / REPO_DIR
    archive = (control / "archive").resolve(strict=True)
    assert archive.name.startswith("base-trial-")
    assert not git.Repo(control).is_dirty()
    assert not list(archive.parent.glob(f"{REPO_DIR}-trial-*"))
    heads = branch_heads(test_path / "new")
    ExperimentGenerator(real_payu).run()
    assert branch_heads(test_path / "new") == heads


def test_missing_archive_without_uuid_override_stops_before_perturbations(test_path, checkout_calls, monkeypatch):
    monkeypatch.delenv("PAYU_LAB_PATH", raising=False)
    plan = make_indata(test_path, ["first"])
    plan.update(lab_path=str(test_path / "empty"), keep_uuid=False)
    heads = branch_heads(test_path)

    with pytest.raises(pert_exp.WorktreeTargetError, match="ctrl.*no matching archive") as error:
        pert_exp.PerturbationExperiment(test_path / REPO_DIR, plan).manage_perturb_expt()

    assert str(test_path / "empty" / "archive") in str(error.value)
    assert checkout_calls == []
    assert branch_heads(test_path) == heads


@pytest.mark.parametrize("linked", [True, False])
def test_refused_control_rename_preserves_config_and_link(test_path, real_payu, linked):
    control = test_path / REPO_DIR
    config = control / "config.yaml"
    original = config.read_bytes()
    if linked:
        template = control / "template.yaml"
        config.rename(template)
        config.symlink_to(template.name)
        repo = git.Repo(control)
        repo.git.add("config.yaml", "template.yaml")
        repo.index.commit("Use a relative configuration link")

    # The first case replaces the link during the edit. The second leaves
    # the file untouched because the requested setting is already absent.
    prefix = "renamed" if linked else "PRESERVE"
    real_payu.update(new_uuid=False, keep_uuid=False, Control_Experiment={"config.yaml": {"experiment_prefix": prefix}})
    heads = branch_heads(test_path)
    with pytest.raises(pert_exp.WorktreeTargetError, match="ctrl.*archive"):
        ExperimentGenerator(real_payu).run()

    assert config.is_symlink() == linked
    if linked:
        assert config.readlink() == Path("template.yaml")
    assert config.read_bytes() == original
    assert branch_heads(test_path) == heads
    assert not git.Repo(control).is_dirty()


@pytest.mark.parametrize("branches", ["first", ["group/member"]])
def test_control_preflight_leaves_invalid_branches_to_plan_validation(test_path, checkout_calls, branches):
    plan = make_indata(test_path, ["first"])
    plan["Control_Experiment"] = {}
    plan["Perturbation_Experiment"]["Parameter_block1"]["branches"] = branches
    heads = branch_heads(test_path)

    with pytest.raises(ValueError, match="branches must be a list|single directory name"):
        ExperimentGenerator(plan).run()

    assert [call["branch_name"] for call in checkout_calls] == [CONTROL_BRANCH]
    assert branch_heads(test_path) == heads
    assert not (test_path / "group").exists()


@pytest.mark.parametrize("worktrees", [False, True])
def test_archived_run_pins_control_and_restart_after_source_advances(test_path, real_payu, monkeypatch, worktrees):
    import json

    import payu.branch
    import experiment_generator.experiment_generator as generator

    monkeypatch.setattr(generator, "clone", payu.branch.clone)
    source = test_path / REPO_DIR
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(source / ".git" / "config"))
    repo = git.Repo(source)
    selected = repo.head.commit.hexsha
    parent = YAMLParser().load(source / "metadata.yaml")["experiment_uuid"]
    (source / "later").write_text("created after the archived run")
    repo.index.add(["later"])
    repo.index.commit("Advance the source branch")

    archive = test_path / "production"
    jobs = archive / "payu_jobs" / "0" / "run"
    jobs.mkdir(parents=True)
    job = {
        "payu_current_run": 0,
        "payu_run_status": 0,
        "payu_control_path": str(source),
        "payu_run_id": selected,
        "experiment_metadata": {"experiment_uuid": parent},
    }
    (jobs / "100.json").write_text(json.dumps(job))
    restart = archive / "restart000"
    restart.mkdir()
    (restart / "state").write_text("test restart")
    target = test_path / "derived"
    real_payu.update(
        test_path=str(target),
        source_experiment_path=str(archive),
        source_run=0,
        source_restart=True,
        control_branch_name="derived_control",
        use_worktrees=worktrees,
        new_uuid=False,
    )
    ExperimentGenerator(real_payu).run()
    result = git.Repo(target / REPO_DIR)
    for branch in ["derived_control", "first", "second"]:
        assert result.is_ancestor(result.commit(selected), result.commit(branch))
        assert "later" not in result.commit(branch).tree
        config = YAMLParser().parse(result.git.show(f"{branch}:config.yaml"))
        assert config["restart"] == str(restart)
        metadata = YAMLParser().parse(result.git.show(f"{branch}:metadata.yaml"))
        assert metadata["parent_experiment"] == parent
    assert repo.head.commit.hexsha != selected
    assert not repo.is_dirty()

    # Reuse the same Python plan without leaking derived restart values into it.
    assert "restart_path" not in real_payu
    before = branch_heads(target)
    ExperimentGenerator(real_payu).run()
    assert branch_heads(target) == before

    # Even the same commit can produce different restart states on different runs.
    other = archive / "payu_jobs" / "1" / "run"
    other.mkdir(parents=True)
    (other / "101.json").write_text(json.dumps({**job, "payu_current_run": 1}))
    (archive / "restart001").mkdir()
    with pytest.raises(ValueError, match="different source"):
        ExperimentGenerator({**real_payu, "source_run": 1}).run()
    assert branch_heads(target) == before
    assert not result.is_dirty()

    # A local provenance record alone cannot establish that the branch is still valid.
    result.heads["derived_control"].set_commit(result.commit(selected).parents[0])
    with pytest.raises(ValueError, match="no longer contains the source commit"):
        ExperimentGenerator(real_payu).run()


@pytest.mark.parametrize("destination", ["source", "unrelated"])
def test_source_plan_never_edits_an_unverified_destination(test_path, checkout_calls, destination):
    import json

    source = test_path / REPO_DIR
    repo = git.Repo(source)
    jobs = test_path / "production" / "payu_jobs" / "0" / "run"
    jobs.mkdir(parents=True)
    job = {
        "payu_current_run": 0,
        "payu_run_status": 0,
        "payu_control_path": str(source),
        "payu_run_id": repo.head.commit.hexsha,
    }
    (jobs / "100.json").write_text(json.dumps(job))
    target = source
    if destination == "unrelated":
        target = test_path / "unrelated"
        git.Repo.clone_from(source, target)
    plan = make_indata(test_path, ["first"])
    plan.update(
        source_experiment_path=str(jobs / "100.json"),
        repository_directory=target.name,
        Control_Experiment={"config.yaml": {"queue": "express"}},
    )
    original = (target / "config.yaml").read_bytes()
    with pytest.raises(ValueError, match="new destination"):
        ExperimentGenerator(plan).run()
    assert checkout_calls == []
    assert (target / "config.yaml").read_bytes() == original
    assert not repo.is_dirty()


@pytest.fixture
def archived_plan(test_path, real_payu, monkeypatch):
    """Select an earlier commit of a real local source and use a separate target."""
    import json

    import payu.branch
    import experiment_generator.experiment_generator as generator

    monkeypatch.setattr(generator, "clone", payu.branch.clone)
    source = test_path / REPO_DIR
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(source / ".git" / "config"))
    repo = git.Repo(source)
    selected = repo.head.commit.hexsha
    repository = test_path / "archive"
    jobs = repository / "payu_jobs" / "0" / "run"
    jobs.mkdir(parents=True)
    record = {
        "payu_control_path": str(source),
        "payu_current_run": 0,
        "payu_run_id": selected,
        "payu_run_status": 0,
        "experiment_metadata": {"experiment_uuid": YAMLParser().load(source / "metadata.yaml")["experiment_uuid"]},
    }
    (jobs / "job.json").write_text(json.dumps(record))
    (repository / "restart000").mkdir()
    (source / "later").write_text("not in selected revision")
    repo.index.add(["later"])
    repo.index.commit("Advance the source checkout")
    return dict(
        real_payu,
        source_experiment_path=str(repository),
        source_run=0,
        source_restart=True,
        test_path=str(test_path / "derived"),
        control_branch_name="derived_control",
        new_uuid=False,
        use_worktrees=False,
    )


@pytest.mark.parametrize("redirect", ["source", "control", "perturbation"])
def test_archived_clone_rejects_control_redirection_before_payu(test_path, archived_plan, monkeypatch, redirect):
    import json
    import payu.branch

    source = test_path / REPO_DIR
    repo = git.Repo(source)
    if redirect == "source":
        config = source / "config.yaml"
        config.write_text(config.read_text() + f"control: {source}\n")
        repo.index.add(["config.yaml"])
        selected = repo.index.commit("Override control in the archived revision")
        job = test_path / "archive" / "payu_jobs" / "0" / "run" / "job.json"
        job.write_text(json.dumps({**json.loads(job.read_text()), "payu_run_id": selected.hexsha}))
        repo.git.checkout("main")
    elif redirect == "control":
        archived_plan["Control_Experiment"] = {"config.yaml": {"control": str(source)}}
    else:
        archived_plan["Perturbation_Experiment"]["Parameter_block1"]["config.yaml"]["control"] = str(source)
    before = (source / "metadata.yaml").read_bytes()
    checkout = Mock(side_effect=AssertionError("Payu reached before validation"))
    monkeypatch.setattr(payu.branch, "checkout_branch", checkout)
    with pytest.raises(ValueError, match="control"):
        ExperimentGenerator(archived_plan).run()
    checkout.assert_not_called()
    assert (source / "metadata.yaml").read_bytes() == before
    assert not (test_path / "derived" / REPO_DIR).exists()


def test_archived_rerun_rejects_local_control_redirect(test_path, archived_plan):
    ExperimentGenerator(archived_plan).run()
    target = test_path / "derived" / REPO_DIR
    config = target / "config.yaml"
    config.write_text(config.read_text() + f"control: {test_path / REPO_DIR}\n")
    with pytest.raises(ValueError, match="Commit or stash"):
        ExperimentGenerator(archived_plan).run()
    repo = git.Repo(target)
    repo.index.add(["config.yaml"])
    repo.index.commit("Redirect the active perturbation")
    before = repo.head.commit
    with pytest.raises(ValueError, match="control"):
        ExperimentGenerator(archived_plan).run()
    assert repo.head.commit == before


@pytest.mark.parametrize("worktrees", [False, True])
@pytest.mark.parametrize("branch", ["ctrl", "main", "derived_control"])
def test_source_branch_collision_stops_before_checkout(test_path, archived_plan, monkeypatch, worktrees, branch):
    import payu.branch

    archived_plan["use_worktrees"] = worktrees
    archived_plan["Perturbation_Experiment"]["Parameter_block1"] = {"branches": [branch]}
    checkout = Mock(side_effect=AssertionError("unexpected payu checkout"))
    monkeypatch.setattr(payu.branch, "checkout_branch", checkout)
    with pytest.raises(ValueError, match="branch name"):
        ExperimentGenerator(archived_plan).run()
    checkout.assert_not_called()
    assert not (test_path / "derived" / REPO_DIR).exists()


@pytest.mark.parametrize("worktrees", [False, True])
def test_replaced_perturbation_cannot_inherit_a_later_source_commit(test_path, archived_plan, worktrees):
    archived_plan["use_worktrees"] = worktrees
    ExperimentGenerator(archived_plan).run()
    repo = git.Repo(test_path / "derived" / REPO_DIR)
    # The source tip still contains the archived commit in its history.
    # A check against that commit alone cannot establish branch ownership.
    repo.heads.first.set_commit(repo.commit("origin/ctrl"))
    before = branch_heads(test_path / "derived")
    with pytest.raises(ValueError, match="first.*provenance"):
        ExperimentGenerator(archived_plan).run()
    assert branch_heads(test_path / "derived") == before


def test_source_rerun_can_add_a_new_perturbation(test_path, archived_plan):
    ExperimentGenerator(archived_plan).run()
    target = test_path / "derived"
    before = branch_heads(target)
    archived_plan["Perturbation_Experiment"]["additional"] = {"branches": ["third"]}
    ExperimentGenerator(archived_plan).run()
    assert branch_heads(target).items() >= before.items()
    repo = git.Repo(target / REPO_DIR)
    assert repo.is_ancestor(repo.commit("derived_control"), repo.commit("third"))


@pytest.mark.parametrize("section", ["control", "perturbation"])
@pytest.mark.parametrize("override", ["REMOVE", "/another/restart001", None, ["PRESERVE", "REMOVE"]])
def test_source_restart_conflicts_are_rejected_before_clone(test_path, archived_plan, monkeypatch, section, override):
    block = archived_plan["Control_Experiment"]
    if section == "perturbation":
        block = archived_plan["Perturbation_Experiment"]["Parameter_block1"]
    block.setdefault("config.yaml", {})["restart"] = override
    clone = Mock(side_effect=AssertionError("Unexpected clone"))
    monkeypatch.setattr(ExperimentGenerator, "_clone_repository", clone)
    with pytest.raises(ValueError, match="source_restart.*restart"):
        ExperimentGenerator(archived_plan).run()
    clone.assert_not_called()
    assert not (test_path / "derived").exists()


@pytest.mark.parametrize("worktrees", [False, True])
def test_source_restart_allows_matching_and_preserved_values(test_path, archived_plan, worktrees):
    restart = str(test_path / "archive" / "restart000")
    archived_plan["use_worktrees"] = worktrees
    archived_plan["Control_Experiment"] = {"config.yaml": {"restart": restart}}
    block = archived_plan["Perturbation_Experiment"]["Parameter_block1"]
    block["config.yaml"]["restart"] = ["PRESERVE", restart]
    ExperimentGenerator(archived_plan).run()
    target = test_path / "derived"
    repo = git.Repo(target / REPO_DIR)
    for branch in ["derived_control", "first", "second"]:
        config = YAMLParser().parse(repo.git.show(f"{branch}:config.yaml"))
        assert config["restart"] == restart

    path = (target / "first" / REPO_DIR) if worktrees else (target / REPO_DIR)
    if not worktrees:
        repo.git.checkout("first")
    config = path / "config.yaml"
    config.write_text(config.read_text().replace(restart, "/other/restart001"))
    checkout = git.Repo(path)
    checkout.index.add(["config.yaml"])
    checkout.index.commit("Change restart outside the plan")
    before = branch_heads(target)
    with pytest.raises(ValueError, match="first.*restart"):
        ExperimentGenerator(archived_plan).run()
    assert branch_heads(target) == before


@pytest.mark.parametrize("redirect", ["config_path", "config.yaml", "metadata.yaml"])
def test_source_payu_files_must_stay_in_checkout(test_path, archived_plan, monkeypatch, redirect):
    import json
    import payu.branch

    source = test_path / REPO_DIR
    if redirect == "config_path":
        archived_plan["config_path"] = str(source / "config.yaml")
    else:
        repo = git.Repo(source)
        path = source / redirect
        path.rename(test_path / redirect)
        path.symlink_to(test_path / redirect)
        repo.index.add([redirect])
        selected = repo.index.commit("Link to an external payu file")
        job = test_path / "archive" / "payu_jobs" / "0" / "run" / "job.json"
        job.write_text(json.dumps({**json.loads(job.read_text()), "payu_run_id": selected.hexsha}))

    checkout = Mock(side_effect=AssertionError("Payu reached before file validation"))
    monkeypatch.setattr(payu.branch, "checkout_branch", checkout)
    with pytest.raises(ValueError, match=redirect):
        ExperimentGenerator(archived_plan).run()
    checkout.assert_not_called()
    assert not (test_path / "derived" / REPO_DIR).exists()


def test_source_payu_files_are_checked_again_on_reuse(test_path, archived_plan):
    target = test_path / "derived" / REPO_DIR
    archived_plan["config_path"] = str(target / "config.yaml")
    ExperimentGenerator(archived_plan).run()
    path = target / "metadata.yaml"
    path.rename(test_path / "metadata.yaml")
    path.symlink_to(test_path / "metadata.yaml")
    repo = git.Repo(target)
    repo.index.add(["metadata.yaml"])
    repo.index.commit("Redirect metadata outside the checkout")
    # Check the committed link even when another branch is checked out.
    repo.git.checkout("ctrl")
    before = repo.head.commit
    with pytest.raises(ValueError, match="metadata.yaml"):
        ExperimentGenerator(archived_plan).run()
    assert repo.head.commit == before


@pytest.mark.parametrize("worktrees", [False, True])
@pytest.mark.parametrize("keep_uuid, uppercase", [(False, False), (True, False), (True, True)])
def test_replaced_control_cannot_seed_a_new_perturbation(test_path, archived_plan, worktrees, keep_uuid, uppercase):
    import json

    if uppercase:
        job = test_path / "archive" / "payu_jobs" / "0" / "run" / "job.json"
        record = json.loads(job.read_text())
        record["payu_run_id"] = record["payu_run_id"].upper()
        job.write_text(json.dumps(record))
    archived_plan.update(use_worktrees=worktrees, source_restart=False, keep_uuid=keep_uuid)
    ExperimentGenerator(archived_plan).run()
    target = test_path / "derived"
    repo = git.Repo(target / REPO_DIR)
    if keep_uuid:
        # No new UUID, restart or control edits means there is no distinct control commit.
        assert repo.commit("derived_control") == repo.commit("origin/ctrl~1")
        ExperimentGenerator(archived_plan).run()
    repo.git.checkout("-B", "derived_control", "origin/ctrl")
    archived_plan["keep_uuid"] = True
    archived_plan["Perturbation_Experiment"]["additional"] = {"branches": ["third"]}
    before = branch_heads(target)
    with pytest.raises(ValueError, match="derived_control.*provenance"):
        ExperimentGenerator(archived_plan).run()
    assert branch_heads(target) == before
    assert "third" not in repo.heads
