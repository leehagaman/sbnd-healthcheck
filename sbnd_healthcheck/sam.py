"""SAM queries: definition, file list, metadata, locations, dCache locality."""
import os
import random
import re
from concurrent.futures import ThreadPoolExecutor

import samweb_client

from .checks import Check

CHUNK = 200

# SAM data_tier / file_format -> the file type we expect to find inside.
TIER_TO_TYPE = {
    "flat_caf": "flatcaf",
    "caf": "caf",
    "reconstructed": "art",
    "simulated": "art",
    "generated": "art",
    "detector-simulated": "art",
    "raw": "art",
    "decoded-raw": "art",
    "artroot": "art",
}

# event_count is handled separately: SAM drops the field when it is 0.
REQUIRED_FIELDS = ["file_type", "file_format", "data_tier", "application", "parents"]
CONSISTENT_FIELDS = ["file_type", "file_format", "data_tier", "application.version",
                     "production.name", "sbnd_project.stage"]


def _get(md, dotted):
    """md['application.version'] -> md['application']['version'] as well as flat keys."""
    if dotted in md:
        return md[dotted]
    cur = md
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


class Sam:
    def __init__(self):
        self.c = samweb_client.SAMWebClient(experiment="sbnd")

    def describe(self, defname):
        return self.c.descDefinitionDict(defname)

    def list_files(self, defname):
        return sorted(self.c.listFiles(defname=defname))

    def metadata(self, files, progress=None):
        out = {}
        for i in range(0, len(files), CHUNK):
            for md in self.c.getMultipleMetadata(files[i:i + CHUNK]):
                out[md["file_name"]] = md
            if progress:
                progress(min(i + CHUNK, len(files)))
        return out

    def locate(self, files, progress=None):
        """filename -> directory on disk (first dCache/enstore location), or None."""
        out = {}
        for i in range(0, len(files), CHUNK):
            res = self.c.locateFiles(files[i:i + CHUNK])
            for fn, locs in res.items():
                out[fn] = None
                for loc in locs:
                    path = loc.get("full_path", "")
                    path = re.sub(r"^[a-z]+:", "", path)   # dcache: / enstore:
                    path = re.sub(r"\(.*\)$", "", path)    # enstore tape label
                    if path:
                        out[fn] = path
                        break
            if progress:
                progress(min(i + CHUNK, len(files)))
        return out


def locality(directory, fname):
    """dCache locality string: ONLINE, NEARLINE, ONLINE_AND_NEARLINE, or our own
    LOCAL / MISSING / UNKNOWN / NO_LOCATION."""
    if directory is None:
        return "NO_LOCATION"
    full = os.path.join(directory, fname)
    if not directory.startswith("/pnfs"):
        return "LOCAL" if os.path.exists(full) else "MISSING"
    try:
        with open(os.path.join(directory, f".(get)({fname})(locality)")) as f:
            return f.read().strip() or "UNKNOWN"
    except OSError:
        return "MISSING" if not os.path.exists(full) else "UNKNOWN"


def localities(locations, progress=None, workers=16):
    items = list(locations.items())
    out = {}
    with ThreadPoolExecutor(workers) as pool:
        for n, (fn, loc) in enumerate(pool.map(lambda kv: (kv[0], locality(kv[1], kv[0])), items), 1):
            out[fn] = loc
            if progress:
                progress(n)
    return out


def is_readable(loc):
    return loc in ("ONLINE", "ONLINE_AND_NEARLINE", "LOCAL")


def select_files(files, locs, n, seed, mds=None):
    """Pick n readable, non-empty files, reproducibly shuffled so we don't always
    test the first files alphabetically."""
    order = list(files)
    random.Random(seed).shuffle(order)
    mds = mds or {}
    return [f for f in order if is_readable(locs.get(f))
            and event_count(mds.get(f, {})) != 0][:n]


def event_count(md):
    """SAM omits event_count when it is 0; fall back to sbn_dm.event_count."""
    n = md.get("event_count")
    if n is None:
        n = md.get("sbn_dm.event_count")
    return n


def metadata_checks(defname, files, meta_files, mds, max_empty_fraction=0.1,
                    small_file_ratio=0.2, max_small_fraction=0.01):
    """Checks that need only SAM metadata (run over meta_files, all files or a sample)."""
    checks = []
    if not files:
        checks.append(Check("FAIL", "sam.files", f"Definition {defname} has no files"))
        return checks
    checks.append(Check("PASS", "sam.files", f"{len(files)} files in definition"))

    missing_md = [f for f in meta_files if f not in mds]
    if missing_md:
        checks.append(Check("FAIL", "sam.metadata", f"{len(missing_md)} files have no metadata",
                            details=missing_md[:20]))

    for field in REQUIRED_FIELDS:
        lacking = [f for f, md in mds.items() if _get(md, field) in (None, "", [])]
        if lacking:
            lvl = "WARN" if field == "parents" else "FAIL"
            checks.append(Check(lvl, f"sam.field.{field}",
                                f"{len(lacking)}/{len(mds)} files missing metadata field '{field}'",
                                details=lacking[:20]))

    nocount = [f for f, md in mds.items() if event_count(md) is None]
    if nocount:
        checks.append(Check("FAIL", "sam.field.event_count",
                            f"{len(nocount)}/{len(mds)} files have no event_count "
                            f"(nor sbn_dm.event_count)", details=nocount[:20]))
    zero = [f for f, md in mds.items() if event_count(md) == 0]
    tot = sum(event_count(md) or 0 for md in mds.values())
    if zero and len(zero) == len(mds):
        checks.append(Check("FAIL", "sam.event_count", "All files have 0 events"))
    elif zero:
        frac = len(zero) / len(mds)
        lvl = "WARN" if frac > max_empty_fraction else "INFO"
        checks.append(Check(lvl, "sam.event_count",
                            f"{tot} events; {len(zero)}/{len(mds)} files ({100*frac:.1f}%) have 0 events "
                            f"(all events filtered out; limit {100*max_empty_fraction:.0f}%)",
                            details=zero[:20]))
    else:
        checks.append(Check("PASS", "sam.event_count", f"{tot} events total, none of the files empty"))

    # Files far smaller per event than the rest usually hold fewer events than event_count says
    # (seen in gen1: a 50-event flatCAF holding 2 entries). Cheap to spot from metadata alone.
    per = sorted((md["file_size"] / event_count(md), f) for f, md in mds.items()
                 if md.get("file_size") and event_count(md))
    if len(per) >= 20:
        med = per[len(per) // 2][0]
        small = [f for x, f in per if x < small_file_ratio * med]
        if small:
            frac = len(small) / len(per)
            checks.append(Check("WARN" if frac > max_small_fraction else "INFO", "sam.small_files",
                                f"{len(small)}/{len(per)} files ({100*frac:.2f}%) are under "
                                f"{100*small_file_ratio:.0f}% of the median size per event "
                                f"({med/1e3:.0f} kB): their event_count may be wrong",
                                details=small[:20]))

    bad = [f for f, md in mds.items() if md.get("content_status", "good") != "good"]
    if bad:
        checks.append(Check("WARN", "sam.content_status",
                            f"{len(bad)} files with content_status != good", details=bad[:20]))

    for field in CONSISTENT_FIELDS:
        vals = {}
        for f, md in mds.items():
            vals.setdefault(str(_get(md, field)), []).append(f)
        if len(vals) > 1:
            checks.append(Check("WARN", f"sam.consistent.{field}",
                                f"Mixed values of '{field}': " +
                                ", ".join(f"{v} ({len(fs)})" for v, fs in vals.items())))
    return checks


def summarize(mds):
    """A few headline values for display."""
    def vals(field):
        s = sorted({str(_get(md, field)) for md in mds.values() if _get(md, field) is not None})
        return ", ".join(s) if s else "-"
    return {
        "file_type": vals("file_type"),
        "data_tier": vals("data_tier"),
        "file_format": vals("file_format"),
        "software": vals("application.version"),
        "production": vals("production.name"),
        "stage": vals("sbnd_project.stage"),
        "stream": vals("data_stream"),
        "events": sum(event_count(md) or 0 for md in mds.values()),
        "bytes": sum(md.get("file_size") or 0 for md in mds.values()),
    }


def event_number_list(md):
    s = md.get("sbnd.event_number_list")
    if not s:
        return None
    return sorted(int(x) for x in s.split("_") if x)
