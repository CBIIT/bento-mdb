"""Offline regressions for the Male/Female composite-enrichment bug."""
import copy
from types import SimpleNamespace

import pytest
import requests

from bento_mdb import cde_cypher
from bento_mdb.clients import CADSRClient, NCItClient
from bento_mdb.model_cdes import add_ncit_synonyms_to_model_cde_spec


CODES = {"Male": "C20197", "Female": "C16576", "Cousin": "C71410"}


@pytest.fixture(autouse=True)
def no_external_connections(monkeypatch):
    """Tests must never contact a DB or fetch remote data/credentials."""
    def forbidden(*args, **kwargs):
        raise AssertionError("External connection attempted in offline regression")
    monkeypatch.setattr("requests.sessions.Session.request", forbidden)
    monkeypatch.setattr("neo4j.GraphDatabase.driver", forbidden)
    monkeypatch.setattr(CADSRClient, "_get_auth", forbidden)


def source_response():
    values = []
    for index, (name, components) in enumerate([
        ("Male", ["Male"]), ("Female", ["Female"]), ("Cousin", ["Cousin"]),
        ("Male Cousin", ["Cousin", "Male"]),
        ("Female Cousin", ["Cousin", "Female"]),
    ]):
        values.append({"value": name, "ValueMeaning": {
            "publicId": str(100 + index), "version": "1", "definition": name,
            "Concepts": [{"conceptCode": CODES[c], "longName": c, "definition": c,
                          "evsSource": "NCI_CONCEPT_CODE"} for c in components],
        }})
    return {"DataElement": {"publicId": "2690165", "version": "2",
                            "ValueDomain": {"PermissibleValues": values}}}



def mapping():
    return {code: [{"value": name.lower(), "origin_name": "TEST",
                    "origin_id": code + "-atom", "origin_version": "1"}]
            for name, code in CODES.items()}


def prepare():
    response = source_response()
    response["DataElement"]["ValueDomain"]["PermissibleValues"][-1]["ValueMeaning"]["Designations"] = [{"name": "Female cousin relative"}]
    return CADSRClient().get_valueset_from_json(response)


def enrich(pvs):
    annotation = {"annotation": {"attrs": {"origin_id": "2690165", "origin_version": "2"}},
                  "value_set": pvs}
    add_ncit_synonyms_to_model_cde_spec({"annotations": [annotation]},
                                       SimpleNamespace(ncim_mapping=mapping()))
    return annotation


def test_composite_pvs_do_not_seed_single_concept_synonyms():
    pvs = prepare()
    annotation = enrich(pvs)
    for pv in pvs[-2:]:
        assert pv["ncit_concept_codes"] == []
        assert pv["synonyms"] == []
    assert pvs[-1]["alternates"] == [{"value": "Female cousin relative"}]
    assert all("source_concepts" not in pv and "source_mapping" not in pv for pv in pvs)
    queries = [cs.change_type.text for cs in cde_cypher.convert_annotation_to_changesets(annotation, 1)]
    assert any("Female cousin relative" in query for query in queries)


@pytest.mark.parametrize("index", [0, 1, 2])
def test_single_meaning_keeps_normal_synonyms(index):
    pvs = prepare()
    enrich(pvs)
    pv = pvs[index]
    assert {s["value"] for s in pv["synonyms"]} == {pv["value"], pv["value"].lower()}


def test_old_spec_with_multiple_codes_is_not_expanded():
    pv = prepare()[-1]
    pv["ncit_concept_codes"] = ["C71410", "C16576"]
    enrich([pv])
    assert pv["synonyms"] == []


@pytest.mark.parametrize("extra", ["qualified", "mixed_source"])
def test_non_single_source_does_not_seed_synonyms(extra):
    response = source_response()
    concepts = response["DataElement"]["ValueDomain"]["PermissibleValues"][0]["ValueMeaning"]["Concepts"]
    if extra == "qualified":
        concepts[0]["conceptCode"] += "::2"
    else:
        concepts.append({"evsSource": "OTHER", "conceptCode": "other"})
    pv = CADSRClient().get_valueset_from_json(response)[0]
    enrich([pv])
    assert pv["synonyms"] == []


def test_refresh_ignores_polluted_db_and_repeat_adds_nothing(monkeypatch):
    source = prepare()
    def fetch(*args, **kwargs):
        raise AssertionError("Synonym refresh must not fetch caDSR again")
    monkeypatch.setattr(CADSRClient, "fetch_cde_valueset", fetch)
    client = NCItClient.__new__(NCItClient)
    client.ncim_mapping = mapping()
    stored = copy.deepcopy(source)
    for pv in stored:
        pv["synonyms"] = [{"value": "Female", "origin_name": "NCIt", "origin_id": "C16576"},
                          {"value": "Male", "origin_name": "NCIt", "origin_id": "C20197"}]
    cde = dict(CDECode="2690165", CDEVersion="2", CDEFullName="Relationship",
               CDEOrigin="caDSR", permissibleValues=stored)
    before = copy.deepcopy(cde)
    updates = client.check_synonyms_against_mdb([cde], {("2690165", "2"): source})
    assert cde == before
    assert source == prepare()
    assert {p["value"] for p in updates[0]["value_set"]} == {"Male", "Female", "Cousin"}
    linked = []
    original = cde_cypher.generate_cypher_to_link_term_synonyms
    def record(left, right, source, *args, **kwargs):
        linked.append((left.origin_id, right.origin_id, source))
        return original(left, right, source, *args, **kwargs)
    monkeypatch.setattr(cde_cypher, "generate_cypher_to_link_term_synonyms", record)
    cde_cypher.convert_annotation_to_changesets(updates[0], 1)
    assert set(linked) == {
        (str(100+i), code, "caDSR") for i, code in enumerate(CODES.values())
    } | {(code, code+"-atom", "NCIm") for code in CODES.values()}
    for new in updates[0]["value_set"]:
        old = next(p for p in stored if p["origin_id"] == new["origin_id"])
        old["synonyms"] = copy.deepcopy(new["synonyms"])
    assert client.check_synonyms_against_mdb([cde], {("2690165", "2"): source}) == []
    assert source == prepare()


def test_refresh_requires_explicit_version(monkeypatch):
    def forbidden(*args):
        raise AssertionError("Must not request latest version")
    monkeypatch.setattr(CADSRClient, "fetch_cde_valueset", forbidden)
    client = NCItClient.__new__(NCItClient)
    cde = dict(CDECode="1", CDEVersion=None, CDEFullName="Example", CDEOrigin="caDSR")
    assert client.check_synonyms_against_mdb([cde], {}) == []


@pytest.mark.parametrize("new_pvs", [False, True])
def test_pipeline_reuses_all_source_pvs_once(monkeypatch, new_pvs):
    import logging
    from bento_mdb.flows import update_terms as pipeline

    source = prepare()
    fetches = []
    def fetch(self, cde_id, cde_version, **kwargs):
        fetches.append((cde_id, cde_version))
        return copy.deepcopy(source)
    monkeypatch.setattr(CADSRClient, "fetch_cde_valueset", fetch)
    monkeypatch.setattr(CADSRClient, "fetch_cde_details", lambda *a, **kw: {})
    monkeypatch.setattr(NCItClient, "__init__", lambda self: setattr(self, "ncim_mapping", mapping()))
    monkeypatch.setattr(NCItClient, "check_ncit_for_updated_mappings", lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, "get_run_logger", lambda: logging.getLogger(__name__))
    received = {}
    original = NCItClient.check_synonyms_against_mdb
    def check(self, cdes, source_pvs_by_cde):
        assert source_pvs_by_cde == {("2690165", "2"): source}
        result = original(self, cdes, source_pvs_by_cde)
        received.update(source_pvs_by_cde)
        return result
    monkeypatch.setattr(NCItClient, "check_synonyms_against_mdb", check)
    cde = dict(CDECode="2690165", CDEVersion="2", CDEFullName="Relationship",
               CDEOrigin="caDSR", permissibleValues=copy.deepcopy(source[:1] if new_pvs else source))
    result = pipeline.update_mdb_cdes_from_term_sources.fn([cde])
    assert fetches == [("2690165", "2")]
    assert received == {("2690165", "2"): source}
    # No caDSR annotation is returned for unchanged PVs, but synonyms still update.
    assert len(result["annotations"]) == (2 if new_pvs else 1)
    assert {pv["value"] for pv in result["annotations"][-1]["value_set"]} == {"Male", "Female", "Cousin"}


@pytest.mark.parametrize("timeout", [requests.Timeout, requests.exceptions.ReadTimeout])
def test_pipeline_skips_synonyms_when_details_time_out(monkeypatch, timeout):
    import logging
    from bento_mdb.flows import update_terms as pipeline

    source = prepare()
    monkeypatch.setattr(CADSRClient, "fetch_cde_valueset",
                        lambda *a, **kw: copy.deepcopy(source))
    def fetch_details(self, cde_id, **kwargs):
        if cde_id == "2690165":
            raise timeout("Details timed out")
        return {}
    monkeypatch.setattr(CADSRClient, "fetch_cde_details", fetch_details)
    monkeypatch.setattr(NCItClient, "__init__", lambda self: setattr(self, "ncim_mapping", mapping()))
    monkeypatch.setattr(NCItClient, "check_ncit_for_updated_mappings", lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, "get_run_logger", lambda: logging.getLogger(__name__))
    original = NCItClient.check_synonyms_against_mdb
    def check(self, cdes, source_pvs_by_cde):
        assert set(source_pvs_by_cde) == {("2690166", "2")}
        return original(self, cdes, source_pvs_by_cde)
    monkeypatch.setattr(NCItClient, "check_synonyms_against_mdb", check)
    cdes = [dict(CDECode=code, CDEVersion="2", CDEFullName="Relationship",
                 CDEOrigin="caDSR", permissibleValues=copy.deepcopy(source[:1]))
            for code in ("2690165", "2690166")]
    result = pipeline.update_mdb_cdes_from_term_sources.fn(cdes)
    assert len(result["annotations"]) == 2
    assert {a["annotation"]["attrs"]["origin_id"] for a in result["annotations"]} == {"2690166"}


@pytest.mark.parametrize("other_version", [False, True])
def test_missing_exact_version_source_is_not_refetched(monkeypatch, other_version):
    def forbidden(*args, **kwargs):
        raise AssertionError("Missing source must not trigger another request")
    monkeypatch.setattr(CADSRClient, "fetch_cde_valueset", forbidden)
    client = NCItClient.__new__(NCItClient)
    client.ncim_mapping = mapping()
    cde = dict(CDECode="2690165", CDEVersion="2", CDEFullName="Relationship",
               CDEOrigin="caDSR", permissibleValues=prepare())
    available = {("2690165", "1"): prepare()} if other_version else {}
    assert client.check_synonyms_against_mdb([cde], available) == []
