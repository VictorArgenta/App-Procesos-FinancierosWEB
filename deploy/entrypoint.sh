#!/bin/sh
set -e

# En el servidor la app es pública: sin contraseña no arranca.
if [ "${DFIN_EXIGIR_PASSWORD:-0}" = "1" ] && [ -z "${APP_PASSWORD:-}" ]; then
    echo "ERROR: define APP_PASSWORD en .env antes de arrancar (la app quedaría abierta a internet)." >&2
    exit 1
fi

# El administrador necesita una contraseña propia, distinta de la del usuario normal.
if [ -n "${ADMIN_PASSWORD:-}" ] && [ "${ADMIN_PASSWORD}" = "${APP_PASSWORD:-}" ]; then
    echo "ERROR: ADMIN_PASSWORD debe ser distinta de APP_PASSWORD." >&2
    exit 1
fi

# Copia al volumen las empresas y ficheros nuevos de la semilla, sin sobrescribir nada.
mkdir -p /app/Empresas /app/auditoria /app/privado
chmod 700 /app/privado
cp -rn /app/empresas_semilla/. /app/Empresas/ 2>/dev/null || true

exec "$@"
