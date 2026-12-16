"""
Cerebro de Tony: mini IA que corre en la Alienware.

- El modelo vive en Ollama (localhost:11434).
- Este servidor arma la conversación, le da herramientas de archivos al modelo
  y habla con la app del celular (Explorador Tony).
- Los archivos del celular los toca la app; los de la Alienware y el NAS, este servidor.
- Nada se mueve, renombra ni borra sin que Tony diga que sí en el celular.
  Lo borrado va a una papelera (_Papelera_IA en la PC/NAS, la Papelera de la app en el celular).
"""
import asyncio
import contextlib
import datetime as dt
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

AQUI = Path(__file__).resolve().parent
CONFIG = json.loads((AQUI / "config.json").read_text(encoding="utf-8-sig"))
MODELO = CONFIG.get("modelo", "qwen3.5:9b")
OLLAMA = CONFIG.get("ollama", "http://127.0.0.1:11434")
CLAVE = CONFIG.get("clave", "")
CONTEXTO = int(CONFIG.get("contexto", 16384))

# Carpetas de la Alienware y del NAS que la IA puede ver
AREAS: dict[str, dict[str, Path]] = {
    "pc": {k: Path(v) for k, v in CONFIG.get("pc", {}).items()},
    "nas": {k: Path(v) for k, v in CONFIG.get("nas", {}).items()},
}
PAPELERA = "_Papelera_IA"

TIPOS = {
    "Imágenes": "jpg jpeg png gif webp heic heif bmp tif tiff raw dng svg",
    "Videos": "mp4 mov mkv avi webm m4v 3gp wmv flv",
    "Música": "mp3 m4a flac wav ogg opus aac wma alac",
    "Documentos": "pdf doc docx xls xlsx xlsm csv ppt pptx txt rtf odt ods md xml json",
    "Comprimidos": "zip rar 7z tar gz tgz bz2 xz",
    "Apps": "apk xapk apks exe msi",
}
EXT_TIPO = {e: t for t, exts in TIPOS.items() for e in exts.split()}


def tipo_de(nombre: str) -> str:
    ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
    return EXT_TIPO.get(ext, "Otros")


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ───────────────────────── archivos de la PC y el NAS ─────────────────────────

class Error(Exception):
    pass


def raices_txt() -> str:
    partes = []
    for lugar, rs in AREAS.items():
        if rs:
            partes.append(f"{lugar}: " + ", ".join(k or "(raíz)" for k in rs))
    return "; ".join(partes)


def resolver(lugar: str, ruta: str) -> tuple[Path, Path, str]:
    """ruta tipo 'Descargas/fotos/a.jpg' -> (ruta real, raíz, nombre de la raíz). Nunca sale de la raíz."""
    rs = AREAS.get(lugar)
    if not rs:
        raise Error(f"lugar desconocido: {lugar}")
    ruta = (ruta or "").replace("\\", "/").strip().strip("/")
    if len(rs) == 1 and "" in rs:
        nombre, resto = "", ruta
    else:
        nombre, _, resto = ruta.partition("/")
        if nombre not in rs:
            # sin carpeta: aceptar mayúsculas distintas
            hit = [k for k in rs if plano(k) == plano(nombre)]
            if not hit:
                raise Error(f"en {lugar} solo puedo ver estas carpetas: {', '.join(rs)}")
            nombre = hit[0]
    raiz = rs[nombre]
    real = (raiz / resto) if resto else raiz
    if ".." in Path(resto).parts:
        raise Error("ruta no permitida")
    return real, raiz, nombre


def relativa(lugar: str, p: Path, raiz: Path, nombre: str) -> str:
    try:
        r = p.relative_to(raiz).as_posix()
    except ValueError:
        r = p.name
    r = "" if r == "." else r
    return f"{nombre}/{r}".strip("/") if nombre else r


def entrada(p: Path, rel: str) -> dict:
    try:
        st = p.stat()
        return {"r": rel, "d": p.is_dir(), "s": st.st_size, "m": int(st.st_mtime * 1000)}
    except OSError:
        return {"r": rel, "d": False, "s": 0, "m": 0}


def listar_pc(lugar: str, ruta: str, recursivo: bool, limite: int) -> dict:
    rs = AREAS[lugar]
    if not ruta and not (len(rs) == 1 and "" in rs):
        return {"entradas": [{"r": k, "d": True, "s": 0, "m": 0} for k in rs], "cortado": False}
    real, raiz, nombre = resolver(lugar, ruta)
    if not real.exists():
        raise Error(f"no existe: {ruta}")
    if real.is_file():
        return {"entradas": [entrada(real, relativa(lugar, real, raiz, nombre))], "cortado": False}
    out, cortado = [], False
    if recursivo:
        for dp, dns, fns in os.walk(real):
            dns[:] = [d for d in dns if not d.startswith(".") and d != PAPELERA and d != "$RECYCLE.BIN"]
            for n in dns + fns:
                if n.startswith("."):
                    continue
                p = Path(dp) / n
                out.append(entrada(p, relativa(lugar, p, raiz, nombre)))
                if len(out) >= limite:
                    return {"entradas": out, "cortado": True}
    else:
        try:
            hijos = sorted(real.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        except OSError as e:
            raise Error(str(e))
        for p in hijos:
            if p.name.startswith(".") or p.name == PAPELERA:
                continue
            out.append(entrada(p, relativa(lugar, p, raiz, nombre)))
            if len(out) >= limite:
                cortado = True
                break
    return {"entradas": out, "cortado": cortado}


def libre(destino: Path) -> Path:
    if not destino.exists():
        return destino
    base, ext = destino.stem, destino.suffix
    i = 2
    while True:
        c = destino.with_name(f"{base} ({i}){ext}")
        if not c.exists():
            return c
        i += 1


def ejecutar_pc(lugar: str, acciones: list[dict]) -> dict:
    hechos, errores = 0, []
    sello = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    for a in acciones:
        try:
            op = a.get("accion")
            src, raiz, nombre = resolver(lugar, a.get("ruta", ""))
            if op == "crear_carpeta":
                src.mkdir(parents=True, exist_ok=True)
            elif src == raiz:
                raise Error("no puedo cambiar una carpeta principal")
            elif not src.exists():
                raise Error("ya no existe")
            elif op == "renombrar":
                nuevo = str(a.get("destino", "")).replace("\\", "/").split("/")[-1].strip()
                if not nuevo:
                    raise Error("falta el nombre nuevo")
                src.rename(libre(src.with_name(nuevo)))
            elif op == "mover":
                dst, _, _ = resolver(lugar, a.get("destino", ""))
                if dst.is_dir() or str(a.get("destino", "")).endswith("/") or not Path(dst.name).suffix:
                    dst.mkdir(parents=True, exist_ok=True)
                    dst = dst / src.name
                else:
                    dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(libre(dst)))
            elif op == "borrar":
                dst = raiz / PAPELERA / sello / src.relative_to(raiz)
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(libre(dst)))
            else:
                raise Error(f"acción desconocida: {op}")
            hechos += 1
        except Exception as e:  # noqa: BLE001
            errores.append(f"{a.get('ruta')}: {e}")
    return {"hechos": hechos, "errores": errores[:20], "total_errores": len(errores)}


# ───────────────────────── sesiones con el celular ─────────────────────────

class Sesion:
    def __init__(self, sid: str):
        self.id = sid
        self.historial: list[dict] = []
        self.salida: asyncio.Queue = asyncio.Queue()
        self.esperando: dict[str, asyncio.Future] = {}
        self.tarea: asyncio.Task | None = None
        self.visto = time.time()

    async def pedir(self, evento: dict, espera: float = 600) -> dict:
        """Manda algo al celular (herramienta o confirmación) y espera su respuesta."""
        eid = uuid.uuid4().hex[:10]
        fut = asyncio.get_running_loop().create_future()
        self.esperando[eid] = fut
        await self.salida.put({**evento, "id": eid})
        try:
            return await asyncio.wait_for(fut, espera)
        finally:
            self.esperando.pop(eid, None)


SESIONES: dict[str, Sesion] = {}


async def en_celular(s: Sesion, accion: str, **args) -> dict:
    r = await s.pedir({"tipo": "celular", "accion": accion, "args": args})
    if r.get("error"):
        raise Error(r["error"])
    return r


async def listar(s: Sesion, lugar: str, ruta: str, recursivo=False, limite=300) -> dict:
    if lugar == "celular":
        return await en_celular(s, "listar", ruta=ruta, recursivo=recursivo, limite=limite)
    return await asyncio.to_thread(listar_pc, lugar, ruta, recursivo, limite)


# ───────────────────────── herramientas del modelo ─────────────────────────

LUGAR = {"type": "string", "enum": ["celular", "pc", "nas"],
         "description": "celular = el teléfono de Tony; pc = su laptop Alienware; nas = su NAS"}

HERRAMIENTAS = [
    {"type": "function", "function": {
        "name": "listar", "description": "Ve qué hay dentro de una carpeta (sin entrar a subcarpetas).",
        "parameters": {"type": "object", "properties": {
            "lugar": LUGAR, "ruta": {"type": "string", "description": "carpeta, p. ej. 'Download' o 'DCIM/Camera'. Vacío = inicio."}},
            "required": ["lugar"]}}},
    {"type": "function", "function": {
        "name": "buscar", "description": "Busca archivos por nombre, tipo, fecha o tamaño, entrando a todas las subcarpetas.",
        "parameters": {"type": "object", "properties": {
            "lugar": LUGAR,
            "texto": {"type": "string", "description": "parte del nombre (no distingue mayúsculas ni acentos)"},
            "tipo": {"type": "string", "description": "Imágenes, Videos, Música, Documentos, Comprimidos, Apps, Otros, o una extensión como pdf"},
            "ruta": {"type": "string", "description": "dónde buscar; vacío = en todo el lugar"},
            "dias": {"type": "integer", "description": "solo modificados en los últimos N días"},
            "min_mb": {"type": "number", "description": "solo archivos de al menos este tamaño en MB"},
            "limite": {"type": "integer", "description": "cuántos resultados regresar (máx 100)"}},
            "required": ["lugar"]}}},
    {"type": "function", "function": {
        "name": "resumen", "description": "Cuenta los archivos de una carpeta (con subcarpetas) por tipo, año y tamaño, y dice los más pesados.",
        "parameters": {"type": "object", "properties": {"lugar": LUGAR, "ruta": {"type": "string"}}, "required": ["lugar"]}}},
    {"type": "function", "function": {
        "name": "organizar",
        "description": "Ordena los archivos sueltos de una carpeta metiéndolos en subcarpetas por tipo, mes, año o extensión. Tony confirma en su celular antes de que se mueva algo.",
        "parameters": {"type": "object", "properties": {
            "lugar": LUGAR, "ruta": {"type": "string"},
            "criterio": {"type": "string", "enum": ["tipo", "mes", "año", "extension"]},
            "solo_tipo": {"type": "string", "description": "opcional: solo mover archivos de este tipo (p. ej. Imágenes) o extensión"}},
            "required": ["lugar", "ruta", "criterio"]}}},
    {"type": "function", "function": {
        "name": "cambiar",
        "description": "Mueve, renombra, crea carpetas o borra (a la papelera). Usa rutas que viste con listar o buscar. Tony confirma en su celular antes de que se haga.",
        "parameters": {"type": "object", "properties": {
            "lugar": LUGAR,
            "motivo": {"type": "string", "description": "en pocas palabras, qué se va a hacer"},
            "acciones": {"type": "array", "items": {"type": "object", "properties": {
                "accion": {"type": "string", "enum": ["mover", "renombrar", "crear_carpeta", "borrar"]},
                "ruta": {"type": "string", "description": "archivo o carpeta"},
                "destino": {"type": "string", "description": "mover: carpeta destino; renombrar: nombre nuevo"}},
                "required": ["accion", "ruta"]}}},
            "required": ["lugar", "motivo", "acciones"]}}},
]


def plano(t: str) -> str:
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFD", t.lower()) if unicodedata.category(c) != "Mn")


def mb(n: int) -> str:
    return f"{n / 1_048_576:.1f} MB" if n < 1_073_741_824 else f"{n / 1_073_741_824:.2f} GB"


def fecha(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d") if ms else "?"


async def h_listar(s, lugar, ruta="", **_):
    r = await listar(s, lugar, ruta, False, 200)
    items = [f"{'[carpeta] ' if e['d'] else ''}{e['r']}" + ("" if e["d"] else f"  ({mb(e['s'])}, {fecha(e['m'])})") for e in r["entradas"]]
    return {"lugar": lugar, "ruta": ruta, "cantidad": len(items), "cortado": r.get("cortado", False), "contenido": items}


def filtrar(entradas, texto="", tipo="", dias=0, min_mb=0):
    t = plano(texto or "")
    tipo = (tipo or "").strip()
    limite_m = (time.time() - float(dias) * 86400) * 1000 if dias else 0
    for e in entradas:
        if e["d"]:
            continue
        nombre = e["r"].rsplit("/", 1)[-1]
        if t and t not in plano(nombre):
            continue
        if tipo:
            ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
            if plano(tipo) not in (plano(tipo_de(nombre)), ext):
                continue
        if limite_m and e["m"] < limite_m:
            continue
        if min_mb and e["s"] < float(min_mb) * 1_048_576:
            continue
        yield e


async def todo(s, lugar, ruta):
    """Lista recursiva; si el lugar tiene varias carpetas principales y no hay ruta, las recorre todas."""
    if lugar != "celular" and not ruta and not (len(AREAS[lugar]) == 1 and "" in AREAS[lugar]):
        ents, cortado = [], False
        for k in AREAS[lugar]:
            r = await listar(s, lugar, k, True, 40000)
            ents += r["entradas"]
            cortado |= r.get("cortado", False)
        return ents, cortado
    r = await listar(s, lugar, ruta, True, 40000)
    return r["entradas"], r.get("cortado", False)


async def h_buscar(s, lugar, texto="", tipo="", ruta="", dias=0, min_mb=0, limite=40, **_):
    ents, cortado = await todo(s, lugar, ruta)
    hits = sorted(filtrar(ents, texto, tipo, dias, min_mb), key=lambda e: -e["m"])
    limite = max(1, min(int(limite or 40), 100))
    return {"encontrados": len(hits), "revisados": len(ents), "cortado": cortado,
            "resultados": [f"{e['r']}  ({mb(e['s'])}, {fecha(e['m'])})" for e in hits[:limite]]}


async def h_resumen(s, lugar, ruta="", **_):
    ents, cortado = await todo(s, lugar, ruta)
    archivos = [e for e in ents if not e["d"]]
    por_tipo: dict[str, list] = {}
    por_ano: dict[str, int] = {}
    for e in archivos:
        t = tipo_de(e["r"])
        c = por_tipo.setdefault(t, [0, 0])
        c[0] += 1
        c[1] += e["s"]
        a = fecha(e["m"])[:4]
        por_ano[a] = por_ano.get(a, 0) + 1
    grandes = sorted(archivos, key=lambda e: -e["s"])[:8]
    return {"archivos": len(archivos), "carpetas": len(ents) - len(archivos), "cortado": cortado,
            "total": mb(sum(e["s"] for e in archivos)),
            "por_tipo": {t: f"{n} ({mb(b)})" for t, (n, b) in sorted(por_tipo.items(), key=lambda x: -x[1][1])},
            "por_año": dict(sorted(por_ano.items())),
            "mas_pesados": [f"{e['r']} ({mb(e['s'])})" for e in grandes]}


async def confirmar(s, lugar, motivo, acciones):
    if not acciones:
        return {"resultado": "no había nada que cambiar"}
    if len(acciones) > 5000:
        return {"error": "son demasiados cambios de una vez (más de 5000); divide el trabajo"}
    r = await s.pedir({"tipo": "confirmar", "lugar": lugar, "resumen": motivo, "acciones": acciones}, espera=1800)
    if not r.get("ok"):
        return {"resultado": "cancelado", "nota": "Tony tocó 'No' en su celular. No se cambió nada. Dile en una frase que lo dejaste como estaba."}
    if lugar == "celular":
        res = r.get("resultado") or {}
    else:
        res = await asyncio.to_thread(ejecutar_pc, lugar, acciones)
    log("cambios", lugar, motivo, res)
    return {"resultado": "hecho", "nota": "Tony aprobó y ya se hizo. Dile en una frase qué quedó hecho.", **res}


async def h_organizar(s, lugar, ruta, criterio, solo_tipo="", **_):
    r = await listar(s, lugar, ruta, False, 20000)
    base = (ruta or "").strip("/")
    grupos: dict[str, int] = {}
    acciones = []
    for e in r["entradas"]:
        if e["d"]:
            continue
        nombre = e["r"].rsplit("/", 1)[-1]
        ext = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
        if solo_tipo and plano(solo_tipo) not in (plano(tipo_de(nombre)), ext):
            continue
        if criterio == "tipo":
            g = tipo_de(nombre)
        elif criterio == "mes":
            g = fecha(e["m"])[:7]
        elif criterio == "año":
            g = fecha(e["m"])[:4]
        else:
            g = ext.upper() or "SIN_EXTENSION"
        grupos[g] = grupos.get(g, 0) + 1
        acciones.append({"accion": "mover", "ruta": e["r"], "destino": f"{base}/{g}/".lstrip("/")})
    detalle = ", ".join(f"{g} ({n})" for g, n in sorted(grupos.items()))
    motivo = f"Mover {len(acciones)} archivos de {base or 'inicio'} a {len(grupos)} carpetas: {detalle}"
    return await confirmar(s, lugar, motivo, acciones)


async def h_cambiar(s, lugar, motivo="", acciones=None, **_):
    acciones = [a for a in (acciones or []) if isinstance(a, dict) and a.get("ruta")]
    return await confirmar(s, lugar, motivo or "cambios", acciones)


MANEJADORES = {"listar": h_listar, "buscar": h_buscar, "resumen": h_resumen, "organizar": h_organizar, "cambiar": h_cambiar}


def sistema() -> str:
    hoy = dt.date.today().isoformat()
    return f"""Eres el Cerebro de Tony, una mini IA que le ayuda a encontrar, ordenar y clasificar sus archivos.
Le hablas directamente a Tony, de tú, en español de México, con frases cortas y amables. Hoy es {hoy}.
Escribe texto simple, sin markdown (nada de asteriscos, # ni tablas).

Lugares que puedes usar:
- celular: su Samsung Galaxy. Rutas desde el almacenamiento interno, p. ej. "DCIM/Camera" (fotos de la cámara), "Pictures/Screenshots" (capturas), "Download" (descargas), "Documents", "Music", "Movies". WhatsApp guarda en "Android/media/com.whatsapp/WhatsApp/Media".
- pc: su laptop Alienware. Carpetas: {', '.join(AREAS['pc']) or 'ninguna'}.
- nas: su NAS. {'Carpetas: ' + ', '.join(AREAS['nas']) if AREAS['nas'] else 'no disponible'}.
Si Tony no dice el lugar, asume el celular.

Reglas:
- Usa siempre las herramientas para ver los archivos; nunca inventes nombres ni rutas.
- Para mover, renombrar, crear carpetas o borrar usa "organizar" o "cambiar". Esas herramientas ya le enseñan la lista a Tony en su celular y esperan su sí.
- Si Tony te pide borrar, mover, renombrar u ordenar algo, primero ubica los archivos y luego llama de inmediato a "cambiar" u "organizar". Nunca le preguntes en texto "¿quieres que lo borre?" o algo así: la herramienta ya se lo pregunta.
- Borrar manda a una papelera; se puede recuperar.
- Cuando termines, dile en una o dos frases qué encontraste o qué se hizo. Si hay muchos resultados, menciona los más importantes y cuántos son en total."""


async def llamar_modelo(mensajes):
    cuerpo = {"model": MODELO, "messages": mensajes, "tools": HERRAMIENTAS, "stream": False, "think": False,
              "keep_alive": "30m", "options": {"num_ctx": CONTEXTO, "temperature": 0.3}}
    async with httpx.AsyncClient(timeout=300) as c:
        r = await c.post(f"{OLLAMA}/api/chat", json=cuerpo)
        if r.status_code == 400 and "think" in r.text:
            cuerpo.pop("think")
            r = await c.post(f"{OLLAMA}/api/chat", json=cuerpo)
        r.raise_for_status()
        return r.json()["message"]


def cortar(o, n=7000) -> str:
    t = json.dumps(o, ensure_ascii=False)
    return t if len(t) <= n else t[:n] + '…"(recortado)'


async def turno(s: Sesion, texto: str):
    s.historial.append({"role": "user", "content": texto})
    s.historial = s.historial[-24:]
    while s.historial and s.historial[0]["role"] != "user":
        s.historial.pop(0)
    usadas: set[str] = set()
    empujado = False
    try:
        for _ in range(10):
            msg = await llamar_modelo([{"role": "system", "content": sistema()}] + s.historial)
            llamadas = msg.get("tool_calls") or []
            if (not llamadas and not empujado and quiere_cambiar(texto) and usadas & {"listar", "buscar"}
                    and not usadas & {"cambiar", "organizar"}):
                # el modelo chico a veces pregunta en texto en vez de usar la herramienta: un empujón
                empujado = True
                msg = await llamar_modelo([{"role": "system", "content": sistema()}] + s.historial + [{"role": "system", "content":
                    "Tony ya te pidió ese cambio. No preguntes en texto: llama ahora a 'cambiar' u 'organizar' con las rutas que encontraste. "
                    "Si no encontraste nada que coincida, dilo en una frase."}])
                llamadas = msg.get("tool_calls") or []
            s.historial.append({"role": "assistant", "content": msg.get("content", ""), **({"tool_calls": llamadas} if llamadas else {})})
            if not llamadas:
                await s.salida.put({"tipo": "respuesta", "texto": (msg.get("content") or "").strip() or "Listo."})
                return
            for ll in llamadas:
                f = ll.get("function", {})
                nombre, args = f.get("name"), f.get("arguments") or {}
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                log(s.id, "herramienta", nombre, cortar(args, 300))
                usadas.add(nombre)
                await s.salida.put({"tipo": "estado", "texto": ESTADOS.get(nombre, "Trabajando…")})
                try:
                    if nombre not in MANEJADORES:
                        raise Error(f"no existe la herramienta {nombre}")
                    res = await MANEJADORES[nombre](s, **args)
                except asyncio.TimeoutError:
                    res = {"error": "el celular no respondió a tiempo"}
                except (Error, OSError, TypeError) as e:
                    res = {"error": str(e)}
                if nombre in ("listar", "buscar") and quiere_cambiar(texto) and isinstance(res, dict) and not res.get("error"):
                    res["siguiente_paso"] = ("Tony ya pidió el cambio: llama ahora a 'cambiar' (u 'organizar') con estas rutas. "
                                             "La app le enseña la lista y él confirma ahí; no le preguntes en texto.")
                s.historial.append({"role": "tool", "tool_name": nombre, "content": cortar(res)})
        await s.salida.put({"tipo": "respuesta", "texto": "Me enredé con tantos pasos, Tony. ¿Me lo pides de otra forma?"})
    except asyncio.CancelledError:
        raise
    except httpx.HTTPError as e:
        await s.salida.put({"tipo": "error", "texto": f"No pude hablar con el modelo (Ollama): {e}"})
    except Exception as e:  # noqa: BLE001
        log("error", repr(e))
        await s.salida.put({"tipo": "error", "texto": f"Algo falló: {e}"})


VERBOS_CAMBIO = ("borra", "elimina", "quita", "mueve", "mover", "pasa ", "renombra", "cambia el nombre", "ordena", "organiza",
                 "acomoda", "clasifica", "manda a la papelera", "tira")


def quiere_cambiar(texto: str) -> bool:
    t = plano(texto)
    return any(v in t for v in VERBOS_CAMBIO)


ESTADOS = {"listar": "Viendo la carpeta…", "buscar": "Buscando…", "resumen": "Contando archivos…",
           "organizar": "Preparando cómo ordenar…", "cambiar": "Preparando los cambios…"}


# ───────────────────────── HTTP ─────────────────────────

def de_confianza(ip: str) -> bool:
    """Solo la misma laptop o equipos de Tailscale (100.64.0.0/10)."""
    import ipaddress
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return a.is_loopback or a in ipaddress.ip_network("100.64.0.0/10") or a in ipaddress.ip_network("fd7a:115c:a1e0::/48")


def autorizado(req: Request) -> bool:
    if not de_confianza(req.client.host if req.client else ""):
        return False
    return not CLAVE or req.headers.get("x-clave") == CLAVE


async def siguiente(s: Sesion) -> JSONResponse:
    """Regresa el próximo evento que no sea solo de estado (los de estado se juntan)."""
    estados = []
    while True:
        try:
            ev = await asyncio.wait_for(s.salida.get(), 280)
        except asyncio.TimeoutError:
            return JSONResponse({"tipo": "espera", "estados": estados})
        if ev["tipo"] == "estado":
            estados.append(ev["texto"])
            continue
        ev["estados"] = estados
        return JSONResponse(ev)


async def leer(req: Request):
    if not autorizado(req):
        return None, JSONResponse({"tipo": "error", "texto": "Clave incorrecta"}, status_code=401)
    try:
        return await req.json(), None
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"tipo": "error", "texto": "petición mal formada"}, status_code=400)


async def r_chat(req: Request):
    d, err = await leer(req)
    if err:
        return err
    sid = str(d.get("sesion") or uuid.uuid4().hex)
    s = SESIONES.get(sid) or SESIONES.setdefault(sid, Sesion(sid))
    s.visto = time.time()
    if s.tarea and not s.tarea.done():
        s.tarea.cancel()
        for f in s.esperando.values():
            f.cancel()
    while not s.salida.empty():
        s.salida.get_nowait()
    texto = str(d.get("mensaje", "")).strip()
    if not texto:
        return JSONResponse({"tipo": "error", "texto": "mensaje vacío"}, status_code=400)
    log(sid, "Tony:", texto[:200])
    s.tarea = asyncio.create_task(turno(s, texto))
    return await siguiente(s)


async def r_responder(req: Request):
    """El celular responde a una herramienta (/continuar) o a una confirmación (/confirmar)."""
    d, err = await leer(req)
    if err:
        return err
    s = SESIONES.get(str(d.get("sesion")))
    if not s:
        return JSONResponse({"tipo": "error", "texto": "La conversación ya no existe; escribe de nuevo."}, status_code=404)
    s.visto = time.time()
    fut = s.esperando.get(str(d.get("id")))
    if fut and not fut.done():
        if req.url.path.endswith("confirmar"):
            fut.set_result({"ok": bool(d.get("ok")), "resultado": d.get("resultado")})
        else:
            fut.set_result(d.get("resultado") or {})
    return await siguiente(s)


async def r_esperar(req: Request):
    d, err = await leer(req)
    if err:
        return err
    s = SESIONES.get(str(d.get("sesion")))
    if not s:
        return JSONResponse({"tipo": "error", "texto": "La conversación ya no existe."}, status_code=404)
    return await siguiente(s)


async def r_olvidar(req: Request):
    d, err = await leer(req)
    if err:
        return err
    s = SESIONES.pop(str(d.get("sesion")), None)
    if s and s.tarea:
        s.tarea.cancel()
    return JSONResponse({"ok": True})


async def r_salud(req: Request):
    if not autorizado(req):
        return JSONResponse({"ok": False, "texto": "Clave incorrecta"}, status_code=401)
    ok_modelo = False
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            tags = (await c.get(f"{OLLAMA}/api/tags")).json()
            ok_modelo = any(m.get("name", "").startswith(MODELO) for m in tags.get("models", []))
    except Exception:  # noqa: BLE001
        pass
    return JSONResponse({"ok": True, "modelo": MODELO, "modelo_listo": ok_modelo, "lugares": raices_txt()})


async def limpiar():
    while True:
        await asyncio.sleep(600)
        for sid, s in list(SESIONES.items()):
            if time.time() - s.visto > 6 * 3600:
                SESIONES.pop(sid, None)


@contextlib.asynccontextmanager
async def vida(_app):
    t = asyncio.create_task(limpiar())
    yield
    t.cancel()


app = Starlette(routes=[
    Route("/salud", r_salud, methods=["GET"]),
    Route("/chat", r_chat, methods=["POST"]),
    Route("/continuar", r_responder, methods=["POST"]),
    Route("/confirmar", r_responder, methods=["POST"]),
    Route("/esperar", r_esperar, methods=["POST"]),
    Route("/olvidar", r_olvidar, methods=["POST"]),
], lifespan=vida)

if __name__ == "__main__":
    if sys.stdout is None or "--log" in sys.argv:
        # con pythonw (arranque automático) no hay consola: todo va a cerebro.log
        sys.stdout = sys.stderr = open(AQUI / "cerebro.log", "a", encoding="utf-8", buffering=1)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    log("Cerebro de Tony con", MODELO, "·", raices_txt())
    uvicorn.run(app, host=CONFIG.get("host", "127.0.0.1"), port=int(CONFIG.get("puerto", 8765)), log_level="warning")
