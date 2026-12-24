"""Cypher generation for bento-meta Models."""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING

from bento_mdb.model_cdes import get_edp_enum_term
from bento_meta.model import Model, make_nanoid
from bento_meta.objects import Concept, Tag
from bento_meta.objects import Model as ModelEnt

from liquichange.changelog import Changelog, Changeset, CypherChange, Rollback
from minicypher.clauses import Create, DetachDelete, Match

from bento_mdb.cypher_utils import (
    Statement,
    create_entity_cypher_stmt,
    create_relationship_cypher_stmt,
    cypherize_entity,
    deprecate_old_model_nodes_cypher_stmt,
    get_concept_identity_hash,
    get_term_set_hash,
    get_value_set_composition_recipe,
    get_value_set_union_operands,
    set_value_set_composition_recipe_cypher,
    union_edp_value_set_cypher,
    validate_edp_value_set_operand_cypher,
)

if TYPE_CHECKING:
    from bento_meta.entity import Entity

logger = logging.getLogger(__name__)


def _cypher_string_literal(value: str) -> str:
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def add_version_to_model_ents(model: Model) -> None:
    """Set model version for entities in model."""
    for node in model.nodes.values():
        if node.version:
            continue
        node.version = model.version
    for edge in model.edges.values():
        if edge.version:
            continue
        edge.version = model.version
    for prop in model.props.values():
        if prop.version:
            continue
        prop.version = model.version


def separate_shared_props(model: Model) -> None:
    """
    Duplicate properties shared by > 1 entity with new nanoid.

    This ensures each entity has its own copy.
    """
    initial_props = set()

    for key, prop in model.props.items():
        if prop in initial_props:
            new_prop = prop.dup()
            if new_prop.nanoid:
                new_prop.nanoid = make_nanoid()
            if prop._commit:  # noqa: SLF001
                new_prop._commit = prop._commit  # noqa: SLF001
            if prop.value_set:
                new_prop.value_set = prop.value_set.dup()

            # bento-meta keys node properties as (node, prop) and relationship
            # properties as (relationship, src, dst, prop). Use that key to
            # replace the shared property on the exact node or relationship.
            if len(key) == 2 and key[0] in model.nodes:
                owner = model.nodes[key[0]]
                prop_handle = key[1]
            elif len(key) == 4 and key[:3] in model.edges:
                owner = model.edges[key[:3]]
                prop_handle = key[3]
            else:
                msg = f"Property owner not found for key: {key}"
                raise ValueError(msg)

            owner.props[prop_handle] = new_prop
            model.props[key] = new_prop
        else:
            initial_props.add(prop)


class ModelToChangelogConverter:
    """Class to convert bento-meta model object to a liquibase changelog."""

    def __init__(
        self,
        model: Model,
        *,
        add_rollback: bool = True,
        terms_only: bool = False,
        _commit: str | None = None,
        full_name: str | None = None,
    ) -> None:
        """Initialize converter and structures to hold cypher stmts & added entities."""
        self.add_rollback = add_rollback
        self.terms_only = terms_only
        self._commit = _commit
        self.full_name = full_name.strip() if full_name else None
        self.value_sets_by_term_key = {}
        self.model = model
        self.cypher_stmts: dict[str, dict[str, list[Statement]]] = {
            "add_ents": {"statements": [], "rollbacks": []},
            "add_rels": {"statements": [], "rollbacks": []},
        }
        self.added_entities = []

    def add_statement(
        self,
        stmt_type: str,
        stmt: Statement,
        rollback: Statement,
    ) -> None:
        """Add cypher statement and its rollback to self.cypher_stmts."""
        self.cypher_stmts[stmt_type]["statements"].append(stmt)
        self.cypher_stmts[stmt_type]["rollbacks"].append(rollback)

    def generate_cypher_to_add_entity(
        self,
        entity: Entity,
    ) -> None:
        """Generate cypher statement to create or merge Entity."""
        stmt_type = "add_ents"
        if entity in self.added_entities:
            msg = f"Entity with attrs: {entity.get_attr_dict()} already added."
            logger.info(msg)
            return
        stmt, rollback = create_entity_cypher_stmt(entity)
        self.add_statement(stmt_type, stmt, rollback)
        self.added_entities.append(entity)

    def generate_cypher_to_add_relationship(
        self,
        src: Entity,
        rel: str,
        dst: Entity,
    ) -> None:
        """Generate cypher statement to create relationship from src to dst entity."""
        stmt_type = "add_rels"
        stmt, rollback = create_relationship_cypher_stmt(src, rel, dst)
        self.add_statement(stmt_type, stmt, rollback)

    def process_tags(
        self,
        entity: Entity,
        *,
        excluded_keys: set[str] | None = None,
    ) -> None:
        """Generate Cypher statements for an entity's tag attributes."""
        if not entity.tags:
            return

        excluded_keys = excluded_keys or set()

        for tag_key, tag in entity.tags.items():
            if tag_key in excluded_keys:
                continue

            if not tag.nanoid:
                tag.nanoid = make_nanoid()
            if not tag._parent:  # noqa: SLF001
                tag._parent = entity  # noqa: SLF001

            self.generate_cypher_to_add_entity(tag)
            self.generate_cypher_to_add_relationship(
                entity,
                "has_tag",
                tag,
            )

    def generate_cypher_to_merge_mapping_source_tag(
        self,
        concept_hash: str,
        mapping_source: str,
    ) -> None:
        """
        Ensure a concept has one mapping-source tag.

        The tag is scoped to the matched concept. It is not shared globally
        between unrelated concepts.
        """
        concept_hash_literal = _cypher_string_literal(concept_hash)
        mapping_source_literal = _cypher_string_literal(mapping_source)

        statement = Statement(
            f"""
            MATCH (concept:concept {{
            concept_hash: {concept_hash_literal}
            }})
            MERGE (concept)-[:has_tag]->(:tag {{
            key: "mapping_source",
            value: {mapping_source_literal}
            }})
            """.strip(),
        )

        self.add_statement(
            "add_rels",
            statement,
            Statement("empty"),
        )

    def process_origin(self, entity: Entity) -> None:
        """Generate cypher statements to create/merge an entity's origin attribute."""
        if not entity.origin:
            return
        self.generate_cypher_to_add_entity(entity.origin)
        self.generate_cypher_to_add_relationship(entity, "has_origin", entity.origin)
        self.process_tags(entity.origin)

    def process_terms(self, entity: Entity) -> None:
        """Generate cypher statements to create/merge an entity's term attributes."""
        if not entity.terms:
            return
        for term in entity.terms.values():
            self.generate_cypher_to_add_entity(term)
            if isinstance(entity, Concept):
                self.generate_cypher_to_add_relationship(term, "represents", entity)
            else:
                self.generate_cypher_to_add_relationship(entity, "has_term", term)
            self.process_tags(term)
            self.process_origin(term)
            self.process_concept(term)

    def process_concept(self, entity: Entity) -> None:
        """
        Reuse model annotation concepts by mapping source and exact term set.

        This allows new versions of the same model to point to an existing
        annotation concept while preserving separate concepts for separate
        mapping sources.
        """
        if not entity.concept:
            return

        if not entity.concept.tags.get("mapping_source"):
            entity.concept.tags["mapping_source"] = Tag(
                {
                    "key": "mapping_source",
                    "value": self.model.handle,
                },
            )

        concept_hash = get_concept_identity_hash(entity.concept)
        if not concept_hash:
            msg = (
                "Cannot create a stable model annotation concept without both "
                "a mapping source and at least one term."
            )
            raise ValueError(msg)

        mapping_source_tag = entity.concept.tags["mapping_source"]
        mapping_source = str(mapping_source_tag.value)

        self.generate_cypher_to_add_entity(entity.concept)
        self.generate_cypher_to_add_relationship(
            entity,
            "has_concept",
            entity.concept,
        )
        self.generate_cypher_to_merge_mapping_source_tag(
            concept_hash,
            mapping_source,
        )
        self.process_tags(
            entity.concept,
            excluded_keys={"mapping_source"},
        )
        self.process_terms(entity.concept)

    def generate_cypher_to_link_edp_value_set(self, entity: Entity) -> None:
        """Link a model property to an existing EDP value set, or return a warning."""
        edp_term = get_edp_enum_term(entity)
        if not edp_term:
            return

        prop_attrs = entity.get_attr_dict()
        parent_handle = getattr(entity, "_parent_handle", None)
        if not parent_handle:
            msg = f"EDP property is missing its parent handle: {prop_attrs}"
            raise ValueError(msg)

        prop_filters = [
            f"handle: {_cypher_string_literal(prop_attrs['handle'])}",
            f"model: {_cypher_string_literal(prop_attrs['model'])}",
        ]
        owner_filters = [
            f"handle: {_cypher_string_literal(parent_handle)}",
            f"model: {_cypher_string_literal(prop_attrs['model'])}",
        ]

        if prop_attrs.get("version"):
            version_literal = _cypher_string_literal(prop_attrs["version"])
            prop_filters.append(f"version: {version_literal}")
            owner_filters.append(f"version: {version_literal}")

        edp_filters = [
            f"edp.origin_name = {_cypher_string_literal(edp_term.origin_name)}",
            f"edp.origin_id = {_cypher_string_literal(edp_term.origin_id)}",
        ]
        edp_filters.append(
            "coalesce(edp.origin_version, '') = "
            + _cypher_string_literal(
                getattr(edp_term, "origin_version", None) or "",
            ),
        )

        edp_identity = "/".join(
            [
                str(edp_term.origin_name or ""),
                str(edp_term.origin_id or ""),
                str(edp_term.origin_version or ""),
            ],
        )
        property_path = "/".join(
            [
                str(prop_attrs["model"]),
                str(parent_handle),
                str(prop_attrs["handle"]),
            ],
        )
        warning = (
            f"EDP {edp_identity} referenced by {property_path} is not registered "
            "in MDB. The property may be created without an EDP value-set link."
        )

        stmt = (
            f"MATCH (owner {{{', '.join(owner_filters)}}})"
            f"-[:has_property]->(prop:property {{{', '.join(prop_filters)}}}) "
            f"OPTIONAL MATCH (edp:term) "
            f"WHERE {' AND '.join(edp_filters)} "
            f"OPTIONAL MATCH (edp)-[:specifies_value_set]"
            f"->(candidate_vs:value_set) "
            f"WITH prop, head(collect(candidate_vs)) AS vs "
            f"FOREACH (_ IN CASE WHEN vs IS NULL THEN [] ELSE [1] END | "
            f"MERGE (prop)-[:has_value_set]->(vs)) "
            f"RETURN CASE WHEN vs IS NULL "
            f"THEN {_cypher_string_literal(warning)} "
            f"ELSE null END AS warning"
        )

        rollback = (
            f"MATCH (owner {{{', '.join(owner_filters)}}})"
            f"-[:has_property]->(prop:property {{{', '.join(prop_filters)}}})"
            f"-[r:has_value_set]->(vs:value_set)"
            f"<-[:specifies_value_set]-(edp:term) "
            f"WHERE {' AND '.join(edp_filters)} "
            f"DELETE r"
        )

        self.add_statement("add_rels", stmt, rollback)

    def get_value_set_term_key(self, value_set: Entity) -> str | None:
        """Return the persisted membership identity for a local enum value set."""
        return get_term_set_hash(value_set.terms.values())

    def set_value_set_commit(self, value_set: Entity) -> None:
        """Replace a missing or dummy commit with the changelog commit."""
        if self._commit and (
            not value_set._commit  # noqa: SLF001
            or value_set._commit == "dummy"  # noqa: SLF001
        ):
            value_set._commit = self._commit  # noqa: SLF001

    def process_composed_value_set(
        self,
        entity: Entity,
        composition,
    ) -> None:
        """Materialize a composed value set for a model property."""
        operands = get_value_set_union_operands(composition)
        recipe = get_value_set_composition_recipe(operands)
        source_edps = []
        literal_terms = []

        for operand in operands:
            source_edps.extend(operand.edp_terms.values())
            literal_terms.extend(operand.terms.values())

        target_value_set = entity.value_set

        self.set_value_set_commit(target_value_set)
        if not target_value_set.nanoid:
            target_value_set.nanoid = make_nanoid()

        # Validate all referenced EDPs before creating the target.
        for edp_term in source_edps:
            self.add_statement(
                "add_ents",
                Statement(
                    validate_edp_value_set_operand_cypher(
                        edp_term,
                    ),
                ),
                Statement("empty"),
            )

        self.generate_cypher_to_add_entity(target_value_set)
        self.generate_cypher_to_add_relationship(
            entity,
            "has_value_set",
            target_value_set,
        )
        self.process_tags(target_value_set)
        self.process_origin(target_value_set)

        target_match = (
            "MATCH (target_vs:value_set {nanoid: "
            f"{_cypher_string_literal(target_value_set.nanoid)})"
        )
        self.add_statement(
            "add_ents",
            Statement(
                set_value_set_composition_recipe_cypher(
                    target_match,
                    recipe,
                ),
            ),
            Statement("empty"),
        )

        for term in literal_terms:
            self.generate_cypher_to_add_entity(term)
            self.generate_cypher_to_add_relationship(
                target_value_set,
                "has_term",
                term,
            )
            self.process_tags(term)
            self.process_origin(term)
            self.process_concept(term)

        for edp_term in source_edps:
            self.add_statement(
                "add_rels",
                Statement(
                    union_edp_value_set_cypher(
                        target_match,
                        edp_term,
                    ),
                ),
                Statement("empty"),
            )

    def process_value_set(self, entity: Entity) -> None:
        """Generate cypher statements to merge an entity's value_set attribute."""
        if not entity.value_set:
            return

        composition = getattr(
            entity.value_set,
            "composition",
            None,
        )
        if composition is not None:
            self.process_composed_value_set(entity, composition)
            return

        if get_edp_enum_term(entity):
            self.generate_cypher_to_link_edp_value_set(entity)
            return

        term_key = self.get_value_set_term_key(entity.value_set)
        canonical_value_set = (
            self.value_sets_by_term_key.get(term_key) if term_key else None
        )

        if canonical_value_set:
            self.generate_cypher_to_add_relationship(
                entity,
                "has_value_set",
                canonical_value_set,
            )
            return

        self.set_value_set_commit(entity.value_set)

        if not entity.value_set.nanoid:
            entity.value_set.nanoid = make_nanoid()

        if term_key:
            self.value_sets_by_term_key[term_key] = entity.value_set

        self.generate_cypher_to_add_entity(entity.value_set)
        self.generate_cypher_to_add_relationship(
            entity,
            "has_value_set",
            entity.value_set,
        )
        self.process_tags(entity.value_set)
        self.process_origin(entity.value_set)
        self.process_terms(entity.value_set)

    def process_props(self, entity: Entity) -> None:
        """Generate cypher statements to create/merge an entity's props attribute."""
        if not entity.props:
            return
        for prop in entity.props.values():
            if not prop.nanoid:
                prop.nanoid = make_nanoid()
            if not prop._parent_handle:  # noqa: SLF001
                prop._parent_handle = entity.handle  # noqa: SLF001
            self.generate_cypher_to_add_entity(prop)
            self.generate_cypher_to_add_relationship(entity, "has_property", prop)
            self.process_tags(prop)
            self.process_concept(prop)
            self.process_value_set(prop)

    def process_model_nodes(self) -> None:
        """Generate cypher statements to create/merge an model's nodes."""
        for node in self.model.nodes.values():
            self.generate_cypher_to_add_entity(node)
            self.process_tags(node)
            self.process_concept(node)
            self.process_props(node)

    def process_model_edges(self) -> None:
        """Generate cypher statements to create/merge an model's edges."""
        for edge in self.model.edges.values():
            if not edge.nanoid:
                edge.nanoid = make_nanoid()
            self.generate_cypher_to_add_entity(edge)
            self.generate_cypher_to_add_relationship(edge, "has_src", edge.src)
            self.generate_cypher_to_add_relationship(edge, "has_dst", edge.dst)
            self.process_tags(edge)
            self.process_concept(edge)
            self.process_props(edge)

    def process_terms_model(self) -> None:
        """
        Generate cypher statements to create/merge a model's terms.

        Used for large term sets w/o model structure.
        Does not process placeholder node/relationship/props.
        """
        logger.info("Processing terms-only model.")
        prop_terms = [p.terms for p in self.model.props.values()]
        flat_prop_terms = [v for d in prop_terms for v in d.values()]
        for term in flat_prop_terms + list(self.model.terms.values()):
            self.generate_cypher_to_add_entity(term)
            self.process_tags(term)
            self.process_origin(term)
            self.process_concept(term)

    def set_model_version(
        self,
        *,
        latest_version: bool = False,
    ) -> None:
        """Create model node and set model version for other entities."""
        model_ent = ModelEnt(
            {
                "is_latest_version": latest_version,
                "repository": self.model.uri,
                "handle": self.model.handle,
                "version": self.model.version,
                "name": self.model.handle,
            },
        )
        if latest_version:
            stmt, rollback = deprecate_old_model_nodes_cypher_stmt(
                str(model_ent.handle),
            )
            self.add_statement("add_ents", stmt, rollback)
        if self.full_name is None:
            self.generate_cypher_to_add_entity(model_ent)
        else:
            # bento-meta Model has no full_name attribute. Set display metadata
            # on the created node without adding it to model identity.
            node = cypherize_entity(model_ent)
            variable = node.plain_var().pattern().strip("()")
            self.add_statement(
                "add_ents",
                Statement(f"{Create(node)} SET {variable}.full_name = "
                          f"{json.dumps(self.full_name, ensure_ascii=False)}"),
                Statement(Match(node), DetachDelete(node.plain_var())),
            )
            self.added_entities.append(model_ent)
        if model_ent.version is not None:
            add_version_to_model_ents(self.model)

    def convert_model_to_changelog(
        self,
        author: str,
        model_version: str | None = None,
        *,
        latest_version: bool = False,
    ) -> Changelog:
        """
        Convert a bento meta model to a Liquibase Changelog.

        Parameters:
        model (Model): The bento meta model to convert
        author (str): The author for the changesets

        Returns:
        Changelog: The generated Liquibase Changelog

        Functionality:
        - Generates Cypher statements to add entities and relationships from the model
        - Appends Changesets with the Cypher statements to a Changelog
        - Returns the completed Changelog
        """
        # if property shared by multiple nodes/edges,
        separate_shared_props(self.model)

        # create model node and add model version to other entities
        if model_version is not None:
            self.model.version = model_version
        self.set_model_version(latest_version=latest_version)

        if not self.terms_only:
            self.process_model_nodes()
            self.process_model_edges()
        else:
            self.process_terms_model()

        changeset_id = 1
        changelog = Changelog()

        for stmts in self.cypher_stmts.values():
            for stmt, rollback in zip(stmts["statements"], stmts["rollbacks"]):
                changeset = Changeset(
                    id=str(changeset_id),
                    author=author,
                    change_type=CypherChange(text=str(stmt)),
                )
                if self.add_rollback:
                    changeset.set_rollback(Rollback(text=str(rollback)))
                changelog.add_changeset(changeset)
                changeset_id += 1

        return changelog
