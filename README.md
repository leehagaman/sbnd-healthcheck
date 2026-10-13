# sbnd-healthcheck

Production health check for the files in a SAM definition. It checks SAM metadata
and staging, copies a few files, works out what kind of files they are, and
checks every variable, histogram and art product for empty, NaN, constant or
default-valued contents. It ends with a verdict:

| verdict | meaning | exit code |
|---|---|---|
| **GOOD** | nothing unexpected | 0 |
| **WEIRD** | warnings / flagged variables that need a human look | 1 |
| **BROKEN** | hard failures (missing metadata, entry-count or event-list mismatch, unreadable files, nothing staged) | 2 |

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
5. **Variable health**: stats are combined over the files, and each item gets a status:
   `EMPTY`, `NO_ENTRIES`, `ALL_NAN`, `ALL_SENTINEL`, `CONSTANT`, `MOSTLY_NAN`,
   `MOSTLY_SENTINEL`, `EMPTY_HIST`, `NOT_PRESENT`, `PARTIAL`, `LIKELY_EMPTY`, `UNREADABLE`
   or `OK`. When every variable in a collection is odd (e.g. `rec.crt_hits.*` all empty),
   the collection is shown as one `EMPTY_COLLECTION` / `UNSET_COLLECTION` row.
6. **Verdict**.

## Expectations

`sbnd_healthcheck/expectations/default.yaml` sets the sentinel values, the thresholds, and
rules that mark *expected* oddities as INFO instead of WARN (for example, truth
branches are empty in data). Adding rules there, or in a copy passed with `--expectations`,
is how WEIRD becomes GOOD for a known-healthy sample.

### Accepting a reviewed sample as a baseline

Once you've looked at a run and decided the flagged items are fine for that kind of sample:

```bash
sbnd-healthcheck <def> --write-baseline sbnd_healthcheck/expectations/baselines/<name>.yaml
```

This writes one exact-match rule per flagged row. Each rule is scoped to the sample type
(data/mc), the file type and the SAM `data_stream`. `default.yaml` includes
`baselines/*.yaml`, so these rules apply from the next run. Re-running with the same file
merges new rules into it. Each rule's `reason` records which definition and date it came
from. Delete a rule to start flagging that item again.

Current baselines:
- `offbeamlight_{reco1,larcvreco1,histreco2,caf,flatcaf}.yaml`: SBND Run 1 Post1e20
  gen1 offbeam+light (v10_06_00_02 reco1/larcv, v10_06_00_09 calib/caf/flatcaf), accepted
  2026-10-13. Checked to give GOOD on a second, independent set of 5 files (`--seed 1`).

### SAM notes
- SAM leaves out `event_count` when it is 0, so the tool falls back to `sbn_dm.event_count`.
  Files with 0 events (every event filtered out) are reported as INFO, or as WARN above
  `thresholds.max_empty_file_fraction` (10%), and are skipped when choosing files to inspect.
- For definitions with more than `--meta-limit` (5000) files, metadata and locality are
  checked on a random 5000-file sample.
- dCache `UNAVAILABLE` (pool offline) is reported separately from NEARLINE (on tape).

