#!/usr/bin/env bash
# Provision a GCP VM that serves SciBERT embeddings over HTTPS, for use as an
# external inference endpoint on Elastic Serverless (which cannot host ML models itself).
#
#   ./25_deploy_scibert_vm.sh                # create (or update) the VM
#   ./25_deploy_scibert_vm.sh --delete       # tear everything down
#
# Writes SCIBERT_URL / SCIBERT_API_KEY into .env for 26_register_vm_endpoints.py.
set -euo pipefail
cd "$(dirname "$0")"

PROJECT="${GCP_PROJECT:-$(gcloud config get-value project 2>/dev/null)}"
ZONE="${GCP_ZONE:-us-central1-a}"
REGION="${ZONE%-*}"
NAME="${SCIBERT_VM_NAME:-scibert-inference}"
MACHINE="${SCIBERT_MACHINE:-e2-standard-4}"
# alias=hf_model_id[:pooling], comma separated. Each alias becomes an `<alias>-gcp` endpoint.
MODELS="${SCIBERT_MODELS:-scibert=allenai/scibert_scivocab_uncased,chemberta=seyonec/ChemBERTa-zinc-base-v1}"
TAG="scibert-inference"
# elastic-sa org policy requires all five of: project, keep-until, org, division, team.
# Values follow the convention already used by instances in that project.
KEEP_UNTIL="${SCIBERT_KEEP_UNTIL:-$(date -v+${SCIBERT_KEEP_DAYS:-14}d +%Y-%m-%d 2>/dev/null \
             || date -d "+${SCIBERT_KEEP_DAYS:-14} days" +%Y-%m-%d)}"
LABELS="${SCIBERT_LABELS:-division=field,org=sa,project=${SCIBERT_OWNER:-katelawrencegupta},team=${SCIBERT_TEAM:-amer_ent_east},keep-until=${KEEP_UNTIL},purpose=demo}"

[ -n "$PROJECT" ] || { echo "Set GCP_PROJECT or run: gcloud config set project <id>" >&2; exit 1; }
g() { gcloud --project "$PROJECT" "$@"; }

if [ "${1:-}" = "--delete" ]; then
  g compute instances delete "$NAME" --zone "$ZONE" --quiet || true
  g compute addresses delete "$NAME-ip" --region "$REGION" --quiet || true
  g compute firewall-rules delete "$TAG-web" --quiet || true
  echo "deleted"; exit 0
fi

echo "==> project=$PROJECT zone=$ZONE machine=$MACHINE"
echo "==> models=$MODELS"
g services enable compute.googleapis.com

# --- static IP: the sslip.io hostname is derived from it, so it must not change ---
g compute addresses describe "$NAME-ip" --region "$REGION" >/dev/null 2>&1 \
  || g compute addresses create "$NAME-ip" --region "$REGION"
IP="$(g compute addresses describe "$NAME-ip" --region "$REGION" --format='value(address)')"
DOMAIN="${IP//./-}.sslip.io"
echo "==> ip=$IP domain=$DOMAIN"

# --- firewall: 80 is required for the Let's Encrypt HTTP-01 challenge, 443 serves traffic ---
g compute firewall-rules describe "$TAG-web" >/dev/null 2>&1 \
  || g compute firewall-rules create "$TAG-web" \
       --allow tcp:80,tcp:443 --target-tags "$TAG" \
       --description "SciBERT inference: ACME challenge + HTTPS"

# --- shared secret Elasticsearch will present as a bearer token ---
if grep -q '^SCIBERT_API_KEY=' .env 2>/dev/null; then
  API_KEY="$(grep '^SCIBERT_API_KEY=' .env | head -1 | cut -d= -f2-)"
  echo "==> reusing SCIBERT_API_KEY from .env"
else
  API_KEY="$(openssl rand -hex 24)"
  echo "==> generated a new SCIBERT_API_KEY"
fi

MODELS_FILE="$(mktemp)"; printf '%s' "$MODELS" > "$MODELS_FILE"
trap 'rm -f "$MODELS_FILE"' EXIT
META="scibert-api-key=${API_KEY},scibert-domain=${DOMAIN}"
FILES="startup-script=scibert/startup.sh,scibert-server-py=scibert/server.py,scibert-models=${MODELS_FILE}"

if g compute instances describe "$NAME" --zone "$ZONE" >/dev/null 2>&1; then
  echo "==> instance exists; refreshing metadata and re-running startup"
  g compute instances add-metadata "$NAME" --zone "$ZONE" --metadata "$META" --metadata-from-file "$FILES"
  g compute ssh "$NAME" --zone "$ZONE" --command 'sudo google_metadata_script_runner startup' || \
    echo "    (could not ssh; reboot the VM to apply: gcloud compute instances reset $NAME --zone $ZONE)"
else
  g compute instances create "$NAME" \
    --zone "$ZONE" --machine-type "$MACHINE" \
    --image-family debian-12 --image-project debian-cloud \
    --boot-disk-size 50GB --boot-disk-type pd-balanced \
    --address "$IP" --tags "$TAG" \
    --scopes logging-write,monitoring-write \
    --labels "$LABELS" \
    --metadata "$META" --metadata-from-file "$FILES"
fi

# --- persist for the registration step ---
touch .env
python3 - "$DOMAIN" "$API_KEY" <<'PY'
import pathlib, sys
domain, key = sys.argv[1], sys.argv[2]
vals = {"SCIBERT_URL": f"https://{domain}", "SCIBERT_API_KEY": key, "SCIBERT_DOMAIN": domain}
p = pathlib.Path(".env")
lines = [l for l in p.read_text().splitlines() if l.split("=", 1)[0] not in vals]
p.write_text("\n".join(lines + [f"{k}={v}" for k, v in vals.items()]).strip() + "\n")
print("wrote SCIBERT_URL / SCIBERT_API_KEY / SCIBERT_DOMAIN to .env")
PY

cat <<MSG

==> labels: $LABELS
    (the elastic-sa custodian deletes instances past keep-until=$KEEP_UNTIL)

==> VM is booting. First boot installs torch and downloads every model: allow 5-10 minutes.
    Watch:   gcloud compute ssh $NAME --zone $ZONE --command 'sudo tail -f /var/log/scibert-startup.log'
    Health:  curl https://$DOMAIN/health
    Then:    python3 26_register_vm_endpoints.py
MSG
