#!/usr/bin/env bash
# Disparo manual sob demanda do Cloud Run Job (ex.: correcoes de sabado).
#
# Exemplos:
#   ./deploy/trigger_manual.sh
#   ./deploy/trigger_manual.sh --skip-email
#   ./deploy/trigger_manual.sh --date 2026-12-06 --skip-email

set -euo pipefail

ENV_FILE=".env"
if [[ -f "${ENV_FILE}" ]]; then
  set -a
  # shellcheck disable=SC1090
  source <(tr -d '\r' < "${ENV_FILE}")
  set +a
fi

GCP_PROJECT_ID="${GCP_PROJECT_ID:?Defina GCP_PROJECT_ID no .env ou ambiente}"
GCP_REGION="${GCP_REGION:-us-central1}"
JOB_NAME="${JOB_NAME:-ypcom-boletim-auto}"

EXTRA_ARGS=()
while [[ $# -gt 0 ]]; do
  EXTRA_ARGS+=("$1")
  shift
done

CMD=(gcloud run jobs execute "${JOB_NAME}" --region="${GCP_REGION}" --project="${GCP_PROJECT_ID}" --wait)
if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  IFS=',' eval 'JOINED_ARGS="${EXTRA_ARGS[*]}"'
  CMD+=("--args=${JOINED_ARGS}")
fi

echo "==> Disparando manualmente o Cloud Run Job '${JOB_NAME}' (${GCP_REGION})..."
"${CMD[@]}"
