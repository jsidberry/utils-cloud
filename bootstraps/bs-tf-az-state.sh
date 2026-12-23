#!/usr/bin/env bash
set -euo pipefail

# -----------------------------
# Required inputs (export these)
# -----------------------------
: "${TFSTATE_LOCATION:?export TFSTATE_LOCATION (e.g., eastus)}"
: "${TFSTATE_RG:?export TFSTATE_RG (e.g., rg-tfstate)}"
: "${TFSTATE_SA:?export TFSTATE_SA (globally-unique, 3-24 lowercase/numbers)}"
: "${TFSTATE_CONTAINER:?export TFSTATE_CONTAINER (e.g., tfstate)}"
: "${TFSTATE_UAMI_NAME:?export TFSTATE_UAMI_NAME (e.g., uami-terraform)}"

# Optional hardening toggles
DISABLE_PUBLIC_BLOB_ACCESS="${DISABLE_PUBLIC_BLOB_ACCESS:-true}"
ENABLE_BLOB_VERSIONING="${ENABLE_BLOB_VERSIONING:-true}"
# IMPORTANT: shared key disable can break some tooling; keep false until validated end-to-end
DISABLE_SHARED_KEY_ACCESS="${DISABLE_SHARED_KEY_ACCESS:-false}"

log() { echo "[$(date -u +'%Y-%m-%dT%H:%M:%SZ')] $*"; }

log "Verifying Azure CLI login..."
az account show 1>/dev/null

SUBSCRIPTION_ID="$(az account show --query id -o tsv)"
TENANT_ID="$(az account show --query tenantId -o tsv)"

log "Creating resource group: ${TFSTATE_RG} (${TFSTATE_LOCATION})"
az group create --name "${TFSTATE_RG}" --location "${TFSTATE_LOCATION}" 1>/dev/null

log "Creating user-assigned managed identity: ${TFSTATE_UAMI_NAME}"
az identity create \
  --name "${TFSTATE_UAMI_NAME}" \
  --resource-group "${TFSTATE_RG}" \
  --location "${TFSTATE_LOCATION}" 1>/dev/null

UAMI_PRINCIPAL_ID="$(az identity show -g "${TFSTATE_RG}" -n "${TFSTATE_UAMI_NAME}" --query principalId -o tsv)"
UAMI_CLIENT_ID="$(az identity show -g "${TFSTATE_RG}" -n "${TFSTATE_UAMI_NAME}" --query clientId -o tsv)"

# --allow-blob-public-access takes the opposite of DISABLE_PUBLIC_BLOB_ACCESS.
if [[ "${DISABLE_PUBLIC_BLOB_ACCESS}" == "true" ]]; then
  ALLOW_BLOB_PUBLIC_ACCESS=false
else
  ALLOW_BLOB_PUBLIC_ACCESS=true
fi

log "Creating storage account: ${TFSTATE_SA} (public blob access allowed: ${ALLOW_BLOB_PUBLIC_ACCESS})"
# Standard, HTTPS-only, TLS1_2. LRS is the minimal default; adjust to ZRS/GRS per your durability needs.
az storage account create \
  --name "${TFSTATE_SA}" \
  --resource-group "${TFSTATE_RG}" \
  --location "${TFSTATE_LOCATION}" \
  --sku Standard_LRS \
  --kind StorageV2 \
  --https-only true \
  --min-tls-version TLS1_2 \
  --allow-blob-public-access "${ALLOW_BLOB_PUBLIC_ACCESS}" \
  1>/dev/null

if [[ "${DISABLE_SHARED_KEY_ACCESS}" == "true" ]]; then
  log "Disabling shared key access on storage account (advanced hardening)..."
  az storage account update \
    --name "${TFSTATE_SA}" \
    --resource-group "${TFSTATE_RG}" \
    --allow-shared-key-access false \
    1>/dev/null
fi

log "Creating blob container: ${TFSTATE_CONTAINER} (auth-mode: login)"
az storage container create \
  --name "${TFSTATE_CONTAINER}" \
  --account-name "${TFSTATE_SA}" \
  --auth-mode login \
  1>/dev/null

if [[ "${ENABLE_BLOB_VERSIONING}" == "true" ]]; then
  log "Enabling blob versioning..."
  az storage account blob-service-properties update \
    --account-name "${TFSTATE_SA}" \
    --resource-group "${TFSTATE_RG}" \
    --enable-versioning true \
    1>/dev/null
fi

CONTAINER_SCOPE="/subscriptions/${SUBSCRIPTION_ID}/resourceGroups/${TFSTATE_RG}/providers/Microsoft.Storage/storageAccounts/${TFSTATE_SA}/blobServices/default/containers/${TFSTATE_CONTAINER}"

log "Assigning RBAC: Storage Blob Data Contributor on container scope to UAMI"
az role assignment create \
  --assignee-object-id "${UAMI_PRINCIPAL_ID}" \
  --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Contributor" \
  --scope "${CONTAINER_SCOPE}" \
  1>/dev/null

cat <<EOF

BOOTSTRAP COMPLETE ✅

Use these values in future Terraform projects:
  TFSTATE_RESOURCE_GROUP=${TFSTATE_RG}
  TFSTATE_STORAGE_ACCOUNT=${TFSTATE_SA}
  TFSTATE_CONTAINER=${TFSTATE_CONTAINER}
  AZURE_TENANT_ID=${TENANT_ID}

Managed Identity (attach this to your Azure-hosted runner):
  UAMI_NAME=${TFSTATE_UAMI_NAME}
  UAMI_CLIENT_ID=${UAMI_CLIENT_ID}
  UAMI_PRINCIPAL_ID=${UAMI_PRINCIPAL_ID}

Container scope:
  ${CONTAINER_SCOPE}

EOF