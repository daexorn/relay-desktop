package dev.relay.mobile

import android.app.WallpaperManager
import android.content.ComponentName
import android.content.pm.PackageManager
import android.content.pm.ShortcutInfo
import android.content.pm.ShortcutManager
import android.graphics.drawable.Icon
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Canvas
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Shader
import android.provider.Settings
import androidx.compose.foundation.Image
import androidx.compose.foundation.clickable
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.layout.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONArray
import org.json.JSONObject

internal fun appearanceInfo(context: Context): JSONObject {
    val resources = context.resources
    val dm = resources.displayMetrics
    return JSONObject().put("ok", true).put("model", android.os.Build.MODEL)
        .put("android_version", android.os.Build.VERSION.RELEASE)
        .put("width_px", dm.widthPixels).put("height_px", dm.heightPixels)
        .put("density", dm.density.toDouble()).put("font_scale", resources.configuration.fontScale.toDouble())
        .put("launcher", homePackage(context))
        .put("can_pin_shortcuts", context.getSystemService(ShortcutManager::class.java)?.isRequestPinShortcutSupported == true)
        .put("settings_pages", JSONArray(appearancePages.keys.filter { settingsIntent(context, it) != null }))
        .put("dark", resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK == Configuration.UI_MODE_NIGHT_YES)
}

private val appearancePages = mapOf(
    "launcher_settings" to ("Настройки лаунчера" to Intent.ACTION_APPLICATION_PREFERENCES),
    "home_settings" to ("Выбор лаунчера" to Settings.ACTION_HOME_SETTINGS),
    "font_size" to ("Шрифт и масштаб" to "android.settings.TEXT_READING_SETTINGS"),
    "colors" to ("Обои и системные цвета" to "android.settings.WALLPAPER_SETTINGS"),
    "dark_theme" to ("Тёмная тема" to "android.settings.DARK_THEME_SETTINGS"),
    "display_settings" to ("Настройки экрана" to Settings.ACTION_DISPLAY_SETTINGS),
    "wallpaper_picker" to ("Системный выбор обоев" to Intent.ACTION_SET_WALLPAPER),
)

internal fun appearancePage(action: String) = appearancePages[action]

private fun homePackage(context: Context): String? =
    context.packageManager.resolveActivity(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_HOME),
        PackageManager.MATCH_DEFAULT_ONLY)?.activityInfo?.packageName?.takeUnless { it == "android" }

private fun settingsIntent(context: Context, action: String): Intent? {
    val page = appearancePages[action] ?: return null
    val intent = Intent(page.second)
    if (action == "launcher_settings") intent.setPackage(homePackage(context) ?: return null)
    return intent.takeIf { it.resolveActivity(context.packageManager) != null }
}

@Composable
internal fun AppearanceSettingsLinks() {
    val context = LocalContext.current
    var error by remember { mutableStateOf("") }
    val pages = remember(context) { appearancePages.mapNotNull { (action, page) ->
        settingsIntent(context, action)?.let { page.first to it }
    } }
    for ((title, intent) in pages) GhostButton(title) {
        try { context.startActivity(intent) }
        catch (e: RuntimeException) { error = e.localizedMessage ?: "Настройки недоступны" }
    }
    if (error.isNotEmpty()) Label(error, color = LocalPalette.current.red)
}

private data class ShortcutApp(val name: String, val component: ComponentName)

private fun launcherApps(context: Context): List<ShortcutApp> {
    val pm = context.packageManager
    return pm.queryIntentActivities(Intent(Intent.ACTION_MAIN).addCategory(Intent.CATEGORY_LAUNCHER), 0)
        .filter { it.activityInfo.exported && it.activityInfo.enabled }
        .map { ShortcutApp(it.loadLabel(pm).toString(), ComponentName(it.activityInfo.packageName, it.activityInfo.name)) }
        .distinctBy { it.component }.sortedBy { it.name.lowercase() }
}

private fun shortcutBitmap(source: Bitmap, size: Int, initials: String): Bitmap {
    val icon = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
    val canvas = Canvas(icon)
    val edge = minOf(source.width, source.height)
    val left = (source.width - edge) / 2
    val top = (source.height - edge) / 2
    canvas.drawBitmap(source, android.graphics.Rect(left, top, left + edge, top + edge),
        android.graphics.Rect(0, 0, size, size), Paint(Paint.FILTER_BITMAP_FLAG))
    if (initials.isNotEmpty()) {
        val pen = Paint(Paint.ANTI_ALIAS_FLAG).apply {
            color = android.graphics.Color.WHITE
            typeface = android.graphics.Typeface.create("sans-serif-medium", android.graphics.Typeface.NORMAL)
            textAlign = Paint.Align.CENTER
            textSize = size * .42f
            setShadowLayer(size * .035f, 0f, size * .012f, android.graphics.Color.DKGRAY)
        }
        canvas.drawText(initials, size / 2f, (size - pen.ascent() - pen.descent()) / 2f, pen)
    }
    return icon
}

private fun wallpaperTarget(input: JSONObject) = when (input.optString("target", "home")) {
    "home" -> "Домашний экран" to WallpaperManager.FLAG_SYSTEM
    "lock" -> "Экран блокировки" to WallpaperManager.FLAG_LOCK
    "both" -> "Оба экрана" to (WallpaperManager.FLAG_SYSTEM or WallpaperManager.FLAG_LOCK)
    else -> error("Неизвестный экран для обоев")
}

internal fun wallpaperBitmap(input: JSONObject, width: Int, height: Int): Bitmap {
    val colors = input.optJSONArray("colors")
    if (colors != null) {
        require(colors.length() in 2..3)
        val stops = IntArray(colors.length()) { android.graphics.Color.parseColor(colors.getString(it)) }
        val scale = minOf(1f, 2560f / maxOf(width, height).coerceAtLeast(1))
        val w = (width * scale).toInt().coerceAtLeast(1)
        val h = (height * scale).toInt().coerceAtLeast(1)
        return Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888).also { bitmap ->
            val paint = Paint(Paint.DITHER_FLAG).apply {
                shader = LinearGradient(0f, 0f, w.toFloat(), h.toFloat(), stops, null, Shader.TileMode.CLAMP)
            }
            Canvas(bitmap).drawPaint(paint)
        }
    }
    val encoded = input.getString("image")
    require(encoded.length <= 5_592_408) { "Изображение слишком большое" }
    val bytes = java.util.Base64.getDecoder().decode(encoded)
    val opts = BitmapFactory.Options().apply { inJustDecodeBounds = true }
    BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)
    require(opts.outWidth > 0 && opts.outHeight > 0) { "Не удалось открыть изображение" }
    opts.inJustDecodeBounds = false
    opts.inSampleSize = 1
    while (maxOf(opts.outWidth, opts.outHeight) / opts.inSampleSize > 3072) opts.inSampleSize *= 2
    return requireNotNull(BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opts)) { "Не удалось прочитать обои" }
}

@Composable
internal fun AppearanceRequest(vm: RelayViewModel, chat: Chat, request: JSONObject) {
    val context = LocalContext.current
    val input = request.getJSONObject("input")
    val action = input.optString("action")
    val wallpaper = action == "wallpaper"
    val shortcut = action == "shortcut_icon"
    val apps by produceState(emptyList<ShortcutApp>(), request) {
        if (shortcut) value = withContext(Dispatchers.IO) { launcherApps(context) }
    }
    var selectedApp by remember(request) { mutableStateOf<ShortcutApp?>(null) }
    var query by remember(request) { mutableStateOf("") }
    val pinManager = remember { context.getSystemService(ShortcutManager::class.java) }
    val page = appearancePage(input.optString("action"))
    val target = if (wallpaper) wallpaperTarget(input) else null
    val scope = rememberCoroutineScope()
    var image by remember(request) { mutableStateOf<Bitmap?>(null) }
    var error by remember(request) { mutableStateOf("") }
    var applying by remember(request) { mutableStateOf(false) }
    val deny = {
        if (!applying) vm.finishAppearance(chat, request, JSONObject().put("ok", false).put("message", "Отклонено на телефоне"))
    }
    LaunchedEffect(request) {
        if (wallpaper || shortcut) {
            val dm = context.resources.displayMetrics
            try {
                image = withContext(Dispatchers.Default) { wallpaperBitmap(input, if (shortcut) 256 else dm.widthPixels, if (shortcut) 256 else dm.heightPixels) }
            } catch (e: CancellationException) { throw e }
            catch (e: Exception) { error = e.localizedMessage ?: "Не удалось прочитать обои" }
        }
    }
    val icon = remember(image, selectedApp) {
        image?.takeIf { shortcut }?.let {
            val name = selectedApp?.name.orEmpty()
            val letter = if (input.has("colors") && name.isNotEmpty()) String(Character.toChars(name.codePointAt(0))).uppercase() else ""
            shortcutBitmap(it, 192, letter)
        }
    }
    Sheet(deny) {
        Column(Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Label(if (wallpaper) "Установить обои?" else if (shortcut) "Значок для ярлыка" else "Открыть настройки Android?", 18.sp, weight = FontWeight.SemiBold)
            if (shortcut) {
                if (pinManager?.isRequestPinShortcutSupported != true) Label("Текущий лаунчер не поддерживает добавление ярлыков.")
                Field(query, { query = it }, "Найти приложение")
                LazyColumn(Modifier.fillMaxWidth().height(132.dp)) {
                    items(apps.filter { it.name.contains(query, ignoreCase = true) }, key = { it.component.flattenToString() }) { app ->
                        Row(Modifier.fillMaxWidth().clickable { selectedApp = app }
                            .heightIn(min = 44.dp).padding(horizontal = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                            Label(app.name, modifier = Modifier.weight(1f))
                            if (selectedApp == app) VectorGlyph(Glyph.Check)
                        }
                    }
                }
            } else Label(target?.first ?: page?.first.orEmpty())
            (icon ?: image)?.let { bitmap ->
                Image(bitmap.asImageBitmap(), if (shortcut) "Предпросмотр значка" else "Предпросмотр обоев",
                    Modifier.fillMaxWidth().height(if (shortcut) 72.dp else 220.dp),
                    contentScale = ContentScale.Fit, alignment = Alignment.Center)
            }
            if (error.isNotEmpty()) Label(error, color = LocalPalette.current.red)
            PrimaryButton(if (wallpaper) "Установить" else if (shortcut) "Добавить ярлык" else "Открыть",
                !applying && (page != null || (wallpaper && image != null) ||
                    (shortcut && icon != null && selectedApp != null && pinManager?.isRequestPinShortcutSupported == true))) {
                if (applying || chat.appearanceRequest !== request || !chat.appearanceEnabled) return@PrimaryButton
                applying = true
                scope.launch {
                    val result = try {
                        if (wallpaper) {
                            val bitmap = requireNotNull(image)
                            val id = withContext(Dispatchers.IO) {
                                val manager = WallpaperManager.getInstance(context)
                                check(manager.isWallpaperSupported && manager.isSetWallpaperAllowed) { "Android запретил смену обоев" }
                                manager.setBitmap(bitmap, null, false, requireNotNull(target).second)
                            }
                            check(id > 0) { "Android не подтвердил установку" }
                        } else if (shortcut) {
                            val app = requireNotNull(selectedApp)
                            val launch = Intent.makeMainActivity(app.component)
                            val info = ShortcutInfo.Builder(context, "relay-icon-" + java.util.UUID.randomUUID())
                                .setShortLabel(app.name.take(40)).setIntent(launch)
                                .setIcon(Icon.createWithBitmap(requireNotNull(icon))).build()
                            check(requireNotNull(pinManager).requestPinShortcut(info, null)) { "Лаунчер отклонил запрос" }
                        } else {
                            val intent = settingsIntent(context, action)
                                ?: error("Этот экран недоступен. Открой настройки экрана или меню текущего лаунчера.")
                            context.startActivity(intent)
                        }
                        JSONObject().put("ok", true).put("action", input.optString("action"))
                            .put("status", if (wallpaper) "wallpaper_applied" else if (shortcut) "pin_requested" else "settings_opened")
                    } catch (e: CancellationException) { throw e }
                    catch (e: Exception) { JSONObject().put("ok", false).put("message", e.localizedMessage ?: "Действие недоступно") }
                    vm.finishAppearance(chat, request, result)
                }
            }
            GhostButton("Отмена") { deny() }
        }
    }
}
