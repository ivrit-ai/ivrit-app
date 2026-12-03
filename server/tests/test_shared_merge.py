"""Shared files' saves: what a save may carry (checked_overlay), and how two people's
saves of the same file come together (merge_overlays). No server, no storage.

    python tests/test_shared_merge.py
"""

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from shared_files import checked_overlay, empty_overlay, merge_overlays  # noqa: E402

results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""), flush=True)


def overlay(edits=None, names=None, swaps=None):
    return {"edits": dict(edits or {}), "speakerNames": dict(names or {}), "speakerSwaps": dict(swaps or {})}


def refused(body, segments=10):
    try:
        checked_overlay(body, segments)
        return False
    except ValueError:
        return True


# --- what a save may carry

ok = checked_overlay(
    {"edits": {"0": "שלום", "9": ""}, "speakerNames": {"SPEAKER_01": "דנה"}, "speakerSwaps": {"3": "SPEAKER_02"}}, 10
)
check(
    "a save as the editor writes it is accepted",
    ok == overlay({"0": "שלום", "9": ""}, {"SPEAKER_01": "דנה"}, {"3": "SPEAKER_02"}),
    ok,
)
check(
    "a new speaker beyond those in the transcript (the editor offers one) is accepted",
    not refused({"speakerSwaps": {"4": "SPEAKER_07"}}),
)
check("three-digit speaker numbers up to 99 are accepted", not refused({"speakerSwaps": {"4": "SPEAKER_099"}}))
check("an empty save is accepted", checked_overlay({}, 10) == empty_overlay())
check("a sentence past the transcript's end is refused", refused({"edits": {"10": "x"}}))
check("a sentence index that is not a number is refused", refused({"edits": {"-1": "x"}}))
check("a sentence index with spaces is refused", refused({"edits": {" 1": "x"}}))
check("text that is not text is refused", refused({"edits": {"1": 5}}))
check("text over 10,000 characters is refused", refused({"edits": {"1": "x" * 10_001}}))
check("a speaker id of another form is refused", refused({"speakerSwaps": {"1": "SPEAKER_X"}}))
check("a speaker number over 99 is refused", refused({"speakerSwaps": {"1": "SPEAKER_100"}}))
check("a name for something that is not a speaker is refused", refused({"speakerNames": {"0": "Dana"}}))
check(
    "over 100 speaker names are refused",
    refused(
        {"speakerNames": {f"SPEAKER_{i:02d}": "x" for i in range(1, 100)} | {"SPEAKER_099": "y", "SPEAKER_098": "z"}}
    ),
)
check("a name over 100 characters is refused", refused({"speakerNames": {"SPEAKER_01": "x" * 101}}))
check("a map that is not an object is refused", refused({"edits": ["x"]}))
check(
    "leading zeros in an index are kept to one form", checked_overlay({"edits": {"07": "x"}}, 10) == overlay({"7": "x"})
)

# --- merging

base = overlay({"1": "a"})
merged, conflicts = merge_overlays(base, overlay({"1": "a", "10": "theirs"}), overlay({"1": "a", "50": "mine"}), None)
check(
    "changes to different sentences merge, with no question",
    not conflicts and merged == overlay({"1": "a", "10": "theirs", "50": "mine"}),
    (merged, conflicts),
)

merged, conflicts = merge_overlays(base, overlay({"1": "same"}), overlay({"1": "same"}), None)
check("the same change by both is no conflict", not conflicts and merged == overlay({"1": "same"}))

merged, conflicts = merge_overlays(base, overlay({"1": "theirs"}), overlay({"1": "mine", "2": "b"}), None)
check(
    "both changing one sentence differently is a conflict, listing theirs and mine",
    conflicts == [{"map": "edits", "key": "1", "theirs": "theirs", "mine": "mine"}],
    conflicts,
)

merged, conflicts = merge_overlays(base, overlay({"1": "theirs"}), overlay({"1": "mine", "2": "b"}), "mine")
check(
    "keep mine: mine for the conflicting sentence, the rest merged",
    not conflicts and merged == overlay({"1": "mine", "2": "b"}),
    merged,
)

merged, conflicts = merge_overlays(base, overlay({"1": "theirs", "3": "c"}), overlay({"1": "mine", "2": "b"}), "theirs")
check(
    "keep theirs: theirs for the conflicting sentence, the rest merged",
    not conflicts and merged == overlay({"1": "theirs", "2": "b", "3": "c"}),
    merged,
)

merged, conflicts = merge_overlays(base, overlay({}), overlay({"1": "a", "2": "b"}), None)
check(
    "someone else's revert to the original is kept when mine left that sentence alone",
    not conflicts and merged == overlay({"2": "b"}),
    merged,
)

merged, conflicts = merge_overlays(base, overlay({"1": "theirs"}), overlay({}), None)
check(
    "my revert against their change is a conflict (both changed it)",
    conflicts == [{"map": "edits", "key": "1", "theirs": "theirs", "mine": None}],
    conflicts,
)

merged, conflicts = merge_overlays(
    empty_overlay(),
    overlay(names={"SPEAKER_01": "Dana"}),
    overlay(names={"SPEAKER_02": "Avi"}, swaps={"4": "SPEAKER_03"}),
    None,
)
check(
    "speaker names and speaker changes merge like sentences",
    not conflicts and merged == overlay(names={"SPEAKER_01": "Dana", "SPEAKER_02": "Avi"}, swaps={"4": "SPEAKER_03"}),
    merged,
)

merged, conflicts = merge_overlays(
    empty_overlay(), overlay(names={"SPEAKER_01": "Dana"}), overlay(names={"SPEAKER_01": "Dina"}), None
)
check("two names for one speaker is a conflict", conflicts and conflicts[0]["map"] == "speakerNames", conflicts)

merged, conflicts = merge_overlays(overlay({"1": "a"}), overlay({"1": "a"}), overlay({"1": "a", "5": "e"}), None)
check("a save from the latest version is simply mine", not conflicts and merged == overlay({"1": "a", "5": "e"}))

merged, conflicts = merge_overlays(overlay({"1": "a"}), overlay({"1": "b"}), overlay({"1": "a"}), None)
check("a save that changed nothing keeps what others saved", not conflicts and merged == overlay({"1": "b"}))

failed = [name for name, ok in results if not ok]
print(f"\n{len(results) - len(failed)}/{len(results)} passed")
sys.exit(1 if failed else 0)
