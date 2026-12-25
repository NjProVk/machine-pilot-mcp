"""Which machines a call means: names, ids, labels, all."""

from dataclasses import dataclass, field

import pytest

from machine_pilot import selection


@dataclass
class Row:
    id: str
    name: str
    labels: list[str] = field(default_factory=list)
    off: bool = False


ROWS = [Row("m-1", "web1", ["web", "prod"]), Row("m-2", "web2", ["web"]), Row("m-3", "db1", ["prod"]), Row("m-4", "ПК")]


def names(*on: str) -> list[str]:
    return [row.name for row in selection.select(ROWS, on)]


def test_a_machine_is_meant_by_its_name_or_id_in_any_case():
    assert names("web1") == ["web1"] == names("WEB1") == names("m-1") == names(" web1 ")
    assert names("пк") == ["ПК"]


def test_labels_and_names_add_up_in_their_order_and_nobody_comes_twice():
    assert names("label:web") == ["web1", "web2"]
    assert names("label:web+prod") == ["web1"] == names("label: Web + PROD")
    assert names("db1", "label:web", "web1") == ["db1", "web1", "web2"]  # who goes one by one says who is first
    assert names("all") == ["web1", "web2", "db1", "ПК"]


@pytest.mark.parametrize("on", [["web9"], ["label:staging"], ["web1", "nobody"], ["label:web+staging"], ["label:"]])
def test_one_wrong_name_is_an_error_that_shows_the_right_ones(on):
    with pytest.raises(selection.SelectionError) as wrong:
        selection.select(ROWS, on)
    assert "web1" in str(wrong.value) and "prod" in str(wrong.value)


def test_nothing_named_is_an_error():
    for on in ([], ["", " "]):
        with pytest.raises(selection.SelectionError, match="all"):
            selection.select(ROWS, on)


def test_without_machines_the_error_says_how_to_add_one():
    with pytest.raises(selection.SelectionError, match="machine-pilot-mcp"):
        selection.select([], ["all"])


def test_what_a_machine_calls_itself_becomes_a_name():
    assert selection.tidy_name("build box") == "build-box"
    assert selection.tidy_name("Maria's  MacBook/Pro, 2026") == "Maria-s-MacBook-Pro-2026"
    assert selection.tidy_name("\x1b[31mred") == "31mred"
    assert selection.tidy_name("ПК-Мария.local") == "ПК-Мария"  # as a Mac calls itself
    assert selection.tidy_name("web1.example.com") == "web1.example.com"
    assert selection.tidy_name("") == selection.tidy_name("///") == "machine"
    assert selection.tidy_name("all") == "all-1" and selection.tidy_name("Local") == "Local-1"
    assert len(selection.tidy_name("x" * 100)) == 40


def test_a_second_machine_of_that_name_gets_a_number():
    assert selection.unique_name("web", ["db"]) == "web"
    assert selection.unique_name("web", ["WEB"]) == "web-2"
    assert selection.unique_name("web", ["web", "web-2"]) == "web-3"
    assert len(selection.unique_name("x" * 40, ["x" * 40])) == 40


def test_a_name_a_person_gives_is_checked():
    assert selection.check_name("web-1.eu", []) == "web-1.eu"
    for wrong in ("", "two words", "a/b", "label:web", "all", "LOCAL", "x" * 41, "m-1a2b3c4d"):
        with pytest.raises(ValueError):
            selection.check_name(wrong, [])
    with pytest.raises(ValueError, match="another machine"):
        selection.check_name("web1", ["Web1"])


def test_labels_are_plain_words():
    assert selection.check_labels([" Web ", "prod", "web"]) == ["web", "prod"]
    for wrong in (["two words"], ["a+b"], [""], ["x" * 33], [str(number) for number in range(17)]):
        with pytest.raises(ValueError):
            selection.check_labels(wrong)


def test_a_machine_that_is_switched_off_is_left_out_and_never_meant():
    rows = [*ROWS[:2], Row("m-5", "web3", ["web", "spare"], off=True), Row("m-6", "web4", ["spare"], off=True)]
    assert [row.name for row in selection.select(rows, ["label:web"])] == ["web1", "web2"]
    assert [row.name for row in selection.select(rows, ["all"])] == ["web1", "web2"]
    for on, named in (
        (["web3"], "web3 is"),
        (["web1", "m-5"], "web3 is"),
        (["label:spare"], "web3, web4 are"),
        (["web1", "web9", "web4"], "web4 is"),
    ):
        with pytest.raises(selection.SelectionError, match=f"{named} switched off by the user, so nothing was done"):
            selection.select(rows, on)
    with pytest.raises(selection.SelectionError, match="web3, web4 are switched off"):
        selection.select(rows[2:], ["all"])
    assert [row.name for row in selection.select(rows, ["web3", "label:spare"], off=True)] == ["web3", "web4"]
