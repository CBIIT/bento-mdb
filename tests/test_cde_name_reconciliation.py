"""Regressions for stale model CDE names (DATATEAM-722).

Set BENTO_MDB_TEST_NEO4J_URI to a disposable Neo4j 4.4 database to also
execute the generated Cypher. Each database test rolls its transaction back.
"""

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from bento_meta.model import Model
from bento_meta.objects import Concept, Node, Property, Term, ValueSet
from click.testing import CliRunner
from neo4j import GraphDatabase

from bento_mdb.cde_cypher import convert_annotation_to_changesets
from bento_mdb.cypher_utils import (
    create_entity_cypher_stmt,
    create_relationship_cypher_stmt,
)
from bento_mdb.model_cdes import reconcile_model_cde_names
from bento_mdb.model_cypher import ModelToChangelogConverter
from scripts import make_model_changelog

OLD_NAME = "Subject Tumor Grade"
CURRENT_NAME = "Diagnosis Tumor Grade"


def cde_term(value=OLD_NAME, **attrs):
    return Term(
        {
            "origin_name": "caDSR",
            "origin_id": "11325685",
            "origin_version": "1",
            "value": value,
            **attrs,
        }
    )


def annotated_model(*terms):
    model = Model(handle="RECONCILE", version="1")
    node = Node({"handle": "diagnosis", "model": model.handle})
    model.nodes = {node.handle: node}
    for i, term in enumerate(terms):
        prop = Property({"handle": f"grade_{i}", "model": model.handle})
        prop.concept = Concept()
        prop.concept.terms = {str(i): term}
        node.props[prop.handle] = prop
        model.props[(node.handle, prop.handle)] = prop
    return model


def client_with_name(name=CURRENT_NAME):
    return Mock(fetch_cde_details=Mock(return_value={"CDEFullName": name}))


def rename_statements():
    annotation = {
        "entity": {},
        "annotation": {"attrs": cde_term().get_attr_dict()},
        "value_set": [],
        "CDEFullName": CURRENT_NAME,
    }
    return [
        cs.change_type.text
        for cs in convert_annotation_to_changesets(
            annotation,
            1,
            "regression",
            "DATATEAM-722",
        )
    ]


def test_reconcile_annotations_only_and_cache_lookups(caplog):
    first, second = cde_term(), cde_term()
    model = annotated_model(first, second)
    # Even a PV sharing this ID/version must keep its own literal value.
    pv = cde_term(value="PV literal")
    prop = next(iter(model.props.values()))
    prop.value_set = ValueSet({"handle": "local-enum"})
    prop.value_set.terms = {"pv": pv}
    client = client_with_name()

    reconcile_model_cde_names(model, client)

    assert first.value == second.value == CURRENT_NAME
    assert pv.value == "PV literal"
    assert first.origin_id == "11325685"
    assert first.origin_version == "1"
    client.fetch_cde_details.assert_called_once()
    assert client.fetch_cde_details.call_args.args[:2] == ("11325685", "1")
    assert OLD_NAME in caplog.text and CURRENT_NAME in caplog.text


@pytest.mark.parametrize(
    "attrs",
    [
        {"origin_name": "NCIt"},
        {"origin_id": ""},
        {"origin_version": None},
        {"origin_version": "null"},
    ],
)
def test_incomplete_or_non_cadsr_annotations_are_unchanged(attrs):
    term = cde_term(**attrs)
    client = client_with_name()
    reconcile_model_cde_names(annotated_model(term), client)
    assert term.value == OLD_NAME
    client.fetch_cde_details.assert_not_called()


def test_each_version_is_queried_separately():
    first, second = cde_term(), cde_term(origin_version="2")
    client = Mock()
    client.fetch_cde_details.side_effect = [
        {"CDEFullName": CURRENT_NAME},
        {"CDEFullName": "Version two name"},
    ]
    reconcile_model_cde_names(annotated_model(first, second), client)
    assert (first.value, second.value) == (CURRENT_NAME, "Version two name")
    assert [call.args[:2] for call in client.fetch_cde_details.call_args_list] == [
        ("11325685", "1"),
        ("11325685", "2"),
    ]


@pytest.mark.parametrize("invalid_id", ["TBD", "C12345", "123.45"])
def test_non_numeric_ids_are_logged_and_preserved(invalid_id, caplog):
    placeholder = cde_term(origin_id=invalid_id)
    valid = cde_term()
    client = client_with_name()

    reconcile_model_cde_names(annotated_model(placeholder, valid), client)

    assert placeholder.value == OLD_NAME
    assert placeholder.origin_id == invalid_id
    assert placeholder.origin_version == "1"
    assert valid.value == CURRENT_NAME
    client.fetch_cde_details.assert_called_once()
    assert client.fetch_cde_details.call_args.args[:2] == ("11325685", "1")
    assert f"Invalid CDE ID: {invalid_id}" in caplog.text


@pytest.mark.parametrize(
    "failure", [requests.Timeout("offline"), {}, {"CDEFullName": ""}]
)
def test_failed_lookup_does_not_partially_change_model(failure):
    first, second = cde_term(), cde_term(origin_id="999")
    client = Mock()
    client.fetch_cde_details.side_effect = [{"CDEFullName": CURRENT_NAME}, failure]
    with pytest.raises((requests.RequestException, ValueError)):
        reconcile_model_cde_names(annotated_model(first, second), client)
    assert first.value == second.value == OLD_NAME


@pytest.mark.parametrize("fails", [False, True])
def test_cli_reconciles_before_writing_changelog(monkeypatch, tmp_path, fails):
    term = cde_term()
    model = annotated_model(term)
    monkeypatch.setattr(
        make_model_changelog, "MDF", lambda *a, **k: SimpleNamespace(model=model)
    )
    client = client_with_name()
    if fails:
        client.fetch_cde_details.side_effect = requests.Timeout("offline")
    monkeypatch.setattr(make_model_changelog, "CADSRClient", lambda: client)
    output = tmp_path / "model.xml"
    result = CliRunner().invoke(
        make_model_changelog.main,
        [
            "-m",
            "RECONCILE",
            "-f",
            "unused.yml",
            "-a",
            "regression",
            "-o",
            str(output),
        ],
    )
    if fails:
        assert result.exit_code != 0
        assert not output.exists()
    else:
        assert result.exit_code == 0, result.output
        assert CURRENT_NAME in output.read_text()
        assert OLD_NAME not in output.read_text()


@pytest.fixture
def neo4j_tx():
    uri = os.environ.get("BENTO_MDB_TEST_NEO4J_URI")
    if not uri:
        pytest.skip("Set BENTO_MDB_TEST_NEO4J_URI for Cypher execution tests")
    with GraphDatabase.driver(uri, auth=None) as driver, driver.session() as session:
        tx = session.begin_transaction()
        try:
            yield tx
        finally:
            tx.rollback()


def test_repeated_model_and_term_updates_do_not_create_duplicates(neo4j_tx):
    tx = neo4j_tx
    tx.run(str(create_entity_cypher_stmt(cde_term(CURRENT_NAME))[0])).consume()
    for _ in range(2):
        model = annotated_model(cde_term())
        reconcile_model_cde_names(model, client_with_name())
        changelog = ModelToChangelogConverter(
            model, add_rollback=False
        ).convert_model_to_changelog("regression")
        for cs in changelog.subelements:
            tx.run(cs.change_type.text).consume()
        for statement in rename_statements():
            tx.run(statement).consume()
        rows = tx.run(
            "MATCH (t:term {origin_id:'11325685'}) RETURN t.value AS value"
        ).data()
        assert rows == [{"value": CURRENT_NAME}]
        assert (
            tx.run(
                "MATCH (:term {origin_id:'11325685'})-[:represents]->(c:concept) RETURN count(DISTINCT c) AS n"
            ).single()["n"]
            == 1
        )


@pytest.mark.parametrize("names", [[OLD_NAME, CURRENT_NAME], [OLD_NAME, OLD_NAME]])
def test_ambiguous_rename_preserves_existing_nodes_and_returns_warning(neo4j_tx, names):
    tx = neo4j_tx
    for name in names:
        tx.run(
            "CREATE (:term {origin_name:'caDSR', origin_id:'11325685', origin_version:'1', value:$name})",
            name=name,
        ).consume()
    warnings = []
    for statement in rename_statements():
        warnings.extend(
            row["warning"] for row in tx.run(statement).data() if row.get("warning")
        )
    assert len(warnings) == 1
    assert "Skipped ambiguous caDSR CDE rename" in warnings[0]
    assert sorted(
        row["value"] for row in tx.run("MATCH (t:term) RETURN t.value AS value")
    ) == sorted(names)


def test_single_cde_rename_preserves_other_versions(neo4j_tx):
    tx = neo4j_tx
    for version in ("1", "2"):
        tx.run(
            str(create_entity_cypher_stmt(cde_term(origin_version=version))[0])
        ).consume()
    for statement in rename_statements():
        assert not any(row.get("warning") for row in tx.run(statement).data())
    assert tx.run(
        "MATCH (t:term) RETURN t.origin_version AS version, t.value AS value ORDER BY version"
    ).data() == [
        {"version": "1", "value": CURRENT_NAME},
        {"version": "2", "value": OLD_NAME},
    ]


def test_pv_values_and_memberships_remain_distinct(neo4j_tx):
    tx = neo4j_tx
    for _ in range(2):
        for handle, value in (("16794608|1", "cM1c"), ("3440331|1", "M1c")):
            vs = ValueSet({"handle": handle})
            pv = cde_term(value, origin_id="3201568")
            for statement in (
                create_entity_cypher_stmt(vs)[0],
                create_entity_cypher_stmt(pv)[0],
                create_relationship_cypher_stmt(vs, "has_term", pv)[0],
            ):
                tx.run(str(statement)).consume()
    assert tx.run(
        "MATCH (v:value_set)-[:has_term]->(t:term) RETURN v.handle AS handle, t.value AS value ORDER BY handle"
    ).data() == [
        {"handle": "16794608|1", "value": "cM1c"},
        {"handle": "3440331|1", "value": "M1c"},
    ]


@pytest.mark.parametrize(
    'names, expected',
    [([CURRENT_NAME], 1), ([OLD_NAME, CURRENT_NAME], 1),
     ([CURRENT_NAME, CURRENT_NAME], 0), ([OLD_NAME], 0), ([], 0)],
)
def test_cde_link_requires_one_exact_candidate(neo4j_tx, names, expected):
    from bento_mdb.cde_cypher import _generate_cadsr_value_set_link_cypher

    tx = neo4j_tx
    for name in names:
        tx.run(
            "CREATE (:term {origin_name:'caDSR', origin_id:'11325685', origin_version:'1', value:$name})",
            name=name,
        ).consume()
    # Other versions and sources must never become candidates.
    tx.run("CREATE (:term {origin_name:'caDSR', origin_id:'11325685', origin_version:'2', value:$name}), "
           "(:term {origin_name:'NCIt', origin_id:'11325685', origin_version:'1', value:$name}), "
           "(:value_set {handle:'11325685|1'})", name=CURRENT_NAME).consume()
    query = _generate_cadsr_value_set_link_cypher('11325685', '1', CURRENT_NAME)
    for _ in range(2):
        result = tx.run(query).single()
        assert bool(result['warning']) == (expected == 0)
        assert tx.run("MATCH ()-[r:specifies_value_set]->() RETURN count(r) AS n").single()['n'] == expected
    assert sorted(r['value'] for r in tx.run(
        "MATCH (t:term {origin_name:'caDSR',origin_version:'1'}) RETURN t.value AS value"
    )) == sorted(names)


@pytest.mark.parametrize('vs_count', [0, 2])
def test_cde_link_reports_missing_or_duplicate_value_set(neo4j_tx, vs_count):
    from bento_mdb.cde_cypher import _generate_cadsr_value_set_link_cypher

    tx = neo4j_tx
    tx.run(str(create_entity_cypher_stmt(cde_term(CURRENT_NAME))[0])).consume()
    for _ in range(vs_count):
        tx.run("CREATE (:value_set {handle:'11325685|1'})").consume()
    row = tx.run(_generate_cadsr_value_set_link_cypher('11325685', '1', CURRENT_NAME)).single()
    assert f'value sets={vs_count}' in row['warning']
    assert tx.run("MATCH ()-[r:specifies_value_set]->() RETURN count(r) AS n").single()['n'] == 0


def test_missing_cde_name_returns_warning():
    from bento_mdb.cde_cypher import _generate_cadsr_value_set_link_cypher

    query = _generate_cadsr_value_set_link_cypher('11325685', '1', None)
    assert 'missing CDE name' in query
    assert 'MERGE' not in query


def test_single_stale_cde_is_renamed_before_linking(neo4j_tx):
    tx = neo4j_tx
    tx.run(str(create_entity_cypher_stmt(cde_term())[0])).consume()
    annotation = {
        'annotation': {'attrs': cde_term().get_attr_dict()},
        'value_set': [],
        'removed_pvs': [{'value': 'old PV', 'origin_id': '123', 'origin_version': '1'}],
        'CDEFullName': CURRENT_NAME,
    }
    for cs in convert_annotation_to_changesets(annotation, 1):
        assert not any(row.get('warning') for row in tx.run(cs.change_type.text))
    assert tx.run(
        "MATCH (t:term)-[:specifies_value_set]->(v:value_set) RETURN t.value AS value, v.handle AS handle"
    ).data() == [{'value': CURRENT_NAME, 'handle': '11325685|1'}]


def test_runner_logs_skipped_cde_link(neo4j_tx, monkeypatch, tmp_path, caplog):
    import logging
    from xml.etree.ElementTree import Element, SubElement, ElementTree
    from mdb_changelog_runner import ChangelogExecutor
    from bento_mdb.cde_cypher import _generate_cadsr_value_set_link_cypher

    # Keep even runner metadata and commit inside the rollback-only fixture.
    monkeypatch.setattr(neo4j_tx, 'commit', lambda: None)
    root = Element('databaseChangeLog')
    cs = SubElement(root, 'changeSet', id='link-guard', author='test')
    SubElement(cs, '{http://www.liquibase.org/xml/ns/dbchangelog-ext}cypher').text = _generate_cadsr_value_set_link_cypher('11325685', '1', CURRENT_NAME)
    path = tmp_path / 'guard.xml'
    ElementTree(root).write(path)
    with caplog.at_level(logging.WARNING):
        result = ChangelogExecutor(SimpleNamespace(begin_transaction=lambda: neo4j_tx)).execute(path, 'guard.xml')
    assert len(result.warnings) == 1
    assert 'MDB_WARNING: Skipped caDSR value-set link' in caplog.text
    assert 'term candidates=0' in caplog.text
