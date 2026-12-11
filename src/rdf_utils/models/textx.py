# SPDX-License-Identifier: MPL-2.0
"""Common textX model mixins and file discovery, without a textX dependency."""

from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import util
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import UUID, uuid4

from packageurl import PackageURL
from rdflib import Dataset, Graph, Namespace, URIRef

from rdf_utils.models.prov import (
    PackageInfo,
    capture_file_prov,
    get_py_pkg_info,
    get_ros_pkg_info,
    load_pkg_prov,
    load_transformation_prov,
)
from rdf_utils.models.vocab import URI_ROS_TYPE_PACKAGE


def resolve_package_import(import_uri: str) -> tuple[PackageInfo, str] | None:
    """The installed package an import names, and the path of the imported file in it.

    A package import is a package URL (ECMA-427) whose subpath is the file's path in the package,
    with no namespace, version or qualifiers. The package URL normalizes the subpath, which drops
    `.` and `..` segments, so an import cannot leave its package.

    - `pkg:ros/<package>#<path>`: a file in a ROS package, under its share directory, which the
      ament index gives
    - `pkg:generic/<import package>#<path>`: a file in a Python import package, found by its
      import name however it was installed: from an index, a Git checkout or editable

    An import names the package; the provenance `add_import_prov` records names its source and
    version, e.g. `pkg:git/github.com/<org>/<repo>@<commit>` for an editable install.

    Returns:
        The package, with the directory the path is under, and the path; None for an import that
        is not a package URL, e.g. a relative file path.

    Raises:
        ValueError: When a `pkg:` import is not a package URL of these forms.
        FileNotFoundError: When the package is not installed: a ROS package not in the ament
            index, e.g. because no ROS environment is sourced, or no Python import package of
            that name installed as files.
    """
    if not import_uri.startswith("pkg:"):
        return None
    try:
        purl = PackageURL.from_string(import_uri)
    except ValueError as error:
        raise ValueError(f"Import {import_uri!r} is not a package URL: {error}") from error
    if purl.namespace or purl.version or purl.qualifiers or not purl.subpath:
        raise ValueError(
            f"Import {import_uri!r} must be a package URL with a subpath and no namespace, "
            "version or qualifiers"
        )

    if purl.type == "ros":
        info = get_ros_pkg_info(purl.name)
        if info.directory is None:
            raise FileNotFoundError(
                f"ROS package {purl.name!r} is not in the ament index; source the ROS workspace "
                f"that installs it (import {import_uri!r})"
            )
        return info, purl.subpath

    if purl.type == "generic":
        if not purl.name.isidentifier():
            raise ValueError(f"Import {import_uri!r} must be pkg:generic/<import package>#<path>")
        info = get_py_pkg_info(purl.name)
        if info.directory is None:
            raise FileNotFoundError(
                f"Python package {purl.name!r} is not installed as files (import {import_uri!r})"
            )
        return info, purl.subpath

    raise ValueError(f"Import {import_uri!r} names a {purl.type!r} package; use 'ros' or 'generic'")


def package_import(import_uri: str) -> str:
    """Resolve a package import to the installed file; leave other imports unchanged.

    Pass it to textX as an `importURI_converter`. See `resolve_package_import` for the forms.

    Raises:
        ValueError: When a `pkg:` import is malformed, or an import has the form
            `<import package>:<path>` that this replaced.
        FileNotFoundError: When the package is not installed.
    """
    resolved = resolve_package_import(import_uri)
    if resolved is not None:
        info, path = resolved
        return str(info.directory / path)

    # Name the replacement for an import in the form this replaced, instead of not finding it.
    package, colon, path = import_uri.partition(":")
    if colon and package.isidentifier():
        spec = util.find_spec(package)
        if spec is not None and spec.submodule_search_locations is not None:
            raise ValueError(
                f"Import {import_uri!r} names a Python package the old way; write "
                f"'pkg:generic/{package}#{path}'"
            )
    return import_uri


def iter_model_paths(model: Any) -> Iterator[tuple[Path, str | None, Path | None]]:
    """Yield resolved paths, original import strings and importer paths.

    Yield the root first, then traverse loaded imports breadth first, including nested imports.
    A file may appear more than once when imported through different relationships.

    Parameters:
        model: A textX model; models without filenames are skipped.

    Yields:
        Tuples of (path, import_uri, importer):
            path: Absolute, resolved path of the loaded model file.
            import_uri: Original textX import string, such as "lab.scene" or
                "pkg:generic/scene_dsl#robots/kinova.ktree"; None for the root model.
            importer: Absolute path of the model containing that import;
                None for the root model.
    """
    root = getattr(model, "_tx_filename", None)
    if root is not None:
        yield Path(root).resolve(), None, None

    pending_models = deque([model])
    traversed_models = set()
    yielded_imports = set()
    while pending_models:
        loaded = pending_models.popleft()
        if id(loaded) in traversed_models:
            continue
        traversed_models.add(id(loaded))

        filename = getattr(loaded, "_tx_filename", None)
        importer = Path(filename).resolve() if filename is not None else None
        for declaration in getattr(loaded, "imports", ()):
            for imported in getattr(declaration, "_tx_loaded_models", ()):
                pending_models.append(imported)

                filename = getattr(imported, "_tx_filename", None)
                if filename is None:
                    continue

                entry = (Path(filename).resolve(), declaration.importURI, importer)
                if entry not in yielded_imports:
                    yielded_imports.add(entry)
                    yield entry


def add_import_prov(
    graph: Graph,
    path: Path,
    import_uri: str | None,
    *,
    roots: dict[Path, URIRef],
    allow_missing: bool = False,
) -> URIRef:
    """Record a model file's relative location and hash under a directory or package root.

    A package import (see `resolve_package_import`) roots the file at the installed package's
    purl. A ROS package is also recorded as a `ros:Package`, which `resolve_location` finds again
    in the ament index.

    Parameters:
        graph: Graph receiving provenance.
        path: Resolved model file path from `iter_model_paths`.
        import_uri: Original import string, or None for the root model.
        roots: Shared directory-to-identity map; roots must resolve to local files for hashing.
        allow_missing: Keep file locations without hashes when source files are missing.

    Returns:
        File entity URI. Files outside known roots receive a new directory root.

    Raises:
        FileNotFoundError: When a source file is missing during hashing and allow_missing is False,
            or an imported package is not installed.
        OSError: When a source file cannot be read.
        ValueError: When a package import is malformed, or its package's PURL already identifies
            another import-package directory.
    """
    path = Path(path).resolve()

    resolved = resolve_package_import(import_uri) if import_uri is not None else None
    if resolved is not None:
        info, rel_path = resolved
        directory = _package_root(path, rel_path, info.directory)

        if roots.get(directory) != info.purl:
            if info.purl in roots.values():
                raise ValueError(f"{info.purl} already identifies another import-package directory")

            is_ros = info.purl.startswith("pkg:ros/")
            load_pkg_prov(graph, info, additional_types=(URI_ROS_TYPE_PACKAGE,) if is_ros else ())
            roots[directory] = info.purl

    return capture_file_prov(graph, path, roots=roots, allow_missing=allow_missing)


def _package_root(path: Path, rel_path: str, directory: Path) -> Path:
    """The directory a package's file at `rel_path` is under, given the file's resolved path.

    That is the package directory, unless the file resolves outside it: a symlink install
    (`colcon build --symlink-install`) links each installed file to its source. The root is then
    the source directory the file is at `rel_path` under, so files imported from it relatively
    are found in the package too. When `path` does not end in `rel_path`, the package directory.
    """
    if path.is_relative_to(directory):
        return directory
    parts = PurePosixPath(rel_path).parts
    if parts and ".." not in parts and path.parts[-len(parts) :] == parts:
        return path.parents[len(parts) - 1]
    return directory


def add_model_prov(
    graph: Graph,
    model: Any,
    *,
    roots: dict[Path, URIRef] | None = None,
    allow_missing: bool = False,
) -> set[URIRef]:
    """Record source file locations and hashes for a loaded textX model and its imports.

    Parameters:
        graph: Graph receiving provenance.
        model: Loaded textX model to inspect with `iter_model_paths`.
        roots: Optional shared directory-to-identity map; created locally when omitted.
        allow_missing: Keep file locations without hashes when source files are missing.

    Returns:
        File entity URIs for the model and its imports.

    Raises:
        OSError: When a source file cannot be read; missing files are ignored if allow_missing.
    """
    if roots is None:
        roots = {}
    return {
        add_import_prov(graph, path, import_uri, roots=roots, allow_missing=allow_missing)
        for path, import_uri, _ in iter_model_paths(model)
    }


def record_model_to_graph(
    model: Any,
    dataset: Dataset,
    bundle_id: URIRef,
    pkg_id: URIRef,
    create_graph: Callable[[Any, Graph], Graph],
    graph_id: URIRef | None = None,
    roots: dict[Path, URIRef] | None = None,
) -> URIRef:
    """Generate the graph of a textX model in a dataset and add how it was made to a bundle.

    Parameters:
        model: the textX model, loaded from a file; that file and its imports are the sources
        dataset: the dataset holding the graph and the bundle
        bundle_id: the `prov:Bundle` in the dataset to record in
        pkg_id: the purl of the language's package, from `create_pkg_bundle`
        create_graph: the language's graph builder, called with the model and the graph to fill
        graph_id: the graph to generate into; a new `urn:uuid:` when None
        roots: the directory-to-identity map the sources are located under; see `add_model_prov`

    Returns:
        The IRI of the graph
    """
    graph_id = URIRef(uuid4().urn) if graph_id is None else graph_id
    bundle = dataset.graph(bundle_id)
    started = datetime.now(UTC)
    create_graph(model, dataset.graph(graph_id))
    sources = add_model_prov(bundle, model, roots=roots)
    load_transformation_prov(
        bundle, sources, [graph_id], pkg_id, started=started, ended=datetime.now(UTC)
    )
    return graph_id


class IHasParent:
    """Require the parent supplied by a textX model constructor."""

    def __init__(self, *, parent: Any, **kwargs) -> None:
        self.parent = parent
        if self.parent is None:
            raise ValueError(f"'parent' not handled for type '{self.__class__.__name__}'")


class IHasNamespace(IHasParent):
    """Define the namespace interface for a model element."""

    @property
    def namespace(self) -> Namespace:
        raise NotImplementedError(
            f"'namespace' property not implemented for '{self.__class__.__name__}'"
        )


class IInheritNamespace(IHasNamespace):
    """Use the namespace of a parent implementing `IHasNamespace`."""

    @property
    def namespace(self) -> Namespace:
        if not isinstance(self.parent, IHasNamespace):
            raise TypeError("Parent must implement IHasNamespace")
        return self.parent.namespace


@dataclass(kw_only=True)
class NamespaceDeclare:
    """A named namespace URI, constructed with keyword arguments supplied by textX.

    Parameters:
        parent: Containing model, excluded from representation and equality comparisons.
        name: Namespace prefix used in model references.
        uri: Namespace URI.
    """

    parent: Any = field(repr=False, compare=False)
    name: str
    uri: str


class IHasNamespaceDeclare(IHasNamespace):
    """Link a named model element to a `NamespaceDeclare` through `ns`.

    Its namespace is `ns.uri`, and its IRI is that namespace followed by its name.
    """

    name: str
    ns_prefix: str
    uri: URIRef
    _ns_obj: Namespace

    def __init__(self, *, parent: Any, ns: NamespaceDeclare, name: str, **kwargs) -> None:
        super().__init__(parent=parent, **kwargs)
        self.ns = ns
        if self.ns is None:
            raise ValueError("Namespace declaration requires 'ns'")
        self.ns_prefix = self.ns.name

        self.name = name
        if not self.name or not self.name.strip():
            raise ValueError(f"Invalid 'name' for namespace declaration: {self.name}")

        self._ns_obj = Namespace(self.ns.uri)
        self.uri = self._ns_obj[self.name]

    @property
    def namespace(self) -> Namespace:
        return self._ns_obj

    def __str__(self) -> str:
        return f"<({self.__class__.__name__}) {self.ns_prefix}:{self.name}>"


class IHasUUID(IInheritNamespace):
    """Assign a fresh UUID and form its IRI in the inherited namespace."""

    uuid: UUID
    _uri: URIRef | None

    def __init__(self, *, parent: IHasNamespace, **kwargs) -> None:
        super().__init__(parent=parent, **kwargs)
        self.uuid = uuid4()
        self._uri = None

    @property
    def uri(self) -> URIRef:
        if self._uri is not None:
            return self._uri

        self._uri = self.namespace[str(self.uuid)]
        return self._uri
