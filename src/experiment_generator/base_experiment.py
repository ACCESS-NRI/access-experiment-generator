from pathlib import Path


class BaseExperiment:
    """
    Manage experiment configuration and shared setup paths.

    This class parses the input dictionary and exposes common attributes
    used by both control and perturbation experiment workflows.
    """

    def __init__(self, indata: dict) -> None:
        self.indata = indata

        # General experiment setup
        self.test_path = Path(indata.get("test_path", ".")).expanduser()
        self.model_type = indata.get("model_type", False)

        # Repository setup
        self.repository_url = indata.get("repository_url")
        self.repo_dir = indata.get("repository_directory")
        self.directory = (self.test_path / self.repo_dir).resolve()
        self.existing_branch = indata.get("existing_branch", None)
        self.control_branch_name = indata.get("control_branch_name", "ctrl")
        self.keep_uuid = indata.get("keep_uuid", False)
        self.new_uuid = indata.get("new_uuid", False)

        # Restart and configuration paths
        # Payu checks restart paths with Path.exists() on both clone and checkout.
        restart = indata.get("restart_path")
        self.restart_path = Path(restart).expanduser().resolve() if restart else None
        self.parent_experiment = indata.get("parent_experiment", None)
        self.config_path = indata.get("config_path", None)
        self.lab_path = indata.get("lab_path", None)
        self.start_point = indata.get("start_point", None)

        # Experiment mode
        self.perturbation_enabled = indata.get("Perturbation_Experiment", False)
        # Check out each perturbation branch in its own git worktree, next to the control directory
        self.use_worktrees = indata.get("use_worktrees", False)
        if not isinstance(self.use_worktrees, bool):
            raise ValueError("use_worktrees must be a YAML boolean (true or false).")
