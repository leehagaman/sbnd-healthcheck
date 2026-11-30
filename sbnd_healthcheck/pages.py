"""Render batch results as terminal-style pages (SVG via rich), one summary page
plus one page per checked definition. cron/daily.sh turns them into a PDF."""
import datetime
import io
import json
import os
from collections import Counter, defaultdict

from rich import box
from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.terminal_theme import MONOKAI, TerminalTheme

# Light theme for the summary page, so it stands apart from the dark per-definition pages.
# Darker variants of the usual ANSI colours, to stay readable on white.
LIGHT = TerminalTheme(
    (255, 255, 255), (30, 30, 30),
    [(0, 0, 0), (190, 30, 30), (25, 130, 45), (170, 110, 0),
     (35, 85, 200), (150, 45, 150), (0, 125, 145), (120, 120, 120)],
    [(90, 90, 90), (220, 50, 50), (40, 160, 60), (200, 140, 0),
     (60, 110, 230), (180, 70, 180), (0, 150, 170), (60, 60, 60)])
from rich.text import Text

WIDTH = 150
MAX_FLAGGED = 45
MAX_GROUPS = 40

ICON = {"PASS": "[green]✔[/]", "INFO": "[blue]ℹ[/]", "WARN": "[yellow]⚠[/]", "FAIL": "[bold red]✘[/]"}
LEVEL_STYLE = {"PASS": "green", "INFO": "blue", "WARN": "yellow", "FAIL": "bold red"}
# fixed colours (not ANSI names) so the badges look the same on the light and dark pages
VERDICT_STYLE = {"GOOD": "bold #000000 on #2e9e44", "WEIRD": "bold #000000 on #f2c037",
                 "BROKEN": "bold #ffffff on #d63a3a", "ERROR": "bold #ffffff on #a040a0"}


def _plain_svg_format():
    """rich's SVG template without the window frame (title bar, coloured dots, rounded border):
    just the terminal background. The viewBox is filled in by _to_svg, which knows the size."""
    from rich._export_format import CONSOLE_SVG_FORMAT
    fmt = CONSOLE_SVG_FORMAT.replace('viewBox="0 0 {width} {height}"',
                                     'viewBox="__VIEWBOX__" data-size="{terminal_width} {terminal_height}"')
    fmt = fmt.replace("{chrome}", '<rect x="-12" y="-12" width="__BGW__" height="__BGH__" fill="__BG__"/>')
    return fmt.replace('transform="translate({terminal_x}, {terminal_y})"', 'transform="translate(0, 0)"')


def _to_svg(console, path, theme=MONOKAI, pad=12):
    import re
    svg = console.export_svg(theme=theme, code_format=_plain_svg_format())
    tw, th = (float(x) for x in re.search(r'data-size="([\d.]+) ([\d.]+)"', svg).groups())
    svg = (svg.replace("__VIEWBOX__", f"{-pad} {-pad} {tw + 2 * pad} {th + 2 * pad}")
              .replace("__BGW__", str(tw + 2 * pad)).replace("__BGH__", str(th + 2 * pad))
              .replace("__BG__", theme.background_color.hex))
    with open(path, "w") as f:
        f.write(svg)


def _console():
    return Console(record=True, width=WIDTH, file=io.StringIO(), highlight=False,
                   color_system="truecolor", force_terminal=True)


def _short(s, n=70):
    return s if len(s) <= n else s[:n // 2 - 1] + "…" + s[-(n // 2 - 1):]


def _rule(c, title):
    c.print()
    c.rule(f"[bold cyan]{title}", align="left", style="cyan")


def reference_text(rep):
    """One line per file type: which reference set/definition this report was compared to."""
    out = []
    for ft, inf in ((rep or {}).get("reference") or {}).items():
        if inf.get("definition"):
            line = (f"Reference ({ft}): set '{inf['set']}': {inf['definition']} "
                    f"({inf.get('ref_sample')}, {inf.get('software')})")
            if inf["status"] != "compared":
                line += f" [{inf['status']}]"
            for n in inf.get("notes", []):
                line += f"  NOTE: {n}"
        else:
            line = f"Reference ({ft}): none ({inf['status']})"
        out.append(line)
    return out


def _load_report(rec):
    if rec.get("report_json") and os.path.exists(rec["report_json"]):
        with open(rec["report_json"]) as f:
            return json.load(f)
    return None


def summary_page(results, info, args):
    c = _console()
    cnt = Counter(r["verdict"] for r in results.values())
    head = Text.assemble(("SBND production health check: daily summary", "bold"), "\n",
                         (f"{datetime.date.today()}   ", "dim"),
                         *[(f" {n} {v} ", VERDICT_STYLE[v]) for v, n in cnt.items()],
                         *([] if results else [("nothing new to check", "dim")]))
    c.print(Panel(head, box=box.ROUNDED, border_style="cyan", expand=False))
    c.print(f"[dim]Watching SAM definitions by '{args.user}' created since {info['after']}: "
            f"{info['listed']} listed, {info['checkable']} of a checkable file type.[/]")
    _rule(c, "Checked definitions")
    t = Table(box=box.SIMPLE_HEAD, header_style="bold")
    for col, j in (("verdict", "center"), ("definition", "left"), ("why", "left"), ("files", "right"),
                   ("flagged rows", "right"), ("missing", "right"), ("reference", "left"), ("time", "right")):
        t.add_column(col, justify=j, overflow="fold")
    order = {"BROKEN": 0, "ERROR": 1, "WEIRD": 2, "GOOD": 3}
    for name, r in sorted(results.items(), key=lambda kv: order.get(kv[1]["verdict"], 9)):
        flagged = next((p for p in r.get("problems", []) if "items flagged" in p), "")
        rows = flagged.split("(")[-1].split(" rows")[0] if "rows" in flagged else "-"
        rep = _load_report(r) or {}
        refs = [inf for inf in (rep.get("reference") or {}).values()]
        ref = ", ".join(sorted({inf.get("set", "none") + (" (!)" if inf.get("notes") else "") for inf in refs})) or "-"
        nmiss = sum(len(m["ids"]) for m in rep.get("missing_rows", []) if not m.get("known_issue"))
        t.add_row(Text(f" {r['verdict']} ", style=VERDICT_STYLE.get(r["verdict"], "")), name,
                  r["reason"], str(r.get("nfiles", "-")), rows,
                  Text(str(nmiss), style="yellow" if nmiss else "dim"), ref, f"{r['seconds']}s")
    c.print(t)
    probs = [(n, r) for n, r in results.items() if r["verdict"] in ("BROKEN", "ERROR")]
    if probs:
        _rule(c, "Failures")
        for n, r in probs:
            c.print(f"[bold]{n}[/]")
            for p in r.get("problems", []) or ["no report written; see log: " + r["log"]]:
                c.print(f"  {ICON['FAIL']} {p}")
    c.print()
    c.print("[dim]'missing' = branches in the reference but in none of the inspected files (known issues "
            "not counted). '(!)' = the reference is a different kind of sample (data/MC or software "
            "family), so some missing/new branches are expected from that alone.[/]")
    c.print("[dim]One page per definition follows. Full reports (HTML + JSON) and logs are listed "
            "in the email text.[/]")
    return c


def definition_page(name, rec):
    c = _console()
    verdict = rec["verdict"]
    rep = _load_report(rec)
    head = Text.assemble((f" {verdict} ", VERDICT_STYLE.get(verdict, "")), "  ", (name, "bold cyan"),
                         "\n", (f"{rec['reason']} · {rec.get('nfiles')} files in definition · "
                                f"checked in {rec['seconds']}s", "dim"))
    for line in reference_text(rep):
        head.append("\n" + line, style="magenta" if "NOTE" in line or "none" in line else "dim")
    c.print(Panel(head, box=box.HEAVY, border_style=VERDICT_STYLE.get(verdict, "white").split()[-1],
                  expand=True))
    if rep is None:
        c.print(f"[red]No report was written (exit {rec['exit_code']}). Log: {rec['log']}[/]")
        return c

    s = rep.get("sam_summary") or {}
    st = Table(box=None, show_header=False, pad_edge=False)
    st.add_column(style="bold")
    st.add_column()
    st.add_row("Type / tier", f"{s.get('file_type')}  /  {s.get('data_tier')}  ({s.get('file_format')})")
    st.add_row("Software", str(s.get("software")))
    st.add_row("Production / stage", f"{s.get('production')}  /  {s.get('stage')}")
    st.add_row("Stream", str(s.get("stream")))
    st.add_row("Events (SAM)", str(s.get("events")))

    ck = Table(box=None, show_header=False, pad_edge=False)
    ck.add_column()
    for chk in rep["checks"]:
        if chk["key"].startswith("file.") and chk["level"] == "PASS":
            continue      # per-file passes are summarized in the file table
        ck.add_row(f"{ICON[chk['level']]}  {chk['message']}")
    side = Table.grid(expand=True, padding=(0, 4))
    side.add_column(ratio=1)
    side.add_column(ratio=1)
    side.add_row(st, ck)
    _rule(c, "SAM and checks")
    c.print(side)

    _rule(c, "Files inspected")
    ft = Table(box=box.SIMPLE_HEAD, header_style="bold")
    for col in ("file", "type", "entries", "SAM evts", "checks", "time"):
        ft.add_column(col, justify="left" if col in ("file", "type", "checks") else "right")
    for fr in rep["files"]:
        lv = max((chk["level"] for chk in fr["checks"]), default="PASS",
                 key=["PASS", "INFO", "WARN", "FAIL"].index)
        ft.add_row(Text(_short(fr["file"], 60), style=LEVEL_STYLE[lv] if lv != "PASS" else ""),
                   fr["type"], str(fr["entries"]) if fr.get("entries") is not None else "-",
                   str(fr.get("sam_events")), " ".join(ICON[chk["level"]] for chk in fr["checks"]) or "-",
                   f"{fr.get('time', 0):.1f}s")
    c.print(ft)

    known = rep.get("known_issues") or {}
    if known:
        _rule(c, "Known issues (understood, still flagged)")
        for label, ids in known.items():
            c.print(f"  [magenta]⚠  {label}[/]  [dim]{len(ids)} items, e.g. "
                    + ", ".join(x.split(":", 1)[-1] for x in ids[:4]) + "[/]")

    for ft, inf in (rep.get("reference") or {}).items():
        if inf.get("status") != "compared":
            continue
        miss = [r for r in rep.get("missing_rows", []) if r["ftype"] == ft and not r.get("known_issue")]
        n = sum(len(r["ids"]) for r in miss)
        _rule(c, f"Compared with reference ({ft}: {inf['definition']}, {inf.get('software')})")
        c.print(f"  {ICON['PASS']}  {inf.get('n_same', 0)} oddities same as in the reference (expected)")
        if inf.get("n_changed"):
            c.print(f"  {ICON['WARN']}  {inf['n_changed']} branches with a different status than in the "
                    f"reference (flagged below, marked [reference: ...])")
        if inf.get("n_not_in_ref"):
            c.print(f"  {ICON['WARN']}  {inf['n_not_in_ref']} flagged branches that are not in the reference")
        if not miss:
            c.print(f"  {ICON['PASS']}  no branches missing  [dim]({len(inf.get('added', []))} new "
                    f"branches not in the reference)[/]")
        else:
            mt = Table(box=box.SIMPLE_HEAD, header_style="bold")
            mt.add_column("group", style="dim")
            mt.add_column("missing", justify="right", style="yellow")
            mt.add_column("branches", overflow="fold")
            for r in miss[:20]:
                mt.add_row(r["group"], str(len(r["ids"])),
                           ", ".join(x.split(":", 1)[-1] for x in r["ids"][:6])
                           + (f" ... (+{len(r['ids']) - 6})" if len(r["ids"]) > 6 else ""))
            c.print(mt)
            c.print(f"  [yellow]{n} branches missing[/]  [dim]({len(inf.get('added', []))} new branches "
                    f"not in the reference)[/]")

    items = rep.get("items", {})
    colls = rep.get("collections", {}) or {}
    groups = defaultdict(list)
    for it in items.values():
        groups[(it["ftype"], it["group"])].append(it)
    _rule(c, f"Variable health ({len(items)} items)")
    gt = Table(box=box.SIMPLE_HEAD, header_style="bold")
    gt.add_column("group")
    gt.add_column("items", justify="right")
    gt.add_column("[green]ok[/]", justify="right")
    gt.add_column("[blue]expected[/]", justify="right")
    gt.add_column("[yellow]flagged[/]", justify="right")
    gt.add_column("flag breakdown")
    ranked = sorted(groups.items(), key=lambda kv: (-sum(i["severity"] in ("WARN", "FAIL")
                                                         and not i.get("known_issue") for i in kv[1]),
                                                     kv[0]))
    for (ft_, g), its in ranked[:MAX_GROUPS]:
        ok = sum(i["status"] == "OK" for i in its)
        exp = sum(i["status"] != "OK" and i["severity"] in ("INFO", "PASS") for i in its)
        fl = [i for i in its if i["severity"] in ("WARN", "FAIL") and not i.get("known_issue")]
        brk = Counter(i["status"] for i in fl)
        gt.add_row(g, str(len(its)), str(ok) if ok else "[dim]0[/]",
                   f"[blue]{exp}[/]" if exp else "[dim]0[/]",
                   f"[yellow]{len(fl)}[/]" if fl else "[dim]0[/]",
                   ", ".join(f"{n} {k}" for k, n in brk.most_common(4)))
    c.print(gt)
    if len(ranked) > MAX_GROUPS:
        c.print(f"[dim]  ... {len(ranked) - MAX_GROUPS} more groups (fewest flags) in the full report[/]")

    rows = [i for i in items.values() if not i.get("covered_by")] + list(colls.values())
    flagged = sorted((i for i in rows if i["severity"] in ("WARN", "FAIL") and not i.get("known_issue")),
                     key=lambda i: (i["group"], i["kind"] != "collection", i["status"], i["name"]))
    if flagged:
        tt = Table(box=box.SIMPLE_HEAD, header_style="bold",
                   title=f"Flagged ({len(flagged)} rows; collections with every variable odd are one row)",
                   title_justify="left", title_style="bold yellow")
        tt.add_column("status", style="yellow", no_wrap=True)
        tt.add_column("group", style="dim")
        tt.add_column("variable / histogram / product", overflow="fold")
        tt.add_column("values", overflow="fold")
        for i in flagged[:MAX_FLAGGED]:
            tt.add_row(i["status"], i["group"],
                       Text(i["name"], style="bold") if i["kind"] == "collection" else i["name"],
                       i.get("desc", ""))
        c.print(tt)
        if len(flagged) > MAX_FLAGGED:
            c.print(f"[dim]  ... {len(flagged) - MAX_FLAGGED} more flagged rows in the full report[/]")
    c.print()
    c.print(f"[dim]report: {rec.get('report_html')}[/]")
    return c


def write_pages(outdir, results, info, args):
    """Write 00_summary.svg, 01_<def>.svg, ... into outdir. Returns the paths."""
    os.makedirs(outdir, exist_ok=True)
    pages = [("00_summary", "summary", summary_page(results, info, args))]
    order = {"BROKEN": 0, "ERROR": 1, "WEIRD": 2, "GOOD": 3}
    for k, (name, rec) in enumerate(sorted(results.items(),
                                           key=lambda kv: order.get(kv[1]["verdict"], 9)), 1):
        pages.append((f"{k:02d}_{name}", name, definition_page(name, rec)))
    paths = []
    for stem, title, c in pages:
        p = os.path.join(outdir, stem + ".svg")
        _to_svg(c, p, theme=LIGHT if stem == "00_summary" else MONOKAI)
        paths.append(p)
    return paths
