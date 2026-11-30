"""Known vulnerabilities from OSV (https://osv.dev), the open database behind GitHub's
advisories, PyPA's, RustSec and others. It needs no account or token.

An audit asks about every exact pin, and every version it suggests, in one batched
request (:data:`OSV_BATCH`); answers are cached per release like registry lookups.
GitHub Actions are not checked: OSV records their advisories, but does not match a
version query against them.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from freshpin.cache import Cache
from freshpin.registries.base import HttpClient, RegistryError, as_dict

OSV_BATCH = "https://api.osv.dev/v1/querybatch"
OSV_ECOSYSTEMS = {"pypi": "PyPI", "npm": "npm", "crates": "crates.io"}
MAX_BATCH = 1000  # OSV's limit on queries per request

Release = tuple[str, str, str]  # (ecosystem, name, version)


def advisory_note(ids: Sequence[str], limit: int = 3) -> str:
    """``2 known vulnerabilities: GHSA-xxxx, PYSEC-2024-1`` (at most ``limit`` named)."""
    shown = ", ".join(ids[:limit])
    more = f" and {len(ids) - limit} more" if len(ids) > limit else ""
    noun = "vulnerability" if len(ids) == 1 else "vulnerabilities"
    return f"{len(ids)} known {noun}: {shown}{more}"


class VulnerabilityChecker:
    """Advisory IDs per release, from the cache or one batched OSV request."""

    def __init__(self, http: HttpClient, cache: Cache, *, offline: bool = False) -> None:
        self.http = http
        self.cache = cache
        self.offline = offline

    @staticmethod
    def _key(item: Release) -> str:
        return f"osv:{item[0]}:{item[1]}@{item[2]}"

    def check(self, items: Iterable[Release]) -> tuple[dict[Release, list[str]], bool]:
        """``({release: [advisory id, ...]}, complete)``.

        ``complete`` is ``False`` when some releases could not be checked (offline with
        nothing cached, or OSV unreachable); those are left out of the mapping.
        """
        found: dict[Release, list[str]] = {}
        todo: list[Release] = []
        stale: dict[Release, list[str]] = {}
        for item in dict.fromkeys(i for i in items if i[0] in OSV_ECOSYSTEMS):
            entry = self.cache.get(self._key(item))
            ids = entry.data.get("ids") if entry is not None else None
            if isinstance(ids, list) and entry is not None and (entry.fresh or self.offline):
                found[item] = [str(i) for i in ids]
            else:
                todo.append(item)
                if isinstance(ids, list):
                    stale[item] = [str(i) for i in ids]
        if not todo:
            return found, True
        if self.offline:
            return found, False
        complete = True
        for start in range(0, len(todo), MAX_BATCH):
            chunk = todo[start : start + MAX_BATCH]
            try:
                answer = as_dict(self.http.post_json(OSV_BATCH, _payload(chunk)))
            except RegistryError:
                complete = False
                found.update({i: stale[i] for i in chunk if i in stale})  # better than nothing
                continue
            results = answer.get("results")
            if not isinstance(results, list) or len(results) != len(chunk):
                complete = False
                continue
            for item, result in zip(chunk, results):
                vulns = as_dict(result).get("vulns")
                ids = sorted(
                    {str(v["id"]) for v in vulns if isinstance(v, dict) and v.get("id")}
                    if isinstance(vulns, list)
                    else set()
                )
                found[item] = ids
                self.cache.set(self._key(item), {"ids": ids})
        self.cache.flush()
        return found, complete


def _payload(chunk: Sequence[Release]) -> dict[str, Any]:
    return {
        "queries": [
            {"package": {"ecosystem": OSV_ECOSYSTEMS[eco], "name": name}, "version": version}
            for eco, name, version in chunk
        ]
    }
