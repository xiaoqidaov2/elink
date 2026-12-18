package com.elink.client

import android.app.Activity
import android.view.ViewTreeObserver
import android.view.WindowManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.*
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner

@Composable
internal fun RemoteScreen(session: RemoteSession) {
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val activity = LocalContext.current as Activity
    var expanded by remember { mutableStateOf(false) }
    var canvas by remember { mutableStateOf<RemoteCanvas?>(null) }
    val typing = WindowInsets.ime.getBottom(LocalDensity.current) > 0
    DisposableEffect(session) {
        val window = activity.window
        val bars = WindowCompat.getInsetsController(window, window.decorView)
        val oldBehavior = bars.systemBarsBehavior
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars.hide(WindowInsetsCompat.Type.systemBars())
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_PAUSE -> session.foreground(false)
                Lifecycle.Event.ON_STOP -> session.disconnect()
                Lifecycle.Event.ON_RESUME -> session.foreground(activity.hasWindowFocus())
                else -> Unit
            }
        }
        // The canvas is removed on focus loss; listen on the stable window for re-entry.
        val focus = ViewTreeObserver.OnWindowFocusChangeListener { focused ->
            session.foreground(focused && lifecycle.currentState.isAtLeast(Lifecycle.State.RESUMED))
        }
        window.decorView.viewTreeObserver.addOnWindowFocusChangeListener(focus)
        lifecycle.addObserver(observer)
        session.start()
        onDispose {
            window.decorView.viewTreeObserver.removeOnWindowFocusChangeListener(focus)
            lifecycle.removeObserver(observer)
            session.dispose()
            window.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            bars.systemBarsBehavior = oldBehavior
            bars.show(WindowInsetsCompat.Type.systemBars())
        }
    }
    BackHandler {
        when {
            typing -> canvas?.hideKeyboard()
            expanded -> expanded = false
            else -> session.disconnect()
        }
    }
    Box(Modifier.fillMaxSize().background(Color(0xff0b101b)).safeDrawingPadding().imePadding()) {
        session.renderer?.let { renderer ->
            key(renderer) {
                Box(Modifier.align(Alignment.Center).fillMaxSize(), contentAlignment = Alignment.Center) {
                    Box(Modifier.aspectRatio(session.video.aspect)) {
                        AndroidView(factory = { renderer }, modifier = Modifier.fillMaxSize())
                        if (session.controlling) {
                            AndroidView(factory = { context ->
                                RemoteCanvas(context, session).also { view ->
                                    canvas = view
                                    view.post { view.requestFocus() }
                                }
                            }, update = { it.geometry = session.video }, modifier = Modifier.fillMaxSize())
                        }
                    }
                }
            }
        }
        if (!session.showing) {
            Column(Modifier.align(Alignment.Center).verticalScroll(rememberScrollState()).padding(16.dp),
                horizontalAlignment = Alignment.CenterHorizontally, verticalArrangement = Arrangement.spacedBy(14.dp)) {
                Text(session.peer.name, color = Color.White, style = MaterialTheme.typography.titleLarge)
                Text(session.status, color = Color(0xffb4c7e9))
                if (session.code.isNotEmpty()) {
                    Text(session.code, color = Color.White, style = MaterialTheme.typography.headlineLarge)
                    Text("请核对电脑上显示的连接码，再允许共享", color = Color.White)
                    if (!session.confirmed) Button(session::confirm) { Text("核对码一致") }
                } else CircularProgressIndicator()
                TextButton(session::disconnect) { Text("取消连接", color = Color.White) }
            }
        } else {
            Column(Modifier.align(Alignment.TopCenter).padding(6.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                Surface(shape = RoundedCornerShape(24.dp), color = Color(0xe5202b3e), contentColor = Color.White) {
                    Row(Modifier.horizontalScroll(rememberScrollState()), verticalAlignment = Alignment.CenterVertically) {
                        TextButton({ expanded = !expanded }) {
                            Text(if (expanded) "收起" else "${session.status}  ▾", color = Color.White)
                        }
                        if (expanded) {
                            if (session.controlling) {
                                TextButton({ if (typing) canvas?.hideKeyboard() else canvas?.showKeyboard() }, enabled = session.textAllowed) {
                                    Text(when {
                                        !session.textAllowed -> "不支持文本"
                                        typing -> "收键盘"
                                        else -> "键盘"
                                    }, color = Color.White)
                                }
                                TextButton(session::watchOnly) { Text("退出控制", color = Color.White) }
                            }
                            TextButton(session::disconnect) { Text("断开", color = Color(0xffffa99d)) }
                        }
                    }
                }
                if (expanded && session.controlling) KeyStrip(session.input)
            }
        }
    }
}

@Composable
private fun KeyStrip(input: InputChannel) {
    val modifiers = remember { mutableStateListOf<Int>() }
    val keys = remember { listOf("Ctrl" to 17, "Shift" to 16, "Alt" to 18, "A" to 65, "C" to 67,
        "V" to 86, "Z" to 90, "Esc" to 27, "Tab" to 9, "Enter" to 13, "退格" to 8, "Del" to 46,
        "←" to 37, "↑" to 38, "↓" to 40, "→" to 39) }
    Row(Modifier.padding(top = 5.dp).background(Color(0xe5202b3e), RoundedCornerShape(16.dp))
        .horizontalScroll(rememberScrollState())) {
        for ((label, vk) in keys) {
            TextButton(onClick = {
                if (vk in 16..18) {
                    if (!modifiers.remove(vk)) modifiers.add(vk)
                } else {
                    modifiers.forEach { input.key(it, true) }
                    input.tapKey(vk)
                    modifiers.asReversed().forEach { input.key(it, false) }
                    modifiers.clear()
                }
            }) { Text(label, color = if (vk in modifiers) Color(0xff79baff) else Color.White) }
        }
    }
}
