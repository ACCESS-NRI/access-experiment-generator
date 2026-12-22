import os
import pwd
import shlex
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping  # , Sequence  # , Hashable
from payu.branch import checkout_branch
from payu.errors import PayuRuntimeError
from payu.fsops import read_config
from payu.metadata import HARD_SWEPT_UUID, Metadata
from .base_experiment import BaseExperiment
from payu.git_utils import GitRepository
from .config_file_updater import ConfigFileUpdater, _configuration_path, _is_namelist
from .common_var import BRANCH_KEY, _is_removed_str, _is_preserved_str, _is_seq
from .utils import _strip_preserved, update_config_entries
from .state_store import RemoveStateStore


def _validate_files(directory: Path, filenames) -> None:
    """Check the entire batch before applying the first edit."""
    unknown = []
    for filename in filenames:
        _configuration_path(directory, filename)
        if ConfigFileUpdater.parser_for(str(filename)) is None:
            unknown.append(str(filename))
    if unknown:
        raise ValueError(
            f"\n -- No parser available for {', '.join(unknown)}, so nothing can be changed in "
            f"{'these files' if len(unknown) > 1 else 'this file'}: check the file names in the YAML input"
        )


@dataclass
class ExperimentDefinition:
    """
    Data class representing the definition of a perturbation experiment.

    Attributes:
        block_name (str): Top-level blocks (eg Parameter_block) from the YAML configuration.
        branch_name (str): git branch name for this experiment.
        file_params (dict): parameter dictionaries.
    """

    block_name: str
    branch_name: str
    file_params: dict[str, dict]


class WorktreeTargetError(ValueError):
    """Payu destinations conflict or cannot be determined for this plan."""


class _WorktreeTargets:
    """Check predicted Payu destinations and actual symlinks in the same registry."""

    def __init__(self, control: Path, lab_path: str | Path | None, model_type: str):
        override = os.environ.get("PAYU_LAB_PATH", lab_path)
        self.lab_path = (control / override).resolve() if override else None
        self.model_type = model_type
        self.control = control
        self.targets: dict[Path, tuple[str, str]] = {}
        # Keep one example beneath each parent so discovery order does not matter.
        self.descendants: dict[Path, Path] = {}

    def _reserve(self, branch: str, kind: str, path: Path) -> None:
        target = path.resolve()
        overlap = next((parent for parent in target.parents if parent in self.targets), self.descendants.get(target))
        if overlap is not None:
            owner, other_kind = self.targets[overlap]
            raise WorktreeTargetError(
                f"Payu directories are nested: '{owner}' uses {overlap} for {other_kind} and "
                f"'{branch}' uses {target} for {kind}. Choose separate directories and rerun the generator."
            )
        for parent in target.parents:
            self.descendants.setdefault(parent, target)
        previous, previous_kind = self.targets.setdefault(target, (branch, kind))
        if previous != branch:
            raise WorktreeTargetError(
                f"Branches '{previous}' and '{branch}' share Payu {kind} target {target}. "
                "In config.yaml or your plan, use different experiment names or remove the "
                "'experiment' setting and enable metadata. If a link redirects both paths, "
                "correct the link. Then rerun the generator."
            )
        if previous_kind != kind:
            raise WorktreeTargetError(
                f"Branch '{branch}' uses {target} for both archive and work. "
                "Give archive and work separate directories in the Payu laboratory and rerun the generator."
            )

    @staticmethod
    def _check_control(branch: str, directory: Path, config: dict) -> None:
        # Payu reads the branch and UUID from this path when launched independently.
        control = config.get("control", str(directory.resolve()))
        if not isinstance(control, str) or Path(control) != directory.resolve():
            raise WorktreeTargetError(
                f"Branch '{branch}' needs its own control directory {directory}. "
                "Remove the 'control' override from config.yaml and the experiment plan."
            )

    def _check_name(self, branch: str, directory: Path, config: dict) -> None:
        self._check_control(branch, directory, config)
        name = config.get("experiment")
        if not name or not name.strip():
            if config.get("metadata", {}).get("enable", True):
                return  # Payu assigns a branch/UUID name at checkout.
            name = directory.name

        lab = self._laboratory(directory, config)
        for kind in ("archive", "work"):
            self._reserve(branch, kind, lab / kind / name)

    def _laboratory(self, directory: Path, config: dict) -> Path:
        """Resolve Payu's default path without initialising a laboratory during preflight."""
        if self.lab_path is not None:
            return self.lab_path

        name = Path(config.get("laboratory", self.model_type or config.get("model")))
        if name.is_absolute():
            return name

        # Match Payu's search order and resolve relative paths in the future checkout.
        if "shortpath" in config:
            shortpath = Path(config["shortpath"])
        else:
            base = next(path for path in (Path("/short"), Path("/scratch"), Path(".")) if path.exists())
            shortpath = base / config.get("project", os.environ.get("PROJECT", ""))
        user = config.get("user", pwd.getpwuid(os.getuid()).pw_name)
        return directory / shortpath / user / name

    def check_generated(
        self,
        branch: str,
        directory: Path,
        *,
        before_checkout: bool = False,
        keep_uuid: bool = False,
        new_branch: bool = False,
        source: Path | None = None,
    ) -> None:
        """Resolve known targets before a checkout and require a usable identity afterwards."""
        config_path = (source or directory) / "config.yaml"
        config = read_config(config_path)
        self._check_control(branch, directory, config)
        lab = self._laboratory(directory, config)
        metadata = Metadata(lab / "archive", config_path=config_path, branch=branch, control_path=source or directory)
        fixed_name = (config.get("experiment") or "").strip()
        fresh_uuid = new_branch and (not keep_uuid or not metadata.uuid or metadata.uuid == HARD_SWEPT_UUID)
        if before_checkout and metadata.enabled and fresh_uuid and not fixed_name:
            return  # No predictable automatic name until Payu generates the UUID.
        if metadata.enabled and not fixed_name:
            if not metadata.uuid or metadata.uuid == HARD_SWEPT_UUID:
                if before_checkout:
                    return  # Payu has yet to assign the UUID.
                hint = "For a new control, add Control_Experiment: {}. " if directory == self.control else ""
                raise WorktreeTargetError(
                    f"Cannot verify Payu directories for '{branch}' in {directory}. "
                    f"No usable UUID in metadata.yaml. {hint}"
                    "Restore the original metadata for an existing experiment. Only request a new UUID "
                    "if you intend to start a new archive, then rerun the generator."
                )
        # Ask Payu to resolve the existing name, including its legacy archive fallback.
        # setup() would also be allowed to generate a fresh UUID.
        try:
            # Preflight must inspect the candidate even if Payu has yet to create it.
            # For a completed checkout honour the plan's actual UUID policy.
            metadata.set_experiment_name(keep_uuid=before_checkout or keep_uuid, is_new_experiment=new_branch)
        except PayuRuntimeError as error:
            raise WorktreeTargetError(f"Branch '{branch}' has no matching archive in {lab / 'archive'}.") from error
        archive = lab / "archive" / metadata.experiment_name
        if (
            before_checkout
            and metadata.enabled
            and archive.exists()
            and (fresh_uuid or not metadata.has_archive(metadata.experiment_name))
        ):
            # keep_uuid can select the generated name even when Payu rejected the UUID
            # in its existing archive. The owner may not be part of the current plan.
            raise WorktreeTargetError(
                f"Branch '{branch}' would write to archive {archive} with a different UUID. "
                "Restore the correct archive or select a separate laboratory before rerunning."
            )
        for kind in ("archive", "work"):
            self._reserve(branch, kind, lab / kind / metadata.experiment_name)

    def check_config(self, branch: str, directory: Path, files: dict, *, source: Path | None = None) -> None:
        # Payu checks out the branch before the generator applies config.yaml edits.
        # Check both the checkout name and the name a subsequent run would use.
        # For a new branch, read the control files but resolve shortpath in the future worktree.
        config_path = (source or directory) / "config.yaml"
        config = read_config(config_path)
        self._check_name(branch, directory, config)
        for filename, params in files.items():
            if Path(filename) == Path("config.yaml") and isinstance(params, Mapping):
                keys = {"control", "experiment", "metadata", "laboratory", "shortpath", "project", "user"}
                changes = {k: v for k, v in params.items() if k in keys}
                if changes:
                    update_config_entries(config, changes)
                    self._check_name(branch, directory, config)

    def check_links(self, branch: str, directory: Path) -> None:
        # Payu can also select a legacy archive. The work link may not exist until setup.
        for kind in ("archive", "work"):
            link = directory / kind
            if link.is_symlink():
                self._reserve(branch, kind, link)


class PerturbationExperiment(BaseExperiment):
    """
    Class to manage perturbation experiments by applying parameter sensitivity tests.
      - Parsing nested YAML definitions into flat experiment configurations.
      - Creating or checking out Git branches for each perturbation.
      - Applying file-specific parameter updates using relevant updaters.
      - Committing changes on each branch to record the perturbation setup.
    """

    def __init__(self, directory: str | Path, indata: dict) -> None:
        super().__init__(indata)
        self.directory = Path(directory)
        self.gitrepository = GitRepository(self.directory)

        # state store for managing parameter removals
        self.state_store = RemoveStateStore(self.directory)

        # updater for every configuration file that has a parser, in the control directory
        self.configfileupdater = ConfigFileUpdater(directory)

    def _apply_updates(
        self, file_params: dict[str, dict], state: dict | None = None, directory: Path | None = None
    ) -> None:
        """
        Apply a dict of `{filename: parameters}` to different config files in `directory`
        (the control directory by default).
        """
        directory = directory or self.directory
        _validate_files(directory, file_params)
        # a worktree's files are updated by an updater of their own
        updater = self.configfileupdater if directory == self.directory else ConfigFileUpdater(directory)
        for filename, params in file_params.items():
            # strip "PRESERVE" markers first, so that the updaters only see the changes to make
            should_apply, params = _strip_preserved(params)
            if not should_apply:
                params = {}

            updater.update_params(params, filename, state=state)

    def _run_checkout(self, directory: Path | None = None, **kwargs) -> None:
        """
        Run Payu checkout from an experiment directory (the control directory by default).
        """
        original_directory = Path.cwd()
        # Payu resolves relative laboratory paths from its checkout directory. Keep the
        # control checkout's interpretation, including the environment override.
        lab_env = os.environ.get("PAYU_LAB_PATH")
        relative_env = directory is not None and lab_env and not Path(lab_env).is_absolute()
        try:
            if relative_env:
                os.environ["PAYU_LAB_PATH"] = str((self.directory / lab_env).resolve())
            elif directory is not None and kwargs.get("lab_path") and not Path(kwargs["lab_path"]).is_absolute():
                kwargs["lab_path"] = (self.directory / kwargs["lab_path"]).resolve()
            # Payu resolves some experiment configuration from the current
            # working directory, even when config_path is absolute.
            os.chdir(directory or self.directory)
            checkout_branch(**kwargs)
        finally:
            if relative_env:
                os.environ["PAYU_LAB_PATH"] = lab_env
            os.chdir(original_directory)

    def _checkout_existing_branch(self, branch_name: str, directory: Path | None = None) -> None:
        """
        Checkout an existing experiment branch using the requested UUID policy, either in the
        control directory or, when `directory` is given, in that worktree.

        The laboratory is set as when the branch was created, so Payu looks for the archive and
        points the archive/work symlinks in the same place.
        """
        # Pin the checkout in worktree mode, including when switching back to control.
        control_kwargs = {}
        if self.use_worktrees or self.indata.get("source_experiment_path") or directory is not None:
            control_kwargs["control_path"] = directory or self.directory
        self._run_checkout(
            directory,
            branch_name=branch_name,
            is_new_branch=False,
            is_new_experiment=self.new_uuid,
            keep_uuid=self.keep_uuid,
            start_point=branch_name,
            config_path=(directory or self.directory) / "config.yaml",
            model_type=self.model_type,
            lab_path=self.lab_path,
            **control_kwargs,
        )

    @contextmanager
    def _checkout_names(self, branch: str, directory: Path, files: dict, targets: _WorktreeTargets, *, new=False):
        """Let Payu see the final name when selecting an archive, without creating a second UUID."""
        names = {}
        for filename, params in files.items():
            if Path(filename) == Path("config.yaml") and isinstance(params, Mapping):
                names.update({key: params[key] for key in ("experiment", "experiment_prefix") if key in params})

        def check_identity():
            targets.check_generated(
                branch, directory, before_checkout=True, new_branch=new or self.new_uuid, keep_uuid=self.keep_uuid
            )

        if not names:
            check_identity()
            yield
            return

        path = directory / "config.yaml"
        original = path.read_bytes()
        link = path.readlink() if path.is_symlink() else None
        self._apply_updates({"config.yaml": names}, directory=directory)
        try:
            check_identity()
            yield
        except Exception as error:
            # A refused rename must leave a clean checkout so the corrected plan can run.
            if link is not None and not path.is_symlink():
                path.unlink()
                path.symlink_to(link)
            elif link is None and path.read_bytes() != original:
                path.write_bytes(original)
            if isinstance(error, PayuRuntimeError) and "No archive matching" in str(error):
                raise WorktreeTargetError(
                    f"Branch '{branch}' has no matching archive for the requested name. "
                    "Keep the original name or explicitly select the intended UUID policy."
                ) from error
            raise

    def _prepare_control_checkout(self, branches, files: dict | None = None) -> tuple[str, _WorktreeTargets]:
        """Protect the control checkout before switching or committing in worktree mode."""
        if self.control_branch_name not in branches:
            raise ValueError(f"Control branch '{self.control_branch_name}' is missing from {self.directory}.")
        repo = self.gitrepository.repo
        if repo.head.is_detached:
            raise RuntimeError(f"Check out '{self.control_branch_name}' in {self.directory} before continuing.")
        if repo.is_dirty():
            raise RuntimeError(f"Commit or stash uncommitted changes in {self.directory} before generating worktrees.")
        previous = repo.active_branch.name
        if previous != self.control_branch_name:
            # Inspect the actual control configuration before Payu touches metadata.
            repo.heads[self.control_branch_name].checkout()
        targets = _WorktreeTargets(self.directory, self.lab_path, self.model_type)
        targets.check_config(self.control_branch_name, self.directory, files or {})
        self._check_existing_targets(targets)
        return previous, targets

    def _check_existing_targets(self, targets: _WorktreeTargets) -> None:
        """Payu copies metadata during checkout, so inspect all available destinations first."""
        targets.check_generated(self.control_branch_name, self.directory, before_checkout=True)
        targets.check_links(self.control_branch_name, self.directory)
        blocks = self.indata.get("Perturbation_Experiment") or {}
        registered = self._list_worktrees()
        for block in blocks.values():
            branches = block.get(BRANCH_KEY)
            if not isinstance(branches, list):
                continue  # The plan validator reports malformed branch lists.
            for branch in branches:
                if not isinstance(branch, str) or "/" in branch or "\0" in branch:
                    continue
                directory = self._worktree_path(branch)
                if registered.get(directory.resolve()) == branch and (directory / "config.yaml").is_file():
                    targets.check_generated(branch, directory, before_checkout=True)
                    targets.check_links(branch, directory)

    def manage_control_expt(self) -> None:
        """
        Update files for the control branch (name held in `self.control_branch_name`).
        """
        control_data = self.indata.get("Control_Experiment")
        if control_data is None:
            warnings.warn(
                "No Control_Experiment block provided in the input YAML file. Skipping control branch updates.",
                UserWarning,
            )
            return
        _validate_files(self.directory, control_data)

        # Ensure we are on the control branch
        branch_names = {i.name for i in self.gitrepository.repo.branches}
        if self.use_worktrees:
            _, targets = self._prepare_control_checkout(branch_names, control_data)
            with self._checkout_names(self.control_branch_name, self.directory, control_data, targets):
                self._checkout_existing_branch(self.control_branch_name)
        elif self.control_branch_name in branch_names:
            self._checkout_existing_branch(self.control_branch_name)

        state = self.state_store.load_state(self.control_branch_name)

        # e.g. ice/cice_in.nml or ice_in, relative to the experiment directory
        file_params = {filename: params for filename, params in control_data.items() if params}
        missing = [filename for filename in file_params if not (self.directory / filename).is_file()]
        if missing:
            raise ValueError(
                f"\n -- {', '.join(missing)}: not in the repository, so nothing can be changed in "
                f"{'these files' if len(missing) > 1 else 'this file'}: check the file names in the YAML input"
            )
        self._apply_updates(file_params, state=state)

        # save state after updates
        self.state_store.save_state(self.control_branch_name, state)

        # Commit if anything actually changed
        modified_files = [item.a_path for item in self.gitrepository.repo.index.diff(None)]
        commit_message = f"Updated control files: {modified_files}"
        self.gitrepository.commit(commit_message, modified_files)

    def manage_perturb_expt(self) -> None:
        """
        Manage the overall perturbation experiment workflow:
          1. Validate presence of perturbation data.
          2. Collect flat list of ExperimentDefinition instances.
          3. Check existing local Git branches.
          4. Loop through each definition:
             a. Set up the branch.
             b. Update experiment files.
             c. Commit modified files.
        """
        # main section, top level key that groups different namelists
        namelists = self.indata.get("Perturbation_Experiment")
        if not namelists:
            warnings.warn(
                "\nNO Perturbation were provided, hence skipping parameter-tunning tests!",
                UserWarning,
            )
            return

        # collect all experiment definitions as a flat list
        experiment_definitions = self._collect_experiment_definitions(namelists)
        # before any branch is set up
        filenames = dict.fromkeys(name for d in experiment_definitions for name in d.file_params)
        _validate_files(self.directory, filenames)

        # check local branches
        local_branches = self.gitrepository.local_branches_dict()

        if self.use_worktrees:
            self._prepare_worktrees(experiment_definitions, local_branches)
            targets = _WorktreeTargets(self.directory, self.lab_path, self.model_type)
            targets.check_generated(self.control_branch_name, self.directory, keep_uuid=self.keep_uuid)
            targets.check_links(self.control_branch_name, self.directory)
            for definition in experiment_definitions:
                if definition.branch_name not in local_branches:
                    # New worktrees inherit the control configuration.
                    path = self._worktree_path(definition.branch_name)
                    targets.check_config(definition.branch_name, path, definition.file_params, source=self.directory)
                    targets.check_generated(
                        definition.branch_name,
                        path,
                        before_checkout=True,
                        new_branch=True,
                        keep_uuid=self.keep_uuid,
                        source=self.directory,
                    )

        # setup each experiment (create branch names and print actions)
        experiment_directories = []
        for expt_def in experiment_definitions:
            if self.use_worktrees:
                directory = self._setup_worktree(expt_def, local_branches, targets)
                targets.check_links(expt_def.branch_name, directory)
                gitrepository = GitRepository(directory)
            else:
                self._setup_branch(expt_def, local_branches)
                directory = self.directory
                gitrepository = self.gitrepository
            branch = expt_def.branch_name

            # the state store always lives in the control directory, keyed by branch
            state = self.state_store.load_state(branch)

            # then pass state into updates
            self._apply_updates(expt_def.file_params, state=state, directory=directory)

            # save state after updates
            self.state_store.save_state(branch, state)

            modified_files = [item.a_path for item in gitrepository.repo.index.diff(None)]
            commit_message = f"Updated perturbation files: {modified_files}"
            gitrepository.commit(commit_message, modified_files)
            if self.use_worktrees:
                targets.check_generated(branch, directory, keep_uuid=self.keep_uuid)
            experiment_directories.append(directory)

        if self.use_worktrees and experiment_directories:
            count = len(experiment_directories) + 1
            print(f"-- Payu archive and work directories are separate for all {count} experiments in this plan.")
            print("-- Perturbation experiment directories:")
            for directory in experiment_directories:
                print(f"   {directory}")
            if targets.lab_path is not None:
                # Payu reads the environment before --laboratory, but forwards the CLI
                # argument to the scheduler. Clear the override for this command only.
                print("-- From the chosen directory, use this command to keep the verified laboratory:")
                print(f"   env -u PAYU_LAB_PATH payu run --laboratory {shlex.quote(str(targets.lab_path))}")

    def _collect_experiment_definitions(self, namelists: dict) -> list[ExperimentDefinition]:
        """
        Collects and returns a list of experiment definitions based on provided perturbation namelists.
        """
        experiment_definitions = []
        for block_name, blockcontents in namelists.items():
            branch_keys = f"{BRANCH_KEY}"
            if branch_keys not in blockcontents:
                warnings.warn(
                    f"\nNO {branch_keys} were provided, hence skipping parameter-sensitivity tests!",
                    UserWarning,
                )
                continue
            branch_names = blockcontents[branch_keys]
            if self.use_worktrees and not isinstance(branch_names, list):
                raise ValueError(f"{block_name}: branches must be a list of branch names.")
            total_exps = len(branch_names)

            # all other keys hold file-specific parameter configurations
            file_params_all = {k: v for k, v in blockcontents.items() if k != branch_keys}

            for indx, branch_name in enumerate(branch_names):
                single_run_file_params = {}
                for filename, param_dict in file_params_all.items():
                    run_specific_params = self._extract_run_specific_params(
                        param_dict,
                        indx,
                        total_exps,
                        unwrap_broadcast_scalars=_is_namelist(str(filename)) or filename == "nuopc.runconfig",
                    )
                    if self.use_worktrees and Path(filename) == Path("config.yaml"):
                        # A broadcast boolean must stay scalar even when adding the entire
                        # metadata block. Payu treats a non-empty list such as [False] as true.
                        metadata = run_specific_params.get("metadata")
                        if isinstance(metadata, Mapping):
                            enabled = metadata.get("enable")
                            if isinstance(enabled, list) and len(enabled) == 1 and isinstance(enabled[0], bool):
                                metadata["enable"] = enabled[0]
                    single_run_file_params[filename] = run_specific_params

                experiment_definitions.append(
                    ExperimentDefinition(
                        block_name=block_name,
                        branch_name=branch_name,
                        file_params=single_run_file_params,
                    )
                )

        return experiment_definitions

    def _extract_run_specific_params(
        self, nested_dict: dict, indx: int, total_exps: int, *, unwrap_broadcast_scalars: bool = False
    ) -> dict:
        """
        Recursively extract parameters for a specific run index from nested structures.
        It handles,
         - nested Mappings (dict-like),
         - plain lists, lists of lists, and lists of dicts,
         - broadcasting single values across all branches,
         - removing explicit delete markers (only the literal REMOVED string).

        Rules:
         - Mapping (dict): recursively extract for each key.
         - list of dicts:
            - outer_len == 1; treats as a broadcast, unwraps the inner dict and applies it to all branches.
            - outer_len == total_exps; extracts by index.
            - else -> error (len must equal total_exps)
         - list of lists:
            - if outer length == 1
                - if inner is empty, drops the parent key.
                - if inner contains dicts, select each dict's values for this branch in place.
                - else applies _select_from_list to the inner list.
            - if outer length == total_exps: extracts by index.
            - else -> error (len must equal total_exps)
         - plain list (scalars, strings):
            - if outer length == 1: broadcasts the single value to all branches.
            - For namelists and NUOPC runconfig, a broadcast value reaches the updater as a scalar, including markers.
              positional markers are given as a list of lists, e.g. `[[REMOVE, PRESERVE]]`.
            - if outer length == total_exps: extracts by index.
            - else -> error (len must equal total_exps)
         - other scalar / strings: broadcasts the single value to all branches.

         - Special markers:
            -  REMOVE: keep it in the result so that later updaters can drop the key.
            -  PRESERVE: also keep it in the result so that later stripping
              (via _strip_preserved or update_config_entries) decides whether to
              keep or drop it.
            - None or null etc: preserved as-is (not removed).

         -  Filtering:
            - After cleaning, empty lists and empty dicts are dropped (parent key omitted).
            - `None`/null values are preserved as-is (not removed).
        """

        def _filter_value(x):
            """
            Clean values; return (keep: bool, cleaned).
            """
            # Preserve explicit delete marker as a value (not dropped here)
            if _is_removed_str(x):
                return True, x

            if _is_preserved_str(x):
                # keep marker so list merger can interpret it at element level
                return True, x

            # Mapping (dict, CommentedMap, etc); clean values and prune empties
            if isinstance(x, Mapping):
                res = type(x)()
                for k, v in x.items():
                    keep_v, filtered_v = _filter_value(v)
                    if keep_v:
                        res[k] = filtered_v
                return (False, None) if not res else (True, res)

            # Sequence (list etc); clean each element and drop empties/_drop
            if _is_seq(x):
                if len(x) == 1 and _is_preserved_str(x[0]):
                    return True, x

                elements = []
                for v in x:
                    keep_v, filtered_v = _filter_value(v)
                    elements.append(filtered_v)
                return (False, None) if not elements else (True, elements)

            # # Scalar, str, None, etc
            return True, x

        def _select_from_list(row: list):
            """
            Clean a list and select the appropriate element for this run index.
            """
            keep_v, cleaned = _filter_value(row)
            if not keep_v:
                return False, None
            # Propagate literal REMOVE (non-sequence) upwards
            if _is_removed_str(cleaned) and not _is_seq(cleaned):
                return True, cleaned
            return True, cleaned

        def extract(mapping):
            return self._extract_run_specific_params(
                mapping, indx, total_exps, unwrap_broadcast_scalars=unwrap_broadcast_scalars
            )

        result = {}
        for key, value in nested_dict.items():
            # nested dictionary (Mapping)
            if isinstance(value, Mapping):
                keep_v, cleaned = _filter_value(extract(value))
                if keep_v:
                    result[key] = cleaned
                continue

            # list or list of dicts/lists (Sequence)
            if isinstance(value, list):
                # if it's a list of dicts (e.g., for submodels in `config.yaml` in OM2)
                if value and all(isinstance(i, Mapping) for i in value):
                    outer_len = len(value)

                    # Clean each item first (so empties fall out)
                    cleaned_items = []
                    for item in value:
                        keep_v, item_clean = _filter_value(extract(item))
                        if keep_v:
                            cleaned_items.append(item_clean)
                    if not cleaned_items:
                        continue

                    if outer_len == 1:
                        result[key] = cleaned_items[0]  # broadcast the single dict to all branches
                    elif outer_len == total_exps:
                        result[key] = cleaned_items[indx]  # select by index
                    else:
                        raise ValueError(
                            f"For key '{key}', expected outer list-of-dicts length 1 or {total_exps}, got {outer_len}"
                        )
                    continue

                # list of lists
                if value and all(isinstance(i, list) for i in value):
                    outer_len = len(value)
                    if outer_len == 1:
                        # broadcasting an inner inventory
                        inner = value[0]

                        # if inner is empty, drop the parent key suchas queue: [[]]
                        if isinstance(inner, list) and len(inner) == 0:
                            continue

                        # Select branch-specific values even when positional markers separate
                        # the mappings. Keep the original positions of empty slots.
                        if not all(isinstance(item, Mapping) for item in inner):
                            _, inner = _select_from_list(inner)
                        result[key] = [extract(item) if isinstance(item, Mapping) else item for item in inner]
                        continue
                    elif outer_len == total_exps:
                        keep_v, sel = _select_from_list(value[indx])
                    else:
                        raise ValueError(
                            f"For key '{key}', expected outer list-of-lists length 1 or {total_exps}, got {outer_len}"
                        )
                    if keep_v:
                        result[key] = sel
                    # else drop parent key
                    continue

                # Plain list: if it has one element or all elements are identical, broadcast that element.
                if len(value) == 1 or (len(value) > 1 and all(i == value[0] for i in value)):
                    keep_v, sel = _select_from_list(value[0])
                    if keep_v:
                        # Repeated branch markers apply to the whole key. Wrapping REMOVE in a
                        # list would delete the first element of a list-valued parameter instead.
                        branch_marker = len(value) > 1 and (_is_removed_str(sel) or _is_preserved_str(sel))
                        result[key] = sel if unwrap_broadcast_scalars or branch_marker else [sel]
                        continue
                else:
                    if len(value) != total_exps:
                        raise ValueError(
                            f"For key '{key}', the inner list length is {len(value)}, but the "
                            f"total experiment count is {total_exps}"
                        )
                    keep_v, sel = _select_from_list(value[indx])
                if keep_v:
                    if isinstance(sel, str) and _is_preserved_str(sel):
                        pass
                    else:
                        result[key] = sel
                # else drop parent key
                continue

            if _is_removed_str(value) or _is_preserved_str(value):
                # PRESERVE or REMOVE at scalar level so keep literal marker
                result[key] = value
                continue

            # Scalar, string, etc so return as is
            result[key] = value
        return result

    def _setup_branch(self, expt_def: ExperimentDefinition, local_branches: dict) -> None:
        """
        Set up the Git branch for a perturbation experiment based on its definition.
        """

        branch_existed = expt_def.branch_name in local_branches

        if branch_existed:
            print(f"-- Branch {expt_def.branch_name} already exists, switching to it only!")
            self._checkout_existing_branch(expt_def.branch_name)
        else:
            print(f"-- Creating branch {expt_def.branch_name} from {self.control_branch_name}!")
            self._run_checkout(
                branch_name=expt_def.branch_name,
                is_new_branch=True,
                keep_uuid=self.keep_uuid,
                start_point=self.control_branch_name,
                restart_path=self.restart_path,
                config_path=self.directory / "config.yaml",
                control_path=self.directory,
                model_type=self.model_type,
                lab_path=self.lab_path,
                parent_experiment=self.parent_experiment,
            )

    def _worktree_path(self, branch_name: str) -> Path:
        """
        Directory of the worktree for a perturbation branch: `<test_path>/<branch>/<repo_dir>`.

        It keeps the control directory's name, so Payu still names the experiment
        `<repo_dir>-<branch>-<uuid>` and `jobname` stays `<repo_dir>`.
        """
        path = self.directory.parent / branch_name / self.directory.name
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError(f"Cannot create or reuse a worktree through a symlink at {path}.")
        if path.resolve().is_relative_to(self.directory.resolve()):
            raise ValueError(
                f"The worktree for branch '{branch_name}' would be {path}, inside the control directory "
                f"{self.directory}. Use a branch name other than '{self.directory.name}'."
            )
        return path

    def _list_worktrees(self) -> dict[Path, str | None]:
        """
        Map each worktree of the repository, the control directory included, to its checked-out
        branch, or to None when its HEAD is detached.
        """
        worktrees = {}
        path = None
        for line in self.gitrepository.repo.git.worktree("list", "--porcelain", "-z").split("\0"):
            if line.startswith("worktree "):
                path = Path(line.removeprefix("worktree ")).resolve()
                worktrees[path] = None
            elif line.startswith("branch refs/heads/"):
                worktrees[path] = line.removeprefix("branch refs/heads/")
        return worktrees

    def _prepare_worktrees(self, experiment_definitions: list[ExperimentDefinition], local_branches: dict) -> None:
        """
        Get the repository ready for per-branch worktrees before any branch is touched:
          - check that no worktree would land inside the control directory,
          - move the control directory back to the control branch if a run without worktrees left it
            on a perturbation branch, since git checks out a branch in only one worktree.
        """
        branch_names = set()
        for expt_def in experiment_definitions:
            branch_name = expt_def.branch_name
            # The name is both a directory component and the stem of a REMOVE state file.
            if not isinstance(branch_name, str) or "/" in branch_name or "\0" in branch_name:
                raise ValueError(f"Expected a single directory name for perturbation branch {branch_name!r}.")
            status, name, _ = self.gitrepository.repo.git.check_ref_format(
                "--branch", branch_name, with_extended_output=True, with_exceptions=False
            )
            if status or name != branch_name:
                raise ValueError(f"Invalid Git branch name {branch_name!r}.")
            if branch_name == self.control_branch_name or branch_name in branch_names:
                raise ValueError(f"Each experiment needs a distinct branch name. Got {branch_name!r}.")
            branch_names.add(branch_name)
            self._worktree_path(branch_name)

        # Control_Experiment may have been omitted, and the previous plan may have used other branches.
        previous, _ = self._prepare_control_checkout(local_branches)
        if previous != self.control_branch_name:
            print(f"-- Restoring Payu links for {self.control_branch_name} after switching from {previous}.")
            self._checkout_existing_branch(self.control_branch_name)

    def _setup_worktree(self, expt_def: ExperimentDefinition, local_branches: dict, targets: _WorktreeTargets) -> Path:
        """
        Set up the worktree of a perturbation branch and return its directory.

        A new branch is created by Payu inside a fresh worktree, starting from the control branch, so it
        gets its own UUID, metadata and archive/work symlinks. An existing branch is reused in its
        worktree, or given one if it has none.
        """
        branch_name = expt_def.branch_name
        path = self._worktree_path(branch_name)
        resolved_path = path.resolve()
        worktrees = self._list_worktrees()

        for worktree_path, worktree_branch in worktrees.items():
            if worktree_branch == branch_name and worktree_path != resolved_path:
                raise RuntimeError(
                    f"Branch '{branch_name}' is checked out at {worktree_path}, but its experiment directory "
                    f"should be {path}. Move it there with `git worktree move`, or remove it."
                )

        branch_existed = branch_name in local_branches
        registered = resolved_path in worktrees
        if registered and path.exists():
            # A registered path can have been replaced or repurposed since the last run.
            repo = GitRepository(path).repo
            if not Path(repo.common_dir).samefile(self.gitrepository.repo.common_dir):
                raise FileExistsError(f"{path} belongs to a different repository.")
            if repo.head.is_detached:
                # A new worktree starts detached at the control commit until Payu creates its branch.
                if branch_existed or repo.head.commit != repo.commit(self.control_branch_name):
                    raise RuntimeError(f"Refusing to switch a detached HEAD at {path}.")
            elif repo.active_branch.name != branch_name:
                raise RuntimeError(f"{path} is on branch '{repo.active_branch.name}', expected '{branch_name}'.")
            if repo.is_dirty():
                raise RuntimeError(f"Commit or stash uncommitted changes in {path} before rerunning the generator.")
        else:
            if path.exists():
                raise FileExistsError(
                    f"{path} already exists and is not a worktree of {self.directory}. "
                    f"Move it away so the experiment directory of branch '{branch_name}' can be created."
                )
            # Replace only this missing registration. A global prune can discard unrelated worktrees
            # on temporarily unavailable filesystems. A single --force still respects Git's locks.
            args = []
            if registered:
                expected = branch_name if branch_existed else None
                if worktrees[resolved_path] != expected:
                    raise RuntimeError(f"Missing worktree {path} has an unexpected branch. Check git worktree list.")
                args.append("--force")
            if not branch_existed:
                args.append("--detach")
            start = branch_name if branch_existed else self.control_branch_name
            self.gitrepository.repo.git.worktree("add", *args, str(path), start)

        if branch_existed:
            # A missing worktree may have just been recovered from its local branch.
            targets.check_config(branch_name, path, expt_def.file_params)
            targets.check_generated(branch_name, path, before_checkout=True)
            targets.check_links(branch_name, path)
        with self._checkout_names(branch_name, path, expt_def.file_params, targets, new=not branch_existed):
            if branch_existed:
                print(f"-- Branch {branch_name} already exists, using its worktree {path}!")
                self._checkout_existing_branch(branch_name, path)
            else:
                print(f"-- Creating branch {branch_name} from {self.control_branch_name} in worktree {path}!")
                self._run_checkout(
                    path,
                    branch_name=branch_name,
                    is_new_branch=True,
                    keep_uuid=self.keep_uuid,
                    start_point=self.control_branch_name,
                    restart_path=self.restart_path,
                    config_path=path / "config.yaml",
                    control_path=path,
                    model_type=self.model_type,
                    lab_path=self.lab_path,
                    parent_experiment=self.parent_experiment,
                )
        return path
