import pytest
from access.config import MOM6InputParser, NUOPCParser, YAMLParser
from experiment_generator.utils import (
    update_config_entries,
    _merge_lists_positional,
    _remove_state_key,
    PositionalMergeError,
)
from experiment_generator.common_var import REMOVED, PRESERVED


def test_update_config_entries_basic_changes_with_pop_key():
    """
    update_config_entries should apply nested updates, removals, and additions in place.
    """

    base = {
        "a": 1,
        "b": {"x": 2, "y": 3},
        "c": 4,
    }

    changes = {
        "a": 10,
        "b": {"x": None, "z": 5},
        "c": REMOVED,
        "d": 7,
    }

    expected = {
        "a": 10,
        "b": {"x": None, "y": 3, "z": 5},
        # "c" removed
        "d": 7,
    }

    update_config_entries(base, changes)
    assert base == expected


def test_update_config_entries_no_pop_key():
    """
    if pop_key is False, the function should not remove keys.
    """

    base = {
        "a": 1,
        "b": 2,
    }

    changes = {
        "a": REMOVED,
        "b": None,
    }

    expected = {
        "a": None,
        "b": None,
    }

    update_config_entries(base, changes, pop_key=False)
    assert base == expected


def test_update_config_entries_nested():
    """
    nested dict updates should merge into existing dict keys recursively.
    """

    base = {
        "outer": {
            "inner1": 1,
            "inner2": 2,
        },
        "a": 1,
    }

    changes = {
        "outer": {
            "inner1": 10,
            "inner2": 20,
        },
        "a": None,
    }

    expected = {
        "outer": {
            "inner1": 10,
            "inner2": 20,
        },
        "a": None,
    }

    update_config_entries(base, changes)
    assert base == expected


def test_update_config_entries_drops_REMOVE_items_inside_lists_and_empty_dict_elements():
    """
    Covers _clean_removes list branch:
      - drops literal REMOVE elements in lists
      - drops list elements that become empty mappings after cleaning
      - assigns cleaned list via update_config_entries
    """
    base = {}

    changes = {
        "lst": [
            1,
            REMOVED,
            {"a": REMOVED},
            {"b": 2},
        ]
    }

    expected = {"lst": [1, {"b": 2}]}

    update_config_entries(base, changes)
    assert base == expected


def test_update_config_entries_preserves_sequence_type_when_cleaning():
    """
    Covers type(x)(out_seq) path in _clean_removes by using a list.
    Also drops REMOVE items inside the list.
    """
    base = {}
    changes = {"lst": ["x", REMOVED, "y"]}
    update_config_entries(base, changes)
    assert base["lst"] == ["x", "y"]
    assert isinstance(base["lst"], list)  # sequence type preserved


def test_clean_removes_sets_none_when_pop_key_false_nested_mapping_replacement():
    """
    Hit `_clean_removes`'s mapping branch with pop_key=False where a child is REMOVED.
    Make base['outer'] not a mapping so update_config_entries assigns cleaned(change['outer']).
    """
    base = {"outer": 0}  # base['outer'] not a mapping -> triggers clean(assign) path
    changes = {"outer": {"a": REMOVED, "b": 2}}

    update_config_entries(base, changes, pop_key=False)

    assert base == {"outer": {"a": None, "b": 2}}


def test_update_config_entries_list_of_mappings_becoming_empty_results():
    """
    Ensures elements that clean to empty mappings are dropped, not leaving an empty list.
    """
    base = {"outer": {"lst": ["unchanged"]}}  # ensure we truly overwrite with cleaned list

    changes = {
        "outer": {
            "lst": [
                {"x": REMOVED},
                {"y": REMOVED},
            ]
        }
    }

    update_config_entries(base, changes)

    # assert "lst" not in base["outer"]  # cleaned list should be dropped entirely
    assert base == {}


def test_update_config_entries_mixed_nested_lists_and_scalars_clean_correctly():
    """
    A slightly more complex mixed structure to exercise multiple passes of recursion.
    """
    base = {"outer": {"values": [0]}}
    changes = {
        "outer": {
            "values": [
                REMOVED,
                {"k": REMOVED},
                {"k": 3, "t": [REMOVED, 4]},
                2,
            ]
        }
    }

    update_config_entries(base, changes)

    assert base == {"outer": {"values": [{"k": 3, "t": [4]}, 2]}}


def test_update_config_entries_preserved_scalar_skips_change():
    """
    _strip_preserved: scalar PRESERVED -> should_apply=False (skip change).
    """
    base = {"a": 1}
    changes = {"a": PRESERVED}
    update_config_entries(base, changes)
    assert base == {"a": 1}


def test_update_config_entries_preserved_mapping_becomes_empty_skips_key():
    """
    _strip_preserved: mapping where all children are PRESERVED -> nothing left -> skip key.
    """
    base = {"outer": {"x": 1, "y": 2}}
    changes = {"outer": {"x": PRESERVED, "y": PRESERVED}}
    update_config_entries(base, changes)
    assert base == {"outer": {"x": 1, "y": 2}}


def test_update_config_entries_preserved_mapping_whole_mapping_skips_key2():
    """
    _strip_preserved: mapping when PRESERVED is applied to the whole mapping -> skip key.
    """
    base = {"outer": {"x": 1, "y": 2}}
    changes = {"outer": PRESERVED}
    update_config_entries(base, changes)
    assert base == {"outer": {"x": 1, "y": 2}}


def test_update_config_entries_preserved_whole_list_skips_key():
    """
    _strip_preserved: sequence with a single PRESERVED element -> skip updating this key.
    """
    base = {"lst": [0, 1]}
    changes = {"lst": [PRESERVED]}
    update_config_entries(base, changes)
    assert base == {"lst": [0, 1]}


def test_update_config_entries_preserve_keeps_existing_replacing_and_appends():
    """
    List merging is positional: each change[i] replaces or merges with base[i].
    """
    base = {"lst": [10, 12]}
    changes = {"lst": [PRESERVED, 1, 2]}
    update_config_entries(base, changes)
    assert base == {"lst": [10, 1, 2]}


def test_update_config_entries_preserve_keeps_existing_replacing_and_appends2():
    """
    List merging is positional: each change[i] replaces or merges with base[i].
    """
    base = {"lst": [10, 12]}
    changes = {"lst": [1, 2]}
    update_config_entries(base, changes)
    assert base == {"lst": [1, 2]}


def test_merge_lists_positional_shorter_change_list():
    # change list is shorter than base list
    base = {"k": [1, 2, 3, 4]}
    change = {"k": [REMOVED, PRESERVED, 5]}
    update_config_entries(base, change, pop_key=True)
    # remove the first ele, preserve the 2nd ele, change the 3rd to 5, keep the 4th as-is
    assert base == {"k": [2, 5, 4]}


def test_merge_lists_positional_greater_change_list():
    # change list is shorter than base list
    base = {"k": [1, 2, 3]}
    change = {"k": [REMOVED, PRESERVED, 5, 6, 7]}
    update_config_entries(base, change, pop_key=True)
    # remove the first ele, preserve the 2nd ele, change the 3rd to 5, append 6 and 7
    assert base == {"k": [2, 5, 6, 7]}


def test_list_slot_mapping_merge_kept_when_non_empty():
    """
    Both sides are mappings at an index; merging produces non-empty -> slot kept.
    """
    base = {"lst": [{"a": 1}, {"b": 2}]}
    # change merges into index 0, adds 'x': 10
    changes = {"lst": [{"x": 10}]}
    update_config_entries(base, changes, pop_key=True)
    assert base == {"lst": [{"a": 1, "x": 10}, {"b": 2}]}


def test_list_slot_mapping_merge_drops_slot_when_empty_and_pop_key_true():
    """
    Both sides are mappings; change deletes the only key -> merged becomes {}.
    With pop_key=True, empty mapping slot is dropped.
    """
    base = {"lst": [{"a": 1}, {"keep": 1}]}
    # At index 0, remove key 'a' -> merged becomes {}
    changes = {"lst": [{"a": REMOVED}]}
    update_config_entries(base, changes, pop_key=True)
    # Index 0 dropped entirely; the remaining element shifts left
    assert base == {"lst": [{"keep": 1}]}


def test_list_slot_mapping_merge_nested_and_preserve_noop():
    """
    Ensure PRESERVE inside the mapping leaves existing base content untouched.
    """
    base = {"lst": [{"a": {"k": 1}}, {"b": 2}]}
    # At index 0, try to change 'a' but mark it as PRESERVE -> no change, then add 'c'
    changes = {"lst": [{"a": PRESERVED, "c": 3}]}
    update_config_entries(base, changes, pop_key=True)
    assert base == {"lst": [{"a": {"k": 1}, "c": 3}, {"b": 2}]}


def test_recursive_list_merge_basic_replace():
    """
    Both sides have a list at index 0 -> recurse; the inner list has no markers, so it replaces the old one.
    """
    base = {"lst": [[10, 20, 30], "unchanged"]}
    changes = {"lst": [[1, 2], PRESERVED]}
    update_config_entries(base, changes, pop_key=True)
    assert base == {"lst": [[1, 2], "unchanged"]}


def test_recursive_list_merge_with_markers_keeps_the_tail():
    """
    An inner list with a marker is merged by index, so the slots it does not reach are kept.
    """
    base = {"lst": [[10, 20, 30], "unchanged"]}
    changes = {"lst": [[1, PRESERVED], PRESERVED]}
    update_config_entries(base, changes, pop_key=True)
    assert base == {"lst": [[1, 20, 30], "unchanged"]}


@pytest.mark.parametrize(
    "change, expected",
    [
        ([5, 6], [5, 6]),  # shorter: the old tail is not kept
        ([5], [5]),
        ([5, 6, 7, 8, 9], [5, 6, 7, 8, 9]),
        ([[5, 6]], [[5, 6]]),  # a nested list without markers is a plain value too
    ],
)
def test_update_config_entries_list_without_markers_replaces_the_list(change, expected):
    base = {"k": [1, 2, 3, 4]}
    update_config_entries(base, {"k": change})
    assert base == {"k": expected}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            [5, 6],
            r"a\.k: the new list is shorter than the one in the file, which loses \[3, 4\] at its end\. To keep",
        ),
        (
            [5, 6, 7],
            r"a\.k: the new list is shorter than the one in the file, which loses \[4\] at its end\. To keep",
        ),
    ],
)
def test_update_config_entries_warns_that_a_shorter_list_removes_the_rest(change, message):
    """
    Before, a shorter list kept the rest of the old one, so a plan written for that is warned.
    """
    base = {"k": [1, 2, 3, 4]}

    with pytest.warns(UserWarning, match=message):
        update_config_entries(base, {"k": change}, path="a")

    assert base == {"k": change}


@pytest.mark.parametrize("change", [[5, 6, 7, 8], [5, 6, 7, 8, 9], [5, PRESERVED], [REMOVED, PRESERVED]])
def test_update_config_entries_does_not_warn_for_a_list_that_keeps_the_rest(change, recwarn):
    update_config_entries({"k": [1, 2, 3, 4]}, {"k": change})

    assert not [w for w in recwarn if issubclass(w.category, UserWarning)]


def test_update_config_entries_marker_in_a_nested_list_merges_by_index():
    """
    A marker at any depth makes the merge positional, so it is never written as a value.
    """
    base = {"k": [[1, 2], [3, 4], 5]}
    update_config_entries(base, {"k": [[PRESERVED, 6], [7]]})
    assert base == {"k": [[1, 6], [7], 5]}


def test_merge_lists_positional_replacement_keeps_the_baseline_for_markers():
    """
    A replacement records the list it replaced, so a later run with markers still indexes the original list.
    """
    state = {}
    out = _merge_lists_positional(base_list=[10, 20, 30], change_list=[1], path="k", state=state, pop_key=True)
    assert out == [1]
    assert state["k::BASE"] == [10, 20, 30]

    out = _merge_lists_positional(base_list=out, change_list=[PRESERVED, 2], path="k", state=state, pop_key=True)
    assert out == [10, 2, 30]


def test_drop_key_when_cleaned_to_empty_sequence_and_pop_key_true_scalar_base():
    base = {"lst": "list", "keep": 42}
    changes = {"lst": []}  # change is empty list and base is scalar
    update_config_entries(base, changes, pop_key=True)
    assert base == {"keep": 42}  # lst is dropped


def test_remove_state_key_format():
    assert _remove_state_key("k", 3) == "k::REMOVE[3]"


def test_merge_lists_positional_all_remove_returns_none():
    state = {}
    out = _merge_lists_positional(
        base_list=[1, 2, 3],
        change_list=[REMOVED, REMOVED, REMOVED],
        path="k",
        state=state,
        pop_key=True,
    )
    assert out is None


def test_merge_lists_positional_state_base_key_created_and_reused():
    state = {}

    base = [10, 20]
    _merge_lists_positional(
        base_list=base,
        change_list=[PRESERVED],
        path="k",
        state=state,
        pop_key=True,
    )
    assert "k::BASE" in state
    assert state["k::BASE"] == [10, 20]

    # mutate current base_list to prove baseline is stable
    base[:] = [999, 888]

    out2 = _merge_lists_positional(
        base_list=base,
        change_list=[PRESERVED],
        path="k",
        state=state,
        pop_key=True,
    )
    # baseline still the original snapshot
    assert state["k::BASE"] == [10, 20]
    assert out2[0] == 10


def test_merge_lists_positional_preserve_beyond_baseline_raises():
    state = {}
    with pytest.raises(PositionalMergeError):
        _merge_lists_positional(
            base_list=[1],
            change_list=[PRESERVED, PRESERVED],
            path="k",
            state=state,
            pop_key=True,
        )


def test_merge_lists_positional_fills_remaining_with_baseline_slots():
    out = _merge_lists_positional(
        base_list=[10, 20],
        change_list=[],  # no changes
        path="k",
        state={},
        pop_key=True,
    )
    assert out == [10, 20]


def test_update_config_entries_removes_key_when_cleaned_to_empty_mapping():
    base = {"a": 1, "keep": 2}
    changes = {"a": {"x": REMOVED}}  # cleans to {}

    update_config_entries(base, changes, pop_key=True)
    assert base == {"keep": 2}


def test_merge_lists_positional_state_none_is_initialised():
    # state=None triggers the "if state is None: state = {}" line
    out = _merge_lists_positional(
        base_list=[1],
        change_list=[PRESERVED],
        path="k",
        state=None,
        pop_key=True,
    )
    assert out == [1]


def test_merge_lists_positional_mapping_branch_uses_current_mapping_slot():
    state = {}

    # base_list[0] is a mapping, so base0[0] snapshot is a mapping
    base_list = [{"a": 1, "keep": 0}]
    change_list = [{"b": 2}]  # mapping -> triggers mapping merge branch

    out = _merge_lists_positional(
        base_list=base_list,
        change_list=change_list,
        path="k",
        state=state,
        pop_key=True,
    )

    # out[0] is now a new mapping, not the same as base_list[0]
    assert out[0] is not base_list[0]

    # And content merged as expected
    assert out == [{"a": 1, "keep": 0, "b": 2}]


def test_update_config_entries_unwraps_single_item_list_to_scalar_when_base_is_scalar():
    base = {"ncpus": 4}

    changes = {"ncpus": [8]}  # single-item list

    update_config_entries(base, changes, pop_key=True)

    assert base == {"ncpus": 8}


# def test_empty_mapping_in_change_keeps_existing_slot():
#     base = {"lst": [{"a": 1}, {"b": 2}]}
#     # empty mapping also means PRESERVE
#     changes = {"lst": [{}, {"b": 3}]}
#     update_config_entries(base, changes, pop_key=True)
#     assert base == {"lst": [{"a": 1}, {"b": 3}]}

# def test_empty_mapping_for_missing_slot_does_not_append():
#     base = {"lst": [1]}
#     # {} at i=0 keeps base[0]; {} at i=2 with no base
#     changes = {"lst": [{}, 2, {}]}
#     update_config_entries(base, changes, pop_key=True)
#     assert base == {"lst": [1, 2]}

# def test_empty_mapping_when_base_is_empty_skips_cleanly():
#     base = {"lst": []}
#     changes = {"lst": [{}, {"x": 1}]}
#     update_config_entries(base, changes, pop_key=True)
#     assert base == {"lst": [{"x": 1}]}

# def test_empty_mapping_keeps_nested_types_unchanged():
#     base = {"lst": [{"k": 1}, "keep", [1, 2]]}
#     changes = {"lst": [{}, {"repl": True}, {}]}
#     update_config_entries(base, changes, pop_key=True)
#     # {} at i=0 keeps {"k":1}; {} at i=2 keeps [1,2]
#     assert base == {"lst": [{"k": 1}, {"repl": True}, [1, 2]]}

# def test_double_empty_mapping_beyond_base_is_ignored():
#     base = {"lst": ["only"]}
#      # i=0 keeps "only"; i=1,2 have no base so skipped
#     changes = {"lst": [{}, {}, {}]}
#     update_config_entries(base, changes, pop_key=True)
#     assert base == {"lst": ["only"]}


# --- configurations parsed by access-config-utils ---


def test_update_config_entries_config_int_over_float():
    """
    A YAML int written over a float stays a float, as a parsed Config keeps each value's type.
    """
    config = MOM6InputParser().parse("DT = 900.0\nLAYOUT = 4.0, 4.0\nNK = 75\n")
    update_config_entries(config, {"DT": 1800, "LAYOUT": [8, 8], "NK": 50})
    assert str(config) == "DT = 1800.0\nLAYOUT = 8.0, 8.0\nNK = 50\n"


def test_update_config_entries_config_type_change_moves_entry():
    """
    A value of another type cannot be written in place, so the entry is written anew at the end.
    """
    config = MOM6InputParser().parse('NK = 75\nINPUTDIR = "INPUT"\n')
    update_config_entries(config, {"NK": "75"})
    assert str(config) == 'INPUTDIR = "INPUT"\nNK = "75"\n'


def test_update_config_entries_config_list():
    config = NUOPCParser().parse("ATTRS::\n  levels = 1:10:19\n  model = mom\n::\n")
    state = {}

    # unchanged: the file is left alone
    update_config_entries(config, {"ATTRS": {"levels": [1, "PRESERVE", 19]}}, state=state)
    assert str(config) == "ATTRS::\n  levels = 1:10:19\n  model = mom\n::\n"

    # same length: written in place
    update_config_entries(config, {"ATTRS": {"levels": [1, 5, 19]}}, state=state)
    assert str(config) == "ATTRS::\n  levels = 1:5:19\n  model = mom\n::\n"

    # another length: laid out again where it is
    update_config_entries(config, {"ATTRS": {"levels": [1, 2, 3, 4]}}, state={})
    assert str(config) == "ATTRS::\n  levels = 1:2:3:4\n  model = mom\n::\n"

    # every element removed: the entry is removed
    update_config_entries(config, {"ATTRS": {"levels": [REMOVED] * 4}}, state={})
    assert str(config) == "ATTRS::\n  model = mom\n::\n"


def test_update_config_entries_config_list_shorter():
    """
    A shorter list replaces the old one, even when it matches the start of it.
    """
    config = NUOPCParser().parse("ATTRS::\n  levels = 1:10:19\n  model = mom\n::\n")
    update_config_entries(config, {"ATTRS": {"levels": [1, 10]}}, state={})
    assert str(config) == "ATTRS::\n  levels = 1:10\n  model = mom\n::\n"


def test_update_config_entries_config_unwritable_value():
    config = MOM6InputParser().parse("DT = 900.0\n")
    with pytest.raises(ValueError, match=r"MOM_input.DT: cannot write None"):
        update_config_entries(config, {"DT": None}, path="MOM_input")


def test_update_config_entries_config_with_yaml_input_types():
    """
    The YAML input is loaded round-trip, so its values are ruamel.yaml subclasses of the builtin types.
    """
    changes = YAMLParser().parse("""
DT: 1200.0
INPUTDIR: "INPUT2"
USE_KPP: &flag true
BULKMIXEDLAYER: *flag
NK: &nk 50
LAYOUT: [8, 8]
KPP:
  N_SMOOTH: 2
NEW_BLOCK:
  A: 0.5
""")
    config = MOM6InputParser().parse(
        'DT = 900.0\nINPUTDIR = "INPUT"\nUSE_KPP = False\nBULKMIXEDLAYER = True\nNK = 75\nLAYOUT = 4, 4\n'
        "KPP%\nN_SMOOTH = 1\n%KPP\n"
    )
    update_config_entries(config, changes)
    assert str(config) == (
        'DT = 1200.0\nINPUTDIR = "INPUT2"\nUSE_KPP = True\nBULKMIXEDLAYER = True\nNK = 50\nLAYOUT = 8, 8\n'
        "KPP%\nN_SMOOTH = 2\n%KPP\nNEW_BLOCK%\nA = 0.5\n%NEW_BLOCK\n"
    )
