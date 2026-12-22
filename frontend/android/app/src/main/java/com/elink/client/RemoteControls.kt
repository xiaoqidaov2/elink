package com.elink.client

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectDragGestures
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.IntOffset
import androidx.compose.ui.unit.dp
import kotlin.math.roundToInt

/** Fractions of the space left after insets, outer margin and the entire touch target. */
internal data class BallPosition(val x: Float = 1f, val y: Float = 1f) {
    private fun limit(value: Float) = if (value.isFinite()) value.coerceIn(0f, 1f) else 1f
    fun bounded() = BallPosition(limit(x), limit(y))
    fun offset(maxX: Int, maxY: Int) = IntOffset(
        (limit(x) * maxX.coerceAtLeast(0)).roundToInt(),
        (limit(y) * maxY.coerceAtLeast(0)).roundToInt()
    )
    fun move(dx: Float, dy: Float, maxX: Int, maxY: Int) = BallPosition(
        if (maxX > 0) x + dx / maxX else x,
        if (maxY > 0) y + dy / maxY else y
    ).bounded()
}

internal enum class ControlPage(val title: String) {
    PICTURE("画面"), DISPLAY("显示"), INPUT("输入"), SOUND("声音");

    companion object {
        fun available(controlling: Boolean) = entries.filter { controlling || it != INPUT }
    }
}

internal enum class ControlLayer { VIDEO, PANEL, KEYS, ZOOM }

internal class RemoteControlsState {
    var page by mutableStateOf(ControlPage.PICTURE)
        private set
    var layer by mutableStateOf(ControlLayer.VIDEO)
        private set
    var volumeBeforeMute = 100
    val panelOpen get() = layer == ControlLayer.PANEL || layer == ControlLayer.KEYS
    fun canvasEnabled(controlling: Boolean) = controlling && layer == ControlLayer.VIDEO
    fun show(next: ControlPage) { page = next; layer = ControlLayer.PANEL }
    fun keys() { if (page == ControlPage.INPUT && panelOpen) layer = ControlLayer.KEYS }
    fun zoom() { layer = ControlLayer.ZOOM }
    fun close() { layer = ControlLayer.VIDEO }
    fun back(typing: Boolean, hideKeyboard: () -> Unit, disconnect: () -> Unit) {
        when {
            typing -> hideKeyboard()
            layer == ControlLayer.KEYS -> show(ControlPage.INPUT)
            layer != ControlLayer.VIDEO -> close()
            else -> disconnect()
        }
    }
}

@Composable
internal fun FloatingControl(prefs: AppSettings, onOpen: () -> Unit) {
    var saved by remember(prefs) { mutableStateOf(prefs.ball) }
    BoxWithConstraints(Modifier.fillMaxSize().padding(12.dp)) {
        val diameter = 52.dp
        val pixels = with(LocalDensity.current) { diameter.roundToPx() }
        val maxX = (constraints.maxWidth - pixels).coerceAtLeast(0)
        val maxY = (constraints.maxHeight - pixels).coerceAtLeast(0)
        // Resizing (including IME insets) cancels a drag, never rewrites the saved position.
        var drag by remember(maxX, maxY) { mutableStateOf<BallPosition?>(null) }
        Surface(
            modifier = Modifier.absoluteOffset { (drag ?: saved).offset(maxX, maxY) }.size(diameter)
                .pointerInput(maxX, maxY) {
                    detectDragGestures(
                        onDragEnd = {
                            drag?.let { saved = it; prefs.ball = it }
                            drag = null
                        },
                        onDragCancel = { drag = null }
                    ) { change, delta ->
                        change.consume()
                        drag = (drag ?: saved).move(delta.x, delta.y, maxX, maxY)
                    }
                },
            shape = CircleShape, color = Color(0xDD1D2D48), contentColor = Color.White, shadowElevation = 4.dp
        ) {
            Box(Modifier.fillMaxSize().clickable(role = Role.Button, onClick = onOpen), contentAlignment = Alignment.Center) {
                Icon(Icons.Default.Settings, "远控设置")
            }
        }
    }
}

@Composable
internal fun RemotePanel(session: RemoteSession, state: RemoteControlsState, content: @Composable (ControlPage) -> Unit) {
    val pages = ControlPage.available(session.controlling)
    val page = state.page.takeIf { it in pages } ?: ControlPage.PICTURE
    BoxWithConstraints(Modifier.fillMaxSize()) {
        val side = maxWidth > maxHeight
        Box(Modifier.fillMaxSize().background(Color(0x66000000)).clickable(
            interactionSource = remember { MutableInteractionSource() }, indication = null,
            onClickLabel = "收起设置", onClick = state::close
        ))
        val placement = if (side) {
            Modifier.align(Alignment.CenterEnd).fillMaxHeight().width(minOf(396.dp, maxWidth * 0.75f))
        } else {
            Modifier.align(Alignment.BottomCenter).fillMaxWidth().height(minOf(488.dp, maxHeight * 0.84f))
        }
        Surface(modifier = placement, shape = if (side) RoundedCornerShape(topStart = 22.dp, bottomStart = 22.dp)
            else RoundedCornerShape(topStart = 22.dp, topEnd = 22.dp)) {
            Column {
                Row(Modifier.fillMaxWidth().padding(start = 18.dp, end = 6.dp, top = 6.dp, bottom = 4.dp),
                    verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text(session.peer.name, style = MaterialTheme.typography.titleMedium,
                            fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        Text(session.status, style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant, maxLines = 1)
                    }
                    IconButton(state::close) { Icon(Icons.Default.Close, "关闭设置") }
                }
                TabRow(selectedTabIndex = pages.indexOf(page), containerColor = Color.Transparent) {
                    for (item in pages) {
                        Tab(selected = item == page, onClick = { state.show(item) },
                            text = { Text(item.title, maxLines = 1) })
                    }
                }
                key(page, state.layer) {
                    Column(Modifier.weight(1f).fillMaxWidth().verticalScroll(rememberScrollState())
                        .padding(vertical = 6.dp)) { content(page) }
                }
                HorizontalDivider()
                Row(Modifier.fillMaxWidth().padding(horizontal = 12.dp, vertical = 6.dp),
                    horizontalArrangement = Arrangement.spacedBy(8.dp, Alignment.End)) {
                    if (session.controlling) {
                        TextButton({ session.watchOnly(); state.close() }) { Text("退出控制") }
                    }
                    TextButton(session::disconnect) { Text("断开连接", color = MaterialTheme.colorScheme.error) }
                }
            }
        }
    }
}

@Composable
internal fun PicturePage(session: RemoteSession) {
    if (session.canAdjust) {
        val q = session.quality
        @Composable fun choice(title: String, values: List<Int>, selected: Int, suffix: String,
                               change: (Int) -> DisplaySettings) {
            val options = values.filter { session.supports(change(it)) }
            ChoiceRow(title, selected, options, { if (it == 0) "自动" else "$it$suffix" },
                enabled = !session.applying && options.isNotEmpty()) { session.configure(change(it)) }
        }
        choice("分辨率", DisplaySettings.heights, q.height, "p") { q.copy(height = it) }
        choice("帧率", DisplaySettings.rates, q.fps, " fps") { q.copy(fps = it) }
        choice("码率", DisplaySettings.bitrates, q.rate, " kbps") { q.copy(rate = it) }
    }
    Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        if (!session.canAdjust) Text("电脑未开放实时画质调整")
        if (session.qualityStatus.isNotBlank()) Text(session.qualityStatus, color = MaterialTheme.colorScheme.primary)
        Text("实际画质 · ${session.actual.summary}", style = MaterialTheme.typography.titleSmall)
        for (info in listOf(session.runtimeInfo, session.metrics)) {
            if (info.isNotBlank()) Text(info, style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
internal fun SoundPage(session: RemoteSession, state: RemoteControlsState) {
    Text(session.sound, Modifier.padding(16.dp), color = MaterialTheme.colorScheme.onSurfaceVariant)
    if (!session.canPlay) return
    SwitchRow("静音", session.volume == 0) { mute ->
        if (mute) state.volumeBeforeMute = session.volume
        session.changeVolume(if (mute) 0 else state.volumeBeforeMute)
    }
    Column(Modifier.padding(horizontal = 16.dp)) {
        Text("音量 · ${session.volume}%")
        Slider(session.volume.toFloat(), { value ->
            if (value.roundToInt() == 0 && session.volume > 0) state.volumeBeforeMute = session.volume
            session.changeVolume(value.roundToInt())
        }, valueRange = 0f..100f)
    }
}

@Composable
internal fun InputPage(
    session: RemoteSession, state: RemoteControlsState, preferred: InputMode, actual: InputMode,
    onMode: (InputMode) -> Unit, onKeyboard: () -> Unit
) {
    if (!session.controlling) return
    if (state.layer == ControlLayer.KEYS) {
        VirtualKeys(session.input)
        return
    }
    ChoiceRow("输入模式", preferred, InputMode.entries, { it.label }, onSelect = onMode)
    if (preferred != actual) {
        Text(session.touchError.ifBlank { "电脑不支持平板触控" } + " · 当前使用${actual.label}",
            Modifier.padding(horizontal = 16.dp, vertical = 4.dp),
            style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
    Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp, vertical = 6.dp),
        verticalArrangement = Arrangement.spacedBy(8.dp)) {
        FilledTonalButton(onKeyboard, Modifier.fillMaxWidth(), enabled = session.textAllowed,
            colors = ButtonDefaults.filledTonalButtonColors(containerColor = MaterialTheme.colorScheme.primaryContainer,
                contentColor = MaterialTheme.colorScheme.primary)) {
            Text(if (session.textAllowed) "打开软键盘" else "对端不支持文本输入")
        }
        OutlinedButton(state::keys, Modifier.fillMaxWidth()) { Text("虚拟按键") }
    }
}

@Composable
private fun VirtualKeys(input: InputChannel) {
    val modifiers = remember { mutableStateListOf<Int>() }
    val rows = remember { listOf(
        listOf("Ctrl" to 17, "Shift" to 16, "Alt" to 18),
        listOf("A" to 65, "C" to 67, "V" to 86, "Z" to 90),
        listOf("Esc" to 27, "Tab" to 9, "Enter" to 13),
        listOf("退格" to 8, "Del" to 46),
        listOf("←" to 37, "↑" to 38, "↓" to 40, "→" to 39)
    ) }
    Column(Modifier.padding(horizontal = 14.dp, vertical = 8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        for (row in rows) Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
            for ((name, vk) in row) {
                Surface(onClick = {
                    if (vk in 16..18) {
                        if (!modifiers.remove(vk)) modifiers.add(vk)
                    } else {
                        modifiers.forEach { input.key(it, true) }
                        input.tapKey(vk)
                        modifiers.asReversed().forEach { input.key(it, false) }
                        modifiers.clear()
                    }
                }, modifier = Modifier.weight(1f), shape = RoundedCornerShape(10.dp),
                    color = if (vk in modifiers) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.primaryContainer) {
                    Box(Modifier.heightIn(min = 48.dp), contentAlignment = Alignment.Center) { Text(name) }
                }
            }
        }
    }
}
