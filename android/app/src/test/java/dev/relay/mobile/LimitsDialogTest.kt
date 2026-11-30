package dev.relay.mobile

import android.app.Application
import androidx.activity.ComponentActivity
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.Density
import androidx.compose.ui.unit.dp
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createAndroidComposeRule
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.annotation.Config

@RunWith(AndroidJUnit4::class)
@Config(sdk = [35], qualifiers = "w360dp-h780dp-xxhdpi")
class LimitsDialogTest {
    @get:Rule val rule = createAndroidComposeRule<ComponentActivity>()

    private val reason = "Токен Antigravity устарел — данные обновятся после входа в AGY."

    private fun show(codexRows: Int, fontScale: Float, bottomInsetDp: Int = 0) {
        val vm = RelayViewModel(ApplicationProvider.getApplicationContext<Application>())
        vm.usage["claude"] = AgentQuota(emptyList(), "", "Claude пока не передал данные о лимитах.")
        vm.usage["codex"] = AgentQuota(List(codexRows) { QuotaWindow("Неделя", 16.0, null) }, "", "")
        vm.usage["agy"] = AgentQuota(emptyList(), "", reason)
        rule.setContent {
            CompositionLocalProvider(
                LocalDensity provides Density(LocalDensity.current.density, fontScale),
                LocalAppSafePadding provides PaddingValues(bottom = bottomInsetDp.dp),
            ) {
                LimitsSheet(vm) {}
            }
        }
    }

    private fun assertEntireReasonVisible() {
        val viewport = rule.onNode(hasScrollAction()).getUnclippedBoundsInRoot()
        val last = rule.onNodeWithText(reason).getUnclippedBoundsInRoot()
        assertTrue("Последняя строка за краем списка: $last, область $viewport",
            last.top >= viewport.top - 1.dp && last.bottom <= viewport.bottom + 1.dp)
        rule.onNodeWithContentDescription("Закрыть лимиты").assertIsDisplayed()
    }

    @Test fun screenshotCaseFitsIncludingLastLine() {
        show(codexRows = 1, fontScale = 1f)
        assertEntireReasonVisible()
        val viewport = rule.onNode(hasScrollAction()).getUnclippedBoundsInRoot()
        val width = viewport.right - viewport.left
        assertTrue("Окно лимитов не должно сжиматься в узкий диалог: width=$width", width >= 300.dp)
    }

    @Test fun bottomNavigationInsetClearsLastLine() {
        show(codexRows = 1, fontScale = 1f, bottomInsetDp = 48)
        assertEntireReasonVisible()
        val last = rule.onNodeWithText(reason).getUnclippedBoundsInRoot()
        assertTrue("Последняя строка не должна заходить под навигационную панель: bottom=${last.bottom}",
            last.bottom <= 780.dp - 48.dp)
    }

    @Test fun longListScrollsToLastLineWithLargeTextAndFixedHeader() {
        show(codexRows = 16, fontScale = 1.4f)
        val close = rule.onNodeWithContentDescription("Закрыть лимиты")
        val original = close.getUnclippedBoundsInRoot()
        rule.onNodeWithText(reason).performScrollTo()
        assertEntireReasonVisible()
        assertTrue(original == close.getUnclippedBoundsInRoot())
    }
}
