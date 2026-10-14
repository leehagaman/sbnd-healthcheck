#!/bin/bash
# Daily health-check run, meant for cron (see crontab.example).
# Finds new sbndpro SAM definitions, checks them, and emails a summary.
# Extra arguments are passed to `sbnd-healthcheck batch` (e.g. --dry-run, --latest 3).
#
#   HC_MAILTO   where the summary goes; default is the #sbnd_health_check_tests Slack channel
#               (testing). Several addresses may be given, space separated.
#               Set it empty (HC_MAILTO= ./daily.sh) to print the summary instead of mailing it.
#   HC_MAILFROM sender address (default $USER@fnal.gov). Mail sent with the default
#               machine sender (user@sbndgpvmNN.fnal.gov) is silently dropped before
#               reaching Slack; a real fnal.gov address gets through.
#
# Slack channel email addresses:
#   #sbnd_health_check_tests  sbnd_health_check_tes-aaaawmspt4ikm3zzqgo2grob3q@shortbaseline.slack.com
#   #sbnd_ci_validation       sbnd_ci_validation-aaaatqeypowlc7xmp5vuguizb4@shortbaseline.slack.com

HC_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
HC_MAILTO="${HC_MAILTO-sbnd_health_check_tes-aaaawmspt4ikm3zzqgo2grob3q@shortbaseline.slack.com}"
HC_MAILFROM="${HC_MAILFROM:-${USER}@fnal.gov}"
OUTDIR="/exp/sbnd/data/users/${USER}/temp_healthcheck_files/batch"
mkdir -p "$OUTDIR/runs"

stamp=$(date +%Y%m%d_%H%M%S)
summary="$OUTDIR/runs/summary_${stamp}.txt"
log="$OUTDIR/runs/run_${stamp}.log"
pages="$OUTDIR/runs/pages_${stamp}"
pdf="$OUTDIR/runs/sbnd-healthcheck_${stamp}.pdf"

"$HC_DIR/sbnd-healthcheck" batch --summary "$summary" --pages-dir "$pages" "$@" > "$log" 2>&1
rc=$?

# Pages (SVG, drawn by rich like the terminal output) -> one PDF: summary page first, then
# one page per definition. Done here on the host because the SL7 container has no
# rsvg-convert/pdfunite. Each page is converted on its own so it keeps its own height.
attach=()
if compgen -G "$pages/*.svg" > /dev/null && command -v rsvg-convert > /dev/null; then
    for svg in "$pages"/*.svg; do rsvg-convert -f pdf -o "${svg%.svg}.pdf" "$svg"; done
    if pdfunite "$pages"/*.pdf "$pdf" 2>> "$log"; then
        attach=(-a "$pdf")
        rm -rf "$pages"
    fi
fi

if [[ -s "$summary" ]]; then
    subject=$(head -1 "$summary")
    body="$summary"
else
    # The batch run died before writing a summary: send the log instead.
    subject="[sbnd-healthcheck] $(date +%F): ERROR, batch run failed (exit $rc) on $(hostname -s)"
    body="$log"
fi
[[ $rc -ne 0 && -s "$summary" ]] && subject="$subject (exit $rc)"

if [[ -n "$HC_MAILTO" ]]; then
    { cat "$body"; echo; echo "-- sent by $HC_DIR/cron/daily.sh on $(hostname -s); full log: $log"; } \
        | mail -r "$HC_MAILFROM" "${attach[@]}" -s "$subject" $HC_MAILTO
else
    cat "$body"
fi

# keep the last 60 days of run logs/summaries/PDFs
find "$OUTDIR/runs" -mindepth 1 -mtime +60 -delete 2>/dev/null
exit $rc
