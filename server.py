"""
Servidor MCP: Claude -> este servidor (Render) -> API Mart (imágenes) -> Claude
Bloom Universo Digital

API Mart trabaja por "tareas":
  1) se pide la imagen y API Mart devuelve un task_id
  2) se consulta la tarea hasta que esté lista
  3) se descarga la imagen y se le entrega a Claude
"""
import asyncio
import base64
import mimetypes
import os
import time
from pathlib import Path

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import PlainTextResponse

# ---------- Configuración (todo viene de variables de entorno) ----------
APIMART_KEY = os.getenv("APIMART_API_KEY", "").strip()
MODELO = os.getenv("APIMART_IMAGE_MODEL", "gpt-image-2").strip()
RESOLUCION = os.getenv("APIMART_RESOLUTION", "1k").strip()       # 1k, 2k o 4k
ESPERA_MAXIMA = int(os.getenv("APIMART_MAX_WAIT", "110"))          # segundos
CLAVE_SECRETA = os.getenv("MCP_SECRET", "").strip()               # protege tu URL
DOMINIO_RENDER = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")        # Render lo pone solo

BASE_URL = "https://api.apimart.ai/v1"

# Si hay MCP_SECRET, la URL será /mcp/<tu-clave>; si no, /mcp
RUTA_MCP = f"/mcp/{CLAVE_SECRETA}" if CLAVE_SECRETA else "/mcp"

# Hosts permitidos: el dominio de Render se detecta automáticamente
HOSTS = ["127.0.0.1:*", "localhost:*"]
if DOMINIO_RENDER:
    HOSTS += [DOMINIO_RENDER, f"{DOMINIO_RENDER}:*"]

# Formatos disponibles (API Mart acepta la proporción directamente)
FORMATOS = {"1:1", "2:3", "3:2", "4:5", "9:16", "16:9"}

# Imágenes de referencia subidas al repo (para editar_imagen).
# Se buscan en la carpeta /referencias y también sueltas junto a server.py.
CARPETAS_REFERENCIAS = [Path(__file__).parent / "referencias", Path(__file__).parent]
EXTENSIONES_IMAGEN = {".jpg", ".jpeg", ".png", ".webp"}


def _imagenes_disponibles():
    vistos = {}
    for carpeta in CARPETAS_REFERENCIAS:
        if carpeta.exists():
            for p in carpeta.iterdir():
                if p.is_file() and p.suffix.lower() in EXTENSIONES_IMAGEN and p.name not in vistos:
                    vistos[p.name] = p
    return vistos

mcp = FastMCP(
    "generador-de-imagenes",
    instructions=(
        "Usa generar_imagen cuando el usuario pida crear una imagen. "
        "Usa editar_imagen cuando quiera modificar una imagen existente "
        "(traducir su texto, cambiar un rostro) dejando todo lo demás igual. "
        "listar_referencias muestra las imágenes disponibles para editar. "
        "Si generar_imagen responde que la imagen sigue en proceso, espera unos "
        "segundos y llama a consultar_imagen con el task_id que te dio."
    ),
    streamable_http_path=RUTA_MCP,
    stateless_http=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=HOSTS,
    ),
)


def _encabezados():
    if not APIMART_KEY:
        raise ValueError("Falta la variable APIMART_API_KEY en Render.")
    return {"Authorization": f"Bearer {APIMART_KEY}", "Content-Type": "application/json"}


def _error_de(respuesta_json):
    err = (respuesta_json or {}).get("error") or {}
    if isinstance(err, dict):
        return err.get("message") or str(respuesta_json)
    return str(err) or str(respuesta_json)


async def _esperar_y_descargar(http, task_id, espera_maxima, con_url=False):
    """Consulta la tarea hasta que termine. Devuelve Image o un texto de 'sigue en proceso'."""
    limite = time.monotonic() + espera_maxima
    pausa = 3
    while True:
        r = await http.get(f"{BASE_URL}/tasks/{task_id}", headers=_encabezados())
        j = r.json()
        if r.status_code != 200:
            raise ValueError(f"API Mart respondió con error al consultar la tarea: {_error_de(j)}")
        datos = j.get("data") or {}
        estado = datos.get("status")

        if estado == "completed":
            url = datos["result"]["images"][0]["url"][0]
            img = await http.get(url)
            img.raise_for_status()
            formato = "jpeg" if url.lower().endswith((".jpg", ".jpeg")) else (
                "webp" if url.lower().endswith(".webp") else "png")
            imagen = Image(data=img.content, format=formato)
            if con_url:
                return [imagen, f"URL de la imagen (descargable): {url}"]
            return imagen

        if estado == "failed":
            raise ValueError(f"API Mart no pudo crear la imagen: {_error_de(j)}")

        if time.monotonic() > limite:
            return (
                f"La imagen sigue en proceso en API Mart (estado: {estado}). "
                f"task_id: {task_id}. Espera unos segundos y llama a "
                f"consultar_imagen con ese task_id."
            )
        await asyncio.sleep(pausa)
        pausa = min(pausa + 1, 6)


# Página de comprobación: abre https://TU-APP.onrender.com/ en el navegador
@mcp.custom_route("/", methods=["GET"])
async def estado(request):
    return PlainTextResponse("Servidor activo (API Mart). Conecta Claude a la URL /mcp/TU_MCP_SECRET")


@mcp.tool()
async def generar_imagen(prompt: str, formato: str = "1:1"):
    """Genera una imagen con API Mart a partir de una descripción.

    prompt: descripción detallada de la imagen.
    formato: "1:1" (cuadrado), "2:3" (vertical), "3:2" (horizontal), "4:5",
             "9:16" (historia/reel) o "16:9" (panorámico).
    """
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("El prompt está vacío.")
    if len(prompt) > 4000:
        raise ValueError("El prompt supera 4,000 caracteres. Acórtalo.")

    formato = (formato or "1:1").strip()
    if formato not in FORMATOS:
        formato = "1:1"

    cuerpo = {
        "model": MODELO,
        "prompt": prompt,
        "n": 1,
        "size": formato,
        "resolution": RESOLUCION,
    }
    async with httpx.AsyncClient(timeout=60) as http:
        r = await http.post(f"{BASE_URL}/images/generations", headers=_encabezados(), json=cuerpo)
        j = r.json()
        if r.status_code != 200 or not j.get("data"):
            raise ValueError(f"API Mart rechazó la solicitud: {_error_de(j)}")
        datos = j["data"]
        task_id = (datos[0] if isinstance(datos, list) else datos).get("task_id")
        if not task_id:
            raise ValueError(f"API Mart no devolvió task_id: {j}")
        return await _esperar_y_descargar(http, task_id, ESPERA_MAXIMA)


@mcp.tool()
async def consultar_imagen(task_id: str):
    """Recupera una imagen que generar_imagen dejó en proceso.

    task_id: el identificador que devolvió generar_imagen (empieza con "task_").
    """
    task_id = (task_id or "").strip()
    if not task_id:
        raise ValueError("Falta el task_id.")
    async with httpx.AsyncClient(timeout=60) as http:
        return await _esperar_y_descargar(http, task_id, ESPERA_MAXIMA, con_url=True)


async def _referencia_a_data_uri(http, referencia):
    """Convierte un archivo de /referencias o una URL pública en data URI (base64)."""
    if referencia.startswith(("http://", "https://")):
        r = await http.get(referencia, follow_redirects=True)
        r.raise_for_status()
        tipo = (r.headers.get("content-type") or "image/png").split(";")[0]
        datos = r.content
    else:
        imagenes = _imagenes_disponibles()
        ruta = imagenes.get(Path(referencia).name)
        if ruta is None:
            disponibles = ", ".join(sorted(imagenes)) or "(ninguna)"
            raise ValueError(f"No encontré la referencia '{referencia}'. Disponibles: {disponibles}")
        tipo = mimetypes.guess_type(ruta.name)[0] or "image/png"
        datos = ruta.read_bytes()
    return f"data:{tipo};base64,{base64.b64encode(datos).decode()}"


@mcp.tool()
async def listar_referencias():
    """Lista las imágenes de referencia que hay en el servidor."""
    nombres = sorted(_imagenes_disponibles())
    return "Referencias disponibles: " + (", ".join(nombres) if nombres else "(vacía)")


@mcp.tool()
async def editar_imagen(prompt: str, referencia: str, formato: str = "1:1"):
    """Edita una imagen existente con API Mart (imagen a imagen).

    prompt: qué cambiar (ej. traducir el texto, cambiar el rostro) y qué dejar igual.
    referencia: nombre de un archivo de la carpeta /referencias del servidor
                (ej. "ref01.jpg") o una URL pública de la imagen.
    formato: "1:1", "2:3", "3:2", "4:5", "9:16" o "16:9".
    Devuelve la imagen y su URL de descarga.
    """
    prompt = (prompt or "").strip()
    referencia = (referencia or "").strip()
    if not prompt:
        raise ValueError("El prompt está vacío.")
    if len(prompt) > 4000:
        raise ValueError("El prompt supera 4,000 caracteres. Acórtalo.")
    if not referencia:
        raise ValueError("Falta la imagen de referencia.")
    formato = (formato or "1:1").strip()
    if formato not in FORMATOS:
        formato = "1:1"

    async with httpx.AsyncClient(timeout=90) as http:
        data_uri = await _referencia_a_data_uri(http, referencia)
        cuerpo = {
            "model": MODELO,
            "prompt": prompt,
            "n": 1,
            "size": formato,
            "resolution": RESOLUCION,
            "image_urls": [data_uri],
        }
        r = await http.post(f"{BASE_URL}/images/generations", headers=_encabezados(), json=cuerpo)
        j = r.json()
        if r.status_code != 200 or not j.get("data"):
            raise ValueError(f"API Mart rechazó la solicitud: {_error_de(j)}")
        datos = j["data"]
        task_id = (datos[0] if isinstance(datos, list) else datos).get("task_id")
        if not task_id:
            raise ValueError(f"API Mart no devolvió task_id: {j}")
        return await _esperar_y_descargar(http, task_id, ESPERA_MAXIMA, con_url=True)


# LA PARTE CRÍTICA: la app de FastMCP es la aplicación raíz de Uvicorn
app = mcp.streamable_http_app()

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
