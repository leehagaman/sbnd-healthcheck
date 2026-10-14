"""sbnd-healthcheck command line: SAM definition in, GOOD / WEIRD / BROKEN out."""
import argparse
import datetime
import getpass
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.progress import (BarColumn, DownloadColumn, MofNCompleteColumn, Progress,
                           SpinnerColumn, TextColumn, TimeElapsedColumn, TransferSpeedColumn)
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from . import reference, rootscan, sam
from .checks import (Check, Expectations, default_expectations_path, describe_stats,
                     empty_stats, known_issue, leaf_status, merge_stats, worst)

console = Console(record=True, highlight=False)

ICON = {"PASS": "[green]✔[/]", "INFO": "[blue]ℹ[/]", "WARN": "[yellow]⚠[/]", "FAIL": "[bold red]✘[/]"}
LEVEL_STYLE = {"PASS": "green", "INFO": "blue", "WARN": "yellow", "FAIL": "bold red"}
VERDICT = {"GOOD": ("bold white on green", 0), "WEIRD": ("bold black on yellow", 1),
           "BROKEN": ("bold white on red", 2)}
LOC_STYLE = {"UNAVAILABLE": "red", "NONE": "magenta", "ONLINE": "green", "ONLINE_AND_NEARLINE": "green", "LOCAL": "green",
             "NEARLINE": "yellow", "MISSING": "red", "NO_LOCATION": "red", "UNKNOWN": "magenta"}


def human_bytes(n):
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1000:
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1000
    return f"{n:.1f} PB"


def stage(n, title):
    console.print()
    console.rule(f"[bold cyan]{n} · {title}", align="left", style="cyan")


def show_check(c, indent="  "):
    console.print(f"{indent}{ICON[c.level]} {c.message}")
    if c.level in ("WARN", "FAIL"):
        for d in c.details[:5]:
            console.print(f"{indent}    [dim]{d}[/]")
        if len(c.details) > 5:
            console.print(f"{indent}    [dim]... {len(c.details) - 5} more[/]")


def bar(*extra, transient=False):
    return Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}"),
                    BarColumn(bar_width=30), *extra, TimeElapsedColumn(),
                    console=console, transient=transient)


# ------------------------------------------------------------------ stages
def stage_sam(args, samc, exp, all_checks):
    stage(1, "SAM definition")
    with console.status("Querying SAM ..."):
        try:
            desc = samc.describe(args.defname)
        except Exception as e:
            c = Check("FAIL", "sam.definition", f"Definition not found / SAM error: {e}")
            all_checks.append(c)
            show_check(c)
            return None, None, None, None
        files = samc.list_files(args.defname)
    if len(files) > args.meta_limit:
        console.print(f"  [yellow]{len(files)} files; metadata checks limited to a "
                      f"{args.meta_limit}-file sample (--meta-limit)[/]")
        import random
        meta_files = sorted(random.Random(args.seed).sample(files, args.meta_limit))
    else:
        meta_files = files

    with bar(MofNCompleteColumn(), transient=True) as p:
        t = p.add_task("Fetching metadata", total=len(meta_files))
        mds = samc.metadata(meta_files, progress=lambda n: p.update(t, completed=n))

    s = sam.summarize(mds)
    tab = Table(box=box.SIMPLE, show_header=False, pad_edge=False)
    tab.add_column(style="bold")
    tab.add_column()
    tab.add_row("Definition", args.defname)
    tab.add_row("Dimensions", desc.get("dimensions", ""))
    tab.add_row("Created", f"{desc.get('create_time', '')}  by {desc.get('username', '')}")
    tab.add_row("Files", f"{len(files)}  ({human_bytes(s['bytes'])}"
                         f"{' in sampled files' if meta_files is not files else ''})")
    tab.add_row("Events", str(s["events"]) + (" in sampled files" if meta_files is not files else ""))
    tab.add_row("File type / tier", f"{s['file_type']}  /  {s['data_tier']}  ({s['file_format']})")
    tab.add_row("Software", s["software"])
    tab.add_row("Production / stage", f"{s['production']}  /  {s['stage']}")
    tab.add_row("Stream", s["stream"])
    console.print(tab)

    checks = sam.metadata_checks(args.defname, files, meta_files, mds, exp.max_empty_file_fraction)
    for c in checks:
        show_check(c)
    all_checks.extend(checks)
    return files, meta_files, mds, s


def stage_staging(args, samc, check_files, mds, all_checks):
    stage(2, "Locality / staging")
    with bar(MofNCompleteColumn(), transient=True) as p:
        t = p.add_task("Locating files", total=len(check_files))
        locs = samc.locate(check_files, progress=lambda n: p.update(t, completed=n))
        t2 = p.add_task("Checking dCache locality", total=len(check_files))
        loc_state = sam.localities(locs, progress=lambda n: p.update(t2, completed=n))

    cnt = Counter(loc_state.values())
    line = Text("  ")
    for k, v in sorted(cnt.items(), key=lambda kv: -kv[1]):
        line.append(f"{k} ", style=LOC_STYLE.get(k, "white"))
        line.append(f"{v}   ")
    console.print(line)
    dirs = Counter(d for d in locs.values() if d)
    for d, n in dirs.most_common(3):
        console.print(f"  [dim]{n:>5} files in {d}[/]")
    if len(dirs) > 3:
        console.print(f"  [dim]      ... {len(dirs) - 3} more directories[/]")

    readable = sum(1 for v in loc_state.values() if sam.is_readable(v))
    chosen = sam.select_files(check_files, loc_state, args.nfiles, args.seed, mds)
    checks = []
    if readable == len(check_files):
        checks.append(Check("PASS", "stage.online", f"All {readable} files are on disk"))
    elif readable == 0:
        checks.append(Check("FAIL", "stage.online",
                            "No files are staged; run: "
                            f"samweb prestage-dataset --defname={args.defname}"))
    else:
        lvl = "WARN" if len(chosen) < args.nfiles else "INFO"
        checks.append(Check(lvl, "stage.online",
                            f"{readable}/{len(check_files)} files on disk "
                            f"(prestage the rest with: samweb prestage-dataset --defname={args.defname})"))
    unavail = [f for f, v in loc_state.items() if v == "UNAVAILABLE"]
    if unavail:
        frac = len(unavail) / len(check_files)
        checks.append(Check("WARN" if frac > 0.1 else "INFO", "stage.unavailable",
                            f"{len(unavail)} files ({100*frac:.1f}%) UNAVAILABLE in dCache "
                            f"(pool offline; files exist but can't be read right now)",
                            details=unavail[:20]))
    missing = [f for f, v in loc_state.items() if v in ("MISSING", "NO_LOCATION")]
    if missing:
        checks.append(Check("FAIL", "stage.missing",
                            f"{len(missing)} files have no location or are missing from disk",
                            details=missing[:20]))
    for c in checks:
        show_check(c)
    all_checks.extend(checks)
    if chosen:
        console.print(f"  Selected {len(chosen)} non-empty file(s) for inspection "
                      f"[dim](seed {args.seed}, --nfiles {args.nfiles})[/]")
    return chosen, locs, loc_state


def stage_fetch(args, chosen, locs, mds, all_checks):
    stage(3, "Fetch" if not args.no_copy else "Fetch (reading in place, --no-copy)")
    paths = {}
    if args.no_copy:
        for f in chosen:
            paths[f] = os.path.join(locs[f], f)
            console.print(f"  {ICON['PASS']} {f}  [dim]{locs[f]}[/]")
        return paths
    dest_dir = os.path.join(args.cache_dir, args.defname)
    os.makedirs(dest_dir, exist_ok=True)
    console.print(f"  [dim]cache: {dest_dir}[/]")
    with bar(DownloadColumn(), TransferSpeedColumn()) as p:
        for f in chosen:
            src = os.path.join(locs[f], f)
            dst = os.path.join(dest_dir, f)
            size = (mds.get(f) or {}).get("file_size") or os.path.getsize(src)
            short = f if len(f) < 60 else f[:28] + "…" + f[-28:]
            if os.path.exists(dst) and os.path.getsize(dst) == size:
                p.add_task(f"[green]cached[/] {short}", total=size, completed=size)
                paths[f] = dst
                continue
            t = p.add_task(f"copying {short}", total=size)
            try:
                tmp = dst + ".part"
                with open(src, "rb") as fi, open(tmp, "wb") as fo:
                    while True:
                        chunk = fi.read(8 << 20)
                        if not chunk:
                            break
                        fo.write(chunk)
                        p.advance(t, len(chunk))
                os.replace(tmp, dst)
                if os.path.getsize(dst) != size:
                    raise IOError(f"size {os.path.getsize(dst)} != SAM file_size {size}")
                p.update(t, description=f"[green]copied[/] {short}")
                paths[f] = dst
            except Exception as e:
                p.update(t, description=f"[red]failed[/] {short}")
                c = Check("FAIL", "fetch.copy", f"Copy failed for {f}: {e}")
                all_checks.append(c)
    for f in chosen:
        if f not in paths:
            show_check(next(c for c in all_checks if c.key == "fetch.copy" and f in c.message))
    return paths


def stage_inspect(args, paths, mds, exp, sample, all_checks):
    stage(4, "Inspect files")
    results = []
    with bar(MofNCompleteColumn()) as p:
        for i, (fname, path) in enumerate(paths.items(), 1):
            short = fname if len(fname) < 50 else fname[:23] + "…" + fname[-23:]
            t = p.add_task(f"[{i}/{len(paths)}] {short}", total=None)
            res = rootscan.scan_file(
                path, mds.get(fname), exp, sample, entry_stop=args.max_events,
                on_start=lambda n, t=t: p.update(t, total=n),
                on_step=lambda n, t=t: p.update(t, completed=n))
            res["file"] = fname
            p.update(t, description=f"[{i}/{len(paths)}] [bold]{res['type']:<7}[/] {short}")
            results.append(res)

    # Per-file table
    tab = Table(box=box.SIMPLE_HEAD, header_style="bold")
    for col in ("#", "file", "type", "entries", "SAM evts", "event list", "trees", "vars",
                "hists", "time"):
        tab.add_column(col, justify="right" if col in ("#", "entries", "SAM evts", "trees",
                                                        "vars", "hists", "time") else "left")
    for i, r in enumerate(results, 1):
        lv = worst(c.level for c in r["checks"])
        evl = next((c for c in r["checks"] if c.key == "file.events.sam"), None)
        ent_ok = next((c for c in r["checks"] if c.key == "file.entries.sam"), None)
        ent_style = LEVEL_STYLE[ent_ok.level] if ent_ok else "white"
        short = r["file"] if len(r["file"]) < 44 else r["file"][:20] + "…" + r["file"][-20:]
        tab.add_row(str(i), Text(short, style=LEVEL_STYLE[lv] if lv != "PASS" else ""),
                    r["type"], Text(str(r["entries"]) if r.get("entries") is not None else "-", style=ent_style),
                    str(r.get("sam_events", "-")),
                    ICON[evl.level] if evl else "[dim]n/a[/]",
                    str(len(r["trees"])), str(len(r["leaves"]) or len(r["products"])),
                    str(len(r["hists"])), f"{r.get('time', 0):.1f}s")
    console.print(tab)
    for r in results:
        for c in r["checks"]:
            if c.level in ("WARN", "FAIL"):
                c.message = f"{r['file'][:40]}: {c.message}"
                show_check(c)
            all_checks.append(c)

    types = Counter(r["type"] for r in results)
    exp_types = {sam.TIER_TO_TYPE.get(md.get("data_tier")) for md in mds.values()} - {None}
    if len(types) > 1:
        c = Check("WARN", "file.type.mixed", f"Selected files have different types: {dict(types)}")
        all_checks.append(c)
        show_check(c)
    for t in types:
        if exp_types and t not in exp_types and not (t == "ntuple" or t == "larcv"):
            c = Check("WARN", "file.type.tier", f"Files look like '{t}' but SAM data_tier suggests "
                                                f"{sorted(exp_types)}")
            all_checks.append(c)
            show_check(c)

    for t in types:
        first = next(r for r in results if r["type"] == t)
        show_structure(first)
    return results


def show_structure(r):
    root = Tree(f"[bold]{r['type']}[/] — {rootscan.FILETYPE_DESC.get(r['type'], '')}  "
                f"[dim](structure of {r['file'][:50]})[/]")
    trees = list(r["trees"].items())
    tnode = root.add(f"[bold]{len(trees)} TTree(s)[/]")
    for name, info in trees[:25]:
        extra = "[dim]skipped[/]" if info["skipped"] else (
            f"{info['leaves']} variables" if info["leaves"] else f"{info['branches_total']} branches")
        tnode.add(f"[cyan]{name}[/]  {info['entries']} entries, {extra}")
    if len(trees) > 25:
        tnode.add(f"[dim]... {len(trees) - 25} more[/]")
    if r["hist_dirs"]:
        hnode = root.add(f"[bold]{sum(r['hist_dirs'].values())} histogram(s)[/]")
        for d, n in list(r["hist_dirs"].items())[:15]:
            hnode.add(f"[magenta]{d}[/]  {n}")
        if len(r["hist_dirs"]) > 15:
            hnode.add(f"[dim]... {len(r['hist_dirs']) - 15} more directories[/]")
    if r["products"]:
        procs = Counter(p["process"] for p in r["products"].values())
        pnode = root.add(f"[bold]{len(r['products'])} art product(s)[/]")
        for proc, n in procs.most_common():
            pnode.add(f"[green]{proc}[/]  {n} products")
    if r.get("counters"):
        root.add("counters: " + ", ".join(f"{k} = {v:.4g}" for k, v in r["counters"].items()
                                          if v is not None))
    console.print(root)


# ------------------------------------------------------------------ aggregate & judge
def aggregate(results, exp, sample):
    """Merge per-file stats into one row per variable / histogram / product."""
    items = {}
    n_files = defaultdict(int)
    for r in results:
        ft = r["type"]
        for lid, l in r["leaves"].items():
            it = items.setdefault(lid, {"kind": "var", "ftype": ft, "tree": l["tree"], "name": l["name"],
                                        "group": l["group"], "stats": empty_stats(), "nfiles": 0})
            merge_stats(it["stats"], l["stats"])
            it["nfiles"] += 1
        for hid, h in r["hists"].items():
            it = items.setdefault(hid, {"kind": "hist", "ftype": ft, "tree": h["group"], "name": h["name"],
                                        "group": h["group"], "stats": {"entries": 0, "nan": 0, "bins": 0,
                                                                        "integral": 0.0, "error": None},
                                        "nfiles": 0})
            for k in ("entries", "nan", "bins", "integral"):
                it["stats"][k] += h["stats"][k]
            it["stats"]["error"] = it["stats"]["error"] or h["stats"]["error"]
            it["nfiles"] += 1
        for pid, p in r["products"].items():
            it = items.setdefault(pid, {"kind": "product", "ftype": ft, "tree": "Events",
                                        "name": f"{p['label']}:{p['instance']} ({p['type']})",
                                        "group": p["process"],
                                        "stats": {"entries": 0, "present": 0, "bytes": 0, "cbytes": 0,
                                                  "obj_bytes": 0, "total_entries": 0, "_pnone": False},
                                        "nfiles": 0})
            s = it["stats"]
            for k in ("entries", "bytes", "cbytes", "obj_bytes", "total_entries"):
                s[k] += p[k]
            if p["present"] is None:
                s["_pnone"] = True
            else:
                s["present"] += p["present"]
            it["nfiles"] += 1
        n_files[ft] += 1

    absent = sorted(it["stats"]["obj_bytes"] / max(1, it["stats"]["total_entries"])
                    for it in items.values() if it["kind"] == "product"
                    and not it["stats"]["_pnone"] and it["stats"]["present"] == 0)
    baseline = absent[len(absent) // 2] if absent else None

    for iid, it in items.items():
        s = it["stats"]
        if it["kind"] == "var":
            st = leaf_status(s, exp)
            it["desc"] = describe_stats(s)
        elif it["kind"] == "hist":
            st = "EMPTY_HIST" if s["entries"] == 0 else (
                "ALL_NAN" if s["bins"] and s["nan"] == s["bins"] else "OK")
            it["desc"] = f"{s['entries']:.0f} entries, integral {s['integral']:.4g}"
        else:
            pcopy = dict(s)
            if pcopy.pop("_pnone"):
                pcopy["present"] = None
            st = rootscan.product_status(pcopy, exp, baseline)
            per = s["obj_bytes"] / max(1, s["total_entries"])
            it["desc"] = (f"present in {s['present']}/{s['entries']} events, "
                          f"{human_bytes(per)}/event")
        it["status"] = st
        match_id = f"{it['tree']}:{iid.split(':', 1)[-1] if it['kind'] == 'var' else it['name']}"
        if it["kind"] == "product":
            match_id = f"Events:{iid}"
        if it["kind"] == "var":
            match_id = f"{it['tree']}:{it['name']}"
        it["id"] = match_id
        it["severity"], it["reason"] = exp.judge(match_id, st, sample, it["ftype"])
        if it["nfiles"] < n_files[it["ftype"]]:
            it["severity"] = "WARN" if it["severity"] != "FAIL" else "FAIL"
            it["desc"] += f"  [only in {it['nfiles']}/{n_files[it['ftype']]} files]"
            if it["status"] == "OK":
                it["status"] = "INCONSISTENT"
    return items


def _components(it):
    if it["ftype"] in ("caf", "flatcaf"):
        return [c for c in it["name"].split(".") if c]
    return [it["tree"]] + [c for c in re.split(r"[./]", it["name"]) if c]


def _join(ftype, comps):
    if ftype in ("caf", "flatcaf"):
        return ".".join(comps)
    return comps[0] + (":" + ".".join(comps[1:]) if len(comps) > 1 else "")


def collapse(items, exp, sample, min_size=3):
    """Find maximal collections (name prefixes / whole trees) in which *every*
    variable is non-OK, e.g. rec.crt_hits.* all EMPTY in SBND. Returns
    {prefix: row}; covered items get it['covered_by'] = prefix."""
    by_prefix = defaultdict(list)
    for it in items.values():
        if it["kind"] != "var":
            continue
        comps = _components(it)
        for d in range(1 if it["ftype"] not in ("caf", "flatcaf") else 2, len(comps)):
            by_prefix[(it["ftype"], tuple(comps[:d]))].append(it)
    rows = {}
    for (ft, pre) in sorted(by_prefix, key=lambda k: len(k[1])):
        its = by_prefix[(ft, pre)]
        if len(its) < min_size or any(i.get("covered_by") for i in its):
            continue
        if any(i["status"] == "OK" for i in its):
            continue
        if all(i["severity"] in ("INFO", "PASS") for i in its):
            continue   # all expected already; nothing to shout about
        key = _join(ft, list(pre))
        brk = Counter(i["status"] for i in its)
        status = "EMPTY_COLLECTION" if set(brk) <= {"EMPTY", "NO_ENTRIES"} or (
            brk.get("EMPTY", 0) and all(i["status"] == "EMPTY" or i["name"].endswith("..length")
                                        for i in its)) else "UNSET_COLLECTION"
        cid = f"{its[0]['tree']}:{key}" if ft in ("caf", "flatcaf") else key
        sev, reason = exp.judge(cid, "EMPTY" if status == "EMPTY_COLLECTION" else status, sample, ft)
        for i in its:
            i["covered_by"] = key
            if sev in ("INFO", "PASS") and i["severity"] == "WARN":
                i["severity"], i["reason"] = sev, reason
        rows[key] = {"kind": "collection", "ftype": ft, "tree": its[0]["tree"], "name": key + ".*",
                     "id": cid, "member_statuses": sorted(brk),
                     "group": its[0]["group"], "status": status, "severity": sev, "reason": reason,
                     "desc": f"all {len(its)} variables: " +
                             ", ".join(f"{n} {s}" for s, n in brk.most_common()),
                     "n": len(its)}
    return rows


def compare_reference(items, results, exp, sample):
    """Branches present in the reference snapshot for this file type but in none of the
    inspected files. -> (missing rows grouped by prefix, per-filetype info for the report)."""
    rows, info = [], {}
    for ft in sorted({r["type"] for r in results}):
        ref = reference.load(exp.references_dir, ft)
        if ref is None:
            info[ft] = {"status": "no reference"}
            continue
        if ref.get("schema_version") != reference.SCHEMA_VERSION:
            info[ft] = {"status": "reference made with an older tool version; re-save it",
                        "definition": ref.get("definition")}
            continue
        ids = reference.ids_for(items, results, ft)
        missing = sorted(set(ref["ids"]) - ids)
        added = sorted(ids - set(ref["ids"]))
        info[ft] = {"status": "compared", "definition": ref["definition"], "software": ref.get("software"),
                    "n_ref": len(ref["ids"]), "n_new": len(ids), "missing": missing, "added": added}
        # judge each missing id (baselines may accept a removal), then group by prefix
        groups = defaultdict(list)
        for mid in missing:
            sev, reason = exp.judge(mid, "MISSING", sample, ft)
            if sev != "WARN":
                continue
            label = known_issue(exp, mid, "MISSING", sample, ft)
            groups[(reference.prefix_of(mid), label)].append(mid)
        for (pre, label), mids in sorted(groups.items()):
            tree = pre.split(":")[0]
            short = [m.split(":", 1)[1] if ":" in m else m for m in mids]
            rows.append({"kind": "missing", "ftype": ft, "tree": tree, "id": mids[0] if len(mids) == 1 else pre,
                         "ids": mids, "name": short[0] if len(mids) == 1 else pre.split(":", 1)[-1] + ".*",
                         "group": pre.split(":", 1)[-1] if ":" in pre else pre, "status": "MISSING",
                         "severity": "WARN", "reason": "", "known_issue": label,
                         "desc": f"{len(mids)} in reference {ref['definition'][:60]}, in none of the "
                                 f"inspected files: " + ", ".join(x.split(".")[-1] for x in short[:6])
                                 + (" ..." if len(short) > 6 else "")})
    return rows, info


def stage_summary(args, items, exp, sample, all_checks, missing_rows=(), ref_info=None):
    stage(5, "Variable health")
    if not items:
        console.print("  [dim]nothing to summarize[/]")
        return {}, [], {}
    collections = collapse(items, exp, sample)
    groups = defaultdict(list)
    for it in items.values():
        groups[(it["ftype"], it["group"])].append(it)

    tab = Table(box=box.SIMPLE_HEAD, header_style="bold")
    tab.add_column("type", style="dim")
    tab.add_column("group")
    tab.add_column("items", justify="right")
    tab.add_column("[green]ok[/]", justify="right")
    tab.add_column("[blue]expected[/]", justify="right")
    tab.add_column("[yellow]flagged[/]", justify="right")
    tab.add_column("flag breakdown")
    for (ft, g), its in sorted(groups.items()):
        ok = sum(1 for i in its if i["status"] == "OK")
        info = sum(1 for i in its if i["status"] != "OK" and i["severity"] in ("INFO", "PASS"))
        flag = [i for i in its if i["severity"] in ("WARN", "FAIL")]
        brk = Counter(i["status"] for i in flag)
        tab.add_row(ft, g, str(len(its)), str(ok) if ok else "[dim]0[/]",
                    f"[blue]{info}[/]" if info else "[dim]0[/]",
                    f"[yellow]{len(flag)}[/]" if flag else "[dim]0[/]",
                    ", ".join(f"{n} {s}" for s, n in brk.most_common()))
    console.print(tab)

    # Known issues: understood problems, still WEIRD, reported together under their label.
    for it in list(items.values()) + list(collections.values()):
        if it["severity"] in ("WARN", "FAIL"):
            it["known_issue"] = known_issue(exp, it["id"], it["status"], sample, it["ftype"])
    known = defaultdict(list)
    for it in items.values():
        if it.get("known_issue"):
            known[it["known_issue"]].append(it["id"])
    for r in missing_rows:
        if r.get("known_issue"):
            known[r["known_issue"]].extend(r["ids"])

    if ref_info:
        stage_reference_report(ref_info, missing_rows, all_checks)
    if known:
        kt = Table(box=box.SIMPLE_HEAD, header_style="bold", title="Known issues (understood, still flagged)",
                   title_justify="left", title_style="bold magenta")
        kt.add_column("issue", style="magenta")
        kt.add_column("items", justify="right")
        kt.add_column("examples", overflow="fold", style="dim")
        for label, ids in known.items():
            kt.add_row(label, str(len(ids)), ", ".join(x.split(":", 1)[-1] for x in ids[:4]))
            all_checks.append(Check("WARN", "known." + label, f"Known issue: {label} ({len(ids)} items)"))
        console.print(kt)

    n_flag_items = sum(1 for i in items.values() if i["severity"] in ("WARN", "FAIL")
                       and not i.get("known_issue"))
    rows = [i for i in items.values() if not i.get("covered_by")] + list(collections.values())
    flagged = sorted((i for i in rows if i["severity"] in ("WARN", "FAIL") and not i.get("known_issue")),
                     key=lambda i: (i["ftype"], i["group"], i["kind"] != "collection",
                                    i["status"], i["name"]))
    shown = flagged if args.max_flagged <= 0 else flagged[:args.max_flagged]
    if flagged:
        ft = Table(box=box.SIMPLE_HEAD, header_style="bold",
                   title=f"Flagged ({n_flag_items} items in {len(flagged)} rows; "
                         f"collections where every variable is odd are collapsed to one row)",
                   title_justify="left", title_style="bold yellow")
        ft.add_column("status", style="yellow", no_wrap=True)
        ft.add_column("group", style="dim")
        ft.add_column("variable / histogram / product", overflow="fold")
        ft.add_column("values", overflow="fold")
        for i in shown:
            ft.add_row(i["status"], i["group"],
                       Text(i["name"], style="bold") if i["kind"] == "collection" else i["name"],
                       i["desc"])
        console.print(ft)
        if len(shown) < len(flagged):
            console.print(f"  [dim]... {len(flagged) - len(shown)} more in the JSON report "
                          f"(or use --max-flagged 0)[/]")
    if args.show_expected:
        exp_items = sorted((i for i in rows if i["status"] != "OK"
                            and i["severity"] in ("INFO", "PASS")),
                           key=lambda i: (i["ftype"], i["group"], i["name"]))
        et = Table(box=box.SIMPLE_HEAD, header_style="bold", title=f"Expected oddities ({len(exp_items)})",
                   title_justify="left", title_style="bold blue")
        et.add_column("status", style="blue", no_wrap=True)
        et.add_column("group", style="dim")
        et.add_column("variable", overflow="fold")
        et.add_column("reason", style="dim", overflow="fold")
        for i in exp_items:
            et.add_row(i["status"], i["group"], i["name"], i["reason"] or "tool limitation")
        console.print(et)

    lvl = "WARN" if flagged else "PASS"
    all_checks.append(Check(lvl, "vars.flagged",
                            f"{n_flag_items} of {len(items)} items flagged ({len(flagged)} rows)"
                            + (", not counting known issues" if known else "")))
    flagged_missing = [r for r in missing_rows if not r.get("known_issue")]
    return collections, flagged + flagged_missing, dict(known)


def stage_reference_report(ref_info, missing_rows, all_checks):
    """Print the 'missing vs reference' section and add its checks."""
    for ft, inf in ref_info.items():
        if inf["status"] != "compared":
            c = Check("INFO", "ref." + ft, f"{ft}: {inf['status']} (no missing-branch check)")
            all_checks.append(c)
            show_check(c)
            continue
        rows = [r for r in missing_rows if r["ftype"] == ft and not r.get("known_issue")]
        n_miss = sum(len(r["ids"]) for r in rows)
        ref = f"reference {inf['definition']} ({inf.get('software')})"
        if n_miss:
            c = Check("WARN", "ref.missing." + ft, f"{ft}: {n_miss} branches missing vs {ref}")
        else:
            c = Check("PASS", "ref.missing." + ft, f"{ft}: no branches missing vs {ref}"
                      + (" (apart from known issues)" if any(r["ftype"] == ft for r in missing_rows) else ""))
        all_checks.append(c)
        show_check(c)
        if inf["added"]:
            all_checks.append(Check("INFO", "ref.added." + ft,
                                    f"{ft}: {len(inf['added'])} branches not in the reference (new)"))
            console.print(f"  {ICON['INFO']} {ft}: {len(inf['added'])} branches not in the reference (new)")
        if rows:
            mt = Table(box=box.SIMPLE_HEAD, header_style="bold", title=f"Missing vs reference ({ft})",
                       title_justify="left", title_style="bold yellow")
            mt.add_column("group", style="dim")
            mt.add_column("missing", justify="right", style="yellow")
            mt.add_column("branches", overflow="fold")
            for r in rows:
                mt.add_row(r["group"], str(len(r["ids"])),
                           ", ".join(x.split(":", 1)[-1] for x in r["ids"][:8])
                           + (f" ... (+{len(r['ids']) - 8})" if len(r["ids"]) > 8 else ""))
            console.print(mt)


def write_baseline(path, flagged, defname, sample, stream):
    """Append one exact-match expectation rule per flagged row to a YAML file
    (merging with rules already there), so these oddities count as expected
    in future runs on the same kind of sample."""
    import yaml
    rules = []
    if os.path.exists(path):
        with open(path) as f:
            rules = (yaml.safe_load(f) or {}).get("expected", []) or []
    index = {(r["match"], json.dumps(r.get("when", {}), sort_keys=True)): r for r in rules}
    who = os.environ.get("USER", "")
    added = 0
    for it in flagged:
        when = {"sample": sample, "filetype": it["ftype"]}
        if stream:
            when["stream"] = re.escape(stream)
        if it["kind"] == "missing":
            for mid in it["ids"]:
                k = ("^" + re.escape(mid) + "$", json.dumps(when, sort_keys=True))
                if k not in index:
                    r = {"match": k[0], "allow": ["MISSING"], "when": when,
                         "reason": f"accepted removal, seen in {defname} ({datetime.date.today()}, {who})"}
                    rules.append(r)
                    index[k] = r
                    added += 1
            continue
        if it["kind"] == "collection":
            match = "^" + re.escape(it["id"]) + r"(\.|$)"
            allow = {it["status"], "EMPTY", *it["member_statuses"]}
        else:
            match = "^" + re.escape(it["id"]) + "$"
            allow = {it["status"]}
        k = (match, json.dumps(when, sort_keys=True))
        if k in index:
            index[k]["allow"] = sorted(set(index[k]["allow"]) | allow)
            continue
        r = {"match": match, "allow": sorted(allow), "when": when,
             "reason": f"accepted baseline from {defname} ({datetime.date.today()}, {who}): "
                       f"{it['desc'][:80]}"}
        rules.append(r)
        index[k] = r
        added += 1
    header = ("# Accepted-baseline expectations, written by sbnd-healthcheck --write-baseline.\n"
              "# Each rule marks an oddity seen in a reviewed sample as expected for the same\n"
              "# sample type / file type / stream. Edit or delete rules freely.\n")
    with open(path, "w") as f:
        f.write(header)
        yaml.safe_dump({"expected": rules}, f, sort_keys=False, width=120, allow_unicode=True)
    return added, len(rules)


def verdict(all_checks):
    levels = [c.level for c in all_checks]
    if "FAIL" in levels:
        return "BROKEN"
    if "WARN" in levels:
        return "WEIRD"
    return "GOOD"


# ------------------------------------------------------------------ main
def parse_args(argv):
    user = os.environ.get("USER") or getpass.getuser()
    p = argparse.ArgumentParser(
        prog="sbnd-healthcheck",
        description="Health check of the files in a SAM definition: metadata, staging, "
                    "file structure and per-variable contents. Exit code 0=GOOD 1=WEIRD 2=BROKEN.")
    p.add_argument("defname", help="SAM definition name")
    p.add_argument("-n", "--nfiles", type=int, default=5, help="files to inspect (default 5)")
    p.add_argument("--seed", type=int, default=0, help="seed for choosing which files (default 0)")
    p.add_argument("--max-events", type=int, default=None,
                   help="read at most this many entries per file (default: all)")
    p.add_argument("--cache-dir", default=f"/exp/sbnd/data/users/{user}/temp_healthcheck_files",
                   help="where copied files and reports go")
    p.add_argument("--no-copy", action="store_true", help="read files in place from dCache")
    p.add_argument("--expectations", default=default_expectations_path(),
                   help="expectations YAML (default: bundled default.yaml)")
    p.add_argument("--max-flagged", type=int, default=60,
                   help="max flagged items printed (0 = all; all are in the JSON)")
    p.add_argument("--show-expected", action="store_true",
                   help="also list items whose oddities are expected (INFO)")
    p.add_argument("--meta-limit", type=int, default=5000,
                   help="max files for metadata/locality checks (default 5000)")
    p.add_argument("--report-dir", default=None, help="default: <cache-dir>/reports")
    p.add_argument("--report-stem", default=None, help=argparse.SUPPRESS)  # set by `batch`
    p.add_argument("--save-reference", action="store_true",
                   help="save this run's full list of branches as the reference for its file type "
                        "(expectations/references/<filetype>.json); later runs report branches missing from it")
    p.add_argument("--write-baseline", metavar="YAML", default=None,
                   help="after reviewing a run: append every flagged row as an expected-oddity rule "
                        "(scoped to this sample type, file type and SAM data_stream) to this YAML. "
                        "Put it in expectations/baselines/ to have default.yaml pick it up.")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    t0 = time.time()
    exp = Expectations(args.expectations)
    started = datetime.datetime.now()
    console.print(Panel(
        Group(Text("SBND production health check", style="bold"),
              Text(args.defname, style="cyan"),
              Text(f"{started:%Y-%m-%d %H:%M}   nfiles={args.nfiles}   "
                   f"expectations={os.path.basename(args.expectations)}"
                   + (f" (+{len(exp.sources) - 1} included)" if len(exp.sources) > 1 else ""),
                   style="dim")),
        box=box.ROUNDED, border_style="cyan", expand=False))

    all_checks = []
    samc = sam.Sam()
    files, meta_files, mds, summary = stage_sam(args, samc, exp, all_checks)
    results, items, collections, flagged = [], {}, {}, []
    missing_rows, ref_info, known = [], {}, {}
    sample = "unknown"
    if files:
        ftypes = {md.get("file_type") for md in mds.values()}
        sample = ftypes.pop() if len(ftypes) == 1 else "unknown"
        streams = {md.get("data_stream") for md in mds.values()} - {None}
        exp.stream = streams.pop() if len(streams) == 1 else None
        chosen, locs, loc_state = stage_staging(args, samc, meta_files, mds, all_checks)
        if chosen:
            missing_md = [f for f in chosen if f not in mds]
            if missing_md:
                mds.update(samc.metadata(missing_md))
            paths = stage_fetch(args, chosen, locs, mds, all_checks)
            if paths:
                results = stage_inspect(args, paths, mds, exp, sample, all_checks)
                items = aggregate(results, exp, sample)
                missing_rows, ref_info = compare_reference(items, results, exp, sample)
                collections, flagged, known = stage_summary(args, items, exp, sample, all_checks,
                                                            missing_rows, ref_info)
                if args.save_reference:
                    for ft in sorted({r["type"] for r in results}):
                        p = reference.save(exp.references_dir, ft,
                                           reference.ids_for(items, results, ft), args.defname, summary)
                        console.print(f"  [blue]Saved {ft} reference ({args.defname}) to {p}[/]")
                if args.write_baseline:
                    added, total = write_baseline(args.write_baseline, flagged, args.defname,
                                                  sample, exp.stream)
                    console.print(f"  [blue]Wrote {added} new rule(s) to {args.write_baseline} "
                                  f"({total} total). They apply from the next run.[/]")

    v = verdict(all_checks)
    style, code = VERDICT[v]
    stage(6, "Verdict")
    counts = Counter(c.level for c in all_checks)
    fails = [c for c in all_checks if c.level == "FAIL"]
    body = [Text(f"  {v}  ", style=style),
            Text(f"{counts.get('FAIL', 0)} failed, {counts.get('WARN', 0)} warnings, "
                 f"{counts.get('PASS', 0)} passed checks   ({time.time() - t0:.0f}s)")]
    for c in fails[:8]:
        body.append(Text.from_markup(f"{ICON['FAIL']} {c.message}"))
    if v == "WEIRD":
        body.append(Text("Something looks off: review the flagged items / warnings above. "
                         "Expected oddities can be recorded in the expectations YAML.", style="dim"))
    console.print(Panel(Group(*body), box=box.HEAVY, border_style=style.split()[-1], expand=False))

    # Reports
    rdir = args.report_dir or os.path.join(args.cache_dir, "reports")
    try:
        os.makedirs(rdir, exist_ok=True)
        stem = args.report_stem or os.path.join(rdir, f"{args.defname}_{started:%Y%m%d_%H%M%S}")
        os.makedirs(os.path.dirname(stem), exist_ok=True)
        report = {
            "definition": args.defname, "started": started.isoformat(), "verdict": v,
            "args": vars(args), "sam_summary": summary, "sample": sample,
            "checks": [c.to_dict() for c in all_checks],
            "files": [{k: r.get(k) for k in ("file", "path", "type", "entries", "sam_events", "trees",
                                             "hist_dirs", "counters", "time")} |
                      {"checks": [c.to_dict() for c in r["checks"]]} for r in results],
            "items": {iid: {k: it.get(k) for k in ("kind", "ftype", "tree", "group", "name", "status",
                                                   "severity", "reason", "desc", "nfiles",
                                                   "covered_by", "id", "known_issue")} |
                      {"stats": {k: (None if isinstance(x, float) and x in (float("inf"), float("-inf"))
                                     else x) for k, x in it["stats"].items()}}
                      for iid, it in items.items()},
            "collections": collections,
            "reference": ref_info,
            "missing_rows": missing_rows,
            "known_issues": known,
        }
        with open(stem + ".json", "w") as f:
            json.dump(report, f, indent=1, default=str)
        console.print(f"[dim]report: {stem}.json[/]")
        console.print(f"[dim]log:    {stem}.html[/]")
        console.save_html(stem + ".html")
    except OSError as e:
        console.print(f"[red]Could not write report: {e}[/]")
    return code
