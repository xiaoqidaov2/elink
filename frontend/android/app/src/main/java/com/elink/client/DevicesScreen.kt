package com.elink.client

import android.os.Build
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListState
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp

internal val Peer.connectionError: String?
    get() = remoteError ?: if (Build.VERSION.SDK_INT < 31) "远控需要 Android 12 或更高版本" else null

@Composable
internal fun MonitorIcon(modifier: Modifier = Modifier) {
    val color = LocalContentColor.current
    Canvas(modifier.size(24.dp)) {
        val u = size.minDimension / 24f
        drawRoundRect(color, Offset(2*u, 3*u), Size(20*u, 14*u), CornerRadius(2*u), style = Stroke(2*u))
        drawLine(color, Offset(12*u, 17*u), Offset(12*u, 21*u), 2*u)
        drawLine(color, Offset(8*u, 21*u), Offset(16*u, 21*u), 2*u, StrokeCap.Round)
    }
}

@Composable
private fun Computer(online: Boolean) {
    Surface(shape = RoundedCornerShape(12.dp), color = if (online) MaterialTheme.colorScheme.primary
        else MaterialTheme.colorScheme.onSurfaceVariant, contentColor = Color.White) {
        MonitorIcon(Modifier.padding(10.dp))
    }
}

@Composable
private fun PeerStatus(peer: Peer) {
    val (text, color) = when {
        !peer.online -> "离线" to MaterialTheme.colorScheme.onSurfaceVariant
        peer.busy -> "忙碌" to Color(0xFFA35C08)
        else -> "在线" to Color(0xFF087B50)
    }
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
        Box(Modifier.size(7.dp).background(color, CircleShape))
        Text(text, color = color, style = MaterialTheme.typography.labelLarge)
    }
}

@Composable
internal fun DevicesScreen(
    peers: List<Peer>, scroll: LazyListState, selectedId: String?, pending: Peer?,
    status: String, discoveryError: String, onSelect: (String?) -> Unit, onRefresh: () -> Unit,
    onVerify: (Peer) -> Unit, onCancel: () -> Unit, onOpen: (Peer, Boolean) -> Unit
) {
    Column(Modifier.fillMaxSize().padding(horizontal = 20.dp)) {
        Row(Modifier.fillMaxWidth().heightIn(min = 76.dp), verticalAlignment = Alignment.CenterVertically) {
            if (selectedId != null) {
                IconButton({ onSelect(null) }) { Icon(Icons.AutoMirrored.Filled.ArrowBack, "返回设备列表") }
            }
            Text(if (selectedId == null) "全部设备" else "设备详情", Modifier.weight(1f),
                style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
            if (selectedId == null) {
                IconButton(onRefresh, enabled = pending == null) { Icon(Icons.Default.Refresh, "刷新设备") }
            }
        }
        if (discoveryError.isNotBlank()) Text(discoveryError, color = MaterialTheme.colorScheme.error)
        if (status.isNotBlank()) Text(status, Modifier.padding(bottom = 12.dp),
            style = MaterialTheme.typography.bodyMedium, maxLines = 3, overflow = TextOverflow.Ellipsis)
        if (pending != null) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp)
                Text("正在验证 ${pending.name}", Modifier.weight(1f).padding(horizontal = 10.dp),
                    maxLines = 2, overflow = TextOverflow.Ellipsis)
                TextButton(onCancel) { Text("取消验证") }
            }
        }
        if (selectedId != null) {
            val peer = peers.firstOrNull { it.id == selectedId }
            if (peer == null) Text("设备已离线", color = MaterialTheme.colorScheme.onSurfaceVariant)
            else DeviceDetails(peer, pending == null, onVerify, onOpen)
            return@Column
        }
        GroupTitle("电脑 · ${peers.size}")
        if (peers.isEmpty() && discoveryError.isBlank()) {
            Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(top = 64.dp),
                horizontalAlignment = Alignment.CenterHorizontally) {
                Surface(shape = CircleShape, color = MaterialTheme.colorScheme.primaryContainer,
                    contentColor = MaterialTheme.colorScheme.primary) {
                    MonitorIcon(Modifier.padding(22.dp).size(36.dp))
                }
                Text("暂未发现设备", Modifier.padding(top = 18.dp), style = MaterialTheme.typography.titleMedium)
                Text("请在同一局域网的电脑上打开 Elink", Modifier.padding(top = 6.dp),
                    color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodyMedium)
            }
        }
        LazyColumn(state = scroll, verticalArrangement = Arrangement.spacedBy(10.dp),
            contentPadding = PaddingValues(bottom = 16.dp)) {
            items(peers, key = { it.id }) { peer ->
                Surface(onClick = { onSelect(peer.id) }, shape = RoundedCornerShape(16.dp)) {
                    Row(Modifier.fillMaxWidth().padding(16.dp), verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        Computer(peer.online)
                        Column(Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                            Text(peer.name, style = MaterialTheme.typography.titleMedium,
                                maxLines = 2, overflow = TextOverflow.Ellipsis)
                            PeerStatus(peer)
                        }
                        Icon(Icons.AutoMirrored.Filled.KeyboardArrowRight, "设备详情",
                            tint = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
        }
    }
}

@Composable
private fun DeviceDetails(peer: Peer, idle: Boolean, onVerify: (Peer) -> Unit, onOpen: (Peer, Boolean) -> Unit) {
    val reason = peer.connectionError
    Column(Modifier.verticalScroll(rememberScrollState()).padding(bottom = 16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Surface(shape = RoundedCornerShape(18.dp)) {
            Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Computer(peer.online)
                Text(peer.name, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold)
                PeerStatus(peer)
                HorizontalDivider()
                for ((name, value) in listOf("平台" to peer.platform, "地址" to peer.address)) {
                    Row(horizontalArrangement = Arrangement.spacedBy(24.dp)) {
                        Text(name, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        Text(value, Modifier.weight(1f))
                    }
                }
            }
        }
        listOfNotNull(reason, peer.unavailable).distinct().forEach {
            Text(it, color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodyMedium)
        }
        val button = Modifier.fillMaxWidth().heightIn(min = 50.dp)
        val shape = RoundedCornerShape(14.dp)
        Button({ onOpen(peer, true) }, button, enabled = idle && reason == null, shape = shape) { Text("远程控制") }
        OutlinedButton({ onOpen(peer, false) }, button, enabled = idle && reason == null, shape = shape) { Text("仅观看") }
        TextButton({ onVerify(peer) }, button, enabled = idle && peer.unavailable == null) { Text("验证连接") }
    }
}
