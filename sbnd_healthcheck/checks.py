"""Check records, per-variable statistics, status classification and expectations."""
import glob
import math
import os
import re
from dataclasses import dataclass, field

import yaml

LEVELS = ["PASS", "INFO", "WARN", "FAIL"]


@dataclass
class Check:
    level: str          # PASS / INFO / WARN / FAIL
    key: str            # machine-readable id, e.g. "file.entries"
    message: str
    details: list = field(default_factory=list)

    def to_dict(self):
        return {"level": self.level, "key": self.key, "message": self.message, "details": self.details}


# ---------------------------------------------------------------- statuses
# Leaf (variable) statuses, most to least severe.
LEAF_STATUSES = ["MISSING", "NO_ENTRIES", "EMPTY", "ALL_NAN", "ALL_SENTINEL", "CONSTANT",
                 "MOSTLY_NAN", "MOSTLY_SENTINEL", "UNREADABLE", "OK"]
# Art-product statuses.
PRODUCT_STATUSES = ["NOT_PRESENT", "PARTIAL", "LIKELY_EMPTY", "OK"]
HIST_STATUSES = ["EMPTY_HIST", "ALL_NAN", "OK"]

# UNREADABLE = our reader (uproot) can't deserialize it; a tool limitation, not a data problem.
DEFAULT_SEVERITY = {s: "WARN" for s in LEAF_STATUSES + PRODUCT_STATUSES + HIST_STATUSES}
DEFAULT_SEVERITY.update({"OK": "PASS", "UNREADABLE": "INFO"})


class Expectations:
    """Loaded from YAML. Rules downgrade expected oddities (e.g. truth branches
    empty in data) from WARN to INFO, with a reason."""

    def __init__(self, path):
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        self.path = path
        self.sentinels = [float(x) for x in cfg.get("sentinels", [])]
        self.skip_trees = [re.compile(p) for p in cfg.get("skip_trees", [])]
        self.skip_leaves = [re.compile(p) for p in cfg.get("skip_leaves", [])]
        self.mostly_nan = float(cfg.get("thresholds", {}).get("mostly_nan", 0.5))
        self.mostly_sentinel = float(cfg.get("thresholds", {}).get("mostly_sentinel", 0.95))
        self.likely_empty_bytes = float(cfg.get("thresholds", {}).get("likely_empty_bytes_per_event", 40))
        self.small_file_ratio = float(cfg.get("thresholds", {}).get("small_file_ratio", 0.2))
        self.max_small_file_fraction = float(cfg.get("thresholds", {}).get("max_small_file_fraction", 0.01))
        self.ref_mode_frac = float(cfg.get("thresholds", {}).get("reference_mode_fraction", 0.9))
        self.max_empty_file_fraction = float(cfg.get("thresholds", {}).get("max_empty_file_fraction", 0.1))
        self.likely_empty_factor = float(cfg.get("thresholds", {}).get("likely_empty_vs_absent", 1.15))
        self.process_aliases = [(re.compile(k), v) for k, v in (cfg.get("process_aliases") or {}).items()]
        # Reference sets for the missing-branch check: the first set whose `when` matches the
        # sample (data/mc, SAM software version, stream) is used. Each set is a folder with one
        # <filetype>.json snapshot per file type.
        here = os.path.dirname(path)
        self.reference_sets = []
        for r in cfg.get("references", []) or []:
            when = r.get("when", {}) or {}
            self.reference_sets.append({
                "name": r["name"], "description": r.get("description", ""),
                "dir": os.path.join(here, r["dir"]),
                "sample": when.get("sample"),
                "version": re.compile(when["version"]) if when.get("version") else None,
                "stream": re.compile(when["stream"]) if when.get("stream") else None})
        # known_issues: understood problems we still want to see. Matching flagged items stay
        # WEIRD but are reported together under the label instead of in the flagged list.
        self.known = []
        for k in cfg.get("known_issues", []) or []:
            when = k.get("when", {}) or {}
            self.known.append({"label": k["label"], "match": re.compile(k["match"]),
                               "statuses": set(k.get("statuses", [])),   # empty = any non-OK status
                               "sample": when.get("sample"), "filetype": when.get("filetype"),
                               "note": k.get("note", "")})
        self.stream = None          # set by the caller once SAM metadata is known
        self.rules = []
        self.sources = [path]
        self._add_rules(cfg.get("expected", []), path)
        # include: other rule files (globs, relative to this file), e.g. accepted baselines
        for pat in cfg.get("include", []) or []:
            for inc in sorted(glob.glob(os.path.join(os.path.dirname(path), pat))):
                with open(inc) as f:
                    self._add_rules((yaml.safe_load(f) or {}).get("expected", []), inc)
                self.sources.append(inc)

    def _add_rules(self, rules, source):
        for r in rules or []:
            when = r.get("when", {}) or {}
            self.rules.append({
                "match": re.compile(r["match"]),
                "allow": set(r.get("allow", [])),
                "sample": when.get("sample"),        # data / mc
                "filetype": when.get("filetype"),    # flatcaf / caf / larcv / art / ntuple
                "stream": re.compile(when["stream"]) if when.get("stream") else None,  # SAM data_stream regex
                "reason": r.get("reason", ""),
                "source": os.path.basename(source),
            })

    def skip_tree(self, tree):
        return any(p.search(tree) for p in self.skip_trees)

    def skip_leaf(self, name):
        return any(p.search(name) for p in self.skip_leaves)

    def judge(self, item_id, status, sample, filetype):
        """-> (severity, reason). item_id is '<tree>:<name>'."""
        sev = DEFAULT_SEVERITY.get(status, "WARN")
        if sev != "WARN":
            return sev, ""
        for r in self.rules:
            if r["sample"] and r["sample"] != sample:
                continue
            if r["filetype"] and r["filetype"] != filetype:
                continue
            if r["stream"] and not (self.stream and r["stream"].fullmatch(self.stream)):
                continue
            if status in r["allow"] and r["match"].search(item_id):
                return "INFO", r["reason"]
        return sev, ""


def reference_set(exp, sample, version, stream, name=None):
    """The reference set for this sample (or the one called `name`), or None."""
    for r in exp.reference_sets:
        if name is not None:
            if r["name"] == name:
                return r
            continue
        if r["sample"] and r["sample"] != sample:
            continue
        if r["version"] and not (version and r["version"].search(version)):
            continue
        if r["stream"] and not (stream and r["stream"].fullmatch(stream)):
            continue
        return r
    return None


def known_issue(exp, item_id, status, sample, filetype):
    """-> label of the first known_issues rule matching this flagged item, or None."""
    for k in exp.known:
        if k["sample"] and k["sample"] != sample:
            continue
        if k["filetype"] and k["filetype"] != filetype:
            continue
        if k["statuses"] and status not in k["statuses"]:
            continue
        if k["match"].search(item_id):
            return k["label"]
    return None


def default_expectations_path():
    return os.path.join(os.path.dirname(__file__), "expectations", "default.yaml")


# ---------------------------------------------------------------- leaf stats
def empty_stats():
    return {"files": 0, "unreadable": 0, "entries": 0, "values": 0, "events_nonempty": None,
            "nan": 0, "inf": 0, "sentinel": 0, "min": math.inf, "max": -math.inf,
            "sum": 0.0, "nunique": 0, "first": None, "is_string": False, "error": None,
            "mode_counts": {}, "mode_n": 0, "mode_frac": None}


def merge_stats(agg, s):
    """Accumulate one file's stats into the running aggregate (in place)."""
    agg["files"] += 1
    if s.get("error"):
        agg["unreadable"] += 1
        agg["error"] = s["error"]
        return agg
    for k in ("entries", "values", "nan", "inf", "sentinel"):
        agg[k] += s[k]
    if s["events_nonempty"] is not None:
        agg["events_nonempty"] = (agg["events_nonempty"] or 0) + s["events_nonempty"]
    agg["min"] = min(agg["min"], s["min"])
    agg["max"] = max(agg["max"], s["max"])
    agg["sum"] += s["sum"]
    agg["nunique"] = max(agg["nunique"], s["nunique"])
    agg["is_string"] = agg["is_string"] or s["is_string"]
    # most common value and how often it occurs (per-file modes combined; approximate)
    if s.get("mode_n"):
        key = str(s["mode"])
        agg["mode_counts"][key] = agg["mode_counts"].get(key, 0) + s["mode_count"]
        agg["mode_n"] += s["mode_n"]
        agg["mode_frac"] = max(agg["mode_counts"].values()) / agg["mode_n"]
    if agg["first"] is None:
        agg["first"] = s["first"]
    elif s["first"] is not None and s["is_string"] and s["first"] != agg["first"]:
        agg["nunique"] = max(agg["nunique"], 2)
    return agg


def leaf_status(a, exp):
    if a["files"] and a["unreadable"] == a["files"]:
        return "UNREADABLE"
    if a["entries"] == 0:
        return "NO_ENTRIES"
    if a["values"] == 0:
        return "EMPTY"
    if a["is_string"]:
        return "CONSTANT" if a["nunique"] <= 1 and a["values"] > 1 else "OK"
    finite = a["values"] - a["nan"] - a["inf"]
    if a["nan"] == a["values"]:
        return "ALL_NAN"
    if finite > 0 and a["sentinel"] == finite:
        return "ALL_SENTINEL"
    if finite > 0 and a["min"] == a["max"] and a["values"] > 1:
        return "CONSTANT"
    if a["nan"] / a["values"] > exp.mostly_nan:
        return "MOSTLY_NAN"
    if finite > 0 and a["sentinel"] / finite > exp.mostly_sentinel:
        return "MOSTLY_SENTINEL"
    return "OK"


def describe_stats(a):
    """Short human description of an aggregated leaf."""
    if a.get("error") and a["unreadable"] == a["files"]:
        return a["error"][:80]
    if a["values"] == 0:
        return f"{a['entries']} entries, all empty"
    if a["is_string"]:
        return f"'{str(a['first'])[:40]}'" + ("" if a["nunique"] <= 1 else f" (+{a['nunique']-1} more)")
    finite = a["values"] - a["nan"] - a["inf"]
    parts = []
    if finite:
        mean = a["sum"] / finite if finite else float("nan")
        if a["min"] == a["max"]:
            parts.append(f"= {fmt(a['min'])}")
        else:
            parts.append(f"[{fmt(a['min'])}, {fmt(a['max'])}] mean {fmt(mean)}")
    if a["nan"]:
        parts.append(f"{100*a['nan']/a['values']:.0f}% NaN")
    if a["sentinel"] and finite:
        parts.append(f"{100*a['sentinel']/finite:.0f}% sentinel")
    parts.append(f"n={a['values']}")
    return ", ".join(parts)


def fmt(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return "nan"
    if isinstance(x, float) and math.isinf(x):
        return "inf" if x > 0 else "-inf"
    if abs(x) >= 1e5 or (abs(x) < 1e-3 and x != 0):
        return f"{x:.3g}"
    if float(x).is_integer():
        return str(int(x))
    return f"{x:.4g}"


def worst(levels):
    idx = max((LEVELS.index(l) for l in levels), default=0)
    return LEVELS[idx]
