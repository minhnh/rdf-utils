# SPDX-License-Identifier: MPL-2.0
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from rdflib import Namespace

from rdf_utils.models.textx import (
    IHasNamespace,
    IHasNamespaceDeclare,
    IHasParent,
    IHasUUID,
    IInheritNamespace,
    iter_model_paths,
)


def test_model_paths_include_root_and_imports_once(tmp_path):
    root = SimpleNamespace(_tx_filename=str(tmp_path / "root.bdd"))
    imported = SimpleNamespace(_tx_filename=str(tmp_path / "imported.scene"))
    root.imports = [SimpleNamespace(importURI="imported.scene", _tx_loaded_models=[imported])]
    root._tx_model_repository = SimpleNamespace(all_models=[root, imported])
    assert list(iter_model_paths(root)) == [
        (tmp_path / "root.bdd", None, None),
        (tmp_path / "imported.scene", "imported.scene", tmp_path / "root.bdd"),
    ]
    assert list(iter_model_paths(SimpleNamespace())) == []


@pytest.mark.parametrize("model_class", [IHasParent, IHasUUID, IHasNamespace])
def test_mixins_require_parent(model_class):
    with pytest.raises(TypeError, match="parent"):
        model_class()
    with pytest.raises(ValueError, match="parent"):
        model_class(parent=None)


def test_uuid_mixin_preserves_parent_and_assigns_distinct_ids():
    parent = IHasNamespaceDeclare(
        parent=object(), name="scene", ns=SimpleNamespace(name="ex", uri="urn:example:")
    )
    first, second = IHasUUID(parent=parent), IHasUUID(parent=parent)
    assert first.parent is parent
    assert isinstance(first, IInheritNamespace)
    assert first.namespace is parent.namespace
    assert isinstance(first.uuid, UUID)
    assert first.uuid != second.uuid
    assert first.uri == parent.namespace[str(first.uuid)]
    assert first.uri is first.uri
    assert first.uri != second.uri


def test_namespace_declaration_exposes_namespace_and_uri():
    root = IHasNamespaceDeclare(
        parent=object(), name="scene", ns=SimpleNamespace(name="ex", uri="urn:example:")
    )
    assert root.namespace == Namespace(root.ns.uri)
    assert root.ns_prefix == root.ns.name
    assert root.uri == root.namespace[root.name]
    child = IHasNamespace(parent=root)
    with pytest.raises(NotImplementedError):
        _ = child.namespace


def test_inherited_namespace_follows_parent_and_rejects_other_parents():
    root = IHasNamespaceDeclare(
        parent=object(), name="scene", ns=SimpleNamespace(name="ex", uri="urn:example:")
    )
    child = IInheritNamespace(parent=root)
    grandchild = IInheritNamespace(parent=child)
    assert child.namespace is root.namespace
    assert grandchild.namespace is root.namespace
    child.parent = object()
    with pytest.raises(TypeError, match="IHasNamespace"):
        _ = child.namespace


def test_package_import_resolves_assets_and_preserves_other_imports():
    from rdf_utils.models.textx import package_import

    assert Path(package_import("pkg:generic/rdf_utils#models/textx.py")).is_file()
    for uri in ("local.scene", "math:x.scene", "no_such_package_xyz:x.scene"):
        assert package_import(uri) == uri


def test_model_paths_preserve_shared_and_cyclic_imports(tmp_path):
    root, first, second, shared = [
        SimpleNamespace(_tx_filename=str(tmp_path / name))
        for name in ("root.scene", "first.scene", "second.scene", "shared.scene")
    ]

    def imports(*models):
        return [
            SimpleNamespace(importURI=Path(model._tx_filename).name, _tx_loaded_models=[model])
            for model in models
        ]

    root.imports = imports(first, second)
    first.imports = imports(shared)
    second.imports = imports(shared)
    shared.imports = imports(root)
    entries = list(iter_model_paths(root))
    known = set()
    for path, import_uri, importer in entries:
        known.add(path)
    assert known == {Path(model._tx_filename) for model in (root, first, second, shared)}
    assert len(entries) == len(set(entries))
    assert {importer for path, _, importer in entries if path == Path(shared._tx_filename)} == {
        Path(first._tx_filename),
        Path(second._tx_filename),
    }
    assert any(
        path == Path(root._tx_filename) and importer is not None for path, _, importer in entries
    )


def test_import_provenance_uses_replaceable_directory_roots(tmp_path):
    from rdflib import Graph
    from rdflib.namespace import DCTERMS, PROV

    from rdf_utils.models.textx import add_import_prov, package_import

    graph, roots = Graph(), {}
    root = tmp_path / "root.scene"
    root.write_text("root")
    file_id = add_import_prov(graph, root, None, roots=roots)
    assert graph.value(file_id, DCTERMS.identifier) is not None
    asset_uri = "pkg:generic/rdf_utils#models/textx.py"
    asset = Path(package_import(asset_uri))
    asset_id = add_import_prov(graph, asset, asset_uri, roots=roots)
    sibling = asset.with_name("prov.py")
    sibling_id = add_import_prov(graph, sibling, "prov.py", roots=roots)
    assert graph.value(asset_id, PROV.atLocation) is not None
    assert graph.value(sibling_id, PROV.atLocation) is not None
    assert any(str(identity).startswith("pkg:") for identity in roots.values())
    directory_id = roots[tmp_path]
    assert graph.value(directory_id, PROV.atLocation) is not None
    graph.remove((directory_id, PROV.atLocation, None))
    assert not any(str(value).startswith("file:") for triple in graph for value in triple)
    assert str(tmp_path) not in graph.serialize(format="turtle")
    assert graph.value(file_id, DCTERMS.identifier) is not None


@pytest.mark.parametrize("reverse", [False, True])
def test_import_provenance_prefers_deepest_package_root(tmp_path, reverse):
    from rdflib import Graph, URIRef
    from rdflib.namespace import PROV

    from rdf_utils.models.prov import get_file_path
    from rdf_utils.models.textx import add_import_prov

    nested = tmp_path / "nested"
    deeper = nested / "models"
    deeper.mkdir(parents=True)
    path = deeper / "model.scene"
    path.write_text("example")
    outer_id, nested_id, directory_id = (
        URIRef("pkg:generic/outer"),
        URIRef("pkg:generic/nested"),
        URIRef("urn:directory"),
    )
    entries = [(tmp_path, outer_id), (nested, nested_id), (deeper, directory_id)]
    roots = dict(reversed(entries) if reverse else entries)
    graph = Graph()
    for directory, identity in roots.items():
        graph.add((identity, PROV.atLocation, URIRef(directory.as_uri() + "/")))
    file_id = add_import_prov(graph, path, "models/model.scene", roots=roots)
    location = graph.value(file_id, PROV.atLocation)
    assert graph.value(location, PROV.atLocation) == nested_id
    assert get_file_path(graph, file_id) == path


def test_model_provenance_records_root_and_imports_with_shared_roots(tmp_path):
    from rdflib import Graph
    from rdflib.namespace import DCTERMS

    from rdf_utils.models.prov import get_file_path
    from rdf_utils.models.textx import add_model_prov

    paths = [tmp_path / name for name in ("root.scene", "imported.scene")]
    for path in paths:
        path.write_text("example")
    imported = SimpleNamespace(_tx_filename=str(paths[1]))
    model = SimpleNamespace(
        _tx_filename=str(paths[0]),
        imports=[SimpleNamespace(importURI=paths[1].name, _tx_loaded_models=[imported])],
    )
    for roots in (None, {}):
        graph = Graph()
        entities = add_model_prov(graph, model, roots=roots)
        assert {get_file_path(graph, entity) for entity in entities} == set(paths)
        assert all(graph.value(entity, DCTERMS.identifier) is not None for entity in entities)
        if roots is not None:
            assert tmp_path in roots


@pytest.mark.parametrize("wrapper", [False, True])
def test_missing_sources_keep_locations_only_when_requested(tmp_path, wrapper):
    from rdflib import Graph
    from rdflib.namespace import DCTERMS, PROV

    from rdf_utils.models.textx import add_import_prov, add_model_prov

    path = tmp_path / "missing.scene"
    model = SimpleNamespace(_tx_filename=str(path))
    graph = Graph()
    if wrapper:
        with pytest.raises(FileNotFoundError):
            add_model_prov(graph, model)
        entities = add_model_prov(graph, model, allow_missing=True)
    else:
        with pytest.raises(FileNotFoundError):
            add_import_prov(graph, path, None, roots={})
        entities = {add_import_prov(graph, path, None, roots={}, allow_missing=True)}
    assert entities
    for entity in entities:
        assert graph.value(entity, PROV.atLocation) is not None
        assert graph.value(entity, DCTERMS.identifier) is None


def test_root_model_preserves_supplied_ancestor_root(tmp_path):
    from rdflib import Graph, URIRef
    from rdflib.namespace import PROV

    from rdf_utils.models.prov import add_directory_location, get_file_path
    from rdf_utils.models.textx import add_import_prov

    source = tmp_path / "models" / "root.scene"
    source.parent.mkdir()
    source.write_text("example")
    graph = Graph()
    root_id = add_directory_location(graph, tmp_path)
    roots = {tmp_path: root_id}
    file_id = add_import_prov(graph, source, None, roots=roots)
    assert roots == {tmp_path: root_id}
    location = graph.value(file_id, PROV.atLocation)
    assert graph.value(location, PROV.atLocation) == root_id
    relocated = tmp_path / "relocated"
    graph.set((root_id, PROV.atLocation, URIRef(relocated.as_uri() + "/")))
    assert get_file_path(graph, file_id) == relocated / source.relative_to(tmp_path)


def test_import_provenance_rejects_distribution_purl_shared_by_different_directories(tmp_path):
    from rdflib import Graph

    from rdf_utils.models.prov import get_py_pkg_info
    from rdf_utils.models.textx import add_import_prov, package_import

    import_uri = "pkg:generic/rdf_utils#models/textx.py"
    path = Path(package_import(import_uri))
    info = get_py_pkg_info("rdf_utils")
    graph = Graph()
    roots = {tmp_path: info.purl}
    with pytest.raises(ValueError, match="another import-package directory"):
        add_import_prov(graph, path, import_uri, roots=roots)
    assert roots == {tmp_path: info.purl}
    assert not graph

    roots = {}
    first = add_import_prov(graph, path, import_uri, roots=roots)
    triples = set(graph)
    assert add_import_prov(graph, path, import_uri, roots=roots) == first
    assert set(graph) == triples


@pytest.fixture
def ros_package(tmp_path):
    """ROS package `example` in a mocked ament index."""
    import sys
    from unittest.mock import patch

    share = tmp_path / "install/share/example"
    (share / "models").mkdir(parents=True)
    (share / "package.xml").write_text(
        "<package><name>example</name><version>1.2.3</version></package>"
    )
    (share / "models/robot.scene").write_text("robot")
    (share / "models/arm.scene").write_text("arm")

    def get_package_share_directory(name):
        if name != "example":
            raise KeyError(name)
        return str(share)

    packages = SimpleNamespace(get_package_share_directory=get_package_share_directory)
    with patch.dict(sys.modules, {"ament_index_python.packages": packages}):
        yield share


def test_resolve_package_import_gives_package_and_path(ros_package):
    from rdflib import URIRef

    from rdf_utils.models.textx import resolve_package_import

    info, path = resolve_package_import("pkg:ros/example#models/robot.scene")
    assert (info.purl, info.directory, path) == (
        URIRef("pkg:ros/example@1.2.3"),
        ros_package,
        "models/robot.scene",
    )
    # `..` cannot leave the package.
    _, path = resolve_package_import("pkg:ros/example#../models/./robot.scene")
    assert path == "models/robot.scene"
    # Namespace, version and qualifiers are ignored; no subpath names the package directory.
    _, path = resolve_package_import("pkg:ros/ns/example@9.9?distro=jazzy#models/robot.scene")
    assert path == "models/robot.scene"
    info, path = resolve_package_import("pkg:ros/example")
    assert info.directory / path == ros_package

    info, path = resolve_package_import("pkg:generic/rdf_utils#models/textx.py")
    assert (info.name, path) == ("rdf_utils", "models/textx.py")
    assert (info.directory / path).is_file()

    # A pypi subpath starts with the import package, here `packageurl` of `packageurl-python`.
    info, path = resolve_package_import("pkg:pypi/packageurl-python#packageurl/utils.py")
    assert (info.name, path) == ("packageurl", "utils.py")
    assert (info.directory / path).is_file()

    for uri in ("local.scene", "models/robot.scene", None):
        assert resolve_package_import(uri) == (None, "")


def test_pypi_import_resolves_package_in_namespace(tmp_path, monkeypatch):
    """Like `pkg:pypi/ruamel-yaml#ruamel.yaml/main.py`: `ruamel` has no `__init__.py`."""
    from rdf_utils.models.textx import resolve_package_import

    package = tmp_path / "nsdemo" / "sub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "main.py").write_text("")
    dist_info = tmp_path / "nsdemo_sub-1.0.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nsdemo.sub\nVersion: 1.0\n")
    (dist_info / "RECORD").write_text("nsdemo/sub/__init__.py,,\nnsdemo/sub/main.py,,\n")
    monkeypatch.syspath_prepend(str(tmp_path))

    for distribution in ("nsdemo-sub", "nsdemo.sub"):
        info, path = resolve_package_import(f"pkg:pypi/{distribution}#nsdemo.sub/main.py")
        assert (info.directory, path) == (package.resolve(), "main.py")


@pytest.mark.parametrize(
    "import_uri, error, match",
    [
        ("pkg:ros/#models/robot.scene", ValueError, "not a package URL"),
        ("pkg:generic/rdf-utils#models/textx.py", FileNotFoundError, "not installed"),
        ("pkg:generic/rdf_utils..models#textx.py", FileNotFoundError, "not installed"),
        ("pkg:generic/rdf_utils.models#textx.py", ValueError, "of the regular package 'rdf_utils'"),
        ("pkg:generic/no_such_package_xyz#x.scene", FileNotFoundError, "not installed"),
        (
            "pkg:pypi/packageurl-python#packageurl.contrib/x.py",
            ValueError,
            "subpackage of the regular package 'packageurl'",
        ),
        ("pkg:pypi/packageurl-python", ValueError, "subpath starting with an import package"),
        ("pkg:pypi/packageurl#packageurl/utils.py", ValueError, "not in distribution 'packageurl'"),
        (
            "pkg:pypi/packageurl-python#no_such_package_xyz/x.scene",
            FileNotFoundError,
            "not installed",
        ),
        ("pkg:npm/rdf-utils#rdf_utils/models/textx.py", ValueError, "Unsupported package type"),
    ],
)
def test_package_import_rejects_malformed_or_missing_packages(import_uri, error, match):
    from rdf_utils.models.textx import package_import

    with pytest.raises(error, match=match):
        package_import(import_uri)


def test_ros_package_import_resolves_under_share_directory(ros_package):
    from rdf_utils.models.textx import package_import

    assert package_import("pkg:ros/example#models/robot.scene") == str(
        ros_package / "models/robot.scene"
    )
    assert package_import("local.scene") == "local.scene"


@pytest.mark.parametrize("missing_ament", [False, True])
def test_ros_package_import_requires_package_in_ament_index(ros_package, missing_ament):
    import sys
    from unittest.mock import patch

    from rdf_utils.models.textx import package_import

    # ament_index_python missing (ROS not sourced), or the package not indexed.
    package = "example" if missing_ament else "missing"
    modules = {"ament_index_python.packages": None} if missing_ament else {}
    with (
        patch.dict(sys.modules, modules),
        pytest.raises(FileNotFoundError, match="not in the ament index"),
    ):
        package_import(f"pkg:ros/{package}#models/robot.scene")


def test_ros_import_provenance_roots_file_at_ros_package(ros_package):
    from rdflib import RDF, Graph, URIRef
    from rdflib.namespace import PROV

    from rdf_utils.models.prov import get_file_path
    from rdf_utils.models.textx import add_import_prov, package_import
    from rdf_utils.models.vocab import URI_ROS_TYPE_PACKAGE

    import_uri = "pkg:ros/example#models/robot.scene"
    path = Path(package_import(import_uri))
    graph, roots = Graph(), {}
    file_id = add_import_prov(graph, path, import_uri, roots=roots)

    purl = URIRef("pkg:ros/example@1.2.3")
    assert roots == {ros_package: purl}
    assert (purl, RDF.type, URI_ROS_TYPE_PACKAGE) in graph
    assert graph.value(graph.value(file_id, PROV.atLocation), PROV.atLocation) == purl
    assert get_file_path(graph, file_id, check_hash=True) == path


def test_ros_import_provenance_follows_symlink_install_to_source(ros_package, tmp_path):
    """`colcon build --symlink-install` links each installed file to its source."""
    from rdflib import Graph, URIRef
    from rdflib.namespace import PROV

    from rdf_utils.models.prov import get_file_path
    from rdf_utils.models.textx import add_import_prov, package_import

    source = tmp_path / "src/example"
    (source / "models").mkdir(parents=True)
    for name in ("robot.scene", "arm.scene"):
        (source / "models" / name).write_text(name)
        installed = ros_package / "models" / name
        installed.unlink()
        installed.symlink_to(source / "models" / name)

    import_uri = "pkg:ros/example#models/robot.scene"
    path = Path(package_import(import_uri)).resolve()
    graph, roots = Graph(), {}
    file_id = add_import_prov(graph, path, import_uri, roots=roots)
    # Relative import from the package's model.
    sibling_id = add_import_prov(graph, source / "models/arm.scene", "arm.scene", roots=roots)

    purl = URIRef("pkg:ros/example@1.2.3")
    assert roots == {source: purl}
    for entity, name in ((file_id, "robot.scene"), (sibling_id, "arm.scene")):
        assert graph.value(graph.value(entity, PROV.atLocation), PROV.atLocation) == purl
        assert get_file_path(graph, entity) == ros_package / "models" / name
