#!/bin/sh
set -e

# En el servidor la app es pública: sin contraseña no arranca.
if [ "${DFIN_EXIGIR_PASSWORD:-0}" = "1" ] && [ -z "${APP_PASSWORD:-}" ]; then
    echo "ERROR: define APP_PASSWORD en .env antes de arrancar (la app quedaría abierta a internet)." >&2
    exit 1
fi

# Copia al volumen las empresas y ficheros nuevos de la semilla, sin sobrescribir nada.
mkdir -p /app/Empresas /app/auditoria
cp -rn /app/empresas_semilla/. /app/Empresas/ 2>/dev/null || true

exec "$@"
