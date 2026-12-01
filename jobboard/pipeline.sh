#!/usr/bin/env bash
# Full refresh of the job board feed. Safe to run locally or in CI.
#   ./jobboard/pipeline.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# REBUILD_ONLY=1 -> skip every network fetch (WTTJ, France Travail, ATS), the
# e-mail alerts and the LinkedIn card; just rebuild the feed + pages from the
# data already committed in jobboard/data. ~1 min instead of ~18.
REBUILD_ONLY="${REBUILD_ONLY:-0}"
if [ "$REBUILD_ONLY" = "1" ]; then
  echo "REBUILD_ONLY=1 — skipping fetch layers, link check, alerts and LinkedIn"
  export LINKCHECK=0
else

echo "::group::WTTJ browse (layer 1)"
python3 jobboard/sources/wttj.py
echo "::endgroup::"

echo "::group::WTTJ full-remote France (layer 1, best effort)"
python3 jobboard/sources/wttj.py --remote-fr \
  || echo "WTTJ remote-fr browse failed — keeping the previous file"
echo "::endgroup::"

echo "::group::WTTJ enrich (layer 1b)"
python3 jobboard/sources/wttj_enrich.py --workers 10
python3 jobboard/sources/wttj_enrich.py --workers 10 -i jobboard/data/wttj_remote_fr.json \
  || echo "WTTJ remote-fr enrich failed — building with thin rows"
echo "::endgroup::"

echo "::group::France Travail (layer 1c, best effort — needs FT_CLIENT_ID/SECRET)"
if [ -n "${FT_CLIENT_ID:-}" ] || [ -f jobboard/.env ]; then
  python3 jobboard/sources/francetravail.py \
    || echo "France Travail fetch failed — skipping layer 1c"
else
  echo "no France Travail credentials — skipping layer 1c"
fi
echo "::endgroup::"

echo "::group::ATS fetch (layer 3, best effort)"
python3 jobboard/fetch_jobs.py -o jobboard/data/ats_jobs.json \
  || echo "ATS fetch failed — building with WTTJ only"
echo "::endgroup::"

fi  # end of fetch layers (REBUILD_ONLY)

echo "::group::merge + build feed"
python3 jobboard/build.py
echo "::endgroup::"

echo "::group::record daily history"
python3 jobboard/history.py record
echo "::endgroup::"

echo "::group::company profiles (layer 4)"
python3 jobboard/build_companies.py
echo "::endgroup::"

echo "::group::city photos (layer 4.6, best effort — needs network)"
if [ "$REBUILD_ONLY" != "1" ]; then
  python3 jobboard/city_images.py || echo "city image fetch failed — keeping the existing cache"
else
  echo "REBUILD_ONLY=1 — skipping network fetch, using the committed jobboard/data/city_images.json"
fi
echo "::endgroup::"

echo "::group::render static SEO pages (layer 5)"
python3 jobboard/render_pages.py
echo "::endgroup::"

if [ "$REBUILD_ONLY" != "1" ]; then

echo "::group::email alerts (layer 6, best effort — needs EMAILOCTOPUS_*/RESEND_API_KEY)"
python3 jobboard/alerts.py || echo "alerts failed — continuing"
echo "::endgroup::"

echo "::group::LinkedIn daily card (layer 7, best effort)"
python3 jobboard/linkedin_post.py --generate || echo "LinkedIn card generation failed — continuing"
echo "::endgroup::"

fi  # end of alerts + LinkedIn (REBUILD_ONLY)
# Posting to LinkedIn (jobboard/linkedin_post.py --publish) needs the card's
# image live on sudtechjobs.com first, so it runs as its own workflow step
# after the Pages deploy — see .github/workflows/jobboard.yml.

# Layers not in the daily path (slow, rarely change) — run by hand when needed:
#   python3 jobboard/annuaire/frenchtech_amp.py         # French Tech Aix-Marseille
#   python3 jobboard/annuaire/frenchtech_cotedazur.py   # French Tech Côte d'Azur / Sophia-Nice
#   python3 jobboard/annuaire/telecom_valley.py         # cluster Telecom Valley
#   python3 jobboard/annuaire/aktantis.py               # Aktantis / ex-Pôle SCS (deeptech PACA)
#   python3 jobboard/annuaire/medinsoft.py              # Medinsoft (Marseille/Aix)
#   python3 jobboard/merge_companies.py                 # curated + annuaires -> companies.all.json
#   python3 jobboard/resolve.py -i jobboard/data/companies.all.json \
#           -o jobboard/companies.resolved.json --workers 20   # re-detect ATS per company
