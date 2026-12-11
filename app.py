import os
import io
import json
import re
import time
import uuid
import markdown
from flask import Flask, render_template, request, send_file, redirect, url_for, abort
from dotenv import load_dotenv
import yfinance as yf
import anthropic
import google.generativeai as genai
from google.api_core import exceptions as google_exceptions
from docx import Document
from docx.shared import Pt, Inches, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm, mm
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_JUSTIFY
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    PageBreak, KeepTogether, ListFlowable, ListItem, Image as RLImage,
)
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter

load_dotenv()

import sys as _sys
import logging as _logging
import threading as _threading
from pathlib import Path as _Path
import rag as _rag
import diccionario as _dicc
import meta_mocks as _mocks
import calidad_cierre_data as _cc

# Ticker activo durante la sesión de la app. Se arranca sin ticker
# (`python app.py`) y el usuario selecciona la empresa al entrar en la
# home a través de un selector que lista las carpetas existentes bajo
# `Empresas/`. Compatibilidad: si se pasa `python app.py META`, se usa
# directamente y se salta el selector.
# `--recrawl` fuerza la re-indexación del corpus RAG aunque el caché esté
# fresco.
# Solo con `python app.py ...`: bajo gunicorn, sys.argv son las opciones de
# gunicorn (p. ej. el "1" de `--workers 1` se tomaba como ticker).
_argv = [a for a in _sys.argv[1:] if a.strip()] if os.path.basename(_sys.argv[0] or "") == "app.py" else []
RECRAWL_AL_ARRANCAR = "--recrawl" in _argv
_argv_sin_flags = [a for a in _argv if not a.startswith("--")]
TICKER_FIJO = _argv_sin_flags[0].strip().upper() if _argv_sin_flags else None

# Logging: append continuo a `Empresas/{TICKER}/auditoria/sesion.txt` para que
# cada compañía tenga su propio histórico aislado. Si arrancas sin TICKER_FIJO
# (modo libre), cae al fallback `auditoria/` en la raíz.
# Si quieres más detalle, define LOG_LEVEL=DEBUG en .env.
_ROOT_DIR_LOG = _Path(__file__).resolve().parent
if TICKER_FIJO:
    _AUDITORIA_DIR = _ROOT_DIR_LOG / "Empresas" / TICKER_FIJO / "auditoria"
else:
    _AUDITORIA_DIR = _ROOT_DIR_LOG / "auditoria"
_AUDITORIA_DIR.mkdir(parents=True, exist_ok=True)
_LOG_FILE = _AUDITORIA_DIR / "sesion.txt"
_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

_log_formatter = _logging.Formatter(
    fmt="[%(asctime)s.%(msecs)03d] %(levelname)-5s %(name)-18s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
_file_handler = _logging.FileHandler(_LOG_FILE, mode="a", encoding="utf-8")
_file_handler.setFormatter(_log_formatter)
_stream_handler = _logging.StreamHandler()
_stream_handler.setFormatter(_log_formatter)
_logging.basicConfig(
    level=getattr(_logging, _LOG_LEVEL, _logging.INFO),
    handlers=[_file_handler, _stream_handler],
    force=True,
)
# Silenciamos ruido de librerías de terceros (peticiones HTTP, yfinance, etc.).
for _ruidoso in ("urllib3", "yfinance", "google", "anthropic", "httpx", "httpcore"):
    _logging.getLogger(_ruidoso).setLevel(_logging.WARNING)

logger = _logging.getLogger("dfin")
logger.info("=" * 70)
logger.info(
    "Módulo cargado · TICKER=%s · LOG_LEVEL=%s · fichero=%s",
    TICKER_FIJO or "(ninguno)", _LOG_LEVEL, _LOG_FILE,
)


# --- Coste de llamadas a la IA --------------------------------------------
#
# Tarifa pública por millón de tokens (USD). Actualizar si los proveedores
# cambian precios. Si un modelo no está mapeado, se usa el default Sonnet.

_PRECIOS_TOKENS_USD_M = {
    # --- Claude 5 family (actual a 1 nov 2026) ---
    # Precios estimados en línea con la generación anterior. VERIFICA en el
    # panel de Anthropic y ajusta si cambian.
    "claude-opus-5-5":              {"input": 15.00, "output": 75.00},
    "claude-sonnet-5-5":            {"input":  3.00, "output": 15.00},
    "claude-haiku-5-5":             {"input":  0.80, "output":  4.00},
    # --- Claude 4 family (compatibilidad: siguen disponibles por ahora) ---
    "claude-opus-4-7":              {"input": 15.00, "output": 75.00},
    "claude-opus-4-6":              {"input": 15.00, "output": 75.00},
    "claude-sonnet-4-6":            {"input":  3.00, "output": 15.00},
    "claude-haiku-4-5-20251001":    {"input":  0.80, "output":  4.00},
    # --- Google Gemini (verifica si hay versión 3.x disponible) ---
    "gemini-2.5-flash":             {"input":  0.30, "output":  2.50},
    "gemini-2.5-flash-lite":        {"input":  0.10, "output":  0.40},
}
_PRECIO_DEFECTO = {"input": 3.00, "output": 15.00}
_COSTE_FILE = _AUDITORIA_DIR / "coste_tokens.txt"

# Acumulado en memoria para no leer/parsear el fichero en cada llamada.
_COSTE_ACUMULADO = {"usd": 0.0, "llamadas": 0}


def _coste_usd(modelo, in_toks, out_toks):
    tarifa = _PRECIOS_TOKENS_USD_M.get(modelo, _PRECIO_DEFECTO)
    return (in_toks * tarifa["input"] + out_toks * tarifa["output"]) / 1_000_000


def _registrar_coste(modelo, modulo, usage):
    """Calcula el coste de una llamada y lo añade a coste_tokens.txt (append)."""
    in_toks = int(usage.get("input_tokens", 0) or 0)
    out_toks = int(usage.get("output_tokens", 0) or 0)
    if in_toks == 0 and out_toks == 0:
        return  # nada que registrar
    coste = _coste_usd(modelo, in_toks, out_toks)
    _COSTE_ACUMULADO["usd"] += coste
    _COSTE_ACUMULADO["llamadas"] += 1
    from datetime import datetime as _dt
    ts = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
    linea = (
        f"[{ts}] modulo={modulo} modelo={modelo} "
        f"input_tokens={in_toks} output_tokens={out_toks} "
        f"coste_usd={coste:.6f} acumulado_usd={_COSTE_ACUMULADO['usd']:.6f} "
        f"llamada_n={_COSTE_ACUMULADO['llamadas']}\n"
    )
    _AUDITORIA_DIR.mkdir(parents=True, exist_ok=True)
    with open(_COSTE_FILE, "a", encoding="utf-8") as f:
        f.write(linea)
    _logging.getLogger("dfin.coste").info(
        "Coste %s · %s · in=%d out=%d → $%.6f (acumulado $%.4f)",
        modulo, modelo, in_toks, out_toks, coste, _COSTE_ACUMULADO["usd"],
    )


def _cargar_acumulado_coste():
    """Al arrancar, recupera el acumulado leyendo la última línea de coste_tokens.txt."""
    if not _COSTE_FILE.exists():
        return
    try:
        contenido = _COSTE_FILE.read_text(encoding="utf-8").splitlines()
        for linea in reversed(contenido):
            if "acumulado_usd=" not in linea:
                continue
            partes = dict(p.split("=", 1) for p in linea.split() if "=" in p)
            _COSTE_ACUMULADO["usd"] = float(partes.get("acumulado_usd", 0.0))
            _COSTE_ACUMULADO["llamadas"] = int(partes.get("llamada_n", 0))
            return
    except Exception as e:
        _logging.getLogger("dfin.coste").warning("No se pudo cargar acumulado de coste: %s", e)


_cargar_acumulado_coste()

app = Flask(__name__)


# --- Acceso con contraseña (servidor público) -------------------------------
#
# Dos niveles con HTTP Basic: usuario (APP_USER/APP_PASSWORD) y administrador
# (ADMIN_USER/ADMIN_PASSWORD, único que entra en /admin para gestionar las
# claves de IA). Sin APP_PASSWORD, en local, la app funciona como siempre.
# Se registra más abajo, junto a las claves (claves_admin.py).


# Branding mutable: arranca con el ticker (o el genérico) y se rellena con el
# nombre real de la compañía cuando se cargan datos de Yahoo por primera vez.
_BRANDING = {
    "empresa": TICKER_FIJO or "DFin AI",
    "tenant_sufijo": TICKER_FIJO or "DFin AI",
}


_ROOT_DIR = _Path(__file__).resolve().parent


# --- Tema visual personalizable por empresa --------------------------------
#
# Carga `Empresas/{TICKER}/tema.txt` (formato clave=valor por línea, líneas
# que empiezan por # se ignoran). Valores aceptados:
#
#   color_primario          color principal de botones, links activos, badges
#   color_primario_oscuro   variante oscura (hover, contornos)
#   color_secundario        color secundario (acentos, second-CTA)
#   color_acento            color de detalle (línea borde top en cards, etc.)
#   color_texto_topbar      color del texto del topbar (por defecto blanco)
#   fondo_topbar            fondo del topbar (por defecto var(--black))
#
# Todos los valores deben ser colores hex válidos (#RGB o #RRGGBB).
# Si el fichero no existe o un valor no es válido, se ignora y se mantiene
# el default.

_TEMA_CLAVES_VALIDAS = {
    "color_primario", "color_primario_oscuro", "color_secundario",
    "color_acento", "color_texto_topbar", "fondo_topbar",
}
_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")


def _color_texto_sobre(hex_color):
    """Devuelve '#FFFFFF' o '#000000' según el contraste óptimo con `hex_color`.

    Usa la luminancia relativa W3C (perceptiva), no el promedio RGB.
    Threshold L < 0.5 → texto blanco; en otro caso → negro.
    """
    if not hex_color or not _HEX_RE.match(hex_color):
        return "#FFFFFF"
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return "#FFFFFF"
    def lin(c):
        c = c / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    L = 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
    return "#FFFFFF" if L < 0.5 else "#000000"


def _cargar_tema_empresa():
    """Lee Empresas/{TICKER}/tema.txt si existe y devuelve dict sanitizado.

    Añade automáticamente colores de texto con contraste correcto para que
    los botones primarios y badges sean legibles independientemente del
    color de fondo elegido.
    """
    if not TICKER_FIJO:
        return {}
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "tema.txt"
    if not ruta.exists():
        return {}
    tema = {}
    for linea in ruta.read_text(encoding="utf-8").splitlines():
        s = linea.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        clave, _, valor = s.partition("=")
        clave = clave.strip().lower()
        valor = valor.strip()
        if clave not in _TEMA_CLAVES_VALIDAS:
            continue
        if not _HEX_RE.match(valor):
            _logging.getLogger("dfin.tema").warning(
                "tema.txt: valor inválido para %s: %r (ignorado)", clave, valor,
            )
            continue
        tema[clave] = valor

    # Texto auto-calculado para mantener contraste sobre los fondos primarios.
    if tema.get("color_primario"):
        tema["color_texto_primario"] = _color_texto_sobre(tema["color_primario"])
    if tema.get("color_primario_oscuro"):
        tema["color_texto_primario_oscuro"] = _color_texto_sobre(tema["color_primario_oscuro"])

    if tema:
        _logging.getLogger("dfin.tema").info(
            "Tema cargado para %s: %s", TICKER_FIJO, ", ".join(f"{k}={v}" for k, v in tema.items()),
        )
    return tema


# --- Líneas maestras del equipo de IR --------------------------------------
#
# Fichero `Empresas/{TICKER}/lineas_maestras.txt` (texto libre) con las
# normas, criterios o comentarios de la dirección sobre cómo responder a
# los correos de inversores. Tiene PRIORIDAD ABSOLUTA sobre cualquier otra
# fuente: PDFs, web, Yahoo o búsqueda. La IA debe seguirlas siempre y
# alinear cualquier respuesta con su contenido.
# La app permite crearlo y editarlo desde la propia UI del módulo IR.

_LINEAS_MAESTRAS_MAX_BYTES = 100_000   # límite defensivo


def _ruta_lineas_maestras():
    if not TICKER_FIJO:
        return None
    return _ROOT_DIR / "Empresas" / TICKER_FIJO / "lineas_maestras.txt"


def _cargar_lineas_maestras():
    """Devuelve el contenido del fichero o '' si no existe / no hay ticker."""
    ruta = _ruta_lineas_maestras()
    if not ruta or not ruta.exists():
        return ""
    try:
        return ruta.read_text(encoding="utf-8").strip()
    except OSError as e:
        _logging.getLogger("dfin.ir.lineas").warning("No se pudo leer %s: %s", ruta, e)
        return ""


def _guardar_lineas_maestras(contenido):
    """Escribe (o crea) el fichero. Devuelve True si éxito."""
    ruta = _ruta_lineas_maestras()
    if not ruta:
        raise RuntimeError("No hay TICKER_FIJO definido.")
    if contenido and len(contenido.encode("utf-8")) > _LINEAS_MAESTRAS_MAX_BYTES:
        raise ValueError(
            f"El contenido supera el límite de {_LINEAS_MAESTRAS_MAX_BYTES // 1000} KB."
        )
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_text((contenido or "").strip() + "\n", encoding="utf-8")
    _logging.getLogger("dfin.ir.lineas").info(
        "Líneas maestras actualizadas para %s (%d caracteres)", TICKER_FIJO, len(contenido or ""),
    )
    return True


def _ruta_logo_empresa():
    if not TICKER_FIJO:
        return None
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "logo" / "logo.png"
    return ruta if ruta.exists() else None


def _ruta_logo_deloitte():
    """Busca el logo de Deloitte en varias ubicaciones razonables.

    Devuelve la primera que exista o None. Probamos nombres comunes
    (`deloitte.png`, `deloitte_logo.png`, `logo_deloitte.png` y como
    último recurso `logo.png`) en `static/` y `static/img/` para no
    obligar a un nombre exacto. Los nombres más explícitos tienen
    prioridad sobre `logo.png` por si conviven con otro logo.
    """
    candidatos = [
        _ROOT_DIR / "static" / "deloitte_logo.png",
        _ROOT_DIR / "static" / "deloitte.png",
        _ROOT_DIR / "static" / "logo_deloitte.png",
        _ROOT_DIR / "static" / "img" / "deloitte_logo.png",
        _ROOT_DIR / "static" / "img" / "deloitte.png",
        _ROOT_DIR / "static" / "img" / "logo_deloitte.png",
        _ROOT_DIR / "static" / "logo.png",
        _ROOT_DIR / "static" / "img" / "logo.png",
    ]
    for ruta in candidatos:
        if ruta.exists():
            return ruta
    return None


# --- Configuración por empresa (cotiza / ticker de Yahoo) -------------------
#
# Se guarda JUNTO a las URLs de inversores, en `Empresas/{TICKER}/docs/
# url_inversores.txt`, como líneas `clave=valor` (el resto de líneas son URLs
# a crawlear). Claves reconocidas:
#
#   cotiza   sí/no  → si la empresa cotiza en bolsa. Por defecto sí (para no
#                     romper las empresas ya existentes). Si es "no" se oculta
#                     el módulo "Generar Informe Narrativo" (depende de Yahoo).
#   ticker   símbolo bursátil de Yahoo Finance. Por defecto, el nombre de la
#            carpeta. Útil cuando la carpeta usa un nombre y el símbolo difiere.
#
# El nombre de la carpeta (TICKER_FIJO) sigue siendo el identificador de la
# empresa para rutas, branding y prefijo de asuntos de IR.

_CONFIG_EMPRESA_CLAVES = {"cotiza", "ticker"}
_VALORES_VERDADEROS = {"si", "sí", "true", "1", "yes", "y"}


def _cargar_config_empresa():
    """Lee las líneas `clave=valor` de docs/url_inversores.txt.

    Devuelve {'cotiza': bool, 'ticker_yahoo': str|None}. Por defecto
    cotiza=True para mantener el comportamiento de las empresas existentes.
    """
    cfg = {"cotiza": True, "ticker_yahoo": None}
    if not TICKER_FIJO:
        return cfg
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "docs" / "url_inversores.txt"
    if not ruta.exists():
        return cfg
    try:
        lineas = ruta.read_text(encoding="utf-8").splitlines()
    except OSError:
        return cfg
    for linea in lineas:
        s = linea.strip()
        if not s or s.startswith("#") or "=" not in s or "://" in s:
            continue
        clave, _, valor = s.partition("=")
        clave = clave.strip().lower()
        valor = valor.strip()
        if clave not in _CONFIG_EMPRESA_CLAVES:
            continue
        if clave == "cotiza":
            cfg["cotiza"] = valor.lower() in _VALORES_VERDADEROS
        elif clave == "ticker" and valor:
            cfg["ticker_yahoo"] = valor.upper()
    return cfg


def _empresa_cotiza():
    """True si la empresa activa cotiza (o si no hay config: por defecto sí)."""
    return _cargar_config_empresa()["cotiza"]


def _ticker_yahoo():
    """Símbolo bursátil para Yahoo: el de la config o, si no, el nombre de carpeta."""
    return _cargar_config_empresa()["ticker_yahoo"] or TICKER_FIJO


# --- Sector de la empresa (para el módulo "Noticias del Sector") ------------
#
# Fichero `Empresas/{TICKER}/sector.txt`, formato `clave=valor`. Claves:
#
#   sector        Nombre del sector principal (p.ej. "Seguros", "Energía").
#   subsectores   Lista de subsectores separada por comas. Opcional.
#
# Si no existe, el módulo de noticias avisará al usuario y mostrará
# instrucciones para crearlo. No afecta a otros módulos.

_SECTOR_CLAVES = {"sector", "subsectores", "competidores"}


_CAB_COMPETIDORES = (
    "# Competidores de la empresa activa.\n"
    "# Un ticker por línea (tal como lo entiende Yahoo Finance).\n"
    "# Las líneas que empiezan por '#' son comentarios.\n"
    "# Aparecen en la banda de cotizaciones y en el Benchmark Sectorial.\n\n"
)
_CAB_INTERES = (
    "# Tickers de interés (no competidores) para la banda de cotizaciones.\n"
    "# Índices, divisas, materias primas, otras empresas a seguir.\n"
    "# Un ticker por línea (Yahoo Finance). NO aparecen en el Benchmark.\n\n"
)


def _asegurar_fichero_vacio(ruta, cabecera):
    """Crea el fichero con solo la cabecera de comentarios si no existe.
    Útil para materializar los ficheros editables en disco la primera vez
    que se necesita, sin esperar a que el usuario los cree a mano.
    """
    try:
        if ruta.exists():
            return
        ruta.parent.mkdir(parents=True, exist_ok=True)
        ruta.write_text(cabecera, encoding="utf-8")
    except OSError:
        # Silencioso: si falla la creación (permisos, etc.), seguimos.
        pass


def _cargar_competidores_empresa():
    """Lee la lista de tickers competidores desde `Empresas/{TICKER}/competidores.txt`.

    Si el fichero no existe, se crea vacío con cabecera para que el usuario lo
    vea en la carpeta y pueda editarlo externamente. Devuelve [] si está vacío.
    Formato libre: un ticker por línea (p.ej. `GOOGL`), o varios en una línea
    separados por comas, o incluso líneas tipo `GOOGL  # Alphabet` donde el
    comentario queda ignorado. Sin límite estricto (hasta 50).
    """
    if not TICKER_FIJO:
        return []
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "competidores.txt"
    _asegurar_fichero_vacio(ruta, _CAB_COMPETIDORES)
    if not ruta.exists():
        return []
    try:
        texto = ruta.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    seen = set()
    for linea in texto.splitlines():
        s = linea.strip()
        if not s or s.startswith("#"):
            continue
        # Quitar comentario inline tras `#`
        if "#" in s:
            s = s.split("#", 1)[0].strip()
        # Soporta coma como separador por si el usuario pone varios en una línea
        for parte in s.split(","):
            tk = parte.strip().upper()
            if not tk or tk in seen:
                continue
            seen.add(tk)
            out.append(tk)
            if len(out) >= 50:
                return out
    return out


def _guardar_competidores_empresa(tickers):
    """Reescribe Empresas/{TICKER}/competidores.txt con la lista de tickers
    dada (uno por línea, en mayúsculas, sin duplicados)."""
    if not TICKER_FIJO:
        raise RuntimeError("No hay empresa activa")
    carpeta = _ROOT_DIR / "Empresas" / TICKER_FIJO
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / "competidores.txt"
    limpios = []
    visto = set()
    for t in (tickers or []):
        if not t:
            continue
        s = str(t).strip().upper()
        if not s or s in visto or len(s) > 20:
            continue
        visto.add(s)
        limpios.append(s)
    ruta.write_text(_CAB_COMPETIDORES + "\n".join(limpios) + ("\n" if limpios else ""), encoding="utf-8")
    return limpios


def _cargar_tickers_interes_empresa():
    """Lee tickers adicionales que NO son competidores (índices, divisas,
    materias primas, otras empresas…) desde Empresas/{TICKER}/tickers_interes.txt.
    Si el fichero no existe, se crea vacío con cabecera para que el usuario
    lo vea en la carpeta. Mismo formato que competidores.txt."""
    if not TICKER_FIJO:
        return []
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "tickers_interes.txt"
    _asegurar_fichero_vacio(ruta, _CAB_INTERES)
    if not ruta.exists():
        return []
    try:
        texto = ruta.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    seen = set()
    for linea in texto.splitlines():
        s = linea.strip()
        if not s or s.startswith("#"):
            continue
        if "#" in s:
            s = s.split("#", 1)[0].strip()
        for parte in s.split(","):
            tk = parte.strip().upper()
            if not tk or tk in seen:
                continue
            seen.add(tk)
            out.append(tk)
            if len(out) >= 50:
                return out
    return out


def _guardar_tickers_interes_empresa(tickers):
    if not TICKER_FIJO:
        raise RuntimeError("No hay empresa activa")
    carpeta = _ROOT_DIR / "Empresas" / TICKER_FIJO
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / "tickers_interes.txt"
    limpios = []
    visto = set()
    for t in (tickers or []):
        if not t:
            continue
        s = str(t).strip().upper()
        if not s or s in visto or len(s) > 20:
            continue
        visto.add(s)
        limpios.append(s)
    ruta.write_text(_CAB_INTERES + "\n".join(limpios) + ("\n" if limpios else ""), encoding="utf-8")
    return limpios


def _cargar_sector_empresa():
    """Lee Empresas/{TICKER}/sector.txt si existe.

    Devuelve {"sector": str, "subsectores": [str, ...], "competidores": [str, ...]}.
    `competidores` se lee preferentemente de `Empresas/{TICKER}/competidores.txt`
    (un ticker por línea); si no existe, se cae a la clave `competidores=`
    opcional dentro de `sector.txt`.
    """
    cfg = {"sector": "", "subsectores": [], "competidores": []}
    if not TICKER_FIJO:
        return cfg
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "sector.txt"
    comps_desde_txt = _cargar_competidores_empresa()
    if ruta.exists():
        try:
            lineas = ruta.read_text(encoding="utf-8").splitlines()
        except OSError:
            lineas = []
        for linea in lineas:
            s = linea.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            clave, _, valor = s.partition("=")
            clave = clave.strip().lower()
            valor = valor.strip()
            if clave not in _SECTOR_CLAVES:
                continue
            if clave == "sector":
                cfg["sector"] = valor
            elif clave == "subsectores":
                cfg["subsectores"] = [p.strip() for p in valor.split(",") if p.strip()]
            elif clave == "competidores" and not comps_desde_txt:
                # Fallback para instalaciones antiguas que lo guardaron en sector.txt.
                cfg["competidores"] = [p.strip().upper() for p in valor.split(",") if p.strip()]
    if comps_desde_txt:
        cfg["competidores"] = comps_desde_txt
    return cfg


def _dt_now():
    from datetime import datetime as _dt
    return _dt.now()


@app.template_filter("fmt_corto")
def _fmt_corto(v):
    """Formato compacto estilo bolsa: 134,9 B / 42,3 M / 215 K / 32.
    Devuelve '—' para None / NaN. Usa coma decimal (es-ES)."""
    try:
        if v is None:
            return "—"
        v = float(v)
    except (TypeError, ValueError):
        return "—"
    signo = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1e9:
        s = f"{a / 1e9:.1f} B"
    elif a >= 1e6:
        s = f"{a / 1e6:.1f} M"
    elif a >= 1e3:
        s = f"{a / 1e3:.0f} K"
    else:
        s = f"{a:.0f}"
    return signo + s.replace(".", ",")


@app.context_processor
def _inyectar_branding():
    ruta_emp = _ruta_logo_empresa()
    if ruta_emp:
        try:
            v = int(ruta_emp.stat().st_mtime)
        except OSError:
            v = 0
        empresa_url = f"/empresa-logo?v={v}"
    else:
        empresa_url = None
    ruta_del = _ruta_logo_deloitte()
    if ruta_del:
        try:
            rel = ruta_del.relative_to(_ROOT_DIR / "static")
            v = int(ruta_del.stat().st_mtime)
            deloitte_url = "/static/" + str(rel).replace("\\", "/") + f"?v={v}"
        except (ValueError, OSError):
            deloitte_url = "/deloitte-logo"
    else:
        deloitte_url = None
    return {
        "TICKER_FIJO": TICKER_FIJO,
        "EMPRESA_NOMBRE": _BRANDING["empresa"],
        "TENANT_NOMBRE": _BRANDING["tenant_sufijo"],
        "EMPRESA_COTIZA": _empresa_cotiza(),
        "SECTOR_EMPRESA": _cargar_sector_empresa(),
        "MODELOS_ORDENADOS": MODELOS_ORDENADOS,
        "MODELO_POR_DEFECTO": MODELO_POR_DEFECTO,
        "EMPRESA_LOGO_DISPONIBLE": ruta_emp is not None,
        "EMPRESA_LOGO_URL": empresa_url,
        "DELOITTE_LOGO_DISPONIBLE": ruta_del is not None,
        "DELOITTE_LOGO_URL": deloitte_url,
        "TEMA_EMPRESA": _cargar_tema_empresa(),
        "COSTE_ACUMULADO_USD": _COSTE_ACUMULADO.get("usd", 0.0),
        "COSTE_LLAMADAS": _COSTE_ACUMULADO.get("llamadas", 0),
        "fecha_hoy": _dt_now().strftime("%d/%m/%Y"),
        "MOCK_META": (TICKER_FIJO or "").upper() == "META",
        "MOCK_NAV_CEO":    _mocks.MOCK_NAV.get("ceo", []),
        "MOCK_NAV_CFO":    _mocks.MOCK_NAV.get("cfo", []),
        "MOCK_NAV_EQUIPO": _mocks.MOCK_NAV.get("equipo", []),
        "HOME_BLOCKS":     _mocks.home_blocks_para((TICKER_FIJO or "").upper() == "META"),
    }


@app.route("/empresa-logo")
def empresa_logo():
    from flask import send_file, abort, make_response
    ruta = _ruta_logo_empresa()
    if not ruta:
        abort(404)
    # max_age=0 + Cache-Control restrictivo: el navegador hará revalidación.
    # El cache-buster ?v=mtime en la URL del template ya garantiza no
    # mezclar logos entre instancias.
    resp = make_response(send_file(str(ruta), mimetype="image/png", max_age=0))
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")

# Credenciales de Gmail. El módulo Relación con Stakeholders lee los correos
# cuyo asunto empieza por `f"{TICKER_FIJO}-{IR_PREFIJO_ASUNTO}-"` (por defecto
# "META-Inversores-" si se arrancó con `python app.py META`) recibidos en las
# últimas dos horas. Si faltan credenciales, el módulo muestra una vista de
# error pidiendo configurarlas.
GMAIL_USER = os.getenv("GMAIL_USER")
GMAIL_APP_PASSWORD = os.getenv("GMAIL_APP_PASSWORD")
IR_PREFIJO_ASUNTO = os.getenv("IR_PREFIJO_ASUNTO", "Inversores")


def _prefijo_asunto_actual():
    base = (IR_PREFIJO_ASUNTO or "Inversores").strip()
    if TICKER_FIJO:
        return f"{TICKER_FIJO}-{base}-"
    return f"{base}-"

if GOOGLE_API_KEY:
    genai.configure(api_key=GOOGLE_API_KEY)


# Claves de IA: las guardadas por el administrador en /admin mandan sobre .env y
# se aplican al momento reasignando estas variables globales (claves_admin.py).
import claves_admin as _claves_admin


def _aplicar_claves(claves):
    global ANTHROPIC_API_KEY, GOOGLE_API_KEY, GMAIL_USER, GMAIL_APP_PASSWORD
    ANTHROPIC_API_KEY = claves.get("ANTHROPIC_API_KEY")
    GOOGLE_API_KEY = claves.get("GOOGLE_API_KEY")
    GMAIL_USER = claves.get("GMAIL_USER")
    GMAIL_APP_PASSWORD = claves.get("GMAIL_APP_PASSWORD")
    if GOOGLE_API_KEY:
        genai.configure(api_key=GOOGLE_API_KEY)


_claves_admin.instalar(app, _ROOT_DIR, _aplicar_claves)

# Catálogo de modelos. El orden del selector lo da `MODELOS_ORDENADOS` más
# abajo (listas conservan el orden; los sets solo sirven para pertenencia).
MODELOS_ANTHROPIC = {
    # Familia Claude 5 (actual a nov 2026)
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    # Familia Claude 4 (compatibilidad: aún disponibles)
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5-20251001",
}
MODELOS_GOOGLE = {
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
}
MODELOS_DISPONIBLES = MODELOS_ANTHROPIC | MODELOS_GOOGLE

# Orden canónico para los selectores. Lo usan las plantillas que pintan el
# <select>. La familia 4.x va primero porque, en pruebas reales, Sonnet 4.6
# y Opus 4.6 redactan borradores útiles en IR y Noticias con el prompt
# actual; Sonnet 5.5 es más compliance-estricto (si no ve datos directos
# en el RAG/web, se niega a redactar). Las versiones 5.x se mantienen en
# el desplegable para quien quiera un comportamiento más conservador (p. ej.
# Consulta Documental en modo estricto) o para pruebas.
MODELOS_ORDENADOS = [
    # Anthropic — generación 4 (buena para redacción abierta)
    ("claude-opus-4-7",            "claude-opus-4-7 — Máxima calidad"),
    ("claude-opus-4-6",            "claude-opus-4-6 — Alta calidad"),
    ("claude-sonnet-4-6",          "claude-sonnet-4-6 — Recomendado"),
    ("claude-haiku-4-5-20251001",  "claude-haiku-4-5 — Más económico"),
    # Anthropic — generación 5 (más estricta, buena para modo documental)
    ("claude-opus-5-5",            "claude-opus-5-5 — Más estricto"),
    ("claude-sonnet-5-5",          "claude-sonnet-5-5 — Más estricto"),
    ("claude-haiku-5-5",           "claude-haiku-5-5 — Más estricto / económico"),
    # Google Gemini
    ("gemini-2.5-flash",           "gemini-2.5-flash — Gratuito recomendado"),
    ("gemini-2.5-flash-lite",      "gemini-2.5-flash-lite — Gratuito ligero"),
]

MODELO_POR_DEFECTO = "claude-sonnet-4-6"

# Regex compartidas para detectar tablas Markdown producidas por la IA
_RE_TABLA_SEP_MD = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
_RE_TABLA_FILA_MD = re.compile(r"^\s*\|.+\|\s*$")

# Cache en memoria para evitar re-llamar a las APIs al descargar Word
_download_cache = {}


def _normalizar_modelo(modelo):
    """Devuelve el modelo si es válido, o el modelo por defecto."""
    if modelo in MODELOS_DISPONIBLES:
        return modelo
    return MODELO_POR_DEFECTO


def _extraer_respuesta_claude(message):
    """Extrae texto + citas + uso de tokens de una respuesta Claude."""
    partes = []
    citas = []
    for block in getattr(message, "content", []) or []:
        btype = getattr(block, "type", None)
        if btype == "text":
            t = getattr(block, "text", "") or ""
            if t:
                partes.append(t)
            for cit in getattr(block, "citations", None) or []:
                url = getattr(cit, "url", None)
                title = getattr(cit, "title", None) or url
                if url:
                    entrada = {"url": url, "title": title}
                    if entrada not in citas:
                        citas.append(entrada)
    usage_obj = getattr(message, "usage", None)
    usage = {
        "input_tokens": int(getattr(usage_obj, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage_obj, "output_tokens", 0) or 0),
    }
    return "".join(partes).strip(), citas, usage


def llamar_claude_con_reintentos(prompt, max_tokens, modelo, max_reintentos=4,
                                  permitir_busqueda=False):
    """Llama a la API de Anthropic con reintentos y backoff exponencial.

    Si `permitir_busqueda` es True, activa la herramienta `web_search` nativa
    (server-side managed) para que el modelo pueda consultar internet. Devuelve
    una tupla `(texto, citas)` donde `citas` es una lista de dicts con url/title.
    """
    client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, max_retries=0)
    errores_reintentables = (
        anthropic.APIStatusError,
        anthropic.APIConnectionError,
        anthropic.RateLimitError,
    )
    status_reintentables = {429, 500, 502, 503, 504, 529}

    extra_kwargs = {}
    if permitir_busqueda:
        extra_kwargs["tools"] = [{
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": 5,
        }]

    ultimo_error = None
    for intento in range(max_reintentos):
        try:
            message = client.messages.create(
                model=modelo,
                max_tokens=max_tokens,
                messages=[{"role": "user", "content": prompt}],
                **extra_kwargs,
            )
            return _extraer_respuesta_claude(message)  # (texto, citas, usage)
        except errores_reintentables as e:
            ultimo_error = e
            status = getattr(e, "status_code", None)
            if status is not None and status not in status_reintentables:
                raise
            if intento < max_reintentos - 1:
                espera = 2 ** intento
                time.sleep(espera)
                continue
            break

    if ultimo_error is not None:
        status = getattr(ultimo_error, "status_code", None)
        if status == 529:
            raise RuntimeError(
                "El servicio de IA está sobrecargado en este momento. "
                "Por favor, inténtalo de nuevo en unos segundos."
            )
        if status == 429:
            raise RuntimeError(
                "Se ha superado el límite de peticiones a la IA. "
                "Por favor, espera un momento antes de volver a intentarlo."
            )
        raise RuntimeError(
            f"Error al comunicar con el servicio de IA: {str(ultimo_error)}"
        )


def _extraer_texto_gemini(respuesta):
    """Extrae texto de una respuesta Gemini, o relanza un error legible.

    Maneja los casos en que `response.text` falla por bloqueo de seguridad,
    truncado por `MAX_TOKENS`, o candidatos vacíos.
    """
    candidatos = getattr(respuesta, "candidates", None) or []
    if not candidatos:
        prompt_feedback = getattr(respuesta, "prompt_feedback", None)
        raise RuntimeError(
            f"Gemini no devolvió respuesta. Detalle: {prompt_feedback}"
        )

    candidato = candidatos[0]
    partes = []
    contenido = getattr(candidato, "content", None)
    if contenido and getattr(contenido, "parts", None):
        for parte in contenido.parts:
            texto_parte = getattr(parte, "text", None)
            if texto_parte:
                partes.append(texto_parte)

    texto = "".join(partes).strip()
    if texto:
        return texto

    finish_reason = getattr(candidato, "finish_reason", None)
    if finish_reason and str(finish_reason).endswith("MAX_TOKENS"):
        raise RuntimeError(
            "Gemini agotó el presupuesto de tokens antes de producir texto "
            "(probablemente por el proceso de razonamiento interno). "
            "Inténtalo de nuevo o selecciona otro modelo."
        )
    raise RuntimeError(
        f"Gemini no generó texto (finish_reason={finish_reason})."
    )


def _extraer_citas_gemini(respuesta):
    """Extrae las fuentes usadas en grounding de Google Search (Gemini)."""
    citas = []
    candidatos = getattr(respuesta, "candidates", None) or []
    if not candidatos:
        return citas
    gm = getattr(candidatos[0], "grounding_metadata", None)
    if not gm:
        return citas
    for chunk in getattr(gm, "grounding_chunks", None) or []:
        web = getattr(chunk, "web", None)
        if not web:
            continue
        url = getattr(web, "uri", None)
        title = getattr(web, "title", None) or url
        if url:
            entrada = {"url": url, "title": title}
            if entrada not in citas:
                citas.append(entrada)
    return citas


def llamar_gemini_con_reintentos(prompt, max_tokens, modelo, max_reintentos=4,
                                  permitir_busqueda=False):
    """Llama a la API de Google Gemini con reintentos y backoff exponencial.

    Si `permitir_busqueda` es True, activa grounding con Google Search para
    que Gemini consulte internet. Devuelve `(texto, citas)`.
    """
    if not GOOGLE_API_KEY:
        raise RuntimeError(
            "No se ha configurado GOOGLE_API_KEY en el archivo .env. "
            "Añádela para usar los modelos de Google Gemini."
        )

    errores_reintentables = (
        google_exceptions.ResourceExhausted,
        google_exceptions.ServiceUnavailable,
        google_exceptions.InternalServerError,
        google_exceptions.DeadlineExceeded,
        google_exceptions.Aborted,
    )

    max_output_tokens = max(max_tokens * 4, 8192)

    # Gemini 2.5+ usa `google_search`. La variante antigua
    # `google_search_retrieval` (Gemini 1.5) ya no está soportada y devuelve
    # 400, por eso no la usamos como fallback. Si la búsqueda con
    # `google_search` falla, reintentamos SIN herramientas para que el
    # contenido siga generándose con el conocimiento del modelo + el prompt.
    tools_config = None
    if permitir_busqueda:
        tools_config = [{"google_search": {}}]

    def _ejecutar(tools):
        kwargs = dict(
            generation_config={
                "max_output_tokens": max_output_tokens,
                "temperature": 0.7,
            },
        )
        if tools is not None:
            kwargs["tools"] = tools
        cliente = genai.GenerativeModel(modelo)
        return cliente.generate_content(prompt, **kwargs)

    ultimo_error = None
    for intento in range(max_reintentos):
        try:
            try:
                respuesta = _ejecutar(tools_config)
            except Exception as primary_err:
                # Si el problema viene de la herramienta de búsqueda, hacemos
                # un retry sin herramientas (sigue siendo útil para el
                # usuario, sólo perdemos la posibilidad de citar noticias).
                msg = str(primary_err).lower()
                es_error_de_tool = (
                    "google_search" in msg
                    or "tool" in msg
                    or "grounding" in msg
                )
                if permitir_busqueda and es_error_de_tool:
                    respuesta = _ejecutar(None)
                else:
                    raise
            texto = _extraer_texto_gemini(respuesta)
            citas = _extraer_citas_gemini(respuesta) if permitir_busqueda else []
            meta = getattr(respuesta, "usage_metadata", None)
            usage = {
                "input_tokens": int(getattr(meta, "prompt_token_count", 0) or 0),
                "output_tokens": int(getattr(meta, "candidates_token_count", 0) or 0),
            }
            return texto, citas, usage
        except errores_reintentables as e:
            ultimo_error = e
            if intento < max_reintentos - 1:
                espera = 2 ** intento
                time.sleep(espera)
                continue
            break

    if isinstance(ultimo_error, google_exceptions.ResourceExhausted):
        raise RuntimeError(
            "Se ha superado el límite de peticiones a la IA. "
            "Por favor, espera un momento antes de volver a intentarlo."
        )
    if isinstance(ultimo_error, google_exceptions.ServiceUnavailable):
        raise RuntimeError(
            "El servicio de IA está sobrecargado en este momento. "
            "Por favor, inténtalo de nuevo en unos segundos."
        )
    raise RuntimeError(
        f"Error al comunicar con el servicio de IA: {str(ultimo_error)}"
    )


def llamar_ia_con_reintentos(prompt, max_tokens, modelo, permitir_busqueda=False, modulo=None):
    """Despacha la llamada al proveedor de IA y devuelve (texto, citas).

    `modulo` (str opcional) etiqueta la llamada en el registro de coste
    (`auditoria/coste_tokens.txt`). Si se omite, el coste se registra pero
    sin discriminar el origen.
    """
    modelo = _normalizar_modelo(modelo)
    if modelo in MODELOS_ANTHROPIC:
        texto, citas, usage = llamar_claude_con_reintentos(
            prompt, max_tokens, modelo, permitir_busqueda=permitir_busqueda,
        )
    else:
        texto, citas, usage = llamar_gemini_con_reintentos(
            prompt, max_tokens, modelo, permitir_busqueda=permitir_busqueda,
        )
    try:
        _registrar_coste(modelo, modulo or "(sin-modulo)", usage)
    except Exception as _e:
        _logging.getLogger("dfin.coste").warning("No se pudo registrar coste: %s", _e)
    return texto, citas


def _append_fuentes_consultadas(texto_md, citas):
    """No-op: la sección 'Fuentes consultadas' se ha retirado del informe."""
    return texto_md


def _limpiar_respuesta_ia(texto):
    """Saneamiento post-hoc de la respuesta del modelo.

    Elimina bloques de código y convierte cualquier tabla Markdown que el
    modelo haya emitido (pese a las instrucciones) en una lista con
    etiquetas claras, preservando los datos sin los caracteres `|` y `---`.
    """
    if not texto:
        return texto

    # Si el modelo introdujo una sección final de fuentes / enlaces pese a
    # las instrucciones, la eliminamos antes de seguir saneando.
    texto = re.sub(
        r"\n#{1,6}\s*(Fuentes consultadas|Fuentes|Referencias|Enlaces consultados|Bibliograf[íi]a)[^\n]*\n.*\Z",
        "",
        texto,
        flags=re.IGNORECASE | re.DOTALL,
    )

    texto = re.sub(r"```[^\n`]*\n?", "", texto)
    texto = texto.replace("```", "")

    lineas = texto.split("\n")
    resultado = []
    encabezados_tabla = None

    for linea in lineas:
        stripped = linea.strip()

        if _RE_TABLA_SEP_MD.match(stripped):
            # Fila separadora: descarta y marca que lo siguiente es cuerpo
            continue

        if _RE_TABLA_FILA_MD.match(stripped) and stripped.count("|") >= 2:
            celdas = [c.strip() for c in stripped.strip("|").split("|")]
            celdas = [c for c in celdas if c]
            if not celdas:
                continue
            if encabezados_tabla is None:
                encabezados_tabla = celdas
                continue
            if len(celdas) == len(encabezados_tabla):
                partes = [
                    f"**{h}:** {v}" for h, v in zip(encabezados_tabla, celdas)
                ]
                resultado.append("- " + " — ".join(partes))
            else:
                resultado.append("- " + " · ".join(celdas))
            continue

        # Línea fuera de tabla: reinicia el tracking de encabezados
        encabezados_tabla = None
        resultado.append(linea)

    # Colapsa múltiples líneas en blanco a una sola
    limpio = "\n".join(resultado)
    limpio = re.sub(r"\n{3,}", "\n\n", limpio).strip()
    return limpio


def obtener_datos_financieros(ticker_symbol):
    """Obtiene datos financieros de mercado para un ticker dado."""
    ticker = yf.Ticker(ticker_symbol)

    # Inicializar sesión con history antes de obtener fundamentales
    ticker.history(period="1d")

    income_stmt = ticker.income_stmt
    if income_stmt is None or income_stmt.empty:
        return None

    nombre = ticker.info.get("shortName", ticker_symbol.upper())
    moneda = (
        ticker.info.get("financialCurrency")
        or ticker.info.get("currency")
        or ""
    )
    moneda = str(moneda).upper().strip() if moneda else ""

    datos = {
        "ticker": ticker_symbol.upper(),
        "nombre": nombre,
        "moneda": moneda,
        "periodos": [],
    }

    columnas = income_stmt.columns[:4]  # Últimos 4 periodos disponibles

    for col in columnas:
        periodo = str(col.date()) if hasattr(col, "date") else str(col)

        def safe_get(df, keys):
            for key in keys:
                if key in df.index:
                    val = df.loc[key, col]
                    if val is not None and str(val) != "nan":
                        return float(val)
            return 0.0

        ingresos = safe_get(income_stmt, ["Total Revenue", "Revenue"])
        coste_ventas = safe_get(
            income_stmt,
            ["Cost Of Revenue", "Cost of Revenue", "Cost Of Goods Sold"],
        )
        margen_bruto = ingresos - coste_ventas
        gastos_operativos = safe_get(
            income_stmt,
            ["Operating Expense", "Total Operating Expenses", "Selling General And Administration"],
        )
        ebitda = safe_get(income_stmt, ["EBITDA", "Normalized EBITDA"])
        beneficio_neto = safe_get(
            income_stmt,
            ["Net Income", "Net Income Common Stockholders"],
        )

        # PyG ampliada
        ebit = safe_get(
            income_stmt,
            ["EBIT", "Operating Income", "Total Operating Income As Reported"],
        )
        da = safe_get(
            income_stmt,
            [
                "Reconciled Depreciation",
                "Depreciation And Amortization",
                "Depreciation Amortization Depletion Income Statement",
            ],
        )
        sga = safe_get(
            income_stmt,
            ["Selling General And Administration", "Selling General Administrative"],
        )
        rd = safe_get(income_stmt, ["Research And Development"])
        ingresos_financieros = safe_get(income_stmt, ["Interest Income"])
        gastos_financieros = safe_get(
            income_stmt, ["Interest Expense", "Interest Expense Non Operating"],
        )
        resultado_financiero_neto = safe_get(
            income_stmt,
            ["Net Non Operating Interest Income Expense"],
        )
        if not resultado_financiero_neto:
            resultado_financiero_neto = ingresos_financieros - gastos_financieros
        resultado_antes_impuestos = safe_get(
            income_stmt, ["Pretax Income", "Income Before Tax"],
        )
        impuestos = safe_get(
            income_stmt, ["Tax Provision", "Income Tax Expense Benefit"],
        )
        bpa_basico = safe_get(income_stmt, ["Basic EPS"])
        bpa_diluido = safe_get(income_stmt, ["Diluted EPS"])

        pct = lambda parte: round((parte / ingresos) * 100, 2) if ingresos else 0.0
        tasa_impositiva = (
            round((impuestos / resultado_antes_impuestos) * 100, 2)
            if resultado_antes_impuestos else 0.0
        )

        datos["periodos"].append(
            {
                "periodo": periodo,
                "ingresos": ingresos,
                "coste_ventas": coste_ventas,
                "margen_bruto": margen_bruto,
                "gastos_operativos": gastos_operativos,
                "ebitda": ebitda,
                "beneficio_neto": beneficio_neto,
                "pct_margen_bruto": pct(margen_bruto),
                "pct_gastos_operativos": pct(gastos_operativos),
                "pct_ebitda": pct(ebitda),
                "pct_beneficio_neto": pct(beneficio_neto),
                # Ampliación PyG
                "ebit": ebit,
                "pct_ebit": pct(ebit),
                "da": da,
                "pct_da": pct(da),
                "sga": sga,
                "pct_sga": pct(sga),
                "rd": rd,
                "pct_rd": pct(rd),
                "ingresos_financieros": ingresos_financieros,
                "gastos_financieros": gastos_financieros,
                "resultado_financiero_neto": resultado_financiero_neto,
                "resultado_antes_impuestos": resultado_antes_impuestos,
                "pct_rai": pct(resultado_antes_impuestos),
                "impuestos": impuestos,
                "tasa_impositiva": tasa_impositiva,
                "bpa_basico": bpa_basico,
                "bpa_diluido": bpa_diluido,
            }
        )

    datos["estados"] = _serializar_estados_yahoo(ticker)
    return datos


# Mapeo de orden + traducción a español por estado, alineado con la presentación
# de Yahoo Finance (es.finance.yahoo.com). Cada lista es el orden de aparición
# canónico; las filas que yfinance devuelva fuera de este mapeo se añaden al
# final manteniendo su nombre original.
_ORDEN_INCOME_STATEMENT = [
    ("Total Revenue", "Ingresos totales"),
    ("Operating Revenue", "Ingresos operativos"),
    ("Cost Of Revenue", "Coste de los ingresos"),
    ("Gross Profit", "Beneficio bruto"),
    ("Operating Expense", "Gastos operativos"),
    ("Research And Development", "Investigación y desarrollo"),
    ("Selling General And Administration", "Gastos generales y de administración"),
    ("Selling And Marketing Expense", "Gastos de ventas y marketing"),
    ("General And Administrative Expense", "Gastos generales y administrativos"),
    ("Other Operating Expenses", "Otros gastos operativos"),
    ("Operating Income", "Beneficio operativo"),
    ("Total Operating Income As Reported", "Beneficio operativo (declarado)"),
    ("Net Non Operating Interest Income Expense", "Resultado financiero neto"),
    ("Interest Income", "Ingresos por intereses"),
    ("Interest Expense", "Gastos por intereses"),
    ("Interest Income Non Operating", "Ingresos por intereses no operativos"),
    ("Interest Expense Non Operating", "Gastos por intereses no operativos"),
    ("Other Income Expense", "Otros ingresos / gastos"),
    ("Other Non Operating Income Expenses", "Otros ingresos / gastos no operativos"),
    ("Special Income Charges", "Cargos / ingresos especiales"),
    ("Gain On Sale Of Security", "Beneficio por venta de inversiones"),
    ("Pretax Income", "Beneficio antes de impuestos"),
    ("Tax Provision", "Provisión para impuestos sobre la renta"),
    ("Tax Effect Of Unusual Items", "Efecto fiscal de partidas inusuales"),
    ("Tax Rate For Calcs", "Tasa impositiva (para cálculos)"),
    ("Net Income Common Stockholders", "Beneficio neto para los accionistas comunes"),
    ("Net Income", "Beneficio neto"),
    ("Net Income Continuous Operations", "Beneficio neto de operaciones continuadas"),
    ("Net Income Discontinuous Operations", "Beneficio neto de operaciones discontinuadas"),
    ("Net Income From Continuing And Discontinued Operation", "Beneficio neto de operaciones continuadas y discontinuadas"),
    ("Net Income From Continuing Operation Net Minority Interest", "Beneficio neto de operación continua (interés minoritario neto)"),
    ("Net Income Including Noncontrolling Interests", "Beneficio neto incluyendo intereses minoritarios"),
    ("Minority Interests", "Intereses minoritarios"),
    ("Diluted NI Available To Com Stockholders", "Beneficio neto diluido para accionistas comunes"),
    ("Basic EPS", "BPA básico"),
    ("Diluted EPS", "BPA diluido"),
    ("Basic Average Shares", "Acciones medias básicas"),
    ("Diluted Average Shares", "Acciones medias diluidas"),
    ("Total Expenses", "Total gastos"),
    ("Normalized Income", "Beneficio normalizado"),
    ("Reconciled Cost Of Revenue", "Coste de los ingresos reconciliado"),
    ("Reconciled Depreciation", "Amortización reconciliada"),
    ("Total Unusual Items Excluding Goodwill", "Partidas inusuales (excl. fondo de comercio)"),
    ("Total Unusual Items", "Total partidas inusuales"),
    ("EBIT", "EBIT"),
    ("EBITDA", "EBITDA"),
    ("Normalized EBITDA", "EBITDA normalizado"),
]

_ORDEN_BALANCE_SHEET = [
    ("Total Assets", "Activos totales"),
    ("Current Assets", "Activos corrientes"),
    ("Cash Cash Equivalents And Short Term Investments", "Efectivo, equivalentes e inversiones a corto plazo"),
    ("Cash And Cash Equivalents", "Efectivo y equivalentes de efectivo"),
    ("Cash Financial", "Efectivo (financiero)"),
    ("Cash Equivalents", "Equivalentes de efectivo"),
    ("Other Short Term Investments", "Otras inversiones a corto plazo"),
    ("Receivables", "Cuentas por cobrar"),
    ("Accounts Receivable", "Cuentas por cobrar comerciales"),
    ("Other Receivables", "Otras cuentas por cobrar"),
    ("Inventory", "Existencias"),
    ("Prepaid Assets", "Pagos anticipados"),
    ("Other Current Assets", "Otros activos corrientes"),
    ("Total Non Current Assets", "Activos no corrientes"),
    ("Net PPE", "Inmovilizado material neto"),
    ("Gross PPE", "Inmovilizado material bruto"),
    ("Accumulated Depreciation", "Amortización acumulada"),
    ("Goodwill And Other Intangible Assets", "Fondo de comercio y otros intangibles"),
    ("Goodwill", "Fondo de comercio"),
    ("Other Intangible Assets", "Otros activos intangibles"),
    ("Investments And Advances", "Inversiones y anticipos"),
    ("Long Term Equity Investment", "Inversiones a largo plazo en patrimonio"),
    ("Other Non Current Assets", "Otros activos no corrientes"),
    ("Total Liabilities Net Minority Interest", "Pasivos totales (neto de intereses minoritarios)"),
    ("Current Liabilities", "Pasivos corrientes"),
    ("Payables And Accrued Expenses", "Cuentas por pagar y gastos devengados"),
    ("Payables", "Cuentas por pagar"),
    ("Accounts Payable", "Cuentas por pagar comerciales"),
    ("Current Debt And Capital Lease Obligation", "Deuda a corto plazo y arrendamientos"),
    ("Current Debt", "Deuda a corto plazo"),
    ("Current Capital Lease Obligation", "Arrendamientos a corto plazo"),
    ("Current Deferred Revenue", "Ingresos diferidos a corto plazo"),
    ("Other Current Liabilities", "Otros pasivos corrientes"),
    ("Total Non Current Liabilities Net Minority Interest", "Pasivos no corrientes (neto de intereses minoritarios)"),
    ("Long Term Debt And Capital Lease Obligation", "Deuda a largo plazo y arrendamientos"),
    ("Long Term Debt", "Deuda a largo plazo"),
    ("Long Term Capital Lease Obligation", "Arrendamientos a largo plazo"),
    ("Non Current Deferred Revenue", "Ingresos diferidos a largo plazo"),
    ("Non Current Deferred Taxes Liabilities", "Pasivos por impuestos diferidos a largo plazo"),
    ("Tradeand Other Payables Non Current", "Otras cuentas por pagar no corrientes"),
    ("Other Non Current Liabilities", "Otros pasivos no corrientes"),
    ("Total Equity Gross Minority Interest", "Patrimonio neto total"),
    ("Stockholders Equity", "Fondos propios"),
    ("Capital Stock", "Capital social"),
    ("Common Stock", "Acciones ordinarias"),
    ("Additional Paid In Capital", "Prima de emisión"),
    ("Retained Earnings", "Reservas / Beneficios acumulados"),
    ("Treasury Stock", "Acciones propias en cartera"),
    ("Gains Losses Not Affecting Retained Earnings", "Ganancias / pérdidas no afectan reservas"),
    ("Minority Interest", "Intereses minoritarios"),
    ("Total Capitalization", "Capitalización total"),
    ("Common Stock Equity", "Patrimonio en acciones ordinarias"),
    ("Net Tangible Assets", "Activos netos tangibles"),
    ("Working Capital", "Capital circulante"),
    ("Invested Capital", "Capital invertido"),
    ("Tangible Book Value", "Valor en libros tangible"),
    ("Total Debt", "Deuda total"),
    ("Net Debt", "Deuda neta"),
    ("Share Issued", "Acciones emitidas"),
    ("Ordinary Shares Number", "Número de acciones ordinarias"),
]

_ORDEN_CASHFLOW = [
    ("Operating Cash Flow", "Flujo de caja operativo"),
    ("Cash Flow From Continuing Operating Activities", "Flujo de caja de actividades operativas continuadas"),
    ("Net Income From Continuing Operations", "Beneficio neto de operaciones continuadas"),
    ("Depreciation Amortization Depletion", "Amortizaciones (D&A)"),
    ("Depreciation And Amortization", "Amortizaciones"),
    ("Deferred Income Tax", "Impuesto sobre la renta diferido"),
    ("Stock Based Compensation", "Retribución basada en acciones"),
    ("Change In Working Capital", "Variación del capital circulante"),
    ("Change In Receivables", "Variación de cuentas por cobrar"),
    ("Change In Inventory", "Variación de existencias"),
    ("Change In Payables And Accrued Expense", "Variación de cuentas por pagar y devengos"),
    ("Change In Other Current Assets", "Variación de otros activos corrientes"),
    ("Change In Other Current Liabilities", "Variación de otros pasivos corrientes"),
    ("Change In Other Working Capital", "Variación de otro capital circulante"),
    ("Other Non Cash Items", "Otras partidas no monetarias"),
    ("Investing Cash Flow", "Flujo de caja de inversión"),
    ("Cash Flow From Continuing Investing Activities", "Flujo de caja de actividades de inversión continuadas"),
    ("Capital Expenditure", "Inversiones en inmovilizado (CAPEX)"),
    ("Net PPE Purchase And Sale", "Compra / venta neta de inmovilizado"),
    ("Purchase Of PPE", "Compras de inmovilizado"),
    ("Sale Of PPE", "Ventas de inmovilizado"),
    ("Net Investment Purchase And Sale", "Compra / venta neta de inversiones"),
    ("Purchase Of Investment", "Compras de inversiones"),
    ("Sale Of Investment", "Ventas de inversiones"),
    ("Net Business Purchase And Sale", "Compra / venta neta de negocios"),
    ("Purchase Of Business", "Compras de negocios"),
    ("Sale Of Business", "Ventas de negocios"),
    ("Net Other Investing Changes", "Otras variaciones netas de inversión"),
    ("Financing Cash Flow", "Flujo de caja de financiación"),
    ("Cash Flow From Continuing Financing Activities", "Flujo de caja de actividades de financiación continuadas"),
    ("Net Issuance Payments Of Debt", "Emisiones / amortizaciones netas de deuda"),
    ("Net Long Term Debt Issuance", "Emisión neta de deuda a largo plazo"),
    ("Long Term Debt Issuance", "Emisión de deuda a largo plazo"),
    ("Long Term Debt Payments", "Amortización de deuda a largo plazo"),
    ("Net Short Term Debt Issuance", "Emisión neta de deuda a corto plazo"),
    ("Net Common Stock Issuance", "Emisión neta de acciones ordinarias"),
    ("Common Stock Issuance", "Emisión de acciones ordinarias"),
    ("Common Stock Payments", "Recompra de acciones ordinarias"),
    ("Cash Dividends Paid", "Dividendos pagados en efectivo"),
    ("Common Stock Dividend Paid", "Dividendos ordinarios pagados"),
    ("Net Other Financing Charges", "Otros cargos netos de financiación"),
    ("End Cash Position", "Saldo final de efectivo"),
    ("Beginning Cash Position", "Saldo inicial de efectivo"),
    ("Changes In Cash", "Variación neta de efectivo"),
    ("Effect Of Exchange Rate Changes", "Efecto del tipo de cambio"),
    ("Income Tax Paid Supplemental Data", "Impuesto sobre la renta pagado (info. complementaria)"),
    ("Interest Paid Supplemental Data", "Intereses pagados (info. complementaria)"),
    ("Free Cash Flow", "Flujo de caja libre"),
    ("Repurchase Of Capital Stock", "Recompra de capital social"),
    ("Issuance Of Capital Stock", "Emisión de capital social"),
    ("Issuance Of Debt", "Emisión de deuda"),
    ("Repayment Of Debt", "Amortización de deuda"),
]


def _ordenar_y_traducir_filas(df_index_to_valores, orden):
    """Devuelve la lista de filas {concepto, valores} ordenadas según `orden`.

    `df_index_to_valores` es un dict concepto_en_inglés → lista de valores.
    `orden` es la lista de tuplas (clave_yfinance, traducción_es).
    Las filas no presentes en `orden` se añaden al final con su nombre original.
    """
    en_orden = set()
    filas = []
    for clave, traduccion in orden:
        if clave in df_index_to_valores:
            filas.append({"concepto": traduccion, "valores": df_index_to_valores[clave]})
            en_orden.add(clave)
    for clave, valores in df_index_to_valores.items():
        if clave not in en_orden:
            filas.append({"concepto": clave, "valores": valores})
    return filas


def _serializar_estados_yahoo(ticker):
    """Devuelve los 3 estados financieros, traducidos al español y reordenados.

    Estructura: {nombre_estado: {"periodos": [str], "filas": [{"concepto", "valores": [float|None]}]}}.
    """
    import math
    fuentes = {
        "income_statement": (getattr(ticker, "income_stmt", None), _ORDEN_INCOME_STATEMENT),
        "balance_sheet": (getattr(ticker, "balance_sheet", None), _ORDEN_BALANCE_SHEET),
        "cashflow": (getattr(ticker, "cashflow", None), _ORDEN_CASHFLOW),
    }
    salida = {}
    for clave, (df, orden) in fuentes.items():
        if df is None or df.empty:
            salida[clave] = {"periodos": [], "filas": []}
            continue
        cols = list(df.columns[:4])
        periodos = [str(c.date()) if hasattr(c, "date") else str(c) for c in cols]
        crudo = {}
        for concepto in df.index:
            valores = []
            for col in cols:
                v = df.loc[concepto, col]
                if v is None:
                    valores.append(None)
                    continue
                try:
                    vf = float(v)
                    valores.append(None if math.isnan(vf) else vf)
                except (TypeError, ValueError):
                    valores.append(None)
            if any(v is not None for v in valores):
                crudo[str(concepto)] = valores
        filas = _ordenar_y_traducir_filas(crudo, orden)
        salida[clave] = {"periodos": periodos, "filas": filas}
    return salida


def _texto_datos_para_prompt(datos):
    """Genera el bloque de datos financieros para inyectar en prompts."""
    moneda = datos.get("moneda") or ""
    etiqueta_moneda = f" (moneda de reporting: {moneda})" if moneda else ""
    texto = f"Empresa: {datos['nombre']} ({datos['ticker']}){etiqueta_moneda}\n\n"
    for p in datos["periodos"]:
        texto += (
            f"Periodo: {p['periodo']}\n"
            f"  Ingresos: {p['ingresos']:,.0f}\n"
            f"  Coste de ventas: {p['coste_ventas']:,.0f}\n"
            f"  Margen bruto: {p['margen_bruto']:,.0f} ({p['pct_margen_bruto']}%)\n"
            f"  Gastos operativos: {p['gastos_operativos']:,.0f} ({p['pct_gastos_operativos']}%)\n"
            f"    - SG&A: {p.get('sga', 0):,.0f} ({p.get('pct_sga', 0)}%)\n"
            f"    - I+D: {p.get('rd', 0):,.0f} ({p.get('pct_rd', 0)}%)\n"
            f"  EBITDA: {p['ebitda']:,.0f} ({p['pct_ebitda']}%)\n"
            f"  D&A (amortizaciones): {p.get('da', 0):,.0f} ({p.get('pct_da', 0)}%)\n"
            f"  EBIT (resultado de explotación): {p.get('ebit', 0):,.0f} ({p.get('pct_ebit', 0)}%)\n"
            f"  Resultado financiero neto: {p.get('resultado_financiero_neto', 0):,.0f}"
            f" (ingresos fin.: {p.get('ingresos_financieros', 0):,.0f}, gastos fin.: {p.get('gastos_financieros', 0):,.0f})\n"
            f"  Resultado antes de impuestos: {p.get('resultado_antes_impuestos', 0):,.0f} ({p.get('pct_rai', 0)}%)\n"
            f"  Impuesto sobre beneficios: {p.get('impuestos', 0):,.0f}"
            f" (tasa efectiva: {p.get('tasa_impositiva', 0)}%)\n"
            f"  Beneficio neto: {p['beneficio_neto']:,.0f} ({p['pct_beneficio_neto']}%)\n"
            f"  BPA básico: {p.get('bpa_basico', 0)} | BPA diluido: {p.get('bpa_diluido', 0)}\n"
        )

    estados = datos.get("estados") or {}
    nombres = {
        "income_statement": "Estado de Ingresos (income statement)",
        "balance_sheet": "Balance General (balance sheet)",
        "cashflow": "Flujo de Caja (cashflow)",
    }
    for clave, titulo in nombres.items():
        bloque = estados.get(clave) or {}
        filas = bloque.get("filas") or []
        periodos = bloque.get("periodos") or []
        if not filas or not periodos:
            continue
        texto += f"\n--- {titulo} (datos brutos de Yahoo Finance) ---\n"
        texto += "Concepto | " + " | ".join(periodos) + "\n"
        for fila in filas:
            valores_txt = []
            for v in fila["valores"]:
                if v is None:
                    valores_txt.append("n/d")
                elif abs(v) >= 1:
                    valores_txt.append(f"{v:,.0f}")
                else:
                    valores_txt.append(f"{v:.4f}")
            texto += f"{fila['concepto']} | " + " | ".join(valores_txt) + "\n"
    return texto


# Bloque compartido con el ALCANCE del documento. Fija la perspectiva
# (memoria explicativa de la PyG para accionistas) y veta contenido de tesis
# de inversión.
_IDIOMA_SALIDA = """IDIOMA DE SALIDA (no negociable):
- Toda tu respuesta debe estar redactada ÍNTEGRAMENTE en ESPAÑOL DE
  ESPAÑA (castellano). Esto vale aunque los documentos fuente, las
  páginas web crawleadas, las búsquedas web o los datos de Yahoo Finance
  estén en inglés u otro idioma: tu trabajo es traducir y redactar en
  castellano.
- Nombres propios (de productos, segmentos, ejecutivos, etc.) se dejan
  como en el original. El resto del texto SIEMPRE en español.
- Cifras en formato europeo: separador de miles ".", decimales ",".
"""


_ALCANCE_MEMORIA = _IDIOMA_SALIDA + """
ALCANCE Y PÚBLICO DEL DOCUMENTO (fundamental, no te desvíes):
- Eres un analista financiero que redacta la NOTA EXPLICATIVA de la cuenta
  de Pérdidas y Ganancias (PyG) que forma parte de las cuentas anuales que
  la compañía publica para sus accionistas.
- El lector es un accionista que quiere entender cómo ha ido la compañía
  en los ejercicios presentados y qué cabe esperar cualitativamente en los
  próximos ejercicios (drivers de negocio, tendencias, riesgos operativos).
- ESTO NO ES UNA TESIS DE INVERSIÓN. Está PROHIBIDO incluir:
  · Recomendaciones de compra, venta o mantenimiento.
  · Objetivos de precio o rangos de valoración.
  · Múltiplos de mercado (P/E, EV/EBITDA…), DCF, comparables cotizados.
  · Análisis técnico, rating, price target ni opinión bursátil.
- SÍ debes incluir: evolución interanual de ingresos, márgenes y resultado;
  drivers cualitativos que explican la variación; perspectivas cualitativas
  sobre el comportamiento del negocio; riesgos y fortalezas operativas."""


# Reglas de formato compartidas entre generación inicial y chat.
_REGLAS_FORMATO_MEMORIA = """Reglas de formato OBLIGATORIAS (bajo ningún concepto las infrinjas):
- PROHIBIDO usar tablas Markdown: no escribas NUNCA los caracteres `|`, `---` o `:---:`.
- En lugar de tablas, usa listas con guion `-` y negritas para las etiquetas, por ejemplo:
  `- **FY2024:** ingresos de 60.922 M USD (+125,8% interanual).`
- NO uses bloques de código ni acentos graves triples.
- PROHIBIDO incluir gráficos, charts, dashboards, diagramas, esquemas visuales,
  ASCII art o cualquier representación visual de datos. Tampoco uses frases del
  tipo "ver gráfico", "como muestra el dashboard", "véase la figura", "según el
  panel". La nota es ÚNICAMENTE texto en prosa profesional: todo análisis
  cuantitativo debe expresarse con cifras dentro del párrafo o en listas con guion.
- Estructura el contenido con encabezados Markdown `## Sección` y `### Subsección`.
- Usa párrafos en prosa profesional; resalta términos clave con `**negrita**` (uno o dos por párrafo).
- Cifras siempre con separadores de miles y unidades (millones / %).
- Asegúrate de cerrar todas las secciones de forma natural. Si NO hay un enfoque
  estricto definido por el usuario, cierra con una sección "## Conclusión". Si
  hay un enfoque estricto, NO añadas conclusión genérica ni secciones extra:
  el cierre debe ser una o dos frases finales sobre el enfoque pedido y nada más."""


_TIPOS_INFORME = {
    "nota_memoria": (
        "NOTA DE MEMORIA contable: documento formal que acompaña a las cuentas "
        "anuales para los accionistas, lenguaje técnico-contable pero accesible, "
        "evita opiniones de inversión."
    ),
    "consejo": (
        "INFORME AL CONSEJO de Administración: tono ejecutivo, foco en decisiones "
        "y palancas de gestión, destaca riesgos y oportunidades; estructura tipo "
        "executive summary + análisis + recomendaciones implícitas (no inversión)."
    ),
    "interno": (
        "INFORME INTERNO de management: orientado al equipo financiero, tono "
        "operativo y directo, sin perífrasis; puede entrar en detalle de variaciones "
        "y métricas operativas."
    ),
    "accionista": (
        "EXPLICACIÓN AL ACCIONISTA minorista: lenguaje claro y didáctico, evita "
        "jerga contable salvo definiéndola, foco en ‘qué significa esto para mí’ "
        "sin convertirse en recomendación de inversión."
    ),
}

_EXTENSIONES = {
    "breve": ("aproximadamente 400-500 palabras", 1800),
    "estandar": ("aproximadamente 800-1000 palabras", 4000),
    "extensa": ("aproximadamente 1500-2000 palabras", 6500),
}


def _bloque_configuracion_informe(tipo_informe, enfoque, extension):
    partes = []
    if tipo_informe and tipo_informe in _TIPOS_INFORME:
        partes.append(f"TIPO DE INFORME REQUERIDO: {_TIPOS_INFORME[tipo_informe]}")
    if enfoque and enfoque.strip():
        partes.append(
            "ENFOQUE ESTRICTO DEL INFORME (CRÍTICO, no lo amplíes):\n"
            f"{enfoque.strip()}\n\n"
            "REGLAS DE ALCANCE — son OBLIGATORIAS y prevalecen sobre cualquier\n"
            "convención de estructura habitual de notas de memoria o informes:\n"
            "- El documento debe limitarse EXCLUSIVAMENTE al enfoque indicado arriba.\n"
            "- NO añadas secciones como 'Perspectivas cualitativas', 'Riesgos',\n"
            "  'Resumen ejecutivo', 'Evolución general del negocio', 'Contexto sectorial',\n"
            "  'Conclusión', 'Recomendaciones' u otras secciones genéricas, salvo que\n"
            "  el propio enfoque las pida.\n"
            "- NO traigas magnitudes financieras ajenas al enfoque (p. ej. si el enfoque\n"
            "  es BPA, no hables de margen bruto, deuda, caja ni de operaciones que no\n"
            "  afecten directamente al BPA), salvo cuando sean estrictamente necesarias\n"
            "  para explicar el enfoque, y siempre en una sola frase de contexto.\n"
            "- El cierre del documento es una o dos frases finales sobre el enfoque\n"
            "  pedido; NO abras nuevos temas en el cierre.\n"
            "- Si la información disponible sobre el enfoque es escasa, redacta un\n"
            "  documento más breve antes que rellenarlo con apartados fuera de alcance."
        )
    if extension and extension in _EXTENSIONES:
        descripcion, _ = _EXTENSIONES[extension]
        partes.append(
            f"EXTENSIÓN OBJETIVO: {descripcion}. Si el enfoque no da para esa "
            "extensión, prioriza la regla de alcance sobre la de extensión y "
            "entrega un documento más corto."
        )
    if not partes:
        return ""
    return "\n\n" + "\n\n".join(partes) + "\n"


def generar_nota_memoria(datos, modelo, instrucciones_usuario=None,
                          permitir_busqueda=False,
                          tipo_informe=None, enfoque=None, extension=None):
    """Genera el informe narrativo a partir de los estados financieros.

    - `instrucciones_usuario`: texto libre que el usuario añade para orientar
      el tono, las secciones o el foco del informe.
    - `permitir_busqueda`: si es True, la IA puede consultar noticias recientes
      del sector en internet y citarlas en una sección final.
    - `tipo_informe`: clave de `_TIPOS_INFORME` que ajusta el registro y la
      audiencia objetivo del documento.
    - `enfoque`: texto libre que describe en qué parte de los estados se debe
      concentrar el análisis (puede mezclar selecciones predefinidas y texto
      libre del usuario).
    - `extension`: clave de `_EXTENSIONES` (breve / estandar / extensa).
    """
    tabla_texto = _texto_datos_para_prompt(datos)

    bloque_config = _bloque_configuracion_informe(tipo_informe, enfoque, extension)

    bloque_instrucciones = ""
    if instrucciones_usuario and instrucciones_usuario.strip():
        bloque_instrucciones = (
            "\n\nIndicaciones específicas del usuario (tienen PRIORIDAD sobre las "
            "decisiones por defecto, siempre que no contradigan el alcance ni las "
            "reglas de formato):\n"
            f"{instrucciones_usuario.strip()}\n"
        )

    bloque_busqueda = ""
    if permitir_busqueda:
        bloque_busqueda = (
            "\nCONTEXTO EXTERNO: tienes disponible una herramienta de búsqueda web. "
            "Úsala con criterio para localizar noticias relevantes de los últimos 12 "
            "meses sobre la compañía o su sector que ayuden a explicar la evolución "
            "del negocio. Incorpóralas en el cuerpo del informe como **hechos** "
            "(no como opinión), y asegúrate de que el análisis financiero siga "
            "siendo el centro del documento.\n"
        )

    max_tokens = _EXTENSIONES.get(extension or "", (None, 4000))[1]

    prompt = f"""{_ALCANCE_MEMORIA}

{_REGLAS_FORMATO_MEMORIA}{bloque_config}{bloque_instrucciones}{bloque_busqueda}
Datos financieros sobre los que elaborar el informe:
{tabla_texto}"""

    log_inf = _logging.getLogger("dfin.informe")
    import time as _t
    _t0 = _t.time()
    log_inf.info(
        "Generando informe: ticker=%s tipo=%s extension=%s modelo=%s busqueda=%s",
        (datos or {}).get("ticker", "?"), tipo_informe, extension, modelo, permitir_busqueda,
    )
    try:
        texto, citas = llamar_ia_con_reintentos(
            prompt, max_tokens=max_tokens, modelo=modelo,
            permitir_busqueda=permitir_busqueda, modulo="informe.generar",
        )
    except Exception as e:
        log_inf.exception("Fallo generando informe: %s", e)
        raise
    memoria = _limpiar_respuesta_ia(texto)
    log_inf.info(
        "Informe generado: %d palabras, lat=%.2fs",
        len((memoria or "").split()), _t.time() - _t0,
    )
    return _append_fuentes_consultadas(memoria, citas)


_RE_BLOQUE_RESPUESTA = re.compile(r"\[RESPUESTA\]\s*\n(.+?)(?=\n\[MEMORIA\]|\Z)", re.DOTALL)
_RE_BLOQUE_MEMORIA = re.compile(r"\[MEMORIA\]\s*\n(.+)", re.DOTALL)


def _parsear_respuesta_chat(texto_crudo):
    """Separa la respuesta conversacional y la memoria actualizada."""
    if not texto_crudo:
        return "", None
    m_mem = _RE_BLOQUE_MEMORIA.search(texto_crudo)
    memoria_nueva = None
    if m_mem:
        memoria_nueva = _limpiar_respuesta_ia(m_mem.group(1).strip())
        texto_restante = texto_crudo[: m_mem.start()]
    else:
        texto_restante = texto_crudo

    m_resp = _RE_BLOQUE_RESPUESTA.search(texto_restante)
    if m_resp:
        respuesta = m_resp.group(1).strip()
    else:
        # Sin etiquetas: si no hay memoria nueva lo tratamos todo como chat
        respuesta = texto_restante.strip()
    # Truncamos la respuesta conversacional a algo razonable
    if len(respuesta) > 1200:
        respuesta = respuesta[:1200].rsplit(".", 1)[0] + "…"
    return respuesta, memoria_nueva


def refinar_memoria_con_chat(datos, memoria_actual, historial, mensaje_usuario,
                              instrucciones_iniciales, modelo,
                              permitir_busqueda=False):
    """Ejecuta un turno de chat para refinar la memoria.

    Devuelve `(respuesta_chat, memoria_nueva_o_None, citas)`.
    """
    tabla_texto = _texto_datos_para_prompt(datos)

    historial_txt = ""
    for turno in historial:
        rol = "Usuario" if turno.get("role") == "user" else "Asistente"
        historial_txt += f"\n{rol}: {turno.get('content', '').strip()}"

    instrucciones_bloque = ""
    if instrucciones_iniciales and instrucciones_iniciales.strip():
        instrucciones_bloque = (
            "\nInstrucciones iniciales del usuario (al generar la memoria por primera vez):\n"
            f"{instrucciones_iniciales.strip()}\n"
        )

    bloque_busqueda = ""
    if permitir_busqueda:
        bloque_busqueda = (
            "\nEn este turno el usuario te permite consultar noticias recientes en "
            "internet. Úsalo si aporta a la memoria (p. ej. noticias del sector de "
            "los últimos 12 meses relevantes para explicar la evolución).\n"
        )

    prompt = f"""{_ALCANCE_MEMORIA}

Colaboras con el usuario para refinar la NOTA EXPLICATIVA de la PyG ya
generada. El usuario te pide ajustes, ampliaciones o cambios de enfoque;
aplica esos cambios CONSERVANDO el alcance descrito arriba.

{_REGLAS_FORMATO_MEMORIA}
{bloque_busqueda}
Datos financieros de referencia:
{tabla_texto}
{instrucciones_bloque}
MEMORIA ACTUAL:
---
{memoria_actual.strip()}
---
{historial_txt}

Nueva petición del usuario:
{mensaje_usuario.strip()}

RESPONDE ESTRICTAMENTE con este formato exacto (sin texto adicional fuera de las etiquetas):

[RESPUESTA]
(1 o 2 frases en español explicando qué cambios has aplicado a la memoria.)

[MEMORIA]
(la MEMORIA COMPLETA ACTUALIZADA en markdown, respetando las reglas de formato.
Si el usuario no pide cambios en la memoria, repite la memoria actual tal cual.
NO añadas una sección de fuentes / enlaces al final: el informe debe terminar
en la conclusión narrativa, sin listado de URLs ni "Fuentes consultadas".)"""

    texto, citas = llamar_ia_con_reintentos(
        prompt, max_tokens=4500, modelo=modelo,
        permitir_busqueda=permitir_busqueda, modulo="informe.chat",
    )
    respuesta, memoria_nueva = _parsear_respuesta_chat(texto)
    if not respuesta:
        respuesta = "Memoria actualizada."
    return respuesta, memoria_nueva, citas


def generar_analisis_comparativo(datos_empresas, modelo):
    """Genera un análisis comparativo de hasta 3 empresas con el modelo elegido."""
    texto = ""
    for datos in datos_empresas:
        texto += f"\n{'='*50}\nEmpresa: {datos['nombre']} ({datos['ticker']})\n"
        for p in datos["periodos"][:1]:  # Último periodo para comparar
            texto += f"""Periodo más reciente: {p['periodo']}
  Ingresos: {p['ingresos']:,.0f}
  Coste de ventas: {p['coste_ventas']:,.0f}
  Margen bruto: {p['margen_bruto']:,.0f} ({p['pct_margen_bruto']}%)
  Gastos operativos: {p['gastos_operativos']:,.0f} ({p['pct_gastos_operativos']}%)
  EBITDA: {p['ebitda']:,.0f} ({p['pct_ebitda']}%)
  Beneficio neto: {p['beneficio_neto']:,.0f} ({p['pct_beneficio_neto']}%)
"""

    prompt = f"""Eres un analista financiero experto. Genera un análisis comparativo detallado
en español de las siguientes empresas. Compara sus métricas financieras, identifica
cuál tiene mejor rendimiento en cada categoría, analiza las diferencias en márgenes
y rentabilidad, y ofrece una conclusión sobre cuál presenta mejor salud financiera.

Reglas de formato OBLIGATORIAS (bajo ningún concepto las infrinjas):
- PROHIBIDO usar tablas Markdown: no escribas NUNCA los caracteres `|`, `---` o `:---:`.
- En lugar de tablas, usa listas con guion `-` y negritas para las etiquetas, por ejemplo:
  `- **Margen bruto:** Empresa A 45,2% vs Empresa B 38,1%.`
- NO uses bloques de código ni acentos graves triples.
- Estructura el contenido con encabezados Markdown `## Sección` y `### Subsección`.
- Usa párrafos en prosa profesional; resalta términos clave con `**negrita**` (uno o dos por párrafo).
- Cifras siempre con separadores de miles y unidades (millones / %).
- Asegúrate de cerrar todas las secciones: termina con una sección final de "## Conclusión".

Datos financieros comparativos:
{texto}"""

    texto, _citas = llamar_ia_con_reintentos(
        prompt, max_tokens=5000, modelo=modelo, modulo="comparador",
    )
    return _limpiar_respuesta_ia(texto)


_RE_INLINE = re.compile(r"(\*\*[^*]+\*\*|\*[^*]+\*|`[^`]+`)")


def _añadir_runs_con_formato(paragraph, texto):
    """Añade runs al párrafo aplicando **negrita**, *cursiva* y `código`."""
    for parte in _RE_INLINE.split(texto):
        if not parte:
            continue
        if parte.startswith("**") and parte.endswith("**") and len(parte) > 4:
            run = paragraph.add_run(parte[2:-2])
            run.bold = True
        elif parte.startswith("*") and parte.endswith("*") and len(parte) > 2:
            run = paragraph.add_run(parte[1:-1])
            run.italic = True
        elif parte.startswith("`") and parte.endswith("`") and len(parte) > 2:
            run = paragraph.add_run(parte[1:-1])
            run.font.name = "Consolas"
        else:
            paragraph.add_run(parte)


# ---------------------------------------------------------------------------
# Segmentación de la nota y asignación de gráficos por sección.
# Los documentos Word/PDF (y la vista web) intercalan los gráficos después de
# la sección ## cuyos títulos contengan determinadas palabras clave.
# ---------------------------------------------------------------------------

# Paleta corporativa Deloitte (matplotlib)
_MPL_GREEN = "#86BC25"
_MPL_GREEN_DARK = "#43B02A"
_MPL_BLACK = "#000000"
_MPL_GRAY = "#53565A"
_MPL_ORANGE = "#ED8B00"

_CHART_KEYWORDS = {
    "ingresos": ("ingresos", "facturación", "revenue", "ventas", "volumen de negocio", "cifra de negocio"),
    "margenes": ("margen", "márgenes", "rentabilidad", "ebitda", "beneficio"),
    "estructura": ("coste", "costes", "estructura", "gasto"),
    "metricas": ("métrica", "ratios", "clave", "kpi", "resumen", "magnitudes", "indicadores"),
}

_RE_H2 = re.compile(r"^\s*##\s+(.*?)\s*$")


def _segmentar_memoria(texto):
    """Divide la nota de memoria en secciones por encabezados `## `.

    Devuelve una lista de dicts `{title, body}`. Si el texto contiene
    contenido previo al primer `##`, ese bloque se agrupa como preámbulo
    sin título.
    """
    if not texto:
        return []

    lineas = texto.replace("\r\n", "\n").split("\n")
    secciones = []
    preambulo = []
    actual_title = None
    actual_body = []

    def _cerrar():
        nonlocal actual_title, actual_body
        if actual_title is not None:
            secciones.append({
                "title": actual_title,
                "body": "\n".join(actual_body).strip(),
            })
        actual_title = None
        actual_body = []

    for linea in lineas:
        m = _RE_H2.match(linea)
        if m:
            _cerrar()
            actual_title = m.group(1).strip(" *")
            actual_body = []
        else:
            if actual_title is None:
                preambulo.append(linea)
            else:
                actual_body.append(linea)
    _cerrar()

    resultado = []
    preambulo_txt = "\n".join(preambulo).strip()
    if preambulo_txt:
        resultado.append({"title": None, "body": preambulo_txt})
    resultado.extend(secciones)
    return resultado


def _asignar_graficos_a_secciones(secciones, graficos_disponibles):
    """Asocia cada gráfico a la sección cuyo título encaja mejor por keywords.

    Se puntúa cada sección por número de coincidencias de palabras clave y
    se asigna el gráfico a la de mayor score. De este modo "Métricas clave"
    gana a "Resumen ejecutivo" para el gráfico de métricas porque acumula
    más palabras clave específicas.
    """
    asignaciones = {i: [] for i in range(len(secciones))}

    for key in graficos_disponibles:
        palabras = _CHART_KEYWORDS.get(key, ())
        mejor_idx = None
        mejor_score = 0
        for i, sec in enumerate(secciones):
            titulo = (sec.get("title") or "").lower()
            if not titulo:
                continue
            score = sum(1 for pal in palabras if pal in titulo)
            if score > mejor_score:
                mejor_score = score
                mejor_idx = i
        if mejor_idx is not None:
            asignaciones[mejor_idx].append(key)

    resultado = [
        {**sec, "charts": asignaciones[i]}
        for i, sec in enumerate(secciones)
    ]
    asignados_total = {ch for lst in asignaciones.values() for ch in lst}
    pendientes = [k for k in graficos_disponibles if k not in asignados_total]
    return resultado, pendientes


def segmentar_y_asignar(nota):
    """Wrapper pensado para usarse desde las vistas y los exportadores."""
    secciones = _segmentar_memoria(nota)
    orden = ["ingresos", "margenes", "estructura", "metricas"]
    return _asignar_graficos_a_secciones(secciones, orden)


# ---------------------------------------------------------------------------
# Renderizado de gráficos a PNG para Word/PDF (matplotlib, paleta Deloitte).
# ---------------------------------------------------------------------------

def _formato_eje_cifra(v, _pos=None):
    abs_v = abs(v)
    if abs_v >= 1e9:
        return f"{v/1e9:,.1f}B"
    if abs_v >= 1e6:
        return f"{v/1e6:,.1f}M"
    if abs_v >= 1e3:
        return f"{v/1e3:,.0f}K"
    return f"{v:,.0f}"


def _figura_a_bytes(fig):
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    buf.seek(0)
    return buf


def _chart_png_ingresos(graficos):
    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    ax.bar(graficos["labels"], graficos["ingresos"], color=_MPL_GREEN, edgecolor=_MPL_GREEN_DARK)
    moneda = graficos.get("moneda", "")
    titulo = "Evolución de ingresos" + (f" ({moneda})" if moneda else "")
    ax.set_title(titulo, fontsize=11, fontweight="bold", loc="left", color=_MPL_BLACK)
    ax.yaxis.set_major_formatter(FuncFormatter(_formato_eje_cifra))
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", color="#E4E4E2", linewidth=0.6)
    ax.set_axisbelow(True)
    return _figura_a_bytes(fig)


def _chart_png_margenes(graficos):
    fig, ax = plt.subplots(figsize=(6.4, 3.6))
    labels = graficos["labels"]
    ax.plot(labels, graficos["margenes"]["margen_bruto"], marker="o", color=_MPL_GREEN_DARK, label="Margen bruto (%)")
    ax.plot(labels, graficos["margenes"]["ebitda"], marker="o", color=_MPL_BLACK, label="EBITDA (%)")
    ax.plot(labels, graficos["margenes"]["neto"], marker="o", color=_MPL_ORANGE, label="Margen neto (%)")
    ax.set_title("Evolución de márgenes", fontsize=11, fontweight="bold", loc="left", color=_MPL_BLACK)
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _=None: f"{v:.0f}%"))
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="y", color="#E4E4E2", linewidth=0.6)
    ax.set_axisbelow(True)
    ax.legend(loc="lower center", bbox_to_anchor=(0.5, -0.22), ncol=3, frameon=False, fontsize=9)
    return _figura_a_bytes(fig)


def _chart_png_estructura(graficos):
    fig, ax = plt.subplots(figsize=(6.4, 3.8))
    etiquetas = graficos["estructura_costes"]["labels"]
    valores = [max(v, 0) for v in graficos["estructura_costes"]["values"]]
    colores = [_MPL_BLACK, _MPL_GRAY, _MPL_ORANGE, _MPL_GREEN]
    if sum(valores) <= 0:
        valores = [1] * len(etiquetas)
    wedges, _texts, autotexts = ax.pie(
        valores, labels=None, colors=colores, startangle=90,
        autopct=lambda p: f"{p:.1f}%", pctdistance=0.78,
        wedgeprops=dict(width=0.45, edgecolor="white", linewidth=2),
    )
    for t in autotexts:
        t.set_color("white")
        t.set_fontsize(9)
    moneda = graficos.get("moneda", "")
    sufijo_moneda = f" — {moneda}" if moneda else ""
    ax.set_title(
        f"Estructura de costes — {graficos['estructura_costes']['periodo']}{sufijo_moneda}",
        fontsize=11, fontweight="bold", loc="left", color=_MPL_BLACK,
    )
    ax.legend(wedges, etiquetas, loc="center left", bbox_to_anchor=(1.0, 0.5), frameon=False, fontsize=8.5)
    return _figura_a_bytes(fig)


def _chart_png_metricas(graficos):
    fig, ax = plt.subplots(figsize=(6.4, 3.2))
    labels = graficos["metricas_clave"]["labels"]
    valores = graficos["metricas_clave"]["values"]
    colores = [_MPL_BLACK, _MPL_GREEN_DARK, _MPL_GREEN, _MPL_ORANGE][: len(labels)]
    bars = ax.barh(labels, valores, color=colores, edgecolor="white")
    ax.invert_yaxis()
    moneda = graficos.get("moneda", "")
    sufijo_moneda = f" — {moneda}" if moneda else ""
    ax.set_title(
        f"Métricas clave — {graficos['metricas_clave']['periodo']}{sufijo_moneda}",
        fontsize=11, fontweight="bold", loc="left", color=_MPL_BLACK,
    )
    ax.xaxis.set_major_formatter(FuncFormatter(_formato_eje_cifra))
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.grid(axis="x", color="#E4E4E2", linewidth=0.6)
    ax.set_axisbelow(True)
    for bar, v in zip(bars, valores):
        ax.text(bar.get_width(), bar.get_y() + bar.get_height()/2,
                "  " + _formato_eje_cifra(v), va="center", fontsize=9, color=_MPL_BLACK)
    return _figura_a_bytes(fig)


_CHART_RENDERERS = {
    "ingresos": _chart_png_ingresos,
    "margenes": _chart_png_margenes,
    "estructura": _chart_png_estructura,
    "metricas": _chart_png_metricas,
}

_CHART_TITULOS = {
    "ingresos": "Evolución de ingresos",
    "margenes": "Evolución de márgenes",
    "estructura": "Estructura de costes",
    "metricas": "Métricas clave del último ejercicio",
}


def añadir_markdown_a_docx(doc, texto):
    """Convierte texto Markdown ligero a párrafos Word con encabezados y listas.

    Soporta encabezados `#`/`##`/`###`, listas con `-`/`*`/numeradas, y
    formato inline `**negrita**`, `*cursiva*` y `` `código` ``. Las filas de
    tablas Markdown se transforman en líneas legibles separadas por ` · `.
    """
    if not texto:
        return

    lineas = texto.replace("\r\n", "\n").split("\n")
    for linea in lineas:
        stripped = linea.strip()
        if not stripped:
            continue
        # Filas separadoras de tabla Markdown: |---|---|
        if _RE_TABLA_SEP_MD.match(stripped):
            continue
        # Filas de tabla Markdown: convertir a "celda1 · celda2 · celda3"
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            celdas = [c.strip() for c in stripped.strip("|").split("|")]
            celdas = [c for c in celdas if c]
            if celdas:
                p = doc.add_paragraph()
                _añadir_runs_con_formato(p, " · ".join(celdas))
            continue
        # Encabezados
        if stripped.startswith("### "):
            doc.add_heading(stripped[4:].strip(" *"), level=3)
            continue
        if stripped.startswith("## "):
            doc.add_heading(stripped[3:].strip(" *"), level=2)
            continue
        if stripped.startswith("# "):
            doc.add_heading(stripped[2:].strip(" *"), level=1)
            continue
        # Listas con viñetas
        m = re.match(r"^[-*]\s+(.*)", stripped)
        if m:
            p = doc.add_paragraph(style="List Bullet")
            _añadir_runs_con_formato(p, m.group(1))
            continue
        # Listas numeradas
        m = re.match(r"^\d+\.\s+(.*)", stripped)
        if m:
            p = doc.add_paragraph(style="List Number")
            _añadir_runs_con_formato(p, m.group(1))
            continue
        # Párrafo normal
        p = doc.add_paragraph()
        _añadir_runs_con_formato(p, stripped)


def _añadir_tabla_datos_word(doc, datos, escala):
    """Añade la tabla de datos con anchuras fijas para que no se corte."""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    headers = ["Métrica"] + [p["periodo"] for p in datos["periodos"]]
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Light Grid Accent 1"
    table.autofit = False
    # Layout fijo: fuerza al word a respetar los anchos de columna.
    tblPr = table._tbl.tblPr
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tblPr.append(layout)

    ancho_metrica = Inches(1.8)
    n_periodos = max(len(datos["periodos"]), 1)
    ancho_periodo = Inches((6.3 - 1.8) / n_periodos)

    for i, header in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = header
        cell.width = ancho_metrica if i == 0 else ancho_periodo
        for paragraph in cell.paragraphs:
            for run in paragraph.runs:
                run.font.bold = True
                run.font.size = Pt(9.5)

    metricas = [
        ("Ingresos", "ingresos", None),
        ("Coste de ventas", "coste_ventas", None),
        ("Margen bruto", "margen_bruto", "pct_margen_bruto"),
        ("Gastos operativos", "gastos_operativos", "pct_gastos_operativos"),
        ("EBITDA", "ebitda", "pct_ebitda"),
        ("Beneficio neto", "beneficio_neto", "pct_beneficio_neto"),
    ]
    for nombre_metrica, key, pct_key in metricas:
        row = table.add_row()
        row.cells[0].text = nombre_metrica
        row.cells[0].width = ancho_metrica
        for i, p in enumerate(datos["periodos"]):
            valor = formatear_importe_escalado(p[key], escala)
            if pct_key:
                valor += f" ({formatear_pct_es(p[pct_key])})"
            row.cells[i + 1].text = valor
            row.cells[i + 1].width = ancho_periodo
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(9.5)


def _añadir_seccion_markdown_docx(doc, texto):
    """Añade a Word un bloque de Markdown *sin* encabezado (el body de una sección)."""
    if not texto:
        return
    lineas = texto.replace("\r\n", "\n").split("\n")
    for linea in lineas:
        stripped = linea.strip()
        if not stripped:
            continue
        if _RE_TABLA_SEP_MD.match(stripped):
            continue
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            celdas = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            if celdas:
                p = doc.add_paragraph()
                _añadir_runs_con_formato(p, " · ".join(celdas))
            continue
        if stripped.startswith("### "):
            doc.add_heading(stripped[4:].strip(" *"), level=3)
            continue
        if stripped.startswith("# "):
            doc.add_heading(stripped[2:].strip(" *"), level=2)
            continue
        m = re.match(r"^[-*]\s+(.*)", stripped)
        if m:
            p = doc.add_paragraph(style="List Bullet")
            _añadir_runs_con_formato(p, m.group(1))
            continue
        m = re.match(r"^\d+\.\s+(.*)", stripped)
        if m:
            p = doc.add_paragraph(style="List Number")
            _añadir_runs_con_formato(p, m.group(1))
            continue
        p = doc.add_paragraph()
        _añadir_runs_con_formato(p, stripped)


def _insertar_grafico_docx(doc, chart_key, graficos):
    renderer = _CHART_RENDERERS.get(chart_key)
    if renderer is None:
        return
    buf = renderer(graficos)
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run()
    run.add_picture(buf, width=Inches(5.8))


def crear_documento_word(datos, nota):
    """Crea un documento Word con los datos financieros, gráficos y memoria."""
    doc = Document()

    style = doc.styles["Normal"]
    font = style.font
    font.name = "Calibri"
    font.size = Pt(11)

    # Márgenes algo más estrechos para tablas anchas
    for section in doc.sections:
        section.left_margin = Inches(0.9)
        section.right_margin = Inches(0.9)
        section.top_margin = Inches(0.9)
        section.bottom_margin = Inches(0.9)

    titulo = doc.add_heading(f"Informe Financiero — {datos['nombre']}", level=0)
    titulo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in titulo.runs:
        run.font.color.rgb = RGBColor(0x43, 0xB0, 0x2A)

    escala = determinar_escala_tabla(datos)
    moneda = datos.get("moneda") or ""
    subtitulo = doc.add_paragraph()
    run = subtitulo.add_run(f"Ticker: {datos['ticker']}")
    run.font.bold = True
    if moneda:
        subtitulo.add_run(f"  ·  Moneda de reporting: {moneda}")
    doc.add_paragraph("")

    doc.add_heading("Datos Financieros", level=1)
    etiqueta = etiqueta_unidad(escala, moneda)
    if etiqueta:
        p = doc.add_paragraph()
        r = p.add_run(etiqueta)
        r.italic = True
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x53, 0x56, 0x5A)
    _añadir_tabla_datos_word(doc, datos, escala)
    doc.add_paragraph("")

    doc.add_heading("Nota de Memoria Explicativa", level=1)

    graficos = preparar_datos_graficos(datos)
    secciones_asignadas, pendientes = segmentar_y_asignar(nota)

    for sec in secciones_asignadas:
        if sec.get("title"):
            doc.add_heading(sec["title"], level=2)
        _añadir_seccion_markdown_docx(doc, sec["body"])
        for ch in sec.get("charts", []):
            _insertar_grafico_docx(doc, ch, graficos)

    if pendientes:
        doc.add_heading("Resumen visual", level=2)
        for ch in pendientes:
            _insertar_grafico_docx(doc, ch, graficos)

    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer


def crear_documento_comparativo(datos_empresas, analisis):
    """Crea un documento Word con el análisis comparativo."""
    doc = Document()

    style = doc.styles["Normal"]
    font = style.font
    font.name = "Calibri"
    font.size = Pt(11)

    for section in doc.sections:
        section.left_margin = Inches(0.9)
        section.right_margin = Inches(0.9)
        section.top_margin = Inches(0.9)
        section.bottom_margin = Inches(0.9)

    titulo = doc.add_heading("Informe Comparativo Financiero", level=0)
    titulo.alignment = WD_ALIGN_PARAGRAPH.CENTER
    for run in titulo.runs:
        run.font.color.rgb = RGBColor(0x43, 0xB0, 0x2A)

    empresas_nombres = ", ".join([d["nombre"] for d in datos_empresas])
    doc.add_paragraph(f"Empresas comparadas: {empresas_nombres}")

    # Escala y moneda para el comparativo: se elige la escala a partir del
    # máximo entre todas las empresas para que la tabla sea comparable.
    datos_combinados = {
        "periodos": [d["periodos"][0] for d in datos_empresas if d.get("periodos")]
    }
    escala = determinar_escala_tabla(datos_combinados)
    monedas = sorted({d.get("moneda", "") for d in datos_empresas if d.get("moneda")})
    moneda_display = ", ".join(monedas) if monedas else ""
    etiqueta = etiqueta_unidad(escala, moneda_display)
    if etiqueta:
        p = doc.add_paragraph()
        r = p.add_run(etiqueta)
        r.italic = True
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x53, 0x56, 0x5A)
        if len(monedas) > 1:
            warn = doc.add_paragraph()
            wr = warn.add_run(
                "Atención: las empresas comparadas reportan en monedas distintas; "
                "las cifras no se han convertido a una moneda única."
            )
            wr.italic = True
            wr.font.size = Pt(9)
            wr.font.color.rgb = RGBColor(0xED, 0x8B, 0x00)
    doc.add_paragraph("")

    doc.add_heading("Tabla Comparativa", level=1)

    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement

    headers = ["Métrica"] + [d["nombre"] for d in datos_empresas]
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Light Grid Accent 1"
    table.autofit = False
    tblPr = table._tbl.tblPr
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tblPr.append(layout)

    ancho_metrica = Inches(1.8)
    n_empresas = max(len(datos_empresas), 1)
    ancho_empresa = Inches((6.3 - 1.8) / n_empresas)

    for i, header in enumerate(headers):
        cell = table.rows[0].cells[i]
        cell.text = header
        cell.width = ancho_metrica if i == 0 else ancho_empresa
        for paragraph in cell.paragraphs:
            for run in paragraph.runs:
                run.font.bold = True
                run.font.size = Pt(9.5)

    metricas = [
        ("Ingresos", "ingresos", None),
        ("Coste de ventas", "coste_ventas", None),
        ("Margen bruto", "margen_bruto", "pct_margen_bruto"),
        ("Gastos operativos", "gastos_operativos", "pct_gastos_operativos"),
        ("EBITDA", "ebitda", "pct_ebitda"),
        ("Beneficio neto", "beneficio_neto", "pct_beneficio_neto"),
    ]

    for nombre_metrica, key, pct_key in metricas:
        row = table.add_row()
        row.cells[0].text = nombre_metrica
        row.cells[0].width = ancho_metrica
        for i, datos in enumerate(datos_empresas):
            p = datos["periodos"][0]  # Último periodo
            valor = formatear_importe_escalado(p[key], escala)
            if pct_key:
                valor += f" ({formatear_pct_es(p[pct_key])})"
            row.cells[i + 1].text = valor
            row.cells[i + 1].width = ancho_empresa
        for cell in row.cells:
            for paragraph in cell.paragraphs:
                for run in paragraph.runs:
                    run.font.size = Pt(9.5)

    doc.add_paragraph("")
    doc.add_heading("Análisis Comparativo", level=1)
    añadir_markdown_a_docx(doc, analisis)

    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer


def _md_inline_a_html(texto):
    """Convierte **negrita**, *cursiva* y `código` a tags reportlab/HTML seguros."""
    if not texto:
        return ""
    seguro = (
        texto.replace("&", "&amp;")
             .replace("<", "&lt;")
             .replace(">", "&gt;")
    )
    seguro = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", seguro)
    seguro = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"<i>\1</i>", seguro)
    seguro = re.sub(r"`([^`]+)`", r"<font face='Courier'>\1</font>", seguro)
    return seguro


def _markdown_a_flowables_pdf(texto, estilos):
    """Convierte texto Markdown ligero a una lista de flowables para ReportLab."""
    flow = []
    if not texto:
        return flow

    lineas = texto.replace("\r\n", "\n").split("\n")
    bullets = []

    def _volcar_bullets():
        if not bullets:
            return
        items = [
            ListItem(Paragraph(_md_inline_a_html(b), estilos["Body"]), leftIndent=10)
            for b in bullets
        ]
        flow.append(ListFlowable(items, bulletType="bullet", start="•",
                                 leftIndent=14, bulletFontSize=9))
        flow.append(Spacer(1, 4))
        bullets.clear()

    for linea in lineas:
        stripped = linea.strip()
        if not stripped:
            _volcar_bullets()
            flow.append(Spacer(1, 4))
            continue
        if _RE_TABLA_SEP_MD.match(stripped):
            continue
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            _volcar_bullets()
            celdas = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            if celdas:
                flow.append(Paragraph(_md_inline_a_html(" · ".join(celdas)), estilos["Body"]))
            continue
        if stripped.startswith("### "):
            _volcar_bullets()
            flow.append(Paragraph(_md_inline_a_html(stripped[4:].strip(" *")), estilos["H3"]))
            continue
        if stripped.startswith("## "):
            _volcar_bullets()
            flow.append(Paragraph(_md_inline_a_html(stripped[3:].strip(" *")), estilos["H2"]))
            continue
        if stripped.startswith("# "):
            _volcar_bullets()
            flow.append(Paragraph(_md_inline_a_html(stripped[2:].strip(" *")), estilos["H1"]))
            continue
        m = re.match(r"^[-*]\s+(.*)", stripped)
        if m:
            bullets.append(m.group(1))
            continue
        m = re.match(r"^\d+\.\s+(.*)", stripped)
        if m:
            bullets.append(m.group(1))
            continue
        _volcar_bullets()
        flow.append(Paragraph(_md_inline_a_html(stripped), estilos["Body"]))

    _volcar_bullets()
    return flow


DELOITTE_GREEN = colors.HexColor("#86BC25")
DELOITTE_GREEN_DARK = colors.HexColor("#43B02A")
DELOITTE_BLACK = colors.HexColor("#000000")
DELOITTE_GRAY_11 = colors.HexColor("#53565A")
DELOITTE_GRAY_BORDER = colors.HexColor("#D0D0CE")
DELOITTE_GRAY_BG = colors.HexColor("#F5F5F4")


def _estilos_pdf():
    base = getSampleStyleSheet()
    return {
        "Title": ParagraphStyle(
            "DFTitle", parent=base["Title"],
            fontName="Helvetica-Bold", fontSize=20, leading=24,
            textColor=DELOITTE_BLACK, alignment=TA_LEFT, spaceAfter=6,
        ),
        "Eyebrow": ParagraphStyle(
            "DFEyebrow", fontName="Helvetica-Bold", fontSize=8, leading=11,
            textColor=DELOITTE_GREEN_DARK, spaceAfter=2,
        ),
        "Subtitle": ParagraphStyle(
            "DFSub", fontName="Helvetica", fontSize=10, leading=14,
            textColor=DELOITTE_GRAY_11, spaceAfter=14,
        ),
        "H1": ParagraphStyle(
            "DFH1", fontName="Helvetica-Bold", fontSize=14, leading=18,
            textColor=DELOITTE_BLACK, spaceBefore=12, spaceAfter=6,
        ),
        "H2": ParagraphStyle(
            "DFH2", fontName="Helvetica-Bold", fontSize=12, leading=16,
            textColor=DELOITTE_BLACK, spaceBefore=10, spaceAfter=5,
        ),
        "H3": ParagraphStyle(
            "DFH3", fontName="Helvetica-Bold", fontSize=10.5, leading=14,
            textColor=DELOITTE_GRAY_11, spaceBefore=8, spaceAfter=3,
        ),
        "Body": ParagraphStyle(
            "DFBody", fontName="Helvetica", fontSize=9.5, leading=14,
            textColor=DELOITTE_BLACK, alignment=TA_JUSTIFY, spaceAfter=4,
        ),
    }


def _dibujar_branding_pdf(canvas, doc):
    canvas.saveState()
    # Barra lateral verde Deloitte
    canvas.setFillColor(DELOITTE_GREEN)
    canvas.rect(0, 0, 6, A4[1], stroke=0, fill=1)
    # Cabecera
    canvas.setFillColor(DELOITTE_BLACK)
    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(18 * mm, A4[1] - 12 * mm, "DFin AI")
    canvas.setFillColor(DELOITTE_GREEN_DARK)
    canvas.setFont("Helvetica-Bold", 10)
    canvas.drawString(18 * mm + 18, A4[1] - 12 * mm, "· Financial Intelligence")
    canvas.setStrokeColor(DELOITTE_GREEN)
    canvas.setLineWidth(1)
    canvas.line(18 * mm, A4[1] - 14 * mm, A4[0] - 18 * mm, A4[1] - 14 * mm)
    # Pie
    canvas.setFillColor(DELOITTE_GRAY_11)
    canvas.setFont("Helvetica", 8)
    canvas.drawString(18 * mm, 10 * mm, "DFin AI · Informe confidencial")
    canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Página {canvas.getPageNumber()}")
    canvas.restoreState()


def _construir_tabla_datos_pdf(datos, ancho_total, escala):
    """Construye la tabla de datos financieros para PDF ajustada al ancho dado."""
    headers = ["Métrica"] + [p["periodo"] for p in datos["periodos"]]
    filas_metricas = [
        ("Ingresos", "ingresos", None),
        ("Coste de ventas", "coste_ventas", None),
        ("Margen bruto", "margen_bruto", "pct_margen_bruto"),
        ("Gastos operativos", "gastos_operativos", "pct_gastos_operativos"),
        ("EBITDA", "ebitda", "pct_ebitda"),
        ("Beneficio neto", "beneficio_neto", "pct_beneficio_neto"),
    ]
    body_rows = []
    for nombre_metrica, key, pct_key in filas_metricas:
        fila = [nombre_metrica]
        for p in datos["periodos"]:
            valor = formatear_importe_escalado(p[key], escala)
            if pct_key:
                valor += f" ({formatear_pct_es(p[pct_key])})"
            fila.append(valor)
        body_rows.append(fila)

    # Anchuras fijas para evitar cortes en la tabla
    n_periodos = max(len(datos["periodos"]), 1)
    ancho_metrica = min(42 * mm, ancho_total * 0.28)
    ancho_periodo = (ancho_total - ancho_metrica) / n_periodos
    col_widths = [ancho_metrica] + [ancho_periodo] * n_periodos

    tabla = Table([headers] + body_rows, colWidths=col_widths, hAlign="LEFT", repeatRows=1)
    tabla.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), DELOITTE_BLACK),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 8.5),
        ("ALIGN", (1, 0), (-1, 0), "RIGHT"),
        ("LINEBELOW", (0, 0), (-1, 0), 1.5, DELOITTE_GREEN),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 7),
        ("TOPPADDING", (0, 0), (-1, 0), 7),
        ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
        ("FONTSIZE", (0, 1), (-1, -1), 8.5),
        ("ALIGN", (1, 1), (-1, -1), "RIGHT"),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, DELOITTE_GRAY_BORDER),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, DELOITTE_GRAY_BG]),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    return tabla


def _flowable_chart_pdf(chart_key, graficos, ancho_disponible):
    renderer = _CHART_RENDERERS.get(chart_key)
    if renderer is None:
        return []
    buf = renderer(graficos)
    img = RLImage(buf)
    # Escala manteniendo aspecto para ocupar como máximo el 90% del ancho.
    max_w = ancho_disponible * 0.92
    w, h = img.drawWidth, img.drawHeight
    escala = min(max_w / w, 1)
    img.drawWidth = w * escala
    img.drawHeight = h * escala
    return [Spacer(1, 6), img, Spacer(1, 10)]


def crear_documento_pdf(datos, nota):
    """Crea un PDF de la nota de memoria con branding DFin AI / paleta Deloitte."""
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=22 * mm, bottomMargin=18 * mm,
        title=f"Informe DFin AI — {datos['nombre']}",
        author="DFin AI",
    )
    ancho_disponible = A4[0] - 36 * mm
    estilos = _estilos_pdf()
    story = []

    escala = determinar_escala_tabla(datos)
    moneda = datos.get("moneda") or ""

    story.append(Paragraph("INFORME FINANCIERO · NOTA DE MEMORIA", estilos["Eyebrow"]))
    story.append(Paragraph(datos["nombre"], estilos["Title"]))
    sub = f"Ticker <b>{datos['ticker']}</b> &nbsp;·&nbsp; {len(datos['periodos'])} ejercicios analizados"
    if moneda:
        sub += f" &nbsp;·&nbsp; Moneda: <b>{moneda}</b>"
    story.append(Paragraph(sub, estilos["Subtitle"]))

    story.append(Paragraph("Datos financieros — serie histórica", estilos["H1"]))
    etiqueta = etiqueta_unidad(escala, moneda)
    if etiqueta:
        story.append(Paragraph(f"<i>{etiqueta}</i>", estilos["Body"]))
        story.append(Spacer(1, 4))
    story.append(_construir_tabla_datos_pdf(datos, ancho_disponible, escala))
    story.append(Spacer(1, 14))

    story.append(Paragraph("Nota de memoria explicativa", estilos["H1"]))

    graficos = preparar_datos_graficos(datos)
    secciones_asignadas, pendientes = segmentar_y_asignar(nota)

    for sec in secciones_asignadas:
        if sec.get("title"):
            story.append(Paragraph(_md_inline_a_html(sec["title"]), estilos["H2"]))
        story.extend(_markdown_a_flowables_pdf(sec["body"], estilos))
        for ch in sec.get("charts", []):
            story.extend(_flowable_chart_pdf(ch, graficos, ancho_disponible))

    if pendientes:
        story.append(Paragraph("Resumen visual", estilos["H2"]))
        for ch in pendientes:
            story.extend(_flowable_chart_pdf(ch, graficos, ancho_disponible))

    doc.build(story, onFirstPage=_dibujar_branding_pdf, onLaterPages=_dibujar_branding_pdf)
    buffer.seek(0)
    return buffer


def formatear_numero(valor):
    """Formatea números grandes en formato europeo (miles con `.`, decimales con `,`).

    Escala el número a la unidad más cómoda visualmente:
    - < 1.000        → entero o 2 decimales según haya parte decimal
    - < 1.000.000    → entero con separadores de miles
    - < mil millones → millones con 2 decimales y sufijo "M"
    - < 1 billón     → miles de millones con 2 decimales y sufijo "mil M"
    - resto          → billones con 2 decimales y sufijo "B" (1 B = 10^12)
    """
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    abs_v = abs(v)
    if abs_v >= 1e12:
        return _fmt_es(v / 1e12, 2) + " B"
    if abs_v >= 1e9:
        return _fmt_es(v / 1e9, 2) + " mil M"
    if abs_v >= 1e6:
        return _fmt_es(v / 1e6, 2) + " M"
    if abs_v >= 1000:
        return _fmt_es(v, 0)
    if abs_v == 0 or float(v).is_integer():
        return _fmt_es(v, 0)
    return _fmt_es(v, 2)


def _fmt_es(valor, decimales):
    """Aplica formato español: punto como separador de miles, coma como decimal."""
    s = f"{valor:,.{decimales}f}"
    return s.replace(",", "\x00").replace(".", ",").replace("\x00", ".")


def determinar_escala_tabla(datos):
    """Escoge una escala común para toda la tabla según la cifra máxima.

    Devuelve un dict con `divisor`, `sufijo` (unidad legible) y `decimales`.
    Usa la misma escala para todas las filas/columnas para garantizar que
    los importes caben en la tabla y son comparables entre sí.
    """
    vals = []
    for p in datos.get("periodos", []):
        for k in ("ingresos", "coste_ventas", "margen_bruto",
                  "gastos_operativos", "ebitda", "beneficio_neto"):
            v = p.get(k, 0) or 0
            vals.append(abs(float(v)))
    max_v = max(vals) if vals else 0

    if max_v >= 1e12:
        return {"divisor": 1e9, "sufijo": "miles de millones", "decimales": 2}
    if max_v >= 1e9:
        return {"divisor": 1e6, "sufijo": "millones", "decimales": 0}
    if max_v >= 1e6:
        return {"divisor": 1e6, "sufijo": "millones", "decimales": 1}
    if max_v >= 1e3:
        return {"divisor": 1e3, "sufijo": "miles", "decimales": 0}
    return {"divisor": 1, "sufijo": "", "decimales": 0}


def escala_para_estado(bloque):
    """Elige una escala común para un estado financiero completo.

    `bloque` es la entrada de `datos["estados"][clave]` con `periodos` y `filas`.
    Devuelve la misma estructura que `determinar_escala_tabla`. Las filas que
    parecen ratios o porcentajes (`Tax Rate`, `EPS`, `Acciones medias`) se
    excluyen del cálculo para no falsear la escala con valores pequeños o
    enormes según el caso.
    """
    EXCLUIDOS = (
        "BPA", "EPS", "Acciones medias", "Tasa impositiva", "Number", "Acciones emitidas",
    )
    vals = []
    for fila in bloque.get("filas", []):
        nombre = fila.get("concepto", "")
        if any(t.lower() in nombre.lower() for t in EXCLUIDOS):
            continue
        for v in fila.get("valores", []):
            if v is None:
                continue
            try:
                vals.append(abs(float(v)))
            except (TypeError, ValueError):
                pass
    max_v = max(vals) if vals else 0
    if max_v >= 1e12:
        return {"divisor": 1e9, "sufijo": "miles de millones", "decimales": 2}
    if max_v >= 1e9:
        return {"divisor": 1e6, "sufijo": "millones", "decimales": 0}
    if max_v >= 1e6:
        return {"divisor": 1e6, "sufijo": "millones", "decimales": 1}
    if max_v >= 1e3:
        return {"divisor": 1e3, "sufijo": "miles", "decimales": 0}
    return {"divisor": 1, "sufijo": "", "decimales": 0}


def formatear_celda_estado(valor, escala, concepto=""):
    """Aplica la escala del estado y devuelve la cadena formateada en español.

    Las filas tipo BPA/EPS, tasas impositivas o número de acciones se muestran
    SIN aplicar la escala (no son magnitudes monetarias en millones).
    """
    if valor is None:
        return ""
    try:
        v = float(valor)
    except (TypeError, ValueError):
        return ""
    nombre = (concepto or "").lower()
    if any(t in nombre for t in ("bpa", "eps", "acciones medias", "tasa impositiva", "acciones emitidas", "ordinary shares number")):
        # Magnitudes per-share o conteos: sin escala, hasta 2 decimales.
        decimales = 2 if abs(v) < 1000 else 0
        return _fmt_es(v, decimales)
    divisor = escala.get("divisor", 1) or 1
    decimales = escala.get("decimales", 0)
    return _fmt_es(v / divisor, decimales)



def formatear_importe_escalado(valor, escala):
    """Formatea un importe aplicando una escala y formato español."""
    divisor = escala.get("divisor", 1) or 1
    decimales = escala.get("decimales", 0)
    return _fmt_es(valor / divisor, decimales)


def formatear_pct_es(pct):
    """Formatea un porcentaje con un decimal y formato español."""
    return _fmt_es(pct, 1) + "%"


def etiqueta_unidad(escala, moneda):
    """Etiqueta legible del tipo 'Cifras en millones de USD'."""
    sufijo = escala.get("sufijo", "")
    moneda = (moneda or "").strip()
    if sufijo and moneda:
        return f"Cifras en {sufijo} de {moneda}"
    if sufijo:
        return f"Cifras en {sufijo}"
    if moneda:
        return f"Cifras en {moneda}"
    return ""


# KPIs por defecto (siempre se muestran en el cuadro de "Datos relevantes").
_KPI_BASE = [
    {"label": "Ingresos", "fuente": ("pyg", "ingresos"), "tipo": "moneda"},
    {"label": "Margen bruto", "fuente": ("pyg", "margen_bruto"), "pct": "pct_margen_bruto", "tipo": "moneda"},
    {"label": "EBITDA", "fuente": ("pyg", "ebitda"), "pct": "pct_ebitda", "tipo": "moneda"},
    {"label": "EBIT", "fuente": ("pyg", "ebit"), "pct": "pct_ebit", "tipo": "moneda"},
    {"label": "Beneficio neto", "fuente": ("pyg", "beneficio_neto"), "pct": "pct_beneficio_neto", "tipo": "moneda"},
    {"label": "BPA básico", "fuente": ("pyg", "bpa_basico"), "tipo": "per_share"},
]

# KPIs adicionales por enfoque (texto literal del chip seleccionado).
_KPI_POR_ENFOQUE = {
    "Estructura de costes": [
        {"label": "Coste de ventas", "fuente": ("pyg", "coste_ventas"), "tipo": "moneda"},
        {"label": "SG&A", "fuente": ("pyg", "sga"), "pct": "pct_sga", "tipo": "moneda"},
        {"label": "I+D", "fuente": ("pyg", "rd"), "pct": "pct_rd", "tipo": "moneda"},
        {"label": "Amortizaciones (D&A)", "fuente": ("pyg", "da"), "pct": "pct_da", "tipo": "moneda"},
    ],
    "Fiscalidad y resultado financiero": [
        {"label": "Resultado financiero neto", "fuente": ("pyg", "resultado_financiero_neto"), "tipo": "moneda"},
        {"label": "Resultado antes de impuestos", "fuente": ("pyg", "resultado_antes_impuestos"), "pct": "pct_rai", "tipo": "moneda"},
        {"label": "Impuesto sobre beneficios", "fuente": ("pyg", "impuestos"), "tipo": "moneda"},
        {"label": "Tasa impositiva efectiva", "fuente": ("pyg", "tasa_impositiva"), "tipo": "porcentaje"},
    ],
    "Retorno al accionista (BPA, dividendos)": [
        {"label": "BPA diluido", "fuente": ("pyg", "bpa_diluido"), "tipo": "per_share"},
        {"label": "Dividendos pagados", "fuente": ("cashflow", "Dividendos pagados en efectivo"), "tipo": "moneda"},
    ],
    "Endeudamiento y solvencia": [
        {"label": "Deuda total", "fuente": ("balance_sheet", "Deuda total"), "tipo": "moneda"},
        {"label": "Deuda neta", "fuente": ("balance_sheet", "Deuda neta"), "tipo": "moneda"},
        {"label": "Patrimonio neto", "fuente": ("balance_sheet", "Patrimonio neto total"), "tipo": "moneda"},
        {"label": "Activos totales", "fuente": ("balance_sheet", "Activos totales"), "tipo": "moneda"},
    ],
    "Generación de caja": [
        {"label": "Flujo de caja operativo", "fuente": ("cashflow", "Flujo de caja operativo"), "tipo": "moneda"},
        {"label": "CAPEX", "fuente": ("cashflow", "Inversiones en inmovilizado (CAPEX)"), "tipo": "moneda"},
        {"label": "Flujo de caja libre", "fuente": ("cashflow", "Flujo de caja libre"), "tipo": "moneda"},
    ],
    "Capital circulante": [
        {"label": "Capital circulante", "fuente": ("balance_sheet", "Capital circulante"), "tipo": "moneda"},
        {"label": "Existencias", "fuente": ("balance_sheet", "Existencias"), "tipo": "moneda"},
        {"label": "Cuentas por cobrar", "fuente": ("balance_sheet", "Cuentas por cobrar comerciales"), "tipo": "moneda"},
        {"label": "Cuentas por pagar", "fuente": ("balance_sheet", "Cuentas por pagar comerciales"), "tipo": "moneda"},
    ],
    "Inversiones (CAPEX)": [
        {"label": "CAPEX", "fuente": ("cashflow", "Inversiones en inmovilizado (CAPEX)"), "tipo": "moneda"},
        {"label": "Inmovilizado material neto", "fuente": ("balance_sheet", "Inmovilizado material neto"), "tipo": "moneda"},
    ],
    # "Evolución de ingresos" y "Margen y rentabilidad" se cubren con los KPIs base.
}


def _buscar_fila_estado(datos, estado_key, concepto):
    """Busca una fila por concepto exacto en datos['estados'][estado_key]."""
    estado = (datos.get("estados") or {}).get(estado_key) or {}
    for fila in estado.get("filas", []):
        if fila.get("concepto") == concepto:
            return fila.get("valores", [])
    return []


def _valores_kpi(datos, fuente):
    """Devuelve [valor_ultimo, valor_anterior] para una fuente declarada en un KPI."""
    origen, clave = fuente
    if origen == "pyg":
        periodos = datos.get("periodos", []) or []
        ultimo = periodos[0].get(clave) if len(periodos) > 0 else None
        anterior = periodos[1].get(clave) if len(periodos) > 1 else None
        return ultimo, anterior
    valores = _buscar_fila_estado(datos, origen, clave)
    ultimo = valores[0] if len(valores) > 0 else None
    anterior = valores[1] if len(valores) > 1 else None
    return ultimo, anterior


def construir_metricas_relevantes(datos, enfoques_pred):
    """Selecciona las métricas a destacar en función del enfoque del informe.

    `enfoques_pred` es la lista de chips seleccionados por el usuario en el
    configurador. Si está vacía, devolvemos sólo los KPIs base.
    """
    seleccion = list(_KPI_BASE)
    vistos = {(k["fuente"][0], k["fuente"][1]) for k in seleccion}
    for enfoque in enfoques_pred or []:
        for kpi in _KPI_POR_ENFOQUE.get(enfoque, []):
            firma = (kpi["fuente"][0], kpi["fuente"][1])
            if firma in vistos:
                continue
            seleccion.append(kpi)
            vistos.add(firma)

    periodos = datos.get("periodos", []) or []
    label_ult = periodos[0]["periodo"] if periodos else ""
    label_ant = periodos[1]["periodo"] if len(periodos) > 1 else ""

    # Escala común para todas las cifras monetarias del cuadro, basada en el
    # mayor importe presente (igual criterio que las pestañas de Yahoo).
    vals_mon = []
    for kpi in seleccion:
        if kpi["tipo"] not in ("moneda",):
            continue
        u, a = _valores_kpi(datos, kpi["fuente"])
        for v in (u, a):
            if v is not None:
                try:
                    vals_mon.append(abs(float(v)))
                except (TypeError, ValueError):
                    pass
    max_v = max(vals_mon) if vals_mon else 0
    if max_v >= 1e9:
        escala = {"divisor": 1e6, "sufijo": "millones", "decimales": 0}
    elif max_v >= 1e6:
        escala = {"divisor": 1e6, "sufijo": "millones", "decimales": 1}
    elif max_v >= 1e3:
        escala = {"divisor": 1e3, "sufijo": "miles", "decimales": 0}
    else:
        escala = {"divisor": 1, "sufijo": "", "decimales": 0}

    def _fmt_valor(v, tipo):
        if v is None:
            return "—"
        try:
            vf = float(v)
        except (TypeError, ValueError):
            return "—"
        if tipo == "moneda":
            return _fmt_es(vf / escala["divisor"], escala["decimales"])
        if tipo == "per_share":
            return _fmt_es(vf, 2)
        if tipo == "porcentaje":
            return _fmt_es(vf, 1) + "%"
        return _fmt_es(vf, 0)

    def _fmt_variacion(ult, ant):
        if ult is None or ant is None:
            return "—", "neutro"
        try:
            u = float(ult); a = float(ant)
        except (TypeError, ValueError):
            return "—", "neutro"
        if a == 0:
            return "—", "neutro"
        var = ((u - a) / abs(a)) * 100
        sentido = "positivo" if var >= 0 else "negativo"
        signo = "+" if var >= 0 else "−"
        return f"{signo}{_fmt_es(abs(var), 1)}%", sentido

    filas = []
    for kpi in seleccion:
        u, a = _valores_kpi(datos, kpi["fuente"])
        # No mostrar la fila si ambos valores faltan.
        if u is None and a is None:
            continue
        fila = {
            "label": kpi["label"],
            "valor_ultimo": _fmt_valor(u, kpi["tipo"]),
            "valor_anterior": _fmt_valor(a, kpi["tipo"]),
            "tipo": kpi["tipo"],
        }
        pct_clave = kpi.get("pct")
        if pct_clave and periodos:
            pct_ult = periodos[0].get(pct_clave)
            pct_ant = periodos[1].get(pct_clave) if len(periodos) > 1 else None
            fila["pct_ultimo"] = (_fmt_es(pct_ult, 1) + "%") if pct_ult is not None else ""
            fila["pct_anterior"] = (_fmt_es(pct_ant, 1) + "%") if pct_ant is not None else ""
        var_txt, var_sentido = _fmt_variacion(u, a)
        fila["variacion"] = var_txt
        fila["variacion_sentido"] = var_sentido
        filas.append(fila)

    return {
        "filas": filas,
        "periodo_ultimo": label_ult,
        "periodo_anterior": label_ant,
        "escala": escala,
        "moneda": datos.get("moneda", ""),
        "etiqueta_unidad": etiqueta_unidad(escala, datos.get("moneda", "")),
    }


def preparar_datos_graficos(datos):
    """Construye un dict JSON-serializable para renderizar gráficos Chart.js.

    Ordena los periodos cronológicamente (más antiguo → más reciente) para
    que la serie temporal se lea de izquierda a derecha en los gráficos.
    """
    # `periodos[0]` es el más reciente; se invierte para series temporales.
    periodos_ord = list(reversed(datos["periodos"]))

    def _etiqueta_anio(periodo_str):
        return periodo_str[:4] if len(periodo_str) >= 4 else periodo_str

    labels = [_etiqueta_anio(p["periodo"]) for p in periodos_ord]

    ultimo = datos["periodos"][0]
    # Residual = impuestos, intereses, D&A (para cuadrar estructura de costes).
    residual = (
        ultimo["ingresos"]
        - ultimo["coste_ventas"]
        - ultimo["gastos_operativos"]
        - ultimo["beneficio_neto"]
    )
    if residual < 0:
        residual = 0.0

    return {
        "labels": labels,
        "moneda": datos.get("moneda", ""),
        "ingresos": [p["ingresos"] for p in periodos_ord],
        "margenes": {
            "margen_bruto": [p["pct_margen_bruto"] for p in periodos_ord],
            "ebitda": [p["pct_ebitda"] for p in periodos_ord],
            "neto": [p["pct_beneficio_neto"] for p in periodos_ord],
        },
        "estructura_costes": {
            "labels": [
                "Coste de ventas",
                "Gastos operativos",
                "Otros gastos (impuestos, intereses, D&A)",
                "Beneficio neto",
            ],
            "values": [
                ultimo["coste_ventas"],
                ultimo["gastos_operativos"],
                residual,
                ultimo["beneficio_neto"],
            ],
            "periodo": ultimo["periodo"],
        },
        "metricas_clave": {
            "labels": ["Ingresos", "Margen bruto", "EBITDA", "Beneficio neto"],
            "values": [
                ultimo["ingresos"],
                ultimo["margen_bruto"],
                ultimo["ebitda"],
                ultimo["beneficio_neto"],
            ],
            "periodo": ultimo["periodo"],
        },
    }


_IR_PENDIENTES_CACHE = {"ts": 0.0, "count": None}


def _contar_pendientes_ir(ttl_segundos=30):
    """Devuelve cuántos correos están pendientes ahora mismo.

    Usa la misma función `_leer_bandeja_gmail()` que la vista, para que el
    contador de la home y la bandeja real coincidan SIEMPRE (mismo filtro
    estricto: asunto que EMPIEZA por `{TICKER}-Inversores-` y recibido en
    las últimas 24 horas exactas). Caché TTL 30 s para no martillear IMAP.
    """
    import time
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        return None
    ahora = time.time()
    if ahora - _IR_PENDIENTES_CACHE["ts"] < ttl_segundos and _IR_PENDIENTES_CACHE["count"] is not None:
        return _IR_PENDIENTES_CACHE["count"]
    try:
        correos = _leer_bandeja_gmail(_prefijo_asunto_actual(), horas_max=24)
        # Anotar cada correo con su estado de envío
        for c in correos:
            envio = _IR_ENVIADOS.get(_clave_envio(c))
            c["_enviado"] = envio  # dict o None
        # Pendientes = los no enviados
        pendientes = [c for c in correos if not c["_enviado"]]
        n = len(pendientes)
        _IR_PENDIENTES_CACHE.update({"ts": ahora, "count": n})
        return n
    except Exception:
        return None


def _empresas_disponibles():
    """Devuelve la lista de subcarpetas en Empresas/ ordenada alfabéticamente.

    Solo incluye las que parecen una carpeta de ticker válida (contiene
    alguno de: docs/, logo/, tema.txt, lineas_maestras.txt).
    """
    base = _ROOT_DIR / "Empresas"
    if not base.exists():
        return []
    out = []
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        # Heurística suave: la carpeta cuenta como empresa si tiene algo
        # significativo dentro. Si está vacía o solo tiene `auditoria/`, la
        # filtramos para no ofrecer empresas vacías.
        marcadores = ["docs", "logo", "tema.txt", "lineas_maestras.txt"]
        if any((d / m).exists() for m in marcadores):
            out.append(d.name)
    return out


def _set_ticker_activo(nuevo_ticker):
    """Cambia el TICKER_FIJO activo y reinicializa branding / RAG / memoria."""
    global TICKER_FIJO
    nuevo = (nuevo_ticker or "").strip().upper()
    if not nuevo:
        return False
    TICKER_FIJO = nuevo
    _BRANDING["empresa"] = nuevo
    _BRANDING["tenant_sufijo"] = nuevo
    # Reset cachés dependientes del ticker.
    _TICKER_FIJO_DATOS["ticker"] = None
    _TICKER_FIJO_DATOS["datos"] = None
    _RAG_INDEX["ticker"] = None
    _RAG_INDEX["index"] = None
    _IR_PENDIENTES_CACHE.update({"ts": 0.0, "count": None})
    _IR_ENVIADOS.clear()
    _IR_CONVERSACIONES.clear()
    _GMAIL_CACHE.clear()
    # Reconstruir auditoría apuntando a la carpeta del nuevo ticker.
    nuevo_dir = _ROOT_DIR / "Empresas" / TICKER_FIJO / "auditoria"
    nuevo_dir.mkdir(parents=True, exist_ok=True)
    nuevo_log = nuevo_dir / "sesion.txt"
    # Reemplaza el FileHandler en el logger raíz para escribir en el nuevo path.
    root = _logging.getLogger()
    for h in list(root.handlers):
        if isinstance(h, _logging.FileHandler):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass
    new_handler = _logging.FileHandler(nuevo_log, mode="a", encoding="utf-8")
    new_handler.setFormatter(_log_formatter)
    root.addHandler(new_handler)
    # Recalcular acumulado de coste para el nuevo ticker.
    global _AUDITORIA_DIR, _LOG_FILE, _COSTE_FILE
    _AUDITORIA_DIR = nuevo_dir
    _LOG_FILE = nuevo_log
    _COSTE_FILE = _AUDITORIA_DIR / "coste_tokens.txt"
    _COSTE_ACUMULADO["usd"] = 0.0
    _COSTE_ACUMULADO["llamadas"] = 0
    _cargar_acumulado_coste()
    logger.info("=" * 70)
    logger.info("TICKER cambiado a %s · fichero=%s", TICKER_FIJO, _LOG_FILE)
    # Memoria IR es ligera, carga síncrona.
    try:
        _cargar_memoria_ir()
    except Exception as e:
        logger.exception("Fallo al cargar memoria IR del nuevo ticker: %s", e)
    # Precarga de datos financieros en background: así el redirect a la home
    # es inmediato. El endpoint AJAX /_api/home/dashboard reutilizará el
    # caché cuando esté listo; si llega antes, hará su propia carga.
    def _precargar():
        try:
            _cargar_datos_ticker_fijo()
        except Exception as e:  # noqa: BLE001
            logger.exception("Fallo al precargar datos del nuevo ticker: %s", e)
    try:
        _threading.Thread(target=_precargar, daemon=True).start()
    except Exception as e:  # noqa: BLE001
        logger.exception("No se pudo lanzar la precarga de datos: %s", e)
    try:
        # En el cambio de empresa desde la UI, lanzamos la indexación RAG
        # en background para que el usuario no espere. El RAG estará vacío
        # mientras se construye; las demás fuentes (Yahoo, web search,
        # líneas maestras) funcionan desde el primer momento.
        _construir_rag_async(forzar=False)
    except Exception as e:
        logger.exception("Fallo construyendo RAG para %s: %s", TICKER_FIJO, e)
    return True


@app.route("/seleccionar-empresa", methods=["POST"])
def seleccionar_empresa():
    from flask import redirect
    ticker = request.form.get("ticker", "").strip().upper()
    if not ticker:
        return redirect("/")
    _set_ticker_activo(ticker)
    return redirect("/")


# --- Cotizaciones live para la home (empresa + competidores) --------------
_COTIZACIONES_CACHE = {"ts": 0.0, "data": None, "ticker": None}
_COTIZACIONES_TTL = 15  # segundos (el frontend refresca cada 20)


def _obtener_cotizacion_rapida(ticker_symbol):
    """Devuelve {ticker, name, price, change_pct, currency} usando yfinance
    fast_info (endpoint ligero). None en error."""
    try:
        ticker = yf.Ticker(ticker_symbol)
        fi = ticker.fast_info
        price = fi.last_price
        prev = fi.previous_close
        if price is None:
            return None
        change_pct = None
        if prev is not None and prev != 0:
            change_pct = (price - prev) / prev * 100
        currency = getattr(fi, "currency", None) or ""
        return {
            "ticker": ticker_symbol,
            "name": ticker_symbol,  # el nombre completo requiere .info (lento); dejamos ticker
            "price": round(float(price), 4) if price is not None else None,
            "change_pct": round(float(change_pct), 2) if change_pct is not None else None,
            "currency": currency,
        }
    except Exception as e:
        _logging.getLogger("dfin.cotizaciones").warning(
            "Fallo cotización %s: %s", ticker_symbol, e,
        )
        return None


@app.route("/cotizaciones")
def cotizaciones():
    """Devuelve cotización actual de la empresa activa + sus competidores.

    Usa yfinance en paralelo con un caché en memoria de 15 s para no
    martillear la API cuando el frontend hace polling cada 20 s.
    """
    from flask import jsonify
    import time as _t
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": False, "error": "La empresa no cotiza o no hay empresa activa."}), 400

    ahora = _t.time()
    if (_COTIZACIONES_CACHE["data"] is not None
            and _COTIZACIONES_CACHE["ticker"] == TICKER_FIJO
            and (ahora - _COTIZACIONES_CACHE["ts"]) < _COTIZACIONES_TTL):
        return jsonify({"ok": True, "cacheado": True, **_COTIZACIONES_CACHE["data"]})

    principal = _ticker_yahoo() or TICKER_FIJO
    sector = _cargar_sector_empresa()
    competidores = [c for c in (sector.get("competidores") or []) if c != principal]
    interes = [t for t in _cargar_tickers_interes_empresa() if t != principal and t not in competidores]
    todos = [principal] + competidores + interes
    todos = todos[:50]
    tipos = {principal: "principal"}
    for c in competidores: tipos.setdefault(c, "competidor")
    for i in interes: tipos.setdefault(i, "interes")

    import concurrent.futures as _cf
    resultados = []
    try:
        with _cf.ThreadPoolExecutor(max_workers=max(1, min(10, len(todos)))) as ex:
            for res in ex.map(_obtener_cotizacion_rapida, todos):
                if res:
                    res["principal"] = (res["ticker"] == principal)
                    res["tipo"] = tipos.get(res["ticker"], "")
                    resultados.append(res)
    except Exception as e:
        _logging.getLogger("dfin.cotizaciones").warning("Fallo en cotizaciones batch: %s", e)

    data = {
        "ticker_principal": principal,
        "actualizado_en": ahora,
        "cotizaciones": resultados,
    }
    _COTIZACIONES_CACHE.update(ts=ahora, data=data, ticker=TICKER_FIJO)
    return jsonify({"ok": True, "cacheado": False, **data})


@app.route("/parametros")
def parametros():
    """Pantalla de configuración de la empresa activa: tickers (competidores
    e intereses), KPIs del home, sector/subsectores, diccionario funcional
    y modelo IA por defecto."""
    if not TICKER_FIJO:
        return redirect(url_for("index"))
    return render_template(
        "parametros.html",
        competidores=_cargar_competidores_empresa(),
        tickers_interes=_cargar_tickers_interes_empresa(),
        kpi_catalogo=_HOME_KPI_CATALOGO,
        kpis_seleccionados=_cargar_home_kpis_empresa(),
        kpi_max=_HOME_KPI_MAX,
        sector=_cargar_sector_empresa(),
    )


def _cc_contexto_desde_query():
    """Lee los dropdowns (periodo / grupo / moneda) desde la query string."""
    p = request.args.get("periodo") or _cc.PERIODO_DEFECTO
    g = request.args.get("grupo") or _cc.GRUPO_DEFECTO
    m = request.args.get("moneda") or _cc.MONEDA_DEFECTO
    return p, g, m


def _cc_requiere_meta():
    """Guard: el módulo Calidad del Cierre sólo está disponible para META."""
    if (TICKER_FIJO or "").upper() != "META":
        abort(404)


@app.route("/modulo/calidad-cierre")
def calidad_cierre_dashboard():
    """Dashboard principal · Calidad del Cierre (Reconciliación ERPs vs EPM)."""
    _cc_requiere_meta()
    p, g, m = _cc_contexto_desde_query()
    dash = _cc.contexto_dashboard(p, g, m)
    return render_template(
        "calidad_cierre.html",
        dashboard=dash,
        PERIODOS=_cc.PERIODOS,
        GRUPOS=_cc.GRUPOS,
        MONEDAS=_cc.MONEDAS,
        TAGLINE_TOP=_cc.TAGLINE_TOP,
        TAGLINE_BOTTOM=_cc.TAGLINE_BOTTOM,
        ic_full=_cc.DESCONCILIACIONES_IC,
        desviaciones_full=_cc.DESVIACIONES,
    )


@app.route("/modulo/calidad-cierre/desconciliaciones")
def calidad_cierre_ic():
    """Sub-pantalla · Desconciliaciones intercompañía (detalle y workflow IA)."""
    _cc_requiere_meta()
    p, g, m = _cc_contexto_desde_query()
    dash = _cc.contexto_dashboard(p, g, m)
    return render_template(
        "calidad_cierre_desconciliaciones.html",
        dashboard=dash,
        ic=_cc.DESCONCILIACIONES_IC,
    )


@app.route("/modulo/calidad-cierre/desviaciones")
def calidad_cierre_desviaciones():
    """Sub-pantalla · Análisis de desviaciones por cuenta."""
    _cc_requiere_meta()
    p, g, m = _cc_contexto_desde_query()
    dash = _cc.contexto_dashboard(p, g, m)
    cta = request.args.get("cuenta")
    return render_template(
        "calidad_cierre_desviaciones.html",
        dashboard=dash,
        desviaciones=_cc.DESVIACIONES,
        cuenta_activa=cta,
    )


@app.route("/modulo/calidad-cierre/validaciones")
def calidad_cierre_validaciones():
    """Sub-pantalla · Validaciones automáticas y línea de tiempo del cierre."""
    _cc_requiere_meta()
    p, g, m = _cc_contexto_desde_query()
    dash = _cc.contexto_dashboard(p, g, m)
    return render_template(
        "calidad_cierre_validaciones.html",
        dashboard=dash,
        validaciones=_cc.VALIDACIONES,
        historial=_cc.HISTORIAL_CIERRE,
    )


@app.route("/modulo/calidad-cierre/ajustes")
def calidad_cierre_ajustes():
    """Sub-pantalla · Ajustes manuales del cierre."""
    _cc_requiere_meta()
    p, g, m = _cc_contexto_desde_query()
    dash = _cc.contexto_dashboard(p, g, m)
    return render_template(
        "calidad_cierre_ajustes.html",
        dashboard=dash,
    )


@app.route("/modulo/<slug>")
def modulo_mock(slug):
    """Módulo de maqueta (sólo disponible cuando la entidad activa es META).

    Renderiza una vista estática construida desde ``meta_mocks.MOCK_MODULOS``
    para ofrecer una visión completa del ecosistema DFin AI (CEO / CFO /
    equipo) con datos realistas y argumentos preparados.
    """
    if (TICKER_FIJO or "").upper() != "META":
        abort(404)
    mod = _mocks.get_modulo(slug)
    if not mod:
        abort(404)
    return render_template(
        "mock_modulo.html",
        mod=mod,
        mod_js=json.dumps(mod, ensure_ascii=False),
    )


@app.route("/_api/tickers", methods=["GET"])
def _api_tickers_listar():
    """Devuelve el estado actual: principal + competidores + tickers de interés."""
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    principal = _ticker_yahoo() or TICKER_FIJO
    return jsonify({
        "ok": True,
        "principal": principal,
        "competidores": _cargar_competidores_empresa(),
        "interes": _cargar_tickers_interes_empresa(),
    })


@app.route("/_api/tickers/validar", methods=["POST"])
def _api_tickers_validar():
    """Comprueba que un ticker existe en Yahoo Finance antes de añadirlo.
    Devuelve {ok, valido, nombre, price, currency}."""
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    ticker = (data.get("ticker") or "").strip().upper()
    if not ticker or len(ticker) > 20:
        return jsonify({"ok": False, "error": "Ticker inválido."}), 400
    res = _obtener_cotizacion_rapida(ticker)
    if not res or res.get("price") is None:
        return jsonify({"ok": True, "valido": False, "ticker": ticker,
                         "mensaje": "Yahoo Finance no devuelve cotización para este ticker."})
    # Intento obtener el nombre
    nombre = ticker
    try:
        info = yf.Ticker(ticker).info or {}
        nombre = info.get("shortName") or info.get("longName") or ticker
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "valido": True, "ticker": ticker,
                     "nombre": nombre, "price": res.get("price"), "currency": res.get("currency")})


@app.route("/_api/tickers", methods=["POST"])
def _api_tickers_guardar():
    """Guarda las dos listas (competidores + interés). Body:
    {competidores: [...], interes: [...]}."""
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    comps_in = data.get("competidores")
    inter_in = data.get("interes")
    if comps_in is not None and not isinstance(comps_in, list):
        return jsonify({"ok": False, "error": "'competidores' debe ser un array."}), 400
    if inter_in is not None and not isinstance(inter_in, list):
        return jsonify({"ok": False, "error": "'interes' debe ser un array."}), 400
    try:
        comps = _guardar_competidores_empresa(comps_in or [])
        inter = _guardar_tickers_interes_empresa(inter_in or [])
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudo guardar: {e}"}), 500
    # Invalidar caché de cotizaciones para que la próxima lectura refresque
    _COTIZACIONES_CACHE.update(ts=0.0, data=None, ticker=None)
    return jsonify({"ok": True, "competidores": comps, "interes": inter})


@app.route("/rag/status")
def rag_status():
    """Estado del índice RAG, para que el frontend muestre progreso."""
    from flask import jsonify
    idx = _RAG_INDEX.get("index")
    return jsonify({
        "ticker": _RAG_INDEX.get("ticker"),
        "en_construccion": bool(_RAG_INDEX.get("en_construccion")),
        "chunks": len(idx.chunks) if idx else 0,
        "progreso": _RAG_INDEX.get("progreso", ""),
    })


@app.route("/rag/reindex", methods=["POST"])
def rag_reindex():
    """Relanza la indexación en background. Reusa la caché incremental:
    solo procesa ficheros nuevos o modificados desde la última indexación.
    """
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    if _RAG_INDEX.get("en_construccion"):
        return jsonify({"ok": True, "ya_en_curso": True})
    _construir_rag_async(forzar=False, relanzar=True)
    return jsonify({"ok": True, "ya_en_curso": False, "ticker": TICKER_FIJO})


@app.route("/rag/inventario")
def rag_inventario():
    """Inventario de los ficheros locales que el RAG tiene parseados.

    Para cada documento devuelve nombre, extensión, tamaño en bytes y
    número de chunks indexados. La fuente de verdad es el propio índice
    BM25 en memoria.
    """
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    idx = _RAG_INDEX.get("index")
    docs_dir = _ROOT_DIR / "Empresas" / TICKER_FIJO / "docs"

    # Conteo de chunks por nombre de fichero (solo fuentes locales).
    chunks_por_nombre = {}
    if idx is not None:
        for ch in idx.chunks:
            meta = ch.get("meta") or {}
            tipo = meta.get("fuente_tipo", "")
            if tipo.endswith("_local"):
                nombre = meta.get("fuente_nombre", "")
                if nombre:
                    chunks_por_nombre[nombre] = chunks_por_nombre.get(nombre, 0) + 1

    ficheros = []
    if docs_dir.exists():
        for ruta in sorted(docs_dir.iterdir()):
            if not ruta.is_file():
                continue
            if ruta.name == "url_inversores.txt":
                continue
            ext = ruta.suffix.lower()
            soportado = ext in _rag.EXTENSIONES_SOPORTADAS
            try:
                tam = ruta.stat().st_size
                mtime = ruta.stat().st_mtime
            except OSError:
                tam, mtime = 0, 0
            n_chunks = chunks_por_nombre.get(ruta.name, 0)
            ficheros.append({
                "nombre": ruta.name,
                "extension": ext.lstrip(".") or "—",
                "tamano_bytes": tam,
                "mtime": mtime,
                "chunks": n_chunks,
                "soportado": soportado,
                "indexado": soportado and n_chunks > 0,
            })

    return jsonify({
        "ok": True,
        "ticker": TICKER_FIJO,
        "en_construccion": bool(_RAG_INDEX.get("en_construccion")),
        "carpeta": str(docs_dir),
        "ficheros": ficheros,
        "extensiones_soportadas": list(_rag.EXTENSIONES_SOPORTADAS),
    })


@app.route("/cambiar-empresa", methods=["POST", "GET"])
def cambiar_empresa():
    """Resetea el TICKER_FIJO activo y vuelve al selector inicial."""
    from flask import redirect
    global TICKER_FIJO
    if TICKER_FIJO:
        logger.info("Cambio de empresa: liberando ticker activo %s", TICKER_FIJO)
    TICKER_FIJO = None
    # Reset cachés en memoria para que la siguiente empresa empiece limpia.
    _BRANDING["empresa"] = "DFin AI"
    _BRANDING["tenant_sufijo"] = "DFin AI"
    _TICKER_FIJO_DATOS["ticker"] = None
    _TICKER_FIJO_DATOS["datos"] = None
    _RAG_INDEX["ticker"] = None
    _RAG_INDEX["index"] = None
    _IR_PENDIENTES_CACHE.update({"ts": 0.0, "count": None})
    _IR_ENVIADOS.clear()
    _IR_CONVERSACIONES.clear()
    _GMAIL_CACHE.clear()
    return redirect("/")


@app.route("/")
def index():
    # Si no hay ticker activo, mostramos el selector inicial.
    if not TICKER_FIJO:
        return render_template(
            "seleccionar_empresa.html",
            empresas=_empresas_disponibles(),
        )
    # Render inmediato: el dashboard y el contador de stakeholders se cargan
    # vía AJAX tras pintar la página (ver /_api/home/dashboard y
    # /_api/home/stakeholders), de modo que el TTFB sea sub-100 ms incluso
    # cuando Yahoo o Gmail tarden en responder.
    return render_template(
        "index.html",
        ir_prefijo=_prefijo_asunto_actual(),
    )


@app.route("/_api/home/dashboard")
def _api_home_dashboard():
    """Endpoint ligero para rellenar KPIs y charts del home vía AJAX."""
    from flask import jsonify
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": True, "dashboard": None})
    try:
        datos = _cargar_datos_ticker_fijo()
        dash = _resumen_dashboard_home(datos)
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.home").warning("Dashboard home: %s", e)
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "dashboard": dash})


@app.route("/_api/home/stakeholders")
def _api_home_stakeholders():
    """Contador de correos pendientes de IR (lazy, no bloquea el render)."""
    from flask import jsonify
    pendientes = _contar_pendientes_ir()
    return jsonify({"ok": True, "pendientes": pendientes, "prefijo": _prefijo_asunto_actual()})


# Catálogo de KPIs seleccionables en el home. `clave` es el nombre del campo
# en datos.periodos (o 'flujo_caja_operativo' para el OCF, caso especial).
_HOME_KPI_CATALOGO = [
    {"id": "ingresos",                   "titulo": "Ingresos",                      "color": "#1976D2", "fuente": "periodos", "campo": "ingresos",                   "familia": "Rentabilidad"},
    {"id": "beneficio_neto",             "titulo": "Beneficio neto",                "color": "#43B02A", "fuente": "periodos", "campo": "beneficio_neto",             "familia": "Rentabilidad"},
    {"id": "ebitda",                     "titulo": "EBITDA",                        "color": "#8E24AA", "fuente": "periodos", "campo": "ebitda",                     "familia": "Rentabilidad"},
    {"id": "ebit",                       "titulo": "EBIT",                          "color": "#5E35B1", "fuente": "periodos", "campo": "ebit",                       "familia": "Rentabilidad"},
    {"id": "margen_bruto",               "titulo": "Margen bruto",                  "color": "#00ACC1", "fuente": "periodos", "campo": "margen_bruto",               "familia": "Rentabilidad"},
    {"id": "flujo_caja_operativo",       "titulo": "Flujo de caja operativo",       "color": "#F57C00", "fuente": "cashflow", "campo": "Flujo de caja operativo",     "familia": "Caja"},
    {"id": "da",                         "titulo": "Amortizaciones (D&A)",          "color": "#78909C", "fuente": "periodos", "campo": "da",                         "familia": "Caja"},
    {"id": "sga",                        "titulo": "Gastos G&A",                    "color": "#D81B60", "fuente": "periodos", "campo": "sga",                        "familia": "Costes"},
    {"id": "rd",                         "titulo": "I+D",                           "color": "#3949AB", "fuente": "periodos", "campo": "rd",                         "familia": "Costes"},
    {"id": "gastos_operativos",          "titulo": "Gastos operativos",             "color": "#6D4C41", "fuente": "periodos", "campo": "gastos_operativos",          "familia": "Costes"},
    {"id": "impuestos",                  "titulo": "Impuestos",                     "color": "#546E7A", "fuente": "periodos", "campo": "impuestos",                  "familia": "Resultado"},
    {"id": "resultado_antes_impuestos",  "titulo": "Beneficio antes de impuestos",  "color": "#00897B", "fuente": "periodos", "campo": "resultado_antes_impuestos",  "familia": "Resultado"},
    {"id": "bpa_basico",                 "titulo": "BPA básico",                    "color": "#7B1FA2", "fuente": "periodos", "campo": "bpa_basico",                 "familia": "Acción"},
    {"id": "bpa_diluido",                "titulo": "BPA diluido",                   "color": "#AB47BC", "fuente": "periodos", "campo": "bpa_diluido",                "familia": "Acción"},
]
_HOME_KPI_DEFAULT = ["ingresos", "beneficio_neto", "ebitda", "flujo_caja_operativo"]
_HOME_KPI_MAX = 10


def _cargar_home_kpis_empresa():
    """Lee Empresas/{TICKER}/home_kpis.txt (un id por línea). Si no existe,
    lo materializa vacío con cabecera; si está vacío devuelve el default."""
    if not TICKER_FIJO:
        return list(_HOME_KPI_DEFAULT)
    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "home_kpis.txt"
    cabecera = (
        "# KPIs mostrados en el dashboard del Inicio.\n"
        "# Un identificador por línea (ver Personalizar en el Inicio para el catálogo).\n"
        f"# Máximo {_HOME_KPI_MAX} seleccionados.\n\n"
    )
    _asegurar_fichero_vacio(ruta, cabecera)
    if not ruta.exists():
        return list(_HOME_KPI_DEFAULT)
    try:
        texto = ruta.read_text(encoding="utf-8")
    except OSError:
        return list(_HOME_KPI_DEFAULT)
    ids_validos = {k["id"] for k in _HOME_KPI_CATALOGO}
    out, visto = [], set()
    for linea in texto.splitlines():
        s = linea.strip()
        if not s or s.startswith("#"):
            continue
        if s in ids_validos and s not in visto:
            visto.add(s)
            out.append(s)
        if len(out) >= _HOME_KPI_MAX:
            break
    return out or list(_HOME_KPI_DEFAULT)


def _guardar_home_kpis_empresa(ids):
    if not TICKER_FIJO:
        raise RuntimeError("No hay empresa activa")
    ids_validos = {k["id"] for k in _HOME_KPI_CATALOGO}
    limpios, visto = [], set()
    for i in (ids or []):
        s = str(i).strip()
        if s in ids_validos and s not in visto:
            visto.add(s)
            limpios.append(s)
        if len(limpios) >= _HOME_KPI_MAX:
            break
    if not limpios:
        limpios = list(_HOME_KPI_DEFAULT)
    carpeta = _ROOT_DIR / "Empresas" / TICKER_FIJO
    carpeta.mkdir(parents=True, exist_ok=True)
    ruta = carpeta / "home_kpis.txt"
    cabecera = (
        "# KPIs mostrados en el dashboard del Inicio.\n"
        "# Un identificador por línea (ver Personalizar en el Inicio para el catálogo).\n"
        f"# Máximo {_HOME_KPI_MAX} seleccionados.\n\n"
    )
    ruta.write_text(cabecera + "\n".join(limpios) + "\n", encoding="utf-8")
    return limpios


def _serie_para_kpi(kpi_def, periodos, labels, datos):
    """Devuelve la serie cronológica (antiguo → reciente) para un KPI del
    catálogo. Devuelve None si la fuente no tiene datos."""
    if kpi_def["fuente"] == "periodos":
        return [p.get(kpi_def["campo"]) for p in periodos]
    if kpi_def["fuente"] == "cashflow":
        cf_block = (datos.get("estados") or {}).get("cashflow") or {}
        cf_filas = cf_block.get("filas") or []
        fila = next(
            (f for f in cf_filas if (f.get("concepto") or "").startswith(kpi_def["campo"])),
            None,
        )
        if not fila:
            return [None] * len(labels)
        valores = fila.get("valores") or []
        serie = list(reversed(valores))[-len(labels):]
        if len(serie) < len(labels):
            serie = [None] * (len(labels) - len(serie)) + serie
        return serie
    return [None] * len(labels)


def _resumen_dashboard_home(datos, kpis_ids=None):
    """Franja compacta para la home. Las tarjetas KPI son configurables
    (hasta _HOME_KPI_MAX elementos del catálogo). El resto de secciones
    (evolución, composición, labels) es fijo.

    Devuelve None si no hay datos suficientes.
    """
    if not datos:
        return None
    periodos_crudo = datos.get("periodos") or []
    if not periodos_crudo:
        return None
    # Yahoo entrega los periodos del más reciente al más antiguo. Para pintar
    # un sparkline cronológico los invertimos (antiguo → reciente) y cortamos
    # a los últimos 5.
    periodos = list(reversed(periodos_crudo[:5]))
    labels = [str(p.get("periodo", ""))[:4] for p in periodos]

    def _delta_yoy(serie):
        if len(serie) < 2:
            return None
        v, prev = serie[-1], serie[-2]
        if v is None or prev is None or prev == 0:
            return None
        return round((v - prev) / abs(prev) * 100, 1)

    # Resuelve la selección de KPIs: si no se pasa, se lee del fichero.
    if kpis_ids is None:
        kpis_ids = _cargar_home_kpis_empresa()
    catalogo_by_id = {k["id"]: k for k in _HOME_KPI_CATALOGO}

    tarjetas = []
    for kid in kpis_ids:
        kdef = catalogo_by_id.get(kid)
        if not kdef:
            continue
        serie = _serie_para_kpi(kdef, periodos, labels, datos)
        actual = serie[-1] if serie else None
        anterior = serie[-2] if len(serie) >= 2 else None
        tarjetas.append({
            "id": kdef["id"],
            "titulo": kdef["titulo"],
            "serie": serie,
            "actual": actual,
            "anterior": anterior,
            "delta": _delta_yoy(serie),
            "color": kdef["color"],
        })

    ultimo = periodos[-1] if periodos else {}

    # Waterfall P&L del último ejercicio: de Ingresos a Beneficio neto,
    # pasando por los subtotales clave. Cada paso lleva tipo:
    #   total     = barra absoluta (ingresos, beneficio_bruto, ebit, beneficio_neto)
    #   negativo  = resta sobre el acumulado
    #   positivo  = suma sobre el acumulado
    def _n(x):
        try:
            return float(x) if x is not None else None
        except (TypeError, ValueError):
            return None
    ing_u = _n(ultimo.get("ingresos"))
    waterfall = []
    if ing_u and ing_u > 0:
        cv = _n(ultimo.get("coste_ventas")) or 0
        bruto = _n(ultimo.get("margen_bruto"))
        if bruto is None:
            bruto = ing_u - cv
        go = _n(ultimo.get("gastos_operativos")) or 0
        ebit = _n(ultimo.get("ebit"))
        if ebit is None:
            ebit = bruto - go
        res_fin = _n(ultimo.get("resultado_financiero_neto")) or 0
        imp = _n(ultimo.get("impuestos")) or 0
        bn = _n(ultimo.get("beneficio_neto"))
        if bn is None:
            bn = ebit + res_fin - imp
        waterfall = [
            {"label": "Ingresos",         "valor": ing_u, "tipo": "total"},
            {"label": "Coste de ventas",  "valor": abs(cv), "tipo": "negativo"},
            {"label": "Beneficio bruto",  "valor": bruto, "tipo": "total"},
            {"label": "Gastos operativos","valor": abs(go), "tipo": "negativo"},
            {"label": "EBIT",             "valor": ebit, "tipo": "total"},
        ]
        if abs(res_fin) > 0:
            waterfall.append({
                "label": "Resultado financiero",
                "valor": abs(res_fin),
                "tipo": "positivo" if res_fin >= 0 else "negativo",
            })
        if imp:
            waterfall.append({"label": "Impuestos", "valor": abs(imp), "tipo": "negativo"})
        waterfall.append({"label": "Beneficio neto", "valor": bn, "tipo": "total"})

    # Composición P&L (compatibilidad con el panel ejecutivo imprimible).
    # Es una partición de los ingresos en los bloques de gasto + el beneficio
    # neto resultante, para un pie chart donde la suma ≈ ingresos.
    composicion = []
    if ing_u and ing_u > 0:
        _cv = abs(_n(ultimo.get("coste_ventas")) or 0)
        _go = abs(_n(ultimo.get("gastos_operativos")) or 0)
        _imp = abs(_n(ultimo.get("impuestos")) or 0)
        _bn = _n(ultimo.get("beneficio_neto"))
        if _bn is None:
            _bn = ing_u - _cv - _go - _imp
        composicion = [
            {"label": "Coste de ventas",   "valor": _cv},
            {"label": "Gastos operativos", "valor": _go},
            {"label": "Impuestos",         "valor": _imp},
            {"label": "Beneficio neto",    "valor": max(_bn, 0)},
        ]
        composicion = [s for s in composicion if (s.get("valor") or 0) > 0]

    return {
        "labels": labels,
        "moneda": datos.get("moneda") or "",
        "periodo_ultimo": labels[-1] if labels else "",
        "periodo_anterior": labels[-2] if len(labels) >= 2 else "",
        "tarjetas": tarjetas,
        "kpis_disponibles": _HOME_KPI_CATALOGO,
        "kpis_seleccionados": kpis_ids,
        "margenes_ultimo": {
            "Bruto": ultimo.get("pct_margen_bruto"),
            "EBITDA": ultimo.get("pct_ebitda"),
            "Neto": ultimo.get("pct_beneficio_neto"),
        },
        # Datos para el chart grande (evolución 5 años).
        "evolucion": {
            "labels": labels,
            "ingresos": [p.get("ingresos") for p in periodos],
            "beneficio_neto": [p.get("beneficio_neto") for p in periodos],
        },
        # Waterfall P&L del último FY (reemplaza el antiguo pie de composición)
        "waterfall_pyg": waterfall,
        # Pie de composición P&L (usado por el panel ejecutivo imprimible)
        "composicion_pyg": composicion,
    }


@app.route("/_api/home/kpis-catalogo", methods=["GET"])
def _api_home_kpis_catalogo():
    """Devuelve el catálogo de KPIs seleccionables + la selección actual."""
    from flask import jsonify
    return jsonify({
        "ok": True,
        "catalogo": _HOME_KPI_CATALOGO,
        "seleccionados": _cargar_home_kpis_empresa() if TICKER_FIJO else list(_HOME_KPI_DEFAULT),
        "max": _HOME_KPI_MAX,
    })


@app.route("/_api/home/kpis", methods=["POST"])
def _api_home_kpis_guardar():
    """Guarda la selección de KPIs del home para la empresa activa."""
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    ids = data.get("ids")
    if not isinstance(ids, list):
        return jsonify({"ok": False, "error": "'ids' debe ser un array."}), 400
    if len(ids) > _HOME_KPI_MAX:
        return jsonify({"ok": False, "error": f"Máximo {_HOME_KPI_MAX} KPIs seleccionados."}), 400
    try:
        limpios = _guardar_home_kpis_empresa(ids)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "seleccionados": limpios})


def _render_secciones_para_resultado(nota):
    """Convierte una memoria Markdown en la estructura que espera la plantilla."""
    secciones_asignadas, pendientes = segmentar_y_asignar(nota)
    secciones_html = []
    for sec in secciones_asignadas:
        body_html = markdown.markdown(
            sec.get("body", ""),
            extensions=["tables", "fenced_code", "sane_lists"],
        )
        secciones_html.append({
            "title": sec.get("title"),
            "body_html": body_html,
            "charts": sec.get("charts", []),
        })
    return secciones_html, pendientes


# Cache (a nivel proceso) de los datos de Yahoo del TICKER_FIJO, para evitar
# pegar a yfinance en cada navegación dentro de la misma sesión.
_TICKER_FIJO_DATOS = {"ticker": None, "datos": None}

# Índice RAG global por ticker (en proceso). Se construye al arrancar la app
# y al refrescar el ticker fijado. Si el ticker no tiene corpus, el índice
# está vacío y _resolver_correo_ir simplemente no inyecta fragmentos.
_RAG_INDEX = {
    "ticker": None,
    "index": None,
    "en_construccion": False,
    "progreso": "",
    "completado_en": None,
}


def _construir_rag_si_procede(forzar: bool = False):
    """Construye el índice RAG para TICKER_FIJO de forma SÍNCRONA.

    Mantenido para compatibilidad (caso `python app.py META --recrawl`),
    pero por defecto usa `_construir_rag_async` desde el flujo web.
    """
    if not TICKER_FIJO:
        return None
    if (not forzar and _RAG_INDEX["ticker"] == TICKER_FIJO
            and _RAG_INDEX["index"] is not None):
        return _RAG_INDEX["index"]
    try:
        idx = _rag.indexar_ticker(TICKER_FIJO, forzar=forzar)
        _RAG_INDEX["ticker"] = TICKER_FIJO
        _RAG_INDEX["index"] = idx
        _RAG_INDEX["en_construccion"] = False
        _RAG_INDEX["progreso"] = f"OK · {len(idx.chunks)} fragmentos"
        return idx
    except Exception as e:
        _logging.getLogger("dfin.rag").exception("Fallo construyendo RAG: %s", e)
        _RAG_INDEX["en_construccion"] = False
        _RAG_INDEX["progreso"] = f"Error: {e}"
        return None


def _construir_rag_async(forzar: bool = False, relanzar: bool = False):
    """Lanza la indexación RAG en un hilo separado para no bloquear la UI.

    El usuario puede usar la app inmediatamente; el RAG estará vacío hasta
    que termine la indexación, momento en que entran en juego los chunks.
    El endpoint `/rag/status` permite al frontend mostrar progreso.

    `forzar=True` ignora la caché y reconstruye desde cero (lento).
    `relanzar=True` salta el atajo "ya está indexado" — la caché incremental
    detecta lo nuevo o modificado y reusa lo demás. Usado por el botón
    "Recargar documentos" del módulo de Consulta Documental.
    """
    if not TICKER_FIJO:
        return
    ticker_objetivo = TICKER_FIJO
    if (not forzar and not relanzar
            and _RAG_INDEX["ticker"] == ticker_objetivo
            and _RAG_INDEX["index"] is not None):
        return  # ya está
    log = _logging.getLogger("dfin.rag")
    _RAG_INDEX["en_construccion"] = True
    _RAG_INDEX["progreso"] = f"Iniciando indexación de {ticker_objetivo}…"
    log.info("Lanzando indexación RAG asíncrona de %s", ticker_objetivo)

    def _trabajo():
        try:
            idx = _rag.indexar_ticker(ticker_objetivo, forzar=forzar)
            # Si el usuario cambió a otra empresa mientras tanto, descartamos.
            if TICKER_FIJO != ticker_objetivo:
                log.info(
                    "RAG de %s descartado: usuario cambió a %s",
                    ticker_objetivo, TICKER_FIJO,
                )
                return
            _RAG_INDEX["ticker"] = ticker_objetivo
            _RAG_INDEX["index"] = idx
            _RAG_INDEX["progreso"] = f"OK · {len(idx.chunks)} fragmentos"
            import time as _t
            _RAG_INDEX["completado_en"] = _t.time()
            log.info(
                "RAG asíncrono de %s terminado: %d chunks",
                ticker_objetivo, len(idx.chunks),
            )
        except Exception as e:
            log.exception("Fallo en indexación asíncrona de %s: %s",
                          ticker_objetivo, e)
            _RAG_INDEX["progreso"] = f"Error: {e}"
        finally:
            _RAG_INDEX["en_construccion"] = False

    t = _threading.Thread(
        target=_trabajo, daemon=True, name=f"rag-{ticker_objetivo}",
    )
    t.start()


def _cargar_datos_ticker_fijo():
    if not TICKER_FIJO:
        return None
    if not _empresa_cotiza():
        return None
    if _TICKER_FIJO_DATOS.get("ticker") == TICKER_FIJO and _TICKER_FIJO_DATOS.get("datos"):
        return _TICKER_FIJO_DATOS["datos"]
    datos = obtener_datos_financieros(_ticker_yahoo())
    _TICKER_FIJO_DATOS["ticker"] = TICKER_FIJO
    _TICKER_FIJO_DATOS["datos"] = datos
    if datos and datos.get("nombre"):
        _BRANDING["empresa"] = datos["nombre"]
        _BRANDING["tenant_sufijo"] = datos["nombre"]
    return datos


def _listar_informes_descargados():
    """Devuelve la lista de informes guardados en Empresas/{TICKER}/descargas/.

    Cada item: {nombre, tamano_kb, fecha, url, extension}. Lista vacía si no
    hay TICKER_FIJO o la carpeta aún no existe / está vacía.
    """
    from datetime import datetime as _dt
    import urllib.parse as _up
    d = _dir_descargas_ticker()
    items = []
    if d and d.exists():
        def _mtime(p):
            try:
                return p.stat().st_mtime
            except OSError:
                return 0.0
        for ruta in sorted(d.iterdir(), key=_mtime, reverse=True):
            if ruta.suffix.lower() not in (".docx", ".pdf"):
                continue
            try:
                stat = ruta.stat()
            except OSError:
                continue
            items.append({
                "nombre": ruta.name,
                "tamano_kb": round(stat.st_size / 1024, 1),
                "fecha": _dt.fromtimestamp(stat.st_mtime).strftime("%d/%m/%Y %H:%M"),
                "url": "/descargar-archivado/" + _up.quote(ruta.name),
                "extension": ruta.suffix.lstrip(".").upper(),
            })
    return items


@app.route("/analisis/exportar-datos", methods=["POST"])
def analisis_exportar_datos():
    """Exporta los datos crudos de Yahoo a tres ficheros .txt (delimitados
    por ';') empaquetados en un ZIP:
      - estado_ingresos.txt
      - balance_general.txt
      - flujo_de_caja.txt
    Solo años cerrados (filtra TTM si llegara). No requiere dependencias
    externas: usa zipfile de la stdlib.
    """
    cache_id = request.form.get("cache_id", "").strip()
    entry = _download_cache.get(cache_id) if cache_id else None
    if not entry or not entry.get("datos"):
        return ("Sesión caducada. Recarga la pantalla con los datos de Yahoo.", 400)

    datos = entry["datos"]
    estados = (datos.get("estados") or {})
    moneda = datos.get("moneda") or ""
    nombre = datos.get("nombre") or ""
    ticker = (datos.get("ticker") or "").upper()

    ficheros = [
        ("income_statement", "estado_ingresos.txt",  "Estado de Ingresos"),
        ("balance_sheet",    "balance_general.txt",  "Balance General"),
        ("cashflow",         "flujo_de_caja.txt",    "Flujo de Caja"),
    ]

    def _es_ttm(p):
        if p is None:
            return False
        s = str(p).strip().upper()
        return s == "TTM" or s.startswith("TTM")

    def _fmt_celda(v):
        # Vacío si no hay dato. Punto decimal; sin separador de miles para que
        # Excel al importar por ";" lo detecte como numérico limpio.
        if v is None:
            return ""
        if isinstance(v, (int, float)):
            # Enteros sin decimales, floats con hasta 2
            if float(v).is_integer():
                return str(int(v))
            return f"{v:.2f}"
        return str(v)

    def _escape(cell):
        # ';' / salto de línea / comillas: envolver en comillas y escapar
        s = str(cell)
        if any(ch in s for ch in [';', '\n', '\r', '"']):
            s = s.replace('"', '""')
            return f'"{s}"'
        return s

    def _construir_txt(clave, titulo):
        bloque = estados.get(clave) or {}
        periodos = bloque.get("periodos") or []
        filas = bloque.get("filas") or []

        indices_validos = [i for i, p in enumerate(periodos) if not _es_ttm(p)]
        periodos_ok = [periodos[i] for i in indices_validos]

        cabecera_meta = (
            f"# {titulo}\n"
            f"# Empresa: {nombre} ({ticker})\n"
            + (f"# Moneda: {moneda}\n" if moneda else "")
            + f"# Generado: {_dt_now().strftime('%Y-%m-%d %H:%M')}\n"
            f"# Separador de campos: ';'\n"
            f"# Nota: solo se exportan años cerrados (TTM se excluye).\n"
            "\n"
        )

        encabezados = ["Concepto"] + [str(p) for p in periodos_ok]
        lineas = [";".join(_escape(h) for h in encabezados)]
        for fila in filas:
            concepto = fila.get("concepto") or ""
            valores = fila.get("valores") or []
            valores_ok = [valores[i] if i < len(valores) else None for i in indices_validos]
            if not any(v is not None for v in valores_ok):
                continue
            celdas = [_escape(concepto)] + [_escape(_fmt_celda(v)) for v in valores_ok]
            lineas.append(";".join(celdas))
        return cabecera_meta + "\n".join(lineas) + "\n"

    # Construimos el ZIP en memoria. Sin dependencias externas.
    import io, zipfile
    bio = io.BytesIO()
    with zipfile.ZipFile(bio, "w", zipfile.ZIP_DEFLATED) as zf:
        for clave, nombre_fich, titulo in ficheros:
            contenido = _construir_txt(clave, titulo)
            # UTF-8 con BOM para que Excel detecte la codificación al importar.
            zf.writestr(nombre_fich, "﻿" + contenido)
    bio.seek(0)

    fecha = _dt_now().strftime("%Y%m%d")
    filename = f"{ticker or 'datos'}_datos_yahoo_{fecha}.zip"
    return send_file(
        bio,
        as_attachment=True,
        download_name=filename,
        mimetype="application/zip",
    )


def _render_datos_yahoo(datos, modelo, error=None):
    cache_id = str(uuid.uuid4())
    _download_cache[cache_id] = {
        "datos": datos,
        "nota": None,
        "modelo": modelo,
        "instrucciones": "",
        "chat_historial": [],
    }
    return render_template(
        "datos_yahoo.html",
        datos=datos,
        cache_id=cache_id,
        modelo_actual=modelo,
        formatear=formatear_numero,
        escala_para_estado=escala_para_estado,
        formatear_celda_estado=formatear_celda_estado,
        error=error,
        informes_previos=_listar_informes_descargados(),
    )


@app.route("/analisis", methods=["GET", "POST"])
def analisis():
    """Si hay TICKER_FIJO, salta directamente al paso 2 con esa compañía.

    En caso contrario mantiene el flujo en dos pasos: el GET muestra el form
    de selección de ticker y el POST procesa el ticker introducido.
    """
    modelo_default = MODELO_POR_DEFECTO

    # Las empresas no cotizadas no tienen datos en Yahoo: el módulo no aplica.
    if TICKER_FIJO and not _empresa_cotiza():
        from flask import redirect
        return redirect("/")

    if TICKER_FIJO:
        try:
            datos = _cargar_datos_ticker_fijo()
            if datos is None:
                return render_template(
                    "analisis.html",
                    error=(f"No se encontraron datos financieros para el ticker "
                           f"fijado '{TICKER_FIJO}'. Revisa el símbolo bursátil "
                           f"con el que arrancaste la app."),
                    modelo_seleccionado=modelo_default,
                )
            return _render_datos_yahoo(datos, modelo_default)
        except Exception as e:
            return render_template(
                "analisis.html",
                error=f"Error al cargar datos de {TICKER_FIJO}: {e}",
                modelo_seleccionado=modelo_default,
            )

    if request.method == "POST":
        ticker_symbol = request.form.get("ticker", "").strip().upper()
        modelo = _normalizar_modelo(request.form.get("modelo", MODELO_POR_DEFECTO))
        if not ticker_symbol:
            return render_template(
                "analisis.html",
                error="Introduce un ticker válido.",
                modelo_seleccionado=modelo,
            )

        try:
            datos = obtener_datos_financieros(ticker_symbol)
            if datos is None:
                return render_template(
                    "analisis.html",
                    error=f"No se encontraron datos financieros para '{ticker_symbol}'.",
                    modelo_seleccionado=modelo,
                )
            return _render_datos_yahoo(datos, modelo)
        except Exception as e:
            return render_template(
                "analisis.html",
                error=f"Error: {str(e)}",
                modelo_seleccionado=modelo,
            )

    return render_template(
        "analisis.html",
        modelo_seleccionado=MODELO_POR_DEFECTO,
    )


@app.route("/generar_informe", methods=["POST"])
def generar_informe():
    """Paso 2: recibe el configurador y genera el informe narrativo."""
    cache_id = request.form.get("cache_id", "").strip()
    cache_entry = _download_cache.get(cache_id) if cache_id else None
    if not cache_entry:
        return render_template(
            "analisis.html",
            error="La sesión ha expirado. Vuelve a introducir el ticker.",
            modelo_seleccionado=MODELO_POR_DEFECTO,
        )

    datos = cache_entry["datos"]
    modelo = _normalizar_modelo(
        request.form.get("modelo", cache_entry.get("modelo", MODELO_POR_DEFECTO))
    )
    tipo_informe = request.form.get("tipo_informe", "nota_memoria").strip()
    enfoques_pred = request.form.getlist("enfoque_predefinido")
    enfoque_libre = request.form.get("enfoque_libre", "").strip()
    extension = request.form.get("extension", "estandar").strip()
    buscar_noticias = request.form.get("buscar_noticias") in ("1", "on", "true")
    instrucciones = request.form.get("instrucciones", "").strip()

    enfoque_partes = []
    if enfoques_pred:
        enfoque_partes.append("Áreas seleccionadas: " + ", ".join(enfoques_pred) + ".")
    if enfoque_libre:
        enfoque_partes.append(enfoque_libre)
    enfoque = "\n".join(enfoque_partes)

    try:
        nota = generar_nota_memoria(
            datos, modelo,
            instrucciones_usuario=instrucciones,
            permitir_busqueda=buscar_noticias,
            tipo_informe=tipo_informe,
            enfoque=enfoque,
            extension=extension,
        )
    except Exception as e:
        return render_template(
            "datos_yahoo.html",
            datos=datos,
            cache_id=cache_id,
            modelo_actual=modelo,
            formatear=formatear_numero,
            escala_para_estado=escala_para_estado,
            formatear_celda_estado=formatear_celda_estado,
            error=f"Error generando el informe: {e}",
        )

    secciones_html, pendientes = _render_secciones_para_resultado(nota)

    metricas_relevantes = construir_metricas_relevantes(datos, enfoques_pred)

    cache_entry.update({
        "nota": nota,
        "modelo": modelo,
        "instrucciones": instrucciones,
        "chat_historial": [],
        "tipo_informe": tipo_informe,
        "enfoque": enfoque,
        "extension": extension,
    })

    meta_informe = {
        "tipo": tipo_informe,
        "enfoques": enfoques_pred,
        "enfoque_libre": enfoque_libre,
        "extension": extension,
    }

    return render_template(
        "resultado.html",
        datos=datos,
        cache_id=cache_id,
        formatear=formatear_numero,
        graficos=preparar_datos_graficos(datos),
        secciones=secciones_html,
        pendientes=pendientes,
        chart_titulos=_CHART_TITULOS,
        modelo_actual=modelo,
        instrucciones_iniciales=instrucciones,
        busqueda_activa_inicial=buscar_noticias,
        metricas_relevantes=metricas_relevantes,
        meta_informe=meta_informe,
        nombre_sugerido=_nombre_sugerido_informe(datos, meta_informe),
        informes_previos=_listar_informes_descargados(),
    )


@app.route("/chat_memoria", methods=["POST"])
def chat_memoria():
    """Recibe un turno de chat y devuelve la memoria actualizada."""
    from flask import jsonify, render_template

    data = request.get_json(silent=True) or {}
    cache_id = (data.get("cache_id") or "").strip()
    mensaje = (data.get("mensaje") or "").strip()

    cached = _download_cache.get(cache_id)
    if not cached or "datos" not in cached:
        return jsonify({"error": "La sesión ha caducado. Genera la memoria de nuevo."}), 400
    if not mensaje:
        return jsonify({"error": "El mensaje no puede estar vacío."}), 400
    if len(mensaje) > 4000:
        return jsonify({"error": "El mensaje es demasiado largo (máx. 4000 caracteres)."}), 400

    modelo = _normalizar_modelo(data.get("modelo") or cached.get("modelo") or MODELO_POR_DEFECTO)
    buscar_noticias = bool(data.get("buscar_noticias"))
    datos = cached["datos"]
    memoria_actual = cached["nota"]
    historial = cached.setdefault("chat_historial", [])
    instrucciones_iniciales = cached.get("instrucciones", "")

    # Limitar historial a los últimos 10 turnos para contener tokens
    historial_acotado = historial[-10:]

    try:
        respuesta_chat, memoria_nueva, _citas = refinar_memoria_con_chat(
            datos, memoria_actual, historial_acotado, mensaje,
            instrucciones_iniciales, modelo,
            permitir_busqueda=buscar_noticias,
        )
    except Exception as e:
        return jsonify({"error": f"Error al consultar la IA: {str(e)}"}), 500

    # Actualiza el estado en cache
    historial.append({"role": "user", "content": mensaje})
    historial.append({"role": "assistant", "content": respuesta_chat})
    if memoria_nueva:
        cached["nota"] = memoria_nueva

    memoria_para_render = cached["nota"]
    secciones_html, pendientes = _render_secciones_para_resultado(memoria_para_render)

    memoria_fragmento = render_template(
        "_memoria_fragmento.html",
        datos=datos,
        secciones=secciones_html,
        pendientes=pendientes,
        chart_titulos=_CHART_TITULOS,
    )

    return jsonify({
        "chat_reply": respuesta_chat,
        "memoria_html": memoria_fragmento,
        "memoria_updated": memoria_nueva is not None,
    })


@app.route("/comparador", methods=["GET", "POST"])
def comparador():
    if request.method == "POST":
        tickers = []
        for i in range(1, 4):
            t = request.form.get(f"ticker{i}", "").strip().upper()
            if t:
                tickers.append(t)
        modelo = _normalizar_modelo(request.form.get("modelo", MODELO_POR_DEFECTO))

        if len(tickers) < 2:
            return render_template(
                "comparador.html",
                error="Introduce al menos 2 tickers para comparar.",
                modelo_seleccionado=modelo,
            )

        try:
            datos_empresas = []
            errores = []
            for t in tickers:
                datos = obtener_datos_financieros(t)
                if datos is None:
                    errores.append(f"No se encontraron datos para '{t}'")
                else:
                    datos_empresas.append(datos)

            if len(datos_empresas) < 2:
                return render_template(
                    "comparador.html",
                    error="No se pudieron obtener datos suficientes. " + "; ".join(errores),
                    modelo_seleccionado=modelo,
                )

            analisis = generar_analisis_comparativo(datos_empresas, modelo)
            analisis_html = markdown.markdown(analisis, extensions=["tables", "fenced_code", "sane_lists"])

            cache_id = str(uuid.uuid4())
            _download_cache[cache_id] = {
                "datos_empresas": datos_empresas,
                "analisis": analisis,
            }

            return render_template(
                "comparador_resultado.html",
                datos_empresas=datos_empresas,
                analisis=analisis_html,
                errores=errores,
                cache_id=cache_id,
                formatear=formatear_numero,
            )
        except Exception as e:
            return render_template(
                "comparador.html",
                error=f"Error: {str(e)}",
                modelo_seleccionado=modelo,
            )

    return render_template("comparador.html", modelo_seleccionado=MODELO_POR_DEFECTO)



def _decodificar_cabecera(h):
    """Decodifica cabeceras MIME tipo `=?utf-8?B?...?=` a string Unicode."""
    if not h:
        return ""
    from email.header import decode_header as _dh
    out = []
    for trozo, enc in _dh(h):
        if isinstance(trozo, bytes):
            try:
                out.append(trozo.decode(enc or "utf-8", errors="replace"))
            except (LookupError, UnicodeDecodeError):
                out.append(trozo.decode("utf-8", errors="replace"))
        else:
            out.append(trozo)
    return "".join(out)


def _limpiar_disclaimer_correo(cuerpo):
    """Corta los disclaimers legales del final del correo.

    Detecta el primer "punto de corte" típico (separadores largos de
    guiones, líneas de subrayados, o frases canónicas de cláusulas de
    confidencialidad) y devuelve sólo el texto anterior. Si no encuentra
    nada, devuelve el cuerpo intacto.
    """
    if not cuerpo:
        return cuerpo
    # Separadores: 8 o más guiones, em-dashes o subrayados consecutivos en
    # una línea. Cubre los típicos `-----`, `———`, `_____`.
    patrones = [
        r"\n[ \t]*[-–—]{8,}[ \t]*\n",
        r"\n[ \t]*_{8,}[ \t]*\n",
        r"\n[ \t]*\*{8,}[ \t]*\n",
        r"\n[ \t]*={8,}[ \t]*\n",
        # Frases inequívocas de disclaimer; cortamos justo antes.
        r"\n(?=[ \t]*(?:Este (?:mensaje|correo|e-?mail|email)"
        r"|AVISO LEGAL|AVISO DE CONFIDENCIALIDAD|CONFIDENCIALIDAD"
        r"|CL[ÁA]USULA DE CONFIDENCIALIDAD"
        r"|PROTECCI[ÓO]N DE DATOS"
        r"|This (?:message|e-?mail|email)"
        r"|CONFIDENTIAL(?:ITY)? NOTICE"
        r"|DISCLAIMER)[\s\S]{0,200}"
        r"(?:confidencial|destinatari|recipient|exclusiv|legal|privacy))",
    ]
    indices = []
    for p in patrones:
        m = re.search(p, cuerpo, flags=re.IGNORECASE)
        if m:
            indices.append(m.start())
    if not indices:
        return cuerpo
    corte = min(indices)
    return cuerpo[:corte].rstrip()


def _html_a_texto(html):
    """Conversión rudimentaria HTML → texto plano."""
    txt = re.sub(r"(?i)<br\s*/?>", "\n", html)
    txt = re.sub(r"(?i)</p>", "\n\n", txt)
    txt = re.sub(r"<[^>]+>", "", txt)
    txt = re.sub(r"\n{3,}", "\n\n", txt)
    return txt.strip()


_GMAIL_CACHE = {}

# Memoria en proceso de los correos ya respondidos durante esta sesión de la
# app. Clave estable: Message-ID del correo entrante (cambia entre apps, no
# entre re-aperturas del módulo). Si por algún motivo falta el Message-ID,
# se cae al id de IMAP. Se pierde al reiniciar la app, que es exactamente
# la semántica que pide el usuario ("memoria por sesión").
_IR_ENVIADOS = {}  # {clave: {timestamp, destinatario_nombre, destinatario_email, asunto, cuerpo}}
_IR_CONVERSACIONES = {}  # {clave: [{role, content, ts}, ...]}


def _clave_envio(correo):
    """Devuelve la clave estable para registrar un correo enviado."""
    return (correo.get("_message_id") or "").strip() or correo.get("id", "")


# --- Persistencia de memoria IR (capa 1 enviados + capa 2 conversaciones) -

def _dir_memoria_ir():
    if not TICKER_FIJO:
        return None
    d = _ROOT_DIR / "Empresas" / TICKER_FIJO / "memoria"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ruta_memoria_enviados():
    d = _dir_memoria_ir()
    return d / "enviados.json" if d else None


def _ruta_memoria_conversaciones():
    d = _dir_memoria_ir()
    return d / "conversaciones.json" if d else None


def _escribir_json_atomico(ruta, data):
    """Escribe JSON con un swap atómico (.tmp → rename) para evitar corrupciones."""
    import json as _json
    tmp = ruta.with_suffix(ruta.suffix + ".tmp")
    tmp.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ruta)


def _cargar_memoria_ir():
    """Carga enviados.json y conversaciones.json (si existen) a memoria."""
    import json as _json
    ruta_env = _ruta_memoria_enviados()
    if ruta_env and ruta_env.exists():
        try:
            data = _json.loads(ruta_env.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _IR_ENVIADOS.clear()
                _IR_ENVIADOS.update(data)
                _logging.getLogger("dfin.ir.memoria").info(
                    "Memoria de enviados cargada: %d correos", len(_IR_ENVIADOS),
                )
        except Exception as e:
            _logging.getLogger("dfin.ir.memoria").warning("enviados.json ilegible: %s", e)
    ruta_conv = _ruta_memoria_conversaciones()
    if ruta_conv and ruta_conv.exists():
        try:
            data = _json.loads(ruta_conv.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                _IR_CONVERSACIONES.clear()
                _IR_CONVERSACIONES.update(data)
                _logging.getLogger("dfin.ir.memoria").info(
                    "Memoria de conversaciones cargada: %d hilos", len(_IR_CONVERSACIONES),
                )
        except Exception as e:
            _logging.getLogger("dfin.ir.memoria").warning("conversaciones.json ilegible: %s", e)


def _persistir_enviados():
    ruta = _ruta_memoria_enviados()
    if not ruta:
        return
    try:
        _escribir_json_atomico(ruta, _IR_ENVIADOS)
    except Exception as e:
        _logging.getLogger("dfin.ir.memoria").warning("No se pudo persistir enviados.json: %s", e)


def _persistir_conversaciones():
    ruta = _ruta_memoria_conversaciones()
    if not ruta:
        return
    try:
        _escribir_json_atomico(ruta, _IR_CONVERSACIONES)
    except Exception as e:
        _logging.getLogger("dfin.ir.memoria").warning("No se pudo persistir conversaciones.json: %s", e)


def _mensaje_error_gmail(e, accion="leer la bandeja de"):
    """Traduce una excepción de IMAP/SMTP a un mensaje claro y accionable."""
    texto = str(e).strip() or e.__class__.__name__
    bajo = texto.lower()
    es_red = isinstance(e, (TimeoutError, OSError)) or any(
        s in bajo for s in (
            "timed out", "10060", "10061", "getaddrinfo", "failed to respond",
            "no se pudo conectar", "connection", "network is unreachable",
            "name or service not known", "temporary failure in name resolution",
        )
    )
    if es_red:
        return (
            f"No se pudo conectar con el servidor de Gmail para {accion} correos "
            "(imap.gmail.com:993 / smtp.gmail.com:465). Esto NO es un problema de "
            "credenciales, sino de red: normalmente un cortafuegos, antivirus, proxy "
            "o red corporativa/VPN está bloqueando el puerto. Qué probar: 1) conéctate "
            "desde otra red (p. ej. compartiendo datos del móvil) para descartar el "
            "bloqueo; 2) revisa el firewall/antivirus del equipo; 3) si estás en una "
            "red de empresa, pide a IT que permita el acceso saliente a "
            "imap.gmail.com:993 y smtp.gmail.com:465."
        )
    if "authenticationfailed" in bajo or "invalid credentials" in bajo or "username and password not accepted" in bajo:
        return (
            "Gmail rechazó las credenciales. Revisa GMAIL_USER y GMAIL_APP_PASSWORD en "
            "el archivo .env: la contraseña debe ser una «contraseña de aplicación» de "
            "16 caracteres generada en tu cuenta de Google, no la contraseña normal del "
            "correo."
        )
    return f"No se pudo {accion} Gmail: {texto}"


def _leer_bandeja_gmail(prefijo, horas_max=24, limite=50):
    """Lee la INBOX de Gmail por IMAP, filtra y devuelve correos.

    Filtros:
    - Asunto que EMPIEZA por `prefijo` (case-insensitive).
    - Recibidos en las últimas `horas_max` horas (medido en hora UTC con
      precisión real; IMAP solo permite filtrar por día, por lo que el
      filtro fino se aplica después).
    """
    log_bandeja = _logging.getLogger("dfin.ir.bandeja")
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        log_bandeja.warning("Lectura Gmail abortada: faltan credenciales")
        raise RuntimeError(
            "Faltan GMAIL_USER y/o GMAIL_APP_PASSWORD en el archivo .env"
        )

    import imaplib
    import email as _emaillib
    from email.utils import parseaddr, parsedate_to_datetime
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    import time as _time

    desde = _dt.now(_tz.utc) - _td(hours=horas_max)
    desde_imap_dia = desde.strftime("%d-%b-%Y")
    _t0 = _time.time()

    correos = []
    with imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20) as M:
        M.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        M.select("INBOX")
        criterio = f'(SUBJECT "{prefijo}" SINCE "{desde_imap_dia}")'
        status, data = M.search(None, criterio)
        if status != "OK" or not data or not data[0]:
            return []
        ids = data[0].split()
        for num in reversed(ids[-limite:]):
            status, msg_data = M.fetch(num, "(RFC822)")
            if status != "OK" or not msg_data or not msg_data[0]:
                continue
            msg = _emaillib.message_from_bytes(msg_data[0][1])

            # Fecha del correo
            try:
                fecha = parsedate_to_datetime(msg.get("Date", ""))
                if fecha.tzinfo is None:
                    fecha = fecha.replace(tzinfo=_tz.utc)
            except (TypeError, ValueError):
                fecha = None
            if fecha and fecha < desde:
                continue  # más viejo de lo permitido

            subject = _decodificar_cabecera(msg.get("Subject", ""))
            if not subject.upper().startswith(prefijo.upper()):
                continue

            from_nombre_raw, from_email = parseaddr(msg.get("From", ""))
            from_nombre = _decodificar_cabecera(from_nombre_raw) or from_email

            # Cuerpo: preferimos text/plain; fallback a HTML stripped.
            cuerpo = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                        payload = part.get_payload(decode=True) or b""
                        cuerpo = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                        break
                if not cuerpo:
                    for part in msg.walk():
                        if part.get_content_type() == "text/html":
                            payload = part.get_payload(decode=True) or b""
                            html = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                            cuerpo = _html_a_texto(html)
                            break
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    cuerpo = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")

            # Limpiamos el prefijo del asunto para no repetirlo en el "Re:".
            asunto_limpio = subject
            if asunto_limpio.upper().startswith(prefijo.upper()):
                asunto_limpio = asunto_limpio[len(prefijo):].lstrip(" :-—|")
            if not asunto_limpio:
                asunto_limpio = subject

            # El perfil del remitente lo clasificará la IA al pulsar
            # "Resolver con IA"; aquí dejamos un placeholder neutro.
            categoria = "Bandeja Gmail · Por clasificar"
            perfil = "Perfil del inversor pendiente de clasificación por IA"

            correos.append({
                "id": f"gmail-{num.decode()}",
                "remitente_nombre": (from_nombre or "").strip(),
                "remitente_email": (from_email or "").strip(),
                "remitente_perfil": perfil,
                "asunto": asunto_limpio.strip(),
                "categoria": categoria,
                "cuerpo": _limpiar_disclaimer_correo((cuerpo or "").strip()),
                "_message_id": msg.get("Message-ID", ""),
                "_fecha": fecha.strftime("%d/%m/%Y %H:%M") if fecha else "",
            })
    log_bandeja.info(
        "Gmail leído: %d correos coincidentes (prefijo='%s', %dh, %.2fs)",
        len(correos), prefijo, horas_max, _time.time() - _t0,
    )
    return correos


def _enviar_correo_smtp(destinatario_email, destinatario_nombre, asunto,
                        cuerpo, in_reply_to=None):
    """Envía un correo real vía SMTP de Gmail (SSL en :465)."""
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        raise RuntimeError(
            "Faltan GMAIL_USER y/o GMAIL_APP_PASSWORD para enviar el correo."
        )
    import smtplib
    from email.mime.text import MIMEText
    from email.utils import formataddr, formatdate, make_msgid

    msg = MIMEText(cuerpo or "", "plain", "utf-8")
    remite = f"IR — {_BRANDING.get('empresa') or 'Equipo de IR'}"
    msg["From"] = formataddr((remite, GMAIL_USER))
    msg["To"] = formataddr((destinatario_nombre or "", destinatario_email))
    msg["Subject"] = asunto or ""
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid()
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to

    log_smtp = _logging.getLogger("dfin.ir.enviar")
    import time as _t
    _t0 = _t.time()
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as server:
            server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            server.send_message(msg)
    except Exception as e:
        log_smtp.exception(
            "Fallo enviando a %s (asunto=%r): %s",
            destinatario_email, asunto, e,
        )
        raise
    log_smtp.info(
        "Correo enviado a %s (asunto=%r, %.2fs)",
        destinatario_email, (asunto or "")[:80], _t.time() - _t0,
    )



def _resolver_correo_ir(correo, datos, modelo=None, fuentes_activas=None):
    """Pide al modelo un borrador de respuesta para un correo de IR.

    `fuentes_activas` controla qué fuentes se inyectan al prompt. Estructura:
        {
            "lineas": bool,
            "docs": bool,
            "docs_ficheros": [str, ...]  # nombres de fichero permitidos
            "web": bool,
            "yahoo": bool,
            "websearch": bool,
        }
    Si es None, se asume "todas activas".
    """
    if fuentes_activas is None:
        fuentes_activas = {"lineas": True, "docs": True, "web": True,
                            "yahoo": True, "websearch": True, "docs_ficheros": None}
    modelo = _normalizar_modelo(modelo or MODELO_POR_DEFECTO)
    empresa = _BRANDING.get("empresa") or TICKER_FIJO or "la compañía"
    ticker = TICKER_FIJO or ""
    tabla = _texto_datos_para_prompt(datos) if datos else "(no hay datos financieros disponibles en este momento)"

    prompt = f"""Eres el equipo de Relación con Stakeholders de {empresa} ({ticker}).
Acabas de recibir el siguiente correo electrónico de un inversor.

[CORREO RECIBIDO]
De: {correo['remitente_nombre']} <{correo['remitente_email']}>
Perfil del remitente: {correo['remitente_perfil']}
Asunto: {correo['asunto']}

Cuerpo:
{correo['cuerpo']}
[FIN DEL CORREO]

IDIOMA DE SALIDA (no negociable):
- Todo el JSON que devuelvas, incluidos `cuerpo_respuesta`, `respuesta_chat`,
  `nota_interna` y `perfil_estimado`, debe estar en ESPAÑOL DE ESPAÑA
  (castellano). Aplica aunque los documentos corporativos, las páginas web
  crawleadas, las búsquedas web o los datos de Yahoo Finance estén en
  inglés u otro idioma: tu trabajo es traducir y redactar en castellano.
  Nombres propios (productos, segmentos, ejecutivos) se mantienen en el
  original; el resto en español. Cifras siempre en formato europeo
  (separador de miles ".", decimales ",").

REGLAS DE OPERACIÓN (críticas, NO te desvíes):

PRIORIDAD ESTRICTA DE FUENTES (de mayor a menor confianza):
  A. LÍNEAS MAESTRAS DEL EQUIPO DE IR (si aparecen al inicio del prompt):
     son directrices internas no negociables sobre cómo responder. Tienen
     PRIORIDAD ABSOLUTA: si entran en conflicto con cualquier otra fuente,
     gana la línea maestra. Toda respuesta debe estar alineada con ellas.
  B. FRAGMENTOS DE DOCUMENTACIÓN CORPORATIVA (PDFs locales + crawl de la
     web corporativa): extractos literales de informes anuales, política
     de dividendos, presentaciones a inversores. Si la respuesta está
     aquí, úsala con preferencia sobre Yahoo y la web abierta.
  C. Datos de Yahoo Finance (cuenta de resultados, balance, cashflow).
  D. Búsqueda web abierta (solo para datos prospectivos/coyunturales que
     no estén en A, B ni C, o para confirmar lo encontrado).
La cita de fuentes va EN `nota_interna`, NUNCA en `cuerpo_respuesta`.

0. Si el cuerpo del correo termina con un separador de guiones, asteriscos o
   subrayados largos seguido de un aviso legal (frases tipo "Este mensaje va
   dirigido…", "AVISO LEGAL", "CONFIDENCIAL", "DISCLAIMER", "This message is
   intended only…"), IGNÓRALO POR COMPLETO: no es parte de la consulta, es
   la firma legal de la empresa del remitente. Trabaja únicamente con lo que
   viene ANTES de esa frontera.

1. Tu ÚNICA salida válida es el objeto JSON descrito al final. NUNCA escribas
   razonamiento, cálculos intermedios, "I'll search", "let me think", "Tengo
   todos los datos necesarios", "Procedo ahora", "CÁLCULOS INTERNOS", notas,
   comentarios o cualquier otro texto fuera del JSON. El primer carácter de
   tu salida debe ser '{{' y el último '}}'.

2. CLASIFICA al remitente como "minorista" (particular sin tecnicismos) o
   "mayorista" (profesional institucional con tono técnico).

3. Decide si puedes responder la consulta. ANTES de declararte incapaz,
   tienes que examinar a fondo los datos PÚBLICOS de Yahoo Finance que se
   adjuntan al final del prompt (los 3 estados completos: cuenta de
   resultados, balance y cashflow). Muchas consultas no piden un dato
   literal sino un RATIO o una DERIVADA que tienes que CALCULAR tú mismo
   sumando, restando o dividiendo líneas individuales del estado. Algunos
   ejemplos típicos (no exhaustivos):
     · Deuda Neta = "Deuda total" − "Efectivo y equivalentes" (o usar
       directamente "Deuda neta" si está disponible).
     · Deuda Neta / EBITDA = Deuda Neta / EBITDA del mismo ejercicio.
     · Flujo de Caja Libre (FCF) = "Flujo de caja operativo" + CAPEX
       (CAPEX viene con signo negativo, por eso se suma). Si "Flujo de
       caja libre" aparece como línea, úsala directamente.
     · Conversión EBITDA → FCF = FCF / EBITDA (en %).
     · CAPEX % de ingresos = |CAPEX| / Ingresos totales (en %).
     · ROE = Beneficio neto / Patrimonio neto.
     · ROA = Beneficio neto / Activos totales.
     · Crecimiento interanual = (valor actual − anterior) / anterior.
     · Margen bruto / operativo / neto = la línea correspondiente / Ingresos.
     · Pay-out = Dividendos pagados / Beneficio neto.
   SOLO si después de revisar a fondo los estados no puedes derivar la
   métrica pedida (porque genuinamente no está ni es derivable), entonces
   declararte incapaz.

   IMPORTANTE — DATOS FUTUROS / PROSPECTIVOS: si la consulta se refiere a
   guidance, previsiones, próximos resultados, próximas adquisiciones,
   estimaciones de analistas, cambios futuros en dividendo, próximo
   earnings call, calendario corporativo, o cualquier información sobre
   PERIODOS AÚN NO REPORTADOS, NO la busques en Yahoo Finance (esos datos
   históricos no la contienen). USA OBLIGATORIAMENTE la búsqueda web para
   localizar comunicados oficiales, notas de prensa o consensos de
   analistas recientes sobre {empresa}. Si pese a la búsqueda no
   encuentras información pública verificable, entonces declárate incapaz.

4. SI PUEDES responder con datos suficientes y verificables (literales o
   calculados a partir de los estados):
   - Redacta un BORRADOR PROFESIONAL adecuado al perfil clasificado.
   - Minorista: lenguaje claro y didáctico, evita tecnicismos.
   - Mayorista: tono técnico, conciso, cifras exactas con unidades.
   - Cifras concretas y exactas de los datos provistos, formato europeo
     (separador de miles ".", decimal ",").
   - Si la cifra es derivada, indica brevemente la fórmula entre paréntesis
     la primera vez que la usas, p. ej. "1,8x (Deuda Neta / EBITDA, con
     Deuda Neta = 56.950 M USD)".
   - El cuerpo es **íntegramente texto redactado en prosa**. PROHIBIDO usar
     tablas markdown, tablas ASCII, símbolos `|`, `---`, columnas alineadas
     con espacios, esquemas, bullets en formato de columnas, ni cualquier
     formato tabular: en un correo electrónico quedan mal y se rompen.
     Todo lo que quieras transmitir va en frases y, si necesitas enumerar,
     usa frases tipo "el ratio X fue 2,3 en 2024 frente a 1,9 en 2023" o
     listas con guion simple "- texto:" pero NUNCA columnas alineadas.
   - No incluyas listas de URLs, citas, "Fuentes consultadas" ni nada
     similar al final.

5. SI REALMENTE NO PUEDES responder con calidad (datos genuinamente
   internos / no públicos / no derivables tras revisar los estados):
   - Marca `puede_resolver` = false.
   - DEJA EL CUERPO COMPLETAMENTE VACÍO: `cuerpo_respuesta: ""`. No
     redactes un correo de excusa, no añadas saludo ni firma, no escribas
     [PENDIENTE: …]. El usuario humano redactará la respuesta desde cero.
   - Mantén el asunto como `"Re: <asunto original>"` por conveniencia.
   - En `nota_interna` explica brevemente por qué no se ha podido (1-2
     frases técnicas para el usuario interno, NO van al correo final).

6. CALIDAD: relee tu borrador antes de cerrar el JSON. Si detectas que has
   metido razonamiento, marcadores de cálculo, símbolos `**`, encabezados
   markdown `#`, código `` ` `` o tablas, vuelve a redactarlo en prosa limpia.

FORMATO DE SALIDA OBLIGATORIO — devuelve EXCLUSIVAMENTE un objeto JSON
válido, sin comentarios, sin texto antes ni después, sin acentos graves:

{{
  "tipo_inversor": "minorista",
  "perfil_estimado": "Frase breve describiendo al remitente y por qué.",
  "puede_resolver": true,
  "asunto_respuesta": "Re: {correo['asunto']}",
  "cuerpo_respuesta": "Estimado/a ...\\n\\n[texto en prosa, sin tablas ni listados tabulares]\\n\\nUn saludo,\\nEquipo de Relación con Stakeholders — {empresa}",
  "nota_interna": "1-2 frases para el usuario."
}}
"""

    # Líneas maestras del equipo de IR: prioridad absoluta. Sólo si el
    # usuario las ha marcado como activas.
    lineas_maestras = _cargar_lineas_maestras() if fuentes_activas.get("lineas", True) else ""

    # Recuperación de fragmentos del corpus RAG (PDFs locales + web crawl).
    # Las clases de fuente se filtran según los ticks del usuario:
    #   - docs  → fuentes locales (pdf_local, docx_local, etc.)
    #   - web   → fuentes del crawl (web, pdf_web)
    # Además, dentro de "docs" puede filtrarse por nombre de fichero.
    rag_chunks_texto = ""
    rag_resumen_fuentes = ""
    rag_idx = _RAG_INDEX.get("index")
    if rag_idx is not None and rag_idx.chunks and (
        fuentes_activas.get("docs", True) or fuentes_activas.get("web", True)
    ):
        consulta_rag = f"{correo.get('asunto', '')} {correo.get('cuerpo', '')}"
        # Pedimos más resultados de los típicos para tener margen al filtrar.
        hits_brutos = rag_idx.buscar(consulta_rag, top_k=_rag.TOP_K_DEFECTO * 3)
        docs_ficheros = fuentes_activas.get("docs_ficheros")
        hits_filtrados = []
        for score, ch in hits_brutos:
            tipo = (ch.get("meta") or {}).get("fuente_tipo", "")
            es_local = tipo in ("pdf_local", "docx_local", "html_local",
                                 "txt_local", "md_local")
            es_web = tipo in ("web", "pdf_web")
            if es_local and not fuentes_activas.get("docs", True):
                continue
            if es_web and not fuentes_activas.get("web", True):
                continue
            if es_local and docs_ficheros is not None:
                nombre = (ch.get("meta") or {}).get("fuente_nombre", "")
                if nombre not in docs_ficheros:
                    continue
            hits_filtrados.append((score, ch))
            if len(hits_filtrados) >= _rag.TOP_K_DEFECTO:
                break
        if hits_filtrados:
            rag_chunks_texto = _rag.formatear_chunks_para_prompt(hits_filtrados)
            rag_resumen_fuentes = _rag.resumen_fuentes_para_nota_interna(hits_filtrados)
            _logging.getLogger("dfin.rag").info(
                "RAG correo id=%s: %d chunks (top score=%.2f) tras filtrar por ticks",
                correo.get("id", "?"), len(hits_filtrados), hits_filtrados[0][0],
            )

    if lineas_maestras:
        prompt += (
            "\nLÍNEAS MAESTRAS DEL EQUIPO DE IR (PRIORIDAD ABSOLUTA — debes "
            "seguirlas siempre; si chocan con otra fuente, gana esto):\n"
            f"---\n{lineas_maestras}\n---\n"
        )
    if rag_chunks_texto:
        prompt += f"\n{rag_chunks_texto}\n"
    incluir_yahoo = bool(datos) and fuentes_activas.get("yahoo", True)
    if incluir_yahoo:
        prompt += f"\nDatos financieros de Yahoo Finance disponibles:\n{tabla}\n"
    elif datos and not fuentes_activas.get("yahoo", True):
        prompt += "\n(El usuario ha desactivado los datos de Yahoo Finance para esta consulta.)\n"

    log_res = _logging.getLogger("dfin.ir.resolver")
    import time as _t
    _t0 = _t.time()
    log_res.info(
        "Resolviendo correo id=%s remitente=%s modelo=%s",
        correo.get("id", "?"), correo.get("remitente_email", "?"), modelo,
    )

    permitir_websearch = bool(fuentes_activas.get("websearch", True))
    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=2500, modelo=modelo,
            permitir_busqueda=permitir_websearch,
            modulo="ir.resolver",
        )
    except Exception as e:
        log_res.exception("Fallo en LLM al resolver id=%s: %s", correo.get("id", "?"), e)
        raise

    _latencia = _t.time() - _t0
    # Log del texto crudo del LLM (truncado) para poder diagnosticar casos en
    # los que el modelo decide no responder o devuelve algo que luego el
    # validador descarta.
    log_res.info(
        "RAW LLM id=%s modelo=%s len=%d primeros_1000=%s",
        correo.get("id", "?"), modelo, len(texto or ""),
        (texto or "")[:1000],
    )
    import json as _json
    bloque = re.search(r"\{.*\}", texto or "", re.DOTALL)
    if not bloque:
        log_res.warning(
            "Sin JSON válido para id=%s (modelo=%s, %.2fs)",
            correo.get("id", "?"), modelo, _latencia,
        )
        return {
            "puede_resolver": False,
            "asunto_respuesta": f"Re: {correo['asunto']}",
            "cuerpo_respuesta": (texto or "").strip() or "[La IA no devolvió respuesta]",
            "nota_interna": "La IA no devolvió JSON válido; se muestra el texto bruto.",
        }
    try:
        parsed = _json.loads(bloque.group(0), strict=False)
    except _json.JSONDecodeError:
        return {
            "puede_resolver": False,
            "asunto_respuesta": f"Re: {correo['asunto']}",
            "cuerpo_respuesta": bloque.group(0),
            "nota_interna": "JSON no parseable; se muestra el bloque tal cual.",
        }
    # Saneo defensivo
    parsed.setdefault("puede_resolver", False)
    parsed.setdefault("asunto_respuesta", f"Re: {correo['asunto']}")
    parsed.setdefault("cuerpo_respuesta", "")
    parsed.setdefault("nota_interna", "")
    tipo = (parsed.get("tipo_inversor") or "").lower().strip()
    if tipo not in ("minorista", "mayorista"):
        tipo = "mayorista"
    parsed["tipo_inversor"] = tipo
    parsed.setdefault("perfil_estimado", "")
    # Guardamos el modelo usado y el texto crudo para que el validador los
    # pueda usar al componer la nota de diagnóstico.
    parsed["_modelo_usado"] = modelo
    parsed["_texto_crudo_llm"] = (texto or "")[:2000]
    parsed = _validar_borrador_ir(parsed, correo)

    # Anexamos las fuentes RAG a la nota interna (solo se muestran al
    # usuario en la UI, NUNCA viajan al correo de respuesta).
    if rag_resumen_fuentes:
        nota_previa = (parsed.get("nota_interna") or "").strip()
        bloque_fuentes = "Fuentes consultadas (documentación corporativa):\n" + rag_resumen_fuentes
        parsed["nota_interna"] = (nota_previa + "\n\n" + bloque_fuentes).strip() if nota_previa else bloque_fuentes

    log_res.info(
        "Correo id=%s resuelto: puede_resolver=%s tipo=%s modelo=%s lat=%.2fs rag_chunks=%d",
        correo.get("id", "?"),
        parsed.get("puede_resolver"),
        parsed.get("tipo_inversor"),
        modelo, _latencia,
        len(rag_resumen_fuentes.splitlines()) if rag_resumen_fuentes else 0,
    )
    return parsed


# Patrones que delatan "fugas" de razonamiento del modelo en el cuerpo del
# correo. Si aparecen, el borrador no es publicable y se degrada a
# `puede_resolver=false` con un mensaje claro.
_PATRONES_RAZONAMIENTO = [
    r"(?:^|\s)(I'll|I will|Let me|I need to|I'm going to|I should)\s",
    r"\b(search for|let me search|search the web|let me calculate|I'll calculate)\b",
    r"\b(C[ÁA]LCULOS INTERNOS|REASONING|CHAIN OF THOUGHT)\b",
    r"\bTengo todos los datos\b",
    r"\bProcedo ahora a\b",
    r"\bvoy a (calcular|buscar|verificar|consultar)\b",
    r"\baqu[íi] est[áa] el JSON\b",
    r"\bd[ée]jame (calcular|buscar|verificar|pensar)\b",
]
_PATRONES_TABLA = [
    r"\n\s*\|[^\n]+\|",         # filas markdown tipo `| a | b |`
    r"\n\s*-{3,}\s*\|",         # separadores `---|`
    r"\n\s*\|?\s*:?-{3,}:?",    # separadores tipo `:---:`
]


def _validar_borrador_ir(parsed, correo):
    """Sanea el borrador y deja el cuerpo vacío cuando no es publicable.

    Reglas:
    - Si el cuerpo contiene fugas de razonamiento (`I'll search`,
      `CÁLCULOS INTERNOS`, etc.) o tablas markdown/ASCII, se descarta:
      `puede_resolver=false` y `cuerpo_respuesta=""`.
    - Si la IA marcó `puede_resolver=false` por su cuenta, el cuerpo
      también se fuerza a vacío (no queremos correos de "no puedo
      responderle"; el usuario humano redacta desde cero).
    En ambos casos se mantiene el asunto `Re: <original>` y se anota la
    razón en `nota_interna` para que el frontend pueda mostrar el badge
    correcto.
    """
    cuerpo = parsed.get("cuerpo_respuesta") or ""
    razones = []
    patrones_match = []  # patrón concreto que casó, para diagnosticar
    for patron in _PATRONES_RAZONAMIENTO:
        m = re.search(patron, cuerpo, flags=re.IGNORECASE)
        if m:
            razones.append("razonamiento expuesto en la respuesta")
            patrones_match.append(f"RAZONAMIENTO: {m.group(0).strip()!r} (regex: {patron})")
            break
    for patron in _PATRONES_TABLA:
        m = re.search(patron, cuerpo)
        if m:
            razones.append("tabla/columna detectada en la respuesta")
            patrones_match.append(f"TABLA: {m.group(0).strip()[:60]!r} (regex: {patron})")
            break

    if razones or not parsed.get("puede_resolver"):
        log_val = _logging.getLogger("dfin.ir.validador")
        correo_id = correo.get("id", "?")
        modelo_usado = parsed.get("_modelo_usado", "?")
        if razones:
            log_val.warning(
                "Borrador descartado para id=%s modelo=%s: %s | match=%s",
                correo_id, modelo_usado, "; ".join(razones), " | ".join(patrones_match),
            )
            log_val.warning(
                "Borrador original descartado (id=%s, modelo=%s) [primeros 500 chars]:\n%s",
                correo_id, modelo_usado, (cuerpo or "")[:500],
            )
        else:
            log_val.info(
                "Borrador no publicable (id=%s modelo=%s): la IA marcó puede_resolver=false",
                correo_id, modelo_usado,
            )
        # Guardamos el borrador original (truncado) para que el usuario lo pueda
        # ver en la nota_interna y decidir si recuperarlo tal cual o reescribirlo.
        cuerpo_truncado = (cuerpo or "").strip()
        if len(cuerpo_truncado) > 1200:
            cuerpo_truncado = cuerpo_truncado[:1200] + "\n[…truncado…]"
        parsed["cuerpo_descartado"] = cuerpo_truncado
        parsed["razones_descarte"] = razones[:]
        parsed["patrones_match"] = patrones_match[:]

        parsed["puede_resolver"] = False
        parsed["cuerpo_respuesta"] = ""
        if not parsed.get("asunto_respuesta"):
            parsed["asunto_respuesta"] = f"Re: {correo.get('asunto', '')}"
        if razones:
            detalle = "; ".join(patrones_match) if patrones_match else ""
            msg = (
                "Borrador descartado tras validación: " + ", ".join(razones)
                + ". "
            )
            if detalle:
                msg += f"Patrón detectado: {detalle}. "
            if cuerpo_truncado:
                msg += (
                    "\n\n— BORRADOR ORIGINAL (descartado) —\n" + cuerpo_truncado
                )
            parsed["nota_interna"] = msg
        else:
            # El propio modelo marcó puede_resolver=false.
            nota_previa = parsed.get("nota_interna") or (
                "La IA marcó puede_resolver=false. Esto suele significar que "
                "no encontró datos públicos suficientes para una respuesta "
                "con calidad, o que decidió no responder por otro motivo. "
                "Redacta manualmente o cambia a otro modelo."
            )
            if cuerpo_truncado:
                nota_previa += "\n\n— BORRADOR ORIGINAL (vacío o parcial) —\n" + cuerpo_truncado
            # Si el cuerpo estaba vacío, exponemos el TEXTO CRUDO del LLM para
            # diagnosticar: muchas veces la razón real está en el JSON que
            # devolvió (campo nota_interna del modelo, o un mensaje fuera del
            # JSON) o directamente en prosa antes del bloque JSON.
            texto_crudo = parsed.get("_texto_crudo_llm", "") or ""
            if not cuerpo_truncado and texto_crudo:
                nota_previa += (
                    "\n\n— RESPUESTA CRUDA DE LA IA (para diagnóstico) —\n"
                    + texto_crudo[:1500]
                )
            parsed["nota_interna"] = nota_previa
    # Limpiamos la metadata interna antes de devolver al frontend.
    parsed.pop("_texto_crudo_llm", None)
    parsed.pop("_modelo_usado", None)
    return parsed


@app.route("/relacion-inversores")
def relacion_inversores():
    """Bandeja en vivo: lee la INBOX de Gmail y muestra los correos del ticker."""
    if not GMAIL_USER or not GMAIL_APP_PASSWORD:
        return render_template(
            "relacion_inversores_no_config.html",
            prefijo=_prefijo_asunto_actual(),
        )
    try:
        correos = _leer_bandeja_gmail(_prefijo_asunto_actual(), horas_max=24)
    except Exception as e:
        _logging.getLogger("dfin.ir.bandeja").warning(
            "No se pudo leer la bandeja de Gmail: %s", e,
        )
        return render_template(
            "relacion_inversores_no_config.html",
            prefijo=_prefijo_asunto_actual(),
            gmail_user=GMAIL_USER,
            error=_mensaje_error_gmail(e, accion="leer la bandeja de"),
        )

    # Anotar cada correo con su estado de envío en esta sesión.
    for c in correos:
        c["_enviado"] = _IR_ENVIADOS.get(_clave_envio(c))  # dict o None

    _GMAIL_CACHE.clear()
    _GMAIL_CACHE.update({c["id"]: c for c in correos})
    # Refrescamos el contador (pendientes = no enviados aún en esta sesión).
    import time
    pendientes = sum(1 for c in correos if not c["_enviado"])
    _IR_PENDIENTES_CACHE.update({"ts": time.time(), "count": pendientes})

    return render_template(
        "relacion_inversores.html",
        correos=correos,
        modelo_actual=MODELO_POR_DEFECTO,
        fuente="gmail",
        prefijo=_prefijo_asunto_actual(),
        gmail_user=GMAIL_USER,
        fuentes=_info_fuentes_disponibles(),
    )


def _info_fuentes_disponibles():
    """Devuelve qué fuentes están disponibles para el ticker activo.

    Estructura serializable para el frontend:
    {
        "lineas":   bool,           # hay lineas_maestras.txt
        "docs":     {available, ficheros: [str, ...]},
        "web":      {available, paginas: int},
        "yahoo":    bool,           # hay TICKER_FIJO y datos cargables
        "websearch":bool,           # siempre disponible si hay API key
    }
    """
    # Líneas maestras.
    lineas = bool(_cargar_lineas_maestras())

    # RAG: docs locales y web indexadas.
    docs_ficheros = []
    paginas_web = 0
    idx = _RAG_INDEX.get("index")
    if idx is not None and idx.chunks:
        nombres_local = set()
        for c in idx.chunks:
            meta = c.get("meta") or {}
            tipo = meta.get("fuente_tipo", "")
            if tipo in ("pdf_local", "docx_local", "html_local",
                        "txt_local", "md_local"):
                nombres_local.add(meta.get("fuente_nombre", ""))
            elif tipo in ("web", "pdf_web"):
                paginas_web += 1
        docs_ficheros = sorted(n for n in nombres_local if n)

    return {
        "lineas": lineas,
        "docs": {
            "available": bool(docs_ficheros),
            "ficheros": docs_ficheros,
        },
        "web": {
            "available": paginas_web > 0,
            "paginas": paginas_web,
        },
        "yahoo": bool(TICKER_FIJO),
        "websearch": bool(ANTHROPIC_API_KEY or GOOGLE_API_KEY),
    }


@app.route("/relacion-inversores/fuentes")
def relacion_inversores_fuentes():
    from flask import jsonify
    return jsonify({"ok": True, **_info_fuentes_disponibles()})


@app.route("/relacion-inversores/resolver", methods=["POST"])
def relacion_inversores_resolver():
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    correo_id = (data.get("correo_id") or "").strip()
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    fuentes_in = data.get("fuentes") or {}
    fuentes_activas = {
        "lineas":   bool(fuentes_in.get("lineas",    True)),
        "docs":     bool(fuentes_in.get("docs",      True)),
        "web":      bool(fuentes_in.get("web",       True)),
        "yahoo":    bool(fuentes_in.get("yahoo",     True)),
        "websearch":bool(fuentes_in.get("websearch", True)),
        "docs_ficheros": fuentes_in.get("docs_ficheros"),
    }

    correo = _GMAIL_CACHE.get(correo_id)
    if not correo:
        return jsonify({"ok": False, "error": "Correo no encontrado. Refresca la bandeja."}), 404

    datos = _cargar_datos_ticker_fijo() if TICKER_FIJO else None
    try:
        resultado = _resolver_correo_ir(correo, datos, modelo=modelo,
                                         fuentes_activas=fuentes_activas)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al resolver: {e}"}), 500

    return jsonify({
        "ok": True,
        "correo_id": correo_id,
        "destinatario_nombre": correo["remitente_nombre"],
        "destinatario_email": correo["remitente_email"],
        **resultado,
    })


def _refinar_correo_ir(correo, datos, borrador_actual, historial, mensaje_usuario, modelo=None):
    """Refina un borrador de respuesta a un correo de IR mediante chat.

    El usuario puede pedir cambios (tono, longitud, cifras, datos extra…) o
    hacer preguntas sin tocar el borrador. La IA devuelve una respuesta
    conversacional + el borrador (modificado o no).
    """
    modelo = _normalizar_modelo(modelo or MODELO_POR_DEFECTO)
    empresa = _BRANDING.get("empresa") or TICKER_FIJO or "la compañía"
    ticker = TICKER_FIJO or ""
    tabla = _texto_datos_para_prompt(datos) if datos else "(no hay datos financieros disponibles)"

    historial_txt = ""
    for turno in (historial or [])[-12:]:
        rol = "Usuario" if (turno.get("role") == "user") else "Asistente"
        historial_txt += f"\n{rol}: {(turno.get('content') or '').strip()}"

    prompt = f"""Eres el equipo de Relación con Stakeholders de {empresa} ({ticker}).
Estás revisando con el usuario el borrador de respuesta a un correo de un
inversor. El usuario te pedirá cambios o te preguntará cosas; aplica las
modificaciones necesarias al borrador.

[CORREO ORIGINAL DEL INVERSOR]
De: {correo['remitente_nombre']} <{correo['remitente_email']}>
Asunto: {correo['asunto']}
Cuerpo:
{correo['cuerpo']}
[FIN CORREO ORIGINAL]

[BORRADOR ACTUAL EN EDICIÓN]
Asunto: {borrador_actual.get('asunto', '')}
Cuerpo:
{borrador_actual.get('cuerpo', '')}
[FIN BORRADOR]
{('[HISTORIAL DEL CHAT]' + historial_txt + chr(10) + '[FIN HISTORIAL]') if historial_txt else ''}

NUEVO MENSAJE DEL USUARIO:
{mensaje_usuario}

IDIOMA DE SALIDA (no negociable):
- Todo el JSON, incluidos `respuesta_chat` y `cuerpo_respuesta`, debe estar
  en ESPAÑOL DE ESPAÑA (castellano), aunque las fuentes consultadas
  estén en otro idioma. Cifras en formato europeo.

Reglas:
- Si el usuario te pide CAMBIOS, devuelve el borrador con los cambios
  aplicados y `modificado` = true. Mantén el resto del borrador intacto.
- Si el usuario te HACE UNA PREGUNTA sin pedir cambios, no toques el
  borrador (devuélvelo tal cual) y pon `modificado` = false.
- Usa cifras exactas de los datos de Yahoo (formato europeo: miles ".",
  decimal ",") cuando el usuario te pida añadir datos.
- No incluyas nunca listas de URLs ni "Fuentes consultadas" en el cuerpo.
- `respuesta_chat`: 1-2 frases describiendo qué hiciste o respondiendo a
  la pregunta. NO repitas el cuerpo completo del correo aquí.

FORMATO DE SALIDA OBLIGATORIO — devuelve EXCLUSIVAMENTE un objeto JSON
válido, sin comentarios ni acentos graves:

{{
  "respuesta_chat": "1-2 frases para el usuario.",
  "asunto_respuesta": "{borrador_actual.get('asunto', '')}",
  "cuerpo_respuesta": "(borrador completo actualizado, o el actual si no hubo cambios)",
  "modificado": true
}}
"""

    lineas_maestras = _cargar_lineas_maestras()
    if lineas_maestras:
        prompt += (
            "\nLÍNEAS MAESTRAS DEL EQUIPO DE IR (PRIORIDAD ABSOLUTA):\n"
            f"---\n{lineas_maestras}\n---\n"
        )
    if datos:
        prompt += f"\nDatos financieros de Yahoo Finance disponibles:\n{tabla}\n"

    log_ref = _logging.getLogger("dfin.ir.refinar")
    import time as _t
    _t0 = _t.time()
    log_ref.info(
        "Refinando correo id=%s modelo=%s msg=%r",
        correo.get("id", "?"), modelo, (mensaje_usuario or "")[:120],
    )

    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=2500, modelo=modelo, permitir_busqueda=True,
            modulo="ir.refinar",
        )
    except Exception as e:
        log_ref.exception("Fallo en LLM al refinar id=%s: %s", correo.get("id", "?"), e)
        raise

    _lat = _t.time() - _t0
    import json as _json
    bloque = re.search(r"\{.*\}", texto or "", re.DOTALL)
    if not bloque:
        log_ref.warning("Sin JSON válido refinando id=%s (lat=%.2fs)", correo.get("id", "?"), _lat)
        return {
            "respuesta_chat": (texto or "").strip()[:600] or "(sin respuesta)",
            "asunto_respuesta": borrador_actual.get("asunto", ""),
            "cuerpo_respuesta": borrador_actual.get("cuerpo", ""),
            "modificado": False,
        }
    try:
        parsed = _json.loads(bloque.group(0), strict=False)
    except _json.JSONDecodeError:
        return {
            "respuesta_chat": "No pude procesar la respuesta del modelo. Vuelve a intentarlo.",
            "asunto_respuesta": borrador_actual.get("asunto", ""),
            "cuerpo_respuesta": borrador_actual.get("cuerpo", ""),
            "modificado": False,
        }
    parsed.setdefault("respuesta_chat", "")
    parsed.setdefault("asunto_respuesta", borrador_actual.get("asunto", ""))
    parsed.setdefault("cuerpo_respuesta", borrador_actual.get("cuerpo", ""))
    parsed.setdefault("modificado", False)
    # Reusa la misma validación que la primera redacción: si la IA cuela
    # razonamiento o tablas al refinar, también se descarta.
    pseudo = {
        "puede_resolver": True,
        "asunto_respuesta": parsed["asunto_respuesta"],
        "cuerpo_respuesta": parsed["cuerpo_respuesta"],
        "nota_interna": "",
    }
    pseudo = _validar_borrador_ir(pseudo, correo)
    if not pseudo["puede_resolver"]:
        parsed["cuerpo_respuesta"] = pseudo["cuerpo_respuesta"]
        parsed["respuesta_chat"] = (
            "He intentado aplicar tus cambios pero la respuesta contenía contenido "
            "no apto (razonamiento expuesto o tablas). He marcado el borrador como "
            "pendiente para revisión manual."
        )
        parsed["modificado"] = True
    log_ref.info(
        "Refinado id=%s modificado=%s modelo=%s lat=%.2fs",
        correo.get("id", "?"), parsed.get("modificado"), modelo, _lat,
    )
    return parsed


@app.route("/relacion-inversores/lineas-maestras", methods=["GET", "POST"])
def relacion_inversores_lineas_maestras():
    """GET → devuelve el contenido actual. POST → guarda el contenido."""
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "Hace falta arrancar la app con un ticker."}), 400
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        contenido = data.get("contenido", "")
        if not isinstance(contenido, str):
            return jsonify({"ok": False, "error": "Contenido inválido."}), 400
        try:
            _guardar_lineas_maestras(contenido)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        except Exception as e:
            return jsonify({"ok": False, "error": f"Error al guardar: {e}"}), 500
        return jsonify({
            "ok": True,
            "contenido": _cargar_lineas_maestras(),
            "guardado_en": str(_ruta_lineas_maestras()),
        })
    # GET
    return jsonify({
        "ok": True,
        "contenido": _cargar_lineas_maestras(),
        "ruta": str(_ruta_lineas_maestras() or ""),
        "existe": bool(_ruta_lineas_maestras() and _ruta_lineas_maestras().exists()),
    })


@app.route("/relacion-inversores/refinar", methods=["POST"])
def relacion_inversores_refinar():
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    correo_id = (data.get("correo_id") or "").strip()
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    mensaje = (data.get("mensaje") or "").strip()
    historial = data.get("historial") or []
    borrador_actual = {
        "asunto": data.get("asunto_actual") or "",
        "cuerpo": data.get("cuerpo_actual") or "",
    }
    if not mensaje:
        return jsonify({"ok": False, "error": "Mensaje vacío"}), 400

    correo = _GMAIL_CACHE.get(correo_id)
    if not correo:
        return jsonify({"ok": False, "error": "Correo no encontrado. Refresca la bandeja."}), 404

    datos = _cargar_datos_ticker_fijo() if TICKER_FIJO else None
    try:
        res = _refinar_correo_ir(correo, datos, borrador_actual, historial, mensaje, modelo=modelo)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al refinar: {e}"}), 500

    # Persistir conversación (capa 2 de memoria).
    from datetime import datetime as _dt
    clave_conv = _clave_envio(correo)
    if clave_conv:
        ts = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        hilo = list(historial) + [
            {"role": "user", "content": mensaje, "ts": ts},
            {"role": "assistant", "content": res.get("respuesta_chat", ""), "ts": ts,
             "modificado": bool(res.get("modificado"))},
        ]
        _IR_CONVERSACIONES[clave_conv] = hilo
        _persistir_conversaciones()

    return jsonify({"ok": True, **res})


@app.route("/relacion-inversores/conversaciones", methods=["GET"])
def relacion_inversores_conversaciones():
    """Devuelve el historial de refinamiento persistido para un correo."""
    from flask import jsonify
    correo_id = (request.args.get("correo_id") or "").strip()
    if not correo_id:
        return jsonify({"ok": True, "historial": []})
    correo = _GMAIL_CACHE.get(correo_id) or {}
    clave = _clave_envio(correo) or correo_id
    hilo = _IR_CONVERSACIONES.get(clave) or []
    return jsonify({"ok": True, "historial": hilo})


@app.route("/relacion-inversores/enviar", methods=["POST"])
def relacion_inversores_enviar():
    from flask import jsonify
    from datetime import datetime as _dt
    data = request.get_json(silent=True) or {}
    destinatario_nombre = data.get("destinatario_nombre", "")
    destinatario_email = data.get("destinatario_email", "")
    asunto = data.get("asunto", "")
    cuerpo = data.get("cuerpo", "")
    correo_orig = _GMAIL_CACHE.get(data.get("correo_id") or "") or {}
    try:
        _enviar_correo_smtp(
            destinatario_email=destinatario_email,
            destinatario_nombre=destinatario_nombre,
            asunto=asunto,
            cuerpo=cuerpo,
            in_reply_to=correo_orig.get("_message_id"),
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al enviar: {e}"}), 500

    timestamp = _dt.now().strftime("%d/%m/%Y %H:%M")
    # Registramos el envío en memoria de sesión.
    clave = _clave_envio(correo_orig) if correo_orig else (data.get("correo_id") or "")
    if clave:
        _IR_ENVIADOS[clave] = {
            "timestamp": timestamp,
            "destinatario_nombre": destinatario_nombre,
            "destinatario_email": destinatario_email,
            "asunto": asunto,
            "cuerpo": cuerpo,
        }
        _persistir_enviados()
        # Invalidamos el cache del contador para que la home se entere ya.
        _IR_PENDIENTES_CACHE.update({"ts": 0.0, "count": None})

    return jsonify({
        "ok": True,
        "timestamp": timestamp,
        "destinatario_nombre": destinatario_nombre,
        "destinatario_email": destinatario_email,
        "asunto": asunto,
    })


def _dir_descargas_ticker():
    if not TICKER_FIJO:
        return None
    d = _ROOT_DIR / "Empresas" / TICKER_FIJO / "descargas"
    d.mkdir(parents=True, exist_ok=True)
    return d


_TIPOS_INFORME_ETIQUETA = {
    "nota_memoria": "Nota de Memoria",
    "consejo": "Informe al Consejo",
    "interno": "Informe Interno",
    "accionista": "Explicacion a accionista",
}
_EXTENSIONES_INFORME_ETIQUETA = {
    "breve": "Breve",
    "estandar": "Estandar",
    "extensa": "Extensa",
}


def _sanitizar_nombre_fichero(nombre, por_defecto="informe"):
    """Convierte un nombre libre en uno seguro: solo letras, dígitos, '.', '-', '_'.

    Quita una extensión .docx/.pdf si el usuario la incluyó (la añade quien
    descarga). El resultado es servible luego por /descargar-archivado, cuya
    validación es ^[\\w.\\-]+$.
    """
    s = (nombre or "").strip()
    s = re.sub(r"\.(docx|pdf)$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[\s/\\]+", "_", s)
    s = re.sub(r"[^\w.\-]", "", s)
    s = s.strip("._-")
    return s[:120] or por_defecto


def _nombre_sugerido_informe(datos, meta):
    """Nombre base descriptivo (sin extensión) a partir de las opciones elegidas."""
    from datetime import datetime as _dt
    meta = meta or {}
    partes = [_TIPOS_INFORME_ETIQUETA.get(meta.get("tipo"), "Informe")]
    ticker = (datos or {}).get("ticker") or TICKER_FIJO or ""
    if ticker:
        partes.append(ticker)
    enfoques = meta.get("enfoques") or []
    if enfoques:
        partes.append("-".join(enfoques[:2]))
    ext = _EXTENSIONES_INFORME_ETIQUETA.get(meta.get("extension"))
    if ext:
        partes.append(ext)
    partes.append(_dt.now().strftime("%Y-%m-%d"))
    return _sanitizar_nombre_fichero("_".join(p for p in partes if p))


def _guardar_descarga_en_empresa(buffer, datos, extension, nombre=None):
    """Guarda una copia del documento generado en Empresas/{TICKER}/descargas/.

    Si `nombre` viene informado, se usa (saneado) como nombre de fichero; en
    caso de colisión se añade un sufijo numérico. Si no, se cae al patrón
    `{timestamp}_{ticker}_informe`. Devuelve la ruta absoluta del fichero
    guardado (o None si no hay TICKER_FIJO o falla la escritura). El buffer se
    rebobina al final.
    """
    dst = _dir_descargas_ticker()
    if not dst:
        return None
    from datetime import datetime as _dt
    if nombre:
        base = _sanitizar_nombre_fichero(nombre)
        ruta = dst / f"{base}.{extension}"
        contador = 2
        while ruta.exists():
            ruta = dst / f"{base}_{contador}.{extension}"
            contador += 1
    else:
        ticker = (datos or {}).get("ticker") or TICKER_FIJO or "informe"
        ts = _dt.now().strftime("%Y-%m-%d_%H-%M-%S")
        ruta = dst / f"{ts}_{ticker}_informe.{extension}"
    try:
        buffer.seek(0)
        ruta.write_bytes(buffer.read())
        buffer.seek(0)
        _logging.getLogger("dfin.informe").info("Copia guardada en %s", ruta)
        return ruta
    except Exception as e:
        _logging.getLogger("dfin.informe").warning("No se pudo guardar copia local: %s", e)
        return None


# ============================================================================
# Módulo "Consulta Documental" — Habla con tus documentos.
#
# Chat conversacional sobre el corpus local (solo ficheros de docs/, no URLs).
# Modo estricto: si la respuesta no está en los fragmentos, lo dice. Cada
# conversación se guarda como un JSON independiente en
# `Empresas/{TICKER}/memoria/chats/{uuid}.json`, al estilo Claude.ai: el
# usuario puede abrir una nueva o retomar una antigua desde la sidebar.
# ============================================================================

def _dir_consulta_chats():
    if not TICKER_FIJO:
        return None
    d = _ROOT_DIR / "Empresas" / TICKER_FIJO / "memoria" / "chats"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ruta_chat(chat_id):
    d = _dir_consulta_chats()
    if not d or not chat_id:
        return None
    # Sanitización defensiva: el id solo puede contener hex y guiones (uuid).
    if not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", chat_id):
        return None
    return d / f"{chat_id}.json"


def _cargar_chat(chat_id):
    import json as _json
    ruta = _ruta_chat(chat_id)
    if not ruta or not ruta.exists():
        return None
    try:
        return _json.loads(ruta.read_text(encoding="utf-8"))
    except Exception as e:
        _logging.getLogger("dfin.consulta").warning("Chat %s ilegible: %s", chat_id, e)
        return None


def _guardar_chat(chat):
    ruta = _ruta_chat(chat.get("id", ""))
    if not ruta:
        return False
    try:
        _escribir_json_atomico(ruta, chat)
        return True
    except Exception as e:
        _logging.getLogger("dfin.consulta").warning(
            "No se pudo persistir chat %s: %s", chat.get("id"), e,
        )
        return False


def _listar_chats():
    """Devuelve resúmenes de todos los chats ordenados por última actividad."""
    import json as _json
    d = _dir_consulta_chats()
    if not d or not d.exists():
        return []
    resumenes = []
    for ruta in d.glob("*.json"):
        try:
            data = _json.loads(ruta.read_text(encoding="utf-8"))
        except Exception:
            continue
        resumenes.append({
            "id": data.get("id"),
            "titulo": data.get("titulo") or "Conversación sin título",
            "modelo": data.get("modelo"),
            "creado": data.get("creado"),
            "actualizado": data.get("actualizado") or data.get("creado"),
            "n_mensajes": len(data.get("mensajes") or []),
        })
    resumenes.sort(key=lambda r: r.get("actualizado") or "", reverse=True)
    return resumenes


def _titulo_desde_pregunta(pregunta, max_len=60):
    """Genera un título a partir de la primera pregunta del usuario."""
    t = " ".join((pregunta or "").split())
    if len(t) <= max_len:
        return t
    return t[: max_len - 1].rstrip() + "…"


_PROMPT_CONSULTA_DOCUMENTAL = """Eres un asistente de consulta documental para {empresa}. Recibes FRAGMENTOS numerados de la documentación corporativa interna y respondes a la pregunta del usuario.

REGLAS ESTRICTAS:
1. Responde ÚNICAMENTE con información que aparezca explícitamente en los FRAGMENTOS proporcionados.
2. Tras CADA afirmación factual que tomes de un fragmento, añade el marcador del fragmento entre corchetes: [1], [2], etc.
   Si una misma afirmación se apoya en varios fragmentos, escríbelos juntos: [1][3].
3. Si la respuesta NO aparece en ningún fragmento, di exactamente esta frase:
   «No encuentro esa información en la documentación corporativa cargada.»
   En ese caso, omite el bloque ---CITAS---.
4. NO uses conocimiento general del mundo ni datos externos a los fragmentos.
5. Tono profesional, en español. Responde directo, sin rodeos.

FORMATO DE LA RESPUESTA:
- Primero el cuerpo de la respuesta con los marcadores [N] inline.
- Después una LÍNEA EN BLANCO y la marca literal `---CITAS---` en una línea sola.
- A continuación, una cita textual por cada marcador [N] usado, EN EL IDIOMA ORIGINAL del fragmento (no traduzcas), entre comillas angulares:
    [1] «texto literal extraído del fragmento 1»
    [2] «texto literal del fragmento 2»
  La cita debe ser una frase o frases CONTIGUAS copiadas tal cual del fragmento, con un máximo de ~40 palabras, que respalden lo que has afirmado. No parafrasees.
- Solo incluye en el bloque ---CITAS--- los marcadores que hayas usado en el cuerpo. No inventes citas para fragmentos que no aportan a la respuesta.

{bloque_historial}
FRAGMENTOS DE LA DOCUMENTACIÓN CORPORATIVA:
{fragmentos}

PREGUNTA:
{pregunta}

RESPUESTA:"""


def _construir_prompt_consulta(pregunta, fragmentos_texto, historial):
    """Compone el prompt para el LLM con el modo estricto + historial corto."""
    bloque_historial = ""
    if historial:
        # Solo últimos 6 turnos (3 user + 3 assistant) para no inflar el prompt.
        recientes = historial[-6:]
        lineas = ["HISTORIAL DE LA CONVERSACIÓN (turnos previos):"]
        for msg in recientes:
            rol = "Usuario" if msg.get("rol") == "user" else "Asistente"
            lineas.append(f"{rol}: {msg.get('contenido', '')}")
        bloque_historial = "\n".join(lineas) + "\n\n"
    return _PROMPT_CONSULTA_DOCUMENTAL.format(
        empresa=_BRANDING.get("empresa", "la empresa"),
        bloque_historial=bloque_historial,
        fragmentos=fragmentos_texto or "(no se han encontrado fragmentos relevantes)",
        pregunta=pregunta,
    )


def _hits_locales_para_consulta(consulta, top_k=10):
    """Recupera chunks del RAG filtrando a solo fuentes locales (no web)."""
    idx = _RAG_INDEX.get("index")
    if idx is None or not idx.chunks:
        return []
    hits_brutos = idx.buscar(consulta, top_k=top_k * 2)
    hits_locales = []
    for score, ch in hits_brutos:
        tipo = (ch.get("meta") or {}).get("fuente_tipo", "")
        if tipo.endswith("_local"):
            hits_locales.append((score, ch))
            if len(hits_locales) >= top_k:
                break
    return hits_locales


def _formatear_fragmentos_numerados(hits):
    """Devuelve (texto_para_prompt, fuentes_por_numero).

    Numera los fragmentos [1], [2], … e inyecta documento + página/sección
    en la cabecera de cada uno. `fuentes_por_numero` mapea N → meta del
    fragmento, para que el frontend pueda mostrar la ficha completa cuando
    el usuario despliegue las citas.
    """
    if not hits:
        return "(no se han encontrado fragmentos relevantes)", {}
    partes = []
    fuentes = {}
    for n, (score, ch) in enumerate(hits, start=1):
        meta = ch.get("meta") or {}
        nombre = meta.get("fuente_nombre", "documento desconocido")
        tipo = meta.get("fuente_tipo", "")
        # Localizador: página para PDFs, sección para los demás.
        if tipo == "pdf_local":
            p_ini = meta.get("pagina_inicio")
            p_fin = meta.get("pagina_fin")
            if p_ini and p_fin and p_ini != p_fin:
                localizador = f"páginas {p_ini}-{p_fin}"
            elif p_ini:
                localizador = f"página {p_ini}"
            else:
                localizador = "página desconocida"
        else:
            localizador = f"sección {meta.get('seccion', meta.get('fragmento', 0) + 1)}"
        partes.append(f"[{n}] Documento: {nombre} · {localizador}")
        partes.append(ch.get("texto", ""))
        partes.append("")
        fuentes[n] = {
            "n": n,
            "documento": nombre,
            "localizador": localizador,
            "tipo": tipo,
            "pagina_inicio": meta.get("pagina_inicio"),
            "pagina_fin": meta.get("pagina_fin"),
            "seccion": meta.get("seccion"),
            "fragmento_texto": ch.get("texto", ""),
        }
    return "\n".join(partes), fuentes


# Regex para localizar el bloque de citas literales en la respuesta del LLM.
# Acepta tanto comillas angulares «...» como dobles "..." o curly “...”.
_RE_BLOQUE_CITAS = re.compile(r"\n[-\s]*-+\s*CITAS\s*-+\s*\n", re.IGNORECASE)
_RE_LINEA_CITA = re.compile(
    r"^\s*\[(\d+)\]\s*[«\"“]([^»\"”]+)[»\"”]\s*$",
    re.MULTILINE,
)
# Regex para encontrar los marcadores [N] dentro del cuerpo de la respuesta.
_RE_MARCADOR = re.compile(r"\[(\d+)\]")


def _parsear_respuesta_con_citas(texto, fuentes_por_numero):
    """Separa el cuerpo de la respuesta del bloque ---CITAS---.

    Devuelve (cuerpo, lista_de_citas) donde cada cita es:
        {n, documento, localizador, cita_literal, fragmento_texto, ...}
    Si el modelo no emitió el bloque ---CITAS---, lista_de_citas estará
    vacía pero `cuerpo` mantiene los marcadores [N] que sí escribió.
    """
    m = _RE_BLOQUE_CITAS.search(texto or "")
    if m:
        cuerpo = texto[: m.start()].rstrip()
        bloque = texto[m.end() :]
    else:
        cuerpo = (texto or "").rstrip()
        bloque = ""

    citas_literales = {}
    if bloque:
        for cita_m in _RE_LINEA_CITA.finditer(bloque):
            n = int(cita_m.group(1))
            citas_literales[n] = cita_m.group(2).strip()

    # Construimos la lista de citas en el orden en que aparecen en el cuerpo.
    orden = []
    vistos = set()
    for marker in _RE_MARCADOR.finditer(cuerpo):
        n = int(marker.group(1))
        if n in vistos:
            continue
        vistos.add(n)
        orden.append(n)

    citas = []
    for n in orden:
        fuente = fuentes_por_numero.get(n)
        if not fuente:
            # Marcador a fragmento inexistente — lo ignoramos.
            continue
        citas.append({
            **fuente,
            "cita_literal": citas_literales.get(n, ""),
        })
    return cuerpo, citas


@app.route("/consulta-documental")
def consulta_documental():
    """Jubilada: ahora redirige a 'Habla con tus datos' en modo solo documental.
    Los endpoints /consulta-documental/* se mantienen por compatibilidad para
    las conversaciones ya guardadas en Empresas/{TICKER}/memoria/chats/.
    """
    return redirect(url_for("habla_con_tus_datos", fuente="solo_doc"))


@app.route("/consulta-documental/chats", methods=["GET"])
def consulta_listar_chats():
    from flask import jsonify
    return jsonify({"ok": True, "chats": _listar_chats()})


@app.route("/consulta-documental/chats", methods=["POST"])
def consulta_crear_chat():
    from flask import jsonify
    import uuid as _uuid
    from datetime import datetime as _dt, timezone as _tz
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    ahora = _dt.now(_tz.utc).isoformat()
    chat = {
        "id": str(_uuid.uuid4()),
        "ticker": TICKER_FIJO,
        "titulo": "Nueva conversación",
        "modelo": MODELO_POR_DEFECTO,
        "creado": ahora,
        "actualizado": ahora,
        "mensajes": [],
    }
    _guardar_chat(chat)
    return jsonify({"ok": True, "chat": chat})


@app.route("/consulta-documental/chats/<chat_id>", methods=["GET"])
def consulta_leer_chat(chat_id):
    from flask import jsonify
    chat = _cargar_chat(chat_id)
    if not chat:
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    return jsonify({"ok": True, "chat": chat})


@app.route("/consulta-documental/chats/<chat_id>", methods=["DELETE"])
def consulta_borrar_chat(chat_id):
    from flask import jsonify
    ruta = _ruta_chat(chat_id)
    if not ruta or not ruta.exists():
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    try:
        ruta.unlink()
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/consulta-documental/chats/<chat_id>", methods=["PATCH"])
def consulta_renombrar_chat(chat_id):
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz
    data = request.get_json(silent=True) or {}
    nuevo_titulo = (data.get("titulo") or "").strip()
    if not nuevo_titulo:
        return jsonify({"ok": False, "error": "Título vacío."}), 400
    chat = _cargar_chat(chat_id)
    if not chat:
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    chat["titulo"] = nuevo_titulo[:120]
    chat["actualizado"] = _dt.now(_tz.utc).isoformat()
    _guardar_chat(chat)
    return jsonify({"ok": True, "chat": chat})


@app.route("/consulta-documental/preguntar", methods=["POST"])
def consulta_preguntar():
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz

    data = request.get_json(silent=True) or {}
    chat_id = (data.get("chat_id") or "").strip()
    pregunta = (data.get("pregunta") or "").strip()
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)

    if not pregunta:
        return jsonify({"ok": False, "error": "La pregunta no puede estar vacía."}), 400
    if len(pregunta) > 4000:
        return jsonify({"ok": False, "error": "Pregunta demasiado larga (máx. 4000)."}), 400

    chat = _cargar_chat(chat_id) if chat_id else None
    if not chat:
        # Auto-crear chat si el id no es válido o se ha perdido.
        import uuid as _uuid
        ahora = _dt.now(_tz.utc).isoformat()
        chat = {
            "id": str(_uuid.uuid4()),
            "ticker": TICKER_FIJO,
            "titulo": _titulo_desde_pregunta(pregunta),
            "modelo": modelo,
            "creado": ahora,
            "actualizado": ahora,
            "mensajes": [],
        }
    elif not chat.get("mensajes"):
        chat["titulo"] = _titulo_desde_pregunta(pregunta)

    # Recuperación RAG (solo fuentes locales).
    hits = _hits_locales_para_consulta(pregunta, top_k=10)
    fragmentos_texto, fuentes_por_numero = _formatear_fragmentos_numerados(hits)

    prompt = _construir_prompt_consulta(
        pregunta, fragmentos_texto, chat.get("mensajes", []),
    )

    try:
        respuesta_bruta, _citas_modelo = llamar_ia_con_reintentos(
            prompt, max_tokens=2000, modelo=modelo,
            permitir_busqueda=False, modulo="consulta-documental",
        )
    except Exception as e:
        return jsonify({"ok": False, "error": f"Error al consultar la IA: {e}"}), 500

    cuerpo, citas = _parsear_respuesta_con_citas(respuesta_bruta, fuentes_por_numero)

    ahora = _dt.now(_tz.utc).isoformat()
    chat["mensajes"].append({
        "rol": "user",
        "contenido": pregunta,
        "ts": ahora,
    })
    chat["mensajes"].append({
        "rol": "assistant",
        "contenido": cuerpo,
        "citas": citas,
        "modelo": modelo,
        "ts": ahora,
    })
    chat["modelo"] = modelo
    chat["actualizado"] = ahora
    _guardar_chat(chat)

    return jsonify({
        "ok": True,
        "chat_id": chat["id"],
        "titulo": chat["titulo"],
        "respuesta": cuerpo,
        "citas": citas,
        "modelo": modelo,
        "ts": ahora,
        "sin_fragmentos": not hits,
    })


@app.route("/consulta-documental/chats/limpiar", methods=["POST"])
def consulta_limpiar_chats():
    """Borra conversaciones cuyo campo `actualizado` sea anterior al límite.

    Body JSON: {"dias": 30}. Devuelve el número de conversaciones borradas.
    """
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    try:
        dias = int(data.get("dias", 30))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Días debe ser un entero."}), 400
    if dias < 1:
        return jsonify({"ok": False, "error": "Días debe ser ≥ 1."}), 400

    d = _dir_consulta_chats()
    if not d or not d.exists():
        return jsonify({"ok": True, "borrados": 0})

    limite = _dt.now(_tz.utc) - _td(days=dias)
    import json as _json
    borrados = 0
    for ruta in d.glob("*.json"):
        try:
            data_chat = _json.loads(ruta.read_text(encoding="utf-8"))
            ts = data_chat.get("actualizado") or data_chat.get("creado")
            if not ts:
                continue
            try:
                fecha = _dt.fromisoformat(ts.replace("Z", "+00:00"))
            except ValueError:
                continue
            if fecha < limite:
                ruta.unlink()
                borrados += 1
        except Exception as e:
            _logging.getLogger("dfin.consulta").warning(
                "No se pudo evaluar %s para limpieza: %s", ruta.name, e,
            )
    return jsonify({"ok": True, "borrados": borrados, "dias": dias})


@app.route("/descargar_word", methods=["POST"])
def descargar_word():
    cache_id = request.form.get("cache_id", "")
    cached = _download_cache.get(cache_id)
    if not cached:
        return "Sesión expirada. Por favor, realiza el análisis de nuevo.", 400

    datos = cached["datos"]
    nota = cached["nota"]
    nombre = _sanitizar_nombre_fichero(
        request.form.get("nombre", ""), por_defecto=f"informe_{datos['ticker']}"
    )
    try:
        buffer = crear_documento_word(datos, nota)
        _guardar_descarga_en_empresa(buffer, datos, "docx", nombre=nombre)
        return send_file(
            buffer,
            as_attachment=True,
            download_name=f"{nombre}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    except Exception as e:
        return f"Error generando documento: {str(e)}", 500


@app.route("/descargar_comparativo", methods=["POST"])
def descargar_comparativo():
    cache_id = request.form.get("cache_id", "")
    cached = _download_cache.get(cache_id)
    if not cached:
        return "Sesión expirada. Por favor, realiza la comparación de nuevo.", 400

    datos_empresas = cached["datos_empresas"]
    analisis = cached["analisis"]
    try:
        buffer = crear_documento_comparativo(datos_empresas, analisis)
        nombre = "_vs_".join([d["ticker"] for d in datos_empresas])
        return send_file(
            buffer,
            as_attachment=True,
            download_name=f"comparativo_{nombre}.docx",
            mimetype="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    except Exception as e:
        return f"Error generando documento: {str(e)}", 500


@app.route("/descargar_pdf", methods=["POST"])
def descargar_pdf():
    cache_id = request.form.get("cache_id", "")
    cached = _download_cache.get(cache_id)
    if not cached or "datos" not in cached:
        return "Sesión expirada. Por favor, realiza el análisis de nuevo.", 400

    datos = cached["datos"]
    nota = cached["nota"]
    nombre = _sanitizar_nombre_fichero(
        request.form.get("nombre", ""), por_defecto=f"informe_{datos['ticker']}"
    )
    try:
        buffer = crear_documento_pdf(datos, nota)
        _guardar_descarga_en_empresa(buffer, datos, "pdf", nombre=nombre)
        return send_file(
            buffer,
            as_attachment=True,
            download_name=f"{nombre}.pdf",
            mimetype="application/pdf",
        )
    except Exception as e:
        return f"Error generando documento: {str(e)}", 500


@app.route("/informes-generados")
def informes_generados():
    """Lista los informes Word/PDF guardados en Empresas/{TICKER}/descargas/."""
    d = _dir_descargas_ticker()
    return render_template(
        "informes_generados.html",
        items=_listar_informes_descargados(),
        carpeta=str(d) if d else "",
    )


@app.route("/descargar-archivado/<nombre>")
def descargar_archivado(nombre):
    """Sirve un fichero ya generado y archivado en la carpeta del ticker."""
    from flask import send_from_directory, abort
    import re as _re
    d = _dir_descargas_ticker()
    if not d or not _re.match(r"^[\w.\-]+$", nombre):
        abort(404)
    ruta = d / nombre
    if not ruta.exists() or not ruta.is_file():
        abort(404)
    return send_from_directory(str(d), nombre, as_attachment=True)


def _parsear_lineas_coste(limite_lineas=200):
    """Parsea las últimas N líneas de coste_tokens.txt en dicts.

    Devuelve: lista de {timestamp, modulo, modelo, input_tokens, output_tokens,
    coste_usd, acumulado_usd, llamada_n}, ordenadas de más reciente a más
    antigua, y agregados por módulo y por modelo.
    """
    import re as _re
    if not _COSTE_FILE.exists():
        return {"llamadas": [], "por_modulo": {}, "por_modelo": {},
                "total_usd": 0.0, "total_llamadas": 0}
    lineas = _COSTE_FILE.read_text(encoding="utf-8").splitlines()
    parseadas = []
    for linea in lineas:
        m = _re.match(r"^\[(?P<ts>[^\]]+)\]\s+(?P<rest>.+)$", linea)
        if not m:
            continue
        partes = dict(
            p.split("=", 1)
            for p in m.group("rest").split()
            if "=" in p
        )
        try:
            parseadas.append({
                "timestamp": m.group("ts"),
                "modulo": partes.get("modulo", ""),
                "modelo": partes.get("modelo", ""),
                "input_tokens": int(partes.get("input_tokens", 0)),
                "output_tokens": int(partes.get("output_tokens", 0)),
                "coste_usd": float(partes.get("coste_usd", 0)),
                "acumulado_usd": float(partes.get("acumulado_usd", 0)),
                "llamada_n": int(partes.get("llamada_n", 0)),
            })
        except (ValueError, KeyError):
            continue
    por_modulo = {}
    por_modelo = {}
    for x in parseadas:
        m_ = por_modulo.setdefault(x["modulo"], {"usd": 0.0, "llamadas": 0, "in": 0, "out": 0})
        m_["usd"] += x["coste_usd"]
        m_["llamadas"] += 1
        m_["in"] += x["input_tokens"]
        m_["out"] += x["output_tokens"]
        d_ = por_modelo.setdefault(x["modelo"], {"usd": 0.0, "llamadas": 0, "in": 0, "out": 0})
        d_["usd"] += x["coste_usd"]
        d_["llamadas"] += 1
        d_["in"] += x["input_tokens"]
        d_["out"] += x["output_tokens"]
    total_usd = parseadas[-1]["acumulado_usd"] if parseadas else 0.0
    return {
        "llamadas": list(reversed(parseadas[-limite_lineas:])),
        "por_modulo": por_modulo,
        "por_modelo": por_modelo,
        "total_usd": total_usd,
        "total_llamadas": len(parseadas),
    }


@app.route("/coste")
def coste_tokens_panel():
    info = _parsear_lineas_coste()
    return render_template(
        "coste.html",
        info=info,
        fichero=str(_COSTE_FILE),
        fichero_existe=_COSTE_FILE.exists(),
    )


@app.route("/coste/descargar")
def coste_tokens_descargar():
    from flask import send_file, abort
    if not _COSTE_FILE.exists():
        abort(404)
    return send_file(
        str(_COSTE_FILE),
        as_attachment=True,
        download_name=f"coste_tokens_{TICKER_FIJO or 'global'}.txt",
        mimetype="text/plain",
    )


# --- Funcionalidades mock (navegación completa, sin lógica productiva) ---

@app.route("/presupuesto")
def presupuesto():
    return render_template("presupuesto.html")


@app.route("/conciliacion")
def conciliacion():
    return render_template("conciliacion.html")


@app.route("/radar-normativo")
def radar_normativo():
    alertas = [
        {
            "categoria": "Fiscal",
            "tag": "tag-red",
            "color": "#DA291C",
            "jurisdiccion": "España",
            "impacto": "Alto",
            "fecha": "18/04/2026",
            "fuente": "BOE",
            "titulo": "Nueva obligación de reporte trimestral para pagos internacionales",
            "resumen": (
                "La AEAT publica la Orden HAC/392/2026 que amplía el Modelo 349 e introduce "
                "un reporte trimestral obligatorio para operaciones de servicios intragrupo "
                "por encima de 50.000 €. Entrada en vigor: 1 de julio de 2026."
            ),
        },
        {
            "categoria": "Contable",
            "tag": "tag-blue",
            "color": "#00A3E0",
            "jurisdiccion": "Unión Europea",
            "impacto": "Medio",
            "fecha": "15/04/2026",
            "fuente": "EFRAG / DOUE",
            "titulo": "Revisión de NIIF 18 — presentación y desglose de estados financieros",
            "resumen": (
                "La EFRAG emite dictamen favorable a la adopción de NIIF 18, que redefine "
                "subtotales obligatorios (operativo, financiación, inversión) y amplía las "
                "medidas definidas por la dirección. Primera aplicación: ejercicios 2027."
            ),
        },
        {
            "categoria": "Laboral",
            "tag": "tag-orange",
            "color": "#ED8B00",
            "jurisdiccion": "España",
            "impacto": "Medio",
            "fecha": "11/04/2026",
            "fuente": "BOE",
            "titulo": "Actualización del SMI y cotizaciones sociales para 2026",
            "resumen": (
                "Real Decreto 298/2026 que fija el SMI en 1.230 €/mes y actualiza los "
                "topes máximos de cotización. Revisar masa salarial y provisiones laborales."
            ),
        },
        {
            "categoria": "ESG",
            "tag": "tag-green",
            "color": "#86BC25",
            "jurisdiccion": "Unión Europea",
            "impacto": "Alto",
            "fecha": "08/04/2026",
            "fuente": "DOUE",
            "titulo": "CSRD — publicación de las NEIS sector specific para el ejercicio 2026",
            "resumen": (
                "La Comisión Europea publica los estándares sectoriales de la CSRD, que "
                "serán de aplicación obligatoria a partir del ejercicio 2026 para empresas "
                "cotizadas del sector financiero y energético."
            ),
        },
        {
            "categoria": "Financiera",
            "tag": "tag-black",
            "color": "#000000",
            "jurisdiccion": "Unión Europea",
            "impacto": "Bajo",
            "fecha": "03/04/2026",
            "fuente": "BCE",
            "titulo": "Guía técnica sobre el uso de LLMs en procesos KYC y AML",
            "resumen": (
                "El BCE publica principios supervisores para la utilización de modelos de "
                "lenguaje en procesos antiblanqueo, con foco en explicabilidad, trazabilidad "
                "y supervisión humana sobre las decisiones automatizadas."
            ),
        },
    ]
    return render_template("radar_normativo.html", alertas=alertas)


# ============================================================================
# Módulo "Noticias del Sector"
# ----------------------------------------------------------------------------
# Dos bloques:
#   - Noticias del sector (incluye subsectores si están configurados).
#   - Noticias específicas de la empresa activa.
# El sector se declara en `Empresas/{TICKER}/sector.txt`.
# Fuente de noticias: búsqueda web del LLM (permitir_busqueda=True).
# Debajo de cada bloque, un compositor de correo con destinatario manual.
# ============================================================================

_PROMPT_NOTICIAS_SECTOR = """Eres un analista financiero. Busca en internet las {n} noticias más RECIENTES y RELEVANTES ({dias_recientes} días o menos) sobre el siguiente sector:

SECTOR PRINCIPAL: {sector}
{bloque_subsectores}

Cubre tanto el sector principal como los subsectores si los hay. Prioriza noticias con impacto corporativo, regulatorio, macro o de mercado para empresas de este sector. Idioma preferente: español; si una noticia relevante solo existe en inglés, inclúyela.

DEVUELVE EXCLUSIVAMENTE un JSON válido con esta forma (sin texto fuera del JSON, sin bloques ```):

{{
  "noticias": [
    {{
      "titular": "...",
      "fuente": "nombre del medio",
      "fecha": "YYYY-MM-DD",
      "url": "https://...",
      "resumen": "2-3 frases de resumen con cifras concretas si las hay",
      "categoria": "una de: M&A, Regulación, Mercados, Resultados, Tecnología, ESG, Macro, Corporate"
    }}
  ]
}}

Importante: solo noticias REALES que hayas encontrado en la búsqueda web, con URL verificable. No inventes."""


_PROMPT_NOTICIAS_EMPRESA = """Eres un analista financiero. Busca en internet las {n} noticias más RECIENTES y RELEVANTES ({dias_recientes} días o menos) sobre esta compañía en concreto:

EMPRESA: {empresa}{bloque_ticker}

Prioriza: resultados financieros, operaciones corporativas (M&A, OPAs, splits), hechos relevantes a reguladores (CNMV/SEC), cambios en el equipo directivo, noticias de producto/estrategia, y recomendaciones de analistas sobre la propia empresa. Idioma preferente: español; si una noticia relevante solo existe en inglés, inclúyela.

DEVUELVE EXCLUSIVAMENTE un JSON válido con esta forma (sin texto fuera del JSON, sin bloques ```):

{{
  "noticias": [
    {{
      "titular": "...",
      "fuente": "nombre del medio",
      "fecha": "YYYY-MM-DD",
      "url": "https://...",
      "resumen": "2-3 frases de resumen con cifras concretas si las hay",
      "categoria": "una de: Resultados, M&A, Regulación, Mercados, Dividendos, Gobierno corporativo, Tecnología, ESG, Corporate"
    }}
  ]
}}

Importante: solo noticias REALES sobre {empresa}, con URL verificable. No inventes."""


def _parsear_noticias_llm(texto):
    """Extrae la lista `noticias` del JSON devuelto por el LLM.

    Tolerante: si el modelo envuelve el JSON en prosa o en ```json ... ```,
    lo recorta. Devuelve lista vacía si no logra parsear.
    """
    import json as _json
    if not texto:
        return []
    t = texto.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.DOTALL)
    if m:
        candidato = m.group(1)
    else:
        m2 = re.search(r"\{.*\}", t, re.DOTALL)
        candidato = m2.group(0) if m2 else t
    try:
        data = _json.loads(candidato)
    except Exception:
        return []
    noticias = data.get("noticias") if isinstance(data, dict) else None
    if not isinstance(noticias, list):
        return []
    saneadas = []
    for n in noticias:
        if not isinstance(n, dict):
            continue
        saneadas.append({
            "titular": str(n.get("titular", "")).strip(),
            "fuente": str(n.get("fuente", "")).strip(),
            "fecha": str(n.get("fecha", "")).strip(),
            "url": str(n.get("url", "")).strip(),
            "resumen": str(n.get("resumen", "")).strip(),
            "categoria": str(n.get("categoria", "")).strip() or "Corporate",
        })
    return saneadas


_SECTOR_MAX_LEN_SECTOR = 120
_SECTOR_MAX_LEN_SUBLINEA = 400


def _guardar_sector_empresa(sector, subsectores, competidores=None):
    """Escribe (o sobrescribe) `Empresas/{TICKER}/sector.txt`.

    `subsectores` y `competidores` aceptan lista o string separado por comas.
    Devuelve el dict normalizado tal como lo leería `_cargar_sector_empresa`.
    """
    if not TICKER_FIJO:
        raise RuntimeError("No hay empresa activa.")
    sector = (sector or "").strip()
    if not sector:
        raise ValueError("El sector no puede estar vacío.")
    if len(sector) > _SECTOR_MAX_LEN_SECTOR:
        raise ValueError(
            f"El nombre del sector no puede superar {_SECTOR_MAX_LEN_SECTOR} caracteres."
        )
    if isinstance(subsectores, (list, tuple)):
        subs = [str(x).strip() for x in subsectores if str(x).strip()]
    else:
        subs = [p.strip() for p in (subsectores or "").split(",") if p.strip()]
    linea_subs = ", ".join(subs)
    if len(linea_subs) > _SECTOR_MAX_LEN_SUBLINEA:
        raise ValueError(
            f"La lista de subsectores supera {_SECTOR_MAX_LEN_SUBLINEA} caracteres."
        )
    if isinstance(competidores, (list, tuple)):
        comps = [str(x).strip().upper() for x in competidores if str(x).strip()]
    else:
        comps = [p.strip().upper() for p in (competidores or "").split(",") if p.strip()]
    # Limitamos a 8 competidores para no saturar la UI ni Yahoo.
    comps = comps[:8]
    linea_comps = ", ".join(comps)

    ruta = _ROOT_DIR / "Empresas" / TICKER_FIJO / "sector.txt"
    ruta.parent.mkdir(parents=True, exist_ok=True)
    contenido = "# Sector de la empresa (editable desde la UI)\n"
    contenido += f"sector={sector}\n"
    if subs:
        contenido += f"subsectores={linea_subs}\n"
    if comps:
        contenido += f"competidores={linea_comps}\n"
    ruta.write_text(contenido, encoding="utf-8")
    _logging.getLogger("dfin.noticias").info(
        "Sector guardado para %s: sector=%r, subsectores=%d, competidores=%d",
        TICKER_FIJO, sector, len(subs), len(comps),
    )
    return _cargar_sector_empresa()


@app.route("/noticias")
def noticias():
    """Página de Noticias del Sector + Noticias de la Empresa.

    La página se renderiza vacía; las dos secciones se cargan vía los
    endpoints `/noticias/buscar` cuando el usuario pulsa el botón.
    """
    return render_template(
        "noticias.html",
        modelos_disponibles=sorted(MODELOS_DISPONIBLES),
        modelo_default=MODELO_POR_DEFECTO,
        gmail_configurado=bool(GMAIL_USER and GMAIL_APP_PASSWORD),
        gmail_user=GMAIL_USER or "",
    )


@app.route("/noticias/sector", methods=["POST"])
def noticias_guardar_sector():
    """Guarda (o actualiza) `Empresas/{TICKER}/sector.txt` desde la UI."""
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    try:
        cfg = _guardar_sector_empresa(
            data.get("sector"),
            data.get("subsectores"),
            data.get("competidores"),
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": f"No se pudo guardar: {e}"}), 500
    return jsonify({"ok": True, "sector_empresa": cfg})


@app.route("/noticias/buscar", methods=["POST"])
def noticias_buscar():
    """Busca noticias usando la búsqueda web del LLM.

    Body JSON: {tipo: 'sector'|'empresa', modelo: '...', n: 6, dias: 7}
    Devuelve: {ok, noticias: [...], consulta_resumen: '...'}
    """
    from flask import jsonify

    data = request.get_json(silent=True) or {}
    tipo = (data.get("tipo") or "").strip().lower()
    if tipo not in ("sector", "empresa"):
        return jsonify({"ok": False, "error": "Parámetro 'tipo' debe ser 'sector' o 'empresa'."}), 400

    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    try:
        n = max(3, min(12, int(data.get("n", 6))))
    except (TypeError, ValueError):
        n = 6
    try:
        dias = max(1, min(60, int(data.get("dias", 7))))
    except (TypeError, ValueError):
        dias = 7

    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400

    if tipo == "sector":
        sector_cfg = _cargar_sector_empresa()
        if not sector_cfg.get("sector"):
            return jsonify({
                "ok": False,
                "error": (
                    "No hay sector configurado para esta empresa. Crea el fichero "
                    f"Empresas/{TICKER_FIJO}/sector.txt con una línea `sector=NOMBRE` "
                    "y, opcionalmente, `subsectores=sub1, sub2, sub3`."
                ),
            }), 400
        bloque_subs = ""
        if sector_cfg.get("subsectores"):
            bloque_subs = "SUBSECTORES: " + ", ".join(sector_cfg["subsectores"])
        prompt = _PROMPT_NOTICIAS_SECTOR.format(
            n=n, dias_recientes=dias,
            sector=sector_cfg["sector"],
            bloque_subsectores=bloque_subs,
        )
        resumen = f"Noticias del sector «{sector_cfg['sector']}»"
        if sector_cfg.get("subsectores"):
            resumen += f" (incluye: {', '.join(sector_cfg['subsectores'])})"
    else:  # empresa
        empresa = _BRANDING.get("empresa") or TICKER_FIJO
        ticker = _ticker_yahoo() or TICKER_FIJO
        bloque_tk = f" (ticker {ticker})" if ticker and ticker != empresa else ""
        prompt = _PROMPT_NOTICIAS_EMPRESA.format(
            n=n, dias_recientes=dias,
            empresa=empresa, bloque_ticker=bloque_tk,
        )
        resumen = f"Noticias de {empresa}"

    log_n = _logging.getLogger("dfin.noticias")
    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=3000, modelo=modelo,
            permitir_busqueda=True, modulo=f"noticias.{tipo}",
        )
    except Exception as e:
        log_n.exception("Fallo buscando noticias (%s): %s", tipo, e)
        return jsonify({"ok": False, "error": f"Error consultando la IA: {e}"}), 500

    noticias = _parsear_noticias_llm(texto)
    log_n.info("Noticias %s: %d items (modelo=%s, n=%d, dias=%d)", tipo, len(noticias), modelo, n, dias)
    return jsonify({
        "ok": True,
        "noticias": noticias,
        "consulta_resumen": resumen,
        "modelo": modelo,
        "n_pedidas": n,
        "dias": dias,
    })


def _construir_cuerpo_correo_noticias(tipo, noticias, consulta_resumen):
    """Compone asunto + cuerpo del correo con las noticias seleccionadas."""
    from datetime import datetime as _dt
    empresa = _BRANDING.get("empresa") or TICKER_FIJO or "DFin AI"
    hoy = _dt.now().strftime("%d/%m/%Y")
    if tipo == "sector":
        asunto = f"Resumen de noticias del sector — {empresa} ({hoy})"
    else:
        asunto = f"Noticias relevantes de {empresa} ({hoy})"

    lineas = [consulta_resumen, "=" * len(consulta_resumen), ""]
    for i, n in enumerate(noticias, start=1):
        titular = n.get("titular", "(sin título)")
        fuente = n.get("fuente", "")
        fecha = n.get("fecha", "")
        resumen = n.get("resumen", "")
        url = n.get("url", "")
        categoria = n.get("categoria", "")
        meta = " · ".join(x for x in (categoria, fuente, fecha) if x)
        lineas.append(f"{i}. {titular}")
        if meta:
            lineas.append(f"   {meta}")
        if resumen:
            lineas.append(f"   {resumen}")
        if url:
            lineas.append(f"   {url}")
        lineas.append("")
    lineas.append("---")
    lineas.append(f"Enviado desde DFin AI · Instancia dedicada a {empresa}.")
    return asunto, "\n".join(lineas)


@app.route("/noticias/preparar-email", methods=["POST"])
def noticias_preparar_email():
    """Prepara (asunto + cuerpo) un correo con las noticias seleccionadas.

    Body JSON: {tipo: 'sector'|'empresa', consulta_resumen: '...', noticias: [...]}
    Devuelve: {ok, asunto, cuerpo}
    """
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    tipo = (data.get("tipo") or "").strip().lower()
    if tipo not in ("sector", "empresa"):
        return jsonify({"ok": False, "error": "Parámetro 'tipo' debe ser 'sector' o 'empresa'."}), 400
    noticias = data.get("noticias") or []
    if not isinstance(noticias, list) or not noticias:
        return jsonify({"ok": False, "error": "No hay noticias seleccionadas."}), 400
    resumen = str(data.get("consulta_resumen") or ("Noticias del sector" if tipo == "sector" else "Noticias de la empresa"))
    asunto, cuerpo = _construir_cuerpo_correo_noticias(tipo, noticias, resumen)
    return jsonify({"ok": True, "asunto": asunto, "cuerpo": cuerpo})


@app.route("/noticias/enviar", methods=["POST"])
def noticias_enviar():
    """Envía el correo preparado. Reutiliza `_enviar_correo_smtp` del módulo IR."""
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    destinatario = (data.get("destinatario") or "").strip()
    destinatario_nombre = (data.get("destinatario_nombre") or "").strip()
    asunto = (data.get("asunto") or "").strip()
    cuerpo = (data.get("cuerpo") or "").strip()

    if not destinatario or "@" not in destinatario:
        return jsonify({"ok": False, "error": "Introduce un email de destinatario válido."}), 400
    if not asunto:
        return jsonify({"ok": False, "error": "El asunto no puede estar vacío."}), 400
    if not cuerpo:
        return jsonify({"ok": False, "error": "El cuerpo del correo está vacío."}), 400

    try:
        _enviar_correo_smtp(destinatario, destinatario_nombre, asunto, cuerpo)
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": _mensaje_error_gmail(e, accion="enviar el correo a través de"),
        }), 500
    return jsonify({"ok": True, "destinatario": destinatario, "asunto": asunto})


# /admin: claves de IA, solo para el administrador (claves_admin.py).


# =====================================================================
# Asistente IA flotante — ayuda de uso + consultas libres
# =====================================================================

_ASISTENTE_GUIA = """La aplicación se llama DFin AI y es una plataforma corporativa
de inteligencia financiera. Su navegación principal está en una sidebar
oscura permanente a la izquierda, organizada en secciones:

Workspace:
- Inicio (/): panel de bienvenida con KPIs del último FY, dos gráficos
  (evolución y composición P&L) y un acceso rápido a los módulos.
- Habla con tus datos (/habla-con-tus-datos): chat con IA sobre los
  indicadores financieros y la documentación corporativa; resuelve
  primero con la base de datos (KPIs del diccionario incluidos) y
  complementa con el repositorio documental. Cada afirmación es
  trazable a su fuente ([EST] para datos, [N] para documentación).
- Panel ejecutivo (/panel-ejecutivo): one-pager A4 con KPIs,
  evolución 5 años, composición P&L y lectura narrativa IA.
  Exportable a PDF.
- Benchmark sectorial (/benchmark): posicionamiento de la compañía
  frente a competidores en múltiplos, márgenes y crecimiento.
  Con narrativa IA y descarga PDF.

Operar:
- Informe narrativo (/analisis): elabora con IA memoria, informe del
  consejo o carta al accionista a partir de los estados financieros.
  Export Word/PDF. También permite descargar los datos en 3 TXT.
- Relación con Stakeholders (/relacion-inversores): bandeja de
  correos de IR con IA que clasifica (minorista/institucional) y
  propone borradores de respuesta trazables.
- Noticias del sector (/noticias): vigilancia continua del sector
  y de la compañía, con envío por correo a interlocutores.
- Informes generados (/informes-generados): histórico de Word/PDF
  exportados.

Preview (en construcción):
- Presupuesto ML, Radar normativo.

Administrar:
- Administración (/admin), Coste de tokens (/coste).

Características transversales:
- Modo noche con toggle en la topbar (icono luna/sol).
- Command Palette con Ctrl+K: salta a cualquier módulo por teclado.
- Ticker Bloomberg bajo la topbar con cotizaciones en vivo
  (empresa + competidores) si la empresa cotiza.
- Diccionario funcional por empresa (Empresas/{TICKER}/diccionario.txt)
  donde se definen sinónimos, explicaciones de partidas y KPIs
  calculados con fórmulas. Se edita desde Habla con tus datos →
  Editar diccionario, con ficha estructurada y vista avanzada.

Preguntas típicas de ayuda: cómo encontrar X, cómo exportar Y,
dónde se cambia el modelo, qué significa un pill-badge, qué hace
tal botón, cómo añadir un KPI al diccionario, etc."""


_PROMPT_ASISTENTE_AYUDA = """Eres el asistente de uso de DFin AI. Ayudas al
usuario a navegar la aplicación, encontrar funcionalidades, interpretar
elementos de la interfaz y entender qué hace cada módulo. Responde en
español, de forma breve y directa. Si te preguntan algo que no tiene que
ver con la aplicación, aclara que para eso es mejor la pestaña
"Preguntar al modelo". Contexto de la aplicación:

{guia}

Pregunta del usuario:
{pregunta}

Respuesta:"""


_PROMPT_ASISTENTE_LIBRE = """Eres un asistente financiero corporativo
operando dentro de DFin AI (plataforma de inteligencia financiera para
Deloitte). Responde en español, con tono profesional, conciso y directo.
Si la pregunta requiere datos específicos de la empresa activa o
documentación corporativa, recomienda al usuario abrir "Habla con tus
datos" para obtener una respuesta trazada y con evidencias. Para
preguntas generales (conceptos financieros, marco contable, metodología),
responde con lo que sepas.

Pregunta: {pregunta}

Respuesta:"""


@app.route("/_api/asistente/preguntar", methods=["POST"])
def asistente_preguntar():
    """Endpoint del asistente IA flotante. Dos modos: 'ayuda' (contexto
    de la aplicación) o 'libre' (pregunta neutra al modelo)."""
    from flask import jsonify
    data = request.get_json(silent=True) or {}
    pregunta = (data.get("pregunta") or "").strip()
    modo = data.get("modo") or "ayuda"
    if modo not in ("ayuda", "libre"):
        modo = "ayuda"
    if not pregunta:
        return jsonify({"ok": False, "error": "La pregunta no puede estar vacía."}), 400
    if len(pregunta) > 2000:
        return jsonify({"ok": False, "error": "Pregunta demasiado larga (máx. 2000)."}), 400

    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    if modo == "ayuda":
        prompt = _PROMPT_ASISTENTE_AYUDA.format(guia=_ASISTENTE_GUIA, pregunta=pregunta)
        max_tokens = 600
    else:
        prompt = _PROMPT_ASISTENTE_LIBRE.format(pregunta=pregunta)
        max_tokens = 900

    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=max_tokens, modelo=modelo,
            permitir_busqueda=False, modulo=f"asistente-{modo}",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500

    return jsonify({
        "ok": True,
        "texto": (texto or "").strip(),
        "modelo": modelo,
        "modo": modo,
    })


# =====================================================================
# Simulación de escenarios What-If (PyG + Cash Flow proyectados)
# =====================================================================

_DRIVERS_DEFAULT = [
    {"id": "var_ingresos",       "nombre": "Variación de ingresos",            "unidad": "pct", "min": -30, "max": 30, "default": 0,
     "descripcion": "Sube o baja los ingresos totales un % respecto al último FY cerrado."},
    {"id": "var_coste_ventas",   "nombre": "Variación del coste de ventas",    "unidad": "pct", "min": -20, "max": 20, "default": 0,
     "descripcion": "Variación proporcional del coste de ventas (con la misma estructura de margen)."},
    {"id": "var_gastos_op",      "nombre": "Variación de gastos operativos",   "unidad": "pct", "min": -20, "max": 20, "default": 0,
     "descripcion": "Variación de gastos operativos (G&A, I+D, ventas, marketing)."},
    {"id": "var_tipo_impositivo","nombre": "Variación del tipo impositivo",    "unidad": "pp",  "min": -10, "max": 10, "default": 0,
     "descripcion": "Cambio en puntos porcentuales sobre la tasa impositiva efectiva actual."},
    {"id": "var_capex",          "nombre": "Variación del CAPEX",              "unidad": "pct", "min": -40, "max": 40, "default": 0,
     "descripcion": "Variación de la inversión en inmovilizado (CAPEX)."},
]
_DRIVERS_PERMITIDOS_UNIDAD = {"pct", "pp"}


def _ruta_drivers_empresa():
    if not TICKER_FIJO:
        return None
    return _ROOT_DIR / "Empresas" / TICKER_FIJO / "escenarios_drivers.json"


def _ruta_escenarios_empresa():
    if not TICKER_FIJO:
        return None
    return _ROOT_DIR / "Empresas" / TICKER_FIJO / "escenarios.json"


def _cargar_drivers_empresa():
    """Devuelve la lista de drivers activos. Si no existe el fichero,
    inicializa con los defaults y lo materializa en disco."""
    ruta = _ruta_drivers_empresa()
    if not ruta:
        return list(_DRIVERS_DEFAULT)
    if not ruta.exists():
        try:
            ruta.parent.mkdir(parents=True, exist_ok=True)
            _escribir_json_atomico(ruta, {"drivers": _DRIVERS_DEFAULT})
        except Exception:  # noqa: BLE001
            pass
        return list(_DRIVERS_DEFAULT)
    try:
        data = json.loads(ruta.read_text(encoding="utf-8"))
        drivers = data.get("drivers")
        if isinstance(drivers, list) and drivers:
            return drivers
    except Exception:  # noqa: BLE001
        pass
    return list(_DRIVERS_DEFAULT)


def _guardar_drivers_empresa(lista):
    ruta = _ruta_drivers_empresa()
    if not ruta:
        raise RuntimeError("No hay empresa activa")
    # Saneamos: cada driver debe tener id, nombre, unidad válida, min/max/default numéricos
    limpios = []
    ids_vistos = set()
    for d in (lista or []):
        if not isinstance(d, dict):
            continue
        did = (d.get("id") or "").strip()
        nombre = (d.get("nombre") or "").strip()
        unidad = (d.get("unidad") or "pct").strip().lower()
        if not did or not nombre or unidad not in _DRIVERS_PERMITIDOS_UNIDAD:
            continue
        if did in ids_vistos:
            continue
        ids_vistos.add(did)
        try:
            mn = float(d.get("min", -20))
            mx = float(d.get("max", 20))
            df = float(d.get("default", 0))
        except (TypeError, ValueError):
            continue
        if mn >= mx:
            continue
        limpios.append({
            "id": did, "nombre": nombre, "unidad": unidad,
            "min": mn, "max": mx, "default": df,
            "descripcion": (d.get("descripcion") or "").strip(),
        })
        if len(limpios) >= 20:
            break
    if not limpios:
        limpios = list(_DRIVERS_DEFAULT)
    ruta.parent.mkdir(parents=True, exist_ok=True)
    _escribir_json_atomico(ruta, {"drivers": limpios})
    return limpios


def _cargar_escenarios_empresa():
    ruta = _ruta_escenarios_empresa()
    if not ruta or not ruta.exists():
        return []
    try:
        data = json.loads(ruta.read_text(encoding="utf-8"))
        return data.get("escenarios") or []
    except Exception:  # noqa: BLE001
        return []


def _guardar_escenarios_empresa(lista):
    ruta = _ruta_escenarios_empresa()
    if not ruta:
        raise RuntimeError("No hay empresa activa")
    ruta.parent.mkdir(parents=True, exist_ok=True)
    _escribir_json_atomico(ruta, {"escenarios": lista})


def _localizar_cashflow(datos, prefijo):
    """Busca la primera fila del cashflow cuyo concepto comience por 'prefijo'.
    Devuelve el valor del último FY cerrado (primera columna no-TTM)."""
    bloque = (datos.get("estados") or {}).get("cashflow") or {}
    periodos = bloque.get("periodos") or []
    filas = bloque.get("filas") or []
    if not periodos or not filas:
        return None
    idx = 0
    for i, p in enumerate(periodos):
        if str(p).strip().upper().startswith("TTM"):
            continue
        idx = i
        break
    for f in filas:
        if (f.get("concepto") or "").startswith(prefijo):
            vals = f.get("valores") or []
            if idx < len(vals):
                return vals[idx]
    return None


def _simular_escenario(datos, valores):
    """Aplica los deltas de cada driver sobre el último FY y devuelve
    PyG + Cash Flow proyectados (base vs escenario) y los márgenes clave."""
    if not datos:
        return None
    periodos = datos.get("periodos") or []
    if not periodos:
        return None
    base = periodos[0]  # último FY cerrado (Yahoo ordena reciente → antiguo)

    def _n(x):
        try:
            return float(x) if x is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    ingresos_b = _n(base.get("ingresos"))
    cv_b       = _n(base.get("coste_ventas"))
    go_b       = _n(base.get("gastos_operativos"))
    da_b       = _n(base.get("da"))
    rf_b       = _n(base.get("resultado_financiero_neto"))
    rai_b      = _n(base.get("resultado_antes_impuestos"))
    imp_b      = _n(base.get("impuestos"))
    bn_b       = _n(base.get("beneficio_neto"))
    tax_rate_b = (imp_b / rai_b * 100.0) if rai_b else 0.0
    bruto_b    = ingresos_b - cv_b
    ebitda_b   = bruto_b - go_b
    ebit_b     = ebitda_b - da_b

    capex_b = _localizar_cashflow(datos, "Inversiones en inmovilizado") or 0.0
    capex_b = abs(_n(capex_b))
    ocf_b   = _n(_localizar_cashflow(datos, "Flujo de caja operativo"))
    fcf_b   = ocf_b - capex_b

    v_ing = valores.get("var_ingresos", 0) / 100.0
    v_cv  = valores.get("var_coste_ventas", 0) / 100.0
    v_go  = valores.get("var_gastos_op", 0) / 100.0
    v_tax = valores.get("var_tipo_impositivo", 0)  # en puntos porcentuales directos
    v_cx  = valores.get("var_capex", 0) / 100.0

    ingresos_e = ingresos_b * (1 + v_ing)
    cv_e       = cv_b * (1 + v_cv)
    bruto_e    = ingresos_e - cv_e
    go_e       = go_b * (1 + v_go)
    ebitda_e   = bruto_e - go_e
    ebit_e     = ebitda_e - da_b
    rf_e       = rf_b
    rai_e      = ebit_e + rf_e
    tax_rate_e = max(0.0, tax_rate_b + v_tax)
    imp_e      = rai_e * (tax_rate_e / 100.0) if rai_e > 0 else 0.0
    bn_e       = rai_e - imp_e

    capex_e = capex_b * (1 + v_cx)
    ocf_e   = bn_e + da_b  # aproximación: WC constante
    fcf_e   = ocf_e - capex_e

    def _fila(concepto, b, e, subtotal=False):
        delta = e - b
        delta_pct = (delta / abs(b) * 100.0) if b else None
        return {"concepto": concepto, "base": b, "escenario": e,
                "delta": delta, "delta_pct": delta_pct, "subtotal": subtotal}

    pyg = [
        _fila("Ingresos", ingresos_b, ingresos_e),
        _fila("Coste de ventas", cv_b, cv_e),
        _fila("Beneficio bruto", bruto_b, bruto_e, subtotal=True),
        _fila("Gastos operativos", go_b, go_e),
        _fila("EBITDA", ebitda_b, ebitda_e, subtotal=True),
        _fila("Amortizaciones (D&A)", da_b, da_b),
        _fila("EBIT", ebit_b, ebit_e, subtotal=True),
        _fila("Resultado financiero neto", rf_b, rf_e),
        _fila("Beneficio antes de impuestos", rai_b, rai_e, subtotal=True),
        _fila("Impuestos", imp_b, imp_e),
        _fila("Beneficio neto", bn_b, bn_e, subtotal=True),
    ]
    cashflow = [
        _fila("Flujo de caja operativo", ocf_b, ocf_e),
        _fila("CAPEX", -capex_b, -capex_e),
        _fila("Flujo de caja libre", fcf_b, fcf_e, subtotal=True),
    ]

    margenes = {
        "margen_ebitda_base": (ebitda_b / ingresos_b * 100.0) if ingresos_b else None,
        "margen_ebitda_esc":  (ebitda_e / ingresos_e * 100.0) if ingresos_e else None,
        "margen_neto_base":   (bn_b / ingresos_b * 100.0) if ingresos_b else None,
        "margen_neto_esc":    (bn_e / ingresos_e * 100.0) if ingresos_e else None,
        "tax_rate_base":      tax_rate_b,
        "tax_rate_esc":       tax_rate_e,
    }

    return {
        "moneda": datos.get("moneda") or "",
        "periodo_base": str(base.get("periodo", ""))[:4],
        "pyg": pyg,
        "cashflow": cashflow,
        "margenes": margenes,
    }


@app.route("/escenarios")
def escenarios():
    if not TICKER_FIJO:
        return redirect(url_for("index"))
    if not _empresa_cotiza():
        return redirect(url_for("index"))
    return render_template(
        "escenarios.html",
        drivers=_cargar_drivers_empresa(),
        escenarios_guardados=_cargar_escenarios_empresa(),
    )


@app.route("/_api/escenarios/drivers", methods=["GET"])
def _api_escenarios_drivers_get():
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    return jsonify({"ok": True, "drivers": _cargar_drivers_empresa(), "default": _DRIVERS_DEFAULT})


@app.route("/_api/escenarios/drivers", methods=["POST"])
def _api_escenarios_drivers_post():
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    lista = data.get("drivers")
    if not isinstance(lista, list):
        return jsonify({"ok": False, "error": "'drivers' debe ser un array."}), 400
    try:
        limpios = _guardar_drivers_empresa(lista)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "drivers": limpios})


@app.route("/_api/escenarios", methods=["GET"])
def _api_escenarios_list():
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    return jsonify({"ok": True, "escenarios": _cargar_escenarios_empresa()})


@app.route("/_api/escenarios", methods=["POST"])
def _api_escenarios_save():
    """Guarda (o actualiza) un escenario con nombre + valores de drivers."""
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    nombre = (data.get("nombre") or "").strip()
    valores = data.get("valores") or {}
    eid = (data.get("id") or "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio."}), 400
    if not isinstance(valores, dict):
        return jsonify({"ok": False, "error": "'valores' debe ser un objeto."}), 400
    actuales = _cargar_escenarios_empresa()
    if eid:
        # Update
        for i, e in enumerate(actuales):
            if e.get("id") == eid:
                actuales[i] = {**e, "nombre": nombre[:80], "valores": valores,
                                "actualizado": _dt.now(_tz.utc).isoformat()}
                break
        else:
            eid = ""
    if not eid:
        eid = str(uuid.uuid4())
        actuales.append({
            "id": eid, "nombre": nombre[:80], "valores": valores,
            "creado": _dt.now(_tz.utc).isoformat(),
            "actualizado": _dt.now(_tz.utc).isoformat(),
        })
    try:
        _guardar_escenarios_empresa(actuales)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True, "id": eid, "escenarios": actuales})


@app.route("/_api/escenarios/<eid>", methods=["DELETE"])
def _api_escenarios_delete(eid):
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    actuales = _cargar_escenarios_empresa()
    nuevos = [e for e in actuales if e.get("id") != eid]
    if len(nuevos) == len(actuales):
        return jsonify({"ok": False, "error": "Escenario no encontrado."}), 404
    try:
        _guardar_escenarios_empresa(nuevos)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/_api/escenarios/simular", methods=["POST"])
def _api_escenarios_simular():
    from flask import jsonify
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": False, "error": "Empresa no cotiza o no hay empresa activa."}), 400
    try:
        datos = _cargar_datos_ticker_fijo()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudieron cargar datos: {e}"}), 500
    data = request.get_json(silent=True) or {}
    valores = data.get("valores") or {}
    if not isinstance(valores, dict):
        return jsonify({"ok": False, "error": "'valores' debe ser un objeto."}), 400
    res = _simular_escenario(datos, valores)
    if not res:
        return jsonify({"ok": False, "error": "Sin datos suficientes para simular."}), 400
    return jsonify({"ok": True, "resultado": res})


def _extraer_json(texto):
    """Extrae el primer objeto JSON del texto bruto del LLM. Soporta code
    fences ```json ... ``` y texto antes/después. Devuelve dict o None."""
    if not texto:
        return None
    t = texto.strip()
    # Quitar fences de código si existen
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", t, re.DOTALL | re.IGNORECASE)
    if m:
        try:
            return json.loads(m.group(1))
        except Exception:  # noqa: BLE001
            pass
    # Busca el primer {...} balanceado
    start = t.find("{")
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(t)):
        c = t[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(t[start:i + 1])
                except Exception:  # noqa: BLE001
                    return None
    return None


@app.route("/_api/escenarios/simular-ia", methods=["POST"])
def _api_escenarios_simular_ia():
    """Delega la simulación del escenario al LLM.

    Enviamos la PyG y el Cash Flow del último FY (completos, sin resumir),
    los drivers con sus valores, y pedimos JSON estructurado con la
    proyección razonada + lectura ejecutiva + alertas.

    El modelo puede aplicar efectos de segundo orden a su criterio:
    apalancamiento operativo, elasticidad precio-coste, impacto en WC, etc.
    """
    from flask import jsonify
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": False, "error": "Empresa no cotiza o no hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    valores = data.get("valores") or {}
    if not isinstance(valores, dict):
        return jsonify({"ok": False, "error": "'valores' debe ser un objeto."}), 400
    nombre_esc = (data.get("nombre") or "Escenario sin nombre").strip()
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)

    try:
        datos = _cargar_datos_ticker_fijo()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudieron cargar datos: {e}"}), 500
    if not datos:
        return jsonify({"ok": False, "error": "Sin datos financieros para esta empresa."}), 400

    periodos = datos.get("periodos") or []
    if not periodos:
        return jsonify({"ok": False, "error": "Sin cuenta de resultados base."}), 400

    base = periodos[0]
    periodo_base_lbl = str(base.get("periodo", ""))[:4]
    moneda = datos.get("moneda") or "n/d"
    # Año siguiente al último FY disponible — es lo que proyectamos
    try:
        anio_siguiente = str(int(periodo_base_lbl) + 1)
    except (TypeError, ValueError):
        anio_siguiente = ""

    # Partidas clave del último FY
    def _n(x):
        try:
            return float(x) if x is not None else 0.0
        except (TypeError, ValueError):
            return 0.0

    ingresos_b = _n(base.get("ingresos"))
    cv_b       = _n(base.get("coste_ventas"))
    bruto_b    = ingresos_b - cv_b
    go_b       = _n(base.get("gastos_operativos"))
    da_b       = _n(base.get("da"))
    ebitda_b   = bruto_b - go_b
    ebit_b     = ebitda_b - da_b
    rf_b       = _n(base.get("resultado_financiero_neto"))
    rai_b      = _n(base.get("resultado_antes_impuestos")) or (ebit_b + rf_b)
    imp_b      = _n(base.get("impuestos"))
    bn_b       = _n(base.get("beneficio_neto")) or (rai_b - imp_b)
    tax_rate_b = (imp_b / rai_b * 100.0) if rai_b else 0.0
    sga_b      = _n(base.get("sga"))
    rd_b       = _n(base.get("rd"))

    capex_b = abs(_n(_localizar_cashflow(datos, "Inversiones en inmovilizado")))
    ocf_b   = _n(_localizar_cashflow(datos, "Flujo de caja operativo"))
    fcf_b   = ocf_b - capex_b

    # Drivers configurados + valor actual
    drivers_cfg = _cargar_drivers_empresa()
    drivers_contexto = []
    for d in drivers_cfg:
        val = valores.get(d["id"], d.get("default", 0) or 0)
        unidad = d.get("unidad", "pct")
        drivers_contexto.append({
            "id": d["id"], "nombre": d["nombre"], "unidad": unidad,
            "valor": val, "descripcion": d.get("descripcion", ""),
        })

    # Contexto como texto
    ctx = [
        f"Empresa: {_BRANDING.get('empresa','')} ({TICKER_FIJO})",
        f"Escenario propuesto: {nombre_esc}",
        f"Ejercicio base: FY{periodo_base_lbl}",
        f"Moneda: {moneda}",
        "",
        "## Datos base del último ejercicio cerrado (importes en unidades de la moneda reporting)",
        "### Cuenta de resultados",
        f"- Ingresos:                       {ingresos_b:,.0f}",
        f"- Coste de ventas:                {cv_b:,.0f}",
        f"- Beneficio bruto:                {bruto_b:,.0f}  (margen {bruto_b/ingresos_b*100 if ingresos_b else 0:.1f}%)",
        f"- Gastos operativos:              {go_b:,.0f}",
        f"    · de los cuales G&A:          {sga_b:,.0f}",
        f"    · de los cuales I+D:          {rd_b:,.0f}",
        f"- EBITDA:                         {ebitda_b:,.0f}  (margen {ebitda_b/ingresos_b*100 if ingresos_b else 0:.1f}%)",
        f"- Amortizaciones (D&A):           {da_b:,.0f}",
        f"- EBIT:                           {ebit_b:,.0f}",
        f"- Resultado financiero neto:      {rf_b:,.0f}",
        f"- Beneficio antes de impuestos:   {rai_b:,.0f}",
        f"- Impuestos:                      {imp_b:,.0f}  (tasa efectiva {tax_rate_b:.1f}%)",
        f"- Beneficio neto:                 {bn_b:,.0f}  (margen {bn_b/ingresos_b*100 if ingresos_b else 0:.1f}%)",
        "",
        "### Flujo de caja",
        f"- Flujo de caja operativo (OCF):  {ocf_b:,.0f}",
        f"- CAPEX (inversión en inmov.):    {capex_b:,.0f}  (salida de caja)",
        f"- Flujo de caja libre (FCF):      {fcf_b:,.0f}",
        "",
        "## Drivers aplicados (unidades: pct = %, pp = puntos porcentuales sobre tasa)",
    ]
    for d in drivers_contexto:
        unidad_txt = "pp" if d["unidad"] == "pp" else "%"
        signo = "+" if (d["valor"] or 0) > 0 else ""
        ctx.append(f"- {d['nombre']} ({d['id']}): {signo}{d['valor']} {unidad_txt}  —  {d['descripcion']}")

    prompt = (
        f"Eres el motor de cálculo del sistema EPM corporativo. Debes "
        f"**proyectar el cierre del ejercicio FY{anio_siguiente or 'próximo'}** "
        f"partiendo del último FY cerrado real (FY{periodo_base_lbl}) y aplicando "
        "los drivers que te indica el usuario. Puedes ejercer criterio para "
        "efectos de segundo orden: apalancamiento operativo, elasticidad "
        "precio-coste (si suben ingresos ¿el coste variable escala proporcional?), "
        "estructura fija vs variable de los gastos operativos, impacto en "
        "working capital sobre el OCF, etc. Explica brevemente las hipótesis "
        "que has tomado en el modelo.\n\n"
        "RESPONDE EXCLUSIVAMENTE con un objeto JSON válido con este schema, "
        "SIN texto antes o después, SIN markdown, SIN bloques de código. Las "
        "cifras numéricas van como números (no strings). Cuando una línea no "
        "cambie respecto a la base, pon el mismo valor.\n\n"
        "{\n"
        '  "razonamiento_breve": "1-2 frases explicando tus supuestos clave.",\n'
        '  "pyg": [\n'
        '    {"concepto": "Ingresos", "base": NUM, "escenario": NUM, "nota": "opcional"},\n'
        '    {"concepto": "Coste de ventas", "base": NUM, "escenario": NUM, "nota": "..."},\n'
        '    {"concepto": "Beneficio bruto", "base": NUM, "escenario": NUM, "subtotal": true},\n'
        '    {"concepto": "Gastos operativos", "base": NUM, "escenario": NUM, "nota": "..."},\n'
        '    {"concepto": "EBITDA", "base": NUM, "escenario": NUM, "subtotal": true},\n'
        '    {"concepto": "Amortizaciones (D&A)", "base": NUM, "escenario": NUM},\n'
        '    {"concepto": "EBIT", "base": NUM, "escenario": NUM, "subtotal": true},\n'
        '    {"concepto": "Resultado financiero neto", "base": NUM, "escenario": NUM},\n'
        '    {"concepto": "Beneficio antes de impuestos", "base": NUM, "escenario": NUM, "subtotal": true},\n'
        '    {"concepto": "Impuestos", "base": NUM, "escenario": NUM, "nota": "tasa aplicada ..."},\n'
        '    {"concepto": "Beneficio neto", "base": NUM, "escenario": NUM, "subtotal": true}\n'
        '  ],\n'
        '  "cashflow": [\n'
        '    {"concepto": "Flujo de caja operativo", "base": NUM, "escenario": NUM, "nota": "..."},\n'
        '    {"concepto": "CAPEX", "base": NEG, "escenario": NEG, "nota": "..."},\n'
        '    {"concepto": "Flujo de caja libre", "base": NUM, "escenario": NUM, "subtotal": true}\n'
        '  ],\n'
        '  "margenes": {\n'
        '    "margen_ebitda_base": NUM, "margen_ebitda_esc": NUM,\n'
        '    "margen_neto_base": NUM, "margen_neto_esc": NUM,\n'
        '    "tax_rate_base": NUM, "tax_rate_esc": NUM\n'
        '  },\n'
        '  "lectura_ejecutiva": "2-3 párrafos cortos en español corporativo explicando el escenario, los impactos relevantes y una lectura global de una línea. Sin bullets, sin títulos.",\n'
        '  "alertas": [\n'
        '    {"tipo": "warning|info|critical", "texto": "ej: el ratio DFN/EBITDA se dispara, o la reducción de OpEx propuesta es poco realista a corto plazo."}\n'
        '  ]\n'
        "}\n\n"
        "Datos:\n" + "\n".join(ctx)
    )

    try:
        texto_bruto, _c = llamar_ia_con_reintentos(
            prompt, max_tokens=3500, modelo=modelo,
            permitir_busqueda=False, modulo="escenarios-ia",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500

    obj = _extraer_json(texto_bruto)
    if not obj or "pyg" not in obj:
        return jsonify({
            "ok": False,
            "error": "El modelo no devolvió un JSON válido con la simulación.",
            "texto_bruto": (texto_bruto or "")[:4000],
        }), 500

    # Enriquecer con deltas calculados server-side (por consistencia visual)
    def _delta(fila):
        try:
            b = float(fila.get("base") or 0)
            e = float(fila.get("escenario") or 0)
            fila["delta"] = e - b
            fila["delta_pct"] = ((e - b) / abs(b) * 100.0) if b else None
        except Exception:  # noqa: BLE001
            fila["delta"] = 0
            fila["delta_pct"] = None
        return fila
    for seccion in ("pyg", "cashflow"):
        obj[seccion] = [_delta(f) for f in (obj.get(seccion) or [])]
    obj["periodo_base"] = periodo_base_lbl
    obj["periodo_proyectado"] = anio_siguiente
    obj["moneda"] = moneda
    # No exponemos el modelo IA — el usuario debe percibir el motor como EPM
    return jsonify({"ok": True, "resultado": obj})


# =====================================================================
# Habla con tus datos — chat mixto (estructurado + RAG) con diccionario
# =====================================================================

def _dir_habla_chats():
    if not TICKER_FIJO:
        return None
    d = _ROOT_DIR / "Empresas" / TICKER_FIJO / "memoria" / "habla"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _ruta_habla_chat(chat_id):
    d = _dir_habla_chats()
    if not d or not chat_id:
        return None
    if not re.fullmatch(r"[0-9a-fA-F\-]{8,64}", chat_id):
        return None
    return d / f"{chat_id}.json"


def _cargar_habla_chat(chat_id):
    ruta = _ruta_habla_chat(chat_id)
    if not ruta or not ruta.exists():
        return None
    try:
        return json.loads(ruta.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.habla").warning("Chat %s ilegible: %s", chat_id, e)
        return None


def _guardar_habla_chat(chat):
    ruta = _ruta_habla_chat(chat.get("id", ""))
    if not ruta:
        return False
    try:
        _escribir_json_atomico(ruta, chat)
        return True
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.habla").warning(
            "No se pudo persistir chat %s: %s", chat.get("id"), e,
        )
        return False


def _listar_habla_chats():
    d = _dir_habla_chats()
    if not d or not d.exists():
        return []
    resumenes = []
    for ruta in d.glob("*.json"):
        try:
            data = json.loads(ruta.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        resumenes.append({
            "id": data.get("id"),
            "titulo": data.get("titulo") or "Conversación sin título",
            "modelo": data.get("modelo"),
            "creado": data.get("creado"),
            "actualizado": data.get("actualizado") or data.get("creado"),
            "n_mensajes": len(data.get("mensajes") or []),
        })
    resumenes.sort(key=lambda r: r.get("actualizado") or "", reverse=True)
    return resumenes


def _cargar_diccionario_activo():
    """Carga el diccionario funcional de la empresa activa (dict + texto)."""
    if not TICKER_FIJO:
        return {}, ""
    try:
        return _dicc.cargar_diccionario_empresa(
            TICKER_FIJO, _ROOT_DIR / "Empresas",
        )
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.habla").warning("Diccionario no cargado: %s", e)
        return {}, ""


def _kpis_precalculados(datos, entradas):
    """Para cada entrada del diccionario con `Formula:`, evalúa el resolver
    server-side y devuelve una lista `[(nombre, valor, trace, presentacion)]`.
    Los fallos se devuelven con valor=None y error en trace (para el prompt).
    """
    resultados = []
    for _k, entrada in entradas.items():
        campos = entrada.get("campos", {})
        formula = (campos.get("formula") or "").strip()
        if not formula:
            continue
        try:
            res = _dicc.resolver_formula(formula, datos, entradas)
        except _dicc.ResolverError as e:
            resultados.append({
                "nombre": entrada.get("nombre"),
                "formula": formula,
                "valor": None,
                "trace": [],
                "error": str(e),
                "presentacion": campos.get("presentacion", ""),
            })
            continue
        resultados.append({
            "nombre": entrada.get("nombre"),
            "formula": formula,
            "valor": res.get("valor"),
            "trace": res.get("trace") or [],
            "error": res.get("error"),
            "presentacion": campos.get("presentacion", ""),
        })
    return resultados


def _bloque_estructurado_para_prompt(datos, kpis):
    """Prepara el bloque de datos estructurados a inyectar en el prompt."""
    if not datos:
        return "(sin datos estructurados disponibles)"
    partes = [_texto_datos_para_prompt(datos)]
    if kpis:
        partes.append("\n--- KPIs YA CALCULADOS (cifras verificadas server-side; cítalas tal cual) ---")
        for k in kpis:
            if k["valor"] is not None:
                trace_txt = " · ".join(
                    f"[{et}={val:,.4g}]" if isinstance(val, (int, float))
                    else f"[{et}=n/d]"
                    for et, val in k["trace"]
                )
                linea = (
                    f"- {k['nombre']} = {k['valor']:,.6g}  ({k['formula']}) · "
                    f"inputs: {trace_txt}"
                )
                if k.get("presentacion"):
                    linea += f"\n    presentar: {k['presentacion']}"
                partes.append(linea)
            else:
                partes.append(
                    f"- {k['nombre']} = (no calculable: {k.get('error') or 'sin datos'})"
                )
    return "\n".join(partes)


_PROMPT_HABLA = """Eres un asistente financiero senior para {empresa}. Respondes preguntas combinando dos fuentes:

  (A) DATOS ESTRUCTURADOS: cifras de los estados financieros ya calculadas y KPIs pre-computados server-side (cifras verificadas).
  (B) DOCUMENTACIÓN CORPORATIVA: fragmentos numerados [1], [2], … de la documentación interna.

REGLAS:
1. PRIORIZA los DATOS ESTRUCTURADOS para cualquier cifra, ratio o KPI numérico. Cítalos como [EST] después de la frase.
   Ejemplo: "El margen EBITDA FY2024 fue 57,8% [EST]."
2. Usa la DOCUMENTACIÓN sólo para contexto cualitativo, estrategia, explicaciones o datos que no están en el bloque estructurado.
   Cada afirmación extraída de la documentación lleva su marcador numérico [N] inline.
   Ejemplo: "La dirección señala que la inversión continuará siendo elevada [2]."
3. Puedes COMBINAR ambas fuentes en una misma respuesta cuando la pregunta lo requiera (dato + explicación).
4. Si una cifra NO está en el bloque estructurado y tampoco en los fragmentos documentales, di literalmente:
   «No dispongo de esa información ni en los datos financieros ni en la documentación cargada.»
5. NUNCA inventes cifras. NUNCA uses conocimiento del mundo externo.
6. Usa el DICCIONARIO FUNCIONAL para interpretar correctamente términos, sinónimos corporativos y reglas de presentación.
7. Tono profesional, en español. Respuesta directa y concisa.
8. CENTRA LA RESPUESTA en lo que el usuario pregunta y NADA más. NO añadas KPIs, ratios ni comentarios colaterales que no correspondan directamente a la pregunta: aunque dispongas de muchos KPIs pre-calculados en los DATOS ESTRUCTURADOS, SÓLO utiliza y menciona los que son necesarios para responder. Si la pregunta es puramente cualitativa o documental (ej.: plantilla, hitos, estrategia, etc.), responde sin incluir cifras ni KPIs no solicitados.

FORMATO DE LA RESPUESTA:
- Cuerpo con marcadores [EST] y [N] inline.
- Después una LÍNEA EN BLANCO y la marca literal `---CITAS---` en una línea sola (solo si has usado algún [N]; omítela si solo usaste [EST]).
- A continuación, una cita textual por cada [N] usado, en el idioma original del fragmento, entre comillas angulares:
    [1] «texto literal del fragmento 1»
    [2] «texto literal del fragmento 2»
  Máximo ~40 palabras por cita. Solo marcadores que hayas usado.

{bloque_historial}
========== DATOS ESTRUCTURADOS ==========
Moneda: {moneda}. Último ejercicio: {periodo_ultimo}.

{bloque_estructurado}

========== DICCIONARIO FUNCIONAL CORPORATIVO ==========
{bloque_diccionario}

========== DOCUMENTACIÓN CORPORATIVA (fragmentos) ==========
{bloque_fragmentos}

========== PREGUNTA DEL USUARIO ==========
{pregunta}

RESPUESTA:"""


def _construir_prompt_habla(pregunta, datos, kpis, entradas_dicc, fragmentos_texto, historial, fuente):
    """Compone el prompt mixto en función de la fuente seleccionada."""
    bloque_historial = ""
    if historial:
        recientes = historial[-6:]
        lineas = ["HISTORIAL DE LA CONVERSACIÓN (turnos previos):"]
        for msg in recientes:
            rol = "Usuario" if msg.get("rol") == "user" else "Asistente"
            lineas.append(f"{rol}: {msg.get('contenido', '')}")
        bloque_historial = "\n".join(lineas) + "\n\n"

    moneda = (datos or {}).get("moneda") or "n/d"
    periodo_ultimo = "n/d"
    periodos = (datos or {}).get("periodos") or []
    if periodos:
        periodo_ultimo = str(periodos[0].get("periodo", "n/d"))

    # Según fuente seleccionada, podemos vaciar uno de los dos bloques.
    if fuente == "solo_doc":
        bloque_estructurado = "(fuente estructurada desactivada por el usuario para esta pregunta)"
        bloque_diccionario = "(diccionario desactivado por el usuario)"
    else:
        bloque_estructurado = _bloque_estructurado_para_prompt(datos, kpis)
        bloque_diccionario = _dicc.diccionario_a_texto_prompt(entradas_dicc) or "(sin diccionario cargado)"

    if fuente == "solo_est":
        bloque_fragmentos = "(fuente documental desactivada por el usuario)"
    else:
        bloque_fragmentos = fragmentos_texto or "(no se han encontrado fragmentos relevantes)"

    return _PROMPT_HABLA.format(
        empresa=_BRANDING.get("empresa", "la empresa"),
        bloque_historial=bloque_historial,
        moneda=moneda,
        periodo_ultimo=periodo_ultimo,
        bloque_estructurado=bloque_estructurado,
        bloque_diccionario=bloque_diccionario,
        bloque_fragmentos=bloque_fragmentos,
        pregunta=pregunta,
    )


@app.route("/habla-con-tus-datos")
def habla_con_tus_datos():
    if not TICKER_FIJO:
        return redirect(url_for("index"))
    fuente = request.args.get("fuente", "auto")
    if fuente not in ("auto", "solo_est", "solo_doc", "mixto"):
        fuente = "auto"
    return render_template(
        "habla_con_tus_datos.html",
        fuente_inicial=fuente,
        tiene_estructurado=_empresa_cotiza(),
    )


@app.route("/habla-con-tus-datos/chats", methods=["GET"])
def habla_listar_chats():
    from flask import jsonify
    return jsonify({"ok": True, "chats": _listar_habla_chats()})


@app.route("/habla-con-tus-datos/chats", methods=["POST"])
def habla_crear_chat():
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    ahora = _dt.now(_tz.utc).isoformat()
    chat = {
        "id": str(uuid.uuid4()),
        "ticker": TICKER_FIJO,
        "titulo": "Nueva conversación",
        "modelo": MODELO_POR_DEFECTO,
        "creado": ahora,
        "actualizado": ahora,
        "mensajes": [],
    }
    _guardar_habla_chat(chat)
    return jsonify({"ok": True, "chat": chat})


@app.route("/habla-con-tus-datos/chats/<chat_id>", methods=["GET"])
def habla_leer_chat(chat_id):
    from flask import jsonify
    chat = _cargar_habla_chat(chat_id)
    if not chat:
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    return jsonify({"ok": True, "chat": chat})


@app.route("/habla-con-tus-datos/chats/<chat_id>", methods=["DELETE"])
def habla_borrar_chat(chat_id):
    from flask import jsonify
    ruta = _ruta_habla_chat(chat_id)
    if not ruta or not ruta.exists():
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    try:
        ruta.unlink()
    except OSError as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/habla-con-tus-datos/chats/<chat_id>", methods=["PATCH"])
def habla_renombrar_chat(chat_id):
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz
    data = request.get_json(silent=True) or {}
    nuevo = (data.get("titulo") or "").strip()
    if not nuevo:
        return jsonify({"ok": False, "error": "Título vacío."}), 400
    chat = _cargar_habla_chat(chat_id)
    if not chat:
        return jsonify({"ok": False, "error": "Conversación no encontrada."}), 404
    chat["titulo"] = nuevo[:120]
    chat["actualizado"] = _dt.now(_tz.utc).isoformat()
    _guardar_habla_chat(chat)
    return jsonify({"ok": True, "chat": chat})


@app.route("/habla-con-tus-datos/preguntar", methods=["POST"])
def habla_preguntar():
    from flask import jsonify
    from datetime import datetime as _dt, timezone as _tz

    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400

    data = request.get_json(silent=True) or {}
    chat_id = (data.get("chat_id") or "").strip()
    pregunta = (data.get("pregunta") or "").strip()
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    fuente = data.get("fuente") or "auto"
    if fuente not in ("auto", "solo_est", "solo_doc", "mixto"):
        fuente = "auto"

    if not pregunta:
        return jsonify({"ok": False, "error": "La pregunta no puede estar vacía."}), 400
    if len(pregunta) > 4000:
        return jsonify({"ok": False, "error": "Pregunta demasiado larga (máx. 4000)."}), 400

    chat = _cargar_habla_chat(chat_id) if chat_id else None
    if not chat:
        ahora = _dt.now(_tz.utc).isoformat()
        chat = {
            "id": str(uuid.uuid4()),
            "ticker": TICKER_FIJO,
            "titulo": _titulo_desde_pregunta(pregunta),
            "modelo": modelo,
            "creado": ahora,
            "actualizado": ahora,
            "mensajes": [],
        }
    elif not chat.get("mensajes"):
        chat["titulo"] = _titulo_desde_pregunta(pregunta)

    # --- Carga de datos estructurados (si la empresa cotiza y la fuente lo requiere) ---
    datos = None
    entradas_dicc = {}
    kpis = []
    if fuente != "solo_doc" and _empresa_cotiza():
        try:
            datos = _cargar_datos_ticker_fijo()
        except Exception as e:  # noqa: BLE001
            _logging.getLogger("dfin.habla").warning("Datos estructurados no cargados: %s", e)
            datos = None
        if datos:
            entradas_dicc, _texto = _cargar_diccionario_activo()
            kpis = _kpis_precalculados(datos, entradas_dicc)

    # --- Recuperación RAG ---
    fragmentos_texto = ""
    fuentes_por_numero = {}
    if fuente != "solo_est":
        hits = _hits_locales_para_consulta(pregunta, top_k=6)
        fragmentos_texto, fuentes_por_numero = _formatear_fragmentos_numerados(hits)
    sin_fragmentos = not fuentes_por_numero

    # --- Construcción de prompt y llamada ---
    prompt = _construir_prompt_habla(
        pregunta, datos, kpis, entradas_dicc,
        fragmentos_texto, chat.get("mensajes", []), fuente,
    )

    try:
        respuesta_bruta, _citas_modelo = llamar_ia_con_reintentos(
            prompt, max_tokens=2000, modelo=modelo,
            permitir_busqueda=False, modulo="habla-con-tus-datos",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Error al consultar la IA: {e}"}), 500

    cuerpo, citas = _parsear_respuesta_con_citas(respuesta_bruta, fuentes_por_numero)

    # KPIs usados por el frontend como "evidencias estructuradas".
    # Nota importante: los KPIs se precalculan todos para alimentar el prompt,
    # pero sólo mostramos al usuario los que la respuesta cita explícitamente.
    # Si la pregunta era puramente documental, la lista queda vacía.
    def _norm_txt(s):
        import unicodedata as _ud
        return _ud.normalize("NFKD", (s or "").lower()).encode("ascii", "ignore").decode()

    _cuerpo_norm = _norm_txt(cuerpo)
    kpis_usados = []
    for k in kpis:
        if k.get("valor") is None:
            continue
        nombre_norm = _norm_txt(k.get("nombre"))
        if nombre_norm and nombre_norm in _cuerpo_norm:
            kpis_usados.append({
                "nombre": k["nombre"],
                "formula": k["formula"],
                "valor": k["valor"],
                "trace": [
                    {"etiqueta": et, "valor": val}
                    for et, val in k["trace"]
                ],
                "error": k.get("error"),
            })

    ahora = _dt.now(_tz.utc).isoformat()
    chat["mensajes"].append({
        "rol": "user",
        "contenido": pregunta,
        "ts": ahora,
    })
    chat["mensajes"].append({
        "rol": "assistant",
        "contenido": cuerpo,
        "citas": citas,
        "kpis": kpis_usados,
        "modelo": modelo,
        "fuente": fuente,
        "ts": ahora,
    })
    chat["modelo"] = modelo
    chat["actualizado"] = ahora
    _guardar_habla_chat(chat)

    return jsonify({
        "ok": True,
        "chat_id": chat["id"],
        "titulo": chat["titulo"],
        "respuesta": cuerpo,
        "citas": citas,
        "kpis": kpis_usados,
        "modelo": modelo,
        "fuente": fuente,
        "ts": ahora,
        "sin_fragmentos": sin_fragmentos,
        "sin_estructurado": datos is None,
    })


@app.route("/habla-con-tus-datos/diccionario", methods=["GET"])
def habla_leer_diccionario():
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    entradas, texto = _cargar_diccionario_activo()
    plantilla_ruta = _ROOT_DIR / "plantillas" / "diccionario.txt"
    plantilla = ""
    if not texto and plantilla_ruta.exists():
        try:
            plantilla = plantilla_ruta.read_text(encoding="utf-8")
        except OSError:
            plantilla = ""
    # Serializamos las entradas a JSON "amable" para la ficha estructurada.
    entradas_json = []
    for _k, e in entradas.items():
        campos = e.get("campos", {})
        entradas_json.append({
            "nombre": e.get("nombre", ""),
            "clave": e.get("clave_norm", ""),
            "definicion": campos.get("definicion", ""),
            "sinonimos": [s.strip() for s in re.split(r"[;,]", campos.get("sinonimos") or "") if s.strip()],
            "formula": campos.get("formula", ""),
            "presentacion": campos.get("presentacion", ""),
            "tags": [t.strip() for t in re.split(r"[;,]", campos.get("tags") or "") if t.strip()],
        })
    # Ordenar alfabéticamente por nombre (case-insensitive).
    entradas_json.sort(key=lambda e: e["nombre"].lower())
    return jsonify({
        "ok": True,
        "texto": texto,
        "entradas": entradas_json,
        "n_entradas": len(entradas),
        "plantilla_disponible": bool(plantilla),
        "plantilla": plantilla,
    })


@app.route("/habla-con-tus-datos/kpis/calcular", methods=["GET"])
def habla_kpis_calcular():
    """Calcula el valor actual de todos los KPIs del diccionario (entradas
    con Formula:) contra los datos estructurados del último FY cerrado.

    Devuelve `[{nombre, formula, valor, trace, error, presentacion}, ...]`.
    """
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    entradas, _texto = _cargar_diccionario_activo()
    datos = None
    if _empresa_cotiza():
        try:
            datos = _cargar_datos_ticker_fijo()
        except Exception:  # noqa: BLE001
            datos = None
    if not datos:
        return jsonify({"ok": True, "kpis": [], "sin_datos": True})
    kpis = _kpis_precalculados(datos, entradas)
    # Normalizamos para el frontend
    out = [{
        "nombre": k["nombre"],
        "formula": k["formula"],
        "valor": k["valor"],
        "error": k.get("error"),
        "presentacion": k.get("presentacion", ""),
        "trace": [{"etiqueta": e, "valor": v} for e, v in (k.get("trace") or [])],
    } for k in kpis]
    return jsonify({"ok": True, "kpis": out, "periodo": (datos.get("periodos") or [{}])[0].get("periodo", "")})


@app.route("/habla-con-tus-datos/partidas", methods=["GET"])
def habla_listar_partidas():
    """Devuelve la lista de partidas disponibles en el dataset de la empresa
    activa, para el autocompletar de referencias [X] en el editor de fórmulas.
    """
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    if not _empresa_cotiza():
        return jsonify({"ok": True, "partidas": []})
    try:
        datos = _cargar_datos_ticker_fijo()
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500
    if not datos:
        return jsonify({"ok": True, "partidas": []})
    nombres = set()
    # 1) Campos de alto nivel de datos.periodos
    etiquetas = [
        "Ingresos totales", "Coste de los ingresos", "Beneficio bruto",
        "Gastos operativos", "EBITDA", "EBIT", "Amortizaciones (D&A)",
        "Gastos generales y de administración", "Investigación y desarrollo",
        "Ingresos por intereses", "Gastos por intereses",
        "Resultado financiero neto", "Beneficio antes de impuestos",
        "Provisión para impuestos sobre la renta", "Beneficio neto",
        "BPA básico", "BPA diluido",
    ]
    nombres.update(etiquetas)
    # 2) Conceptos reales de los tres estados
    estados = datos.get("estados") or {}
    for clave in ("income_statement", "balance_sheet", "cashflow"):
        bloque = estados.get(clave) or {}
        for fila in bloque.get("filas") or []:
            concepto = fila.get("concepto") or ""
            if concepto:
                nombres.add(concepto)
    return jsonify({
        "ok": True,
        "partidas": sorted(nombres, key=lambda s: s.lower()),
    })


@app.route("/habla-con-tus-datos/diccionario/entrada", methods=["POST"])
def habla_guardar_entrada():
    """Crea o actualiza UNA entrada del diccionario (modo ficha estructurada).

    Body JSON:
        {
          "nombre": "<nombre canónico>",            (req)
          "clave_original": "<clave previa si editas>",  (opcional)
          "definicion": "",
          "sinonimos": ["alias1", "alias2"],
          "formula": "[X] + [Y]",
          "presentacion": "",
          "tags": ["tag1"]
        }

    Devuelve `{ok, warnings, n_entradas}` donde `warnings` puede contener:
      - `duplicado`: ya había una entrada con ese nombre.
      - `sinonimos_colision`: alias que ya pertenecen a otra entrada.
      - `formula_error`: la fórmula no parsea o referencia partidas inexistentes.
    """
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    nombre = (data.get("nombre") or "").strip()
    if not nombre:
        return jsonify({"ok": False, "error": "El nombre es obligatorio."}), 400
    if len(nombre) > 200:
        return jsonify({"ok": False, "error": "Nombre demasiado largo."}), 400
    definicion = (data.get("definicion") or "").strip()
    sinonimos = [s.strip() for s in (data.get("sinonimos") or []) if s and s.strip()]
    formula = (data.get("formula") or "").strip()
    presentacion = (data.get("presentacion") or "").strip()
    tags = [t.strip() for t in (data.get("tags") or []) if t and t.strip()]
    clave_original = (data.get("clave_original") or "").strip().lower()

    # Carga actual
    entradas, texto = _cargar_diccionario_activo()
    clave_nueva = _dicc._normalizar(nombre)

    warnings = []

    # Si editas y cambias de nombre, quita la clave antigua
    if clave_original and clave_original != clave_nueva and clave_original in entradas:
        del entradas[clave_original]

    # Aviso de duplicado al crear
    if not clave_original and clave_nueva in entradas:
        warnings.append({
            "tipo": "duplicado",
            "mensaje": f"Ya existe una entrada '{entradas[clave_nueva].get('nombre')}' con ese nombre; se sobrescribe.",
        })

    # Sinónimos colisionan con otra entrada
    sin_norm = {_dicc._normalizar(s): s for s in sinonimos}
    colisiones = []
    for k, e in entradas.items():
        if k == clave_nueva:
            continue
        existentes = [s.strip() for s in re.split(r"[;,]", (e.get("campos", {}).get("sinonimos") or "")) if s.strip()]
        for s_ex in existentes:
            if _dicc._normalizar(s_ex) in sin_norm:
                colisiones.append({"sinonimo": sin_norm[_dicc._normalizar(s_ex)], "en": e.get("nombre")})
    if colisiones:
        warnings.append({
            "tipo": "sinonimos_colision",
            "mensaje": "Alias ya en uso en otras entradas: " +
                       ", ".join(f"{c['sinonimo']} → {c['en']}" for c in colisiones),
            "detalle": colisiones,
        })

    # Validación de fórmula: parseo + verificar referencias
    if formula:
        # Intentamos resolver contra los datos actuales si existen; sin
        # datos, solo chequeamos que parsee con AST seguro usando valores
        # dummy 1.0.
        try:
            datos_dummy = None
            if _empresa_cotiza():
                try:
                    datos_dummy = _cargar_datos_ticker_fijo()
                except Exception:  # noqa: BLE001
                    datos_dummy = None
            refs = re.findall(r"\[([^\]]+)\]", formula)
            if not refs:
                warnings.append({"tipo": "formula_error",
                                 "mensaje": "La fórmula no contiene referencias [Nombre]."})
            else:
                # Validamos referencias contra el dataset real (si tenemos)
                if datos_dummy:
                    entradas_temp = dict(entradas)
                    # Insertamos la entrada tal como quedará para permitir
                    # auto-referencias en la validación recursiva.
                    entradas_temp[clave_nueva] = {
                        "nombre": nombre, "clave_norm": clave_nueva,
                        "campos": {"formula": formula, "sinonimos": "; ".join(sinonimos)},
                    }
                    res = _dicc.resolver_formula(formula, datos_dummy, entradas_temp)
                    if not res.get("ok"):
                        warnings.append({
                            "tipo": "formula_error",
                            "mensaje": f"Fórmula no resoluble ahora: {res.get('error')}",
                        })
        except Exception as e:  # noqa: BLE001
            warnings.append({"tipo": "formula_error",
                             "mensaje": f"Error validando fórmula: {e}"})

    # Compone el nuevo bloque y reescribe el fichero completo
    entradas[clave_nueva] = {
        "nombre": nombre,
        "clave_norm": clave_nueva,
        "campos": {
            **({"definicion": definicion} if definicion else {}),
            **({"sinonimos": "; ".join(sinonimos)} if sinonimos else {}),
            **({"formula": formula} if formula else {}),
            **({"presentacion": presentacion} if presentacion else {}),
            **({"tags": ", ".join(tags)} if tags else {}),
        },
    }

    nuevo_texto = _diccionario_a_texto_plano(entradas, texto)
    try:
        _dicc.guardar_diccionario_empresa(TICKER_FIJO, nuevo_texto, _ROOT_DIR / "Empresas")
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudo guardar: {e}"}), 500

    return jsonify({
        "ok": True,
        "warnings": warnings,
        "n_entradas": len(entradas),
    })


@app.route("/habla-con-tus-datos/diccionario/entrada/<path:clave>", methods=["DELETE"])
def habla_borrar_entrada(clave):
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    entradas, texto = _cargar_diccionario_activo()
    clave_norm = _dicc._normalizar(clave)
    if clave_norm not in entradas:
        return jsonify({"ok": False, "error": "Entrada no encontrada."}), 404
    nombre = entradas[clave_norm].get("nombre", clave)
    del entradas[clave_norm]
    nuevo_texto = _diccionario_a_texto_plano(entradas, texto)
    try:
        _dicc.guardar_diccionario_empresa(TICKER_FIJO, nuevo_texto, _ROOT_DIR / "Empresas")
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudo guardar: {e}"}), 500
    return jsonify({"ok": True, "borrada": nombre, "n_entradas": len(entradas)})


def _diccionario_a_texto_plano(entradas, texto_original=""):
    """Serializa el dict de entradas al formato bloque plano del .txt.

    Conserva el preámbulo de comentarios del texto original (líneas '#' antes
    de la primera entrada) para no perder los metadatos / instrucciones.
    """
    preambulo = ""
    if texto_original:
        lineas_prev = texto_original.splitlines()
        buffer = []
        for ln in lineas_prev:
            s = ln.strip()
            if not s or s.startswith("#"):
                buffer.append(ln)
                continue
            break
        preambulo = "\n".join(buffer).rstrip() + "\n\n" if buffer else ""

    bloques = []
    # Ordenar alfabéticamente por nombre para legibilidad
    orden = sorted(entradas.values(), key=lambda e: e.get("nombre", "").lower())
    for e in orden:
        campos = e.get("campos", {})
        bloque = [e.get("nombre", "")]
        if campos.get("definicion"):
            bloque.append(f"Definicion: {campos['definicion']}")
        if campos.get("sinonimos"):
            bloque.append(f"Sinonimos: {campos['sinonimos']}")
        if campos.get("formula"):
            bloque.append(f"Formula: {campos['formula']}")
        if campos.get("presentacion"):
            bloque.append(f"Presentacion: {campos['presentacion']}")
        if campos.get("tags"):
            bloque.append(f"Tags: {campos['tags']}")
        bloques.append("\n".join(bloque))
    return preambulo + "\n\n".join(bloques) + "\n"


@app.route("/habla-con-tus-datos/diccionario", methods=["POST"])
def habla_guardar_diccionario():
    from flask import jsonify
    if not TICKER_FIJO:
        return jsonify({"ok": False, "error": "No hay empresa activa."}), 400
    data = request.get_json(silent=True) or {}
    texto = data.get("texto", "")
    if not isinstance(texto, str):
        return jsonify({"ok": False, "error": "El cuerpo debe tener 'texto' (string)."}), 400
    if len(texto) > 500_000:
        return jsonify({"ok": False, "error": "Diccionario demasiado grande (máx. 500 KB)."}), 400
    try:
        # Validamos que parsea antes de guardar
        entradas = _dicc.parsear_diccionario(texto)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Error de formato: {e}"}), 400
    try:
        _dicc.guardar_diccionario_empresa(
            TICKER_FIJO, texto, _ROOT_DIR / "Empresas",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudo guardar: {e}"}), 500
    return jsonify({"ok": True, "n_entradas": len(entradas)})


# =====================================================================
# Benchmark sectorial automático
# =====================================================================

# Cache por ticker de fundamentales de benchmark (yfinance .info es lento).
# TTL largo porque los fundamentales cambian trimestralmente, no por minuto.
_BENCHMARK_CACHE = {}  # ticker -> (ts, dict)
_BENCHMARK_TTL = 30 * 60  # 30 minutos


def _obtener_metricas_benchmark(ticker_symbol):
    """Devuelve métricas fundamentales de mercado para comparativa sectorial.

    Combina fast_info (rápido) con un subconjunto de .info (lento, cacheado).
    None si no se puede obtener nada útil.
    """
    import time as _t
    cached = _BENCHMARK_CACHE.get(ticker_symbol)
    ahora = _t.time()
    if cached and (ahora - cached[0]) < _BENCHMARK_TTL:
        return cached[1]

    try:
        tk = yf.Ticker(ticker_symbol)
        fi = tk.fast_info
        try:
            info = tk.info or {}
        except Exception:  # noqa: BLE001
            info = {}

        def _n(v):
            try:
                if v is None:
                    return None
                v = float(v)
                if v != v or v in (float("inf"), float("-inf")):
                    return None
                return v
            except (TypeError, ValueError):
                return None

        price = _n(getattr(fi, "last_price", None))
        prev = _n(getattr(fi, "previous_close", None))
        change_pct = None
        if price is not None and prev not in (None, 0):
            change_pct = (price - prev) / prev * 100

        datos = {
            "ticker": ticker_symbol,
            "nombre": info.get("shortName") or info.get("longName") or ticker_symbol,
            "sector": info.get("sector") or "",
            "industria": info.get("industry") or "",
            "currency": info.get("currency") or getattr(fi, "currency", "") or "",
            "price": price,
            "change_pct": change_pct,
            "market_cap": _n(info.get("marketCap") or getattr(fi, "market_cap", None)),
            "pe": _n(info.get("trailingPE")),
            "price_to_book": _n(info.get("priceToBook")),
            "profit_margin": _n(info.get("profitMargins")),  # 0-1
            "gross_margin": _n(info.get("grossMargins")),
            "ebitda_margin": _n(info.get("ebitdaMargins")),
            "operating_margin": _n(info.get("operatingMargins")),
            "revenue_growth": _n(info.get("revenueGrowth")),  # 0-1
            "earnings_growth": _n(info.get("earningsGrowth")),
            "dividend_yield": _n(info.get("dividendYield")),
            "beta": _n(info.get("beta")),
            "revenue_ttm": _n(info.get("totalRevenue")),
            "year_high": _n(getattr(fi, "year_high", None) or info.get("fiftyTwoWeekHigh")),
            "year_low": _n(getattr(fi, "year_low", None) or info.get("fiftyTwoWeekLow")),
        }
        _BENCHMARK_CACHE[ticker_symbol] = (ahora, datos)
        return datos
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.benchmark").warning(
            "Fallo benchmark %s: %s", ticker_symbol, e,
        )
        return None


@app.route("/benchmark")
def benchmark():
    """Página de benchmark sectorial: empresa activa vs competidores."""
    if not TICKER_FIJO:
        return redirect(url_for("index"))
    if not _empresa_cotiza():
        return redirect(url_for("index"))

    principal = _ticker_yahoo() or TICKER_FIJO
    competidores = _cargar_competidores_empresa() or []
    tickers = [principal] + [c for c in competidores if c != principal]
    # Tope defensivo
    tickers = tickers[:20]

    from concurrent.futures import ThreadPoolExecutor
    resultados = []
    try:
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(tickers)))) as ex:
            for r in ex.map(_obtener_metricas_benchmark, tickers):
                if r:
                    resultados.append(r)
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.benchmark").warning("Benchmark batch: %s", e)

    # Dejar el principal primero en la tabla
    resultados.sort(key=lambda r: 0 if r["ticker"] == principal else 1)

    # Calcular medianas de competidores (excluyendo la principal) para el "vs peers"
    def _mediana(valores):
        vs = [v for v in valores if v is not None]
        if not vs:
            return None
        vs = sorted(vs)
        n = len(vs)
        m = n // 2
        return vs[m] if n % 2 else (vs[m - 1] + vs[m]) / 2

    peers = [r for r in resultados if r["ticker"] != principal]
    metricas_clave = [
        "pe", "price_to_book", "profit_margin", "gross_margin",
        "ebitda_margin", "operating_margin", "revenue_growth",
        "earnings_growth", "dividend_yield", "beta",
    ]
    medianas = {k: _mediana([p.get(k) for p in peers]) for k in metricas_clave}

    return render_template(
        "benchmark.html",
        resultados=resultados,
        principal=principal,
        competidores=competidores,
        medianas=medianas,
    )


@app.route("/benchmark/narrativa", methods=["POST"])
def benchmark_narrativa():
    """Lectura narrativa IA de la comparativa sectorial."""
    from flask import jsonify
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": False, "error": "Benchmark no disponible para esta empresa."}), 400

    principal = _ticker_yahoo() or TICKER_FIJO
    competidores = _cargar_competidores_empresa() or []
    tickers = [principal] + [c for c in competidores if c != principal]
    tickers = tickers[:20]

    from concurrent.futures import ThreadPoolExecutor
    resultados = []
    try:
        with ThreadPoolExecutor(max_workers=min(8, max(1, len(tickers)))) as ex:
            for r in ex.map(_obtener_metricas_benchmark, tickers):
                if r:
                    resultados.append(r)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Fallo recuperando métricas: {e}"}), 500
    resultados.sort(key=lambda r: 0 if r["ticker"] == principal else 1)
    if not resultados:
        return jsonify({"ok": False, "error": "Sin datos para generar la narrativa."}), 400

    def _fmt_num(v):
        if v is None:
            return "n/d"
        if abs(v) >= 1e9: return f"{v/1e9:.1f}B"
        if abs(v) >= 1e6: return f"{v/1e6:.1f}M"
        return f"{v:.2f}"

    def _fmt_pct(v):
        return f"{v*100:.1f}%" if v is not None else "n/d"

    lineas = [
        f"Empresa principal: {resultados[0].get('nombre')} ({principal})",
        f"Sector: {resultados[0].get('sector') or 'n/d'}",
        f"Industria: {resultados[0].get('industria') or 'n/d'}",
        f"Competidores analizados: {len(resultados) - 1}",
        "",
        "Métricas por compañía:",
    ]
    for r in resultados:
        etiqueta = "[PRINCIPAL] " if r["ticker"] == principal else ""
        lineas.append(
            f"- {etiqueta}{r.get('ticker')} ({r.get('nombre')}): "
            f"MarketCap={_fmt_num(r.get('market_cap'))}, "
            f"P/E={_fmt_num(r.get('pe'))}, "
            f"P/B={_fmt_num(r.get('price_to_book'))}, "
            f"MgEBITDA={_fmt_pct(r.get('ebitda_margin'))}, "
            f"MgNeto={_fmt_pct(r.get('profit_margin'))}, "
            f"CrecIng={_fmt_pct(r.get('revenue_growth'))}, "
            f"CrecBPA={_fmt_pct(r.get('earnings_growth'))}, "
            f"DivYld={_fmt_pct(r.get('dividend_yield'))}, "
            f"Beta={_fmt_num(r.get('beta'))}"
        )
    datos_ctx = "\n".join(lineas)

    prompt = (
        "Eres analista financiero senior en una firma Big Four. Redacta una "
        "**lectura comparativa sectorial** con los datos siguientes: la "
        "empresa principal frente a sus competidores directos. Idioma: español "
        "neutro corporativo. Formato: 3 a 4 párrafos cortos, sin bullets, sin "
        "títulos, sin tablas, sin fuentes, sin disclaimers. Máximo 260 "
        "palabras. Tono factual y ejecutivo. Debe cubrir: (1) posicionamiento "
        "de la empresa principal en valoración (P/E, P/B) frente a los peers; "
        "(2) comparativa de márgenes (EBITDA, operativo, neto); (3) perfil de "
        "crecimiento (ingresos y BPA) y retribución (dividend yield); (4) una "
        "lectura global que destaque dónde la empresa principal lidera y dónde "
        "queda por debajo de la mediana sectorial. No inventes cifras más allá "
        "de las aportadas.\n\nDatos:\n" + datos_ctx
    )

    data = request.get_json(silent=True) or {}
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=1200, modelo=modelo,
            permitir_busqueda=False, modulo="benchmark",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500

    texto = (texto or "").strip()
    if not texto:
        return jsonify({"ok": False, "error": "El modelo no devolvió texto."}), 500

    return jsonify({"ok": True, "texto": texto, "modelo": modelo})


# =====================================================================
# Panel Ejecutivo (one-pager A4)
# =====================================================================

@app.route("/panel-ejecutivo")
def panel_ejecutivo():
    """One-pager vendible a dirección: KPIs + evolución + composición
    P&L + narrativa IA. Pensado para impresión A4 / "Guardar como PDF"
    del navegador (CSS @media print).
    """
    if not TICKER_FIJO:
        return redirect(url_for("index"))
    if not _empresa_cotiza():
        # Para no cotizadas no tenemos datos de Yahoo que mostrar.
        return redirect(url_for("index"))

    datos = None
    dashboard = None
    try:
        datos = _cargar_datos_ticker_fijo()
        dashboard = _resumen_dashboard_home(datos)
    except Exception as e:  # noqa: BLE001
        _logging.getLogger("dfin.panel").warning(
            "No se pudieron cargar los datos de Yahoo para el panel: %s", e,
        )

    principal = _ticker_yahoo() or TICKER_FIJO

    return render_template(
        "panel_ejecutivo.html",
        datos=datos,
        dashboard=dashboard,
        principal=principal,
    )


@app.route("/panel-ejecutivo/narrativa", methods=["POST"])
def panel_ejecutivo_narrativa():
    """Genera un párrafo ejecutivo con IA explicando los KPIs del panel.

    Se diseña para que quepa en el one-pager (límite 180 palabras).
    """
    from flask import jsonify
    if not TICKER_FIJO or not _empresa_cotiza():
        return jsonify({"ok": False, "error": "Panel no disponible para esta empresa."}), 400

    try:
        datos = _cargar_datos_ticker_fijo()
        dash = _resumen_dashboard_home(datos)
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"No se pudieron cargar datos: {e}"}), 500
    if not dash:
        return jsonify({"ok": False, "error": "No hay datos financieros suficientes."}), 400

    # Construimos un contexto numérico compacto para el modelo.
    lineas = [
        f"Empresa: {_BRANDING['empresa']} ({TICKER_FIJO})",
        f"Moneda: {dash.get('moneda') or 'n/d'}",
        f"Periodo último: FY {dash.get('periodo_ultimo') or '-'}",
        f"Periodo anterior: FY {dash.get('periodo_anterior') or '-'}",
        "",
        "KPIs FY actual vs anterior (YoY %):",
    ]
    for t in dash.get("tarjetas", []):
        actual = t.get("actual")
        anterior = t.get("anterior")
        delta = t.get("delta")
        lineas.append(
            f"- {t['titulo']}: actual={actual}, anterior={anterior}, YoY={delta}%"
        )
    margenes = dash.get("margenes_ultimo") or {}
    if any(v is not None for v in margenes.values()):
        lineas.append("")
        lineas.append("Márgenes último FY (%):")
        for k, v in margenes.items():
            if v is not None:
                lineas.append(f"- Margen {k}: {v:.1f}")
    comp = dash.get("composicion_pyg") or []
    if comp:
        lineas.append("")
        lineas.append("Composición P&L (bloques y peso relativo):")
        total = sum(b.get("valor") or 0 for b in comp) or 1
        for b in comp:
            pct = (b.get("valor") or 0) / total * 100
            lineas.append(f"- {b['label']}: {pct:.1f}%")
    datos_ctx = "\n".join(lineas)

    prompt = (
        "Eres analista financiero senior en una firma Big Four. Redacta una "
        "**lectura ejecutiva** de los siguientes datos para incluir en un "
        "one-pager destinado a la dirección. Idioma: español neutro corporativo. "
        "Formato: 2 a 3 párrafos cortos, sin bullets, sin títulos, sin tablas, "
        "sin fuentes, sin disclaimers, sin comentarios sobre los datos o su "
        "fuente. Máximo 180 palabras en total. Tono: factual, directo y "
        "ejecutivo. Debe cubrir: (1) evolución de ingresos y rentabilidad con "
        "la variación interanual; (2) estructura de márgenes y composición "
        "del P&L; (3) una lectura global de una línea (fortaleza/riesgo "
        "principal). No inventes cifras más allá de las aportadas.\n\n"
        "Datos:\n" + datos_ctx
    )

    data = request.get_json(silent=True) or {}
    modelo = _normalizar_modelo(data.get("modelo") or MODELO_POR_DEFECTO)
    try:
        texto, _citas = llamar_ia_con_reintentos(
            prompt, max_tokens=800, modelo=modelo,
            permitir_busqueda=False, modulo="panel-ejecutivo",
        )
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": str(e)}), 500

    texto = (texto or "").strip()
    if not texto:
        return jsonify({"ok": False, "error": "El modelo no devolvió texto."}), 500

    return jsonify({"ok": True, "texto": texto, "modelo": modelo})


if __name__ == "__main__":
    _arranque_logger = _logging.getLogger("dfin.app")
    _arranque_logger.info(
        "ARRANQUE python app.py TICKER_FIJO=%s GMAIL=%s LOG_LEVEL=%s",
        TICKER_FIJO or "(ninguno)",
        "configurado" if (GMAIL_USER and GMAIL_APP_PASSWORD) else "no_configurado",
        _LOG_LEVEL,
    )
    if TICKER_FIJO:
        # Modo "directo": el usuario ya indicó la empresa por argv. Saltamos
        # el selector. Precargamos Yahoo (rápido) y la memoria de IR, y
        # lanzamos el RAG en background (o síncrono si se pidió --recrawl).
        print(f"\n[DFin AI] Modo directo: empresa fijada a {TICKER_FIJO}")
        if not _empresa_cotiza():
            print(f"[DFin AI] {TICKER_FIJO} es una empresa no cotizada: se omite Yahoo Finance y el Informe Narrativo.")
            _arranque_logger.info("Empresa no cotizada %s: se omite Yahoo.", TICKER_FIJO)
        else:
            print(f"[DFin AI] Precargando datos de Yahoo Finance para {TICKER_FIJO}…")
            try:
                _cargar_datos_ticker_fijo()
                nombre = _BRANDING["empresa"]
                print(f"[DFin AI] Aplicación dedicada a: {nombre} ({TICKER_FIJO})")
                _arranque_logger.info("Datos de Yahoo precargados: %s (%s)", nombre, TICKER_FIJO)
            except Exception as _e:
                print(f"[DFin AI] AVISO: no se pudieron precargar datos de {TICKER_FIJO}: {_e}")
                _arranque_logger.exception("Fallo al precargar Yahoo para %s", TICKER_FIJO)

        _cargar_memoria_ir()

        if RECRAWL_AL_ARRANCAR:
            # --recrawl: queremos garantizar el corpus fresco antes de servir.
            print(f"[DFin AI] Indexando corpus RAG de {TICKER_FIJO} (--recrawl forzado)…")
            try:
                idx = _construir_rag_si_procede(forzar=True)
                n = len(idx.chunks) if idx else 0
                print(f"[DFin AI] RAG: {n} fragmentos indexados.")
            except Exception as _e:
                print(f"[DFin AI] AVISO: fallo indexando corpus RAG: {_e}")
                _arranque_logger.exception("Fallo en RAG para %s", TICKER_FIJO)
        else:
            # Sin --recrawl: en background para no bloquear el arranque.
            print(f"[DFin AI] Indexando corpus RAG de {TICKER_FIJO} en background…")
            try:
                _construir_rag_async(forzar=False)
            except Exception as _e:
                print(f"[DFin AI] AVISO: fallo lanzando RAG: {_e}")
                _arranque_logger.exception("Fallo en RAG async para %s", TICKER_FIJO)

        print("[DFin AI] Preparando el servidor…\n")
    else:
        # Modo "selector": sin ticker, el usuario lo elegirá en la web.
        _arranque_logger.info("Arranque sin TICKER_FIJO: selección desde la web.")

    _modo_selector = not TICKER_FIJO

    def _anunciar_app_lista():
        url = "http://127.0.0.1:5000"
        borde = "=" * 60
        lineas = [
            "", borde, "",
            "   APLICACION LISTA",
            "",
            "   Ya puede acceder desde su navegador en:",
            "",
            "       " + url,
        ]
        if _modo_selector:
            lineas += ["", "   Elija la empresa en el selector inicial."]
        lineas += [
            "",
            "   Para detener la aplicacion, pulse CTRL+C en esta ventana.",
            "", borde, "",
        ]
        print("\n".join(lineas), flush=True)

    # Con el reloader de Flask (debug=True) el arranque corre en dos procesos;
    # solo el que sirve de verdad tiene WERKZEUG_RUN_MAIN=true. Programamos el
    # aviso ~2 s después de levantar el servidor para que salga LIMPIO, debajo
    # del ruido de arranque de Werkzeug, y una sola vez.
    # Sin debug no hay reloader ni segundo proceso: se avisa siempre.
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true" or os.getenv("FLASK_DEBUG", "0") != "1":
        import threading as _th_run
        _th_run.Timer(2.0, _anunciar_app_lista).start()

    # El depurador de Werkzeug solo con FLASK_DEBUG=1 (nunca en un servidor
    # público: permite ejecutar código desde el navegador). En producción la
    # app se sirve con gunicorn (ver Dockerfile), no por aquí.
    _debug = os.getenv("FLASK_DEBUG", "0") == "1"
    app.run(debug=_debug, host="0.0.0.0", port=int(os.getenv("PORT", "5000")))
