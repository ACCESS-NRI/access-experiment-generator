import re
import shlex
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

import payu.branch
from payu.branch import clone
from payu.git_utils import git_clone
from payu.models import index as model_index
from .perturbation_experiment import PerturbationExperiment, _WorktreeTargets
from .base_experiment import BaseExperiment
from .source_experiment import apply_source_experiment

# directly use Payu api
# https://github.com/payu-org/payu/blob/master/payu/subcommands/list_cmd.py
VALID_MODELS = tuple(model_index)


class ExperimentGenerator(BaseExperiment):
    """
    Main class for setting up and managing ACCESS experiments.

    This class coordinates the full experiment lifecycle, including:
    - Validating model type
    - Cloning necessary repositories
    - Running control experiments
    - Running perturbation experiments (if enabled)
    """

    def __init__(self, indata: dict):
        """
        Initialise the ExperimentGenerator with parsed input configuration.

        Args:
            indata (dict): Dictionary containing input settings from the YAML input.
        """
        apply_source_experiment(indata)
        super().__init__(indata)

    def run(self) -> None:
        """
        Main function to set up experiments.
        """
        self._create_test_path()
        self._validate_model_type()
        self._clone_repository()
        experiment = PerturbationExperiment(self.directory, self.indata)
        experiment.manage_control_expt()
        if self.perturbation_enabled:
            experiment.manage_perturb_expt()

    def _create_test_path(self) -> None:
        """
        Creates the test directory if it doesn't exist.
        """
        if self.test_path.exists():
            print(f"-- Test directory {self.test_path} already exists!")
        else:
            self.test_path.mkdir(parents=True, exist_ok=True)
            print(f"-- Test directory {self.test_path} has been created!")

    def _validate_model_type(self) -> None:
        """
        Ensures the model type is supported.
        """
        if self.model_type not in VALID_MODELS:
            raise ValueError(f"{self.model_type} must be either {VALID_MODELS}!")

    def _clone_repository(self) -> None:
        """
        Clones the experiment repository if it doesn't already exist.
        """
        if self.directory.exists():
            print(f"-- Test dir: {self.directory} already exists, hence not cloning {self.repository_url}")
            return

        try:
            if self.use_worktrees:
                self._clone_worktree_control()
            else:
                clone(
                    repository=self.repository_url,
                    directory=self.directory,
                    branch=self.existing_branch,
                    keep_uuid=self.keep_uuid,
                    model_type=self.model_type,
                    config_path=self.config_path,
                    lab_path=self.lab_path,
                    new_branch_name=self.control_branch_name,
                    restart_path=self.restart_path,
                    parent_experiment=self.parent_experiment,
                    start_point=self.start_point,
                )
        except Exception as error:
            # Git refuses to read a repository owned by someone else
            # https://github.com/ACCESS-NRI/access-experiment-generator/issues/103
            match = re.search(r"detected dubious ownership in repository at ['\"](.+?)['\"]", str(error))
            if match is None:
                raise
            unsafe_repository = match.group(1)
            raise RuntimeError(
                f"Git refuses to read {unsafe_repository} because it belongs to another user. "
                "If you trust that repository, add an exception for the exact path Git reported:\n"
                f"    git config --global --add safe.directory {shlex.quote(unsafe_repository)}"
            ) from error

    def _clone_worktree_control(self) -> None:
        """Validate the selected revision before Payu can write to a configured control directory."""
        payu.branch.validate_repo_url(self.repository_url)
        restart = payu.branch.check_restart(self.restart_path) if self.restart_path else None
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.directory.parent) as staging:
            source = Path(staging) / self.directory.name
            repo = git_clone(self.repository_url, source, self.existing_branch).repo
            if self.start_point:
                start = self.start_point
                if start not in repo.heads and f"origin/{start}" in repo.refs:
                    start = f"origin/{start}"
                repo.git.checkout("--detach", repo.commit(start).hexsha)
            revision = repo.head.commit.hexsha
            payu.branch.check_config_path(source / "config.yaml")
            targets = _WorktreeTargets(self.directory, self.lab_path, self.model_type)
            targets.check_config(
                self.control_branch_name, self.directory, self.indata.get("Control_Experiment") or {}, source=source
            )
            targets.check_generated(
                self.control_branch_name,
                self.directory,
                before_checkout=True,
                new_branch=True,
                keep_uuid=self.keep_uuid,
                source=source,
            )
            source.rename(self.directory)

        experiment = PerturbationExperiment(self.directory, self.indata)
        edits = self.indata.get("Control_Experiment") or {}
        with (
            experiment._checkout_names(self.control_branch_name, self.directory, edits, targets, new=True),
            chdir(self.directory),
        ):
            payu.branch.checkout_branch(
                branch_name=self.control_branch_name,
                is_new_branch=True,
                keep_uuid=self.keep_uuid,
                start_point=revision,
                restart_path=restart,
                config_path=Path(self.config_path) if self.config_path else None,
                control_path=self.directory,
                model_type=self.model_type,
                lab_path=self.lab_path,
                parent_experiment=self.parent_experiment,
            )
        # Payu commits metadata only. Keep the first checkout clean for control setup.
        if experiment.gitrepository.repo.index.diff(None, paths="config.yaml"):
            experiment.gitrepository.commit("Configure the control experiment for payu", ["config.yaml"])
