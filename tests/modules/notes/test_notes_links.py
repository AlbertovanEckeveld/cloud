"""[[Links]] between notes: how they are read, found and shown (N3a)."""

import uuid
from datetime import UTC, datetime

import pytest

from cloud.modules.notes import links
from cloud.modules.notes.links import Kind, Resolver
from cloud.modules.notes.markdown import link_targets, render
from cloud.modules.notes.models import Folder, NoteSummary, Tree
from cloud.modules.notes.service import build_tree

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def folder(name: str, parent: Folder | None = None) -> Folder:
    return Folder(
        id=uuid.uuid7(),
        parent_id=None if parent is None else parent.id,
        name=name,
        revision=1,
    )


def note(title: str, where: Folder | None = None) -> NoteSummary:
    return NoteSummary(
        id=uuid.uuid7(),
        folder_id=None if where is None else where.id,
        title=title,
        revision=1,
        updated_at=NOW,
    )


def tree_of(folders: list[Folder], notes: list[NoteSummary]) -> Tree:
    return build_tree(folders, notes)


# --- the target as stored -------------------------------------------------------


@pytest.mark.parametrize(
    ("written", "key"),
    [
        ("Plan", "plan"),
        ("  Plan  ", "plan"),
        ("Werk/Plan", "werk/plan"),
        ("Werk / Plan", "werk/plan"),
        ("Plan#Kop", "plan"),  # a heading in the note: the note itself
        ("Plan#^blok", "plan"),
        ("Plan^blok", "plan"),
        ("ÉÉN", "één"),
    ],
)
def test_a_target_is_stored_trimmed_and_in_lower_case(written: str, key: str) -> None:
    assert links.normalize(written) == key


@pytest.mark.parametrize(
    "written",
    ["", "   ", "#Kop", "Werk/", "/Plan", "Werk//Plan", "a\\b", "a\tb", "x" * 401],
)
def test_a_target_that_names_no_note_is_no_link(written: str) -> None:
    assert links.normalize(written) is None


# --- reading the links in a text ------------------------------------------------


def test_the_links_in_a_text() -> None:
    text = "Zie [[Plan]], [[Werk/Taken|de taken]] en [[plan#Kop]]."

    assert link_targets(text) == ["plan", "werk/taken"]  # once each, in order


def test_links_in_code_do_not_count() -> None:
    text = "`[[Inline]]`\n\n```\n[[Blok]]\n```\n\n    [[Ingesprongen]]\n\n[[Echt]]"

    assert link_targets(text) == ["echt"]


def test_a_link_stays_on_one_line_and_has_no_brackets() -> None:
    assert link_targets("[[Twee\nregels]] [[a[b]] [[]] [[|alias]]") == []


def test_at_most_so_many_links_are_kept() -> None:
    text = " ".join(f"[[n{i}]]" for i in range(links.MAX_LINKS + 10))

    assert len(link_targets(text)) == links.MAX_LINKS


# --- finding the note a link names ----------------------------------------------


def test_a_title_in_the_same_folder_comes_first() -> None:
    work, home = folder("Werk"), folder("Thuis")
    here, there = note("Plan", work), note("Plan", home)
    resolver = Resolver(tree_of([work, home], [here, there]))

    found = resolver.resolve("plan", work.id)

    assert (found.kind, found.note_id) == (Kind.FOUND, here.id)


def test_a_title_elsewhere_is_found_when_it_is_the_only_one() -> None:
    work = folder("Werk")
    plan = note("Plan", work)
    resolver = Resolver(tree_of([work], [plan]))

    found = resolver.resolve("plan", None)

    assert (found.kind, found.note_id) == (Kind.FOUND, plan.id)


def test_a_title_in_two_other_folders_is_ambiguous() -> None:
    work, home = folder("Werk"), folder("Thuis")
    resolver = Resolver(tree_of([work, home], [note("Plan", work), note("Plan", home)]))

    found = resolver.resolve("plan", None)

    assert (found.kind, found.note_id) == (Kind.AMBIGUOUS, None)


def test_a_path_names_exactly_one_note() -> None:
    work, home = folder("Werk"), folder("Thuis")
    sub = folder("Oud", work)
    old = note("Plan", sub)
    resolver = Resolver(tree_of([work, home, sub], [note("Plan", home), old]))

    found = resolver.resolve("werk/oud/plan", home.id)

    assert (found.kind, found.note_id) == (Kind.FOUND, old.id)
    # Always from the top: there is no folder Oud at the top.
    assert resolver.resolve("oud/plan", None).kind == Kind.UNREACHABLE


def test_a_missing_note_goes_in_the_folder_of_the_link() -> None:
    work = folder("Werk")
    resolver = Resolver(tree_of([work], []))

    by_title = resolver.resolve("nieuw", work.id)
    by_path = resolver.resolve("werk/nieuw", None)
    at_top = resolver.resolve("nieuw", None)

    assert (by_title.kind, by_title.folder_id) == (Kind.MISSING, work.id)
    assert (by_path.kind, by_path.folder_id) == (Kind.MISSING, work.id)
    assert (at_top.kind, at_top.folder_id) == (Kind.MISSING, None)


def test_a_path_to_a_missing_folder_cannot_be_made() -> None:
    resolver = Resolver(tree_of([], []))

    assert resolver.resolve("nergens/nieuw", None).kind == Kind.UNREACHABLE


def test_the_keys_a_note_is_linked_by() -> None:
    work = folder("Werk")
    deep, top = note("Plan", work), note("Idee")
    resolver = Resolver(tree_of([work], [deep, top]))

    assert resolver.keys(deep.id) == ("plan", "werk/plan")
    assert resolver.keys(top.id) == ("idee",)
    assert resolver.keys(uuid.uuid7()) == ()


# --- as the reading view shows them ---------------------------------------------


def test_a_found_link_is_a_link_to_the_note() -> None:
    plan = note("Plan")
    resolver = Resolver(tree_of([], [plan]))

    html = render("Zie [[Plan|het plan]].", lambda key: resolver.resolve(key, None))

    assert f'<a class="wikilink" href="/notes/{plan.id}">het plan</a>' in html


def test_a_missing_link_offers_to_make_the_note() -> None:
    work = folder("Werk")
    resolver = Resolver(tree_of([work], []))

    html = render("[[Werk/Nieuw idee]]", lambda key: resolver.resolve(key, None))

    assert '<button class="wikilink wikilink-missing" type="button"' in html
    assert 'data-title="Nieuw idee"' in html
    assert f'data-folder="{work.id}"' in html
    assert ">Werk/Nieuw idee</button>" in html


def test_an_ambiguous_or_unreachable_link_says_why() -> None:
    work, home = folder("Werk"), folder("Thuis")
    resolver = Resolver(tree_of([work, home], [note("Plan", work), note("Plan", home)]))

    html = render("[[Plan]] [[Nergens/X]]", lambda key: resolver.resolve(key, None))

    assert '<span class="wikilink wikilink-ambiguous" title="' in html
    assert '<span class="wikilink wikilink-missing" title="' in html
    assert "<a " not in html and "<button" not in html


def test_without_a_resolver_a_link_is_only_text() -> None:
    assert render("[[Plan]]") == '<p><span class="wikilink">Plan</span></p>\n'


def test_link_text_is_escaped() -> None:
    resolver = Resolver(tree_of([], []))

    html = render(
        '[[<img src=x onerror=alert(1)>|"><script>]]',
        lambda key: resolver.resolve(key, None),
    )

    assert "<img" not in html and "<script" not in html
    assert "&lt;img src=x onerror=alert(1)&gt;" in html  # in data-title
    assert "&quot;&gt;&lt;script&gt;" in html


def test_never_a_link_inside_a_link() -> None:
    # Not valid HTML. markdown-it gives up the outer link; the [[link]] stays.
    plan = note("Plan")
    resolver = Resolver(tree_of([], [plan]))

    html = render(
        "[zie [[Plan]] hier](https://example.org)",
        lambda key: resolver.resolve(key, None),
    )

    assert html.count("<a ") == 1
    assert f'<a class="wikilink" href="/notes/{plan.id}">Plan</a>' in html
