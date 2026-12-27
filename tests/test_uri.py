# SPDX-License-Identifier: MPL-2.0
# SPDX-FileCopyrightText: 2026 SECORO AG (secoro.uni-bremen.de)
# Author: Vamsi Kalagaturu

import pytest
from rdflib import Graph, Namespace, URIRef

from rdf_utils.uri import (
    iri_is_descendant,
    iri_parent,
    try_parse_n3_iterable,
    try_parse_n3_string,
)


def test_hierarchical_iri_helpers_preserve_rdf_identity() -> None:
    tree = URIRef("https://example.test/scene/kinova1")
    body = URIRef("https://example.test/scene/kinova1/base_link")

    assert iri_parent(body) == tree
    assert iri_is_descendant(tree, body)
    assert not iri_is_descendant(URIRef("https://example.test/scene/kinova"), body)


def test_fragment_names_a_term_within_its_document() -> None:
    scene = URIRef("https://example.test/scene")
    tree = URIRef("https://example.test/scene/kinova1")
    body = URIRef("https://example.test/scene/kinova1#base_link")

    assert iri_parent(body) == tree
    assert iri_is_descendant(tree, body)
    assert iri_is_descendant(scene, body)
    assert not iri_is_descendant(URIRef("https://example.test/scene/kinova"), body)


def test_n3_resolves_bound_prefix_and_preserves_order() -> None:
    manager = Graph().namespace_manager
    ns = Namespace("https://example.test/")
    manager.bind("ex", ns)

    assert try_parse_n3_string("ex:one", manager) == ns.one
    assert try_parse_n3_iterable("ex:one", manager) == [ns.one]
    assert try_parse_n3_iterable(iter(["ex:two", "ex:one"]), manager) == [ns.two, ns.one]


def test_n3_unknown_prefix_reports_the_input_unless_quiet() -> None:
    manager = Graph().namespace_manager

    with pytest.raises(ValueError, match="unbound:item"):
        try_parse_n3_string("unbound:item", manager)
    assert try_parse_n3_string("unbound:item", manager, quiet=True) is None


@pytest.mark.parametrize("terms", ["unbound:item", ["<https://example.test/ok>", "unbound:item"]])
def test_n3_iterable_does_not_return_partial_results(terms: str | list[str]) -> None:
    manager = Graph().namespace_manager

    with pytest.raises(ValueError, match="unbound:item"):
        try_parse_n3_iterable(terms, manager)
    assert try_parse_n3_iterable(terms, manager, quiet=True) is None
