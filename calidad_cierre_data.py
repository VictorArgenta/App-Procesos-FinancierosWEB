# -*- coding: utf-8 -*-
"""
Datos de maqueta para el módulo "Calidad del Cierre · Reconciliación ERPs vs EPM".

El módulo vive dentro de la visión CFO (sólo para la entidad META) y es un
dashboard con sub-pantallas de profundidad. Los datos son fijos para que la
presentación al cliente sea reproducible.

Estructura
----------
    PERIODOS       lista de periodos seleccionables en el dropdown
    GRUPOS         lista de grupos consolidados (jerarquía de reporting)
    MONEDAS        lista de monedas de presentación
    PERIODO_DEFECTO / GRUPO_DEFECTO / MONEDA_DEFECTO
    DASHBOARD      dict con la fotografía principal (KPIs + series + tablas)
    DESCONCILIACIONES_IC   detalle completo (para la sub-pantalla y modal)
    DESVIACIONES   detalle completo por cuenta (para la sub-pantalla)
    VALIDACIONES   lista de validaciones y errores (para la sub-pantalla)
    HISTORIAL_CIERRE  línea de tiempo del cierre actual

Todas las cifras están en millones de euros salvo que se indique. Las
sociedades son Meta Platforms en Europa (ES01, PT01, FR01, DE01, IT01) para
mantener la coherencia con la referencia visual Designer.png.
"""

PERIODOS = [
    "Dic 2026", "Nov 2026", "Oct 2026", "Sep 2026", "Ago 2026",
    "Jul 2026", "Jun 2026", "May 2026", "Abr 2026",
]
GRUPOS = [
    "Grupo Consolidado",
    "Perímetro Europa",
    "Perímetro LatAm",
    "Perímetro APAC",
    "Sólo España (ES01)",
]
MONEDAS = ["EUR", "USD", "GBP"]

PERIODO_DEFECTO = "Dic 2026"
GRUPO_DEFECTO = "Grupo Consolidado"
MONEDA_DEFECTO = "EUR"

TAGLINE_TOP = "Un cierre de hoy, mejores decisiones mañana"
TAGLINE_BOTTOM = "Consolidación más simple. Decisiones más seguras."

# ---------------------------------------------------------------------------
# Dashboard principal
# ---------------------------------------------------------------------------
DASHBOARD = {
    "titulo": "Calidad del Cierre",
    "subtitulo": "Reconciliación ERPs vs EPM",
    "descripcion": "Valida, analiza y resuelve para un cierre más sólido y confiable.",

    # KPIs principales
    "kpis": [
        {
            "id": "validaciones",
            "titulo": "Validaciones",
            "valor": "482",
            "sub": "de 520 correctas",
            "pct": 92,
            "icono": "check",
            "color": "verde",
            "link": "/modulo/calidad-cierre/validaciones",
            "link_label": "Ver detalle",
        },
        {
            "id": "desconciliaciones",
            "titulo": "Desconciliaciones IC",
            "valor": "18",
            "sub": "pendientes de resolución",
            "icono": "warning",
            "color": "rojo",
            "link": "/modulo/calidad-cierre/desconciliaciones",
            "link_label": "Ver detalle",
        },
        {
            "id": "ajustes",
            "titulo": "Ajustes manuales",
            "valor": "126 M€",
            "sub": "vs. 98 M€ periodo anterior",
            "delta": "+29%",
            "delta_tono": "neg",
            "icono": "edit",
            "color": "azul",
            "link": "/modulo/calidad-cierre/ajustes",
            "link_label": "Ver evolución",
        },
        {
            "id": "desviaciones",
            "titulo": "Principales desviaciones",
            "valor": "5",
            "sub": "cuentas con variación > 10%",
            "icono": "chart",
            "color": "morado",
            "link": "/modulo/calidad-cierre/desviaciones",
            "link_label": "Ver análisis",
        },
    ],

    # Grafico 1 — ERPs vs EPM por fuente
    "erp_epm": {
        "categorias": ["SAP", "Oracle", "Microsoft D365", "Otros"],
        "erp":      [520, 310, 180, 75],
        "epm":      [515, 305, 182, 70],
        "diferencia": [-5, -5, 2, -5],
    },

    # Donut + lista de errores
    "validaciones_estado": {
        "correctas": 482,
        "con_error": 26,
        "rendientes": 12,
        "pct_correctas": 92,
        "errores_top": [
            {"label": "Saldos no cuadran",         "valor": 8},
            {"label": "Dimensión inexistente",      "valor": 6},
            {"label": "Tipo de cambio incorrecto",  "valor": 5},
            {"label": "Cuenta no mapeada",          "valor": 4},
            {"label": "Otros",                      "valor": 3},
        ],
    },

    # Tabla IC — vista resumen (las 5 primeras de 18)
    "desconciliaciones_resumen": [
        {"id": "IC-ES01-PT01-01", "sociedad": "ES01", "contraparte": "PT01", "cuenta": "Clientes IC",   "importe": 12.5, "estado": "Abierta",  "dias": 12},
        {"id": "IC-ES01-FR01-02", "sociedad": "ES01", "contraparte": "FR01", "cuenta": "Proveedores IC","importe":  4.8, "estado": "Abierta",  "dias":  8},
        {"id": "IC-DE01-ES01-03", "sociedad": "DE01", "contraparte": "ES01", "cuenta": "Servicios IC",  "importe":  2.1, "estado": "En curso", "dias":  5},
        {"id": "IC-IT01-ES01-04", "sociedad": "IT01", "contraparte": "ES01", "cuenta": "Ingresos IC",   "importe":  1.9, "estado": "En curso", "dias":  4},
        {"id": "IC-FR01-DE01-05", "sociedad": "FR01", "contraparte": "DE01", "cuenta": "Gastos IC",     "importe":  1.4, "estado": "Abierta",  "dias": 10},
    ],

    # Ajustes manuales: comparativa mensual 2026 vs 2025
    "ajustes_comparativa": {
        "meses": ["Jul", "Ago", "Sep", "Oct", "Nov", "Dic"],
        "y_2026": [98, 92, 98, 68, 99, 126],
        "y_2025": [128, 85, 108, 95, 90, 98],
        "totales": {
            "actual": "126 M€", "actual_lbl": "Ajustes Dic 2026",
            "anterior": "98 M€", "anterior_lbl": "Ajustes Dic 2025",
            "variacion": "+29%",
        },
    },

    # Tabla principales desviaciones
    "desviaciones_resumen": [
        {"cuenta": "700000", "desc": "Ventas",               "erp": 1250.4, "epm": 1180.2, "desv": -70.2, "pct": -5.6,
         "comentario": "Menor registro en ERP ES01 y DE01. Revisar cut-off."},
        {"cuenta": "600000", "desc": "Compras",              "erp": -820.1, "epm": -760.3, "desv":  59.8, "pct":  7.3,
         "comentario": "Diferencias en precios y volumen. Ver detalle por sociedad."},
        {"cuenta": "628000", "desc": "Servicios exteriores", "erp": -310.5, "epm": -280.1, "desv":  30.4, "pct":  9.8,
         "comentario": "Incremento en IT01. Validar contratos."},
        {"cuenta": "740000", "desc": "Ingresos IC",          "erp":  -95.3, "epm":  -80.1, "desv":  15.2, "pct": 16.0,
         "comentario": "Descuadre IC con FR01. En análisis."},
        {"cuenta": "641000", "desc": "Gastos de personal",   "erp": -210.0, "epm": -205.2, "desv":   4.8, "pct":  2.3,
         "comentario": "Variación dentro de rango. Sin impacto relevante."},
    ],
}


# ---------------------------------------------------------------------------
# Detalle completo de desconciliaciones IC (18 casos)
# ---------------------------------------------------------------------------
DESCONCILIACIONES_IC = [
    {
        "id": "IC-ES01-PT01-01",
        "sociedad": "ES01", "sociedad_nombre": "Meta Platforms España, S.L.",
        "contraparte": "PT01", "contraparte_nombre": "Meta Platforms Portugal, Lda.",
        "cuenta": "4310 · Clientes IC", "importe": 12.5, "estado": "Abierta", "dias": 12, "severidad": "alta",
        "origen_erp": "SAP S/4HANA", "owner": "Controller ES01",
        "descripcion": "Factura 2026-REFL-18443 emitida por ES01 el 12/12 por royalties de IP · 12,5 M€. PT01 no la ha recibido / registrado.",
        "propuesta_ia": {
            "accion": "Registrar en PT01 asiento top-side de reconocimiento del gasto por royalties y cuadrar con la factura de ES01.",
            "cuenta_sugerida": "6760 · Royalties IC",
            "contraparte_cuenta": "4100 · Proveedores IC",
            "importe": 12.5,
            "confianza": 94,
            "soporte": "Factura original en Workiva · referencia 2026-REFL-18443 · aprobada por Legal IE.",
        },
        "historial": [
            {"fecha": "2026-12-12", "evento": "Factura emitida por ES01"},
            {"fecha": "2026-12-14", "evento": "Alerta automática por el motor de conciliación"},
            {"fecha": "2026-12-19", "evento": "Escalado al Controller ES01"},
        ],
    },
    {
        "id": "IC-ES01-FR01-02",
        "sociedad": "ES01", "sociedad_nombre": "Meta Platforms España, S.L.",
        "contraparte": "FR01", "contraparte_nombre": "Meta Platforms France SAS",
        "cuenta": "4100 · Proveedores IC", "importe": 4.8, "estado": "Abierta", "dias": 8, "severidad": "alta",
        "origen_erp": "SAP S/4HANA", "owner": "Controller ES01",
        "descripcion": "FR01 reclama pago pendiente de 4,8 M€ por servicios compartidos de Q4. ES01 no lo tiene provisionado.",
        "propuesta_ia": {
            "accion": "Provisionar en ES01 el devengo del servicio compartido Q4 contra una cuenta puente IC.",
            "cuenta_sugerida": "6230 · Servicios compartidos IC",
            "contraparte_cuenta": "4100 · Proveedores IC",
            "importe": 4.8,
            "confianza": 88,
            "soporte": "Contrato marco MKT-SERV-2025-01 · anexo Q4 firmado por COO.",
        },
        "historial": [
            {"fecha": "2026-12-15", "evento": "Alerta por descuadre IC"},
            {"fecha": "2026-12-18", "evento": "Reclamación formal de FR01"},
        ],
    },
    {
        "id": "IC-DE01-ES01-03",
        "sociedad": "DE01", "sociedad_nombre": "Meta Platforms Germany GmbH",
        "contraparte": "ES01", "contraparte_nombre": "Meta Platforms España, S.L.",
        "cuenta": "6230 · Servicios IC", "importe": 2.1, "estado": "En curso", "dias": 5, "severidad": "media",
        "origen_erp": "SAP S/4HANA", "owner": "Controller DE01",
        "descripcion": "Diferencia por tipo de cambio aplicado en los servicios facturados a ES01. DE01 usó tipo de cierre; ES01 usó tipo medio mensual.",
        "propuesta_ia": {
            "accion": "Homogeneizar tipo de cambio aplicando el tipo de cierre según política interna FX-01 y registrar diferencia de cambio en 668.",
            "cuenta_sugerida": "6680 · Diferencias negativas de cambio",
            "contraparte_cuenta": "6230 · Servicios IC",
            "importe": 2.1,
            "confianza": 92,
            "soporte": "Política FX-01 v3.2. Cross EUR/USD cierre 1,0823 vs medio 1,0945.",
        },
        "historial": [
            {"fecha": "2026-12-17", "evento": "Discrepancia detectada por el motor"},
            {"fecha": "2026-12-19", "evento": "En análisis conjunto ES01 ↔ DE01"},
        ],
    },
    {
        "id": "IC-IT01-ES01-04",
        "sociedad": "IT01", "sociedad_nombre": "Meta Platforms Italy S.r.l.",
        "contraparte": "ES01", "contraparte_nombre": "Meta Platforms España, S.L.",
        "cuenta": "7400 · Ingresos IC", "importe": 1.9, "estado": "En curso", "dias": 4, "severidad": "media",
        "origen_erp": "Oracle EBS", "owner": "Controller IT01",
        "descripcion": "Nota de crédito 2026-NC-108 emitida por IT01 todavía no procesada por ES01.",
        "propuesta_ia": {
            "accion": "Procesar en ES01 la nota de crédito contra la factura original 2026-INV-902 y ajustar reconocimiento de ingreso.",
            "cuenta_sugerida": "7001 · Rappels y descuentos IC",
            "contraparte_cuenta": "4300 · Clientes IC",
            "importe": -1.9,
            "confianza": 86,
            "soporte": "Documento 2026-NC-108 adjuntado en Workiva.",
        },
        "historial": [
            {"fecha": "2026-12-18", "evento": "Nota de crédito emitida por IT01"},
            {"fecha": "2026-12-19", "evento": "Alerta automática por desequilibrio IC"},
        ],
    },
    {
        "id": "IC-FR01-DE01-05",
        "sociedad": "FR01", "sociedad_nombre": "Meta Platforms France SAS",
        "contraparte": "DE01", "contraparte_nombre": "Meta Platforms Germany GmbH",
        "cuenta": "6220 · Gastos IC", "importe": 1.4, "estado": "Abierta", "dias": 10, "severidad": "media",
        "origen_erp": "SAP S/4HANA", "owner": "Controller FR01",
        "descripcion": "Gasto registrado por FR01 sin contrapartida reconocida por DE01.",
        "propuesta_ia": {
            "accion": "Reconocer ingreso por reimbursements en DE01 contra la factura 2026-REIMB-FR-021.",
            "cuenta_sugerida": "7400 · Ingresos IC",
            "contraparte_cuenta": "4300 · Clientes IC",
            "importe": 1.4,
            "confianza": 90,
            "soporte": "Factura 2026-REIMB-FR-021 · aprobada por Controller FR01.",
        },
        "historial": [
            {"fecha": "2026-12-13", "evento": "Gasto registrado por FR01"},
            {"fecha": "2026-12-16", "evento": "Alerta automática"},
            {"fecha": "2026-12-19", "evento": "En seguimiento"},
        ],
    },
    # Casos 6-18 resumidos (mismas claves, textos más cortos)
    {
        "id": "IC-ES01-UK01-06",
        "sociedad": "ES01", "contraparte": "UK01", "cuenta": "4100 · Proveedores IC",
        "importe": 0.9, "estado": "En curso", "dias": 3, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller UK01",
        "descripcion": "Diferencia menor por descuento comercial no reconocido.",
        "propuesta_ia": {"accion": "Registrar descuento comercial en UK01.", "cuenta_sugerida": "6080", "contraparte_cuenta": "4100", "importe": 0.9, "confianza": 83, "soporte": "Email de aprobación comercial"},
        "historial": [],
    },
    {
        "id": "IC-DE01-FR01-07", "sociedad": "DE01", "contraparte": "FR01", "cuenta": "6230 · Servicios IC",
        "importe": 0.7, "estado": "Abierta", "dias": 6, "severidad": "baja",
        "origen_erp": "Microsoft D365", "owner": "Controller DE01",
        "descripcion": "Factura de servicios compartidos duplicada.",
        "propuesta_ia": {"accion": "Anular duplicado en DE01.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": -0.7, "confianza": 97, "soporte": "Ref SAP-DUP-2026-07"},
        "historial": [],
    },
    {
        "id": "IC-IT01-PT01-08", "sociedad": "IT01", "contraparte": "PT01", "cuenta": "4300 · Clientes IC",
        "importe": 0.6, "estado": "Abierta", "dias": 11, "severidad": "baja",
        "origen_erp": "Oracle EBS", "owner": "Controller IT01",
        "descripcion": "Factura pendiente de conformidad por PT01.",
        "propuesta_ia": {"accion": "Confirmar conformidad por parte de PT01.", "cuenta_sugerida": "4300", "contraparte_cuenta": "4100", "importe": 0.6, "confianza": 78, "soporte": "Factura original"},
        "historial": [],
    },
    {
        "id": "IC-FR01-IT01-09", "sociedad": "FR01", "contraparte": "IT01", "cuenta": "6600 · Intereses IC",
        "importe": 0.5, "estado": "En curso", "dias": 2, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller FR01",
        "descripcion": "Devengo de intereses de préstamo IC sin contrapartida.",
        "propuesta_ia": {"accion": "Reconocer ingreso financiero en IT01 por el devengo.", "cuenta_sugerida": "7600", "contraparte_cuenta": "4300", "importe": 0.5, "confianza": 95, "soporte": "Tabla de amortización del préstamo"},
        "historial": [],
    },
    {
        "id": "IC-UK01-DE01-10", "sociedad": "UK01", "contraparte": "DE01", "cuenta": "4100 · Proveedores IC",
        "importe": 0.4, "estado": "Abierta", "dias": 9, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller UK01",
        "descripcion": "Diferencia por redondeo en reparto de costes compartidos.",
        "propuesta_ia": {"accion": "Ajuste top-side de redondeo.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": 0.4, "confianza": 99, "soporte": "Política ROU-01"},
        "historial": [],
    },
    {
        "id": "IC-PT01-FR01-11", "sociedad": "PT01", "contraparte": "FR01", "cuenta": "4300 · Clientes IC",
        "importe": 0.4, "estado": "Abierta", "dias": 7, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller PT01",
        "descripcion": "Factura por servicios de soporte técnico pendiente.",
        "propuesta_ia": {"accion": "Confirmar conformidad y registrar gasto en FR01.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": 0.4, "confianza": 84, "soporte": "Factura 2026-SPT-442"},
        "historial": [],
    },
    {
        "id": "IC-ES01-DE01-12", "sociedad": "ES01", "contraparte": "DE01", "cuenta": "6760 · Royalties IC",
        "importe": 0.3, "estado": "En curso", "dias": 5, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller ES01",
        "descripcion": "Ajuste menor por redondeo en cálculo de royalties.",
        "propuesta_ia": {"accion": "Ajuste top-side de redondeo.", "cuenta_sugerida": "6760", "contraparte_cuenta": "4100", "importe": 0.3, "confianza": 99, "soporte": "Política ROU-01"},
        "historial": [],
    },
    {
        "id": "IC-DE01-IT01-13", "sociedad": "DE01", "contraparte": "IT01", "cuenta": "6230 · Servicios IC",
        "importe": 0.3, "estado": "Abierta", "dias": 14, "severidad": "media",
        "origen_erp": "SAP S/4HANA", "owner": "Controller DE01",
        "descripcion": "Factura sin aprobación formal de IT01.",
        "propuesta_ia": {"accion": "Solicitar aprobación formal del controller IT01.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": 0.3, "confianza": 72, "soporte": "Email pendiente"},
        "historial": [],
    },
    {
        "id": "IC-FR01-UK01-14", "sociedad": "FR01", "contraparte": "UK01", "cuenta": "4300 · Clientes IC",
        "importe": 0.3, "estado": "En curso", "dias": 4, "severidad": "baja",
        "origen_erp": "Microsoft D365", "owner": "Controller FR01",
        "descripcion": "Factura por servicios de consultoría pendiente de recepción.",
        "propuesta_ia": {"accion": "Confirmar recepción en UK01.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": 0.3, "confianza": 81, "soporte": "Factura 2026-CONS-091"},
        "historial": [],
    },
    {
        "id": "IC-IT01-DE01-15", "sociedad": "IT01", "contraparte": "DE01", "cuenta": "6760 · Royalties IC",
        "importe": 0.2, "estado": "Abierta", "dias": 11, "severidad": "baja",
        "origen_erp": "Oracle EBS", "owner": "Controller IT01",
        "descripcion": "Diferencia por pequeño ajuste de royalties.",
        "propuesta_ia": {"accion": "Ajuste top-side.", "cuenta_sugerida": "6760", "contraparte_cuenta": "4100", "importe": 0.2, "confianza": 95, "soporte": "Política IP-05"},
        "historial": [],
    },
    {
        "id": "IC-ES01-IT01-16", "sociedad": "ES01", "contraparte": "IT01", "cuenta": "7400 · Ingresos IC",
        "importe": 0.2, "estado": "En curso", "dias": 3, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller ES01",
        "descripcion": "Ingreso reconocido por servicios de reporting corporativo.",
        "propuesta_ia": {"accion": "Confirmar reconocimiento del gasto en IT01.", "cuenta_sugerida": "6230", "contraparte_cuenta": "4100", "importe": 0.2, "confianza": 89, "soporte": "Acuerdo de servicios internos"},
        "historial": [],
    },
    {
        "id": "IC-UK01-ES01-17", "sociedad": "UK01", "contraparte": "ES01", "cuenta": "4100 · Proveedores IC",
        "importe": 0.1, "estado": "Abierta", "dias": 6, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller UK01",
        "descripcion": "Diferencia residual por ajuste cambiario pendiente.",
        "propuesta_ia": {"accion": "Ajuste de diferencias de cambio.", "cuenta_sugerida": "6680", "contraparte_cuenta": "4100", "importe": 0.1, "confianza": 98, "soporte": "Política FX-01"},
        "historial": [],
    },
    {
        "id": "IC-DE01-PT01-18", "sociedad": "DE01", "contraparte": "PT01", "cuenta": "6600 · Intereses IC",
        "importe": 0.1, "estado": "En curso", "dias": 2, "severidad": "baja",
        "origen_erp": "SAP S/4HANA", "owner": "Controller DE01",
        "descripcion": "Devengo residual de intereses de un préstamo IC.",
        "propuesta_ia": {"accion": "Reconocer ingreso financiero en PT01.", "cuenta_sugerida": "7600", "contraparte_cuenta": "4300", "importe": 0.1, "confianza": 97, "soporte": "Tabla de amortización"},
        "historial": [],
    },
]


# ---------------------------------------------------------------------------
# Análisis de desviaciones por cuenta (detalle para la sub-pantalla)
# ---------------------------------------------------------------------------
DESVIACIONES = [
    {
        "cuenta": "700000",
        "descripcion": "Ventas",
        "erp": 1250.4, "epm": 1180.2, "desviacion": -70.2, "pct": -5.6,
        "severidad": "alta",
        "comentario_ia": "La diferencia se concentra en ES01 (-48 M€) y DE01 (-22 M€). Patrón coherente con un cut-off pendiente: facturas cargadas en el ERP fuera del periodo de corte.",
        "diagnostico_ia": [
            "48 M€ corresponden a 12 facturas emitidas por ES01 el 29 y 30 de diciembre que el EPM ha descartado por reglas de cut-off.",
            "22 M€ en DE01 corresponden a un lote de ingresos reconocidos anticipadamente que requieren reclasificación a periodificación.",
            "Impacto neto estimado tras los ajustes · -4 M€.",
        ],
        "sociedades": [
            {"sociedad": "ES01", "erp": 540.2, "epm": 492.2, "desviacion": -48.0},
            {"sociedad": "DE01", "erp": 310.1, "epm": 288.1, "desviacion": -22.0},
            {"sociedad": "FR01", "erp": 220.4, "epm": 219.2, "desviacion":  -1.2},
            {"sociedad": "IT01", "erp": 110.1, "epm": 110.0, "desviacion":  -0.1},
            {"sociedad": "PT01", "erp":  69.6, "epm":  70.7, "desviacion":  +1.1},
        ],
        "recomendacion": "Revisar cut-off Q4 en ES01 y DE01 con el equipo de Controlling antes del cierre firme.",
    },
    {
        "cuenta": "600000",
        "descripcion": "Compras",
        "erp": -820.1, "epm": -760.3, "desviacion": 59.8, "pct": 7.3,
        "severidad": "alta",
        "comentario_ia": "La desviación se explica por un pico de compras en Oracle EBS (IT01 y PT01) con precios actualizados tardíamente.",
        "diagnostico_ia": [
            "37 M€ en IT01 por revisión de precios a última hora que el EPM no había incorporado al forecast.",
            "18 M€ en PT01 por compras urgentes de hardware para despliegue de clusters.",
        ],
        "sociedades": [
            {"sociedad": "IT01", "erp": -380.2, "epm": -343.2, "desviacion": +37.0},
            {"sociedad": "PT01", "erp": -210.4, "epm": -192.4, "desviacion": +18.0},
            {"sociedad": "ES01", "erp": -160.3, "epm": -155.3, "desviacion":  +5.0},
            {"sociedad": "DE01", "erp":  -69.2, "epm":  -69.4, "desviacion":  -0.2},
        ],
        "recomendacion": "Actualizar maestro de precios en Oracle EBS y re-correr el ETL al EPM.",
    },
    {
        "cuenta": "628000",
        "descripcion": "Servicios exteriores",
        "erp": -310.5, "epm": -280.1, "desviacion": 30.4, "pct": 9.8,
        "severidad": "media",
        "comentario_ia": "Incremento concentrado en IT01, debido a nuevos contratos de consultoría no reflejados aún en el presupuesto del EPM.",
        "diagnostico_ia": [
            "24 M€ corresponden a 3 contratos nuevos de consultoría en IT01 aprobados a mediados de diciembre.",
            "6 M€ corresponden a servicios recurrentes con incremento de tarifa en ES01.",
        ],
        "sociedades": [
            {"sociedad": "IT01", "erp": -175.3, "epm": -151.3, "desviacion": +24.0},
            {"sociedad": "ES01", "erp":  -78.1, "epm":  -72.1, "desviacion":  +6.0},
            {"sociedad": "DE01", "erp":  -40.1, "epm":  -40.0, "desviacion":  +0.1},
            {"sociedad": "FR01", "erp":  -17.0, "epm":  -16.7, "desviacion":  +0.3},
        ],
        "recomendacion": "Validar los nuevos contratos con Legal y FP&A antes del cierre firme.",
    },
    {
        "cuenta": "740000",
        "descripcion": "Ingresos IC",
        "erp": -95.3, "epm": -80.1, "desviacion": 15.2, "pct": 16.0,
        "severidad": "alta",
        "comentario_ia": "Descuadre con FR01 en reconocimiento de royalties IC. Vinculado al caso IC-FR01-DE01-05.",
        "diagnostico_ia": [
            "11 M€ corresponden al caso IC-FR01-DE01-05 (reimbursements no reconocidos).",
            "4 M€ corresponden a diferencia por tipo de cambio aplicado.",
        ],
        "sociedades": [
            {"sociedad": "FR01", "erp": -65.2, "epm": -50.0, "desviacion": +15.2},
            {"sociedad": "DE01", "erp": -20.0, "epm": -20.0, "desviacion":   0.0},
            {"sociedad": "ES01", "erp": -10.1, "epm": -10.1, "desviacion":   0.0},
        ],
        "recomendacion": "Resolver primero el caso intercompañía IC-FR01-DE01-05.",
    },
    {
        "cuenta": "641000",
        "descripcion": "Gastos de personal",
        "erp": -210.0, "epm": -205.2, "desviacion": 4.8, "pct": 2.3,
        "severidad": "baja",
        "comentario_ia": "Variación dentro de rango. Sin impacto relevante.",
        "diagnostico_ia": [
            "Diferencia explicada por bonus variable anual provisionado al 100% en el ERP y al 95% en el EPM.",
        ],
        "sociedades": [
            {"sociedad": "ES01", "erp": -82.0, "epm": -80.0, "desviacion": +2.0},
            {"sociedad": "DE01", "erp": -60.0, "epm": -58.5, "desviacion": +1.5},
            {"sociedad": "FR01", "erp": -40.0, "epm": -39.2, "desviacion": +0.8},
            {"sociedad": "IT01", "erp": -18.0, "epm": -17.5, "desviacion": +0.5},
            {"sociedad": "PT01", "erp": -10.0, "epm": -10.0, "desviacion":  0.0},
        ],
        "recomendacion": "Sin acción requerida. Monitorizar en el cierre siguiente.",
    },
]


# ---------------------------------------------------------------------------
# Validaciones (resumen por tipo + ejemplos de errores)
# ---------------------------------------------------------------------------
VALIDACIONES = {
    "total": 520, "correctas": 482, "con_error": 26, "pendientes": 12,
    "por_tipo": [
        {"tipo": "Balance vs movimientos",      "total": 150, "ok": 148, "err":  2, "pend":  0},
        {"tipo": "Cuadre intercompañía",          "total":  82, "ok":  64, "err": 18, "pend":  0},
        {"tipo": "Dimensionalidad obligatoria",   "total": 100, "ok":  94, "err":  4, "pend":  2},
        {"tipo": "Mapeo de cuentas",              "total":  88, "ok":  86, "err":  2, "pend":  0},
        {"tipo": "Tipo de cambio",                "total":  50, "ok":  45, "err":  0, "pend":  5},
        {"tipo": "Perímetro de consolidación",    "total":  30, "ok":  25, "err":  0, "pend":  5},
        {"tipo": "Firmas y aprobaciones",         "total":  20, "ok":  20, "err":  0, "pend":  0},
    ],
    "errores_detalle": [
        {"id": "VAL-001", "tipo": "Saldos no cuadran", "entidad": "ES01",
         "regla": "Balance ↔ Mayor", "valor_erp": "1.250,4 M€", "valor_epm": "1.180,2 M€",
         "fecha": "2026-12-19", "owner": "Controller ES01"},
        {"id": "VAL-002", "tipo": "Saldos no cuadran", "entidad": "DE01",
         "regla": "Balance ↔ Mayor", "valor_erp": "820,1 M€",   "valor_epm": "760,3 M€",
         "fecha": "2026-12-19", "owner": "Controller DE01"},
        {"id": "VAL-003", "tipo": "Dimensión inexistente", "entidad": "IT01",
         "regla": "Cuenta 628000 sin CeCo", "valor_erp": "-", "valor_epm": "-",
         "fecha": "2026-12-18", "owner": "Controller IT01"},
        {"id": "VAL-004", "tipo": "Dimensión inexistente", "entidad": "FR01",
         "regla": "Cuenta 740000 sin IC counterparty", "valor_erp": "-", "valor_epm": "-",
         "fecha": "2026-12-19", "owner": "Controller FR01"},
        {"id": "VAL-005", "tipo": "Tipo de cambio incorrecto", "entidad": "DE01",
         "regla": "EUR/USD 1,0945 esperado 1,0823", "valor_erp": "-", "valor_epm": "-",
         "fecha": "2026-12-19", "owner": "Treasury DE01"},
        {"id": "VAL-006", "tipo": "Cuenta no mapeada", "entidad": "PT01",
         "regla": "Cuenta ERP 712450 → EPM n/a", "valor_erp": "0,8 M€", "valor_epm": "-",
         "fecha": "2026-12-19", "owner": "Controller PT01"},
    ],
}


# ---------------------------------------------------------------------------
# Historial / timeline del cierre actual (lo usamos en la sub-pantalla
# de validaciones y como info transversal)
# ---------------------------------------------------------------------------
HISTORIAL_CIERRE = [
    {"cuando": "D+0 · 11-dic", "titulo": "Bloqueo contable", "estado": "done",
     "desc": "Se bloquea el registro contable en los 5 ERPs del grupo."},
    {"cuando": "D+1 · 12-dic", "titulo": "Carga automática al EPM", "estado": "done",
     "desc": "Los 5 ERPs cargan al EPM: SAP S/4HANA, Oracle EBS, Microsoft D365 (+ Otros)."},
    {"cuando": "D+2 · 13-dic", "titulo": "Validaciones automáticas", "estado": "done",
     "desc": "520 validaciones ejecutadas · 482 correctas (92%)."},
    {"cuando": "D+3-4 · 14-15 dic", "titulo": "Conciliación intercompañía", "estado": "done",
     "desc": "El motor resuelve 412 de 420 pares. 18 diferencias quedan abiertas."},
    {"cuando": "D+5-6 · 16-17 dic", "titulo": "Ajustes manuales y top-side", "estado": "done",
     "desc": "Se registran 126 M€ en ajustes manuales (+29 % vs Dic-25)."},
    {"cuando": "D+7-8 · 18-19 dic", "titulo": "Revisión y análisis desviaciones", "estado": "now",
     "desc": "Se analizan 5 cuentas con variación > 10 % frente al periodo anterior."},
    {"cuando": "D+9 · 20-dic", "titulo": "Firma CFO y publicación", "estado": "",
     "desc": "Cierre definitivo del grupo y publicación al Comité de Dirección."},
]


# ---------------------------------------------------------------------------
# API helper
# ---------------------------------------------------------------------------

def contexto_dashboard(periodo=None, grupo=None, moneda=None):
    """Devuelve el dashboard completo adaptado al contexto seleccionado.

    Para no complicar la demo, el contenido es el mismo salvo pequeños
    ajustes cosméticos; los periodos anteriores reducen ligeramente las
    cifras para que el usuario vea que el cambio responde.
    """
    p = periodo or PERIODO_DEFECTO
    g = grupo or GRUPO_DEFECTO
    m = moneda or MONEDA_DEFECTO
    # factor artificial para variar entre periodos
    try:
        idx = PERIODOS.index(p)
    except ValueError:
        idx = 0
    factor = max(0.82, 1.0 - idx * 0.025)
    import copy
    dash = copy.deepcopy(DASHBOARD)
    dash["contexto"] = {"periodo": p, "grupo": g, "moneda": m}
    # aplica factor de cariño a KPIs y series numéricas
    def _fmt_eur(valor):
        return f"{valor:.0f} M€" if m == "EUR" else (f"USD {valor:.0f} M" if m == "USD" else f"GBP {valor:.0f} M")
    dash["erp_epm"]["erp"] = [round(v * factor) for v in dash["erp_epm"]["erp"]]
    dash["erp_epm"]["epm"] = [round(v * factor) for v in dash["erp_epm"]["epm"]]
    dash["erp_epm"]["diferencia"] = [a - b for a, b in zip(dash["erp_epm"]["erp"], dash["erp_epm"]["epm"])]
    dash["kpis"][2]["valor"] = _fmt_eur(126 * factor)
    return dash


def desconciliacion_por_id(id_caso):
    for d in DESCONCILIACIONES_IC:
        if d["id"] == id_caso:
            return d
    return None


def desviacion_por_cuenta(cuenta):
    for d in DESVIACIONES:
        if d["cuenta"] == cuenta:
            return d
    return None
