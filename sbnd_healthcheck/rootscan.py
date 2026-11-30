"""Open ROOT files with uproot, figure out what they are, and compute
per-variable / per-histogram / per-art-product statistics."""
import re
import time

import awkward as ak
import numpy as np
import uproot

from .checks import Check, empty_stats

LARCV_RE = re.compile(r"^(sparse3d|sparse2d|cluster3d|cluster2d|image2d|particle|neutrino|opflash|"
                      r"crthit|crttrack|bbox2d|bbox3d|voxel3d|chstatus|meta)_.+_tree$")
HIST_RE = re.compile(r"^(TH[123]|TProfile)")
ART_TREES = {"Events", "MetaData", "Parentage", "EventMetaData", "SubRuns", "Runs", "FileIndex"}

FILETYPE_DESC = {
    "flatcaf": "flat CAF (recTree, one leaf per variable)",
    "caf": "CAF (recTree, split StandardRecord)",
    "larcv": "LArCV (one tree per larcv product)",
    "art": "art/ROOT (Events tree of data products)",
    "ntuple": "TFileService ntuple (analyzer trees + histograms)",
    "unknown": "unrecognized",
}


def classify(f):
    classes = f.classnames(cycle=False)
    top = {k for k in classes if "/" not in k}
    if "Events" in top and len(top & ART_TREES) >= 3:
        return "art"
    if "recTree" in top:
        leaves = f["recTree"].keys(recursive=False)
        return "flatcaf" if any(k.startswith("rec.") for k in leaves) else "caf"
    if any(LARCV_RE.match(k) for k in top):
        return "larcv"
    if any(v == "TDirectory" for v in classes.values()):
        return "ntuple"
    return "unknown"


# ------------------------------------------------------------------ leaves
def leaf_stats(branch, entry_stop, sentinels):
    s = empty_stats()
    try:
        arr = branch.array(entry_stop=entry_stop, library="ak")
    except Exception as e:  # uproot can't deserialize some nested CAF objects
        s["error"] = f"{type(e).__name__}: {e}"[:200]
        return s
    try:
        s["entries"] = len(arr)
        layout_ndim = arr.ndim
        tstr = str(ak.type(arr))
        if "string" in tstr or "char" in tstr:
            vals = ak.to_list(ak.flatten(arr, axis=None)) if layout_ndim > 1 else ak.to_list(arr)
            vals = [v for v in vals if isinstance(v, (str, bytes))] or vals
            s["is_string"] = True
            s["values"] = len(vals)
            sv = list(map(str, vals))
            s["nunique"] = len(set(sv))
            s["first"] = sv[0] if sv else None
            if sv:
                from collections import Counter
                m, k = Counter(sv).most_common(1)[0]
                s["mode"], s["mode_count"], s["mode_n"] = m, k, len(sv)
            return s
        if ak.fields(arr):
            # A leaf holding structs (e.g. CAF slc.truth.plane[2][3]): flattening would mix
            # its fields, and uproot mis-decodes some of these fixed-size struct arrays.
            # The flatCAF has each field as its own leaf.
            s["error"] = f"struct-valued leaf ({', '.join(ak.fields(arr))}); not checked, see flatCAF"
            return s
        if layout_ndim > 1:
            s["events_nonempty"] = int(ak.sum(ak.num(arr, axis=1) > 0))
        with np.errstate(all="ignore"):
            flat = ak.to_numpy(ak.flatten(arr, axis=None))
        if flat.dtype.kind not in "biuf":
            s["error"] = f"unsupported dtype {flat.dtype}"
            return s
        with np.errstate(all="ignore"):
            v = flat.astype(np.float64)
        s["values"] = int(v.size)
        if v.size == 0:
            return s
        s["nan"] = int(np.isnan(v).sum())
        s["inf"] = int(np.isinf(v).sum())
        fin = v[np.isfinite(v)]
        if fin.size:
            s["sentinel"] = int(np.isin(fin, sentinels).sum())
            with np.errstate(all="ignore"):
                s["min"], s["max"], s["sum"] = float(fin.min()), float(fin.max()), float(fin.sum())
            u, cnt = np.unique(fin[:200000], return_counts=True)
            s["nunique"] = int(u.size)
            s["mode"], s["mode_count"], s["mode_n"] = float(u[cnt.argmax()]), int(cnt.max()), int(cnt.sum())
            s["first"] = float(fin[0])
    except Exception as e:
        s["error"] = f"{type(e).__name__}: {e}"[:200]
    return s


def leaf_naming(ftype, tree_name, paths):
    """path -> (display name, group)."""
    last = [p.split("/")[-1] for p in paths]
    dup = {n for n in last if last.count(n) > 1}
    out = {}
    for p, n in zip(paths, last):
        name = p if n in dup else n
        if ftype == "caf" and not (name == "rec" or name.startswith("rec.")):
            name = "rec." + name
        if ftype in ("caf", "flatcaf"):
            parts = [x for x in name.split(".") if x]
            group = ".".join(parts[:max(1, min(3, len(parts) - 1))])
        elif ftype == "larcv":
            group = re.sub(r"_tree$", "", tree_name)
        else:
            group = tree_name
        out[p] = (name, group)
    return out


def tree_leaves(tree, exp):
    return [(p, b) for p, b in tree.iteritems(recursive=True)
            if not b.branches and not exp.skip_leaf(p)]


# ------------------------------------------------------------------ histograms
def hist_stats(h):
    try:
        vals = np.asarray(h.values(flow=True), dtype=np.float64)
        with np.errstate(all="ignore"):
            return {"entries": float(h.member("fEntries")), "integral": float(np.nansum(vals)),
                    "nan": int(np.isnan(vals).sum()), "bins": int(vals.size), "error": None}
    except Exception as e:
        return {"entries": 0.0, "integral": 0.0, "nan": 0, "bins": 0,
                "error": f"{type(e).__name__}: {e}"[:200]}


# ------------------------------------------------------------------ art products
def product_key(ptype, label, inst, proc, aliases):
    for pat, rep in aliases:
        proc = pat.sub(rep, proc)
    return f"{ptype}_{label}_{inst}_{proc}", proc


def art_products(f, entry_stop, aliases=()):
    ev = f["Events"]
    n = ev.num_entries if entry_stop is None else min(ev.num_entries, entry_stop)
    out = {}
    for b in ev.branches:
        if b.name in ("EventAuxiliary", "EventProductProvenance") or not b.name.endswith("."):
            continue
        full = b.name[:-1]
        parts = full.rsplit("_", 3)
        if len(parts) != 4:
            continue
        ptype, label, inst, proc = parts
        sub = {s.name: s for s in b.branches}
        present = None
        pkey = b.name + "present"
        try:
            if pkey in sub:
                present = int(np.asarray(sub[pkey].array(entry_stop=n, library="np")).sum())
        except Exception:
            present = None
        ubytes = sum(s.uncompressed_bytes for s in b.itervalues(recursive=True)) + b.uncompressed_bytes
        cbytes = sum(s.compressed_bytes for s in b.itervalues(recursive=True)) + b.compressed_bytes
        obj_bytes = sub[b.name + "obj"].uncompressed_bytes if (b.name + "obj") in sub else ubytes
        key, proc = product_key(ptype, label, inst, proc, aliases)
        out[key] = {"type": ptype, "label": label, "instance": inst, "process": proc,
                     "entries": n, "present": present, "bytes": ubytes, "cbytes": cbytes,
                     "obj_bytes": obj_bytes, "total_entries": ev.num_entries}
    return out


def product_status(p, exp, baseline=None):
    """baseline: bytes/event of products that are never present, i.e. the
    per-event storage overhead of an empty product in these files."""
    if p["present"] is not None:
        if p["present"] == 0:
            return "NOT_PRESENT"
        if p["present"] < p["entries"]:
            return "PARTIAL"
    per_evt = p["obj_bytes"] / max(1, p["total_entries"])
    limit = exp.likely_empty_bytes if baseline is None else baseline * exp.likely_empty_factor
    if per_evt <= limit:
        return "LIKELY_EMPTY"
    return "OK"


# ------------------------------------------------------------------ event-level
def main_trees(f, ftype):
    if ftype in ("caf", "flatcaf"):
        return ["recTree"]
    if ftype == "art":
        return ["Events"]
    if ftype == "larcv":
        return sorted(k for k in f.classnames(cycle=False) if "/" not in k and LARCV_RE.match(k))
    return []


def event_numbers(f, ftype, path=None):
    try:
        if ftype == "flatcaf":
            return np.asarray(f["recTree"]["rec.hdr.evt"].array(library="np")).astype(int).tolist()
        if ftype == "caf":
            t = f["recTree"]
            key = next(k for k in t.keys(recursive=True) if k.endswith("hdr.evt"))
            return np.asarray(t[key].array(library="np")).astype(int).tolist()
        if ftype == "larcv":
            tname = main_trees(f, ftype)[0]
            t = f[tname]
            key = next(k for k in t.keys(recursive=True) if k.endswith("/_event"))
            return np.asarray(t[key].array(library="np")).astype(int).tolist()
        if ftype == "art":
            return art_event_numbers(path)
    except Exception:
        return None
    return None


def art_event_numbers(path):
    """uproot can't deserialize art::EventAuxiliary, so use PyROOT (the art
    dictionaries come with the sbndcode setup; first call takes a few seconds)."""
    import ROOT
    ROOT.gErrorIgnoreLevel = ROOT.kError
    tf = ROOT.TFile.Open(path)
    try:
        t = tf.Get("Events")
        t.SetEstimate(t.GetEntries() + 1)
        n = t.Draw("EventAuxiliary.id_.event_", "", "goff")
        if n <= 0:
            return None
        v = t.GetV1()
        return [int(v[i]) for i in range(n)]
    finally:
        tf.Close()


# ------------------------------------------------------------------ one file
def scan_file(path, md, exp, sample, entry_stop=None, on_start=None, on_step=None):
    """Scan one file. on_start(total_items), on_step(n_done) drive a progress bar.
    Returns a dict with type, structure, per-item stats and file-level checks."""
    t0 = time.time()
    res = {"path": path, "file": path.split("/")[-1], "type": "unknown", "checks": [],
           "trees": {}, "hist_dirs": {}, "leaves": {}, "hists": {}, "products": {},
           "sam_events": (md.get("event_count", md.get("sbn_dm.event_count")) if md else None)}
    try:
        f = uproot.open(path)
    except Exception as e:
        res["checks"].append(Check("FAIL", "file.open", f"Cannot open: {type(e).__name__}: {e}"))
        return res

    ftype = classify(f)
    res["type"] = ftype
    classes = f.classnames(cycle=False)

    trees = [k for k, v in classes.items() if v == "TTree"]
    hists = [k for k, v in classes.items() if HIST_RE.match(v)]
    if ftype == "art":
        trees = [t for t in trees if t == "Events"]

    # Structure summary
    work = []
    for tname in trees:
        t = f[tname]
        skipped = exp.skip_tree(tname)
        leaves = [] if (skipped or ftype == "art") else tree_leaves(t, exp)
        res["trees"][tname] = {"entries": t.num_entries, "leaves": len(leaves) if not skipped else None,
                               "branches_total": len(t.keys(recursive=True)), "skipped": skipped}
        if leaves:
            work.append((tname, t, leaves))
    for h in hists:
        d = h.rsplit("/", 1)[0] if "/" in h else "(top-level)"
        res["hist_dirs"][d] = res["hist_dirs"].get(d, 0) + 1

    n_items = sum(len(l) for _, _, l in work) + len(hists)
    if ftype == "art":
        n_items += len(f["Events"].branches)
    if on_start:
        on_start(n_items)
    done = 0

    sentinels = np.asarray(exp.sentinels, dtype=np.float64)
    for tname, t, leaves in work:
        naming = leaf_naming(ftype, tname, [p for p, _ in leaves])
        for p, b in leaves:
            name, group = naming[p]
            stats = leaf_stats(b, entry_stop, sentinels)
            res["leaves"][f"{tname}:{p}"] = {"tree": tname, "path": p, "name": name,
                                             "group": group, "stats": stats}
            done += 1
            if on_step and done % 10 == 0:
                on_step(done)

    for h in hists:
        d = h.rsplit("/", 1)[0] if "/" in h else "(top-level)"
        res["hists"][h] = {"group": d, "name": h.split("/")[-1], "stats": hist_stats(f[h])}
        done += 1
        if on_step and done % 10 == 0:
            on_step(done)

    if ftype == "art":
        prods = art_products(f, entry_stop, exp.process_aliases)
        for k, p in prods.items():
            res["products"][k] = p
        done = n_items

    if on_step:
        on_step(n_items)

    # ---- file-level checks
    checks = res["checks"]
    sam_n = res["sam_events"]
    mtrees = main_trees(f, ftype)
    entries = {t: f[t].num_entries for t in mtrees}
    res["entries"] = max(entries.values()) if entries else None

    if ftype == "unknown":
        checks.append(Check("WARN", "file.type", "Could not identify the file type from its contents"))
    if entries:
        if len(set(entries.values())) > 1:
            checks.append(Check("FAIL", "file.entries.consistent",
                                "Main trees have different numbers of entries",
                                details=[f"{t}: {n}" for t, n in entries.items()]))
        n = res["entries"]
        if n == 0:
            checks.append(Check("FAIL", "file.entries.zero", f"{'/'.join(mtrees[:1])} has 0 entries"))
        if sam_n is not None and n > sam_n:
            checks.append(Check("FAIL", "file.entries.sam",
                                f"{n} entries in file but SAM event_count = {sam_n}"))
        elif sam_n is not None and n < sam_n:
            # downstream metadata is mostly copied from the parent, so a file that lost events
            # in processing can keep the parent's count: worth a look, not necessarily broken
            checks.append(Check("WARN", "file.entries.sam",
                                f"{n} entries in file but SAM event_count = {sam_n} "
                                f"(fewer events than SAM)"))
        elif sam_n is not None:
            checks.append(Check("PASS", "file.entries.sam", f"{n} entries = SAM event_count"))

    evs = event_numbers(f, ftype, path)
    res["event_numbers"] = evs
    sam_list = None
    if md and md.get("sbnd.event_number_list"):
        sam_list = sorted(int(x) for x in md["sbnd.event_number_list"].split("_") if x)
    if evs is not None and sam_list is not None and not sam_list and evs:
        # e.g. sbnd.event_number_list = "_" although event_count = 50: the metadata is
        # incomplete, the file itself may be fine
        checks.append(Check("WARN", "file.events.sam",
                            f"SAM sbnd.event_number_list is empty although the file has {len(evs)} "
                            f"events (SAM event_count = {sam_n}): incomplete metadata"))
    elif evs is not None and sam_list is not None:
        if sorted(evs) == sam_list:
            checks.append(Check("PASS", "file.events.sam", "Event numbers match SAM event_number_list"))
        else:
            miss = sorted(set(sam_list) - set(evs))
            extra = sorted(set(evs) - set(sam_list))
            checks.append(Check("FAIL" if extra else "WARN", "file.events.sam",
                                f"Event numbers differ from SAM event_number_list "
                                f"({len(miss)} missing, {len(extra)} extra)",
                                details=[f"missing: {miss[:20]}", f"extra: {extra[:20]}"]))
    if evs is not None and len(set(evs)) != len(evs):
        checks.append(Check("WARN", "file.events.dupes",
                            f"{len(evs) - len(set(evs))} duplicate event numbers in file"))

    if ftype in ("caf", "flatcaf"):
        for hname in ("TotalPOT", "TotalEvents", "TotalGenEvents"):
            if hname in classes:
                res.setdefault("counters", {})[hname] = res["hists"].get(hname, {}).get("stats", {}).get("integral")

    res["time"] = time.time() - t0
    return res
