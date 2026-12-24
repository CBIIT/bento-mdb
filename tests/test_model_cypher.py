"""Tests for model changelog generation script."""

from pathlib import Path

from bento_meta.cmp_objects import (
    CompositionOp,
    VSComposition,
    VSCompositionStep,
)

from bento_mdf.mdf import MDF, MDFReader
from bento_meta.model import Model
from bento_meta.objects import Node, Property, Tag, Term, ValueSet

from bento_mdb.model_cypher import ModelToChangelogConverter
from tests.test_utils import assert_equal, remove_nanoids_from_str

CURRENT_DIRECTORY = Path(__file__).resolve().parent
TEST_MODEL_MDF = Path(CURRENT_DIRECTORY, "samples", "test_mdf.yml")
TEST_MODEL_MDF_TERMS = Path(CURRENT_DIRECTORY, "samples", "test_mdf_terms.yml")
TEST_MODEL_MDF_SHARED_REL_PROPS = Path(
    CURRENT_DIRECTORY,
    "samples",
    "test_mdf_shared_relationship_props.yml",
)
TEST_MODEL_MDF_USENULLCDE = Path(
    CURRENT_DIRECTORY, "samples", "test_mdf_useNullCDE_simple.yml"
)
TEST_CHANGELOG_CONFIG = Path(CURRENT_DIRECTORY, "samples", "test_changelog.ini")
TEST_MODEL_EDP = Path(CURRENT_DIRECTORY, "samples", "test_model_edp.yml")
TEST_MODEL_EDP_PROPS = Path(CURRENT_DIRECTORY, "samples", "test_mdf_edp.yml")
AUTHOR = "Tolkien"
MODEL_HDL = "TEST"
_COMMIT = "_COMMIT_123"


class TestMakeModelChangelog:
    """Tests for model changelog generation script."""

    def test_full_name_is_metadata_not_identity(self) -> None:
        model = Model(handle="PSDC", version="1.0")
        converter = ModelToChangelogConverter(
            model=model, full_name='Population "Sciences" Data Commons',
        )
        changelog = converter.convert_model_to_changelog(author=AUTHOR)
        query = changelog.subelements[0].change_type.text
        assert "name:'PSDC'" in query and "version:'1.0'" in query
        assert '.full_name = "Population \\"Sciences\\" Data Commons"' in query
        assert "full_name" not in str(converter.cypher_stmts["add_ents"]["rollbacks"][0])

    def test_make_model_changelog_length(self) -> None:
        """Test for length of changelog generated from model MDF."""
        mdf = MDF(TEST_MODEL_MDF, handle=MODEL_HDL, _commit=_COMMIT, raise_error=True)
        converter = ModelToChangelogConverter(model=mdf.model, add_rollback=False)
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
        )
        actual = len(changelog.subelements)
        expected = 47
        assert_equal(actual, expected)

    def test_make_model_changelog_shared_props(self) -> None:
        """Test for multiple nodes share property with the same handle."""
        model = Model(handle=MODEL_HDL)
        node_1 = Node({"handle": "cell_line", "model": MODEL_HDL})
        node_2 = Node({"handle": "clinical_measure_file", "model": MODEL_HDL})
        prop_1 = Property(
            {
                "handle": "id",
                "model": "TEST",
                "value_domain": "string",
                "desc": "desc of id",
            },
        )
        node_1.props = {prop_1.handle: prop_1}
        node_2.props = {prop_1.handle: prop_1}
        model.nodes = {node_1.handle: node_1, node_2.handle: node_2}
        model.props = {
            (node_1.handle, prop_1.handle): prop_1,
            (node_2.handle, prop_1.handle): prop_1,
        }
        converter = ModelToChangelogConverter(model=model, add_rollback=False)
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
        )
        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]
        expected = [
            "CREATE (n0:model {handle:'TEST',name:'TEST',is_latest_version:False})",
            "CREATE (n0:node {handle:'cell_line',model:'TEST'})",
            "CREATE (n0:property "
            "{handle:'id',model:'TEST',nanoid:'',value_domain:'string',desc:'desc of "
            "id'})",
            "CREATE (n0:node {handle:'clinical_measure_file',model:'TEST'})",
            "CREATE (n0:property "
            "{handle:'id',model:'TEST',nanoid:'',value_domain:'string',desc:'desc of "
            "id'})",
            "MATCH (n0:node {handle:'cell_line',model:'TEST'}), (n1:property "
            "{handle:'id',model:'TEST',nanoid:'',value_domain:'string',desc:'desc of "
            "id'}) MERGE (n0)-[r0:has_property]->(n1)",
            "MATCH (n0:node {handle:'clinical_measure_file',model:'TEST'}), "
            "(n1:property {handle:'id',model:'TEST',nanoid:'',value_domain:'string',"
            "desc:'desc of id'}) MERGE (n0)-[r0:has_property]->(n1)",
        ]
        assert_equal(actual, expected)

    def test_duplicate_model_value_sets_are_reused(self) -> None:
        """Properties with identical enum term sets should reuse one value set."""
        mdf = MDF(
            TEST_MODEL_MDF_TERMS,
            handle=MODEL_HDL,
            _commit=_COMMIT,
            raise_error=True,
        )
        converter = ModelToChangelogConverter(
            model=mdf.model,
            add_rollback=False,
            _commit=_COMMIT,
        )
        changelog = converter.convert_model_to_changelog(author=AUTHOR)

        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]

        value_set_creates = [
            stmt for stmt in actual if stmt.startswith("MERGE (n0:value_set")
        ]
        value_set_links = [
            stmt for stmt in actual if "MERGE (n0)-[r0:has_value_set]->(n1)" in stmt
        ]
        value_set_term_links = [
            stmt for stmt in actual if "MERGE (n0)-[r0:has_term]->(n1)" in stmt
        ]

        assert len(value_set_creates) == 1
        assert len(value_set_links) == 2
        assert len(value_set_term_links) == 3
        assert "set_hash:" in value_set_creates[0]
        assert "ON CREATE SET" in value_set_creates[0]
        assert "_commit" in value_set_creates[0]
        assert _COMMIT in value_set_creates[0]
        assert "dummy" not in value_set_creates[0]

    def test_shared_relationship_props(self) -> None:
        """Test that relationships with multiple ends get separate properties."""
        mdf = MDF(
            TEST_MODEL_MDF_SHARED_REL_PROPS,
            handle=MODEL_HDL,
            _commit=_COMMIT,
            raise_error=True,
        )
        model = mdf.model
        sample_edge = model.edges[("of_case", "sample", "case")]
        diagnosis_edge = model.edges[("of_case", "diagnosis", "case")]
        prop_handle = "days_to_sample"
        assert sample_edge.props[prop_handle] is diagnosis_edge.props[prop_handle]

        converter = ModelToChangelogConverter(model=model, add_rollback=False)
        converter.convert_model_to_changelog(author=AUTHOR)

        sample_prop = sample_edge.props[prop_handle]
        diagnosis_prop = diagnosis_edge.props[prop_handle]
        assert sample_prop is not diagnosis_prop
        assert model.props[(*sample_edge.triplet, prop_handle)] is sample_prop
        assert model.props[(*diagnosis_edge.triplet, prop_handle)] is diagnosis_prop

    def test_shared_props_with_value_set(self) -> None:
        """Shared properties should reuse concepts and local enum value sets."""
        mdf = MDF(
            TEST_MODEL_MDF_TERMS,
            handle=MODEL_HDL,
            _commit=_COMMIT,
            raise_error=True,
        )
        converter = ModelToChangelogConverter(
            model=mdf.model,
            add_rollback=False,
            _commit=_COMMIT,
        )
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
        )
        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]

        model_creates = [stmt for stmt in actual if stmt.startswith("CREATE (n0:model")]
        node_creates = [stmt for stmt in actual if stmt.startswith("CREATE (n0:node")]
        property_creates = [
            stmt for stmt in actual if stmt.startswith("CREATE (n0:property")
        ]
        concept_merges = [
            stmt for stmt in actual if stmt.startswith("MERGE (n0:concept")
        ]
        value_set_merges = [
            stmt for stmt in actual if stmt.startswith("MERGE (n0:value_set")
        ]
        has_property_links = [stmt for stmt in actual if ":has_property" in stmt]
        has_concept_links = [stmt for stmt in actual if ":has_concept" in stmt]
        has_value_set_links = [stmt for stmt in actual if ":has_value_set" in stmt]
        value_set_term_links = [stmt for stmt in actual if ":has_term" in stmt]

        assert len(model_creates) == 1
        assert len(node_creates) == 2
        assert len(property_creates) == 2

        # Both properties have the same source and annotation terms.
        assert len(concept_merges) == 1
        assert "concept_hash:" in concept_merges[0]
        assert (
            "nanoid:"
            not in concept_merges[0].split(
                "ON CREATE SET",
                maxsplit=1,
            )[0]
        )

        # Both properties have the same local enum membership.
        assert len(value_set_merges) == 1
        assert "set_hash:" in value_set_merges[0]
        assert (
            "nanoid:"
            not in value_set_merges[0].split(
                "ON CREATE SET",
                maxsplit=1,
            )[0]
        )

        assert len(has_property_links) == 2
        assert len(has_concept_links) == 2
        assert len(has_value_set_links) == 2
        assert len(value_set_term_links) == 3

    def test_use_null_cde_tag(self) -> None:
        """Test for useNullCDE tag creation and property tag relationship."""
        mdf = MDF(
            TEST_MODEL_MDF_USENULLCDE,
            handle="TEST_NULLCDE",
            _commit=_COMMIT,
            raise_error=True,
        )
        converter = ModelToChangelogConverter(model=mdf.model, add_rollback=False)
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
        )
        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]

        # Verify model is created with correct handle and version
        model_stmts = [s for s in actual if s.startswith("CREATE (n0:model")]
        assert len(model_stmts) == 1, "Model should be created"
        expected_model = "CREATE (n0:model {handle:'TEST_NULLCDE',name:'TEST_NULLCDE',version:'1.0.0',is_latest_version:False})"
        assert expected_model in actual, (
            f"Model should have correct handle 'TEST_NULLCDE' and version '1.0.0', got: {model_stmts[0]}"
        )

        # Verify node is created with correct handle
        node_stmts = [s for s in actual if s.startswith("CREATE (n0:node")]
        assert len(node_stmts) == 1, "Node should be created"
        assert "handle:'clinical_measure'" in node_stmts[0], (
            "Node handle should be 'clinical_measure'"
        )
        assert "version:'1.0.0'" in node_stmts[0], "Node should have version '1.0.0'"

        # Verify property is created with correct handle
        prop_stmts = [s for s in actual if s.startswith("CREATE (n0:property")]
        assert len(prop_stmts) == 2, "Two properties should be created"
        assert any("handle:'imaging_software'" in s for s in prop_stmts), (
            "Property handle should be 'imaging_software'"
        )
        assert any("handle:'second-imaging_software'" in s for s in prop_stmts), (
            "Property handle should be 'second-imaging_software'"
        )
        assert all("version:'1.0.0'" in s for s in prop_stmts), (
            "Both properties should have version '1.0.0'"
        )

        # Verify useNullCDE tag is created with correct handle and value
        use_null_cde_creates = [
            s for s in actual if "useNullCDE" in s and "CREATE" in s
        ]
        assert len(use_null_cde_creates) > 0, "useNullCDE tag should be created"
        # Both True and true are acceptable (boolean representations)
        tag_values = [s for s in use_null_cde_creates if "key:'useNullCDE'" in s]
        assert len(tag_values) >= 1, (
            f"At least one useNullCDE tag should be created, got: {use_null_cde_creates}"
        )

        # Verify that properties and tags are connected
        use_null_cde_relations = [
            s for s in actual if "useNullCDE" in s and "MERGE" in s and "has_tag" in s
        ]
        assert len(use_null_cde_relations) >= 2, (
            "Both properties should be connected to useNullCDE tag with has_tag relationship"
        )

    def test_property_with_use_null_cde_tag_manual(self) -> None:
        """Test manual creation of property with useNullCDE tag."""
        model = Model(handle=MODEL_HDL)
        node = Node({"handle": "test_entity", "model": MODEL_HDL, "version": "1.0"})

        # Create property with useNullCDE tag
        prop = Property(
            {
                "handle": "status",
                "model": MODEL_HDL,
                "value_domain": "string",
                "version": "1.0",
                "_commit": _COMMIT,
            }
        )

        # Add useNullCDE tag
        prop.tags["useNullCDE"] = Tag(
            {
                "key": "useNullCDE",
                "value": "Yes",
                "_commit": _COMMIT,
            }
        )

        node.props = {prop.handle: prop}
        model.nodes = {node.handle: node}
        model.props = {(node.handle, prop.handle): prop}

        converter = ModelToChangelogConverter(model=model, add_rollback=False)
        changelog = converter.convert_model_to_changelog(author=AUTHOR)

        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]

        # Expected structure
        expected = [
            "CREATE (n0:model {handle:'TEST',name:'TEST',is_latest_version:False})",
            "CREATE (n0:node {handle:'test_entity',model:'TEST',version:'1.0'})",
            "CREATE (n0:property {handle:'status',model:'TEST',nanoid:'',version:'1.0',value_domain:'string',_commit:'_COMMIT_123'})",
            "CREATE (n0:tag {key:'useNullCDE',value:'Yes',nanoid:'',_commit:'_COMMIT_123'})",
            "MATCH (n0:node {handle:'test_entity',model:'TEST',version:'1.0'}), (n1:property {handle:'status',model:'TEST',nanoid:'',version:'1.0',value_domain:'string',_commit:'_COMMIT_123'}) MERGE (n0)-[r0:has_property]->(n1)",
            "MATCH (n0:property {handle:'status',model:'TEST',nanoid:'',version:'1.0',value_domain:'string',_commit:'_COMMIT_123'}), (n1:tag {key:'useNullCDE',value:'Yes',nanoid:'',_commit:'_COMMIT_123'}) MERGE (n0)-[r0:has_tag]->(n1)",
        ]

        assert_equal(actual, expected)

    def test_edp_enum_links_property_to_existing_edp_value_set(self) -> None:
        """EDP enum references should link the property to the EDP value set."""
        mdf = MDFReader(
            TEST_MODEL_EDP,
            TEST_MODEL_EDP_PROPS,
            ignore_enum_by_reference=True,
        )
        converter = ModelToChangelogConverter(model=mdf.model, add_rollback=False)
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
            model_version="1.2.3",
        )
        actual = [
            remove_nanoids_from_str(x.change_type.text) for x in changelog.subelements
        ]

        # check edp_links
        stmt = " ".join(actual)
        assert stmt.find("MATCH (edp)-[:specifies_value_set]->(candidate_vs:value_set)") >= 0
        assert stmt.find("MERGE (prop)-[:has_value_set]->(vs)") >= 0

        edp_link = list([l for l in actual if l.find("edp") >= 0])[0]
        assert 'handle: "program_name"' in edp_link
        assert 'model: "TEST"' in edp_link
        assert 'version: "1.2.3"' in edp_link
        assert 'edp.origin_name = "CRDC"' in edp_link
        assert 'edp.origin_id = "CRDC00005"' in edp_link
        assert "coalesce(edp.origin_version, '') = \"1\"" in edp_link

    def test_value_set_commit_replaces_dummy(self) -> None:
        value_set = ValueSet({"_commit": "dummy"})
        converter = ModelToChangelogConverter(
            model=Model(handle="TEST"),
            _commit="real-commit",
        )

        converter.set_value_set_commit(value_set)

        assert value_set._commit == "real-commit"  # noqa: SLF001

    def test_value_set_commit_replaces_missing(self) -> None:
        value_set = ValueSet()
        converter = ModelToChangelogConverter(
            model=Model(handle="TEST"),
            _commit="real-commit",
        )

        converter.set_value_set_commit(value_set)

        assert value_set._commit == "real-commit"  # noqa: SLF001

    def test_value_set_commit_preserves_real_commit(self) -> None:
        value_set = ValueSet({"_commit": "original-commit"})
        converter = ModelToChangelogConverter(
            model=Model(handle="TEST"),
            _commit="new-commit",
        )

        converter.set_value_set_commit(value_set)

        assert value_set._commit == "original-commit"  # noqa: SLF001

    def test_processes_model_value_set_composition(self) -> None:
        """Model compositions create and populate a property value set."""
        source_edp = Term(
            {
                "handle": "source_edp",
                "value": "Source EDP",
                "origin_name": "CRDC",
                "origin_id": "CRDC0001",
                "origin_version": "1",
            },
        )
        source_operand = ValueSet()
        source_operand.edp_terms[source_edp.handle] = source_edp

        explicit_term = Term({"handle": "other", "value": "Other"})
        explicit_operand = ValueSet()
        explicit_operand.terms[explicit_term.handle] = explicit_term

        prop = Property(
            {
                "handle": "combined",
                "model": "TEST",
                "value_domain": "value_set",
            },
        )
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

        converter = ModelToChangelogConverter(
            model=Model(handle="TEST"),
            add_rollback=False,
        )
        converter.process_value_set(prop)

        statements = [
            str(statement)
            for group in converter.cypher_stmts.values()
            for statement in group["statements"]
        ]
        text = " ".join(statements)

        assert ":has_value_set" in text
        assert "target_vs.composition" in text
        assert 'origin_id: "CRDC0001"' in text
        assert "MERGE (target_vs)-[:has_term]->(pv)" in text
        assert "Other" in text

    def test_mapping_source_tag_is_merged_onto_concept(self) -> None:
        concept_hash = "concept-hash"
        mapping_source = "TEST"

        converter = ModelToChangelogConverter(
            model=Model(handle="TEST"),
            _commit="real-commit",
        )

        converter.generate_cypher_to_merge_mapping_source_tag(
            concept_hash,
            mapping_source,
        )

        statements = converter.cypher_stmts["add_rels"]["statements"]
        assert len(statements) == 1

        text = str(statements[0])

        assert "MATCH (concept:concept {" in text
        assert 'concept_hash: "concept-hash"' in text
        assert "MERGE (concept)-[:has_tag]->(:tag {" in text
        assert 'key: "mapping_source"' in text
        assert 'value: "TEST"' in text
        assert "CREATE" not in text

    def test_model_changelog_preserves_apostrophe_escape(self) -> None:
        model = Model(handle="TEST")
        node = Node(
            {
                "handle": "children's_hospital",
                "model": "TEST",
            },
        )
        model.nodes[node.handle] = node

        converter = ModelToChangelogConverter(
            model=model,
            add_rollback=False,
        )
        changelog = converter.convert_model_to_changelog(
            author=AUTHOR,
        )

        statements = [
            changeset.change_type.text
            for changeset in changelog.subelements
            if changeset.change_type
        ]

        assert any(
            "children\\'s_hospital" in statement
            for statement in statements
        )
        assert not any(
            "handle:'children's_hospital'" in statement
            for statement in statements
        )
