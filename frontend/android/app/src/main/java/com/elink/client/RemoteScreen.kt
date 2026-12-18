package com.elink.client

import android.app.Activity
import android.content.pm.ActivityInfo
import android.view.ViewTreeObserver
import android.view.WindowManager
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.*
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.ui.draw.clipToBounds
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.layout
import androidx.compose.ui.unit.Constraints
import kotlin.math.max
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
    val prefs = session.prefs
    var preferred by remember(session) { mutableStateOf(prefs.mode) }
    val fallback = preferred == InputMode.TABLET_TOUCH && !session.touchAvailable
    val inputMode = if (fallback) InputMode.SCREEN_TOUCH else preferred
    var immersive by remember(session) { mutableStateOf(prefs.fullscreen) }
    var orientation by remember(session) { mutableIntStateOf(prefs.orientation) }
    var adjusting by remember { mutableStateOf(false) }
    var options by remember { mutableStateOf(false) }
    var keys by remember { mutableStateOf(false) }
    var fill by remember { mutableStateOf(false) }
    var viewport by remember(session.video, orientation) { mutableStateOf(Viewport()) }
    val bars = remember(activity) { WindowCompat.getInsetsController(activity.window, activity.window.decorView) }
    val typing = WindowInsets.ime.getBottom(LocalDensity.current) > 0
    DisposableEffect(session) {
        val window = activity.window
        val oldBehavior = bars.systemBarsBehavior
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars.hide(WindowInsetsCompat.Type.systemBars())
        val oldOrientation = activity.requestedOrientation
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        val observer = LifecycleEventObserver { _, event ->
            when (event) {
                Lifecycle.Event.ON_PAUSE -> session.foreground(false)
                Lifecycle.Event.ON_STOP -> session.foreground(false)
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
            activity.requestedOrientation = oldOrientation
            bars.systemBarsBehavior = oldBehavior
            bars.show(WindowInsetsCompat.Type.systemBars())
        }
    }
    LaunchedEffect(orientation, immersive) {
        activity.requestedOrientation = when (orientation) {
            1 -> ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE
            2 -> ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
            else -> ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
        }
        if (immersive) bars.hide(WindowInsetsCompat.Type.systemBars())
        else bars.show(WindowInsetsCompat.Type.systemBars())
    }
    BackHandler {
        when {
            typing -> canvas?.hideKeyboard()
            adjusting -> adjusting = false
            options -> options = false
            expanded -> expanded = false
            else -> session.disconnect()
        }
    }
    Box(Modifier.fillMaxSize().background(Color(0xff0b101b)).safeDrawingPadding().imePadding()) {
        session.renderer?.let { renderer ->
            key(renderer) {
                val aspect = session.video.aspect
                Box(Modifier.fillMaxSize().clipToBounds()) {
                    Box(Modifier.layout { measurable, constraints ->
                        val w = constraints.maxWidth
                        val h = constraints.maxHeight
                        val ratio = w.toFloat() / h.coerceAtLeast(1)
                        val scale = if (fill && ratio > 0) Viewport(max(ratio/aspect, aspect/ratio)) else viewport
                        val rect = scale.bounds(w, h, aspect)
                        val child = measurable.measure(Constraints.fixed(rect.width, rect.height))
                        layout(w,h) { child.place(rect.left, rect.top) }
                    }) {
                        AndroidView(factory = { renderer }, modifier = Modifier.fillMaxSize())
                        if (session.controlling && !adjusting && !options) {
                            AndroidView(factory = { context ->
                                RemoteCanvas(context, session).also { view ->
                                    canvas = view
                                    view.post { view.requestFocus() }
                                }
                            }, update = { it.geometry = session.video; it.inputMode = inputMode }, modifier = Modifier.fillMaxSize())
                        }
                    }
                    if (adjusting) Box(Modifier.fillMaxSize().pointerInput(aspect) {
                        detectTransformGestures { center, pan, scale, _ ->
                            viewport = viewport.transform(size.width, size.height, aspect, center.x, center.y, pan.x, pan.y, scale)
                        }
                    })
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
                        TextButton({ expanded = !expanded; options = false; adjusting = false }) {
                            Text(if (expanded) "收起" else "${session.status}  ▾", color = Color.White)
                        }
                        if (expanded) {
                            if (session.controlling) {
                                TextButton({
                                    preferred = InputMode.entries[(preferred.ordinal + 1) % InputMode.entries.size]
                                    prefs.mode = preferred
                                }) { Text(inputMode.label, color = Color.White) }
                            }
                            TextButton({ options = !options; adjusting = false }) { Text("画面与声音", color = Color.White) }
                            TextButton({ adjusting = !adjusting; options = false; fill = false }) {
                                Text(if (adjusting) "完成缩放" else "缩放平移", color = Color.White)
                            }
                            TextButton({ viewport = Viewport(); fill = !fill; adjusting = false }) {
                                Text(if (fill) "适应窗口" else "填充窗口", color = Color.White)
                            }
                            TextButton({ immersive = !immersive; prefs.fullscreen = immersive }) {
                                Text(if (immersive) "退出全屏" else "全屏", color = Color.White)
                            }
                            TextButton({
                                orientation = (orientation + 1) % 3
                                prefs.orientation = orientation
                            }) {
                                Text(when (orientation) {
                                    1 -> "锁定横屏"
                                    2 -> "锁定竖屏"
                                    else -> "跟随系统"
                                }, color = Color.White)
                            }
                            if (session.controlling) {
                                TextButton({ keys = !keys }) { Text("虚拟按键", color = Color.White) }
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
                if (fallback && session.controlling) Text(session.touchError.ifBlank { "电脑不支持平板触控，已使用屏幕触控" },
                    Modifier.background(Color.Black), color = Color.White)
                if (adjusting) Text("双指缩放、滑动平移，完成后恢复远控", Modifier.background(Color.Black), color = Color.White)
                if (expanded && options) MediaPanel(session)
                if (expanded && keys && session.controlling && !adjusting && !options) KeyStrip(session.input)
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

@Composable
private fun MediaPanel(session: RemoteSession) {
    Surface(Modifier.widthIn(max = 440.dp).padding(6.dp), shape = RoundedCornerShape(16.dp)) {
        Column(Modifier.verticalScroll(rememberScrollState()).padding(14.dp)) {
            Text("协商画质 · ${session.actual.summary}", style = MaterialTheme.typography.titleSmall)
            if (session.runtimeInfo.isNotBlank()) Text(session.runtimeInfo, style = MaterialTheme.typography.bodySmall)
            Text(session.metrics, style = MaterialTheme.typography.bodySmall)
            if (session.canAdjust) {
                val q = session.quality
                @Composable fun choices(name: String, values: List<Int>, selected: Int, change: (Int) -> DisplaySettings) {
                    Row(Modifier.horizontalScroll(rememberScrollState()), verticalAlignment = Alignment.CenterVertically) {
                        Text(name)
                        for (v in values) if (session.supports(change(v))) {
                            TextButton({ session.configure(change(v)) }, enabled = !session.applying) {
                                Text((if (v == selected) "✓" else "") + if (v == 0) "自动" else v.toString())
                            }
                        }
                    }
                }
                choices("分辨率 p", DisplaySettings.heights, q.height) { q.copy(height = it) }
                choices("帧率 fps", DisplaySettings.rates, q.fps) { q.copy(fps = it) }
                choices("码率 kbps", DisplaySettings.bitrates, q.rate) { q.copy(rate = it) }
                if (session.qualityStatus.isNotEmpty()) Text(session.qualityStatus)
            } else Text("电脑未开放实时画质调整")
            Text(session.sound)
            if (session.canPlay) Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton({ session.changeVolume(if (session.volume == 0) 100 else 0) }) {
                    Text(if (session.volume == 0) "开启声音" else "静音")
                }
                Slider(session.volume.toFloat(), { session.changeVolume(it.toInt()) }, Modifier.weight(1f), valueRange = 0f..100f)
            }
        }
    }
}
