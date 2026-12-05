package dev.relay.mobile

import androidx.core.view.descendants
import android.widget.TextView
import androidx.compose.ui.Modifier
import androidx.compose.foundation.layout.width
import androidx.compose.ui.unit.dp
import org.junit.Assert.assertTrue
import android.graphics.Bitmap
import androidx.activity.ComponentActivity
import android.graphics.Canvas
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.compose.ui.test.onAllNodesWithContentDescription
import androidx.compose.ui.test.onNodeWithContentDescription
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.SemanticsMatcher
import androidx.compose.ui.test.performTouchInput
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.test.performClick
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.annotation.Config
import org.robolectric.annotation.GraphicsMode
import org.robolectric.shadows.ShadowLooper
import java.io.File

/** Renders the real screens with fake server events and saves them for a look. */
@RunWith(AndroidJUnit4::class)
@GraphicsMode(GraphicsMode.Mode.NATIVE)
@Config(sdk = [34], qualifiers = "w400dp-h860dp-xxhdpi")
class UiScreenshotTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()
    private val out = File("build/screens").apply { mkdirs() }

    private fun shot(name: String, dialog: Boolean = false) {
        // Drive the clock deterministically for crisp frame capture, then restore autoAdvance for clean teardown.
        rule.mainClock.autoAdvance = false
        try {
            repeat(8) {
                ShadowLooper.idleMainLooper()
                rule.mainClock.advanceTimeBy(400)
                Thread.sleep(120)
            }
            val view = if (dialog) android.view.inspector.WindowInspector.getGlobalWindowViews().last { it.isShown }
                else rule.activity.window.decorView.rootView
            val bitmap = Bitmap.createBitmap(view.width, view.height, Bitmap.Config.ARGB_8888)
            view.draw(Canvas(bitmap))
            File(out, "$name.png").outputStream().use { bitmap.compress(Bitmap.CompressFormat.PNG, 100, it) }
        } finally {
            rule.mainClock.autoAdvance = true
        }
    }

    @Test fun testScreenshotArrivesInChatAndOpens() {
        val vm = connected()
        vm.newChat()
        val c = vm.chat()!!
        c.title = "Проверка интерфейса"
        c.locked = true
        c.unlocked = true
        val path = "/tmp/relay-test/relay-desktop.webp"
        val bytes = requireNotNull(javaClass.getResourceAsStream("/relay-desktop-demo.webp")).use { it.readBytes() }
        val data = java.util.Base64.getEncoder().encodeToString(bytes)
        vm.sentForTest = { request ->
            if (request.optString("op") == "image_preview") {
                vm.handle(JSONObject().put("type", "image_preview").put("sid", c.sid).put("path", path).put("data", data))
            }
        }
        vm.handle(JSONObject().put("type", "history").put("sid", c.sid).put("messages", JSONArray().put(
            JSONObject().put("role", "assistant").put("text", "Тест прошёл. Вот как выглядит окно Relay на компьютере."))))
        vm.handle(JSONObject().put("type", "phone_tests").put("sid", c.sid).put("online", true)
            .put("jobs", JSONArray().put(JSONObject().put("id", "fixture").put("stage", "done")
                .put("result", JSONObject().put("files", JSONArray().put(path))))))
        rule.setContent { RelayApp(vm) }
        rule.waitUntil(10000) { rule.onAllNodesWithContentDescription("Открыть изображение").fetchSemanticsNodes().isNotEmpty() }
        rule.onNodeWithText("Снимки тестов на ПК").assertExists()
        shot("10-test-preview")
        rule.onNodeWithContentDescription("Открыть изображение").performClick()
        rule.onNodeWithContentDescription("Закрыть изображение").assertExists()
        shot("11-test-fullscreen", dialog = true)
        rule.onNodeWithContentDescription("Увеличить").performClick()
        rule.onNodeWithText("150%").assertExists()
        rule.onNodeWithContentDescription("Закрыть изображение").performClick()
        rule.onNodeWithContentDescription("Защита паролем").assertExists()
    }

    private fun connected(theme: String = "graphite"): RelayViewModel {
        val vm = RelayViewModel(ApplicationProvider.getApplicationContext())
        vm.chooseTheme(theme)
        vm.attach(ServerProfile(name = "Production", host = "2.27.202.166", cwd = "/opt/sbrp-client"))
        vm.handle(JSONObject().put("type", "hello").put("home", "/root").put("version", "2.1").put("protocol", 4))
        vm.handle(JSONObject().put("type", "catalog")
            .put("models", JSONArray(listOf(
                JSONObject().put("value", "default").put("displayName", "Default").put("description", "Opus 5.5"),
                JSONObject().put("value", "opus").put("displayName", "Opus 5.5"),
                JSONObject().put("value", "claude-fable-5-2").put("displayName", "Fable 5.2"),
                JSONObject().put("value", "sonnet").put("displayName", "Sonnet 5.5"),
                JSONObject().put("value", "haiku").put("displayName", "Haiku 5.5"))))
            .put("commands", JSONArray(listOf(
                JSONObject().put("name", "compact").put("description", "Сжать историю разговора").put("hint", "[что сохранить]"),
                JSONObject().put("name", "context").put("description", "Чем занят контекст"),
                JSONObject().put("name", "code-review").put("description", "Проверить изменения")))))
        val now = System.currentTimeMillis() / 1000.0
        fun s(id: String, title: String, ago: Double, pinned: Double = 0.0, folder: String = "", backend: String = "claude") = JSONObject()
            .put("id", id).put("title", title).put("cwd", "/opt/sbrp-client").put("modified", now - ago).put("pinned", pinned).put("folder", folder).put("backend", backend)
        vm.handle(
            JSONObject().put("type", "sessions")
                .put("sessions", JSONArray(listOf(
                    s("a", "Формулы для расчёта урона", 60.0, pinned = now, backend = "claude"),
                    s("b", "Якорь и цепь у штурвала", 3000.0, folder = "f1", backend = "codex"),
                    s("c", "Паруса и ветер", 90000.0, folder = "f1", backend = "agy"),
                    s("d", "Новая кузня: печь на домне", 7000.0, backend = "codex").put("running", true),
                    s("e", "Проверка обновления сервера", 100000.0, backend = "api"),
                )))
                .put("folders", JSONArray(listOf(JSONObject().put("id", "f1").put("name", "Корабли"))))
        )
        return vm
    }

    @Test fun servers() {
        val vm = RelayViewModel(ApplicationProvider.getApplicationContext())
        rule.setContent { RelayApp(vm) }
        shot("01-servers-empty")
    }

    @Test fun sessions() {
        val vm = connected()
        val now = System.currentTimeMillis() / 1000
        fun window(id: String, label: String, used: Int) = JSONObject().put("id", id).put("label", label)
            .put("utilization", used).put("resets_at", now + when (id) { "five_hour" -> 6000; "seven_day" -> 273600; else -> 172800 })
        fun quota(agent: String, vararg rows: JSONObject) = vm.handle(JSONObject().put("type", "usage").put("backend", agent)
            .put("available", true).put("windows", JSONArray(rows.toList())))
        quota("claude", window("five_hour", "5 часов", 38), window("seven_day", "Неделя", 62))
        quota("codex", window("seven_day", "Неделя", 16))
        quota("agy", window("agy_gemini_weekly", "Gemini · нед", 73), window("agy_hidden_five_hour", "5ч AGY", 98))
        rule.setContent { RelayApp(vm) }
        shot("03-sessions")
        rule.onNodeWithText("Лимиты").performClick()
        rule.onNodeWithText("73%").assertExists()
        rule.onNodeWithText("5ч AGY").assertDoesNotExist()
        shot("12-limits", dialog = true)
    }

    private fun chat(vm: RelayViewModel) {
        vm.open(vm.sessions.first { it.id == "a" })
        val messages = JSONArray(listOf(
            JSONObject().put("role", "user").put("text", "Посчитай средний урон и покажи формулы 🙂"),
            JSONObject().put("role", "assistant").put("text", "Сначала посмотрю расчёт урона и подключу субагента для проверки краевых случаев."),
            JSONObject().put("role", "tool").put("tool", "Grep").put("tool_id", "t1").put("input", JSONObject().put("pattern", "damage").put("path", "src/")),
            JSONObject().put("role", "tool_result").put("tool_id", "t1").put("text", "src/Combat.kt:12: val damage = base * crit\nsrc/Combat.kt:40: damage -= armor"),
            JSONObject().put("role", "tool").put("tool", "Task").put("tool_id", "t2").put("input", JSONObject().put("subagent_type", "Аудитор формул").put("description", "Проверить баланс крита и высокой брони").put("model", "sonnet")),
            JSONObject().put("role", "tool_result").put("tool_id", "t2").put("text", "При A > D нужен maxOf(0f, damage - armor), иначе броня лечит цель."),
            JSONObject().put("role", "tool").put("tool", "Edit").put("tool_id", "t3").put("input", JSONObject().put("file_path", "/opt/sbrp-client/src/Combat.kt").put("old_string", "damage -= armor").put("new_string", "damage = maxOf(0f, damage - armor)")),
            JSONObject().put("role", "tool_result").put("tool_id", "t3").put("text", "The file has been updated."),
            JSONObject().put("role", "tool").put("tool", "Bash").put("tool_id", "t4").put("input", JSONObject().put("command", "./gradlew test").put("description", "Прогнать тесты")),
            JSONObject().put("role", "tool_result").put("tool_id", "t4").put("failed", true).put("text", "> Task :compileKotlin\n> Task :test FAILED\nCombatTest > armorNeverHeals() FAILED\n    expected: <0.0> but was: <-3.0>\n3 tests completed, 1 failed"),
            JSONObject().put("role", "assistant").put("text", """
                Средний урон за удар:

                §§\bar{D} = B \cdot \left(1 + p \cdot (k - 1)\right) - A§§

                Волна в строке: §y(x,t) = \sum_{i=1}^{n} A_i \sin(k_i x - \omega_i t + \varphi_i) + \frac{1}{2}\rho g \sum_j h_j^2§ — и дальше текст.

                где §p§ — шанс крита, §k§ — множитель, а §\text{броня} = A§ (за §n§ ударов §\sum_{i=1}^{n} D_i \approx n \bar{D}§):

                §§\vec P(x,z,t) = \begin{pmatrix} x + \sum_i \frac{Q_i}{k_i} D_{i,x}\cos\theta_i \\ \sum_i A_i \sin\theta_i \\ z + \sum_i \frac{Q_i}{k_i} D_{i,z}\cos\theta_i \end{pmatrix}, \quad \theta_i = k_i (\vec D_i \cdot \vec x) - \omega_i t§§

                | Оружие | §B§ | §p§ |
                |---|---|---|
                | Меч | 12 | 0.1 |

                - **Важно:** броня вычитается после крита 🛡
                - Цена в магазине §5, а не формула.
            """.trimIndent().replace('§', '$')),
        ))
        vm.handle(JSONObject().put("type", "history").put("sid", "a").put("messages", messages))
    }

    @Test fun composerOpensSettingsWithoutAddingASecondControlsRow() {
        val vm = connected("noctalia")
        vm.open(vm.sessions.first { it.id == "b" })
        rule.setContent { RelayApp(vm) }
        rule.onNodeWithText("Response settings").assertDoesNotExist()
        val effort = rule.onNodeWithContentDescription("Select effort").fetchSemanticsNode().boundsInRoot
        val settings = rule.onNodeWithContentDescription("Response settings")
        val button = settings.fetchSemanticsNode().boundsInRoot
        assertTrue("Settings must sit directly to the right of effort", button.left >= effort.right && button.top < effort.bottom && button.bottom > effort.top)
        settings.performClick()
        rule.onNodeWithText("Response settings").assertExists()
        rule.onNodeWithText("Model").assertExists()
        shot("13-response-settings")
        rule.onNodeWithText("Done").performClick()
        rule.onNodeWithText("Select effort").assertDoesNotExist()
        rule.onNodeWithContentDescription("Select effort").performClick()
        shot("14-effort")
        rule.onNodeWithText("Response settings").assertDoesNotExist()
    }

    @Test fun effortThumbMovesBetweenDetents() {
        val vm = connected("noctalia")
        vm.open(vm.sessions.first { it.id == "b" })
        rule.setContent { RelayApp(vm) }
        rule.onNodeWithContentDescription("Select effort").performClick()
        val slider = rule.onNode(SemanticsMatcher.keyIsDefined(SemanticsProperties.ProgressBarRangeInfo))
        val bounds = slider.fetchSemanticsNode().boundsInRoot
        val scale = rule.activity.resources.displayMetrics.density
        val inset = 12f * scale
        val y = bounds.height / 2f
        val folder = File(out, "effort-motion").apply { mkdirs() }
        fun x(f: Float) = inset + f * (bounds.width - 2 * inset)
        fun frame(index: Int, expected: Float? = null) {
            var captured = false
            var measured = Double.NaN
            repeat(8) {
                if (captured) return@repeat
                rule.mainClock.advanceTimeBy(32)
                ShadowLooper.idleMainLooper()
                rule.runOnIdle {
                    val view = rule.activity.window.decorView.rootView
                    val top = (bounds.top - 62 * scale).toInt().coerceAtLeast(0)
                    val bmp = Bitmap.createBitmap(bounds.width.toInt(), bounds.bottom.toInt() - top, Bitmap.Config.ARGB_8888)
                    val canvas = Canvas(bmp)
                    canvas.translate(-bounds.left, -top.toFloat())
                    view.draw(canvas)
                    val middle = (bounds.center.y - top).toInt()
                    val whites = (0 until bmp.width).filter { col ->
                        val pixel = bmp.getPixel(col, middle)
                        android.graphics.Color.red(pixel) > 246 && android.graphics.Color.green(pixel) > 246 &&
                            android.graphics.Color.blue(pixel) > 246
                    }
                    measured = whites.average()
                    captured = expected == null || (whites.size in (17 * scale).toInt()..(23 * scale).toInt() &&
                        whites.last() - whites.first() + 1 == whites.size &&
                        kotlin.math.abs(measured - x(expected)) < 3 * scale)
                    if (captured) File(folder, "%02d.png".format(index)).outputStream().use {
                        bmp.compress(Bitmap.CompressFormat.PNG, 100, it)
                    }
                    bmp.recycle()
                }
            }
            assertTrue("Thumb center $measured, expected pixel " + expected?.let { x(it) }, captured)
        }
        rule.mainClock.autoAdvance = false
        try {
            slider.performTouchInput { down(Offset(x(.25f), y)) }
            frame(0)
            for (step in 1..22) {
                val fraction = .25f + step * .031f
                slider.performTouchInput { moveTo(Offset(x(fraction), y)) }
                frame(step, if (step > 1) fraction else null)
            }
            slider.performTouchInput { up() }
            repeat(10) { frame(23 + it) }
            assertTrue(vm.chat()!!.effort in listOf("max", "ultra"))
        } finally { rule.mainClock.autoAdvance = true }
    }

    @Test fun wallpaperPreviewAndDismissReturnResult() {
        val vm = connected("noctalia")
        vm.open(vm.sessions.first { it.id == "b" })
        val chat = vm.chat()!!
        rule.setContent { RelayApp(vm) }
        rule.onNodeWithContentDescription("Действия чата").performClick()
        rule.onNodeWithText("Оформление Android").performClick()
        rule.onNodeWithText("Включить для этого чата").performClick()
        rule.runOnIdle {
            vm.handle(JSONObject().put("type","desktop_request").put("tool","android_appearance")
                .put("id","preview").put("sid",chat.sid).put("input", JSONObject().put("action","wallpaper")
                    .put("target","both").put("colors",JSONArray(listOf("#222222","#4C7899","#A5A9C6")))))
        }
        rule.waitUntil(10000) { rule.onAllNodesWithContentDescription("Предпросмотр обоев").fetchSemanticsNodes().isNotEmpty() }
        shot("15-android-appearance")
        rule.onNodeWithText("Отмена").performClick()
        rule.runOnIdle { assertTrue(chat.appearanceRequest == null) }
    }

    @Test fun narrowTableKeepsWrappedCellsAndFollowingTextOnSeparateRows() {
        val text = """
            | Оружие | §B§ | §p§ |
            |---|---|---|
            | Длинный двуручный меч | 12 | 0.1 |

            - Важно: броня вычитается после крита
        """.trimIndent().replace('§', '$')
        rule.setContent { MarkdownText(text, palette("graphite"), Modifier.width(240.dp)) }
        rule.runOnIdle {
            val views = (rule.activity.window.decorView as android.view.ViewGroup).descendants.filterIsInstance<TextView>().toList()
            fun cell(prefix: String) = views.single { it.text.startsWith(prefix) }
            fun y(view: TextView) = IntArray(2).also(view::getLocationOnScreen)[1]
            val header = cell("Оружие")
            val body = cell("Длинный")
            val after = cell("Важно")
            assertTrue(body.lineCount > 1)
            assertTrue(y(header) + header.height < y(body))
            assertTrue(y(body) + body.height < y(after))
            assertTrue(y(cell("12")) + cell("12").height < y(after))
        }
    }

    @Test fun chatWithFormulas() {
        val vm = connected()
        chat(vm)
        rule.setContent { RelayApp(vm) }
        shot("04-chat")
        rule.onNodeWithText("Конвейер агента", substring = true).performClick()
        rule.mainClock.advanceTimeBy(500)
        shot("05-chat-actions")
    }

    @Test fun apiChat() {
        val vm = connected()
        vm.attach(vm.current!!.copy(api = ApiProfile(enabled=true, baseUrl="https://example.test/v1", model="claude-sonnet-5-5", models=listOf("claude-sonnet-5-5","gpt-6.1-sol"))))
        chat(vm)
        vm.setApiSource(vm.chat()!!,true)
        rule.setContent { RelayApp(vm) }
        shot("08-api-chat")
    }

    @Test fun permissionAndLightTheme() {
        val vm = connected("sand")
        chat(vm)
        vm.handle(JSONObject().put("type", "permission").put("sid", "a").put("id", "p1").put("tool", "Bash").put("input", JSONObject().put("command", "./gradlew build")))
        rule.setContent { RelayApp(vm) }
        shot("06-chat-light-permission")
    }

    @Test fun settings() {
        val vm = connected("nord")
        vm.screen = Screen.Settings
        rule.setContent { RelayApp(vm) }
        shot("07-settings")
    }

    @Test fun slashCommandsAndQueue() {
        val vm = connected()
        vm.newChat()
        val c = vm.chat()!!
        c.draft = "Собери мод"; vm.submit()
        c.draft = "И проверь в игре"; vm.submit()
        c.draft = "/co"
        rule.setContent { RelayApp(vm) }
        shot("09-slash-queue")
        c.draft = "Почему упал сервер?"
        c.picked.add(Picked("latest.log", "text/plain", ByteArray(48_000), null))
        c.picked.add(Picked("sbrp-client-0.7.300.jar", "application/java-archive", ByteArray(2_400_000), null))
        rule.mainClock.advanceTimeBy(400)
        shot("10-attachments")
    }

    @Test fun demo() {
        val vm = RelayViewModel(ApplicationProvider.getApplicationContext())
        vm.startDemo()
        vm.open(vm.sessions.first { it.id == Demo.SID })
        ShadowLooper.idleMainLooper()
        rule.setContent { RelayApp(vm) }
        shot("11-demo")
    }

    @Test fun chatEmptyBento() {
        val vm = connected()
        vm.newChat()
        rule.setContent { RelayApp(vm) }
        shot("02-chat-empty")
    }
}
