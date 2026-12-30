"""
geo_utils.py
Lógica geoespacial del "Visor de Alquileres Lima Norte" (v0.1-beta).

Responsabilidades:
  - Cargar UNA sola vez (caché a nivel de módulo) el CSV de alquileres y el
    shapefile de vías.
  - Filtrar por avenida (buffer en EPSG:32718), precio, área y distrito.
  - Generar el mapa Folium (MarkerCluster + línea de la avenida + buffer).
  - Devolver un dict JSON-serializable con estado, estadísticas y top 3.

Contrato de salida de `buscar_alquileres(...)`:
  {
    "status": "ok" | "sin_resultados" | "avenida_no_encontrada",
    "count": int,
    "avenida": str,                 # nombre canónico ("" si no se filtró por avenida)
    "sugerencias": [str, ...],      # máx. 3, solo si status == "avenida_no_encontrada"
    "output_html": str | None,      # None si no se renderizó el mapa
    "filtros": {...},               # filtros efectivamente aplicados
    "stats": {...} | None,          # precio min/promedio/max (soles) y área promedio
    "top_resultados": [ {...}, ... ]  # los 3 más económicos
  }
"""

import difflib
import html
import os
import re
import threading
import unicodedata

import folium
import geopandas as gpd
import pandas as pd
from folium.plugins import MarkerCluster

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

CSV_PATH_DEFAULT = os.path.join(BASE_DIR, "data", "alquiler_depa_lima.csv")
SHP_PATH_DEFAULT = os.path.join(BASE_DIR, "data", "Caminos.shp")

TIPO_CAMBIO_USD_PEN = 3.75          # configurable: se usa al cargar el CSV
TIPOS_VIA_VALIDOS = ["primary", "secondary"]
DISTANCIA_DEFAULT_M = 500.0         # solo para el cruce interno si no hay distancia
CENTRO_DEFAULT = (-11.98, -77.07)   # (lat, lng) Lima Norte
ZOOM_DEFAULT = 12

CRS_METRICO = "EPSG:32718"          # UTM 18S, metros
CRS_WGS84 = "EPSG:4326"

# ---------------------------------------------------------------------------
# Caché a nivel de módulo
# ---------------------------------------------------------------------------

_CACHE = {}
_CACHE_LOCK = threading.Lock()


def recargar_datos():
    """Vacía la caché; la próxima consulta releerá CSV y shapefile."""
    with _CACHE_LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# Utilidades de texto
# ---------------------------------------------------------------------------

def _normalizar(texto):
    """Minúsculas, sin tildes y con espacios colapsados."""
    if not isinstance(texto, str):
        return ""
    nfkd = unicodedata.normalize("NFKD", texto)
    sin_tildes = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", sin_tildes.lower()).strip()


_PREFIJO_VIA = re.compile(
    r"^(av\.?|avenida|calle|jiron|jr\.?|carretera|autopista|prolongacion|pasaje)\s+"
)


def _clave_via(nombre):
    """Clave de comparación: sin tildes, sin paréntesis ni prefijo (Av., Calle...)."""
    texto = re.sub(r"\(.*?\)", "", _normalizar(nombre))
    return _PREFIJO_VIA.sub("", texto).strip()


def limpiar_y_canonizar(nombre):
    """Limpieza y mapeo canónico para vías de Lima Norte."""
    if not isinstance(nombre, str):
        return ""

    texto = _normalizar(nombre)
    texto = re.sub(r"\(.*?\)", "", texto)
    texto = re.sub(r"^av\.\s*", "avenida ", texto)
    texto = re.sub(r"^av\s+", "avenida ", texto)
    texto = re.sub(r"\s+", " ", texto).strip()

    if "faucett" in texto:
        return "Avenida Elmer Faucett"
    elif "universitaria" in texto:
        return "Avenida Universitaria"
    elif "tupac amaru" in texto:
        return "Avenida Tupac Amaru"
    elif "tomas valle" in texto:
        return "Avenida Tomas Valle"
    elif "canta callao" in texto:
        return "Avenida Canta Callao"
    elif "benavides" in texto or "colonial" in texto:
        return "Avenida Oscar Benavides (Colonial)"

    return texto.title()


def resolver_avenida(nombre_input, vias_canonicas):
    """
    Resuelve el nombre escrito por el usuario contra las vías disponibles.

    Devuelve (nombre_canonico, sugerencias):
      - (canonico, [])        si hay coincidencia exacta o difusa confiable
      - (None, [hasta 3])     si no hay coincidencia confiable
    """
    disponibles = set(vias_canonicas)
    canon = limpiar_y_canonizar(nombre_input)
    if canon in disponibles:
        return canon, []

    claves = {}
    for via in vias_canonicas:
        claves.setdefault(_clave_via(via), via)

    clave_input = _clave_via(nombre_input)
    if not clave_input:
        return None, []

    if clave_input in claves:
        return claves[clave_input], []

    # Coincidencia difusa confiable: tolera errores de tipeo ("univesitaria")
    cercanas = difflib.get_close_matches(clave_input, list(claves), n=1, cutoff=0.8)
    if cercanas:
        return claves[cercanas[0]], []

    # Sin coincidencia confiable: armamos sugerencias
    sugerencias = []
    if len(clave_input) >= 3:
        candidatos = [c for c in claves if clave_input in c]
        candidatos += difflib.get_close_matches(clave_input, list(claves), n=3, cutoff=0.5)
        for c in candidatos:
            nombre = claves[c]
            if nombre not in sugerencias:
                sugerencias.append(nombre)
    return None, sugerencias[:3]


# ---------------------------------------------------------------------------
# Carga de datos (una sola vez)
# ---------------------------------------------------------------------------

def cargar_alquileres(csv_path=None, tipo_cambio=None):
    """
    Devuelve un GeoDataFrame de alquileres en EPSG:32718 (cacheado).
    Conserva las columnas lat/lng originales (WGS84) y agrega:
      - precio_soles_norm: precio_soles, o precio_dolares * tipo_cambio si es nulo
      - distrito_norm: distrito sin tildes y en minúsculas
    """
    csv_path = csv_path or CSV_PATH_DEFAULT
    tipo_cambio = float(tipo_cambio or TIPO_CAMBIO_USD_PEN)
    clave = ("alquileres", os.path.abspath(csv_path), tipo_cambio)

    with _CACHE_LOCK:
        if clave in _CACHE:
            return _CACHE[clave]

        df = pd.read_csv(csv_path, sep="|")

        for col in ["lat", "lng", "precio_soles", "precio_dolares", "area_m2"]:
            if col not in df.columns:
                df[col] = pd.NA
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(subset=["lat", "lng"]).reset_index(drop=True)

        df["precio_soles_norm"] = df["precio_soles"].fillna(df["precio_dolares"] * tipo_cambio)

        if "distrito" not in df.columns:
            df["distrito"] = pd.NA
        df["distrito_norm"] = df["distrito"].apply(_normalizar)

        gdf = gpd.GeoDataFrame(
            df,
            geometry=gpd.points_from_xy(df["lng"], df["lat"]),
            crs=CRS_WGS84,
        ).to_crs(CRS_METRICO)

        _CACHE[clave] = gdf
        return gdf


def cargar_vias(shp_path=None):
    """
    Devuelve un GeoDataFrame de vías primary/secondary en EPSG:32718 (cacheado)
    con la columna `name_canonico`.
    """
    shp_path = shp_path or SHP_PATH_DEFAULT
    clave = ("vias", os.path.abspath(shp_path))

    with _CACHE_LOCK:
        if clave in _CACHE:
            return _CACHE[clave]

        vias = gpd.read_file(shp_path)

        if "name" not in vias.columns:
            raise ValueError("El shapefile no tiene la columna 'name'.")

        if "type" in vias.columns:
            vias = vias[vias["type"].isin(TIPOS_VIA_VALIDOS)].copy()

        vias = vias[vias["name"].notna()].copy()
        vias["name_canonico"] = vias["name"].apply(limpiar_y_canonizar)
        vias = vias[vias["name_canonico"] != ""].copy()

        if vias.crs is None:
            vias = vias.set_crs(CRS_WGS84)
        vias = vias.to_crs(CRS_METRICO)

        _CACHE[clave] = vias
        return vias


# ---------------------------------------------------------------------------
# Filtros
# ---------------------------------------------------------------------------

def _a_float(valor):
    """Convierte a float; devuelve None si es nulo/vacío/inválido."""
    if valor is None:
        return None
    if isinstance(valor, str) and valor.strip().lower() in ("", "na", "none", "null", "nan"):
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(numero) else numero


def _par_a_floats(flag):
    """Normaliza una tupla (min, max) a (float|None, float|None)."""
    if not flag or len(flag) != 2:
        return None, None
    return _a_float(flag[0]), _a_float(flag[1])


def _filtrar_rango(df, columna, flag):
    minimo, maximo = _par_a_floats(flag)
    if minimo is not None:
        df = df[df[columna] >= minimo]
    if maximo is not None:
        df = df[df[columna] <= maximo]
    return df


def _filtrar_precio(df, flag_precios):
    return _filtrar_rango(df, "precio_soles_norm", flag_precios)


def _filtrar_area(df, flag_area):
    return _filtrar_rango(df, "area_m2", flag_area)


def _filtrar_distrito(df, distrito):
    """Filtro por distrito insensible a tildes y mayúsculas (coincidencia parcial)."""
    if not isinstance(distrito, str) or not distrito.strip():
        return df
    buscado = _normalizar(distrito)
    return df[df["distrito_norm"].str.contains(buscado, regex=False, na=False)]


def _union_geometrias(serie_geometrias):
    """Une geometrías (compatible con shapely/geopandas viejos y nuevos)."""
    if hasattr(serie_geometrias, "union_all"):
        return serie_geometrias.union_all()
    return serie_geometrias.unary_union


def _filtrar_avenida(df, linea_avenida, distancia_max_metros):
    """
    Filtra los puntos (ya en EPSG:32718) que caen dentro del buffer de la avenida.
    El buffer se calcula una sola vez, en metros.

    Devuelve (df_filtrado, buffer_geom_utm | None):
      el buffer solo se devuelve para dibujarlo si el usuario indicó distancia;
      si no la indicó, se usa DISTANCIA_DEFAULT_M solo para el cruce interno.
    """
    distancia = _a_float(distancia_max_metros)
    explicita = distancia is not None and distancia > 0
    radio = distancia if explicita else DISTANCIA_DEFAULT_M

    buffer_geom = linea_avenida.buffer(radio)
    filtrado = df[df.geometry.within(buffer_geom)]
    return filtrado, (buffer_geom if explicita else None)


# ---------------------------------------------------------------------------
# Salida enriquecida
# ---------------------------------------------------------------------------

def _redondear(valor, decimales=2):
    numero = _a_float(valor)
    return None if numero is None else round(numero, decimales)


def _calcular_stats(df):
    if df.empty:
        return None
    precios = df["precio_soles_norm"].dropna()
    areas = df["area_m2"].dropna()
    return {
        "precio_min": _redondear(precios.min()) if not precios.empty else None,
        "precio_promedio": _redondear(precios.mean()) if not precios.empty else None,
        "precio_max": _redondear(precios.max()) if not precios.empty else None,
        "area_promedio": _redondear(areas.mean(), 1) if not areas.empty else None,
    }


def _texto_o_none(valor):
    return None if pd.isna(valor) else str(valor)


def _top_resultados(df, n=3):
    con_precio = df.dropna(subset=["precio_soles_norm"])
    if con_precio.empty:
        return []
    top = con_precio.nsmallest(n, "precio_soles_norm")
    resultado = []
    for fila in top.to_dict("records"):
        resultado.append({
            "titulo": _texto_o_none(fila.get("titulo")) or "Departamento en alquiler",
            "precio_soles": _redondear(fila.get("precio_soles_norm")),
            "area_m2": _redondear(fila.get("area_m2"), 1),
            "distrito": _texto_o_none(fila.get("distrito")),
            "link": _texto_o_none(fila.get("link")),
        })
    return resultado


# ---------------------------------------------------------------------------
# Renderizado del mapa
# ---------------------------------------------------------------------------

def _a_wgs84(geom_utm):
    """Reproyecta una geometría de EPSG:32718 a EPSG:4326 (GeoSeries)."""
    return gpd.GeoSeries([geom_utm], crs=CRS_METRICO).to_crs(CRS_WGS84)


def _link_seguro(link):
    if isinstance(link, str) and link.strip().lower().startswith(("http://", "https://")):
        return html.escape(link.strip(), quote=True)
    return None


def _formatear_precio(fila):
    precio_soles = _a_float(fila.get("precio_soles"))
    if precio_soles is not None:
        return f"S/ {precio_soles:,.0f}"
    precio_dolares = _a_float(fila.get("precio_dolares"))
    norm = _a_float(fila.get("precio_soles_norm"))
    if precio_dolares is not None:
        extra = f" (≈ S/ {norm:,.0f})" if norm is not None else ""
        return f"$ {precio_dolares:,.0f}{extra}"
    return "No especificado"


def _popup_html(fila):
    titulo = html.escape(_texto_o_none(fila.get("titulo")) or "Departamento en alquiler")
    area_val = _a_float(fila.get("area_m2"))
    area = f"{area_val:g} m²" if area_val is not None else "No especificado"
    distrito = html.escape(_texto_o_none(fila.get("distrito")) or "No especificado")
    precio = html.escape(_formatear_precio(fila))
    link = _link_seguro(fila.get("link"))

    enlace = (
        f'<a href="{link}" target="_blank" rel="noopener" style="color: #3498db;">'
        f"Ver anuncio original en Urbania</a>"
        if link else "Sin enlace"
    )

    return f"""
    <div style="width: 260px; font-family: Arial, sans-serif;">
        <h4 style="margin-bottom: 5px; color: #2c3e50; font-size: 14px;">{titulo}</h4>
        <hr style="margin: 5px 0;">
        <p style="margin: 3px 0; font-size: 12px;"><b>Precio:</b> {precio}</p>
        <p style="margin: 3px 0; font-size: 12px;"><b>Área:</b> {area}</p>
        <p style="margin: 3px 0; font-size: 12px;"><b>Distrito:</b> {distrito}</p>
        <p style="margin: 3px 0; font-size: 12px;">{enlace}</p>
    </div>
    """


def _renderizar_mapa(df, output_html, linea_utm=None, buffer_utm=None, nombre_avenida=""):
    """
    Genera el HTML del mapa con Folium.
    Seguro con 0 resultados: el centro sale de la avenida o de CENTRO_DEFAULT.
    """
    linea_wgs = _a_wgs84(linea_utm) if linea_utm is not None else None
    buffer_wgs = _a_wgs84(buffer_utm) if buffer_utm is not None else None

    # Centro inicial (nunca NaN)
    if not df.empty:
        centro = [float(df["lat"].mean()), float(df["lng"].mean())]
    elif buffer_wgs is not None:
        c = buffer_wgs.iloc[0].centroid
        centro = [c.y, c.x]
    elif linea_wgs is not None:
        c = linea_wgs.iloc[0].centroid
        centro = [c.y, c.x]
    else:
        centro = list(CENTRO_DEFAULT)

    mapa = folium.Map(location=centro, zoom_start=ZOOM_DEFAULT, tiles="OpenStreetMap")

    if buffer_wgs is not None:
        folium.GeoJson(
            buffer_wgs.__geo_interface__,
            name="Zona de búsqueda",
            style_function=lambda _: {
                "fillColor": "#3498db",
                "color": "#2980b9",
                "weight": 2,
                "fillOpacity": 0.15,
            },
        ).add_to(mapa)

    if linea_wgs is not None:
        folium.GeoJson(
            linea_wgs.__geo_interface__,
            name=nombre_avenida or "Avenida",
            tooltip=nombre_avenida or None,
            style_function=lambda _: {"color": "#f39c12", "weight": 5, "opacity": 0.95},
        ).add_to(mapa)

    cluster = MarkerCluster(name="Departamentos").add_to(mapa)
    for fila in df.to_dict("records"):
        folium.CircleMarker(
            location=[fila["lat"], fila["lng"]],
            radius=8,
            color="#e74c3c",
            fill=True,
            fill_color="#e74c3c",
            fill_opacity=0.8,
            popup=folium.Popup(_popup_html(fila), max_width=300),
        ).add_to(cluster)

    folium.LayerControl().add_to(mapa)

    # Ajuste de vista: puntos + avenida (si existe); si no hay nada, se mantiene el centro
    min_lat = min_lng = float("inf")
    max_lat = max_lng = float("-inf")
    hay_limites = False

    if not df.empty:
        min_lat, max_lat = float(df["lat"].min()), float(df["lat"].max())
        min_lng, max_lng = float(df["lng"].min()), float(df["lng"].max())
        hay_limites = True

    for geo in (linea_wgs, buffer_wgs if df.empty else None):
        if geo is not None:
            minx, miny, maxx, maxy = geo.total_bounds
            min_lat, max_lat = min(min_lat, miny), max(max_lat, maxy)
            min_lng, max_lng = min(min_lng, minx), max(max_lng, maxx)
            hay_limites = True

    if hay_limites:
        mapa.fit_bounds([[min_lat, min_lng], [max_lat, max_lng]], padding=(30, 30), max_zoom=16)

    carpeta = os.path.dirname(output_html)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    mapa.save(output_html)


# ---------------------------------------------------------------------------
# API pública
# ---------------------------------------------------------------------------

def buscar_alquileres(
    csv_path=None,
    shp_path=None,
    avenida_input="",
    output_html="static/mapas/mapa_resultado.html",
    flag_precio=None,
    flag_dist_max=None,
    flag_area=None,
    flag_distrito=None,
):
    """
    Filtra alquileres por avenida (+ distancia), precio (soles), área y distrito,
    y genera el mapa. Ver el contrato de salida al inicio del módulo.

    flag_precio / flag_area: tupla (min, max); cualquiera puede ser None.
    flag_dist_max: metros (int/float) o ""/None si el usuario no dio distancia.
    """
    df = cargar_alquileres(csv_path)

    df = _filtrar_area(df, flag_area)
    df = _filtrar_precio(df, flag_precio)
    df = _filtrar_distrito(df, flag_distrito)

    avenida_canonica = ""
    linea_utm = None
    buffer_utm = None
    distancia_explicita = _a_float(flag_dist_max)
    distancia_explicita = distancia_explicita if (distancia_explicita and distancia_explicita > 0) else None

    if avenida_input and str(avenida_input).strip():
        vias = cargar_vias(shp_path)
        nombres = vias["name_canonico"].unique().tolist()
        avenida_canonica, sugerencias = resolver_avenida(str(avenida_input), nombres)

        if avenida_canonica is None:
            return {
                "status": "avenida_no_encontrada",
                "count": 0,
                "avenida": str(avenida_input).strip(),
                "sugerencias": sugerencias,
                "output_html": None,
                "filtros": {},
                "stats": None,
                "top_resultados": [],
            }

        tramos = vias[vias["name_canonico"] == avenida_canonica]
        linea_utm = _union_geometrias(tramos.geometry)
        df, buffer_utm = _filtrar_avenida(df, linea_utm, flag_dist_max)

    _renderizar_mapa(
        df=df,
        output_html=output_html,
        linea_utm=linea_utm,
        buffer_utm=buffer_utm,
        nombre_avenida=avenida_canonica,
    )

    p_min, p_max = _par_a_floats(flag_precio)
    a_min, a_max = _par_a_floats(flag_area)

    return {
        "status": "ok" if len(df) > 0 else "sin_resultados",
        "count": int(len(df)),
        "avenida": avenida_canonica,
        "sugerencias": [],
        "output_html": output_html,
        "filtros": {
            "distancia_max_metros": distancia_explicita,
            "precio_min": p_min,
            "precio_max": p_max,
            "area_min": a_min,
            "area_max": a_max,
            "distrito": flag_distrito.strip() if isinstance(flag_distrito, str) and flag_distrito.strip() else None,
        },
        "stats": _calcular_stats(df),
        "top_resultados": _top_resultados(df),
    }


def generar_mapa_base(csv_path=None, output_html="static/mapas/base.html"):
    """
    Mapa inicial sin filtros: solo los pines de todos los alquileres.
    Se muestra al cargar la página, antes de la primera consulta.
    """
    df = cargar_alquileres(csv_path)

    if df.empty:
        centro = list(CENTRO_DEFAULT)
    else:
        centro = [float(df["lat"].mean()), float(df["lng"].mean())]

    mapa = folium.Map(location=centro, zoom_start=ZOOM_DEFAULT, tiles="OpenStreetMap")

    cluster = MarkerCluster(name="Departamentos").add_to(mapa)
    for lat, lng in zip(df["lat"], df["lng"]):
        folium.CircleMarker(
            location=[float(lat), float(lng)],
            radius=5,
            color="#4FB8A8",
            fill=True,
            fill_color="#4FB8A8",
            fill_opacity=0.6,
        ).add_to(cluster)

    if not df.empty:
        mapa.fit_bounds(
            [[float(df["lat"].min()), float(df["lng"].min())],
             [float(df["lat"].max()), float(df["lng"].max())]],
            padding=(30, 30),
        )

    carpeta = os.path.dirname(output_html)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    mapa.save(output_html)
    return output_html
