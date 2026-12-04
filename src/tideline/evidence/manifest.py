"""What is in a pack, and the one digest that stands for all of it (feature M9).

The manifest is the hinge of the whole feature. Every file in a pack is listed with its size and
its sha256; the manifest itself is canonical JSON; the signature is over the manifest's digest.
That gives three separate checks a verifier can make without us:

1. does each file still hash to what the manifest says (nothing was swapped);
2. does the manifest hash to the digest that was signed (nothing was added or removed);
3. does the signature verify under the key id in the pack (it came from us).

Two properties are load-bearing and both are tested. **The digest covers the file list, not the
file order**: entries are sorted by path, so two packs built from the same evidence by two
processes produce the same digest. And **the manifest records what produced the pack** - the rule
version, the scoring policy, the screening policy, the list snapshot hashes - because a pack that
cannot say which version of the rules it reflects is not reproducible, whatever its digest says.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from tideline.common.errors import TidelineError
from tideline.common.hashing import canonical_json, sha256_hex
from tideline.common.timeutil import iso

#: The manifest schema version. A verifier reads this first and nothing else is guaranteed.
MANIFEST_VERSION: Final[str] = "tideline-manifest/1"

#: The file every pack carries the manifest as.
MANIFEST_NAME: Final[str] = "manifest.json"

#: And the signature.
SIGNATURE_NAME: Final[str] = "signature.json"


class ManifestError(TidelineError):
    """A manifest could not be built or did not check out."""

    code = "manifest_error"


@dataclass(frozen=True, slots=True)
class FileEntry:
    """One file in a pack."""

    path: str
    size_bytes: int
    sha256: str
    media_type: str = "application/octet-stream"
    #: What this file is for, in a sentence a person who has never seen a pack can read.
    description: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form written into the manifest."""
        return {
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "media_type": self.media_type,
            "description": self.description,
        }


def entry_for(
    path: str,
    content: bytes,
    *,
    media_type: str = "application/octet-stream",
    description: str = "",
) -> FileEntry:
    """Return the manifest entry for a file's bytes."""
    return FileEntry(
        path=path,
        size_bytes=len(content),
        sha256=sha256_hex(content),
        media_type=media_type,
        description=description,
    )


@dataclass(frozen=True, slots=True)
class Provenance:
    """Which versions of which rules produced the evidence in a pack.

    A pack whose numbers cannot be traced to a rule version is a screenshot. Every field here is
    a version or a hash that a reader can use to ask "and what did that say at the time".
    """

    rule_version: str = ""
    scoring_policy: str = ""
    screening_policy: str = ""
    #: Snapshot hashes of the sanctions lists the evidence was drawn from, by list id.
    list_snapshots: Mapping[str, str] = field(default_factory=dict)
    #: Anything in the pack fitted to generated labels, named outright.
    synthetic_components: Sequence[str] = field(default_factory=tuple)
    software_version: str = ""

    def to_row(self) -> dict[str, Any]:
        """Return the row form."""
        return {
            "rule_version": self.rule_version,
            "scoring_policy": self.scoring_policy,
            "screening_policy": self.screening_policy,
            "list_snapshots": dict(sorted(self.list_snapshots.items())),
            "synthetic_components": sorted(self.synthetic_components),
            "software_version": self.software_version,
        }


@dataclass(frozen=True, slots=True)
class Manifest:
    """The list of what is in a pack, and the context it was made in."""

    pack_id: str
    subject_kind: str
    subject_key: str
    tenant_id: str
    #: Valid time the pack is about, and the system time it reflects what we believed at.
    as_of_ms: int
    known_at_ms: int
    generated_at_ms: int
    generated_by: str
    files: tuple[FileEntry, ...] = ()
    provenance: Provenance = field(default_factory=Provenance)
    #: What this pack does not cover, carried in the pack itself rather than in a sales document.
    caveats: tuple[str, ...] = ()
    version: str = MANIFEST_VERSION

    def __post_init__(self) -> None:
        """Check the manifest is usable.

        Raises:
            ManifestError: if it lists no files, or lists one path twice. A duplicate path makes
                the digest ambiguous: two different files could both claim it.
            ManifestError: if the pack has no subject, since a pack about nothing cannot be
                checked against anything.
        """
        if not self.files:
            raise ManifestError("a pack with no files is not evidence", pack_id=self.pack_id)
        paths = [item.path for item in self.files]
        if len(set(paths)) != len(paths):
            duplicated = sorted({name for name in paths if paths.count(name) > 1})
            raise ManifestError("two files claim the same path", paths=duplicated)
        if not self.subject_key.strip():
            raise ManifestError("a pack must say what it is about", pack_id=self.pack_id)

    @property
    def ordered_files(self) -> tuple[FileEntry, ...]:
        """The files sorted by path, which is the order the digest is taken over."""
        return tuple(sorted(self.files, key=lambda item: item.path))

    @property
    def total_bytes(self) -> int:
        """How large the pack's contents are."""
        return sum(item.size_bytes for item in self.files)

    def to_row(self) -> dict[str, Any]:
        """Return the manifest as the mapping that is serialised and signed."""
        return {
            "version": self.version,
            "pack_id": self.pack_id,
            "subject": {"kind": self.subject_kind, "key": self.subject_key},
            "tenant_id": self.tenant_id,
            "as_of_ms": self.as_of_ms,
            "as_of": iso(self.as_of_ms),
            "known_at_ms": self.known_at_ms,
            "known_at": iso(self.known_at_ms),
            "generated_at_ms": self.generated_at_ms,
            "generated_at": iso(self.generated_at_ms),
            "generated_by": self.generated_by,
            "provenance": self.provenance.to_row(),
            "caveats": list(self.caveats),
            "files": [item.to_row() for item in self.ordered_files],
            "total_bytes": self.total_bytes,
        }

    def to_bytes(self) -> bytes:
        """Return the canonical JSON that goes in the pack and is hashed."""
        return canonical_json(self.to_row())

    def digest(self) -> str:
        """Return the sha256 of the canonical manifest: the thing that gets signed."""
        return sha256_hex(self.to_bytes())


def verify_files(manifest: Manifest, contents: Mapping[str, bytes]) -> tuple[str, ...]:
    """Return the paths that do not match the manifest, empty when everything checks out.

    Reported rather than raised, because a verifier wants the whole list: "the PDF was replaced"
    and "every file was replaced" call for quite different conversations.
    """
    problems: list[str] = []
    for entry in manifest.ordered_files:
        body = contents.get(entry.path)
        if body is None:
            problems.append(f"{entry.path}: missing from the pack")
            continue
        if len(body) != entry.size_bytes:
            problems.append(f"{entry.path}: size is {len(body)}, manifest says {entry.size_bytes}")
            continue
        if sha256_hex(body) != entry.sha256:
            problems.append(f"{entry.path}: digest does not match the manifest")
    extra = sorted(set(contents) - {item.path for item in manifest.ordered_files})
    problems.extend(f"{path}: in the pack but not in the manifest" for path in extra)
    return tuple(problems)


def manifest_from_row(row: Mapping[str, Any]) -> Manifest:
    """Rebuild a manifest from the row form, so a verifier can recompute its digest.

    Raises:
        ManifestError: if the document is not a manifest this version understands.
    """
    if str(row.get("version") or "") != MANIFEST_VERSION:
        raise ManifestError(
            "this manifest was written by a version this build does not read",
            found=row.get("version"),
            expected=MANIFEST_VERSION,
        )
    subject = row.get("subject") or {}
    provenance = row.get("provenance") or {}
    return Manifest(
        pack_id=str(row.get("pack_id") or ""),
        subject_kind=str(subject.get("kind") or ""),
        subject_key=str(subject.get("key") or ""),
        tenant_id=str(row.get("tenant_id") or ""),
        as_of_ms=int(row.get("as_of_ms") or 0),
        known_at_ms=int(row.get("known_at_ms") or 0),
        generated_at_ms=int(row.get("generated_at_ms") or 0),
        generated_by=str(row.get("generated_by") or ""),
        files=tuple(
            FileEntry(
                path=str(item["path"]),
                size_bytes=int(item["size_bytes"]),
                sha256=str(item["sha256"]),
                media_type=str(item.get("media_type") or "application/octet-stream"),
                description=str(item.get("description") or ""),
            )
            for item in row.get("files") or ()
        ),
        provenance=Provenance(
            rule_version=str(provenance.get("rule_version") or ""),
            scoring_policy=str(provenance.get("scoring_policy") or ""),
            screening_policy=str(provenance.get("screening_policy") or ""),
            list_snapshots=dict(provenance.get("list_snapshots") or {}),
            synthetic_components=tuple(provenance.get("synthetic_components") or ()),
            software_version=str(provenance.get("software_version") or ""),
        ),
        caveats=tuple(row.get("caveats") or ()),
    )


def manifest_for(
    *,
    pack_id: str,
    subject_kind: str,
    subject_key: str,
    tenant_id: str,
    as_of_ms: int,
    known_at_ms: int,
    generated_at_ms: int,
    generated_by: str,
    files: Iterable[FileEntry],
    provenance: Provenance | None = None,
    caveats: Iterable[str] = (),
) -> Manifest:
    """Build a manifest. A thin helper so every caller spells the fields the same way."""
    return Manifest(
        pack_id=pack_id,
        subject_kind=subject_kind,
        subject_key=subject_key,
        tenant_id=tenant_id,
        as_of_ms=as_of_ms,
        known_at_ms=known_at_ms,
        generated_at_ms=generated_at_ms,
        generated_by=generated_by,
        files=tuple(files),
        provenance=Provenance() if provenance is None else provenance,
        caveats=tuple(caveats),
    )
