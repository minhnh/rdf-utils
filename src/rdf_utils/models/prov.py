# SPDX-License-Identifier: MPL-2.0
"""Record provenance in a graph with the PROV-O terms and the secoro prov extension."""

import base64
import hashlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from importlib import resources, util
from importlib.metadata import PackageNotFoundError, distribution, packages_distributions
from pathlib import Path, PurePath
from urllib.parse import SplitResult, quote, unquote, urljoin, urlsplit
from urllib.request import OpenerDirector, url2pathname
from uuid import NAMESPACE_URL, uuid4, uuid5

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo
from packageurl import PackageURL, ValidationSeverity
from rdflib import RDF, XSD, Dataset, Graph, IdentifiedNode, Literal, URIRef
from rdflib.namespace import DCTERMS, PROV, SDO, TIME
from rdflib.term import Node

from rdf_utils import MEDIA_TYPE_EXTENSIONS, MediaType
from rdf_utils.models.time import add_wall_instant
from rdf_utils.models.vocab import (
    URI_PROV_EXT_PRED_REL_PATH,
    URI_PROV_EXT_TYPE_EXECUTION,
    URI_PROV_EXT_TYPE_GENERALIZATION,
    URI_PROV_EXT_TYPE_RELATIVE_LOCATION,
    URI_PROV_EXT_TYPE_TRANSFORMATION,
    URI_ROS_TYPE_PACKAGE,
    URI_SPDX_SW_TYPE_PACKAGE,
)
from rdf_utils.resolver import IriToFileResolver


def add_entity(graph: Graph, entity_id: URIRef | None = None) -> URIRef:
    """Type a node as `prov:Entity`.

    Parameters:
        graph: RDF graph to add the entity to
        entity_id: Entity URI; a fresh UUID URI is generated when omitted.

    Returns:
        Entity URI.
    """
    if entity_id is None:
        entity_id = URIRef(uuid4().urn)
    graph.add((entity_id, RDF.type, PROV.Entity))
    return entity_id


def add_directory_location(graph: Graph, directory: str | Path) -> URIRef:
    """Where a directory is: at its `file:` IRI, a root for `add_file_entity`.

    Parameters:
        graph: RDF graph to add the location to
        directory: the directory, absolute or relative to the working directory

    Returns:
        URI of the location, the UUIDv5 of the directory's `file:` IRI
    """
    directory_iri = Path(directory).resolve().as_uri()
    location = URIRef(uuid5(NAMESPACE_URL, directory_iri).urn)
    graph.add((location, RDF.type, PROV.Location))
    # A `Path` has no trailing `/`, which `urljoin` needs to resolve below a directory.
    graph.add((location, PROV.atLocation, URIRef(f"{directory_iri}/")))
    return location


def add_file_entity(
    graph: Graph,
    root: URIRef | None,
    path: str | Path | URIRef,
    generated_by: URIRef | None = None,
    generated_at: datetime | None = None,
    modified_at: datetime | None = None,
    fmt: MediaType | None = None,
    additional_types: Iterable[URIRef] = (),
) -> URIRef:
    """Add a file as a `prov:Entity` at ``path``, which need not exist.

    Absolute URIRefs and HTTP(S)/file URL strings retain their location without
    filesystem conversion, ignoring ``root``.
    A relative ``path`` is located by `add_relative_location` under ``root``, an absolute one at its
    `file:` IRI. A step that read or wrote the file states its hash with `add_file_hash`.

    Parameters:
        graph: RDF graph to add the file to
        root: the location a relative ``path`` is relative to -- from `add_directory_location`,
            `load_pkg_prov`, or the location of the file ``path`` was written in -- or None for an
            absolute ``path``
        path: the file, relative to ``root`` or absolute (`~` expanded)
        generated_by: URI of the activity that generated it, stored as `prov:wasGeneratedBy`
        generated_at: wall-clock datetime when the file was complete, stored as
            `prov:generatedAtTime`
        modified_at: wall-clock datetime when the file last changed, stored as `dcterms:modified`
        fmt: media type of the file, its IRI stored as `dcterms:format`; by default the one
            `MEDIA_TYPE_EXTENSIONS` gives its extension, none if it is not listed
        additional_types: its kinds besides `prov:Entity`

    Returns:
        URI of the file, the UUIDv5 of its location

    Raises:
        ValueError: when ``path`` is relative without ``root``, or a URIRef has no scheme
    """
    if isinstance(path, URIRef):
        if not urlsplit(path).scheme:
            raise ValueError(f"Absolute URI without a scheme: {path}")
        location = path
        suffix = PurePath(urlsplit(path).path).suffix
    elif isinstance(path, str) and urlsplit(path).scheme in ("http", "https", "file"):
        location = URIRef(path)
        suffix = PurePath(urlsplit(path).path).suffix
    else:
        path = Path(path).expanduser()
        if root is None:
            if not path.is_absolute():
                raise ValueError(
                    f"'{path}' is a relative path -- it needs the root it is relative to"
                )
            location = URIRef(path.as_uri())
        else:
            location = add_relative_location(graph, root, path.as_posix())
        suffix = path.suffix
    if fmt is None:
        fmt = MEDIA_TYPE_EXTENSIONS.get(suffix)

    file_id = URIRef(uuid5(NAMESPACE_URL, location).urn)
    add_entity(graph, file_id)
    for type_id in additional_types:
        graph.add((file_id, RDF.type, type_id))
    graph.add((file_id, PROV.atLocation, location))
    if generated_by is not None:
        graph.add((file_id, PROV.wasGeneratedBy, generated_by))
    if generated_at is not None:
        graph.add((file_id, PROV.generatedAtTime, Literal(generated_at)))
    if modified_at is not None:
        graph.add((file_id, DCTERMS.modified, Literal(modified_at)))
    if fmt is not None:
        graph.add((file_id, DCTERMS.format, fmt.iri))
    return file_id


def compute_file_hash(path: Path) -> Literal:
    """The hash of a file's bytes, as `add_file_hash` states it.

    The hash is an RFC 6920 named-information string, `ni:///sha-256;<digest>`, digest base64url
    unpadded: the same bytes have the same string.

    Parameters:
        path: the file to read

    Returns:
        The hash literal
    """
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return Literal(f"ni:///sha-256;{encoded}")


def add_file_hash(graph: Graph, file_id: URIRef, *, check: bool = True) -> None:
    """State the hash of a file's bytes as its `dcterms:identifier`, reading it from its location.

    Parameters:
        graph: RDF graph to add the identifier to
        file_id: URI of the file, from `add_file_entity` on this graph
        check: Verify an existing hash; False recomputes and replaces it.
    """
    path = get_file_path(graph, file_id)
    if path is None:
        raise ValueError(f"File entity '{file_id}' has no location")
    current = compute_file_hash(path)
    recorded = get_file_hash(graph, file_id)
    if check and recorded is not None and current != recorded:
        raise ValueError(f"'{path}' changed since it was recorded as '{file_id}'")
    graph.set((file_id, DCTERMS.identifier, current))


def get_file_hash(graph: Graph, file_id: URIRef) -> Literal | None:
    """The hash of a file's bytes as the graph records it, by `add_file_hash`.

    Parameters:
        graph: RDF graph the file is described in
        file_id: URI of the file

    Returns:
        The hash literal; None when the graph records no hash for the file
    """
    return graph.value(file_id, DCTERMS.identifier)


def capture_file_prov(
    graph: Graph,
    path: str | Path,
    *,
    roots: dict[Path, URIRef],
    captured: dict[Path, URIRef] | None = None,
    allow_missing: bool = False,
    fmt: MediaType | None = None,
    check: bool = True,
) -> URIRef:
    """Record a file's location and hash, reusing known roots and previously captured files.

    A file outside a package root also gets its git revision and repository when it is in a
    repository; a package root's are stated by `load_pkg_prov`.

    Parameters:
        graph: RDF graph receiving provenance.
        path: Local file path, made absolute before lookup; symlinks are not followed.
        roots: Shared directory-to-identity map. Prefer package roots, then the deepest match;
            register a directory root when none matches. Roots must resolve locally for hashing.
        captured: Optional file-path-to-entity map; reuse the first capture without reading again.
        allow_missing: Keep the file location without a hash when the file is missing.
        fmt: Media type, for a file whose extension does not give it; see `add_file_entity`.
        check: Verify existing hashes; False replaces them. Cache hits bypass checking.

    Returns:
        File entity URI.

    Raises:
        FileNotFoundError: When the file is missing and allow_missing is False.
        OSError: When the file cannot be read.
    """
    path = Path(os.path.abspath(Path(path).expanduser()))
    if captured is not None and path in captured:
        return captured[path]

    selected = None
    best_rank = (False, -1)
    for directory, identity in roots.items():
        if not path.is_relative_to(directory):
            continue

        # Prefer package roots, then depth; keep directory roots as a fallback.
        rank = identity.startswith("pkg:"), len(directory.parts)
        if rank <= best_rank:
            continue

        selected = directory, identity
        best_rank = rank

    if selected is None:
        directory = path.parent
        identity = add_directory_location(graph, directory)
        roots[directory] = identity
    else:
        directory, identity = selected

    file_id = add_file_entity(graph, identity, path.relative_to(directory), fmt=fmt)
    try:
        add_file_hash(graph, file_id, check=check)
    except FileNotFoundError:
        if not allow_missing:
            raise

    if not identity.startswith("pkg:"):
        commit, repository, _, dirty = get_git_info(path)
        if commit is not None:
            graph.add((file_id, SDO.identifier, Literal(f"{commit}-dirty" if dirty else commit)))
        if repository is not None:
            graph.add((file_id, SDO.codeRepository, URIRef(repository)))

    if captured is not None:
        captured[path] = file_id
    return file_id


def copy_file_prov(
    dataset: Dataset,
    graph_id: URIRef,
    bundle_id: URIRef,
    file: URIRef,
    target: Path,
    *,
    roots: dict[Path, URIRef],
    activity: URIRef,
) -> URIRef:
    """Copy a file to a path and record the copy as an alternate of the original.

    Parameters:
        dataset: Dataset holding the graph that locates the file and the bundle.
        graph_id: The graph in the dataset stating the file's location and hash.
        bundle_id: The `prov:Bundle` in the dataset receiving the copy's provenance.
        file: File entity to copy.
        target: Path of the copy.
        roots: Shared directory-to-identity map the copy is located under; see `capture_file_prov`.
        activity: Activity the copy `prov:wasGeneratedBy`.

    Returns:
        File entity URI of the copy.

    Raises:
        FileNotFoundError: When the graph does not locate the file, or it is missing on disk.
        ValueError: When the file is not at a `file:` location, or its content no longer has the
            hash recorded for it.
    """
    path = get_file_path(dataset.graph(graph_id), file, check_hash=True)
    if path is None:
        raise FileNotFoundError(f"File entity '{file}' has no location")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
    bundle = dataset.graph(bundle_id)
    add_entity(bundle, file)
    copy = capture_file_prov(bundle, target, roots=roots, check=False)
    bundle.add((copy, PROV.wasGeneratedBy, activity))
    bundle.add((copy, PROV.alternateOf, file))
    return copy


def add_relative_location(graph: Graph, root: URIRef, rel_path: str) -> URIRef:
    """Add a `prov-ext:RelativeLocation`: a path relative to the location it is at.

    It is named by the UUIDv5 of its root and path: a location is a `prov:Entity`, which the PROV
    shapes require to be an IRI, and one place is one location, whatever bytes are there.

    Parameters:
        graph: RDF graph to add the location to
        root: the location the path is relative to
        rel_path: path from the root, `/`-separated; stored percent-encoded as an RFC 3986 relative-path
            reference in `prov-ext:rel-path`, so spaces and `%` survive resolution; a directory's
            ends in `/`, as RFC 3986 drops a base's last segment when resolving against it

    Returns:
        URI of the location

    Raises:
        ValueError: when `rel_path` is absolute
    """
    if PurePath(rel_path).is_absolute():
        raise ValueError(f"'{rel_path}' is not a relative path -- it is absolute")
    encoded_path = quote(rel_path)
    location = URIRef(uuid5(NAMESPACE_URL, f"{root} {encoded_path}").urn)
    for type_id in (URI_PROV_EXT_TYPE_RELATIVE_LOCATION, PROV.Location, PROV.Entity):
        graph.add((location, RDF.type, type_id))
    graph.add((location, URI_PROV_EXT_PRED_REL_PATH, Literal(encoded_path, datatype=XSD.anyURI)))
    graph.add((location, PROV.atLocation, root))
    return location


def create_bundle(dataset: Dataset, agent_id: URIRef) -> URIRef:
    """Add a new bundle to a dataset: a named graph holding one tool's provenance.

    The bundle is a `prov:Bundle` named by a fresh `urn:uuid:` and attributed to the tool.

    Parameters:
        dataset: the dataset to add the bundle to
        agent_id: URI of the tool writing the bundle, stored as `prov:wasAttributedTo`

    Returns:
        URI of the bundle; `dataset.graph(bundle_id)` is the graph to add its provenance to
    """
    bundle_id = URIRef(uuid4().urn)
    bundle = dataset.graph(bundle_id)
    bundle.add((bundle_id, RDF.type, PROV.Bundle))
    bundle.add((bundle_id, PROV.wasAttributedTo, agent_id))
    return bundle_id


def resolve_location(graph: Graph, location: Node) -> URIRef:
    """The IRI a location resolves to.

    Recursive: follows `prov:atLocation` up to a root, then joins each `prov-ext:rel-path` onto
    it on the way back (RFC 3986: below a directory, beside a file). A package with its own
    `prov:atLocation`, a repository at its checkout, follows it too. A root resolves to:

    - a `ros:Package`: its share directory, found in the ament index by its `schema:name`
    - any other package: the directory its Python package of that name imports from
    - a plain IRI: itself

    Parameters:
        graph: RDF graph the location is described in
        location: the location, e.g. the `prov:atLocation` of an entity

    Returns:
        IRI the location resolves to; a directory's ends in `/`

    Raises:
        ValueError: when the location is neither an IRI nor resolves to one, e.g. a blank node
            or literal
    """
    # A relative location, a directory, or a repository at its checkout. A directory or a
    # repository has no rel-path, and an empty one joins to the root itself.
    root = graph.value(location, PROV.atLocation)
    if isinstance(root, URIRef):
        rel_path = graph.value(location, URI_PROV_EXT_PRED_REL_PATH, default=Literal(""))
        return URIRef(urljoin(resolve_location(graph, root), str(rel_path)))
    # ROS package. A `Path` has no trailing `/`, which `urljoin` needs for a directory.
    if (location, RDF.type, URI_ROS_TYPE_PACKAGE) in graph:
        # Imported here: only a file in a ROS package needs ROS.
        from ament_index_python.packages import get_package_share_directory

        name = str(graph.value(location, SDO.name))
        return URIRef(f"{Path(get_package_share_directory(name)).as_uri()}/")
    # Python package, by its import name.
    if (location, RDF.type, URI_SPDX_SW_TYPE_PACKAGE) in graph:
        name = str(graph.value(location, SDO.name))
        return URIRef(f"{Path(str(resources.files(name))).as_uri()}/")
    # An absolute path is a `prov:Location` itself, not linked via `prov:atLocation`.
    if isinstance(location, URIRef):
        return location
    raise ValueError(f"location '{location}' is neither an IRI nor a relative location")


def get_file_path(graph: Graph, node: Node, *, check_hash: bool = False) -> Path | None:
    """The local file a node is at, its `prov:atLocation` resolved by `resolve_location`.

    Parameters:
        graph: RDF graph the node is described in
        node: the node, e.g. a file entity
        check_hash: Verify any recorded hash against current bytes before returning the path.

    Returns:
        Path of the file; None when the node has no location, regardless of checking.
        Without a recorded hash, checking resolves the path without hashing.

    Raises:
        ValueError: when the location is not local, or a recorded hash differs.
        FileNotFoundError: when checking is enabled and a file with a recorded hash is missing.
    """
    location = graph.value(node, PROV.atLocation)
    if location is None:
        return None
    resolved = resolve_location(graph, location)
    scheme = urlsplit(resolved).scheme
    if scheme != "file":
        raise ValueError(
            f"'{node}' is at '{resolved}' -- a '{scheme}:' IRI, not a local `file:` path"
        )
    path = path_from_file_url(str(resolved))
    if check_hash:
        recorded = get_file_hash(graph, node)
        if recorded is not None and compute_file_hash(path) != recorded:
            raise ValueError(f"'{path}' changed since it was recorded as '{node}'")
    return path


def get_linked_file_path(
    graph: Graph, node_id: URIRef, predicate: URIRef
) -> tuple[None, None] | tuple[IdentifiedNode, Path | None]:
    """Resolve the local file linked from a node through a supplied predicate.

    Parameters:
        graph: RDF graph describing the node and linked file
        node_id: URI of node linking to the file entity
        predicate: relation to follow, e.g. `dcterms:source` or `prov:wasDerivedFrom`

    Returns:
        Linked file entity (URIRef or BNode) and its local path. Returns (None, None) when the link
        is absent, or (file_id, None) when the linked entity has no location.
        Callers must unpack the result and check the path, not the tuple's truth value.

    Raises:
        TypeError: when the linked file entity is not a URIRef or BNode
        ValueError: when the linked location cannot resolve to a local file
    """
    file_id = graph.value(node_id, predicate)
    if file_id is None:
        return None, None

    if not isinstance(file_id, IdentifiedNode):
        raise TypeError(f"file entity not an IdentifiedNode: {file_id}")

    return file_id, get_file_path(graph, file_id)


def add_agent(
    graph: Graph,
    agent_id: URIRef,
    additional_types: Iterable[URIRef],
    name: str | None = None,
    acted_on_behalf_of: URIRef | None = None,
) -> None:
    """Add a `prov:Agent` of the given kinds.

    Parameters:
        graph: RDF graph to add the agent to
        agent_id: URI of the agent
        additional_types: its kinds besides `prov:Agent`, e.g. `prov:SoftwareAgent` or `prov:Person`
        name: stored as `schema:name`, which a software agent must carry
        acted_on_behalf_of: URI of the agent this one acted for, stored as `prov:actedOnBehalfOf`
    """
    graph.add((agent_id, RDF.type, PROV.Agent))
    for type_id in additional_types:
        graph.add((agent_id, RDF.type, type_id))
    if name is not None:
        graph.add((agent_id, SDO.name, Literal(name)))
    if acted_on_behalf_of is not None:
        graph.add((agent_id, PROV.actedOnBehalfOf, acted_on_behalf_of))


def add_activity(
    graph: Graph,
    activity_id: URIRef,
    additional_types: Iterable[URIRef],
    used: Iterable[URIRef],
    agent_id: URIRef,
    started: URIRef,
    ended: URIRef | None = None,
) -> None:
    """Add a `prov:Activity` of the given kinds: what it used, who ran it and when.

    The used entities and boundary instants are caller-owned nodes and are not typed here.
    Create the instants separately with the helpers in ``rdf_utils.models.time``.

    Parameters:
        graph: RDF graph to add the activity to
        activity_id: URI of the activity
        additional_types: its kinds besides `prov:Activity`, e.g. `URI_PROV_EXT_TYPE_EXECUTION`
        used: URIs of the entities the activity used
        agent_id: URI of the agent the activity is associated with
        started: URI of the start instant, linked with `time:hasBeginning`
        ended: URI of the end instant, linked with `time:hasEnd`; None while still running
    """
    graph.add((activity_id, RDF.type, PROV.Activity))
    for type_id in additional_types:
        graph.add((activity_id, RDF.type, type_id))
    for entity_id in used:
        graph.add((activity_id, PROV.used, entity_id))
    graph.add((activity_id, PROV.wasAssociatedWith, agent_id))
    graph.add((activity_id, TIME.hasBeginning, started))
    if ended is not None:
        graph.add((activity_id, TIME.hasEnd, ended))


def parse_git_repo_url(url: str) -> SplitResult:
    """Normalize a Git remote or local checkout path and parse its URL.

    Parameters:
        url: repository URL, scp-style Git remote or local path

    Returns:
        Parsed repository URL, with remote ``.git`` suffixes removed
    """
    if "://" in url:
        # https://host/org/repo.git -> https://host/org/repo; file: URLs stay unchanged.
        normalized = url if url.startswith("file:") else url.removesuffix(".git")
    else:
        host, sep, path = url.partition(":")
        # Git recognizes scp syntax only when no slash precedes the colon.
        if not sep or "/" in host or len(host) == 1:
            # /srv/repo.git -> file:///srv/repo.git (preserve local directory names).
            normalized = Path(url).resolve().as_uri()
        elif path.startswith("/"):
            # git@host:/srv/repo.git -> ssh://git@host/srv/repo.
            normalized = f"ssh://{host}{quote(path.removesuffix('.git'), safe='/')}"
        else:
            # git@host:org/repo.git -> https://host/org/repo.
            normalized = (
                f"https://{host.rpartition('@')[2]}/{quote(path.removesuffix('.git'), safe='/')}"
            )
    return urlsplit(normalized)


def get_pkg_url(
    name: str,
    version: str | None,
    origin: dict,
    revision: str | None = None,
    repository: str | None = None,
) -> URIRef:
    """Build a package URL from its recorded installation origin.

    See [ECMA-427](https://github.com/Ecma-TC54/ECMA-427) for complete specification.

    Parameters:
        name: distribution name of the package
        version: installed distribution version, if known
        origin: PEP 610 direct URL metadata, or an empty mapping for an index install
        revision: source revision without a dirty suffix
        repository: normalized source repository URL, if known

    Returns:
        Package URL as a URIRef, using the git, pypi or generic type
    """
    vcs = origin.get("vcs_info", {}).get("vcs", "git")
    if vcs != "git":
        raise NotImplementedError(f"Unsupported version control system: {vcs}")
    commit = revision
    source = parse_git_repo_url(repository) if repository else None
    # Editable/VCS install with a hosted origin: pkg:git/github.com/secorolab/rdflib@<commit>.
    if source and source.hostname and source.path.strip("/"):
        host = source.hostname
        if source.port is not None:
            host += f":{source.port}"
        purl = PackageURL(
            type="git",
            namespace=host,
            name=unquote(source.path.strip("/")),
            version=commit,
            subpath=origin.get("subdirectory"),
        )
    else:
        # Index: pkg:pypi/rdflib@7.6.0; direct install without a hosted Git origin: pkg:generic/...
        package_type = "generic" if origin else "pypi"
        package_name = name
        if package_type == "pypi":
            # PyPI normalization: My_Package.Name becomes my-package-name.
            package_name = re.sub(r"[-_.]+", "-", package_name).lower()
        qualifiers = {}
        if repository:
            qualifiers["vcs_url"] = f"git+{repository}" + (f"@{commit}" if commit else "")
        purl = PackageURL(
            type=package_type,
            name=package_name,
            version=version,
            qualifiers=qualifiers,
            subpath=origin.get("subdirectory"),
        )
    # packageurl-python does not yet support Git purl validation
    if purl.type != "git":
        errors = [
            message.message
            for message in purl.validate()
            if message.severity == ValidationSeverity.ERROR
        ]
        if errors:
            raise ValueError("Invalid package URL: " + "; ".join(errors))
    return URIRef(purl.to_string())


def path_from_file_url(url: str) -> Path:
    """The local path a `file:` URL names.

    From Python 3.13 `Path.from_uri` decodes it; before, it is decoded by hand.

    Parameters:
        url: the `file:` URL, percent-encoded as RFC 8089 writes it

    Returns:
        Path with percent-escapes decoded; a URL with a host is a Windows UNC share
    """
    if sys.version_info >= (3, 13):
        return Path.from_uri(url)
    parsed = urlsplit(url)
    return Path(url2pathname(f"//{parsed.netloc}{parsed.path}" if parsed.netloc else parsed.path))


def get_git_info(path: Path) -> tuple[str | None, str | None, str | None, bool]:
    """Read a checkout's revision, repository and relative source path.

    Parameters:
        path: any path inside the worktree, or a symlink to one; the repository owning it is the
            one read

    Returns:
        Revision, repository URL, POSIX subpath and dirty flag. The subpath is None
        at the worktree root or without a worktree. Without a committed repository,
        returns (None, None, None, False).
    """
    path = path.resolve()
    try:
        with Repo(path, search_parent_directories=True) as repo:
            # A repository without a commit has no HEAD to read.
            commit = repo.head.commit.hexsha
            dirty = repo.is_dirty(untracked_files=True)
            remote = next((url for r in repo.remotes if r.name == "origin" for url in r.urls), None)
            subpath = None
            if repo.working_tree_dir is not None:
                relative = path.relative_to(Path(repo.working_tree_dir).resolve())
                if relative != Path("."):
                    subpath = relative.as_posix()
    except (InvalidGitRepositoryError, NoSuchPathError, ValueError, GitCommandError):
        return None, None, None, False

    return commit, parse_git_repo_url(remote).geturl() if remote else None, subpath, dirty


@dataclass(frozen=True, kw_only=True)
class PackageInfo:
    """Software package identity and source metadata.

    Parameters:
        name: Python import or ROS package name used to resolve resources.
        purl: Package URL identifying the software package.
        distrib_name: Installed distribution name, or None when unknown.
        version: Installed version, when available.
        revision: Source revision, when available.
        repository: Source repository URL, when available.
        dirty: Whether the source checkout has uncommitted changes.
        directory: Python resource or ROS share directory, or None when unavailable.
    """

    name: str
    purl: URIRef
    distrib_name: str | None = None
    version: str | None = None
    revision: str | None = None
    repository: str | None = None
    dirty: bool = False
    directory: Path | None = None


@cache
def get_py_pkg_info(name: str) -> PackageInfo:
    """Read distribution metadata and source identity for a Python import package.

    Results are cached per process at first lookup; cache_clear() refreshes the snapshot.
    Names without Python distribution metadata receive a generic package identity; metadata
    from other package managers is not queried.

    Parameters:
        name: Python import package, e.g. `scene_dsl` (not the distribution name `scene-dsl`) or
              `ruamel.yaml` in a namespace package. Resolved to its owning distribution through
              installed metadata.

    Returns:
        Package identity and metadata, with a generic identity when no distribution is found.

    Raises:
        ValueError: When an import name belongs to multiple distributions, or names a subpackage
            of a regular package, e.g. `dateutil.parser`.
    """
    directory = None
    try:
        spec = util.find_spec(name)
    except ModuleNotFoundError:
        spec = None

    if spec is not None and spec.submodule_search_locations is not None:
        # A regular parent package, e.g. dateutil, has an origin (its __init__.py); a namespace
        # parent, e.g. ruamel, has none.
        parts = name.split(".")
        for i in range(1, len(parts)):
            parent = ".".join(parts[:i])
            parent_spec = util.find_spec(parent)
            if parent_spec is not None and parent_spec.origin is not None:
                raise ValueError(f"{name!r} is a subpackage of the regular package {parent!r}")
        resource = resources.files(name)
        if isinstance(resource, Path):
            with resources.as_file(resource) as package_dir:
                directory = package_dir.resolve()

    owners = sorted(set(packages_distributions().get(name.partition(".")[0], [])))
    if len(owners) > 1:
        raise ValueError(f"Import {name!r} belongs to multiple distributions: {', '.join(owners)}")

    # If no distribution is listed for this import, try its name directly (needed by some editable installs).
    lookup = owners[0] if owners else name.partition(".")[0]
    try:
        package = distribution(lookup)
    except PackageNotFoundError:
        return PackageInfo(
            name=name, purl=URIRef(f"pkg:generic/{quote(name, safe='')}"), directory=directory
        )

    # PEP 610: pip records where a package was installed from, if not from an index.
    origin = json.loads(package.read_text("direct_url.json") or "{}")
    if origin.get("dir_info", {}).get("editable"):
        project = path_from_file_url(origin["url"]) / origin.get("subdirectory", "")
        revision, repository, subpath, dirty = get_git_info(project)
        if revision is not None:
            origin["subdirectory"] = subpath
        purl = get_pkg_url(package.name, package.version, origin, revision, repository)
        return PackageInfo(
            name=name,
            purl=purl,
            distrib_name=package.name,
            version=package.version,
            revision=revision,
            repository=repository,
            dirty=dirty,
            directory=directory,
        )

    if "vcs_info" in origin:
        revision = origin["vcs_info"]["commit_id"]
        repository = parse_git_repo_url(origin["url"]).geturl()
        purl = get_pkg_url(package.name, package.version, origin, revision, repository)
        return PackageInfo(
            name=name,
            purl=purl,
            distrib_name=package.name,
            version=package.version,
            revision=revision,
            repository=repository,
            directory=directory,
        )

    return PackageInfo(
        name=name,
        purl=get_pkg_url(package.name, package.version, origin),
        distrib_name=package.name,
        version=package.version,
        directory=directory,
    )


def get_ros_pkg_info(name: str) -> PackageInfo:
    """Read a ROS package's version and share directory through the optional ament index.

    With `colcon build --symlink-install`, also read the git revision and repository of its source.

    Parameters:
        name: ROS package name, as registered in the ament index.

    Returns:
        ROS PURL, version, share directory and any source git info. If ament or the package is
        unavailable, return an unversioned ROS identity with no directory.

    Raises:
        OSError: When an available package's manifest cannot be read.
        ElementTree.ParseError: When its package.xml is malformed.
    """
    from xml.etree import ElementTree

    try:
        from ament_index_python.packages import get_package_share_directory

        directory = Path(get_package_share_directory(name)).resolve()
    # ament's PackageNotFoundError is a KeyError; ament itself is optional.
    except (ImportError, KeyError):
        directory = None
    version = revision = repository = None
    dirty = False
    if directory is not None:
        manifest = directory / "package.xml"
        version = ElementTree.parse(manifest).findtext("version")
        if version is not None:
            version = version.strip() or None
        # Only `--symlink-install` links package.xml to its source; a normal install may be inside
        # an unrelated repository.
        if manifest.is_symlink():
            revision, repository, _, dirty = get_git_info(manifest)
    return PackageInfo(
        name=name,
        purl=URIRef(PackageURL(type="ros", name=name, version=version).to_string()),
        version=version,
        revision=revision,
        repository=repository,
        dirty=dirty,
        directory=directory,
    )


def load_pkg_prov(
    graph: Graph,
    info: PackageInfo,
    *,
    location: URIRef | None = None,
    additional_types: Iterable[URIRef] = (),
) -> None:
    """Record a package's software identity and source metadata.

    Construct `PackageInfo` directly to describe software from other package managers.
    The package is also a `prov:Location` for relative files. Without an explicit location,
    `resolve_location` finds resources using info.name, the Python import or ROS package name.

    Parameters:
        graph: RDF graph receiving provenance.
        info: Package identity and metadata, obtained from a package lookup or constructed directly.
        location: Optional location of the package, stored as `prov:atLocation`.
        additional_types: Additional package types, e.g. `ros:Package`.
    """
    types = (PROV.SoftwareAgent, URI_SPDX_SW_TYPE_PACKAGE, PROV.Location, *additional_types)
    add_agent(graph, info.purl, types, info.name)
    if info.version is not None:
        graph.add((info.purl, SDO.softwareVersion, Literal(info.version)))
    if info.revision is not None:
        revision = f"{info.revision}-dirty" if info.dirty else info.revision
        graph.add((info.purl, SDO.identifier, Literal(revision)))
    if info.repository is not None:
        graph.add((info.purl, SDO.codeRepository, URIRef(info.repository)))
    if location is not None:
        graph.add((info.purl, PROV.atLocation, location))


def load_py_pkg_prov(
    graph: Graph,
    name: str,
    *,
    location: URIRef | None = None,
    additional_types: Iterable[URIRef] = (),
) -> PackageInfo:
    """Look up a Python import package and record its provenance.

    Names without Python distribution metadata are recorded with a generic identity.

    Parameters:
        graph: RDF graph receiving provenance.
        name: Python import name, e.g. `scene_dsl`, not `scene-dsl`.
        location: Optional package location, stored as `prov:atLocation`.
        additional_types: Additional package types.

    Returns:
        The package metadata recorded in the graph.
    """
    info = get_py_pkg_info(name)
    load_pkg_prov(graph, info, location=location, additional_types=additional_types)
    return info


def create_pkg_bundle(dataset: Dataset, name: str) -> tuple[URIRef, PackageInfo]:
    """Create a bundle for a Python package in a dataset, stating the package as its agent.

    The package, named by its purl, is the agent, though PROV-DM 2.2.1.1 defines a software agent
    as running software. Use `create_bundle` when the agent is described some other way, e.g. as
    a ROS package.

    Parameters:
        dataset: the dataset to add the bundle to
        name: Python import name, e.g. `scene_dsl`, not `scene-dsl`

    Returns:
        The ID of the bundle and the package; pass its purl to `record_model_to_graph` and
        the package to `record_graph_to_text`
    """
    info = get_py_pkg_info(name)
    bundle_id = create_bundle(dataset, info.purl)
    load_pkg_prov(dataset.graph(bundle_id), info)
    return bundle_id, info


def load_ros_pkg_prov(
    graph: Graph,
    name: str,
    *,
    location: URIRef | None = None,
    additional_types: Iterable[URIRef] = (),
) -> PackageInfo:
    """Look up a ROS package and record its provenance, including its `ros:Package` type.

    Parameters:
        graph: RDF graph receiving provenance.
        name: ROS package name, as registered in the ament index.
        location: Optional package location, stored as `prov:atLocation`.
        additional_types: Additional types besides `ros:Package`.

    Returns:
        The package metadata recorded in the graph.
    """
    info = get_ros_pkg_info(name)
    load_pkg_prov(
        graph, info, location=location, additional_types=(URI_ROS_TYPE_PACKAGE, *additional_types)
    )
    return info


def load_transformation_prov(
    graph: Graph,
    sources: Collection[URIRef],
    targets: Collection[URIRef],
    pkg_id: URIRef,
    *,
    activity_id: URIRef | None = None,
    started: URIRef | datetime,
    ended: URIRef | datetime | None = None,
    influenced: Collection[URIRef] = (),
) -> URIRef:
    """Record a transformation, deriving every target from every source.

    The transformation shape requires at least one generated target. Datetime boundaries
    create wall-clock instant nodes, reusing the activity's boundary IDs on repeated calls;
    URI boundaries refer to existing instants.

    Parameters:
        graph: RDF graph receiving provenance
        activity_id: URI of the transformation; a fresh UUID URI is created when omitted
        sources: Reusable collection of source entity URIs, e.g. a list, tuple or set
        targets: Collection of generated target entity URIs
        pkg_id: URI of the software package that ran the transformation
        started: Start instant URI or timezone-aware datetime
        ended: End instant URI or timezone-aware datetime; None while still running
        influenced: Collection of additional target entity URIs influenced by the activity

    Returns:
        Transformation activity URI.

    Raises:
        ValueError: When a datetime boundary has no timezone.
    """
    if activity_id is None:
        activity_id = URIRef(uuid4().urn)
    if isinstance(started, datetime):
        start_id = graph.value(activity_id, TIME.hasBeginning)
        started = add_wall_instant(graph, started, instant_id=start_id)
    if isinstance(ended, datetime):
        end_id = graph.value(activity_id, TIME.hasEnd)
        ended = add_wall_instant(graph, ended, instant_id=end_id)

    add_activity(
        graph, activity_id, (URI_PROV_EXT_TYPE_TRANSFORMATION,), sources, pkg_id, started, ended
    )
    for relation, entities in (
        (PROV.wasGeneratedBy, targets),
        (PROV.wasInfluencedBy, influenced),
    ):
        for target in entities:
            add_entity(graph, target)
            graph.add((target, relation, activity_id))
            for source in sources:
                graph.add((target, PROV.wasDerivedFrom, source))

    return activity_id


def record_graph_to_text(
    dataset: Dataset,
    graph_id: URIRef,
    bundle_id: URIRef,
    info: PackageInfo,
    render_text: Callable[[Graph], str],
    output_file: str | Path,
    source_files: Iterable[str | Path] = (),
    roots: dict[Path, URIRef] | None = None,
) -> None:
    """Write the text of a graph in a dataset to a file and add how it was made to a bundle.

    Parameters:
        dataset: the dataset holding the graph and the bundle
        graph_id: the graph to write, e.g. from `record_model_to_graph`
        bundle_id: the `prov:Bundle` in the dataset to record in
        info: the package that writes the text, from `create_pkg_bundle`
        render_text: renders the text of the graph, e.g. from a template
        output_file: the file to write the text to
        source_files: the files `render_text` reads besides the graph, e.g. its template; one
            in the package is located under its purl, any other by `capture_file_prov`
        roots: shared directory-to-identity map the sources and the output are located under,
            with the package's directory added; see `capture_file_prov`

    Raises:
        FileNotFoundError: when a source file is missing; nothing is written
    """
    bundle = dataset.graph(bundle_id)
    output_file = Path(output_file).resolve()
    roots = {} if roots is None else roots
    if info.directory is not None:
        roots.setdefault(info.directory, info.purl)
    started = datetime.now(UTC)
    sources = {capture_file_prov(bundle, path, roots=roots) for path in source_files}
    output_file.write_text(render_text(dataset.graph(graph_id)))

    add_entity(bundle, graph_id)
    output_id = capture_file_prov(bundle, output_file, roots=roots, check=False)
    sources.add(graph_id)
    load_transformation_prov(
        bundle, sources, [output_id], info.purl, started=started, ended=datetime.now(UTC)
    )


def load_sampling_prov(
    graph: Graph,
    activity_id: URIRef | None,
    used: Iterable[URIRef],
    generated: Iterable[URIRef],
    quantity_id: URIRef,
    agent_id: URIRef,
    started: URIRef | datetime,
    ended: URIRef | datetime | None = None,
) -> URIRef:
    """Add a `prov-ext:Generalization` that sampled a quantity into generated entities.

    Parameters:
        graph: RDF graph to add the sampling to
        activity_id: Sampling URI, or None to create a fresh UUID URI
        used: URIs of the entities used besides the quantity, e.g. the model
        generated: URIs of the sampled entities; typed as `prov:Entity` here
        quantity_id: URI of the sampled quantity; typed as prov:Entity here
        agent_id: URI of the agent that ran the sampling
        started: Start instant URI or timezone-aware datetime
        ended: End instant URI or timezone-aware datetime; None while still running
    Returns:
        Sampling activity URI. Generated entities specialize the sampled quantity.
    """
    if activity_id is None:
        activity_id = URIRef(uuid4().urn)
    if isinstance(started, datetime):
        start_id = graph.value(activity_id, TIME.hasBeginning)
        started = add_wall_instant(graph, started, instant_id=start_id)
    if isinstance(ended, datetime):
        end_id = graph.value(activity_id, TIME.hasEnd)
        ended = add_wall_instant(graph, ended, instant_id=end_id)
    add_entity(graph, quantity_id)
    for entity_id in generated:
        add_entity(graph, entity_id)
        graph.add((entity_id, PROV.wasGeneratedBy, activity_id))
        graph.add((entity_id, PROV.specializationOf, quantity_id))
    add_activity(
        graph,
        activity_id,
        (URI_PROV_EXT_TYPE_GENERALIZATION,),
        [*used, quantity_id],
        agent_id,
        started,
        ended,
    )

    return activity_id


def load_execution_prov(
    graph: Graph,
    activity_id: URIRef,
    used: Iterable[URIRef],
    pkg_id: URIRef,
    started: URIRef,
    ended: URIRef | None = None,
) -> None:
    """Add a `prov-ext:Execution` of the used entities by a software package.

    Parameters:
        graph: RDF graph to add the execution to
        activity_id: URI of the execution
        used: URIs of the entities executed, e.g. an executable and its configuration
        pkg_id: URI of the software package that executed them
        started: URI of the start instant
        ended: URI of the end instant, None while still running
    """
    add_activity(
        graph,
        activity_id,
        (URI_PROV_EXT_TYPE_EXECUTION,),
        used,
        pkg_id,
        started,
        ended,
    )


def capture_resolved_source_prov(
    graph: Graph,
    source: str | Path | URIRef,
    *,
    resolver: OpenerDirector | None = None,
    roots: dict[Path, URIRef],
    captured: dict[Path, URIRef] | None = None,
    check: bool = True,
) -> URIRef:
    """Capture a loaded source using available resolver metadata, without downloading.

    Hashes identify the local copy, linked to the URL with prov:alternateOf. Existing
    local files also receive Git metadata. Remote-only sources retain URL identity
    without a hash. The resolver reports the latest open's outcome.

    Parameters:
        graph: Destination provenance graph.
        source: Filesystem path or source URI.
        resolver: Opener used to load the source; only IriToFileResolver provides local metadata.
        roots: Shared local directory-to-identity mapping for file capture.
        check: Verify existing hashes; False replaces them. Cache hits bypass checking.
        captured: Optional map of previously captured local files.

    Returns:
        Captured source entity URI.
    """
    if isinstance(source, Path) or Path(source).is_absolute():
        return capture_file_prov(graph, source, roots=roots, captured=captured, check=check)

    scheme = urlsplit(source).scheme
    if not scheme or scheme == "file":
        path = path_from_file_url(source) if scheme == "file" else Path(source)
        return capture_file_prov(graph, path, roots=roots, captured=captured, check=check)

    if isinstance(resolver, IriToFileResolver):
        local_path, downloaded = resolver.opened_sources.get(str(source), (None, False))
    else:
        local_path, downloaded = (None, False)

    iri = URIRef(source)
    remote = add_file_entity(graph, None, iri)

    if local_path is None:
        return remote

    if downloaded:
        local = add_file_entity(graph, None, local_path)
        add_file_hash(graph, local, check=check)
    else:
        local = capture_file_prov(graph, local_path, roots=roots, captured=captured, check=check)

    if local != remote:
        graph.add((local, PROV.alternateOf, remote))

    return remote if downloaded else local


def add_resolver_prov(
    graph: Graph,
    resolver: OpenerDirector | None,
    activity_id: URIRef,
    *,
    roots: dict[Path, URIRef],
    captured: dict[Path, URIRef] | None = None,
) -> None:
    """Capture recorded resolver sources and link them to an existing loading activity.

    Parameters:
        graph: Destination provenance graph.
        resolver: Opener whose recorded sources are captured; other openers are ignored.
        activity_id: Existing loading activity that used the recorded sources.
        roots: Shared local directory-to-identity mapping.
        captured: Shared file-path-to-entity mapping to avoid repeated local capture.
    """
    if not isinstance(resolver, IriToFileResolver):
        return
    for iri in resolver.opened_sources:
        source = capture_resolved_source_prov(
            graph, iri, resolver=resolver, roots=roots, captured=captured
        )
        graph.add((activity_id, PROV.used, source))
    agent = load_py_pkg_prov(graph, "rdf_utils").purl
    graph.add((activity_id, PROV.wasAssociatedWith, agent))
