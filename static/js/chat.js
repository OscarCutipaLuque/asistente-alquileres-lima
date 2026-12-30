const chatLog = document.getElementById("chat-log");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");
const sendBtn = document.getElementById("send-btn");
const resetBtn = document.getElementById("reset-btn");
const filtersBar = document.getElementById("filters-bar");
const mapaFrame = document.getElementById("mapa-frame");

/* ================================================================== */
/* CONTRATO API — ajusta aquí si tu app.py usa otros nombres          */
/* ================================================================== */
const API_CHAT = "/api/chat";
const API_RESET = "/api/reset";
const MAPA_BASE_URL = "/mapas/base.html";

// Request  POST /api/chat  -> { message, history, active_filters }
//   history: [{ role: "user" | "assistant", content: "..." }]
// Response -> { reply, map_updated, mapa_url, count,
//               active_filters, top_resultados, sugerencias }
const KEY_REQ_MESSAGE = "message";
const KEY_REQ_HISTORY = "history";
const KEY_REQ_FILTERS = "active_filters";

const MAX_HISTORY = 6;
const MAX_CARDS = 3;

const EJEMPLOS = [
  "A 400 m de Av. Universitaria",
  "Hasta S/ 1500 y más de 60 m²",
  "Departamentos en Los Olivos",
];

/* ================================================================== */
/* Estado en memoria                                                  */
/* ================================================================== */
let history = [];        // máx. MAX_HISTORY mensajes
let activeFilters = {};  // se reemplaza con lo que devuelva el backend
let isBusy = false;

/* ================================================================== */
/* Utilidades de UI                                                   */
/* ================================================================== */
function scrollAbajo() {
  chatLog.scrollTop = chatLog.scrollHeight;
}

function addMessage(text, sender, meta) {
  const bubble = document.createElement("div");
  bubble.className = `msg ${sender}`;
  bubble.textContent = text;
  if (meta) {
    const metaEl = document.createElement("span");
    metaEl.className = "meta";
    metaEl.textContent = meta;
    bubble.appendChild(metaEl);
  }
  chatLog.appendChild(bubble);
  scrollAbajo();
  return bubble;
}

function addTypingIndicator() {
  const el = document.createElement("div");
  el.className = "msg bot typing";
  el.innerHTML = "<span></span><span></span><span></span>";
  chatLog.appendChild(el);
  scrollAbajo();
  return el;
}

function actualizarMapa(url) {
  // cache-busting: el mapa se regenera con el mismo nombre de archivo,
  // así que forzamos recarga añadiendo un timestamp.
  const base = (url || mapaFrame.src).split("?")[0];
  mapaFrame.src = base + "?t=" + Date.now();
}

function setBusy(busy) {
  isBusy = busy;
  chatInput.disabled = busy;
  sendBtn.disabled = busy;
  resetBtn.disabled = busy;
  document.querySelectorAll(".quick-btn").forEach((b) => (b.disabled = busy));
  if (!busy) chatInput.focus();
}

function pushHistory(role, content) {
  history.push({ role, content });
  if (history.length > MAX_HISTORY) {
    history = history.slice(-MAX_HISTORY);
  }
}

/* ================================================================== */
/* Botones clicables (bienvenida y sugerencias)                       */
/* ================================================================== */
function crearBotonesRapidos(items) {
  // items: [{ label, text }]
  const wrap = document.createElement("div");
  wrap.className = "quick-actions";
  items.forEach(({ label, text }) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "quick-btn";
    btn.textContent = label;
    btn.addEventListener("click", () => enviarMensaje(text));
    wrap.appendChild(btn);
  });
  chatLog.appendChild(wrap);
  scrollAbajo();
  return wrap;
}

function quitarBotonesRapidos() {
  document.querySelectorAll(".quick-actions").forEach((el) => el.remove());
}

function renderSugerencias(sugerencias) {
  if (!Array.isArray(sugerencias) || sugerencias.length === 0) return;
  const items = sugerencias
    .map((s) => (typeof s === "string" ? s : s && (s.nombre || s.avenida || s.name)))
    .filter(Boolean)
    .map((nombre) => ({
      label: nombre,
      text: `Quiero alquileres cerca de ${/^av/i.test(nombre) ? "la " : "la Av. "}${nombre}`,
    }));
  if (items.length) crearBotonesRapidos(items);
}

/* ================================================================== */
/* Tarjetas de top_resultados                                         */
/* ================================================================== */
function formatearPrecio(r) {
  const soles = r.precio_soles ?? r.precio;
  const dolares = r.precio_dolares;
  const fmt = (n) => Number(n).toLocaleString("es-PE", { maximumFractionDigits: 0 });
  if (soles !== undefined && soles !== null && soles !== "" && !isNaN(Number(soles))) {
    return `S/ ${fmt(soles)}`;
  }
  if (dolares !== undefined && dolares !== null && dolares !== "" && !isNaN(Number(dolares))) {
    return `US$ ${fmt(dolares)}`;
  }
  return null;
}

function enlaceSeguro(url) {
  if (typeof url !== "string") return null;
  return /^https?:\/\//i.test(url.trim()) ? url.trim() : null;
}

function crearTarjeta(r) {
  const href = enlaceSeguro(r.link ?? r.url);
  const card = document.createElement(href ? "a" : "div");
  card.className = "result-card";
  if (href) {
    card.href = href;
    card.target = "_blank";
    card.rel = "noopener noreferrer";
  }

  const titulo = document.createElement("div");
  titulo.className = "result-card-title";
  const tituloTxt = document.createElement("span");
  tituloTxt.textContent = r.titulo ?? r.title ?? "Departamento en alquiler";
  titulo.appendChild(tituloTxt);
  if (href) {
    titulo.insertAdjacentHTML(
      "beforeend",
      '<svg width="12" height="12" viewBox="0 0 24 24" fill="none" aria-hidden="true">' +
        '<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5" ' +
        'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    );
  }
  card.appendChild(titulo);

  const meta = document.createElement("div");
  meta.className = "result-card-meta";

  const precio = formatearPrecio(r);
  if (precio) {
    const p = document.createElement("span");
    p.className = "price";
    p.textContent = precio;
    meta.appendChild(p);
  }

  const area = r.area_m2 ?? r.area;
  if (area !== undefined && area !== null && area !== "" && !isNaN(Number(area))) {
    const a = document.createElement("span");
    a.textContent = `${Number(area).toLocaleString("es-PE", { maximumFractionDigits: 1 })} m²`;
    meta.appendChild(a);
  }

  if (r.distrito) {
    const d = document.createElement("span");
    d.textContent = r.distrito;
    meta.appendChild(d);
  }

  if (meta.childNodes.length) card.appendChild(meta);
  return card;
}

function renderTopResultados(top) {
  if (!Array.isArray(top) || top.length === 0) return;
  const wrap = document.createElement("div");
  wrap.className = "result-cards";
  top.slice(0, MAX_CARDS).forEach((r) => {
    if (r && typeof r === "object") wrap.appendChild(crearTarjeta(r));
  });
  if (!wrap.childNodes.length) return;
  chatLog.appendChild(wrap);
  scrollAbajo();
}

/* ================================================================== */
/* Chips de filtros activos                                           */
/* ================================================================== */
const fmtNum = (n) => Number(n).toLocaleString("es-PE", { maximumFractionDigits: 1 });
const hasVal = (v) => v !== undefined && v !== null && v !== "" && !(Array.isArray(v) && v.length === 0);

function rangoTexto(min, max, prefijo, sufijo) {
  const p = prefijo ? prefijo + " " : "";
  const s = sufijo ? " " + sufijo : "";
  if (hasVal(min) && hasVal(max)) return `${p}${fmtNum(min)} – ${fmtNum(max)}${s}`;
  if (hasVal(max)) return `≤ ${p}${fmtNum(max)}${s}`;
  if (hasVal(min)) return `≥ ${p}${fmtNum(min)}${s}`;
  return null;
}

function filtrosAChips(f) {
  if (!f) return [];
  if (Array.isArray(f)) {
    return f.map((x) => (typeof x === "string" ? x : x && (x.label || x.texto))).filter(Boolean);
  }
  if (typeof f !== "object") return [];

  const chips = [];
  const usados = new Set();
  const tomar = (...keys) => {
    keys.forEach((k) => usados.add(k));
    for (const k of keys) if (hasVal(f[k])) return f[k];
    return undefined;
  };

  const avenida = tomar("avenida", "avenida_objetivo");
  if (hasVal(avenida)) chips.push(/^av/i.test(avenida) ? avenida : `Av. ${avenida}`);

  const dist = tomar("distancia", "distancia_max_metros", "dist_max");
  if (hasVal(dist) && Number(dist) > 0) chips.push(`≤ ${fmtNum(dist)} m`);

  let pMin = tomar("precio_min");
  let pMax = tomar("precio_max");
  const precio = tomar("precio", "flag_precio");
  if (Array.isArray(precio)) { pMin = pMin ?? precio[0]; pMax = pMax ?? precio[1]; }
  const chipPrecio = rangoTexto(pMin, pMax, "S/", "");
  if (chipPrecio) chips.push(chipPrecio);

  let aMin = tomar("area_min");
  let aMax = tomar("area_max");
  const area = tomar("area", "flag_area");
  if (Array.isArray(area)) { aMin = aMin ?? area[0]; aMax = aMax ?? area[1]; }
  const chipArea = rangoTexto(aMin, aMax, "", "m²");
  if (chipArea) chips.push(chipArea);

  const distrito = tomar("distrito");
  if (hasVal(distrito)) chips.push(Array.isArray(distrito) ? distrito.join(", ") : String(distrito));

  // Cualquier otra clave con valor (por si el backend agrega filtros nuevos)
  Object.keys(f).forEach((k) => {
    if (!usados.has(k) && hasVal(f[k]) && typeof f[k] !== "object") {
      chips.push(`${k}: ${f[k]}`);
    }
  });

  return chips;
}

function renderChips() {
  const chips = filtrosAChips(activeFilters);
  filtersBar.replaceChildren();
  if (chips.length === 0) {
    filtersBar.hidden = true;
    return;
  }
  chips.forEach((texto) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = texto;
    filtersBar.appendChild(chip);
  });
  filtersBar.hidden = false;
}

/* ================================================================== */
/* Bienvenida                                                         */
/* ================================================================== */
function mostrarBienvenida() {
  addMessage(
    "Hola, bienvenido al Visor de Alquileres de Lima Norte. " +
      "Puedes filtrar por avenida y distancia, precio, área (m²) o distrito. " +
      "Prueba con un ejemplo o escribe tu propia consulta:",
    "bot"
  );
  crearBotonesRapidos(EJEMPLOS.map((t) => ({ label: t, text: t })));
}

/* ================================================================== */
/* Envío de mensajes                                                  */
/* ================================================================== */
async function enviarMensaje(texto) {
  if (isBusy) return;
  texto = (texto || "").trim();
  if (!texto) return;

  setBusy(true);
  quitarBotonesRapidos();
  addMessage(texto, "user");
  const typing = addTypingIndicator();

  try {
    const res = await fetch(API_CHAT, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        [KEY_REQ_MESSAGE]: texto,
        [KEY_REQ_HISTORY]: history,
        [KEY_REQ_FILTERS]: activeFilters,
      }),
    });
    const data = await res.json().catch(() => ({}));

    typing.remove();

    if (!res.ok) {
      addMessage(data.reply || "Ocurrió un error inesperado.", "bot error");
      return;
    }

    const reply = data.reply || "Listo.";
    addMessage(reply, "bot");

    // Memoria corta de la conversación (solo intercambios exitosos)
    pushHistory("user", texto);
    pushHistory("assistant", reply);

    // Filtros activos: el backend es la fuente de verdad
    if ("active_filters" in data) {
      activeFilters = data.active_filters || {};
      renderChips();
    }

    if (data.map_updated) {
      actualizarMapa(data.mapa_url);
    }

    renderTopResultados(data.top_resultados);
    renderSugerencias(data.sugerencias);
  } catch (err) {
    typing.remove();
    addMessage(
      "No pude comunicarme con el servidor. Verifica que app.py esté corriendo.",
      "bot error"
    );
  } finally {
    setBusy(false);
  }
}

/* ================================================================== */
/* Reiniciar                                                          */
/* ================================================================== */
async function reiniciar() {
  if (isBusy) return;
  setBusy(true);

  try {
    const res = await fetch(API_RESET, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);

    history = [];
    activeFilters = {};
    chatLog.replaceChildren();
    renderChips();
    actualizarMapa(MAPA_BASE_URL);
    mostrarBienvenida();
  } catch (err) {
    addMessage(
      "No pude reiniciar la conversación. Verifica que app.py esté corriendo.",
      "bot error"
    );
  } finally {
    setBusy(false);
  }
}

/* ================================================================== */
/* Eventos                                                            */
/* ================================================================== */
chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const texto = chatInput.value.trim();
  if (!texto || isBusy) return;
  chatInput.value = "";
  enviarMensaje(texto);
});

resetBtn.addEventListener("click", reiniciar);

window.addEventListener("DOMContentLoaded", () => {
  renderChips();
  mostrarBienvenida();
});