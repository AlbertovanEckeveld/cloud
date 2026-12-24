"""The difference between two texts, line by line (N6a): pure, no database."""

from cloud.modules.notes import versions
from cloud.modules.notes.versions import Line


def test_the_same_text_has_no_difference() -> None:
    assert versions.diff("a\nb", "a\nb") == []


def test_a_changed_line_is_removed_and_added() -> None:
    assert versions.diff("a\nb\nc", "a\nB\nc") == [
        Line("same", "a"),
        Line("removed", "b"),
        Line("added", "B"),
        Line("same", "c"),
    ]


def test_far_from_a_change_lines_are_left_out() -> None:
    old = "\n".join(str(n) for n in range(20))
    new = old.replace("\n10\n", "\ntien\n")

    lines = versions.diff(old, new)

    assert lines is not None
    assert lines[0] == Line("gap", "")
    assert [line.text for line in lines[1:4]] == ["7", "8", "9"]
    assert lines[-1] == Line("gap", "")
    assert Line("removed", "10") in lines and Line("added", "tien") in lines


def test_two_changes_far_apart_have_a_gap_between() -> None:
    old = "\n".join(str(n) for n in range(30))
    new = old.replace("\n2\n", "\ntwee\n").replace("\n25\n", "\nvijfentwintig\n")

    lines = versions.diff(old, new)

    assert lines is not None
    kinds = [line.kind for line in lines]
    assert kinds.count("gap") == 2  # between the two, and after the last
    assert kinds[0] != "gap"  # the first change is near the top


def test_text_is_kept_as_it_is() -> None:
    """Escaping is the template's work: here the text stays the text."""
    lines = versions.diff("", "<script>alert(1)</script>")

    assert lines == [Line("added", "<script>alert(1)</script>")]


def test_too_many_lines_are_not_compared() -> None:
    many = "\n".join("x" for _ in range(versions.MAX_DIFF_LINES + 1))

    assert versions.diff(many, "x") is None
    assert versions.diff("x", many) is None
