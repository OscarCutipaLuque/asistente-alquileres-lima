"""
app.py
Backend Flask del "Visor de Alquileres Lima Norte" (v0.1-beta).

- Sirve la página principal (mapa de fondo en <iframe> + chat a la derecha).
- POST /api/chat  : interpreta la consulta con un LLM local (Ollama, function
                    calling), conserva los filtros entre turnos, ejecuta
                    geo_utils.buscar_alquileres y redacta la respuesta.
- POST /api/reset : restaura el mapa base y limpia los filtros.

El servidor es SIN ESTADO: el frontend envía `history` (últimos mensajes) y
`active_filters` en cada petición y recibe `active_filters` actualizado.

Variables de entorno (todas opcionales):
  OLLAMA_BASE_URL   (default "http://localhost:11434/v1")
  OLLAMA_API_KEY    (default "ollama")
  MODEL_NAME        (default "qwen2.5:7b")
  USE_LLM_SUMMARY   (default "true")  -> segunda llamada al LLM para redactar
  OLLAMA_TIMEOUT    (default "120")   -> segundos por llamada al LLM
  LOG_LEVEL         (default "INFO")
  FLASK_DEBUG       (default "true")

Cómo correrlo:
  1. ollama serve  &&  ollama pull qwen2.5:7b
  2. pip install -r requirements.txt
  3. Colocar los datos reales en data/ (ver README.md)
  4. python app.py   ->   http://localhost:5000
"""

import json
import logging
import math
import os
import re
import time
import unicodedata

from flask import Flask, jsonify, render_template, request, send_from_directory
from openai import OpenAI

from geo_utils import (
    buscar_alquileres,
    cargar_alquileres,
    cargar_vias,
    generar_mapa_base,
)

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("visor")


def _env_bool(nombre, default="true"):
    valor = os.getenv(nombre, default)
    return str(valor).strip().lower() in ("1", "true", "yes", "y", "si", "sí", "on")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CSV_PATH = os.path.join(BASE_DIR, "data", "alquiler_depa_lima.csv")
SHP_PATH = os.path.join(BASE_DIR, "data", "Caminos.shp")

MAPAS_DIR = os.path.join(BASE_DIR, "static", "mapas")
MAPA_DEFAULT_NAME = "base.html"
MAPA_RESULTADO_NAME = "mapa_resultado.html"

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
OLLAMA_API_KEY = os.getenv("OLLAMA_API_KEY", "ollama")
MODEL_NAME = os.getenv("MODEL_NAME", "qwen2.5:7b")
USE_LLM_SUMMARY = _env_bool("USE_LLM_SUMMARY", "true")
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "120"))

HISTORY_MAX_MENSAJES = 6
HISTORY_MAX_CARACTERES = 600

# Claves de los filtros que viajan entre frontend y backend (en este orden)
FILTRO_CLAVES = (
    "avenida",
    "distancia_max_metros",
    "precio_min",
    "precio_max",
    "area_min",
    "area_max",
    "distrito",
)

app = Flask(__name__)

client = OpenAI(base_url=OLLAMA_BASE_URL, api_key=OLLAMA_API_KEY, timeout=OLLAMA_TIMEOUT)

# ---------------------------------------------------------------------------
# Tool calling y prompts
# ---------------------------------------------------------------------------

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "buscar_alquileres",
            "description": (
                "Filtra departamentos en alquiler por cercanía a una avenida "
                "principal, rango de precios, rango de área y/o distrito. "
                "Los filtros se pueden combinar o usar por separado."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "avenida_objetivo": {
                        "type": "string",
                        "description": "Nombre de la avenida (ej. Universitaria, Faucett, Colonial).",
                    },
                    "distancia_max_metros": {
                        "type": "integer",
                        "description": (
                            "Distancia máxima a la avenida en metros. Extrae SOLO el número entero. "
                            "Úsalo si el usuario dice 'a X metros', 'a menos de', 'cerca de' o 'máximo a'."
                        ),
                    },
                    "precio_min": {
                        "type": "number",
                        "description": (
                            "Precio mínimo SOLO en dinero (soles). Úsalo si el usuario dice 'desde', "
                            "'mínimo', 'a partir de', 'más de' o 'entre [ESTE VALOR] y...' seguido de soles. "
                            "NUNCA uses este campo para metros cuadrados (m²) ni para 'hasta / máximo / menos de'."
                        ),
                    },
                    "precio_max": {
                        "type": "number",
                        "description": (
                            "Precio máximo SOLO en dinero (soles). Úsalo si el usuario dice 'hasta', "
                            "'máximo', 'menos de', 'tope' o '...y [ESTE VALOR]' seguido de soles. "
                            "NUNCA uses este campo para metros cuadrados (m²)."
                        ),
                    },
                    "area_min": {
                        "type": "integer",
                        "description": (
                            "Área mínima SOLO en metros cuadrados (m²). Úsalo si el usuario dice "
                            "'más de', 'mayor a', 'mínimo' o 'desde' una cantidad de m². "
                            "NUNCA uses este campo para dinero (soles)."
                        ),
                    },
                    "area_max": {
                        "type": "integer",
                        "description": (
                            "Área máxima SOLO en metros cuadrados (m²). Úsalo si el usuario dice "
                            "'menos de', 'menor a', 'hasta' o 'máximo' una cantidad de m². "
                            "NUNCA uses este campo para dinero (soles)."
                        ),
                    },
                    "distrito": {
                        "type": "string",
                        "description": (
                            "Nombre del distrito (ej. Los Olivos, Comas, San Martín de Porres). "
                            "Escríbelo completo, sin la palabra 'distrito' ni abreviaturas."
                        ),
                    },
                    "reiniciar_filtros": {
                        "type": "boolean",
                        "description": (
                            "true SOLO si el usuario pide empezar de nuevo, olvidar lo anterior o "
                            "limpiar los filtros previos antes de aplicar una nueva búsqueda."
                        ),
                    },
                },
                "required": [],
            },
        },
    }
]

SYSTEM_PROMPT = (
    "Eres el asistente del 'Visor de Alquileres Lima Norte'. "
    "Cuando el usuario mencione cualquier criterio de búsqueda (avenida, distancia en metros, "
    "precio en soles, área en m² o distrito), invoca directamente la herramienta `buscar_alquileres`.\n"
    "REGLAS:\n"
    "1. Extrae SOLO los valores mencionados en el último mensaje. No inventes valores ni uses 'undefined' o 'null'.\n"
    "2. 'hasta / máximo / menos de' siempre va en precio_max o area_max (NUNCA en precio_min ni area_min).\n"
    "3. 'desde / mínimo / más de / mayor a' siempre va en precio_min o area_min.\n"
    "4. Distingue bien dinero (soles -> precio_min/precio_max) de superficie (m² -> area_min/area_max).\n"
    "5. Si menciona una avenida sin distancia, deja distancia_max_metros vacío.\n"
    "6. Si ya hay FILTROS ACTIVOS y el usuario refina la búsqueda, envía solo el filtro nuevo o modificado.\n"
    "7. Si el usuario pide olvidar lo anterior o empezar de nuevo Y ADEMÁS indica nuevos criterios "
    "(ej. 'olvida lo anterior y busca en San Martín de Porres hasta 1200 soles'), invoca `buscar_alquileres` "
    "con reiniciar_filtros=true junto con todos los nuevos filtros en la misma llamada.\n"
    "8. Responde solo con texto normal únicamente ante saludos o preguntas generales sin ningún filtro."
)
SUMMARY_PROMPT = (
    "Eres el asistente del 'Visor de Alquileres Lima Norte'. Redacta la respuesta "
    "final para el usuario en español, en 2 a 4 oraciones cortas, sin listas ni "
    "formato markdown, usando EXCLUSIVAMENTE los datos JSON que recibirás.\n"
    "REGLAS:\n"
    "- Indica cuántos departamentos hay (campo count) y qué filtros se aplicaron.\n"
    "- Si status es 'ok': menciona el rango de precios (precio_min a precio_max, en soles) "
    "y/o uno o dos ejemplos de top_resultados (son los más económicos). No hables de "
    "promedios de precio.\n"
    "- Si status es 'sin_resultados': dilo claramente y sugiere relajar un filtro concreto "
    "de los filtros aplicados (por ejemplo ampliar la distancia o subir el precio máximo).\n"
    "- Si status es 'avenida_no_encontrada': di que no encontraste esa avenida y, si hay "
    "sugerencias, ofrécelas.\n"
    "- Si status es 'ok' o 'sin_resultados', termina diciendo que el mapa se actualizó.\n"
    "- No inventes datos, nombres ni enlaces."
)

# ---------------------------------------------------------------------------
# Detección de "reiniciar filtros" (respaldo determinístico al LLM)
# ---------------------------------------------------------------------------

_RE_REINICIO_PURO = re.compile(
    r"^(por favor )?(quiero |puedes |podrias |necesito )?"
    r"((reinicia|reiniciar|resetea|resetear|limpia|limpiar|borra|borrar|quita|quitar|elimina|eliminar)"
    r"( todos| todo)?( los| las| mis| el)?( filtros| filtro| busqueda| busquedas| mapa| resultados)?"
    r"|(empezar|empieza|empecemos|comenzar|comienza|volver a empezar|vuelve a empezar) (de nuevo|desde cero)"
    r"|nueva busqueda|desde cero|reset|reinicio)"
    r"( por favor)?$"
)

_RE_REINICIO_SUELTO = re.compile(
    r"\b(reinicia\w*|resetea\w*|reset|desde cero|empez\w* de nuevo|nueva busqueda"
    r"|olvida\w* (lo |todo |los )?(anterior|previo|filtros|eso)"
    r"|ignora\w* (lo |los )?(anterior|previo|previos|filtros)"
    r"|(borra|limpia|quita|elimina)\w* (todos )?(los )?filtros)\b"
)

# ---------------------------------------------------------------------------
# Utilidades de limpieza y validación
# ---------------------------------------------------------------------------

_NULOS = {"", "none", "null", "na", "n/a", "nan", "undefined"}


def _normalizar_texto(texto):
    """Minúsculas, sin tildes ni puntuación (solo para detectar intenciones)."""
    nfkd = unicodedata.normalize("NFKD", str(texto).lower())
    sin_tildes = "".join(c for c in nfkd if not unicodedata.combining(c))
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", sin_tildes).split())


def _a_numero(valor, entero=False):
    """Convierte a número >= 0; devuelve None si es nulo, inválido o negativo."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, str) and valor.strip().lower() in _NULOS:
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numero) or numero < 0:
        return None
    return int(round(numero)) if entero else numero


def _a_texto(valor, max_len=80):
    if not isinstance(valor, str):
        return None
    texto = " ".join(valor.split())
    if texto.lower() in _NULOS:
        return None
    return texto[:max_len]


def _a_bool(valor):
    if isinstance(valor, bool):
        return valor
    if isinstance(valor, str):
        return valor.strip().lower() in ("true", "1", "si", "sí", "yes")
    return False


def _filtros_vacios():
    return {clave: None for clave in FILTRO_CLAVES}


def _sanitizar_filtros(raw):
    """Limpia un dict de filtros (también el que llega del frontend, que no es de fiar)."""
    raw = raw if isinstance(raw, dict) else {}
    filtros = _filtros_vacios()

    filtros["avenida"] = _a_texto(raw.get("avenida"))
    filtros["distrito"] = _a_texto(raw.get("distrito"))

    distancia = _a_numero(raw.get("distancia_max_metros"), entero=True)
    filtros["distancia_max_metros"] = distancia if distancia else None

    for clave in ("precio_min", "precio_max", "area_min", "area_max"):
        numero = _a_numero(raw.get(clave))
        if numero is not None and numero <= 0 and clave.endswith("_max"):
            numero = None  # un máximo de 0 no tiene sentido
        filtros[clave] = numero

    return filtros

def _extraer_args_de_texto(texto):
    """Rescata argumentos JSON si el LLM local imprime la llamada como texto plano."""
    if not texto or "buscar_alquileres" not in texto:
        return None
    inicio = texto.find("{")
    if inicio == -1:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(texto[inicio:])
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("arguments"), dict):
        return data["arguments"]
    return data

def _sanitizar_historial(raw, mensaje_actual):
    """Últimos N mensajes válidos (user/assistant) del historial enviado por el frontend."""
    if not isinstance(raw, list):
        return []

    historial = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        rol = item.get("role")
        contenido = item.get("content")
        if rol not in ("user", "assistant") or not isinstance(contenido, str):
            continue
        contenido = contenido.strip()[:HISTORY_MAX_CARACTERES]
        if contenido:
            historial.append({"role": rol, "content": contenido})

    if historial and historial[-1]["role"] == "user" and historial[-1]["content"] == mensaje_actual[:HISTORY_MAX_CARACTERES]:
        historial.pop()

    return historial[-HISTORY_MAX_MENSAJES:]


def _fusionar_filtros(base, nuevos):
    """
    Combina los filtros previos con los nuevos del turno actual.
    Un valor nuevo no nulo reemplaza al anterior; si el rango queda invertido
    (min > max), gana el valor que acaba de dar el usuario.
    """
    fusion = dict(base)
    for clave, valor in nuevos.items():
        if valor is not None:
            fusion[clave] = valor

    for k_min, k_max in (("precio_min", "precio_max"), ("area_min", "area_max")):
        minimo, maximo = fusion[k_min], fusion[k_max]
        if minimo is None or maximo is None or minimo <= maximo:
            continue
        if nuevos.get(k_min) is not None and nuevos.get(k_max) is None:
            fusion[k_max] = None
        elif nuevos.get(k_max) is not None and nuevos.get(k_min) is None:
            fusion[k_min] = None
        else:
            fusion[k_min], fusion[k_max] = maximo, minimo

    return fusion


def _hay_filtros(filtros):
    """True si hay algo por lo que buscar (la distancia sola no cuenta: requiere avenida)."""
    return any(
        filtros.get(clave) is not None
        for clave in ("avenida", "distrito", "precio_min", "precio_max", "area_min", "area_max")
    )


def _filtros_no_nulos(filtros):
    return {clave: valor for clave, valor in filtros.items() if valor is not None}


# ---------------------------------------------------------------------------
# Redacción de la respuesta
# ---------------------------------------------------------------------------

def _fmt(numero):
    n = float(numero)
    return f"{int(n):,}" if n.is_integer() else f"{n:,.1f}"


def _unir(items, separador=" y "):
    items = [str(i) for i in items]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + separador + items[-1]


def _describir_filtros(filtros, avenida_canonica=""):
    """Frase descriptiva de los filtros aplicados (vacía si no hay ninguno)."""
    partes = []

    avenida = avenida_canonica or filtros.get("avenida")
    if avenida:
        articulo = "de la" if avenida.lower().startswith("avenida") else "de"
        distancia = filtros.get("distancia_max_metros")
        if distancia:
            partes.append(f"a menos de {_fmt(distancia)} m {articulo} {avenida}")
        else:
            partes.append(f"en la zona {articulo} {avenida}")

    if filtros.get("distrito"):
        partes.append(f"en {filtros['distrito']}")

    p_min, p_max = filtros.get("precio_min"), filtros.get("precio_max")
    if p_min is not None and p_max is not None:
        partes.append(f"con precio entre S/ {_fmt(p_min)} y S/ {_fmt(p_max)}")
    elif p_max is not None:
        partes.append(f"con precio máximo de S/ {_fmt(p_max)}")
    elif p_min is not None:
        partes.append(f"con precio desde S/ {_fmt(p_min)}")

    a_min, a_max = filtros.get("area_min"), filtros.get("area_max")
    if a_min is not None and a_max is not None:
        partes.append(f"con área entre {_fmt(a_min)} y {_fmt(a_max)} m²")
    elif a_max is not None:
        partes.append(f"con área máxima de {_fmt(a_max)} m²")
    elif a_min is not None:
        partes.append(f"con área mínima de {_fmt(a_min)} m²")

    return _unir(partes)


def _sugerir_relajar(filtros):
    """Sugerencia concreta de qué filtro relajar cuando no hay resultados."""
    opciones = []
    if filtros.get("avenida") and filtros.get("distancia_max_metros"):
        opciones.append("ampliar la distancia")
    if filtros.get("precio_max") is not None:
        opciones.append("subir el precio máximo")
    if filtros.get("precio_min") is not None:
        opciones.append("bajar el precio mínimo")
    if filtros.get("area_min") is not None:
        opciones.append("reducir el área mínima")
    if filtros.get("area_max") is not None:
        opciones.append("aumentar el área máxima")
    if filtros.get("distrito"):
        opciones.append("probar otro distrito")

    if not opciones:
        return "Prueba con otra avenida o con otros filtros."
    return "Prueba " + _unir(opciones[:2], " o ") + "."


def _describir_top(item):
    detalle = []
    if item.get("precio_soles") is not None:
        detalle.append(f"S/ {_fmt(item['precio_soles'])}")
    if item.get("area_m2") is not None:
        detalle.append(f"{_fmt(item['area_m2'])} m²")
    if item.get("distrito"):
        detalle.append(str(item["distrito"]))
    titulo = (item.get("titulo") or "Departamento en alquiler")[:70]
    return f"El más económico: {titulo}" + (f" ({', '.join(detalle)})." if detalle else ".")


def _respuesta_deterministica(resultado, filtros):
    """Respuesta limpia sin LLM (USE_LLM_SUMMARY=false o si el LLM falla)."""
    status = resultado["status"]

    if status == "avenida_no_encontrada":
        texto = f'No encontré la avenida "{resultado["avenida"]}" entre las vías principales.'
        sugerencias = resultado.get("sugerencias") or []
        if sugerencias:
            texto += " ¿Quisiste decir " + _unir(sugerencias, " o ") + "?"
        else:
            texto += " Prueba con otra avenida."
        return texto

    descripcion = _describir_filtros(filtros, resultado.get("avenida", ""))

    if status == "sin_resultados":
        texto = "No encontré departamentos" + (f" {descripcion}" if descripcion else "") + "."
        return f"{texto} {_sugerir_relajar(filtros)} Actualicé el mapa."

    cantidad = resultado["count"]
    texto = f"Encontré {cantidad} departamento{'s' if cantidad != 1 else ''}"
    if descripcion:
        texto += f" {descripcion}"
    texto += "."

    stats = resultado.get("stats") or {}
    p_min, p_max = stats.get("precio_min"), stats.get("precio_max")
    if p_min is not None and p_max is not None:
        if p_min == p_max:
            texto += f" El precio es S/ {_fmt(p_min)}."
        else:
            texto += f" Los precios van de S/ {_fmt(p_min)} a S/ {_fmt(p_max)}."

    top = resultado.get("top_resultados") or []
    if top:
        texto += " " + _describir_top(top[0])

    return texto + " Actualicé el mapa."


def _limpiar_texto_llm(texto, truncado):
    """Quita markdown residual y, si el LLM se cortó por max_tokens, recorta a la última oración."""
    texto = re.sub(r"[*`#]+", "", texto or "").strip()
    if truncado:
        corte = max(texto.rfind("."), texto.rfind("!"), texto.rfind("?"))
        if corte >= 20:
            texto = texto[: corte + 1]
    return texto


def _redactar_respuesta(mensaje_usuario, filtros, resultado):
    """Segunda llamada breve al LLM; cae al fallback determinístico si falla."""
    fallback = _respuesta_deterministica(resultado, filtros)
    if not USE_LLM_SUMMARY:
        return fallback

    stats = resultado.get("stats") or {}
    datos = {
        "status": resultado["status"],
        "count": resultado["count"],
        "avenida": resultado.get("avenida") or None,
        "filtros_aplicados": _filtros_no_nulos(filtros),
        # Se omite precio_promedio a propósito: un outlier lo infla.
        "stats": {
            "precio_min": stats.get("precio_min"),
            "precio_max": stats.get("precio_max"),
            "area_promedio": stats.get("area_promedio"),
        } if stats else None,
        "top_resultados": [
            {
                "titulo": (item.get("titulo") or "")[:80],
                "precio_soles": item.get("precio_soles"),
                "area_m2": item.get("area_m2"),
                "distrito": item.get("distrito"),
            }
            for item in (resultado.get("top_resultados") or [])
        ],
        "sugerencias": resultado.get("sugerencias") or [],
    }

    try:
        respuesta = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {"role": "system", "content": SUMMARY_PROMPT},
                {
                    "role": "user",
                    "content": (
                        f"Consulta del usuario: {mensaje_usuario}\n"
                        f"Datos (JSON): {json.dumps(datos, ensure_ascii=False)}"
                    ),
                },
            ],
            max_tokens=180,
            temperature=0.3,
        )
        eleccion = respuesta.choices[0]
        texto = _limpiar_texto_llm(eleccion.message.content, eleccion.finish_reason == "length")
        return texto or fallback
    except Exception:
        logger.exception("Falló el resumen con el LLM; uso la respuesta determinística")
        return fallback


# ---------------------------------------------------------------------------
# Respuestas JSON (contrato con el frontend)
# ---------------------------------------------------------------------------

def _responder(reply, status, filtros, *, map_updated=False, mapa_url=None, count=None,
               stats=None, top_resultados=None, sugerencias=None, http=200):
    payload = {
        "reply": reply,
        "map_updated": map_updated,
        "mapa_url": mapa_url,
        "count": count,
        "status": status,
        "active_filters": filtros,
        "stats": stats,
        "top_resultados": top_resultados or [],
        "sugerencias": sugerencias or [],
    }
    return jsonify(payload), http


def _responder_reinicio():
    """Restaura el mapa base y limpia los filtros."""
    _asegurar_mapa_inicial()
    try:
        total = int(len(cargar_alquileres(CSV_PATH)))
    except Exception:
        total = None

    if total:
        reply = f"Listo, reinicié los filtros y restauré el mapa con los {total:,} departamentos."
    else:
        reply = "Listo, reinicié los filtros y restauré el mapa base."

    return _responder(
        reply,
        "reset",
        _filtros_vacios(),
        map_updated=True,
        mapa_url=f"/mapas/{MAPA_DEFAULT_NAME}",
        count=total,
    )


# ---------------------------------------------------------------------------
# Rutas
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/mapas/<path:filename>")
def servir_mapa(filename):
    """Sirve los HTML generados por Folium (el iframe del frontend apunta aquí)."""
    return send_from_directory(MAPAS_DIR, filename)


@app.route("/api/reset", methods=["POST"])
def reset():
    logger.info("Reinicio solicitado desde el frontend")
    return _responder_reinicio()


@app.route("/api/chat", methods=["POST"])
def chat():
    body = request.get_json(silent=True) or {}
    mensaje = str(body.get("message") or "").strip()
    filtros_previos = _sanitizar_filtros(body.get("active_filters"))
    historial = _sanitizar_historial(body.get("history"), mensaje)

    if not mensaje:
        return _responder(
            "Escribe una consulta, por ejemplo: \"alquileres a 300 metros de la Universitaria\" "
            "o \"alquileres hasta 1500 soles en Los Olivos\".",
            "sin_mensaje",
            filtros_previos,
        )

    mensaje_norm = _normalizar_texto(mensaje)

    # Reinicio explícito y sin nada más: no hace falta consultar al LLM
    if _RE_REINICIO_PURO.match(mensaje_norm):
        logger.info("Reinicio determinístico por mensaje: %r", mensaje)
        return _responder_reinicio()

    reiniciar = bool(_RE_REINICIO_SUELTO.search(mensaje_norm))
    filtros_base = _filtros_vacios() if reiniciar else filtros_previos

    # --- 1. Interpretación con el LLM (function calling) --------------------
    contexto_filtros = (
        f"\n\nFILTROS ACTIVOS: {json.dumps(_filtros_no_nulos(filtros_base), ensure_ascii=False)}"
        if _hay_filtros(filtros_base)
        else "\n\nFILTROS ACTIVOS: ninguno."
    )

    try:
        respuesta_llm = client.chat.completions.create(
            model=MODEL_NAME,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT + contexto_filtros},
                *historial,
                {"role": "user", "content": mensaje},
            ],
            tools=TOOLS,
            tool_choice="auto",
        )
    except Exception as exc:
        logger.exception("No se pudo contactar al modelo en %s", OLLAMA_BASE_URL)
        return _responder(
            f"No pude conectarme al modelo local en Ollama ({exc}). "
            "Verifica que 'ollama serve' esté corriendo.",
            "error_llm",
            filtros_previos,
            http=502,
        )

    mensaje_llm = respuesta_llm.choices[0].message

    if not mensaje_llm.tool_calls:
        if reiniciar:
            return _responder_reinicio()
        return _responder(
            mensaje_llm.content or "¿Puedes indicarme una avenida, un precio, un área o un distrito?",
            "sin_busqueda",
            filtros_previos,
        )

    # --- 2. Extracción y validación de argumentos ---------------------------
    args = None
    if mensaje_llm.tool_calls:
        tool_call = mensaje_llm.tool_calls[0]
        try:
            argumentos = tool_call.function.arguments
            args = json.loads(argumentos) if isinstance(argumentos, str) else dict(argumentos or {})
            if not isinstance(args, dict):
                raise TypeError("los argumentos no son un objeto")
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("Argumentos de tool_call ilegibles: %r", tool_call.function.arguments)
            return _responder(
                "No logré interpretar los parámetros de tu consulta. ¿Puedes reformularla?",
                "error_parametros",
                filtros_previos,
            )
    else:
        args = _extraer_args_de_texto(mensaje_llm.content)
        if args is not None:
            logger.info("Rescatado tool call desde texto plano: %s", args)

    if args is None:
        if reiniciar:
            return _responder_reinicio()
        return _responder(
            mensaje_llm.content or "¿Puedes indicarme una avenida, un precio, un área o un distrito?",
            "sin_busqueda",
            filtros_previos,
        )

    logger.info("JSON extraído por el LLM: %s", args)

    if _a_bool(args.get("reiniciar_filtros")):
        reiniciar = True
        filtros_base = _filtros_vacios()

    nuevos = _sanitizar_filtros({
        "avenida": args.get("avenida_objetivo"),
        "distancia_max_metros": args.get("distancia_max_metros"),
        "precio_min": args.get("precio_min"),
        "precio_max": args.get("precio_max"),
        "area_min": args.get("area_min"),
        "area_max": args.get("area_max"),
        "distrito": args.get("distrito"),
    })

    filtros = _fusionar_filtros(filtros_base, nuevos)
    if not filtros["avenida"]:
        filtros["distancia_max_metros"] = None  # la distancia solo tiene sentido con avenida

    # Escape: solo se rechaza si no queda NINGÚN filtro de búsqueda
    if not _hay_filtros(filtros):
        if reiniciar:
            return _responder_reinicio()
        return _responder(
            "Indícame al menos un filtro para buscar: una avenida, un rango de precios, "
            "un área en m² o un distrito.",
            "sin_filtros",
            filtros_previos,
        )

    # --- 3. Búsqueda geoespacial --------------------------------------------
    flag_precio = (
        (filtros["precio_min"], filtros["precio_max"])
        if (filtros["precio_min"] is not None or filtros["precio_max"] is not None)
        else None
    )
    flag_area = (
        (filtros["area_min"], filtros["area_max"])
        if (filtros["area_min"] is not None or filtros["area_max"] is not None)
        else None
    )
    output_path = os.path.join(MAPAS_DIR, MAPA_RESULTADO_NAME)

    logger.info("Filtros enviados a geo_utils: %s", _filtros_no_nulos(filtros))

    try:
        resultado = buscar_alquileres(
            csv_path=CSV_PATH,
            shp_path=SHP_PATH,
            avenida_input=filtros["avenida"] or "",
            output_html=output_path,
            flag_precio=flag_precio,
            flag_dist_max=filtros["distancia_max_metros"],
            flag_area=flag_area,
            flag_distrito=filtros["distrito"],
        )
    except FileNotFoundError as exc:
        logger.exception("Faltan archivos de datos")
        return _responder(f"Faltan archivos de datos ({exc}).", "error_datos", filtros_previos, http=500)
    except Exception as exc:
        logger.exception("Error procesando la búsqueda")
        return _responder(f"Error procesando la búsqueda: {exc}", "error_busqueda", filtros_previos, http=500)

    logger.info("Resultado: status=%s count=%s", resultado["status"], resultado["count"])

    # --- 4. Respuesta -------------------------------------------------------
    if resultado["status"] == "avenida_no_encontrada":
        reply = _redactar_respuesta(mensaje, filtros, resultado)
        return _responder(
            reply,
            resultado["status"],
            filtros_previos,
            count=0,
            sugerencias=resultado["sugerencias"],
        )

    if resultado["avenida"]:
        filtros["avenida"] = resultado["avenida"]

    reply = _redactar_respuesta(mensaje, filtros, resultado)

    return _responder(
        reply,
        resultado["status"],
        filtros,
        map_updated=resultado["output_html"] is not None,
        mapa_url=f"/mapas/{MAPA_RESULTADO_NAME}",
        count=resultado["count"],
        stats=resultado["stats"],
        top_resultados=resultado["top_resultados"],
        sugerencias=resultado["sugerencias"],
    )


# ---------------------------------------------------------------------------
# Arranque
# ---------------------------------------------------------------------------

def _asegurar_mapa_inicial():
    os.makedirs(MAPAS_DIR, exist_ok=True)
    default_path = os.path.join(MAPAS_DIR, MAPA_DEFAULT_NAME)
    if os.path.exists(default_path):
        return
    if os.path.exists(CSV_PATH):
        try:
            generar_mapa_base(CSV_PATH, output_html=default_path)
        except Exception:
            logger.exception("No se pudo generar el mapa inicial")
    else:
        with open(default_path, "w", encoding="utf-8") as f:
            f.write(
                "<html><body style='margin:0;font-family:sans-serif;"
                "display:flex;align-items:center;justify-content:center;"
                "height:100vh;background:#12181C;color:#7C8B90;'>"
                "Coloca tus archivos en data/ y reinicia el servidor para ver el mapa."
                "</body></html>"
            )


def _precargar_cache():
    """Carga CSV y shapefile en la caché de geo_utils antes de atender la primera consulta."""
    inicio = time.perf_counter()
    try:
        alquileres = cargar_alquileres(CSV_PATH)
        vias = cargar_vias(SHP_PATH)
        logger.info(
            "Caché precargada: %d alquileres, %d tramos de vía (%.1f s)",
            len(alquileres), len(vias), time.perf_counter() - inicio,
        )
    except FileNotFoundError as exc:
        logger.warning("No se pudo precargar la caché, faltan datos en data/: %s", exc)
    except Exception:
        logger.exception("Error precargando la caché")


def _inicializar():
    _asegurar_mapa_inicial()
    _precargar_cache()


if __name__ == "__main__":
    debug = _env_bool("FLASK_DEBUG", "true")
    if not debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        _inicializar()
    app.run(debug=debug, port=5000)