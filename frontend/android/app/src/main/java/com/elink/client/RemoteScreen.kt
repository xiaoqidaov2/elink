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
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalWindowInfo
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
    val controls = remember(session) { RemoteControlsState() }
    var keyboardRequested by remember(session) { mutableStateOf(false) }
    var canvas by remember { mutableStateOf<RemoteCanvas?>(null) }
    val prefs = session.prefs
    var preferred by remember(session) { mutableStateOf(prefs.mode) }
    val fallback = preferred == InputMode.TABLET_TOUCH && !session.touchAvailable
    val inputMode = if (fallback) InputMode.SCREEN_TOUCH else preferred
    var orientation by remember(session) { mutableIntStateOf(prefs.orientation) }
    val adjusting = controls.layer == ControlLayer.ZOOM
    var fill by remember { mutableStateOf(false) }
    var viewport by remember(session.video, orientation) { mutableStateOf(Viewport()) }
    val bars = remember(activity) { WindowCompat.getInsetsController(activity.window, activity.window.decorView) }
    val typing = WindowInsets.ime.getBottom(LocalDensity.current) > 0
    DisposableEffect(session) {
        val window = activity.window
        val oldBehavior = bars.systemBarsBehavior
        val oldStatusIcons = bars.isAppearanceLightStatusBars
        bars.isAppearanceLightStatusBars = false
        bars.systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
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
            bars.isAppearanceLightStatusBars = oldStatusIcons
            bars.show(WindowInsetsCompat.Type.systemBars())
        }
    }
    LaunchedEffect(orientation) {
        activity.requestedOrientation = when (orientation) {
            1 -> ActivityInfo.SCREEN_ORIENTATION_LANDSCAPE
            2 -> ActivityInfo.SCREEN_ORIENTATION_PORTRAIT
            else -> ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED
        }
    }
    // Reapply after rotation, focus return or IME dismissal without fighting a transient swipe.
    val focused = LocalWindowInfo.current.isWindowFocused
    LaunchedEffect(focused, LocalConfiguration.current.orientation, typing) {
        if (focused && !typing) bars.hide(WindowInsetsCompat.Type.systemBars())
    }
    LaunchedEffect(session.controlling) {
        if (!session.controlling) {
            keyboardRequested = false
            if (controls.panelOpen && controls.page == ControlPage.INPUT) controls.show(ControlPage.PICTURE)
        }
    }
    BackHandler {
        controls.back(typing, { canvas?.hideKeyboard() }, session::disconnect)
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
                        if (controls.canvasEnabled(session.controlling)) {
                            AndroidView(
                                factory = { context ->
                                    RemoteCanvas(context, session).also { view ->
                                        canvas = view
                                        view.post {
                                            if (view.isAttachedToWindow && canvas === view &&
                                                controls.canvasEnabled(session.controlling)) {
                                                view.requestFocus()
                                                if (keyboardRequested) {
                                                    keyboardRequested = false
                                                    view.showKeyboard()
                                                }
                                            }
                                        }
                                    }
                                },
                                modifier = Modifier.fillMaxSize(),
                                onRelease = { if (canvas === it) canvas = null },
                                update = { it.geometry = session.video; it.inputMode = inputMode }
                            )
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
                CircularProgressIndicator()
                TextButton(session::disconnect) { Text("取消连接", color = Color.White) }
            }
        } else if (adjusting) {
            Surface(Modifier.align(Alignment.BottomCenter).padding(12.dp),
                shape = RoundedCornerShape(20.dp), color = Color(0xE51D2D48), contentColor = Color.White) {
                Row(Modifier.padding(start = 16.dp, end = 6.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("双指缩放，滑动平移", Modifier.weight(1f, fill = false), style = MaterialTheme.typography.bodyMedium)
                    TextButton(controls::close) { Text("完成缩放", color = Color.White) }
                }
            }
        } else if (controls.panelOpen) {
            RemotePanel(session, controls) { page ->
                when (page) {
                    ControlPage.PICTURE -> PicturePage(session)
                    ControlPage.DISPLAY -> {
                        val fit = when {
                            fill -> "填充窗口"
                            viewport != Viewport() -> "自定义缩放"
                            else -> "适应窗口"
                        }
                        ChoiceRow("画面比例", fit, listOf("适应窗口", "填充窗口"), { it }) {
                            fill = it == "填充窗口"
                            viewport = Viewport()
                        }
                        TextButton({ fill = false; controls.zoom() }, Modifier.padding(horizontal = 6.dp)) {
                            Text("缩放平移")
                        }
                        OrientationRow(orientation) { orientation = it; prefs.orientation = it }
                    }
                    ControlPage.INPUT -> InputPage(session, controls, preferred, inputMode,
                        onMode = { preferred = it; prefs.mode = it },
                        onKeyboard = {
                            if (session.textAllowed) {
                                keyboardRequested = true
                                controls.close()
                            }
                        }
                    )
                    ControlPage.SOUND -> SoundPage(session, controls)
                }
            }
        } else {
            FloatingControl(prefs) {
                canvas?.cancelInput()
                keyboardRequested = false
                val page = controls.page.takeIf { it in ControlPage.available(session.controlling) }
                controls.show(page ?: ControlPage.PICTURE)
            }
        }
    }
}

@Composable
private fun OrientationRow(value: Int, onChange: (Int) -> Unit) {
    ChoiceRow("屏幕方向", value, listOf(0, 1, 2), { when (it) {
        1 -> "锁定横屏"
        2 -> "锁定竖屏"
        else -> "跟随系统"
    } }, onSelect = onChange)
}
