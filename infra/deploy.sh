#!/usr/bin/env bash
# Build linux/amd64 images in ACR and point the three Container Apps at them.
# Tag is the current git SHA so a rollback is another --image ...:<oldsha>.

source "$(cd "$(dirname "$0")" && pwd)/_common.sh"
load_azure_env
require_app_secrets
need_cmd git
acr_creds
# Before the builds, so a missing Easy Auth setup fails in seconds rather than
# after three container images.
require_easy_auth
require_mcp_settings

SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
echo "deploying $SHA to $RESOURCE_GROUP  (auth: $AUTH_MODE)"

build() {
  local image="$1"
  local dockerfile="$2"
  echo "→ acr build $image:$SHA  ($dockerfile, linux/amd64)"
  az acr build \
    --registry "$ACR_NAME" \
    --image "$image:$SHA" \
    --image "$image:latest" \
    --file "$dockerfile" \
    --platform linux/amd64 \
    "$REPO_ROOT"
}

build web services/web/Dockerfile
build ingestion services/ingestion/Dockerfile
build query services/query/Dockerfile
if mcp_enabled; then
  build mcp services/mcp/Dockerfile
fi

set_registry() {
  local name="$1"
  az containerapp registry set \
    --name "$name" \
    --resource-group "$RESOURCE_GROUP" \
    --server "$ACR_LOGIN_SERVER" \
    --username "$ACR_USER" \
    --password "$ACR_PASS" \
    --output none
}

update_python_app() {
  local name="$1"
  local image="$2"
  local port="$3"
  local min_r="$4"
  local max_r="$5"

  set_registry "$name"
  apply_secrets "$name"

  local ev=()
  while IFS= read -r line; do
    [[ -n "$line" ]] && ev+=("$line")
  done < <(python_env_vars)

  echo "→ update $name  $image:$SHA  port $port"
  az containerapp update \
    --name "$name" \
    --resource-group "$RESOURCE_GROUP" \
    --image "$ACR_LOGIN_SERVER/$image:$SHA" \
    --set-env-vars "${ev[@]}" \
    --min-replicas "$min_r" \
    --max-replicas "$max_r" \
    --output none

  az containerapp ingress update \
    --name "$name" \
    --resource-group "$RESOURCE_GROUP" \
    --target-port "$port" \
    --allow-insecure true \
    --output none
}

# Query keeps a warm replica: it is the only service a user waits on
# synchronously, and a scale-from-zero cold start lands entirely in the
# first question's latency. Ingestion stays at 1 as well - it runs its
# pipeline in FastAPI BackgroundTasks, which hold no in-flight request, so
# a replica scaled to zero would be reclaimed mid-parse and silently drop
# the job. It can go to 0 once ingestion moves to the Redis queue.
# Web is warm only during working hours; see the scale step after its update.
update_python_app "$INGEST_APP" ingestion 8001 1 1
update_python_app "$QUERY_APP" query 8002 1 2

echo "→ mount Azure Files on $INGEST_APP at /data/storage"
tmp="$(mktemp)"
az containerapp show \
  --name "$INGEST_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --output json \
  | python3 "$SCRIPT_DIR/_mount_files.py" "$ACA_STORAGE_NAME" /data/storage \
  > "$tmp"
az containerapp update \
  --name "$INGEST_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --yaml "$tmp" \
  --output none
rm -f "$tmp"

echo "→ update $WEB_APP"
set_registry "$WEB_APP"
apply_secrets "$WEB_APP"
web_env=(
  "INGESTION_URL=http://$INGEST_APP"
  "QUERY_URL=http://$QUERY_APP"
  "SERVICE_API_KEY=secretref:service-api-key"
  "WEB_HTTP_TIMEOUT=120"
  "AUTH_MODE=$AUTH_MODE"
  # The query service keeps the log; the chat only says so (and offers ratings).
  "ANSWER_LOG_ENABLED=${ANSWER_LOG_ENABLED:-true}"
  "ANSWER_LOG_DAYS=${ANSWER_LOG_DAYS:-90}"
  "SESSION_COOKIE_SECURE=1"
)
if [[ "$AUTH_MODE" == "password" ]]; then
  web_env+=(
    "ADMIN_USERNAME=${ADMIN_USERNAME:-admin}"
    "ADMIN_PASSWORD=secretref:admin-password"
    "SESSION_SECRET=secretref:session-secret"
  )
fi
# Only sent when the app roles were named something other than Admin/Reader; the
# app already defaults to those. DEV_FORCE_ROLE is deliberately never passed - it
# is a local testing switch and has no business in a deployment.
if [[ -n "${ENTRA_ADMIN_ROLE:-}" ]]; then
  web_env+=("ENTRA_ADMIN_ROLE=$ENTRA_ADMIN_ROLE")
fi
if [[ -n "${ENTRA_READER_ROLE:-}" ]]; then
  web_env+=("ENTRA_READER_ROLE=$ENTRA_READER_ROLE")
fi

az containerapp update \
  --name "$WEB_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --image "$ACR_LOGIN_SERVER/web:$SHA" \
  --set-env-vars "${web_env[@]}" \
  --output none

if [[ "$AUTH_MODE" == "entra" ]]; then
  # A left-over password from an earlier deploy would put a second login behind
  # the Microsoft one. --set-env-vars merges, so it has to be removed by name.
  az containerapp update \
    --name "$WEB_APP" \
    --resource-group "$RESOURCE_GROUP" \
    --remove-env-vars ADMIN_PASSWORD ADMIN_USERNAME \
    --output none 2>/dev/null || true
fi

# The one place the web app's scale is set. Idle, it scales to zero, and the
# first visitor waits ~15 s for a container (measured). A cron rule keeps one
# replica up through the working day; outside it the HTTP rule still wakes the
# app on the first request. _scale_web.py writes both rules, because adding a
# cron rule alone would switch off the default HTTP one.
if [[ -n "$WEB_WARM_START" ]]; then
  echo "→ scale $WEB_APP: warm '$WEB_WARM_START' to '$WEB_WARM_END' ($WEB_WARM_TIMEZONE), else scale to zero"
else
  echo "→ scale $WEB_APP: scale to zero when idle (WEB_WARM_START is empty)"
fi
tmp="$(mktemp)"
az containerapp show \
  --name "$WEB_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --output json \
  | python3 "$SCRIPT_DIR/_scale_web.py" "$WEB_WARM_TIMEZONE" "$WEB_WARM_START" "$WEB_WARM_END" \
  > "$tmp"
az containerapp update \
  --name "$WEB_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --yaml "$tmp" \
  --output none
rm -f "$tmp"
az containerapp ingress update \
  --name "$WEB_APP" \
  --resource-group "$RESOURCE_GROUP" \
  --target-port 8080 \
  --type external \
  --allow-insecure false \
  --output none || az containerapp ingress update \
    --name "$WEB_APP" \
    --resource-group "$RESOURCE_GROUP" \
    --target-port 8080 \
    --output none

# The Claude connector. Kept warm (min 1): Claude waits on it mid-answer.
if mcp_enabled; then
  echo "→ update $MCP_APP"
  set_registry "$MCP_APP"
  az containerapp secret set --name "$MCP_APP" --resource-group "$RESOURCE_GROUP" \
    --secrets "service-api-key=$SERVICE_API_KEY" --output none
  az containerapp update \
    --name "$MCP_APP" \
    --resource-group "$RESOURCE_GROUP" \
    --image "$ACR_LOGIN_SERVER/mcp:$SHA" \
    --set-env-vars \
      "AUTH_MODE=entra" \
      "APP_ENV=production" \
      "MCP_PUBLIC_URL=$MCP_PUBLIC_URL" \
      "AUTH_TENANT_ID=$MCP_AUTH_TENANT_ID" \
      "AUTH_AUDIENCE=$MCP_AUTH_AUDIENCE" \
      "AUTH_ALLOWED_CLIENT_IDS=$MCP_AUTH_ALLOWED_CLIENT_IDS" \
      "AUTH_SCOPES=$MCP_AUTH_SCOPES" \
      "QUERY_URL=http://$QUERY_APP" \
      "SERVICE_API_KEY=secretref:service-api-key" \
      "MCP_RATE_LIMIT_PER_MINUTE=${MCP_RATE_LIMIT_PER_MINUTE:-60}" \
      "MCP_LOG_SEARCHES=${MCP_LOG_SEARCHES:-true}" \
    --min-replicas 1 \
    --max-replicas 2 \
    --output none
  az containerapp ingress update \
    --name "$MCP_APP" \
    --resource-group "$RESOURCE_GROUP" \
    --target-port 8003 \
    --type external \
    --allow-insecure false \
    --output none
fi

FQDN="$(az containerapp show --name "$WEB_APP" --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn -o tsv)"
echo
echo "Deployed $SHA"
echo "UI: https://$FQDN"
echo
if [[ "$AUTH_MODE" == "entra" ]]; then
  echo "Sign in with your work account. Access is whoever is assigned to the"
  echo "enterprise application in Entra; the topbar shows who you are."
else
  echo "Sign in as ${ADMIN_USERNAME:-admin} with the ADMIN_PASSWORD from $ENV_FILE."
fi
echo
if mcp_enabled; then
  MCP_FQDN="$(az containerapp show --name "$MCP_APP" --resource-group "$RESOURCE_GROUP" --query properties.configuration.ingress.fqdn -o tsv)"
  echo "Claude connector: $MCP_PUBLIC_URL  (container app: https://$MCP_FQDN/mcp)"
  echo
fi
echo "First boot: the Documents list is empty. That is the new cloud database,"
echo "not a broken UI. Upload a small PDF, wait for completed/degraded, then ask."
