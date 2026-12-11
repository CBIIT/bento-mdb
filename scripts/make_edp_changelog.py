"""Generate Liquibase changelog for EDP definitions."""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import click
from liquichange.changelog import Changelog, Changeset, CypherChange
from bento_mdb.cypher_utils import (
    DEFAULT_AUTHOR,
    DEFAULT_COMMIT,
    get_value_set_composition_recipe,
    get_value_set_union_operands,
    normalize_identity_text,
    normalize_optional_version,
    set_value_set_composition_recipe_cypher,
    union_edp_value_set_cypher,
    validate_edp_value_set_operand_cypher,
)
import yaml
from bento_mdf import MDF
from liquichange.changelog import Changelog, Changeset, CypherChange

from bento_mdb.cypher_utils import DEFAULT_AUTHOR, DEFAULT_COMMIT
from scripts.edp_packages import load_all_edp_packages

logger = logging.getLogger(__name__)

def _load_yaml(path: Path) -> dict:
    """Load a YAML file as a dictionary."""
    with Path(path).open(encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _to_snake_case(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")


def _escape(value: str) -> str:
    return value.replace("'", "\\'")


def _term_attrs(term) -> dict[str, str]:
    """Return normalized term attributes from a bento-meta Term."""
    attrs = term.get_attr_dict()
    return {
        "origin_name": normalize_identity_text(
            attrs.get("origin_name"),
        ),
        "origin_id": normalize_identity_text(
            attrs.get("origin_id"),
        ),
        "origin_version": normalize_optional_version(
            attrs.get("origin_version"),
        ),
        "value": normalize_identity_text(
            attrs.get("value"),
        ),
        "origin_definition": normalize_identity_text(
            attrs.get("origin_definition"),
        ),
    }

def generate_edp_changelog_from_root(
    edp_root: Path,
    author: str = DEFAULT_AUTHOR,
    _commit: str = DEFAULT_COMMIT,
    edp_config_file: Path | None = None,
) -> Changelog:
    parsed_packages = load_all_edp_packages(edp_root)

    definitions = [
        (
            parsed.property_handle,
            parsed.property_definition,
        )
        for parsed in parsed_packages
    ]

    definitions = _filter_edp_definitions_from_config(
        definitions,
        edp_config_file,
    )

    changelog = Changelog()
    next_id = 1

    for property_handle, prop in definitions:
        changesets = _generate_edp_changesets(
            property_handle,
            prop,
            author,
            _commit,
            next_id,
        )

        for changeset in changesets:
            changelog.add_changeset(changeset)

        next_id += len(changesets)

    if next_id == 1:
        logger.warning("No configured EDP definitions were selected.")

    return changelog

def _edp_definitions_from_files(
    edp_yaml_files: list[Path],
    terms_files: list[Path],
) -> list[tuple[str, object]]:
    """Load EDP definitions using bento-mdf."""
    mdf = MDF(
        *edp_yaml_files,
        *terms_files,
        handle="_EDP",
        raise_error=True,
    )
    edp_definitions = getattr(mdf.model, "edp_definitions", {})
    return list(edp_definitions.items())


def _get_edp_term(prop_handle: str, prop) -> object:
    """Return the single EDP term attached to an EDP property."""
    if not prop.concept or not prop.concept.terms:
        msg = f"EDP '{prop_handle}' must define a Term."
        raise ValueError(msg)

    if len(prop.concept.terms) > 1:
        logger.warning(
            "EDP '%s' has multiple Term entries. Using the first.",
            prop_handle,
        )

    return next(iter(prop.concept.terms.values()))


def _filter_edp_definitions_from_config(
    edp_definitions: list[tuple[str, object]],
    edp_config_file: Path | None,
) -> list[tuple[str, object]]:
    if not edp_config_file:
        return edp_definitions

    config = _load_yaml(edp_config_file)
    allowed = {
        (
            spec.get("property"),
            str(spec.get("latest_version")),
        )
        for spec in config.values()
        if spec.get("property") and spec.get("latest_version") is not None
    }

    filtered = []
    for prop_handle, prop in edp_definitions:
        edp_term = _get_edp_term(prop_handle, prop)
        version = str(getattr(edp_term, "origin_version", "") or "")
        if (prop_handle, version) in allowed:
            filtered.append((prop_handle, prop))

    return filtered


def _generate_edp_changesets(
    prop_handle: str,
    prop,
    author: str,
    _commit: str,
    start_id: int,
) -> list[Changeset]:
    """Generate idempotent changesets for one EDP definition."""
    edp_term = _get_edp_term(prop_handle, prop)
    edp = _term_attrs(edp_term)

    origin_name = edp["origin_name"]
    origin_id = edp["origin_id"]
    origin_version = edp["origin_version"]
    value = edp["value"]
    definition = edp["origin_definition"]

    if not origin_name or not origin_id:
        msg = (
            f"EDP '{prop_handle}' must define both origin_name "
            "and origin_id."
        )
        raise ValueError(msg)

    composition = getattr(
        getattr(prop, "value_set", None),
        "composition",
        None,
    )
    operands = (
        get_value_set_union_operands(composition)
        if composition is not None
        else []
    )

    handle = (
        _to_snake_case(value)
        if value
        else _to_snake_case(prop_handle)
    )

    changesets: list[Changeset] = []
    cs_id = start_id

    edp_match = (
        f"origin_name: '{_escape(origin_name)}', "
        f"origin_id: '{_escape(origin_id)}', "
        f"origin_version: '{_escape(origin_version)}'"
    )

    for operand in operands:
        for source_edp in operand.edp_terms.values():
            changesets.append(
                Changeset(
                    id=str(cs_id),
                    author=author,
                    change_type=CypherChange(
                        text=validate_edp_value_set_operand_cypher(
                            source_edp,
                        ),
                    ),
                ),
            )
            cs_id += 1

    edp_term_stmt = (
        f"MERGE (edp:term {{{edp_match}}}) "
        f"ON CREATE SET edp._commit = '{_escape(_commit)}' "
        f"SET edp.handle = '{_escape(handle)}', "
        f"edp.value = '{_escape(value)}', "
        f"edp.origin_definition = '{_escape(definition)}'"
    )
    changesets.append(
        Changeset(
            id=str(cs_id),
            author=author,
            change_type=CypherChange(text=edp_term_stmt),
        ),
    )
    cs_id += 1

    # Keep the legacy handle format for compatibility. The authoritative
    # ownership identity is the exact EDP term plus specifies_value_set.
    vs_handle = f"{origin_id}|{origin_version}"

    vs_stmt = (
        f"MATCH (edp:term {{{edp_match}}}) "
        "OPTIONAL MATCH "
        "(edp)-[:specifies_value_set]->(existing:value_set) "
        "WITH edp, existing "
        "ORDER BY id(existing) "
        "WITH edp, head(collect(existing)) AS existing "
        "FOREACH (_ IN CASE WHEN existing IS NULL THEN [1] ELSE [] END | "
        f"CREATE (created:value_set {{"
        f"handle: '{_escape(vs_handle)}', "
        f"_commit: '{_escape(_commit)}'"
        "}) "
        "CREATE (edp)-[:specifies_value_set]->(created)"
        ")"
    )
    changesets.append(
        Changeset(
            id=str(cs_id),
            author=author,
            change_type=CypherChange(text=vs_stmt),
        ),
    )
    cs_id += 1

    target_value_set_match = (
        f"MATCH (target_edp:term {{{edp_match}}})"
        "-[:specifies_value_set]->(target_candidate:value_set) "
        "WITH target_candidate "
        "ORDER BY id(target_candidate) "
        "WITH head(collect(target_candidate)) AS target_vs"
    )

    if operands:
        recipe = get_value_set_composition_recipe(operands)
        changesets.append(
            Changeset(
                id=str(cs_id),
                author=author,
                change_type=CypherChange(
                    text=set_value_set_composition_recipe_cypher(
                        target_value_set_match,
                        recipe,
                    ),
                ),
            ),
        )
        cs_id += 1

    pv_terms = list(prop.terms.values())
    for operand in operands:
        pv_terms.extend(operand.terms.values())

    for pv_term_obj in pv_terms:
        pv = _term_attrs(pv_term_obj)

        pv_origin = pv["origin_name"]
        pv_code = pv["origin_id"]
        pv_value = pv["value"]
        pv_version = pv["origin_version"]
        pv_definition = pv["origin_definition"]
        pv_handle = (
            _to_snake_case(pv_value)
            if pv_value
            else pv_code
        )

        if not pv_value:
            msg = (
                f"EDP '{prop_handle}' contains a permissible-value "
                "term without a value."
            )
            raise ValueError(msg)

        pv_identity_parts = [
            f"value: '{_escape(pv_value)}'",
        ]
        if pv_origin:
            pv_identity_parts.append(
                f"origin_name: '{_escape(pv_origin)}'",
            )
        if pv_code:
            pv_identity_parts.append(
                f"origin_id: '{_escape(pv_code)}'",
            )
        if pv_version:
            pv_identity_parts.append(
                f"origin_version: '{_escape(pv_version)}'",
            )

        pv_identity = ", ".join(pv_identity_parts)

        pv_stmt = (
            f"MERGE (pv:term {{{pv_identity}}}) "
            f"ON CREATE SET pv._commit = '{_escape(_commit)}' "
            f"SET pv.handle = '{_escape(pv_handle)}', "
            f"pv.origin_definition = '{_escape(pv_definition)}'"
        )
        changesets.append(
            Changeset(
                id=str(cs_id),
                author=author,
                change_type=CypherChange(text=pv_stmt),
            ),
        )
        cs_id += 1

        link_stmt = (
            f"MATCH (edp:term {{{edp_match}}}) "
            "MATCH "
            "(edp)-[:specifies_value_set]->(candidate:value_set) "
            "WITH candidate "
            "ORDER BY id(candidate) "
            "WITH head(collect(candidate)) AS vs "
            f"MATCH (pv:term {{{pv_identity}}}) "
            "MERGE (vs)-[:has_term]->(pv)"
        )
        changesets.append(
            Changeset(
                id=str(cs_id),
                author=author,
                change_type=CypherChange(text=link_stmt),
            ),
        )
        cs_id += 1

    for operand in operands:
        for source_edp in operand.edp_terms.values():
            changesets.append(
                Changeset(
                    id=str(cs_id),
                    author=author,
                    change_type=CypherChange(
                        text=union_edp_value_set_cypher(
                            target_value_set_match,
                            source_edp,
                        ),
                    ),
                ),
            )
            cs_id += 1

    return changesets


def generate_edp_changelog(
    edp_yaml_files: list[Path],
    terms_files: list[Path],
    author: str = DEFAULT_AUTHOR,
    _commit: str = DEFAULT_COMMIT,
    edp_config_file: Path | None = None,
) -> Changelog:
    """Parse EDP MDF files with bento-mdf and generate a Liquibase changelog."""
    edp_definitions = _filter_edp_definitions_from_config(
        _edp_definitions_from_files(edp_yaml_files, terms_files),
        edp_config_file,
    )

    changelog = Changelog()
    cs_id = 1

    for prop_handle, prop in edp_definitions:
        logger.info("Generating changesets for EDP definition: %s", prop_handle)
        changesets = _generate_edp_changesets(
            prop_handle,
            prop,
            author,
            _commit,
            cs_id,
        )
        for cs in changesets:
            changelog.add_changeset(cs)
        cs_id += len(changesets)

    if cs_id == 1:
        logger.warning("No EDP definitions found in provided files.")

    return changelog


@click.command()
@click.option(
    "--edp_root",
    required=True,
    type=click.Path(
        exists=True,
        dir_okay=True,
        file_okay=False,
        path_type=Path,
    ),
    help="Directory containing one subdirectory per EDP.",
)
@click.option(
    "--edp_config_file",
    required=False,
    type=click.Path(exists=True, dir_okay=False, file_okay=True),
    help="Optional EDP config file used to filter generated EDP versions.",
)
@click.option("--output_file", required=True, help="Output Liquibase XML changelog path.")
@click.option("--author", default=DEFAULT_AUTHOR, help="Author for changesets.")
@click.option("--_commit", default=DEFAULT_COMMIT, help="Commit SHA for changesets.")
def main(
    edp_root: Path,
    output_file: str,
    author: str,
    _commit: str,
    edp_config_file: str | None,
) -> None:
    """CLI entry point: generate EDP changelog from YAML files."""
    changelog = generate_edp_changelog_from_root(
        edp_root,
        author=author,
        _commit=_commit,
        edp_config_file=(
            Path(edp_config_file)
            if edp_config_file
            else None
        ),
    )
    out = Path(output_file)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        + ET.tostring(changelog.to_xml(), encoding="unicode"),
        encoding="utf-8",
    )
    click.echo(f"Written: {out}")
