#!/usr/bin/env bash
# Provisionamento completo e idempotente no Google Cloud (IAM, Secret Manager,
# Artifact Registry, Cloud Build, Cloud Run Job e Cloud Scheduler).
#
# Uso:
#   ./deploy/setup_gcp.sh [--sync-secrets] [--env-file .env]

set -euo pipefail

SYNC_SECRETS="false"
ENV_FILE=".env"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --sync-secrets)
      SYNC_SECRETS="true"
      shift
      ;;
    --env-file)
      ENV_FILE="$2"
      shift 2
      ;;
    *)
      echo "Argumento desconhecido: $1" >&2
      exit 1
      ;;
  esac
done

if [[ -f "${ENV_FILE}" ]]; then
  echo "==> Carregando configuracoes de ${ENV_FILE}..."
  set -a
  # shellcheck disable=SC1090
  source <(tr -d '\r' < "${ENV_FILE}")
  set +a
fi

# Configuracoes base (podem vir do .env ou variaveis de ambiente)
GCP_PROJECT_ID="${GCP_PROJECT_ID:?Defina GCP_PROJECT_ID no .env ou ambiente}"
GCP_REGION="${GCP_REGION:-us-central1}"
SERVICE_ACCOUNT_NAME="${SERVICE_ACCOUNT_NAME:-automacao}"
SA_EMAIL="${GCP_SERVICE_ACCOUNT_EMAIL:-${SERVICE_ACCOUNT_NAME}@${GCP_PROJECT_ID}.iam.gserviceaccount.com}"

ARTIFACT_REPO="${ARTIFACT_REPO:-boletim-repo}"
JOB_NAME="${JOB_NAME:-ypcom-boletim-auto}"
SCHEDULER_NAME="${SCHEDULER_NAME:-yp-boletim-semanal}"
CRON_SCHEDULE="${CRON_SCHEDULE:-0 20 * * 5}"
TIMEZONE="${TZ:-America/Sao_Paulo}"

REQUIRED_VARS=(
  CANVA_CLIENT_ID
  CANVA_CLIENT_SECRET
  CANVA_REFRESH_TOKEN
  CANVA_DESIGN_ID
  DRIVE_HISTORY_FOLDER_ID
  DRIVE_SITE_FILE_ID
  NOTIFY_EMAIL_TO
  SENDER_EMAIL
)
for var_name in "${REQUIRED_VARS[@]}"; do
  if [[ -z "${!var_name:-}" ]]; then
    echo "ERRO: Variavel obrigatoria '${var_name}' vazia ou ausente." >&2
    exit 1
  fi
done

CANVA_PAGE_KR="${CANVA_PAGE_KR:-1}"
CANVA_PAGE_PT="${CANVA_PAGE_PT:-2}"
CANVA_EXPORT_QUALITY="${CANVA_EXPORT_QUALITY:-pro}"
CANVA_EXPORT_WIDTH="${CANVA_EXPORT_WIDTH:-5000}"
DRIVE_SITE_FOLDER_ID="${DRIVE_SITE_FOLDER_ID:-}"

IMAGE_URI="${GCP_REGION}-docker.pkg.dev/${GCP_PROJECT_ID}/${ARTIFACT_REPO}/${JOB_NAME}:latest"

echo "==> Projeto: ${GCP_PROJECT_ID} | Regiao: ${GCP_REGION}"
echo "==> Service Account: ${SA_EMAIL}"

echo "==> [1/6] Habilitando APIs necessarias..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  cloudscheduler.googleapis.com \
  secretmanager.googleapis.com \
  iamcredentials.googleapis.com \
  drive.googleapis.com \
  gmail.googleapis.com \
  --project="${GCP_PROJECT_ID}"

echo "==> [2/6] Garantindo Service Account e auto-permissao signBlob (DWD)..."
if ! gcloud iam service-accounts describe "${SA_EMAIL}" --project="${GCP_PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SERVICE_ACCOUNT_NAME}" \
    --display-name="Automacao Boletim Semanal" \
    --project="${GCP_PROJECT_ID}"
fi

gcloud iam service-accounts add-iam-policy-binding "${SA_EMAIL}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/iam.serviceAccountTokenCreator" \
  --project="${GCP_PROJECT_ID}" >/dev/null

echo "==> [3/6] Configurando segredos no Secret Manager (menor privilegio)..."
ensure_secret() {
  local secret_name="$1"
  local secret_val="$2"

  if ! gcloud secrets describe "${secret_name}" --project="${GCP_PROJECT_ID}" >/dev/null 2>&1; then
    echo " - Criando segredo ${secret_name}..."
    gcloud secrets create "${secret_name}" \
      --replication-policy="automatic" \
      --project="${GCP_PROJECT_ID}"
    printf "%s" "${secret_val}" | gcloud secrets versions add "${secret_name}" \
      --data-file=- \
      --project="${GCP_PROJECT_ID}"
  elif [[ "${SYNC_SECRETS}" == "true" ]]; then
    echo " - Atualizando versao do segredo ${secret_name} (--sync-secrets)..."
    printf "%s" "${secret_val}" | gcloud secrets versions add "${secret_name}" \
      --data-file=- \
      --project="${GCP_PROJECT_ID}"
  else
    echo " - Segredo ${secret_name} ja existe (mantendo versao atual da nuvem; use --sync-secrets para sobrescrever)."
  fi

  gcloud secrets add-iam-policy-binding "${secret_name}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${GCP_PROJECT_ID}" >/dev/null
}

ensure_secret "CANVA_CLIENT_ID" "${CANVA_CLIENT_ID}"
ensure_secret "CANVA_CLIENT_SECRET" "${CANVA_CLIENT_SECRET}"
ensure_secret "CANVA_REFRESH_TOKEN" "${CANVA_REFRESH_TOKEN}"

# Permite gravar novas versoes rotacionadas do CANVA_REFRESH_TOKEN a cada execucao
gcloud secrets add-iam-policy-binding "CANVA_REFRESH_TOKEN" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/secretmanager.secretVersionAdder" \
  --project="${GCP_PROJECT_ID}" >/dev/null

echo "==> [4/6] Garantindo Artifact Registry e construindo imagem via Cloud Build..."
if ! gcloud artifacts repositories describe "${ARTIFACT_REPO}" \
  --location="${GCP_REGION}" --project="${GCP_PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${ARTIFACT_REPO}" \
    --repository-format=docker \
    --location="${GCP_REGION}" \
    --description="Imagens da automacao do boletim semanal" \
    --project="${GCP_PROJECT_ID}"
fi

gcloud builds submit \
  --tag "${IMAGE_URI}" \
  --project="${GCP_PROJECT_ID}"

echo "==> [5/6] Publicando Cloud Run Job (${JOB_NAME})..."
ENV_VARS="GCP_PROJECT_ID=${GCP_PROJECT_ID},GCP_REGION=${GCP_REGION}"
ENV_VARS="${ENV_VARS},CANVA_DESIGN_ID=${CANVA_DESIGN_ID},CANVA_PAGE_KR=${CANVA_PAGE_KR},CANVA_PAGE_PT=${CANVA_PAGE_PT}"
ENV_VARS="${ENV_VARS},CANVA_EXPORT_QUALITY=${CANVA_EXPORT_QUALITY},CANVA_EXPORT_WIDTH=${CANVA_EXPORT_WIDTH}"
ENV_VARS="${ENV_VARS},DRIVE_HISTORY_FOLDER_ID=${DRIVE_HISTORY_FOLDER_ID},DRIVE_SITE_FILE_ID=${DRIVE_SITE_FILE_ID}"
ENV_VARS="${ENV_VARS},DRIVE_SITE_FOLDER_ID=${DRIVE_SITE_FOLDER_ID}"
ENV_VARS="${ENV_VARS},NOTIFY_EMAIL_TO=${NOTIFY_EMAIL_TO},SENDER_EMAIL=${SENDER_EMAIL},TZ=${TIMEZONE}"

gcloud run jobs deploy "${JOB_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${GCP_REGION}" \
  --service-account="${SA_EMAIL}" \
  --memory="1Gi" \
  --cpu="1" \
  --max-retries=1 \
  --task-timeout="300s" \
  --set-env-vars="${ENV_VARS}" \
  --set-secrets="CANVA_CLIENT_ID=CANVA_CLIENT_ID:latest,CANVA_CLIENT_SECRET=CANVA_CLIENT_SECRET:latest,CANVA_REFRESH_TOKEN=CANVA_REFRESH_TOKEN:latest" \
  --project="${GCP_PROJECT_ID}"

gcloud run jobs add-iam-policy-binding "${JOB_NAME}" \
  --region="${GCP_REGION}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.invoker" \
  --project="${GCP_PROJECT_ID}" >/dev/null

echo "==> [6/6] Configurando Cloud Scheduler (${SCHEDULER_NAME}: '${CRON_SCHEDULE}' ${TIMEZONE})..."
JOB_RUN_URI="https://${GCP_REGION}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${GCP_PROJECT_ID}/jobs/${JOB_NAME}:run"

if gcloud scheduler jobs describe "${SCHEDULER_NAME}" \
  --location="${GCP_REGION}" --project="${GCP_PROJECT_ID}" >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${SCHEDULER_NAME}" \
    --location="${GCP_REGION}" \
    --schedule="${CRON_SCHEDULE}" \
    --time-zone="${TIMEZONE}" \
    --uri="${JOB_RUN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --project="${GCP_PROJECT_ID}"
else
  gcloud scheduler jobs create http "${SCHEDULER_NAME}" \
    --location="${GCP_REGION}" \
    --schedule="${CRON_SCHEDULE}" \
    --time-zone="${TIMEZONE}" \
    --uri="${JOB_RUN_URI}" \
    --http-method=POST \
    --oauth-service-account-email="${SA_EMAIL}" \
    --project="${GCP_PROJECT_ID}"
fi

echo ""
echo "Deploy concluido com sucesso!"
echo " - Cloud Run Job: ${JOB_NAME} (${GCP_REGION})"
echo " - Agendamento:   ${SCHEDULER_NAME} -> '${CRON_SCHEDULE}' (${TIMEZONE})"
echo " - Disparo manual: ./deploy/trigger_manual.sh"
