"""Offline post-repair regressions. No Cypher is executed against a database.

The small graph evaluator follows the source-tag/shared-pair reuse rule.
The separate captured-data replay uses this same evaluator with the real repair
partitions. These tests do not claim to replace a Neo4j integration test.
"""
import copy
import logging
from collections import defaultdict

import pytest
from bento_meta.objects import Term

from bento_mdb import cde_cypher, cypher_utils
from bento_mdb.clients import CADSRClient, NCItClient
from bento_mdb.flows import update_terms as pipeline


class SynonymGraph:
    def __init__(self, terms=None, groups=None, sources=None, order=None):
        self.terms = copy.deepcopy(terms or {})
        self.groups = {g: set(ts) for g, ts in (groups or {}).items()}
        self.sources = {g: set(ss) for g, ss in (sources or {}).items()}
        self.order = dict(order or {})
        self.memberships = defaultdict(set)
        self.index = defaultdict(set)
        self.operations = []
        for tid, term in self.terms.items():
            self.index[self.key(term)].add(tid)
        for gid, tids in self.groups.items():
            for tid in tids:
                self.memberships[tid].add(gid)

    @staticmethod
    def key(props):
        return tuple(props.get(k) for k in ('origin_name', 'origin_id', 'value'))

    def match(self, term):
        props = cypher_utils.get_term_identity_props(term)
        return {tid for tid in self.index[self.key(props)]
                if all(self.terms[tid].get(k) == value for k, value in props.items())}

    def merge(self, term):
        hits = self.match(term)
        if hits:
            return hits
        tid = f'new-term-{len(self.terms)}'
        self.terms[tid] = cypher_utils.get_term_identity_props(term)
        self.index[self.key(self.terms[tid])].add(tid)
        return {tid}

    def link(self, left, right, source):
        # MATCH may return more than one legacy physical node per identity.
        for a in self.merge(left):
            for b in self.merge(right):
                if a == b:
                    continue
                candidates = {g for g in self.memberships[a] & self.memberships[b]
                              if source in self.sources[g]}
                if candidates:
                    gid = min(candidates, key=self.order.__getitem__)
                else:
                    gid = f'new-group-{len(self.groups)}'
                    self.groups[gid] = set()
                    self.sources[gid] = {source}
                    self.order[gid] = max(self.order.values(), default=0) + 1
                added = {a, b} - self.groups[gid]
                self.groups[gid].update((a, b))
                self.memberships[a].add(gid)
                self.memberships[b].add(gid)
                self.operations.append((a, b, source, gid, sorted(added)))

    def synonyms(self, pid):
        anchors = {t for g in self.memberships[pid] if 'caDSR' in self.sources[g]
                   for t in self.groups[g] if self.terms[t].get('origin_name') == 'NCIt'}
        return {t for a in anchors for g in self.memberships[a]
                if 'NCIm' in self.sources[g] for t in self.groups[g]
                if t != pid and self.terms[t]['value'] != self.terms[pid]['value']}

    def alternates(self, pid):
        return {t for g in self.memberships[pid] if 'alternate_name' in self.sources[g]
                for t in self.groups[g] if t != pid
                and self.terms[t].get('origin_name') == 'caDSR_alternates'}


def install_emitter_replay(monkeypatch, graph):
    original_link = cypher_utils.generate_cypher_to_link_term_synonyms
    original_entity = cde_cypher.create_entity_cypher_stmt

    def link(left, right, source, *args, **kwargs):
        statement = original_link(left, right, source, *args, **kwargs)
        query = str(statement)
        # Fail if the production reuse rule changes without updating this model.
        assert 'AND (right)-[:represents]->(candidate)' in query
        assert 'ORDER BY id(candidate)' in query
        assert 'head(collect(candidate)) AS existing' in query
        graph.link(left, right, source)
        return statement

    def entity(value):
        statement = original_entity(value)
        if isinstance(value, Term):
            graph.merge(value)
        return statement

    monkeypatch.setattr(cde_cypher, 'generate_cypher_to_link_term_synonyms', link)
    monkeypatch.setattr(cypher_utils, 'generate_cypher_to_link_term_synonyms', link)
    monkeypatch.setattr(cde_cypher, 'create_entity_cypher_stmt', entity)


def stored_cde(source, graph, code='12345', version='1', name='Regression'):
    values = []
    for pv in source:
        if pv is None:
            continue
        for pid in sorted(graph.match(Term(pv))):
            value = {k: pv.get(k) for k in ('value', 'origin_id', 'origin_name',
                                           'origin_version', 'origin_definition')}
            value['synonyms'] = [{k: graph.terms[t].get(k) for k in
                                  ('value', 'origin_id', 'origin_name', 'origin_version')}
                                 for t in sorted(graph.synonyms(pid))]
            value['alternates'] = [{'value': graph.terms[t]['value']}
                                   for t in sorted(graph.alternates(pid))]
            values.append(value)
    return dict(CDECode=code, CDEVersion=version, CDEFullName=name,
                CDEOrigin='caDSR', permissibleValues=values)


@pytest.fixture(autouse=True)
def no_external_io(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('This regression must not connect to any database or service')
    monkeypatch.setattr('requests.sessions.Session.request', forbidden)
    monkeypatch.setattr('neo4j.GraphDatabase.driver', forbidden)
    monkeypatch.setattr(CADSRClient, '_get_auth', forbidden)


@pytest.mark.parametrize('pair', [('Cell', 'C12508', 'Kilogram', 'C28252'),
                                   ('Male', 'C20197', 'Female', 'C16576')])
@pytest.mark.parametrize('new_pvs', [False, True])
def test_update_twice_keeps_repaired_meanings_separate(monkeypatch, pair, new_pvs):
    names = [(pair[0], pair[1]), (pair[2], pair[3])]
    raw = {'DataElement': {'publicId': '12345', 'version': '1', 'ValueDomain': {
        'PermissibleValues': [
            {'value': name, 'ValueMeaning': {'publicId': str(i), 'version': '1',
             'definition': name, 'Concepts': [{'evsSource': 'NCI_CONCEPT_CODE',
                 'conceptCode': code, 'longName': name, 'definition': name}]}}
            for i, (name, code) in enumerate(names, 1)] + [
            {'value': 'Composite', 'ValueMeaning': {'publicId': '3', 'version': '1',
             'definition': 'Composite', 'Concepts': [{'evsSource': 'NCI_CONCEPT_CODE',
                 'conceptCode': code, 'longName': name, 'definition': name}
                 for name, code in names]}}]}}}
    source = CADSRClient().get_valueset_from_json(raw)
    mapping = {code: [dict(value=name.lower(), origin_name='TEST', origin_id=code,
                           origin_version='1')] for name, code in names}
    graph = SynonymGraph()
    for pv in source:
        graph.merge(Term(pv))
        for syn in pv['synonyms']:
            graph.link(Term(pv), Term(syn), 'caDSR')
    monkeypatch.setattr(CADSRClient, 'fetch_cde_valueset', lambda *a, **kw: copy.deepcopy(source))
    monkeypatch.setattr(CADSRClient, 'fetch_cde_details', lambda *a, **kw: {})
    monkeypatch.setattr(NCItClient, '__init__', lambda self: setattr(self, 'ncim_mapping', mapping))
    monkeypatch.setattr(NCItClient, 'check_ncit_for_updated_mappings', lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, 'get_run_logger', lambda: logging.getLogger(__name__))
    install_emitter_replay(monkeypatch, graph)
    for round_no in range(2):
        stored = stored_cde(source, graph)
        if new_pvs and round_no == 0:
            stored['permissibleValues'] = []
        spec = pipeline.update_mdb_cdes_from_term_sources.fn([stored])
        if round_no == 1:
            assert spec['annotations'] == []
        for annotation in spec['annotations']:
            cde_cypher.convert_annotation_to_changesets(annotation, 1)
        for pv, (name, code) in zip(source[:2], names):
            pid = next(iter(graph.match(Term(pv))))
            assert {graph.terms[t]['value'] for t in graph.synonyms(pid)} == {name.lower()}
            assert all(graph.terms[t]['origin_id'] == code for t in graph.synonyms(pid))
        composite = next(iter(graph.match(Term(source[-1]))))
        assert graph.synonyms(composite) == set()


@pytest.mark.parametrize('right_has_existing_group', [False, True])
def test_new_synonym_does_not_inherit_remaining_group_pollution(monkeypatch, right_has_existing_group):
    cell = dict(value='Cell', origin_name='NCIt', origin_id='C12508')
    kilogram = dict(value='Kilogram', origin_name='NCIt', origin_id='C28252')
    source = [dict(value='Cells', origin_name='caDSR', origin_id='1', origin_version='1',
                   origin_definition='Cells', synonyms=[cell], alternates=[],
                   ncit_concept_codes=['C12508'])]
    synonym = dict(value='Cell structure', origin_name='TEST', origin_id='cell-atom',
                   origin_version='1')
    graph = SynonymGraph()
    graph.link(Term(source[0]), Term(cell), 'caDSR')
    # Represents a group intentionally left unresolved by a partial repair.
    graph.link(Term(cell), Term(kilogram), 'NCIm')
    if right_has_existing_group:
        other = dict(value='Other meaning', origin_name='NCIt', origin_id='other')
        graph.link(Term(synonym), Term(other), 'NCIm')
    existing_groups = copy.deepcopy(graph.groups)
    client = NCItClient.__new__(NCItClient)
    client.ncim_mapping = {'C12508': [synonym]}
    updates = client.check_synonyms_against_mdb(
        [stored_cde(source, graph)], {('12345', '1'): source},
    )
    assert updates and updates[0]['value_set'][0]['ncit_concept_codes'] == ['C12508']
    install_emitter_replay(monkeypatch, graph)
    for annotation in updates:
        cde_cypher.convert_annotation_to_changesets(annotation, 1)
    new_syn = next(iter(graph.match(Term(synonym))))
    kg = next(iter(graph.match(Term(kilogram))))
    assert not graph.memberships[new_syn] & graph.memberships[kg]
    assert all(graph.groups[g] == members for g, members in existing_groups.items())
    new_groups = set(graph.groups) - set(existing_groups)
    assert len(new_groups) == 1
    cell_id = next(iter(graph.match(Term(cell))))
    assert graph.groups[new_groups.pop()] == {cell_id, new_syn}


def test_shared_pair_is_reused_and_normal_synonyms_remain_visible(monkeypatch):
    terms = {
        'pv': dict(value='Cells', origin_name='caDSR', origin_id='1', origin_version='1'),
        'cell': dict(value='Cell', origin_name='NCIt', origin_id='C12508'),
        'old': dict(value='Cell structure', origin_name='TEST', origin_id='old'),
    }
    graph = SynonymGraph(
        terms, {'source': {'pv', 'cell'}, 'normal': {'cell', 'old'}},
        {'source': {'caDSR'}, 'normal': {'NCIm'}}, {'source': 1, 'normal': 2},
    )
    install_emitter_replay(monkeypatch, graph)
    cell = Term(terms['cell'])
    added = Term(dict(value='Cellular structure', origin_name='TEST', origin_id='new'))
    cde_cypher.generate_cypher_to_link_term_synonyms(cell, added, 'NCIm')
    after_first = copy.deepcopy(graph.groups)
    cde_cypher.generate_cypher_to_link_term_synonyms(cell, added, 'NCIm')
    cde_cypher.generate_cypher_to_link_term_synonyms(cell, Term(terms['old']), 'NCIm')
    assert graph.groups == after_first
    assert graph.groups['normal'] == {'cell', 'old'}
    assert {graph.terms[t]['value'] for t in graph.synonyms('pv')} == {
        'Cell', 'Cell structure', 'Cellular structure',
    }


class ExistingPollutionExposure(AssertionError):
    """A valid new PV still reads synonyms from an unrepaired anchor group."""


@pytest.mark.xfail(
    strict=True,
    raises=ExistingPollutionExposure,
    reason='Pair isolation does not hide existing pollution reachable from an NCIt anchor',
)
def test_new_pv_does_not_expose_unrepaired_anchor_synonyms(monkeypatch):
    cell = dict(value='Cell', origin_name='NCIt', origin_id='C12508')
    kilogram = dict(value='Kilogram', origin_name='NCIt', origin_id='C28252')
    graph = SynonymGraph()
    graph.link(Term(cell), Term(kilogram), 'NCIm')
    original_groups = copy.deepcopy(graph.groups)
    new_pv = dict(value='Cells', origin_name='caDSR', origin_id='new-vm',
                  origin_version='1', origin_definition='Cells',
                  ncit_concept_codes=['C12508'], synonyms=[cell], alternates=[])
    annotation = {'annotation': {'attrs': {'origin_id': '12345', 'origin_version': '1',
                                          'origin_name': 'caDSR', 'value': 'Regression'}},
                  'value_set': [new_pv]}
    install_emitter_replay(monkeypatch, graph)
    cde_cypher.convert_annotation_to_changesets(annotation, 1)
    assert all(graph.groups[g] == terms for g, terms in original_groups.items())
    pid = next(iter(graph.match(Term(new_pv))))
    if 'Kilogram' in {graph.terms[t]['value'] for t in graph.synonyms(pid)}:
        raise ExistingPollutionExposure('New Cells PV still exposes the old Kilogram synonym')
