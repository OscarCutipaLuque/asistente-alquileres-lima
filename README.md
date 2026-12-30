# 🏙️ Asistente de Alquileres Lima Norte

Asistente conversacional que encuentra departamentos en Lima Norte usando lenguaje natural y muestra los resultados en un mapa interactivo.

## ✨ Cómo funciona

Un LLM local (Ollama + Qwen) interpreta filtros de **precio, área, distrito y cercanía a avenidas**. Mediante *function calling*, consulta datos estructurados y genera un mapa con los alquileres encontrados.

**IA aplicada:** recuperación sobre datos estructurados y búsqueda geoespacial. El proyecto no utiliza embeddings ni base vectorial.

## 🧰 Tecnologías

Python · Flask · Ollama · Pandas · GeoPandas · Folium · JavaScript

## 🚀 Ejecutar localmente

Requiere Python, Ollama y los archivos de datos (`.csv` y shapefile) colocados localmente en `data/`. Estos archivos se excluyen del repositorio mediante `.gitignore`.

```bash
pip install -r requirements.txt
ollama pull qwen2.5:7b
ollama serve
```

En otra terminal, ejecuta `python app_v2.py` y abre [localhost:5000](http://localhost:5000).

## 👥 Autores

- **Oscar Cutipa Luque** — [GitHub](https://github.com/OscarCutipaLuque) · [LinkedIn](https://www.linkedin.com/in/oscar-diego-fernando-cutipa-luque/)
- **Cielo Lozada** — [LinkedIn](https://www.linkedin.com/in/cielo-lozada/)
