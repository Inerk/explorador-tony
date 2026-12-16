package com.tony.explorador

import android.content.Context
import android.media.MediaScannerConnection
import android.os.Environment
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.WindowInsetsSides
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.only
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.itemsIndexed
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.Send
import androidx.compose.material.icons.filled.AddComment
import androidx.compose.material.icons.filled.ArrowBack
import androidx.compose.material.icons.filled.AutoAwesome
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID

/** Abre el Asistente (la mini IA de la Alienware) desde cualquier lado. */
object AsistenteUi { var open by mutableStateOf(false) }

/** Conexión con el Cerebro de Tony que corre en la Alienware (por Tailscale). */
object Cerebro {
    private fun prefs(c: Context) = c.getSharedPreferences("cerebro", Context.MODE_PRIVATE)
    fun url(c: Context) = prefs(c).getString("url", "https://tony-aly.tailc36e88.ts.net:8765")!!
    fun clave(c: Context) = prefs(c).getString("clave", "").orEmpty()
    fun save(c: Context, url: String, clave: String) {
        prefs(c).edit().putString("url", url.trim().trimEnd('/')).putString("clave", clave.trim()).apply()
    }

    fun call(c: Context, method: String, path: String, body: JSONObject? = null): JSONObject {
        val conn = URL(url(c) + path).openConnection() as HttpURLConnection
        conn.requestMethod = method
        conn.connectTimeout = 8000
        conn.readTimeout = 330_000 // el modelo puede tardar en pensar
        conn.setRequestProperty("X-Clave", clave(c))
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        if (body != null) { conn.doOutput = true; conn.outputStream.use { it.write(body.toString().toByteArray()) } }
        val code = try { conn.responseCode } catch (e: Exception) {
            conn.disconnect()
            throw Exception("No encuentro la Alienware. ¿Está prendida y con Tailscale?")
        }
        val text = (if (code < 400) conn.inputStream else conn.errorStream)?.bufferedReader()?.use { it.readText() }.orEmpty()
        conn.disconnect()
        val json = runCatching { JSONObject(text) }.getOrNull()
        if (code == 401) throw Exception("La clave no es correcta (revisa el engrane)")
        if (code >= 400) throw Exception(json?.optString("texto")?.ifBlank { null } ?: "La Alienware respondió $code")
        return json ?: throw Exception("Respuesta rara de la Alienware")
    }
}

/** Lo que el Cerebro le pide al celular: ver carpetas y hacer los cambios que Tony aprobó. */
object CelularArchivos {
    private val root: File get() = Environment.getExternalStorageDirectory()
    private val rootPath: String get() = root.canonicalPath

    private fun resolve(rel: String): File {
        val f = File(root, rel.replace('\\', '/').trim().trim('/')).canonicalFile
        if (f.path != rootPath && !f.path.startsWith("$rootPath/")) throw Exception("ruta fuera del celular: $rel")
        return f
    }

    private fun rel(f: File) = f.path.removePrefix(rootPath).trimStart('/')

    private fun skip(f: File) = f.name.startsWith(".") ||
        (f.parentFile?.path == "$rootPath/Android" && (f.name == "data" || f.name == "obb"))

    private fun entrada(f: File) = JSONObject().put("r", rel(f)).put("d", f.isDirectory).put("s", if (f.isFile) f.length() else 0L).put("m", f.lastModified())

    fun listar(ruta: String, recursivo: Boolean, limite: Int): JSONObject {
        val base = resolve(ruta)
        if (!base.exists()) throw Exception("no existe en el celular: $ruta")
        val out = JSONArray()
        var cortado = false
        if (base.isFile) return JSONObject().put("entradas", out.put(entrada(base))).put("cortado", false)
        val pendientes = ArrayDeque<File>().apply { add(base) }
        while (pendientes.isNotEmpty()) {
            val dir = pendientes.removeFirst()
            val hijos = dir.listFiles()?.sortedWith(compareBy({ !it.isDirectory }, { it.name.lowercase() })) ?: continue
            for (h in hijos) {
                if (skip(h)) continue
                out.put(entrada(h))
                if (out.length() >= limite) { cortado = true; break }
                if (recursivo && h.isDirectory) pendientes.add(h)
            }
            if (cortado || !recursivo) break
        }
        return JSONObject().put("entradas", out).put("cortado", cortado)
    }

    private fun libre(f: File): File {
        if (!f.exists()) return f
        var i = 2
        while (true) {
            val c = File(f.parentFile, "${f.nameWithoutExtension} ($i)" + if (f.extension.isNotEmpty()) ".${f.extension}" else "")
            if (!c.exists()) return c
            i++
        }
    }

    private fun mover(from: File, to: File): Boolean =
        from.renameTo(to) || runCatching { from.copyRecursively(to, overwrite = false) && from.deleteRecursively() }.getOrDefault(false)

    suspend fun ejecutar(ctx: Context, acciones: JSONArray): JSONObject = withContext(Dispatchers.IO) {
        var hechos = 0
        val errores = JSONArray()
        val tocados = mutableListOf<String>()
        val aPapelera = mutableListOf<File>()
        for (i in 0 until acciones.length()) {
            val a = acciones.optJSONObject(i) ?: continue
            val ruta = a.optString("ruta")
            try {
                val src = resolve(ruta)
                when (a.optString("accion")) {
                    "crear_carpeta" -> { src.mkdirs(); hechos++ }
                    "renombrar" -> {
                        val nuevo = a.optString("destino").replace('\\', '/').substringAfterLast('/').trim()
                        if (nuevo.isEmpty() || !src.exists() || src.path == rootPath) throw Exception("no se puede renombrar")
                        val dst = libre(File(src.parentFile, nuevo))
                        if (!src.renameTo(dst)) throw Exception("no se pudo renombrar")
                        tocados += src.path; tocados += dst.path; hechos++
                    }
                    "mover" -> {
                        if (!src.exists() || src.path == rootPath) throw Exception("ya no existe")
                        val destino = a.optString("destino")
                        var dst = resolve(destino)
                        if (dst.isDirectory || destino.endsWith("/") || File(destino).extension.isEmpty()) { dst.mkdirs(); dst = File(dst, src.name) }
                        else dst.parentFile?.mkdirs()
                        dst = libre(dst)
                        if (!mover(src, dst)) throw Exception("no se pudo mover")
                        tocados += src.path; tocados += dst.path; hechos++
                    }
                    "borrar" -> { if (src.exists() && src.path != rootPath) aPapelera += src else throw Exception("ya no existe") }
                    else -> throw Exception("acción desconocida")
                }
            } catch (e: Exception) {
                errores.put("$ruta: ${e.message}")
            }
        }
        if (aPapelera.isNotEmpty()) hechos += Trash.moveToTrash(aPapelera)
        if (tocados.isNotEmpty()) MediaScannerConnection.scanFile(ctx, tocados.toTypedArray(), null, null)
        JSONObject().put("hechos", hechos).put("errores", errores)
    }
}

private object AC {
    val bg1 = Color(0xFF070A1F); val bg2 = Color(0xFF15103A); val card = Color(0xFF1B1748); val mine = Color(0xFF5B45D6)
    val text = Color(0xFFF2EEFF); val sub = Color(0xFFA8A0D0); val accent = Color(0xFFB98CFF); val pink = Color(0xFFFF7AC6)
}

private data class Burbuja(val deTony: Boolean, val texto: String, val error: Boolean = false)
private class Pendiente(val id: String, val lugar: String, val resumen: String, val acciones: JSONArray)

private val SUGERENCIAS = listOf(
    "¿Qué ocupa más espacio en mi celular?",
    "Busca los PDF de facturas en mi celular",
    "Ordena mis Descargas por tipo",
    "¿Cuántas fotos tomé este año?",
)

private fun lugarTxt(l: String) = when (l) { "pc" -> "en la Alienware"; "nas" -> "en el NAS"; else -> "en tu celular" }

private fun accionTxt(a: JSONObject): String {
    val nombre = a.optString("ruta").substringAfterLast('/')
    val dest = a.optString("destino").trimEnd('/')
    return when (a.optString("accion")) {
        "mover" -> "Mover $nombre → $dest"
        "renombrar" -> "Renombrar $nombre → $dest"
        "crear_carpeta" -> "Crear carpeta ${a.optString("ruta")}"
        "borrar" -> "Mandar a la papelera: $nombre"
        else -> a.toString()
    }
}

@Composable
fun AsistenteScreen(onClose: () -> Unit) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var sesion by remember { mutableStateOf(UUID.randomUUID().toString()) }
    val mensajes = remember { mutableStateListOf<Burbuja>() }
    var texto by remember { mutableStateOf("") }
    var ocupado by remember { mutableStateOf(false) }
    var estado by remember { mutableStateOf("") }
    var pendiente by remember { mutableStateOf<Pendiente?>(null) }
    var ajustes by remember { mutableStateOf(Cerebro.clave(ctx).isBlank()) }
    val lista = rememberLazyListState()
    BackHandler { onClose() }

    LaunchedEffect(mensajes.size, ocupado, pendiente) {
        // el último renglón (el espacio de abajo) queda a la vista
        lista.animateScrollToItem(mensajes.size + (if (pendiente != null) 1 else 0) + (if (ocupado) 1 else 0))
    }

    suspend fun manejar(primero: JSONObject) {
        var ev = primero
        try {
            while (true) {
                ev.optJSONArray("estados")?.let { if (it.length() > 0) estado = it.optString(it.length() - 1) }
                when (ev.optString("tipo")) {
                    "respuesta" -> { mensajes += Burbuja(false, ev.optString("texto")); break }
                    "error" -> { mensajes += Burbuja(false, ev.optString("texto"), error = true); break }
                    "espera" -> ev = withContext(Dispatchers.IO) { Cerebro.call(ctx, "POST", "/esperar", JSONObject().put("sesion", sesion)) }
                    "celular" -> {
                        val args = ev.optJSONObject("args") ?: JSONObject()
                        val res = withContext(Dispatchers.IO) {
                            runCatching {
                                CelularArchivos.listar(args.optString("ruta"), args.optBoolean("recursivo"), args.optInt("limite", 300))
                            }.getOrElse { JSONObject().put("error", it.message ?: "no se pudo leer") }
                        }
                        ev = withContext(Dispatchers.IO) {
                            Cerebro.call(ctx, "POST", "/continuar", JSONObject().put("sesion", sesion).put("id", ev.optString("id")).put("resultado", res))
                        }
                    }
                    "confirmar" -> {
                        pendiente = Pendiente(ev.optString("id"), ev.optString("lugar"), ev.optString("resumen"), ev.optJSONArray("acciones") ?: JSONArray())
                        break
                    }
                    else -> { mensajes += Burbuja(false, "No entendí lo que mandó la Alienware.", error = true); break }
                }
            }
        } catch (e: Exception) {
            mensajes += Burbuja(false, e.message ?: "Se perdió la conexión", error = true)
        }
        ocupado = false
        estado = ""
    }

    fun enviar(t: String) {
        val msg = t.trim()
        if (msg.isEmpty() || ocupado || pendiente != null) return
        texto = ""
        mensajes += Burbuja(true, msg)
        ocupado = true
        estado = "Pensando…"
        scope.launch {
            val ev = runCatching {
                withContext(Dispatchers.IO) { Cerebro.call(ctx, "POST", "/chat", JSONObject().put("sesion", sesion).put("mensaje", msg)) }
            }.getOrElse { JSONObject().put("tipo", "error").put("texto", it.message ?: "Sin conexión") }
            manejar(ev)
        }
    }

    fun responder(ok: Boolean) {
        val p = pendiente ?: return
        pendiente = null
        ocupado = true
        estado = if (ok) "Haciendo los cambios…" else "Cancelando…"
        mensajes += Burbuja(true, if (ok) "Sí, hazlo" else "No, déjalo así")
        scope.launch {
            val ev = runCatching {
                val res = if (ok && p.lugar == "celular") CelularArchivos.ejecutar(ctx, p.acciones) else null
                withContext(Dispatchers.IO) {
                    Cerebro.call(ctx, "POST", "/confirmar", JSONObject().put("sesion", sesion).put("id", p.id).put("ok", ok).put("resultado", res ?: JSONObject.NULL))
                }
            }.getOrElse { JSONObject().put("tipo", "error").put("texto", it.message ?: "Sin conexión") }
            manejar(ev)
        }
    }

    Box(Modifier.fillMaxSize().background(Brush.verticalGradient(listOf(AC.bg2, AC.bg1)))) {
        Column(Modifier.fillMaxSize().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Top + WindowInsetsSides.Horizontal)).imePadding()) {
            Row(Modifier.fillMaxWidth().padding(horizontal = 8.dp, vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                Icon(Icons.Filled.ArrowBack, "Cerrar", tint = AC.text, modifier = Modifier.size(44.dp).clip(CircleShape).clickable { onClose() }.padding(10.dp))
                Column(Modifier.weight(1f)) {
                    Text("Asistente", color = AC.text, fontWeight = FontWeight.Bold, fontSize = 24.sp)
                    Text("Tu IA en la Alienware", color = AC.sub, fontSize = 12.sp)
                }
                Icon(Icons.Filled.AddComment, "Nueva conversación", tint = AC.sub, modifier = Modifier.size(44.dp).clip(CircleShape).clickable {
                    if (ocupado) return@clickable
                    val vieja = sesion
                    scope.launch(Dispatchers.IO) { runCatching { Cerebro.call(ctx, "POST", "/olvidar", JSONObject().put("sesion", vieja)) } }
                    sesion = UUID.randomUUID().toString(); mensajes.clear(); pendiente = null
                }.padding(10.dp))
                Icon(Icons.Filled.Settings, "Conexión", tint = AC.sub, modifier = Modifier.size(44.dp).clip(CircleShape).clickable { ajustes = true }.padding(10.dp))
            }

            LazyColumn(Modifier.weight(1f).fillMaxWidth().padding(horizontal = 14.dp), state = lista, verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (mensajes.isEmpty()) item {
                    Column(Modifier.fillMaxWidth().padding(top = 30.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                        Icon(Icons.Filled.AutoAwesome, null, tint = AC.accent, modifier = Modifier.size(48.dp))
                        Text("Pídeme que busque, ordene o clasifique tus archivos del celular, de la Alienware o del NAS.",
                            color = AC.sub, fontSize = 14.sp, textAlign = androidx.compose.ui.text.style.TextAlign.Center,
                            modifier = Modifier.padding(16.dp))
                        SUGERENCIAS.forEach { s ->
                            Text(s, color = AC.text, fontSize = 14.sp, modifier = Modifier.padding(vertical = 4.dp).clip(RoundedCornerShape(16.dp))
                                .background(AC.card).clickable { enviar(s) }.padding(horizontal = 14.dp, vertical = 10.dp))
                        }
                    }
                }
                itemsIndexed(mensajes) { _, b ->
                    Box(Modifier.fillMaxWidth(), contentAlignment = if (b.deTony) Alignment.CenterEnd else Alignment.CenterStart) {
                        Text(b.texto, color = if (b.error) Color(0xFFFFB4C8) else AC.text, fontSize = 15.sp,
                            modifier = Modifier.widthIn(max = 310.dp).clip(RoundedCornerShape(18.dp))
                                .background(if (b.deTony) AC.mine else if (b.error) Color(0x33FF4F7A) else AC.card)
                                .padding(horizontal = 14.dp, vertical = 10.dp))
                    }
                }
                pendiente?.let { p ->
                    item {
                        Column(Modifier.fillMaxWidth().clip(RoundedCornerShape(18.dp)).background(AC.card).padding(14.dp)) {
                            Text("¿Hago estos cambios ${lugarTxt(p.lugar)}?", color = AC.text, fontWeight = FontWeight.Bold, fontSize = 16.sp)
                            Text(p.resumen, color = AC.sub, fontSize = 13.sp, modifier = Modifier.padding(top = 4.dp, bottom = 8.dp))
                            val n = p.acciones.length()
                            for (i in 0 until minOf(n, 30)) {
                                p.acciones.optJSONObject(i)?.let { Text("• " + accionTxt(it), color = AC.text, fontSize = 13.sp, maxLines = 2) }
                            }
                            if (n > 30) Text("…y ${n - 30} más", color = AC.sub, fontSize = 13.sp)
                            val borra = (0 until n).any { p.acciones.optJSONObject(it)?.optString("accion") == "borrar" }
                            if (borra) Text("Lo borrado va a la papelera y se puede recuperar.", color = AC.sub, fontSize = 12.sp, modifier = Modifier.padding(top = 6.dp))
                            Row(Modifier.fillMaxWidth().padding(top = 12.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                                Text("Sí, hazlo", color = Color.White, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f).clip(CircleShape)
                                    .background(Brush.linearGradient(listOf(AC.accent, AC.pink))).clickable { responder(true) }
                                    .padding(vertical = 12.dp), textAlign = androidx.compose.ui.text.style.TextAlign.Center)
                                Text("No", color = AC.text, fontWeight = FontWeight.SemiBold, modifier = Modifier.weight(1f).clip(CircleShape)
                                    .background(Color(0x22FFFFFF)).clickable { responder(false) }
                                    .padding(vertical = 12.dp), textAlign = androidx.compose.ui.text.style.TextAlign.Center)
                            }
                        }
                    }
                }
                if (ocupado) item {
                    Row(verticalAlignment = Alignment.CenterVertically, modifier = Modifier.padding(4.dp)) {
                        CircularProgressIndicator(color = AC.accent, strokeWidth = 2.dp, modifier = Modifier.size(18.dp))
                        Text(estado.ifBlank { "Pensando…" }, color = AC.sub, fontSize = 13.sp, modifier = Modifier.padding(start = 10.dp))
                    }
                }
                item { Spacer(Modifier.height(4.dp)) }
            }

            Row(Modifier.fillMaxWidth().windowInsetsPadding(WindowInsets.safeDrawing.only(WindowInsetsSides.Bottom)).padding(10.dp),
                verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(texto, { texto = it }, Modifier.weight(1f), placeholder = { Text("Pídele algo a tu IA…", color = AC.sub) },
                    maxLines = 4, shape = RoundedCornerShape(22.dp),
                    colors = OutlinedTextFieldDefaults.colors(focusedTextColor = AC.text, unfocusedTextColor = AC.text,
                        focusedBorderColor = AC.accent, unfocusedBorderColor = Color(0x44FFFFFF), cursorColor = AC.accent))
                val activo = texto.isNotBlank() && !ocupado && pendiente == null
                Box(Modifier.padding(start = 8.dp).size(48.dp).clip(CircleShape)
                    .background(if (activo) Brush.linearGradient(listOf(AC.accent, AC.pink)) else Brush.linearGradient(listOf(Color(0x33FFFFFF), Color(0x33FFFFFF))))
                    .clickable(enabled = activo) { enviar(texto) }, contentAlignment = Alignment.Center) {
                    Icon(Icons.AutoMirrored.Filled.Send, "Enviar", tint = Color.White)
                }
            }
        }
    }

    if (ajustes) {
        var url by remember { mutableStateOf(Cerebro.url(ctx)) }
        var clave by remember { mutableStateOf(Cerebro.clave(ctx)) }
        var prueba by remember { mutableStateOf<String?>(null) }
        AlertDialog(
            onDismissRequest = { ajustes = false },
            title = { Text("Conexión con la Alienware") },
            text = {
                Column {
                    OutlinedTextField(url, { url = it }, label = { Text("Dirección") }, singleLine = true)
                    OutlinedTextField(clave, { clave = it }, label = { Text("Clave") }, singleLine = true,
                        visualTransformation = PasswordVisualTransformation(), modifier = Modifier.padding(top = 8.dp))
                    prueba?.let { Text(it, fontSize = 13.sp, modifier = Modifier.padding(top = 8.dp)) }
                }
            },
            confirmButton = {
                TextButton(onClick = { Cerebro.save(ctx, url, clave); ajustes = false }) { Text("Guardar") }
            },
            dismissButton = {
                TextButton(onClick = {
                    Cerebro.save(ctx, url, clave)
                    prueba = "Probando…"
                    scope.launch {
                        prueba = runCatching { withContext(Dispatchers.IO) { Cerebro.call(ctx, "GET", "/salud") } }.fold(
                            { if (it.optBoolean("modelo_listo")) "✓ Conectado. Modelo ${it.optString("modelo")} listo." else "Conectado, pero el modelo todavía no está listo." },
                            { "✗ ${it.message}" })
                    }
                }) { Text("Probar") }
            }
        )
    }
}
