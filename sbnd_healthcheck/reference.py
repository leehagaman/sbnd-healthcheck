"""Reference snapshots: the full list of branches (variables, trees, histograms, art
products) seen in an accepted sample, with each branch's status (OK, EMPTY, CONSTANT, ...),
one JSON file per file type. Each run compares against the snapshot for its file type:
branches that disappeared, and branches whose status differs from the reference."""
import datetime
import json
import os

# Bump when item naming or the snapshot format changes, so old snapshots are re-saved.
# 2: per-branch statuses added. 3: most-common-value fraction for OK branches.
SCHEMA_VERSION = 3


def ids_for(items, results, ftype):
    ids = {it["id"] for it in items.values() if it["ftype"] == ftype}
    for r in results:
        if r["type"] == ftype:
            ids |= {f"TTree:{t}" for t in r["trees"]}
    return ids


def path_for(ref_dir, ftype):
    return os.path.join(ref_dir, f"{ftype}.json")


def statuses_for(items, ftype):
    """id -> status for the non-OK items of this file type (OK is implied for the rest)."""
    return {it["id"]: it["status"] for it in items.values()
            if it["ftype"] == ftype and it["status"] != "OK"}


def mode_fracs_for(items, ftype, minimum=0.5):
    """id -> fraction of values equal to the most common value, for OK variables that are
    mostly one value (used to tell 'constant in a small sample' from a real change)."""
    out = {}
    for it in items.values():
        f = (it.get("stats") or {}).get("mode_frac")
        if it["ftype"] == ftype and it["status"] == "OK" and f is not None and f >= minimum:
            out[it["id"]] = round(f, 4)
    return out


def save(ref_dir, ftype, ids, defname, summary, sample=None, statuses=None, mode_fracs=None):
    os.makedirs(ref_dir, exist_ok=True)
    path = path_for(ref_dir, ftype)
    with open(path, "w") as f:
        json.dump({"schema_version": SCHEMA_VERSION, "filetype": ftype, "definition": defname,
                   "sample": sample,
                   "software": (summary or {}).get("software"), "stream": (summary or {}).get("stream"),
                   "created": datetime.date.today().isoformat(), "created_by": os.environ.get("USER", ""),
                   "ids": sorted(ids), "statuses": dict(sorted((statuses or {}).items())),
                   "mode_fracs": dict(sorted((mode_fracs or {}).items()))}, f, indent=1)
    return path


def load(ref_dir, ftype):
    path = path_for(ref_dir, ftype)
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def prefix_of(item_id, depth=4):
    """'recTree:rec.reco.pfp.shw.bestplane' -> 'recTree:rec.reco.pfp.shw' (for grouping rows)."""
    tree, _, name = item_id.partition(":")
    parts = [p for p in name.split(".") if p]
    if len(parts) <= 1:
        return tree
    return tree + ":" + ".".join(parts[:min(depth, len(parts) - 1)])
