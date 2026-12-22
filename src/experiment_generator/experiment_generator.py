import json
import re
import shlex
import stat
from collections.abc import Mapping
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

import git
import payu.branch
from payu.branch import clone
from payu.git_utils import git_clone
from payu.models import index as model_index
from ruamel.yaml import YAML
from .perturbation_experiment import PerturbationExperiment, _WorktreeTargets
from .base_experiment import BaseExperiment
from .common_var import _is_preserved_str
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
        if indata.get("source_experiment_path"):
            # Reusing a Python plan must not turn the inferred restart into an explicit one.
            indata = indata.copy()
        apply_source_experiment(indata)
        super().__init__(indata)

    def run(self) -> None:
        """
        Main function to set up experiments.
        """
        from_run = bool(self.indata.get("source_experiment_path"))
        if from_run:
            anchors = self._validate_source_destination()
        self._create_test_path()
        self._validate_model_type()
        self._clone_repository()
        experiment = PerturbationExperiment(self.directory, self.indata)
        experiment.manage_control_expt()
        if self.perturbation_enabled:
            experiment.manage_perturb_expt()
        if from_run:
            repo = git.Repo(self.directory)
            self._check_source_configs(repo)
            for branch in (self.control_branch_name, *self._source_branches()):
                anchors[branch] = repo.heads[branch].commit.hexsha
            record = {**self._source_identity(), "branches": anchors}
            self._source_record().write_text(json.dumps(record, sort_keys=True), encoding="utf-8")

    def _source_record(self) -> Path:
        # Local to this clone, independent of which branch is currently checked out.
        return self.directory / ".git" / "experiment-generator-source.json"

    def _source_identity(self) -> dict:
        return {
            "commit": self.start_point,
            "run": self.indata["source_run"],
            "parent": self.parent_experiment,
            "restart": str(self.restart_path) if self.restart_path else None,
            "control": self.control_branch_name,
            "repository": str(Path(self.repository_url).resolve()),
        }

    def _validate_source_destination(self) -> dict[str, str]:
        """Never apply an archived plan to its own source or to an unrelated checkout."""
        if self.directory.is_relative_to(Path(self.repository_url).resolve()):
            raise ValueError("Choose a new destination outside the source repository.")
        config = self.directory / "config.yaml"
        if self.config_path and self.directory / self.config_path != config:
            raise ValueError(f"Omit config_path or use the destination file {config}.")
        self.config_path = config
        for changes in self._source_config_edits():
            if "control" in changes:
                raise ValueError("Omit config.yaml control overrides when deriving an experiment from a source run.")
            if self.indata.get("source_restart") and "restart" in changes:
                restart = changes["restart"]
                values = restart if isinstance(restart, list) else [restart]
                if not values or any(not _is_preserved_str(v) and v != str(self.restart_path) for v in values):
                    raise ValueError(
                        f"source_restart selects {self.restart_path}. Omit config.yaml restart edits or use PRESERVE."
                    )
        if not self.directory.exists():
            return {}

        record = self._source_record()
        saved = json.loads(record.read_text(encoding="utf-8")) if record.is_file() else {}
        anchors = saved.pop("branches", {})
        if saved != self._source_identity():
            raise ValueError(f"{self.directory} has an unknown or different source. Choose a new destination.")
        repo = git.Repo(self.directory)
        if self.control_branch_name not in repo.heads or not repo.is_ancestor(
            repo.commit(self.start_point), repo.heads[self.control_branch_name].commit
        ):
            raise ValueError("The control branch no longer contains the source commit. Choose a new destination.")

        # Payu may read the current checkout before switching to the requested branch.
        if repo.is_dirty():
            raise ValueError(f"Commit or stash changes in {self.directory} before reusing the derived experiment.")
        self._check_source_branches(repo, anchors)
        self._check_source_configs(repo)
        return anchors

    @staticmethod
    def _check_payu_files(tree: git.Tree, checkout: Path) -> None:
        """Payu writes these files during checkout, following any symbolic links."""
        for name in ("config.yaml", "metadata.yaml"):
            if (checkout / name).is_symlink() or (name in tree and stat.S_ISLNK(tree[name].mode)):
                raise ValueError(f"Use a regular file for {name} when deriving an experiment from a source run.")

    def _check_source_configs(self, repo: git.Repo) -> None:
        """Verify the committed settings before reusing a checkout and before recording its source."""
        for branch in {self.control_branch_name, *self._source_branches()}:
            if branch in repo.heads:
                checkout = self.directory
                if self.use_worktrees and branch != self.control_branch_name:
                    checkout = self.directory.parent / branch / self.directory.name
                tree = repo.heads[branch].commit.tree
                self._check_payu_files(tree, checkout)
                config = YAML(typ="safe").load(tree["config.yaml"].data_stream.read())
                _WorktreeTargets._check_control(branch, checkout, config)
                if self.indata.get("source_restart") and config.get("restart") != str(self.restart_path):
                    raise ValueError(
                        f"Branch '{branch}' must use restart {self.restart_path}. "
                        "Restore its config.yaml or choose a new destination."
                    )

    def _check_source_branches(self, repo: git.Repo, anchors: dict[str, str]) -> None:
        """Distinguish generated experiments from branches inherited by git clone."""
        inherited = {ref.remote_head for ref in repo.remotes.origin.refs}
        for branch in self._source_branches():
            if branch == self.control_branch_name or branch in inherited:
                raise ValueError(f"Choose a perturbation branch name distinct from the control and source: {branch}.")
        for branch in (self.control_branch_name, *self._source_branches()):
            if branch in repo.heads:
                anchor = anchors.get(branch)
                tip = repo.heads[branch].commit
                # With keep_uuid and no edits, payu may leave the branch at the archived commit.
                # Its descendants alone cannot distinguish this experiment from later source runs.
                if anchor == self.start_point.lower() and tip.hexsha != anchor:
                    raise ValueError(
                        f"Branch '{branch}' has unverified provenance. Restore {anchor} or choose a new destination."
                    )
                if not anchor or not repo.is_ancestor(repo.commit(anchor), tip):
                    raise ValueError(f"Branch '{branch}' has unverified provenance. Choose a new destination.")

    def _source_branches(self):
        for block in (self.perturbation_enabled or {}).values():
            yield from block.get("branches", [])

    def _source_config_edits(self):
        blocks = [self.indata.get("Control_Experiment") or {}, *(self.perturbation_enabled or {}).values()]
        for block in blocks:
            for filename, changes in block.items():
                if Path(filename) == Path("config.yaml") and isinstance(changes, Mapping):
                    yield changes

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
            if self.use_worktrees or self.indata.get("source_experiment_path"):
                self._clone_checked_control()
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

    def _clone_checked_control(self) -> None:
        """Validate the selected revision before Payu can write to a configured control directory."""
        payu.branch.validate_repo_url(self.repository_url)
        restart = payu.branch.check_restart(self.restart_path) if self.restart_path else None
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=self.directory.parent) as staging:
            source = Path(staging) / self.directory.name
            repo = git_clone(self.repository_url, source, self.existing_branch).repo
            if self.indata.get("source_experiment_path"):
                self._check_source_branches(repo, {})
            if self.start_point:
                start = self.start_point
                if start not in repo.heads and f"origin/{start}" in repo.refs:
                    start = f"origin/{start}"
                repo.git.checkout("--detach", repo.commit(start).hexsha)
            if self.indata.get("source_experiment_path"):
                self._check_payu_files(repo.head.commit.tree, source)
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
