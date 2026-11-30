package dev.relay.mobile

import android.graphics.Color
import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.runtime.DisposableEffect
import androidx.core.view.ViewCompat
import androidx.lifecycle.viewmodel.compose.viewModel

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        Crashes.install(this)
        val initialStyle = SystemBarStyle.dark(Color.TRANSPARENT)
        enableEdgeToEdge(initialStyle, initialStyle)
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= 29) {
            window.isNavigationBarContrastEnforced = false
        }
        UpdateJob.schedule(this)
        // Formula fonts load in the background, so the first message with LaTeX is quick.
        Thread { Formulas.init(applicationContext) }.start()
        setContent {
            val vm: RelayViewModel = viewModel()
            androidx.compose.runtime.LaunchedEffect(vm) { vm.restoreLastServer() }
            DisposableEffect(vm) {
                val manager = getSystemService(android.net.ConnectivityManager::class.java)
                val main = android.os.Handler(android.os.Looper.getMainLooper())
                val reconcile = Runnable {
                    manager.activeNetwork?.let { vm.routeChanged(it) }
                }
                val callback = object : android.net.ConnectivityManager.NetworkCallback() {
                    // A handover may briefly announce several routes, or return to the original one.
                    // Reconcile against the current default after Android has settled.
                    private fun changed() {
                        main.removeCallbacks(reconcile)
                        main.postDelayed(reconcile, 1200L)
                    }
                    override fun onAvailable(network: android.net.Network) = changed()
                    override fun onLost(network: android.net.Network) = changed()
                }
                manager.registerDefaultNetworkCallback(callback, main)
                onDispose {
                    manager.unregisterNetworkCallback(callback)
                    main.removeCallbacks(reconcile)
                }
            }
            // Status bar icons follow the theme: dark icons on light themes.
            val light = isLight(vm.theme)
            DisposableEffect(light) {
                val style = if (light) SystemBarStyle.light(Color.TRANSPARENT, Color.TRANSPARENT) else SystemBarStyle.dark(Color.TRANSPARENT)
                enableEdgeToEdge(style, style)
                if (Build.VERSION.SDK_INT >= 29) {
                    window.isNavigationBarContrastEnforced = false
                }
                ViewCompat.requestApplyInsets(window.decorView)
                onDispose {}
            }
            RelayApp(vm)
        }
    }
}
