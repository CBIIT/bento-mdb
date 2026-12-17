from __future__ import annotations
from pdb import set_trace
from pathlib import Path

import pytest
import yaml
from bento_meta.cmp_objects import (
    CompositionOp,
    VSComposition,
    VSCompositionStep,
)
from bento_meta.objects import Term, ValueSet

from scripts.make_edp_changelog import (
    _edp_definitions_from_files,
    _escape,
    _generate_edp_changesets,
    _to_snake_case,
    generate_edp_changelog,
    generate_edp_changelog_from_root,
)

TEST_EDP_PROPS = Path(__file__).parent / "samples" / "test_edp_props.yml"
TEST_EDP_TERMS = Path(__file__).parent / "samples" / "test_edp_terms.yml"

TEST_AUTHOR = "test-author"
TEST_COMMIT = "abc1234"

def write_edp_package(
    edp_root: Path,
    handle: str,
    code: str,
    value: str,
) -> None:
    package = edp_root / handle
    package.mkdir(parents=True)

    (package / "edp-props.yml").write_text(
        yaml.safe_dump(
            {
                "Nodes": {},
                "Relationships": {},
                "PropDefinitions": {
                    handle: {
                        "Ext": True,
                        "Term": [
                            {
                                "Origin": "CRDC",
                                "Code": code,
                                "Version": "1",
                                "Value": value,
                            }
                        ],
                        "Enum": [f"{handle}_term"],
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    (package / "terms.yml").write_text(
        yaml.safe_dump(
            {
                "Terms": {
                    f"{handle}_term": {
                        "Origin": "TEST",
                        "Code": f"{code}-PV1",
                        "Version": "1",
                        "Value": f"{handle}_term",
                    }
                }
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

class TestToSnakeCase:
    def test_lowercases_and_replaces_spaces(self) -> None:
        assert _to_snake_case("Hello World") == "hello_world"

    def test_strips_leading_trailing_underscores(self) -> None:
        assert _to_snake_case("  hello  ") == "hello"

    def test_collapses_multiple_separators(self) -> None:
        assert _to_snake_case("foo--bar__baz") == "foo_bar_baz"

    def test_handles_empty_string(self) -> None:
        assert _to_snake_case("") == ""


class TestEscape:
    def test_escapes_single_quotes(self) -> None:
        assert _escape("it's") == "it\\'s"

    def test_no_quotes_unchanged(self) -> None:
        assert _escape("hello world") == "hello world"

class TestGenerateEdpChangesets:

    def test_invalid_edp_mdf_raises(self, tmp_path: Path) -> None:
        edp_props = tmp_path / "edp-props.yml"
        terms = tmp_path / "terms.yml"

        edp_props.write_text(
            yaml.safe_dump(
                {
                    "Nodes": {},
                    "Relationships": {},
                    "PropDefinitions": {
                        "bad_edp": {
                            "Ext": True,
                            "Enum": ["term_1"],
                        },
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        terms.write_text(
            yaml.safe_dump({"Terms": {}}, sort_keys=False),
            encoding="utf-8",
        )

        # bento-mdf will catch the bad edp
        with pytest.raises(RuntimeError, match="but has no Term: annotation"):
            prop_handle, prop = _edp_definitions_from_files([edp_props], [terms])[0]

    def test_generates_edp_term_changeset(self) -> None:
        """Should generate MERGE for EDP term node."""
        prop_handle, prop = _edp_definitions_from_files(
            [TEST_EDP_PROPS],
            [TEST_EDP_TERMS],
        )[0]

        changesets = _generate_edp_changesets(
            prop_handle,
            prop,
            TEST_AUTHOR,
            TEST_COMMIT,
            1,
        )

        stmts = [cs.change_type.text for cs in changesets]
        assert any("MERGE (edp:term" in s for s in stmts)
        assert any("specifies_value_set" in s for s in stmts)
        assert any("CRDC00001" in s for s in stmts)

    def test_generates_pv_term_changesets(self) -> None:
        """Should generate MERGE + has_term for each PV."""
        prop_handle, prop = _edp_definitions_from_files(
            [TEST_EDP_PROPS],
            [TEST_EDP_TERMS],
        )[0]

        changesets = _generate_edp_changesets(
            prop_handle,
            prop,
            TEST_AUTHOR,
            TEST_COMMIT,
            1,
        )

        stmts = [cs.change_type.text for cs in changesets]
        assert any("MERGE (pv:term" in s for s in stmts)
        assert any("has_term" in s for s in stmts)
        assert any("OBIB:0000070" in s for s in stmts)
        assert any("OBIB:0000071" in s for s in stmts)

    def test_changeset_ids_are_sequential(self) -> None:
        """Changeset IDs should start at start_id and increment."""
        prop_handle, prop = _edp_definitions_from_files(
            [TEST_EDP_PROPS],
            [TEST_EDP_TERMS],
        )[0]

        changesets = _generate_edp_changesets(
            prop_handle,
            prop,
            TEST_AUTHOR,
            TEST_COMMIT,
            5,
        )

        ids = [int(cs.id) for cs in changesets]
        assert ids == list(range(5, 5 + len(changesets)))

    def test_generates_composed_edp_value_set(self) -> None:
        """Composed EDPs reuse normal EDP value-set ownership."""
        prop_handle, prop = _edp_definitions_from_files(
            [TEST_EDP_PROPS],
            [TEST_EDP_TERMS],
        )[0]

        source_edp = Term(
            {
                "handle": "source_edp",
                "value": "Source EDP",
                "origin_name": "CRDC",
                "origin_id": "CRDC0002",
                "origin_version": "1",
            },
        )
        source_operand = ValueSet()
        source_operand.edp_terms[source_edp.handle] = source_edp

        explicit_term = Term(
            {"handle": "other", "value": "Other"},
        )
        explicit_operand = ValueSet()
        explicit_operand.terms[explicit_term.handle] = explicit_term

        prop.value_set = ValueSet()
        prop.value_set.composition = VSComposition(
            steps=[
                VSCompositionStep(
                    operator=CompositionOp.UNION,
                    value_set=source_operand,
                ),
                VSCompositionStep(
                    operator=CompositionOp.UNION,
                    value_set=explicit_operand,
                ),
            ],
        )

        changesets = _generate_edp_changesets(
            prop_handle,
            prop,
            TEST_AUTHOR,
            TEST_COMMIT,
            1,
        )
        statements = [cs.change_type.text for cs in changesets]
        text = " ".join(statements)

        assert "specifies_value_set" in text
        assert "target_vs.composition" in text
        assert 'origin_id: "CRDC0002"' in text
        assert "MERGE (target_vs)-[:has_term]->(pv)" in text
        assert "Other" in text



class TestGenerateEdpChangelog:
    def test_generates_from_multiple_edp_packages(
    self,
    tmp_path: Path,
) -> None:
        edp_root = tmp_path / "edps"

        write_edp_package(
            edp_root,
            "first_edp",
            "CRDC0001",
            "First EDP",
        )
        write_edp_package(
            edp_root,
            "second_edp",
            "CRDC0002",
            "Second EDP",
        )

        changelog = generate_edp_changelog_from_root(
            edp_root,
            author=TEST_AUTHOR,
            _commit=TEST_COMMIT,
        )

        statements = [
            changeset.change_type.text
            for changeset in changelog.subelements
        ]

        assert any(
            "CRDC0001" in statement
            for statement in statements
        )
        assert any(
            "CRDC0002" in statement
            for statement in statements
        )


    def test_root_generation_filters_from_config(
        self,
        tmp_path: Path,
    ) -> None:
        edp_root = tmp_path / "edps"
        config = tmp_path / "mdb_edps.yml"

        write_edp_package(
            edp_root,
            "first_edp",
            "CRDC0001",
            "First EDP",
        )
        write_edp_package(
            edp_root,
            "second_edp",
            "CRDC0002",
            "Second EDP",
        )

        config.write_text(
            yaml.safe_dump(
                {
                    "FIRST": {
                        "property": "first_edp",
                        "latest_version": "1",
                    }
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        changelog = generate_edp_changelog_from_root(
            edp_root,
            author=TEST_AUTHOR,
            _commit=TEST_COMMIT,
            edp_config_file=config,
        )

        statements = [
            changeset.change_type.text
            for changeset in changelog.subelements
        ]

        assert any(
            "CRDC0001" in statement
            for statement in statements
        )
        assert not any(
            "CRDC0002" in statement
            for statement in statements
        )


    def test_root_generation_assigns_sequential_changeset_ids(
        self,
        tmp_path: Path,
    ) -> None:
        edp_root = tmp_path / "edps"

        write_edp_package(
            edp_root,
            "first_edp",
            "CRDC0001",
            "First EDP",
        )
        write_edp_package(
            edp_root,
            "second_edp",
            "CRDC0002",
            "Second EDP",
        )

        changelog = generate_edp_changelog_from_root(
            edp_root,
            author=TEST_AUTHOR,
            _commit=TEST_COMMIT,
        )

        ids = [
            int(changeset.id)
            for changeset in changelog.subelements
        ]

        assert ids == list(range(1, len(ids) + 1))

    def test_no_edp_props_returns_empty_changelog(self, tmp_path: Path) -> None:
        """An EDP-shaped MDF with no EDP props should produce an empty changelog."""
        edp_props = tmp_path / "edp-props.yml"

        edp_props.write_text(
            yaml.safe_dump(
                {
                    "Nodes": {},
                    "Relationships": {},
                    "PropDefinitions": {},
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        changelog = generate_edp_changelog(
            [edp_props],
            [],
            author=TEST_AUTHOR,
            _commit=TEST_COMMIT,
        )

        assert changelog.count_changesets() == 0

    def test_edp_files_produce_changelog(self) -> None:
        """EDP props + terms files should produce a non-empty changelog."""
        changelog = generate_edp_changelog(
            [TEST_EDP_PROPS], [TEST_EDP_TERMS], author=TEST_AUTHOR, _commit=TEST_COMMIT
        )
        assert changelog.count_changesets() > 0

    def test_changelog_xml_is_valid(self) -> None:
        """Output XML should be parseable."""
        changelog = generate_edp_changelog(
            [TEST_EDP_PROPS], [TEST_EDP_TERMS], author=TEST_AUTHOR, _commit=TEST_COMMIT
        )
        xml_element = changelog.to_xml()
        assert xml_element.tag.endswith("databaseChangeLog")    

    def test_edp_config_filters_to_latest_configured_version(self, tmp_path: Path) -> None:
        edp_props = tmp_path / "edp-props.yml"
        terms = tmp_path / "terms.yml"
        config = tmp_path / "mdb_edps.yml"

        edp_props.write_text(
            yaml.safe_dump(
                {
                    "Nodes": {},
                    "Relationships": {},
                    "PropDefinitions": {
                        "obib_terms_valueset": {
                            "Ext": True,
                            "Term": [
                                {
                                    "Origin": "CRDC",
                                    "Code": "CRDC0002",
                                    "Version": "2",
                                    "Value": "OBIB",
                                },
                            ],
                            "Enum": ["term_1"],
                        },
                        "other_valueset": {
                            "Ext": True,
                            "Term": [
                                {
                                    "Origin": "CRDC",
                                    "Code": "CRDC0003",
                                    "Version": "1",
                                    "Value": "Other",
                                },
                            ],
                            "Enum": ["term_2"],
                        },
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        terms.write_text(
            yaml.safe_dump(
                {
                    "Terms": {
                        "term_1": {
                            "Origin": "OBIB",
                            "Code": "0001",
                            "Version": "1",
                            "Value": "term_1",
                        },
                        "term_2": {
                            "Origin": "OTHER",
                            "Code": "0002",
                            "Version": "1",
                            "Value": "term_2",
                        },
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        config.write_text(
            yaml.safe_dump(
                {
                    "OBIB": {
                        "latest_version": "2",
                        "property": "obib_terms_valueset",
                    },
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )

        changelog = generate_edp_changelog(
            [edp_props],
            [terms],
            author=TEST_AUTHOR,
            _commit=TEST_COMMIT,
            edp_config_file=config,
        )

        stmts = [cs.change_type.text for cs in changelog.subelements]
        assert any("CRDC0002" in stmt for stmt in stmts)
        assert not any("CRDC0003" in stmt for stmt in stmts)
