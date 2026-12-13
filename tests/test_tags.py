import json

import pytest

from dls_tiled.tags import Kind, Target, bare_session, parse_target


def blob(**fields) -> list[str]:
    return [json.dumps(fields)]


@pytest.mark.parametrize(
    "fields, target, tags",
    [
        ({"instrument": "i22"}, Target("i22"), {"i22"}),
        (
            {"instrument": "i22", "session": "cm12345-1"},
            Target("i22", "12345-1"),
            {"12345-1"},
        ),
        (
            {"instrument": "i22", "session": "cm12345-1", "kind": "raw"},
            Target("i22", "12345-1", Kind.raw),
            {"raw"},
        ),
        (
            {"instrument": "p46", "session": "12345-01", "kind": "processed"},
            Target("p46", "12345-1", Kind.processed),
            {"processed"},
        ),
    ],
)
def test_parse_target(fields, target, tags):
    assert parse_target(blob(**fields)) == target
    assert target.tags() == tags


@pytest.mark.parametrize(
    "access_tags",
    [
        None,
        [],
        ["i22"],
        ["{not json"],
        blob(instrument="i22", proposal="cm12345"),
        blob(session="cm12345-1"),
        blob(instrument="i22", kind="raw"),
        blob(instrument="i22", session="cm12345-1", kind="other"),
        blob(instrument="i22", session="not-a-session"),
        blob(instrument="raw"),
        blob(instrument="I22,x"),
        [*blob(instrument="i22"), *blob(instrument="i22")],
    ],
)
def test_parse_target_rejects(access_tags):
    with pytest.raises(ValueError):
        parse_target(access_tags)


def test_bare_session():
    assert bare_session("cm12345-1") == "12345-1"
    assert bare_session("MX12345-10") == "12345-10"
    assert bare_session("12345-1") == "12345-1"
