"""Acceso en dos niveles y claves de IA gestionadas desde la web (/admin).

- Usuario normal: APP_USER / APP_PASSWORD (HTTP Basic). Entra en toda la app salvo /admin.
- Administrador: ADMIN_USER / ADMIN_PASSWORD. Entra en toda la app y además en /admin, donde guarda las claves.
  Sin ADMIN_PASSWORD, /admin queda cerrado para todos.

Las claves se guardan en el servidor, en `<DFIN_PRIVADO_DIR>/claves.json` (por defecto `privado/`, que en docker
compose es el volumen `datos/privado/`), con permisos 600. Nunca en la imagen ni en el repositorio. Una clave
guardada desde la web manda sobre la de .env y se aplica al momento, sin reiniciar. Los valores no se escriben
nunca en logs, respuestas ni mensajes de error: en pantalla solo salen los 4 últimos caracteres.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path

from flask import Flask, Response, abort, redirect, render_template, request, session, url_for

log = logging.getLogger("dfin.acceso")

# clave → (etiqueta, variable de entorno, es secreta)
CLAVES: dict[str, tuple[str, str, bool]] = {
    "ANTHROPIC_API_KEY": ("Anthropic (Claude)", "ANTHROPIC_API_KEY", True),
    "GOOGLE_API_KEY": ("Google (Gemini)", "GOOGLE_API_KEY", True),
    "GMAIL_USER": ("Gmail: cuenta", "GMAIL_USER", False),
    "GMAIL_APP_PASSWORD": ("Gmail: contraseña de aplicación", "GMAIL_APP_PASSWORD", True),
}
_MAX_LARGO = 400
_REALM_APP = 'Basic realm="DFin AI", charset="UTF-8"'
_REALM_ADMIN = 'Basic realm="DFin AI - administracion", charset="UTF-8"'


def enmascarar(valor: str | None, secreta: bool = True) -> str:
    if not valor:
        return ""
    if not secreta:
        return valor
    return "••••" + valor[-4:] if len(valor) > 8 else "••••"


class AlmacenClaves:
    """claves.json con permisos 600, escrito de forma atómica."""

    def __init__(self, carpeta: Path):
        self.carpeta = carpeta
        self.ruta = carpeta / "claves.json"
        self._lock = threading.Lock()

    def leer(self) -> dict[str, str]:
        try:
            datos = json.loads(self.ruta.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError):
            log.error("No se puede leer el almacén de claves (%s); se usan las de .env.", self.ruta)
            return {}
        return {k: v for k, v in datos.items() if k in CLAVES and isinstance(v, str) and v}

    def guardar(self, claves: dict[str, str]) -> None:
        with self._lock:
            self.carpeta.mkdir(parents=True, exist_ok=True)
            os.chmod(self.carpeta, 0o700)
            fd, tmp = tempfile.mkstemp(dir=self.carpeta, prefix=".claves-", suffix=".tmp")
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(claves, f)
                os.replace(tmp, self.ruta)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
            os.chmod(self.ruta, 0o600)


def _secreto_flask(carpeta: Path) -> str:
    """Secreto de sesión (para el token CSRF) persistente en el volumen privado."""
    ruta = carpeta / "flask_secret"
    try:
        return ruta.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        carpeta.mkdir(parents=True, exist_ok=True)
        valor = secrets.token_hex(32)
        fd = os.open(ruta, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(valor)
        return valor


def _coincide(auth, usuario: str, clave: str) -> bool:
    return bool(
        clave
        and auth is not None
        and hmac.compare_digest((auth.username or "").encode(), usuario.encode())
        and hmac.compare_digest((auth.password or "").encode(), clave.encode())
    )


def instalar(app: Flask, raiz: Path, aplicar: Callable[[dict[str, str | None]], None]) -> None:
    """Registra el control de acceso, la página /admin y aplica las claves guardadas (mandan sobre .env)."""
    usuario_app, clave_app = os.getenv("APP_USER", "admin"), os.getenv("APP_PASSWORD", "")
    usuario_admin, clave_admin = os.getenv("ADMIN_USER", "admin"), os.getenv("ADMIN_PASSWORD", "")
    if clave_admin and clave_admin == clave_app:
        log.error("ADMIN_PASSWORD es igual que APP_PASSWORD: /admin queda desactivado hasta que sean distintas.")
        clave_admin = ""

    carpeta = Path(os.getenv("DFIN_PRIVADO_DIR", str(raiz / "privado")))
    almacen = AlmacenClaves(carpeta)
    if not app.secret_key:
        app.secret_key = _secreto_flask(carpeta)
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Strict")

    def efectivas() -> dict[str, str | None]:
        guardadas = almacen.leer()
        return {k: guardadas.get(k) or os.getenv(env) or None for k, (_, env, _) in CLAVES.items()}

    aplicar(efectivas())

    def es_admin() -> bool:
        return _coincide(request.authorization, usuario_admin, clave_admin)

    def pedir(realm: str) -> Response:
        return Response("Acceso restringido.", 401, {"WWW-Authenticate": realm})

    @app.before_request
    def _control_de_acceso():
        en_admin = request.path == "/admin" or request.path.startswith("/admin/")
        if en_admin:
            if not clave_admin:
                abort(404)
            return None if es_admin() else pedir(_REALM_ADMIN)
        if not clave_app:  # en local, sin APP_PASSWORD, la app va abierta como siempre
            return None
        if _coincide(request.authorization, usuario_app, clave_app) or es_admin():
            return None
        return pedir(_REALM_APP)

    @app.context_processor
    def _contexto_admin():
        return {"ES_ADMIN": bool(clave_admin) and es_admin()}

    def token_csrf() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(32)
        return session["csrf"]

    @app.route("/admin", methods=["GET"])
    def admin():
        guardadas, actuales = almacen.leer(), efectivas()
        filas = []
        for clave, (etiqueta, env, secreta) in CLAVES.items():
            origen = "web" if clave in guardadas else ("env" if os.getenv(env) else "")
            filas.append({
                "clave": clave, "etiqueta": etiqueta, "secreta": secreta, "origen": origen,
                "mascara": enmascarar(actuales[clave], secreta),
            })
        return render_template(
            "admin_claves.html", filas=filas, csrf=token_csrf(), aviso=request.args.get("ok"),
            error={"caducado": "La página había caducado. Vuelve a escribir las claves y pulsa Guardar.",
                   "largo": "Algún valor es demasiado largo y no se ha guardado."}.get(request.args.get("error", "")),
        )

    @app.route("/admin/claves", methods=["POST"])
    def admin_guardar_claves():
        enviado = request.form.get("csrf", "")
        if not enviado or not hmac.compare_digest(enviado, session.get("csrf", "")):
            return redirect(url_for("admin", error="caducado"))
        nuevas = almacen.leer()
        cambios, errores = 0, []
        for clave in CLAVES:
            if request.form.get(f"borrar_{clave}") == "1":
                cambios += nuevas.pop(clave, None) is not None
                continue
            # Los espacios nunca forman parte de una clave: Google muestra la contraseña de aplicación
            # en grupos de 4 («abcd efgh …») y al copiar suelen colarse espacios o saltos de línea.
            valor = "".join((request.form.get(clave) or "").split())
            if valor:
                if len(valor) > _MAX_LARGO:
                    errores.append(CLAVES[clave][0])
                    continue
                nuevas[clave] = valor
                cambios += 1
        almacen.guardar(nuevas)
        aplicar(efectivas())
        log.info("Claves de IA actualizadas desde /admin (%d cambios).", cambios)  # nunca los valores
        if errores:
            return redirect(url_for("admin", ok=cambios, error="largo"))
        return redirect(url_for("admin", ok=cambios))
