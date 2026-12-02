#!/bin/bash

if [[ $GENAI_ENGINE_ENVIRONMENT == "local" ]]; then
  env
fi

echo "==> Validating environment variables"
required_vars="POSTGRES_USER POSTGRES_URL POSTGRES_PORT POSTGRES_DB GENAI_ENGINE_ADMIN_KEY GENAI_ENGINE_SECRET_STORE_KEY"
# Under RDS IAM auth every connection signs in with a token, so there is no password to require.
# These are the spellings the server itself reads as true.
case "${POSTGRES_IAM_AUTH_ENABLED,,}" in
  true|1|yes|on|t|y) ;;
  *) required_vars+=" POSTGRES_PASSWORD" ;;
esac
for var in $required_vars; do
if [[ -z "${!var}" ]]; then
missing_vars+=" $var"
fi
done

if [[ -n "$missing_vars" ]]; then
echo "==> Missing required environment variable values: $missing_vars"
exit 1
fi

if [[ -n "${OPENAI_DNS_OVERRIDE_HOSTNAME}" && -n "${OPENAI_DNS_OVERRIDE_IP}" ]]; then
  echo "==> Overriding DNS for OpenAI"
  echo "$OPENAI_DNS_OVERRIDE_IP" "$OPENAI_DNS_OVERRIDE_HOSTNAME" | tee -a /etc/hosts && cat /etc/hosts
fi

if [[ -n "$POSTGRES_SSL_CERT_DOWNLOAD_URL" ]]; then
  echo "==> Downloading Postgres SSL cert"
  python3 -c "import urllib.request; urllib.request.urlretrieve('"${POSTGRES_SSL_CERT_DOWNLOAD_URL}"', 'postgres-cert.pem')"
  if [[ $? == 0 ]]; then
    echo "Postgres SSL cert downloaded with success"
  else
    echo "Error downloading Postgres SSL cert";
  fi
fi

if [[ -n "$KEYCLOAK_USE_PRIVATE_CERT" ]]; then
  echo "==> Downloading KeyCloak SSL cert from $KEYCLOAK_SSL_CERT_DOWNLOAD_URL"
  python3 -c "import urllib.request; urllib.request.urlretrieve('"${KEYCLOAK_SSL_CERT_DOWNLOAD_URL}"', 'keycloak-cert.pem')"
  if [[ $? == 0 ]]; then
    echo "KeyCloak SSL cert downloaded with success"
  else
    echo "Error downloading KeyCloak SSL cert";
  fi
fi

if [[ -n "$GENAI_ENGINE_OPENAI_PRIVATE_CERT_DOWNLOAD_URL" ]]; then
  echo "==> Downloading OpenAI private SSL cert from $GENAI_ENGINE_OPENAI_PRIVATE_CERT_DOWNLOAD_URL"
  python3 -c "import urllib.request; urllib.request.urlretrieve('"${GENAI_ENGINE_OPENAI_PRIVATE_CERT_DOWNLOAD_URL}"', 'openai-cert.pem')"
  if [[ $? == 0 ]]; then
    echo "OpenAI private SSL cert downloaded with success"
  else
    echo "Error downloading OpenAI private SSL cert";
  fi
fi

export PYTHONPATH="src"

echo "==> Running database migration"
uv run --no-project alembic upgrade head || exit 1

echo "==> Starting the GenAI Engine server with ${WORKERS:-1} worker(s)"
exec uv run --no-project gunicorn src.server:get_app -c src/gunicorn.conf.py
