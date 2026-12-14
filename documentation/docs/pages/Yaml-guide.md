
# YAML Guide

Your experiment plan is a YAML file. This section explains how to write it correctly.

## 1. Top-level keys

| Key                       | Example                                            | Description                                                                                                                                  |
|---------------------------|----------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------|
| `model_type`              | `access-om2`                                       | Model/config type, can be either `access-om2`, `access-om3`, `access-esm1.5` or `access-esm1.6`.                                             |
| `repository_url`          | `git@github.com:ACCESS-NRI/access-om2-configs.git` | Git repo to clone for the control experiment.                                                                                                |
| `source_experiment_path`  | `/g/data/<project>/<expt>`                         | Experiment to base this one on, given as its control or archive directory. Fills in `repository_url` and `start_point`.                      |
| `source_run`              | `9`                                                | Which run of `source_experiment_path` to start from. Required, because the most recent run moves.                                            |
| `source_restart`          | `true`                                             | Continue from the restart `source_run` ended at. Sets `restart_path`. If left out or `false`, the control experiment starts from cold.       |
| `start_point`             | `fce24e3`                                          | Commit/branch the control branch starts from                                                                                                 |
| `test_path`               | `prototype-0.1.0`                                  | Workspace directory                                                                                                                          |
| `repository_directory`    | `1deg_jra55_ryf`                                   | Subdir containing configs                                                                                                                    |
| `control_branch_name`     | `ctrl`                                             | Control branch name                                                                                                                          |
| `keep_uuid`               | `false`                                            | Keep the UUID unchanged if one exists. For a pre-existing UUID, this overrides `new_uuid`.                                                   |
| `new_uuid`                | `false`                                            | Generate a new UUID and archive when checking out an existing branch, equivalent to payu's `--new-uuid` flag.                                |
| `Control_Experiment`      |                                                    | Edits to apply to control branch                                                                                                             |
| `Perturbation_Experiment` | see below                                          | Blocks of perturbations                                                                                                                      |

Payu requires explicit confirmation before generating a new UUID when an existing branch has no matching archive. Set
`new_uuid: true` only when you intend to start a new experiment identity. Leave it false when the archive should still
exist, because a missing archive may instead indicate an incorrect or changed payu `shortpath`.

`keep_uuid` and `new_uuid` are independent settings rather than opposites. The experiment generator passes both values
to payu without changing them, so payu's precedence applies: when a pre-existing UUID is present, `keep_uuid: true`
keeps that UUID even if `new_uuid: true` is also set. For an intentional reset after deleting an archive, use
`keep_uuid: false` with `new_uuid: true`. For later runs that should retain the newly generated identity, use
`keep_uuid: true` with `new_uuid: false`.

### Basing an experiment on a run that already exists

Perturbation sets are often built around a run that has already happened: one of your own, or a different user's that you have only the archive path for. `source_experiment_path` reads what it needs out of that run's own metadata, so you do not have to find the commit yourself:

```yaml
model_type: access-om3
source_experiment_path: /g/data/<project>/<expt>/archive
source_run: 9  # which run to start from
source_restart: true  # optional, to continue from where that run ended
test_path: prototype-0.1.0
repository_directory: my_perturbations
control_branch_name: ctrl
```

That fills in and prints:

| from the run metadata | key it fills |
|---|---|
| `payu_control_path` | `repository_url` |
| `payu_run_id` | `start_point` |
| `<archive>/restart<source_run>` | `restart_path`, only when `source_restart` is `true` |

!!! tip "Leave `source_restart` out"
    Leave `source_restart` out and the control experiment starts from cold.

??? tip "Other ways to name the run"

    `source_experiment_path` takes either the experiment's control directory or its archive directory; the control directory's `archive` link is followed for you.

    You can skip it entirely: `repository_url` takes a local path, so `repository_url` plus `start_point: <commit>` does the same job by hand.

??? warning "`source_run` and `source_restart` are not inferred"

    The latest run of an experiment that is still running moves, so `source_run` is required rather than defaulting to it. `source_restart` is a switch rather than a restart number because `restartNNN` holds the state that run NNN's configuration produced, and configurations drift between runs — pairing one run's configuration with another run's state is incoherent in a way nothing downstream would flag.

    Restarts are pruned by `restart_freq`, so the one you want may no longer be there; the error then names the runs that can still be continued from. To start from some other run's state, leave `source_restart` out and set `restart_path` yourself — nothing then checks that the state and the configuration belong together. Setting both is rejected, since they ask for different restarts.

??? warning "`archive/outputNNN` is not a base"

    It is a record of a run, holding payu's runtime-modified configuration such as `start_type = continue`. The commit `payu_run_id` names holds the configuration as written, which is what a new control should start from.

??? warning "Basing on a different user's run: Git ownership"

    Git refuses to read a repository owned by another user until it is trusted, once:

    ```bash
    git config --global --add safe.directory /g/data/<project>/<their-expt>/.git
    ```

    It honours that only from your global or system configuration, so the generator cannot set it for you; it reports the exact command when a clone fails this way.

## 2. Control experiment edits

In many cases, you might want your `ctrl` branch to have some modifications relative to the remote branch. For example, you might need to change a few default parameters for all experiments. If so, you list those under `Control_Experiment` in the YAML. If you don't need any changes in the control, you can leave it empty or omit parameters, **but the key `Control_Experiment` should still be present, even if empty**.

For example, suppose in the [`examples/Experiment_generator_example.yaml`](https://github.com/ACCESS-NRI/access-experiment-generator/blob/main/examples/Experiment_generator_example.yaml), we want to adjust the run length and job queue for all experiments. We identify the relevant files and parameters (such as - `accessom2.nml` namelist file, and payu configuration `config.yaml` for job settings). Those appear as,

- `accessom2.nml` – containing a `&date_manager_nml` fortran namelist group with `restart_period` setting.
- `config.yaml` – containing job submission settings like `queue` and `walltime`.

```yaml
Control_Experiment:
    accessom2.nml:
        date_manager_nml:
            restart_period: "0,0,86400"

    config.yaml:
        queue: express
        walltime: 5:00:00
```

Some notes:
 - File paths are relative to the `repository_directory` (e.g., `ice/cice_in.nml` is a file under `1deg_jra55_ryf/ice` directory in the cloned repo, where `1deg_jra55_ryf` is the `repository_directory`). A file that the generator cannot edit (one that no parser reads, e.g. a misspelt `MOM_Input`, or a file of `Control_Experiment` that is not in the repository) is refused with an error before anything changes.
 - The YAML hierarchy must mirror the structure of the file, such as in `accessom2.nml`, `restart_period` is inside the namelist group `&date_manager_nml`, so we nest it under `date_manager_nml` in YAML.
 - For new experiment plans, write namelist values as plain YAML (`restart_period: [0, 0, 86400]`, `print_global: true`). Existing plans can also use quoted Fortran text, as in the namelist itself (`restart_period: "0,0,86400"`, `print_global: ".true."`). Both forms give the model the same values. Fortran text accepts complex numbers (`"(1.0, -2.0)"`), repeat counts and a trailing comma, so `restart_period: "2*0, 86400,"` also gives `[0, 0, 86400]`. In a `Perturbation_Experiment` block, a list gives one value per branch, so a value that is itself a list is written `[[0, 0, 86400]]`, or as Fortran text. See `Example_namelist_values.yaml` in the [examples directory](https://github.com/ACCESS-NRI/access-experiment-generator/tree/main/examples).
 - Where the namelist holds numbers, logicals or complex numbers, Fortran text must spell values of that kind. Other text, e.g. `"1.O"` or `"1, two"`, is refused with an error and the file is left as it is: written as a string, it would leave a namelist the model cannot read. For a new variable, text that spells no number, logical or complex number is written as a string.
 - In numeric Fortran text such as `a: "4, , 6"`, the empty item leaves that position unset. The generator keeps existing unset positions where the parser can apply the edit. If the parser cannot write the requested positions, the generator reports an error and keeps the original file. Use `PRESERVE` in a YAML list to keep a value already in the file.
 - Blocks inside a file are nested in the same way. For example, the parameters in a `KPP%` ... `%KPP` block of `MOM_input` go under `KPP`, e.g. `KPP: {N_SMOOTH: 2}`. A parameter given at the top level stays at the top level: if the file only has it inside a block (as inputs written for older versions do, e.g. `N_SMOOTH: 2`), it is refused with an error, as MOM6 would ignore it at the top level. To add a new parameter to a block, nest it under the block too. A namelist group, or a block of `nuopc.runconfig` (e.g. `ALLCOMP_attributes::`), stays in the file when its last parameter is removed, as the model expects to find it.
 - Values are written in the notation of the file: `DT: 1800` replaces `DT = 900.0` in `MOM_input` with `DT = 1800.0`, a real keeps the notation of the one it replaces (`1e-6` over `3.e-6` is written `1.e-6`), a string is quoted where the file format requires it, and `true` becomes `.true.` in a namelist. In a field table, a string stands for what the same text means in the file, as the field manager reads it: `value: "12"` is the number 12, and `value: "'12'"` the string `12`. A value of another type than the one in the file, such as a list where the file has a single value, is written where the old one was, and the rest of its line, comment included, stays. Where that is not possible, e.g. when replacing a repeated namelist list with a scalar, the key is written anew at the end of its block.
 - `~` (or `null`, or a blank value) is a key with no value, and only YAML files accept it, where it is written as a null value, e.g. the fields of a diagnostics table (`soga:`). Every other file refuses it, as each format has its own idea of a key with no value: use `REMOVE` to remove a key (the model then uses its default), or `PRESERVE` to keep its value.
 - For a namelist variable that needs the literal string `REMOVE` or `PRESERVE`, use `v: "'REMOVE'"` or `v: "'PRESERVE'"`. The inner Fortran quotes make the word a character value. The YAML forms `v: REMOVE` and `v: PRESERVE` select the generator's update markers.
 - A list replaces the whole list in the file, whatever their lengths: `fields_in: "'u_flux', 'v_flux'"` leaves `fields_in` with exactly these two names. As earlier versions kept the rest of a longer list, a warning names the values that a shorter list removes. To change only some elements, put `PRESERVE` (keep this element) or `REMOVE` (drop this element) in the list. The list is then merged element by element, and the elements after its end are kept, e.g. `input: [new.nc, PRESERVE]` replaces the first input and keeps all the others. For namelists, the round-trip parser supports list edits that preserve the assignment structure. It rejects a resize of an indexed or repeated assignment and a change to only part of a repeat count. A list edit that leaves one value, e.g. `n: [REMOVE, PRESERVE]` over `n = 1, 2`, writes it as a scalar (`n = 2`), as a namelist does not tell a list of one value from that value.

If `Control_Experiment` is provided, the generator will create the new `ctrl` branch and apply these changes there. It will then commit the changes on that branch. After running the tool, if we check our Git branches, we would see `ctrl` alongside the original branch:

```bash
$ experiment-generator -i my_experiment_plan.yaml
$ cd my-experiment/1deg_jra55_ryf
$ git branch
  ctrl
  main
```

## 3. Define perturbation experiments

Now for the core part: under `Perturbation_Experiment` in the YAML, we describe one or more sets of experiments and the parameter changes for each. Each set of experiments is defined as a block with a name. For example, let's create one block named `Parameter_block1` with two experiments in it. In YAML it might look like:

```yaml
Perturbation_Experiment:
  Parameter_block1:
    branches:
      - perturb_1
      - perturb_2

    ice/cice_in.nml:
      shortwave_nml:
        albicei:
          - 0.06
          - 0.07

    ocean/input.nml:
      ocean_nphysics_util_nml:
        agm_closure_length:
          - 25000.0
          - 75000.0
```

Breaking down this structure:

 - `Parameter_block1` is an arbitrary name for this group of experiments (you can choose a meaningful name). We could have multiple blocks (e.g., `Parameter_block2`, etc.) if we want to organise experiments into different groups.
 - Inside that, the special key `branches` (it must be named `branches` under the block) lists the new branch names to create: here `perturb_1` and `perturb_2`. So we will get two branches from `ctrl` named `perturb_1` and `perturb_2`.
 - The other keys under `Parameter_block1` are file names (same format as in `Control_Experiment`). Here we have two files being changed: `ice/cice_in.nml` and `ocean/input.nml`. Under each, we specify which parameters to modify.
 - For each parameter, we give a list of values – one for each experiment branch. For example, under `shortwave_nml` we set `albicei: [0.36, 0.39]`. This means in branch `perturb_1` (index 0) `albicei` will be 0.36, and in branch `perturb_2` (index 1) it will be 0.39. Likewise `albicev` is 0.78 in `perturb_1` and 0.81 in `perturb_2`. In `ocean/input.nml`, the namelist parameter `agm_closure_length` takes two values (25000.0 and 75000.0).
 - The generator will iterate through each branch and apply the corresponding values. Each branch is created from `ctrl`, the values for that branch index are applied to the files, and the changes committed with a message indicating perturbation updates.

Some rules to note: 

 - If you provide a single value instead of a list, that value is taken to apply to all experiments (broadcasted).
 - All lists should either have length equal to the number of experiments or be of length 1 (or all elements identical) to be broadcast. If a list length doesn't match and isn't broadcastable, the tool will raise an error to alert you (for example, two values given for three experiments).
 - `REMOVE` can be used in a list to remove a key for one experiment only, and `PRESERVE` to keep the value of the control experiment for one experiment only (useful for optional settings). For a namelist array or a list in `nuopc.runconfig`, `v: [REMOVE, 5]` removes `v` for the first experiment. Both `v: [REMOVE]` and `v: [REMOVE, REMOVE]` remove the whole parameter for both experiments. To drop elements of the array instead, wrap the list of markers in one more list, as for any list value: `v: [[REMOVE, PRESERVE]]` drops the first element in every experiment. `~` is not a marker: it is a null value, which only YAML files accept (see the notes above) - one YAML example can be found at [examples/Example_remove_parameters.yaml](https://github.com/ACCESS-NRI/access-experiment-generator/blob/main/examples/Example_remove_parameters.yaml).
- The Perturbation Cookbook (next section) provides more detailed guidance on YAML format and how values are selected per experiment.

After running the generator with the completed YAML, you will end up with the `ctrl` branch and two perturbation branches. Each perturbation branch (`perturb_1`, `perturb_2`) will contain the same changes that `ctrl` had (since they branch off `ctrl`), plus the specific parameter modifications for that experiment. Each branch will have a commit like `"Updated perturbation files: [...]"` listing the files changed for that case. You can then push these branches to your remote repository or use them for running experiments via `payu`.

This quick start demonstrates a typical workflow: prepare YAML, run generator, then proceed with experiment runs. In practice, you might iterate on the YAML as needed to adjust parameters or add more blocks of experiments. Always use version control to your advantage – since each run configuration is a Git branch, you have a complete history of what was changed for each experiment.
