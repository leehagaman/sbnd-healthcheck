"""`sbnd-healthcheck batch`: find new production SAM definitions and check them.

Meant to run once a day from cron (see cron/daily.sh). Each run:
  1. lists definitions created by --user (default sbndpro) in the last --lookback-days,
  2. keeps those whose name ends in a file type the health check understands,
  3. picks the ones never checked before, or whose file count has grown a lot since
     (production still filling them),
  4. runs the normal health check on each (as a subprocess, with a timeout),
  5. records the outcome in a state file and writes a plain-text summary (the email body).
"""
import argparse
import datetime
import fcntl
import getpass
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import sam

CHECKABLE = r"_(reco1|larcvreco1|larcv|histreco2|caf|flatcaf)_sbnd$"
VERDICTS = {0: "GOOD", 1: "WEIRD", 2: "BROKEN"}


def parse_args(argv):
    user = os.environ.get("USER") or getpass.getuser()
    p = argparse.ArgumentParser(prog="sbnd-healthcheck batch",
                                description="Discover new SAM definitions and health-check them.")
    p.add_argument("--user", default="sbndpro", help="SAM definition owner to watch (default sbndpro)")
    p.add_argument("--lookback-days", type=int, default=14,
                   help="consider definitions created in the last N days (default 14)")
    p.add_argument("--include", default=CHECKABLE, help="regex a definition name must match")
    p.add_argument("--exclude", default=None, help="regex of definition names to skip")
    p.add_argument("--latest", type=int, default=None,
                   help="only check the N newest definitions that need checking (for testing)")
    p.add_argument("--recheck", action="store_true",
                   help="also check definitions that were already checked (with --latest: the N newest)")
    p.add_argument("--defs", nargs="+", default=None, help="check exactly these definitions")
    p.add_argument("--max-checks", type=int, default=10,
                   help="check at most this many definitions per run; the rest wait (default 10)")
    p.add_argument("--regrow", type=float, default=1.25,
                   help="re-check a definition when its file count has grown by this factor (default 1.25)")
    p.add_argument("--timeout", type=int, default=3600, help="seconds allowed per definition")
    p.add_argument("--nfiles", type=int, default=5, help="files inspected per definition")
    p.add_argument("--cache-dir", default=f"/exp/sbnd/data/users/{user}/temp_healthcheck_files")
    p.add_argument("--clean-days", type=float, default=3,
                   help="delete copied ROOT files older than this many days (reports are kept)")
    p.add_argument("--summary", default=None, help="also write the summary text to this file")
    p.add_argument("--pages-dir", default=None,
                   help="write a summary page and one page per checked definition here as SVG "
                        "(cron/daily.sh turns them into the PDF attachment)")
    p.add_argument("--mark-seen", action="store_true",
                   help="record everything that would be checked as seen, without checking it "
                        "(to skip a backlog); they are still re-checked if their file count grows")
    p.add_argument("--dry-run", action="store_true", help="discover and print the plan; check nothing")
    return p.parse_args(argv)


# ------------------------------------------------------------------ state
def load_state(path):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {"defs": {}, "seen": {}, "runs": []}


def save_state(state, path):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


# ------------------------------------------------------------------ discovery
def discover(args, samc, state):
    """-> (plan, info). plan: list of (defname, reason, nfiles), newest first."""
    after = (datetime.date.today() - datetime.timedelta(days=args.lookback_days)).isoformat()
    if args.defs:
        names = list(args.defs)
    else:
        names = samc.c.listDefinitions(user=args.user, after=after)
    inc = re.compile(args.include)
    exc = re.compile(args.exclude) if args.exclude else None
    checkable = [n for n in names if args.defs or (inc.search(n) and not (exc and exc.search(n)))]
    skipped = sorted(set(names) - set(checkable))

    # creation times (cached in state, they never change)
    for n in checkable:
        if n not in state["seen"]:
            try:
                state["seen"][n] = {"create_time": samc.describe(n).get("create_time", "")}
            except Exception as e:
                state["seen"][n] = {"create_time": "", "error": str(e)[:200]}
    checkable.sort(key=lambda n: state["seen"][n].get("create_time", ""), reverse=True)
    n_checkable = len(checkable)

    plan, waiting_empty = [], []
    for n in checkable:
        try:
            nfiles = samc.c.countFiles(defname=n)
        except Exception:
            nfiles = None
        prev = state["defs"].get(n)
        if args.defs:
            plan.append((n, "requested", nfiles))
        elif not nfiles:
            waiting_empty.append(n)          # definition exists but has no files yet
        elif prev is None:
            plan.append((n, "new", nfiles))
        elif args.recheck:
            plan.append((n, f"re-check (was {prev.get('verdict')})", nfiles))
        elif prev.get("nfiles") and nfiles >= args.regrow * prev["nfiles"]:
            plan.append((n, f"grew {prev['nfiles']} -> {nfiles} files", nfiles))
    if args.latest:
        plan = plan[:args.latest]
    info = {"after": after, "listed": len(names), "checkable": n_checkable,
            "skipped": skipped, "empty": waiting_empty}
    return plan, info


# ------------------------------------------------------------------ running
def run_check(args, defname, batch_dir):
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = os.path.join(args.cache_dir, "reports", f"{defname}_{ts}")
    log = os.path.join(batch_dir, "logs", f"{defname}_{ts}.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    cmd = [sys.executable, "-m", "sbnd_healthcheck", defname, "--nfiles", str(args.nfiles),
           "--cache-dir", args.cache_dir, "--report-stem", stem, "--max-flagged", "200"]
    env = dict(os.environ, COLUMNS="160")
    t0 = time.time()
    try:
        with open(log, "w") as lf:
            rc = subprocess.run(cmd, stdout=lf, stderr=subprocess.STDOUT, env=env,
                                timeout=args.timeout).returncode
    except subprocess.TimeoutExpired:
        rc = "timeout"
    rec = {"last_checked": datetime.datetime.now().isoformat(timespec="seconds"),
           "exit_code": rc, "verdict": VERDICTS.get(rc, "ERROR"), "log": log,
           "report_json": stem + ".json" if os.path.exists(stem + ".json") else None,
           "report_html": stem + ".html" if os.path.exists(stem + ".html") else None,
           "seconds": round(time.time() - t0)}
    if rec["report_json"]:
        with open(rec["report_json"]) as f:
            rep = json.load(f)
        rec["problems"] = [c["message"] for c in rep["checks"]
                           if c["level"] in ("FAIL", "WARN")][:8]
        from .pages import reference_text
        rec["reference"] = reference_text(rep)
    return rec


def clean_cache(cache_dir, days):
    """Remove copied-file directories (only ones holding nothing but .root/.part
    files) not touched in `days` days. Reports and batch state are never touched."""
    removed = []
    cutoff = time.time() - days * 86400
    for d in glob.glob(os.path.join(cache_dir, "*")):
        if not os.path.isdir(d) or os.path.basename(d) in ("reports", "batch"):
            continue
        files = [os.path.join(d, f) for f in os.listdir(d)]
        if not files or not all(f.endswith((".root", ".part")) and os.path.isfile(f) for f in files):
            continue
        if max(os.path.getmtime(f) for f in files) < cutoff:
            shutil.rmtree(d)
            removed.append(os.path.basename(d))
    return removed


# ------------------------------------------------------------------ summary
ORDER = {"BROKEN": 0, "ERROR": 1, "WEIRD": 2, "GOOD": 3}


def email_text(results, subject):
    """Minimal mail: first line is the subject, then one 'VERDICT  definition' line per
    checked definition (worst first), so Slack search finds a definition and its verdict.
    The details are in the attached PDF."""
    lines = [subject]
    for name, r in sorted(results.items(), key=lambda kv: (ORDER.get(kv[1]["verdict"], 9), kv[0])):
        lines.append(f"{r['verdict']:<6}  {name}")
    if not results:
        lines.append("Nothing new to check today.")
    return "\n".join(lines) + "\n"


def summarize(results, plan, info, waiting, removed, args):
    cnt = {v: sum(1 for r in results.values() if r["verdict"] == v)
           for v in ("BROKEN", "WEIRD", "GOOD", "ERROR")}
    head = (f"[sbnd-healthcheck] {datetime.date.today()}: {len(results)} checked"
            + (" - " + ", ".join(f"{n} {v}" for v, n in cnt.items() if n) if results else ""))
    lines = [head, ""]
    lines.append(f"Watching SAM definitions by '{args.user}' created since {info['after']}: "
                 f"{info['listed']} listed, {info['checkable']} of a checkable file type.")
    lines.append(f"This run: {len(plan)} to check, {len(results)} checked, {len(waiting)} waiting "
                 f"for a later run (--max-checks {args.max_checks}).")
    lines.append("")
    for v in ("BROKEN", "ERROR", "WEIRD", "GOOD"):
        for name, r in results.items():
            if r["verdict"] != v:
                continue
            lines.append(f"{v:<7} {name}")
            lines.append(f"        {r['reason']}, {r.get('nfiles')} files, {r['seconds']}s")
            for msg in r.get("problems", []):
                lines.append(f"        - {msg}")
            for ref in r.get("reference", []):
                lines.append(f"        {ref}")
            lines.append(f"        report: {r.get('report_html') or '(none)'}")
            lines.append(f"        log:    {r['log']}")
            lines.append("")
    if not results:
        lines += ["Nothing new to check today.", ""]
    if waiting:
        lines.append("Waiting for a later run: " + ", ".join(waiting))
    if info["empty"]:
        lines.append(f"Definitions with no files yet ({len(info['empty'])}): " + ", ".join(info["empty"][:10]))
    if removed:
        lines.append(f"Cleaned cached copies older than {args.clean_days} days: {len(removed)} definitions")
    lines.append(f"Not a checkable file type ({len(info['skipped'])}), e.g.: "
                 + ", ".join(info["skipped"][:5]))
    return "\n".join(lines) + "\n"


def main(argv):
    args = parse_args(argv)
    batch_dir = os.path.join(args.cache_dir, "batch")
    os.makedirs(batch_dir, exist_ok=True)
    state_path = os.path.join(batch_dir, "state.json")

    # flock is released automatically if the process dies (e.g. node reboot), so no stale locks
    lock = open(os.path.join(batch_dir, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("[sbnd-healthcheck] another batch run is still in progress; skipping this one")
        return 3

    state = load_state(state_path)
    samc = sam.Sam()
    plan, info = discover(args, samc, state)
    save_state(state, state_path)

    if args.mark_seen:
        now = datetime.datetime.now().isoformat(timespec="seconds")
        for n, reason, nfiles in plan:
            state["defs"][n] = {"verdict": "SKIPPED", "nfiles": nfiles, "last_checked": now,
                                "reason": "marked seen (backlog skipped)"}
        save_state(state, state_path)
        print(f"Marked {len(plan)} definitions as seen without checking them.")
        return 0

    todo, waiting = plan[:args.max_checks], [n for n, _, _ in plan[args.max_checks:]]
    if args.dry_run:
        print(f"Dry run: {info['listed']} definitions by {args.user} since {info['after']}, "
              f"{info['checkable']} checkable, {len(info['empty'])} still empty.")
        for n, reason, nf in todo:
            print(f"  would check  {n}  ({reason}, {nf} files)")
        for n in waiting:
            print(f"  would wait   {n}")
        print(f"  skipped (not a checkable type): {len(info['skipped'])}")
        return 0

    removed = clean_cache(args.cache_dir, args.clean_days)
    results = {}
    for n, reason, nfiles in todo:
        print(f"checking {n} ({reason}) ...", flush=True)
        rec = run_check(args, n, batch_dir)
        rec.update({"reason": reason, "nfiles": nfiles})
        results[n] = rec
        state["defs"][n] = rec
        save_state(state, state_path)        # after each one, so a crash loses at most one
        print(f"  -> {rec['verdict']} in {rec['seconds']}s", flush=True)

    text = summarize(results, plan, info, waiting, removed, args)
    state["runs"] = (state.get("runs", []) + [{
        "time": datetime.datetime.now().isoformat(timespec="seconds"),
        "checked": {n: r["verdict"] for n, r in results.items()}}])[-200:]
    save_state(state, state_path)
    if args.summary:
        with open(args.summary, "w") as f:
            f.write(email_text(results, text.splitlines()[0]))
    if args.pages_dir:
        try:
            from .pages import write_pages
            write_pages(args.pages_dir, results, info, args)
        except Exception as e:      # never lose the text summary because of the PDF
            print(f"[sbnd-healthcheck] could not render pages: {type(e).__name__}: {e}")
    print(text)
    return 1 if any(r["verdict"] == "ERROR" for r in results.values()) else 0
