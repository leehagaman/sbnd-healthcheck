"""Reference snapshots: the full list of branches (variables, trees, histograms, art
products) seen in an accepted sample, one JSON file per file type. Each run compares
against the snapshot for its file type to find branches that have disappeared."""
import datetime
import json
import os

# Bump when item naming changes, so old snapshots are not compared against new names.
SCHEMA_VERSION = 1


def ids_for(items, results, ftype):
    ids = {it["id"] for it in items.values() if it["ftype"] == ftype}
    for r in results:
        if r["type"] == ftype:
            ids |= {f"TTree:{t}" for t in r["trees"]}
    return ids


def path_for(ref_dir, ftype):
    return os.path.join(ref_dir, f"{ftype}.json")


def save(ref_dir, ftype, ids, defname, summary):
    os.makedirs(ref_dir, exist_ok=True)
    path = path_for(ref_dir, ftype)
    with open(path, "w") as f:
        json.dump({"schema_version": SCHEMA_VERSION, "filetype": ftype, "definition": defname,
                   "software": (summary or {}).get("software"), "stream": (summary or {}).get("stream"),
                   "created": datetime.date.today().isoformat(), "created_by": os.environ.get("USER", ""),
                   "ids": sorted(ids)}, f, indent=1)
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
