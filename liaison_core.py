"""Hand the liaison's result to Core: dna-foundry propose/confirm + the changelog chain.

Plain words: the liaison works out what the owner confirmed (liaison.py). The
card itself is Core's: in helixmain, a change is first PROPOSED
(POST /cards/:id/propose with a CardPatchBody) and then CONFIRMED
(POST /cards/:id/proposals/:pid/confirm), which applies it, bumps the version
and appends one entry to the hash-chained changelog. This module turns a
liaison result into exactly that CardPatchBody, and carries small, exact ports of
Core's changelog hashing and diff so the result can be checked against Core's
chain rules offline.

Source of truth (read, not copied blindly): helixmain
dna-foundry/api/src/index.ts (CardPatchBody, createProposal, applyCardPatch)
and dna-foundry/api/src/services/changelog.ts (hashEntry, verifyChain,
diffCards) at HelixMain/Helixmain main 6283c6f. Golden vectors produced by
running Core's own changelog.ts under Node are pinned in
tests/test_liaison_core.py.

This module performs no network call and writes nothing to Core.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

import liaison as L

#: Core's GENESIS_HASH: the previousHash of the first changelog entry.
GENESIS_HASH = "0" * 64

#: Core's CardPatchBody keys. Nothing else is sent.
PATCH_BODY_KEYS = ("patch", "confirm", "author", "summary")

#: Card keys the liaison never puts in a patch: Core owns version and time,
#: and hashes are recomputed from content, never carried across.
_NEVER_PATCHED = {"id", "version", "previous_version", "hash", "acting_hash", "previous_hash",
                  "created_at", "updated_at", "updated", "organization_id"}


def to_core_proposal(before: dict, result: "L.ApplyResult", *, channel: str | None = None) -> dict:
    """The body for POST /cards/:id/propose, built from one liaison result.

    - patch: only what the owner's answers changed. identity / operations / voice
      are sent as partial objects (Core shallow-merges them one level deep);
      offerings and policies are arrays, which Core replaces outright, so the
      whole new array is sent. field_provenance carries the liaison's entries
      (who, when, channel) for the answered keys; status is sent only when the
      liaison moved it.
    - confirm: keys the owner really confirmed (not rejected, not demo). Core
      stamps these with owner provenance on confirm.
    - A rejected item goes in the patch as null and is NOT in confirm.
    - Unanswered items are absent: Core leaves them exactly as they are.

    Demo results are refused: the demo stays on the draft and never reaches
    Core's canonical card.
    """
    after = result.card
    fp_after = after.get("field_provenance") or {}
    if any((fp_after.get(k) or {}).get("demo") for k in result.changed):
        raise ValueError("demo results stay on the draft; they are never proposed to Core")
    if not result.changed:
        raise ValueError("nothing changed; there is nothing to propose")
    patch: dict[str, Any] = {}
    for key in result.changed:
        if key.startswith("offerings["):
            patch["offerings"] = copy.deepcopy(after.get("offerings") or [])
        elif key.startswith("policies."):
            patch["policies"] = copy.deepcopy(after.get("policies") or [])
        else:
            section, _, name = key.partition(".")
            patch.setdefault(section, {})[name] = copy.deepcopy((after.get(section) or {}).get(name))
    patch["field_provenance"] = {k: copy.deepcopy(fp_after[k]) for k in result.changed}
    if after.get("status") != before.get("status"):
        patch["status"] = after.get("status")
    assert not (_NEVER_PATCHED & set(patch)), "liaison must not patch Core-owned keys"
    confirm = [k for k in result.changed if (fp_after.get(k) or {}).get("owner_confirmed") is True]
    channels = sorted({(fp_after.get(k) or {}).get("channel") for k in result.changed} - {None})
    via = channel or ", ".join(channels) or "unknown channel"
    return {
        "patch": patch,
        "confirm": confirm,
        "author": "owner",
        "summary": "Client liaison (owner via %s): %s" % (via, ", ".join(result.changed)),
    }


# -- exact ports of Core's changelog.ts


def changelog_entry_hash(previous_hash: str, version: int, timestamp: str, fields: list[str]) -> str:
    """Core hashEntry: sha256(previousHash|version|timestamp|sorted(fields).join(","))."""
    content = "%s|%d|%s|%s" % (previous_hash, version, timestamp, ",".join(sorted(fields)))
    return hashlib.sha256(content.encode()).hexdigest()


def append_changelog_entry(log: dict, fields: list[str], mutation_type: str, author: str,
                           timestamp: str, note: str | None = None) -> dict:
    """Core appendChange, in memory: version = entries + 1, linked to headHash."""
    entries = log.setdefault("entries", [])
    previous = log.get("headHash") or (entries[-1]["entryHash"] if entries else GENESIS_HASH)
    version = len(entries) + 1
    entry = {"version": version, "timestamp": timestamp, "fieldsChanged": sorted(fields),
             "mutationType": mutation_type, "previousHash": previous,
             "entryHash": changelog_entry_hash(previous, version, timestamp, fields),
             "author": author}
    if note is not None:
        entry["note"] = note
    entries.append(entry)
    log["headHash"] = entry["entryHash"]
    return entry


def verify_changelog(log: dict) -> tuple[bool, str]:
    """Core verifyChain, on a loaded changelog object."""
    entries = log.get("entries")
    if not isinstance(entries, list) or not entries:
        return True, ""
    expected = GENESIS_HASH
    for e in entries:
        if e.get("previousHash") != expected:
            return False, "entry v%s: previousHash mismatch" % e.get("version")
        if e.get("entryHash") != changelog_entry_hash(expected, e["version"], e["timestamp"],
                                                      e["fieldsChanged"]):
            return False, "entry v%s: entryHash tampered" % e.get("version")
        expected = e["entryHash"]
    if log.get("headHash") != entries[-1]["entryHash"]:
        return False, "headHash does not match last entry"
    return True, ""


def diff_cards(old: Any, new: Any, prefix: str = "") -> list[str]:
    """Core diffCards: dot paths that differ; objects recurse, arrays/scalars compare whole."""
    changed: list[str] = []

    def walk(a: dict, b: dict, pre: str) -> None:
        for key in list(dict.fromkeys(list(a) + list(b))):
            path = "%s.%s" % (pre, key) if pre else key
            av, bv = a.get(key, _MISSING), b.get(key, _MISSING)
            if av is bv:
                continue
            if isinstance(av, dict) and isinstance(bv, dict):
                walk(av, bv, path)
            elif _js(av) != _js(bv):
                changed.append(path)

    walk(old, new, prefix)
    return sorted(changed)


_MISSING = object()


def _js(v: Any) -> str | None:
    """JSON.stringify equivalence for the comparison (undefined -> None)."""
    if v is _MISSING:
        return None
    return json.dumps(L._canon_numbers(v), separators=(",", ":"), ensure_ascii=False)


def acting_layer_matches(liaison_card: dict, core_card: dict) -> tuple[bool, str]:
    """After Core applies the proposal, its card must say exactly what the
    liaison's card says in the quotable layer, hashed the card-protocol way."""
    a, b = L.card_acting_hash(liaison_card), L.card_acting_hash(core_card)
    return (a == b), a
