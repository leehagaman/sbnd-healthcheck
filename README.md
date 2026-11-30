# sbnd-healthcheck

Production health check for the files in a SAM definition. It checks SAM metadata
and staging, copies a few files, works out what kind of files they are, and
checks every variable, histogram and art product for empty, NaN, constant or
default-valued contents. It ends with a verdict:

| verdict | meaning | exit code |
|---|---|---|
| **GOOD** | nothing unexpected | 0 |
| **WEIRD** | warnings / flagged variables that need a human look | 1 |
| **BROKEN** | hard failures (missing metadata, more events in a file than SAM says, unreadable files, nothing staged) | 2 |

## Usage

```bash
# from the AL9 host (re-launches itself in the SL7 container) or from an SL7 shell
/exp/sbnd/app/users/lhagaman/sbn_validation/sbnd-healthcheck <sam_definition> [options]

# optional, in ~/.bashrc, so that plain `sbnd-healthcheck` works from any directory:
alias sbnd-healthcheck=/path/to/sbnd-healthcheck/sbnd-healthcheck

sbnd-healthcheck test_SBND2026A_gen2_InTime-Run2b_beamlight_v10_14_02_06_flatcaf_sbnd
sbnd-healthcheck <def> -n 10 --seed 3        # 10 different files
sbnd-healthcheck <def> --no-copy             # read from /pnfs in place
sbnd-healthcheck <def> --max-flagged 0       # print every flagged row
sbnd-healthcheck <def> --show-expected       # also list oddities marked as expected
```

The first run sets up `sbndcode` (`HC_SBNDCODE_VERSION`, default `v10_14_02_03`) and
pip-installs `uproot`, `awkward`, `rich` and `pyyaml` into `pylib/`.

Outputs (under `--cache-dir`, default `/exp/sbnd/data/users/$USER/temp_healthcheck_files`):
- `<defname>/` holds the copied files. They're re-used if the size matches SAM.
- `reports/<defname>_<time>.json` is the full machine-readable result, including stats for every variable.
- `reports/<defname>_<time>.html` is a coloured copy of the terminal output.

## Stages

1. **SAM definition**: file list and metadata for every file. Checks required fields,
   `event_count > 0`, `content_status`, and that tier, format, version and stage are the same across files.
2. **Locality / staging**: dCache locality (`ONLINE` / `NEARLINE`) for every file. Picks
   `--nfiles` (default 5) online files with a reproducible shuffle (`--seed`).
3. **Fetch**: copies to the cache, with a size check against SAM.
4. **Inspect**: classifies each file from its contents:

   | type | recognised by | what is checked |
   |---|---|---|
   | `flatcaf` | `recTree` with `rec.*` leaves | every leaf |
   | `caf` | `recTree` split StandardRecord | every leaf that uproot can read (a few nested objects are reported as UNREADABLE) |
   | `larcv` | `sparse3d_*_tree`, `cluster3d_*_tree`, ... | every leaf of every product tree |
   | `ntuple` | TFileService directories | every tree leaf and histogram |
   | `art` | `Events` + art metadata trees | each data product: presence and payload size per event |

   Each file also gets these checks: main-tree entries = SAM `event_count`, event numbers =
   SAM `sbnd.event_number_list`, and all LArCV trees have the same number of entries.
   Fewer events than SAM says is a WARN (downstream metadata is mostly copied from the parent,
   so a job that lost events can keep the parent's count); more events than SAM is a FAIL.
5. **Variable health**: stats are combined over the files, and each item gets a status:
   `EMPTY`, `NO_ENTRIES`, `ALL_NAN`, `ALL_SENTINEL`, `CONSTANT`, `MOSTLY_NAN`,
   `MOSTLY_SENTINEL`, `EMPTY_HIST`, `NOT_PRESENT`, `PARTIAL`, `LIKELY_EMPTY`, `UNREADABLE`
   or `OK`. When every variable in a collection is odd (e.g. `rec.crt_hits.*` all empty),
   the collection is shown as one `EMPTY_COLLECTION` / `UNSET_COLLECTION` row.
6. **Verdict**.

## Expectations

`sbnd_healthcheck/expectations/default.yaml` sets the sentinel values, the thresholds, and
rules that mark *expected* oddities as INFO instead of WARN (for example, truth
branches are empty in data). It also holds the reference sets and known issues
described below. The rules there are general (e.g. truth branches are empty in data); anything
specific to a sample type comes from its reference.

### References: branches and their expected state, from one SAM definition

A reference is one reviewed SAM definition per file type. Its snapshot,
`expectations/references/<set>/<filetype>.json`, records every variable, tree, histogram and
art product, **and each one's status** (OK, EMPTY, CONSTANT, ALL_NAN, ...). Each run compares
against it branch by branch:
- a flagged branch with **the same status as in the reference** counts as expected;
- a branch that was OK in the reference and is now odd, or whose status changed, stays flagged
  (WEIRD) and shows `[reference: <status>]`;
- a branch in the reference but in none of the inspected files is **MISSING** (WEIRD);
- branches not in the reference are judged on their own and marked `[not in reference]`.

Only 5 files are inspected, so a variable that is almost always one value (e.g. `npizero = 0`)
can look CONSTANT in one sample and not in another. The snapshot therefore also stores, for each
OK variable, how often it takes its most common value. "Constant now, OK in the reference" counts
as expected when the reference was already at least 90% one value (`thresholds.reference_mode_fraction`).
Likewise, a variable that is mostly NaN counts as the same whether its few finite values happen to be
equal (CONSTANT) or not (MOSTLY_NAN).

`references:` in `default.yaml` lists the sets in match order. Each has a name, a description,
a folder and an optional `when:` (sample `data`/`mc`, a regex on the SAM software version, a
regex on the stream). Oddities depend on the stream (e.g. BNB info is empty in offbeam data),
so data references are per stream. Branch lists are the same across streams within a version.

| set | used for | reference definitions |
|---|---|---|
| gen2 data bnblight | data v10_14, bnblight | `data_SBND2026A_Gen2_Run3_BeamLight_Fixed_Dev_Data_v10_14_02_08_*` |
| gen2 data offbeamlight | data v10_14, offbeamlight | `data_SBND2026A_Gen2_Run3_OffBeamLight_Fixed_Dev_Data_v10_14_02_08_*` |
| gen2 data crossingmuon | data v10_14, crossingmuon | `data_SBND2026A_Gen2_Run2_2026Summer_DENT_SN_v10_14_02_04_*` |
| gen2 data (other streams) | data v10_14, other streams | same files as gen2 bnblight |
| mc v10_14 | mc v10_14 | `mc_SBND2026A_Gen2_GENIE_INCL_MC_prodgenie_corsika_proton_rockbox0p1_sbnd_CV_v10_14_02_09_*` |
| mc v10_22 | mc v10_22 | `test_triton_SBND2026A_prodgenie_corsika_proton_nu_spill_tpc_sbnd_CV_v10_22_00_*` |
| mc v10_06 | mc v10_06 | `mc_SBND2026A_GiBUU_FakeData_MoreStats_*` |
| gen1 data bnblight | data v10_06, bnblight | `data_SBND2026A_gen1_Run1-Post1e20_beamlight_*` |
| gen1 data offbeamlight | everything else (fallback) | `data_SBND2026A_gen1_OffBeam-Run1-Post1e20_offbeamlight_*` |

To change or add a reference, edit `references:` and run
`sbnd-healthcheck <def> --save-reference --reference-set "<name>"` once per file type.
The snapshots are plain JSON in the repo, so reference changes show up as git diffs.
Every report states the set and definition it was compared against. It adds a NOTE when the
reference is a different kind of sample (data vs MC, another software family, or a newer version).

### Known issues

`known_issues:` in `default.yaml` names problems that are understood but that we still want to see,
e.g. `SPINE output (rec.dlp) missing or empty`. Matching items keep the verdict WEIRD,
**even if the reference has the same problem**, and are grouped under their label in a
"Known issues" section instead of the flagged list.

### SAM notes
- SAM leaves out `event_count` when it is 0, so the tool falls back to `sbn_dm.event_count`.
  Files with 0 events (every event filtered out) are reported as INFO, or as WARN above
  `thresholds.max_empty_file_fraction` (10%), and are skipped when choosing files to inspect.
- For definitions with more than `--meta-limit` (5000) files, metadata and locality are
  checked on a random 5000-file sample.
- dCache `UNAVAILABLE` (pool offline) is reported separately from NEARLINE (on tape).


## Daily automatic checks (`batch` + cron)

```bash
sbnd-healthcheck batch --dry-run          # what would be checked now
sbnd-healthcheck batch --latest 3         # check the 3 newest checkable definitions
HC_MAILTO= cron/daily.sh --latest 3       # same, as cron would run it, printing instead of mailing
```

`batch` lists the SAM definitions created by `sbndpro` in the last 14 days (`--user`,
`--lookback-days`). It keeps the ones whose names end in a checkable file type
(`_{reco1,larcvreco1,larcv,histreco2,caf,flatcaf}_sbnd`), and checks:
- definitions it has never checked, and
- definitions whose file count has grown by 25% since they were last checked (production still running).

It checks at most `--max-checks` (10) per run, newest first; the rest wait for the next run.

Each check runs in a subprocess with a timeout. State, logs and summaries are in
`/exp/sbnd/data/users/$USER/temp_healthcheck_files/batch/`, and reports in `.../reports/`.
Copied ROOT files older than `--clean-days` (3) are deleted at the start of each run.

`cron/daily.sh` runs the batch and mails a minimal summary to a Slack channel (`HC_MAILTO`;
currently `#sbnd_health_check_tests`, with the `#sbnd_ci_validation` address noted in the script).
The mail is sent from `$USER@fnal.gov` (`HC_MAILFROM`): mail from the machine's own address
(`user@sbndgpvmNN.fnal.gov`) is silently dropped before it reaches Slack.
If the batch run crashes, it mails the log instead.

The mail body only lists `VERDICT  definition`, one per line, worst first, so that Slack search
finds them. The full text summary is in the run log under `batch/runs/`. The mail has a PDF attached: a summary page, then one page per checked definition, drawn like
the terminal output. `batch --pages-dir` writes the pages as SVG inside the container, and
`daily.sh` converts each one to PDF on the host (`rsvg-convert`) and joins them (`pdfunite`).

For testing, `cron/daily.sh --latest 3 --recheck` re-checks the 3 newest definitions and posts the results.

### The cron job

The daily run is a user crontab on **sbndgpvm03**: every day at 06:15, `cron/daily.sh`, posting to
`#sbnd_health_check_tests`. Crontabs belong to one node, so the job runs only on that GPVM.

**One-time setup** (or to move the job to another GPVM):

```bash
kcroninit                          # creates a cron Kerberos keytab; asks for your password
crontab cron/crontab.example       # installs it; REPLACES any existing crontab (use `crontab -e` to merge)
crontab -l                         # check
```

The keytab is needed because `/nashome` and `/exp` are Kerberos-mounted NFS: without it the job
can't read its own files. On EL9 cron jobs get a ticket from the keytab automatically, with no
`kcron` prefix. No grid token is needed: files are read through the `/pnfs` mount and SAM
queries are anonymous.

**Is it still running?** Check after a reboot, a password change, or when the daily post doesn't
show up in Slack:

```bash
ssh sbndgpvm03
crontab -l                                         # the 06:15 line should be there
systemctl is-active crond                          # "active"
ls -l /var/kerberos/krb5/user/$(id -u)/client.keytab   # the kcron keytab exists
ls -lt /exp/sbnd/data/users/$USER/temp_healthcheck_files/batch/runs | head   # a run_*.log from today?
```

**What survives a reboot:** the crontab and keytab are stored on the node, so they normally
survive a reboot and nothing needs restarting. They can be lost when the GPVM is rebuilt or
reinstalled (e.g. an OS upgrade), and a Kerberos password change invalidates the keytab.
Fix it as follows:
- `crontab -l` empty → reinstall with `crontab cron/crontab.example`.
- keytab missing, or the run log shows `Permission denied` / stale-file-handle errors on `/exp` or
  `/nashome` → run `kcroninit` again (it needs your password).
- a day was missed (the node was down at 06:15) → nothing is lost: the next run picks up all
  definitions from the last 14 days. After a longer outage, catch up by hand with
  `cron/daily.sh --lookback-days 30 --max-checks 100`.

If anything goes wrong before `daily.sh` can mail Slack (e.g. the script can't be read), cron
mails its output to the `MAILTO` address in the crontab. `daily.sh` holds a lock, so a run that is
still going when the next one starts makes the new one exit instead of overlapping.

To stop the daily posts: `crontab -r` (removes the whole crontab), or comment out the line with
`crontab -e`.
