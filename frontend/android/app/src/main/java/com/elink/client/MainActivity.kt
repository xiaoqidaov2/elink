package com.elink.client

import android.os.Build
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.repeatOnLifecycle
import java.io.IOException
import java.net.SocketTimeoutException
import kotlinx.coroutines.*

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val prefs = getSharedPreferences("device", MODE_PRIVATE)
        val id = prefs.getString("id", null) ?: Wire.newId().also {
            prefs.edit().putString("id", it).apply()
        }
        setContent {
            MaterialTheme(colorScheme = lightColorScheme(primary = Color(0xFF285BE5))) {
                Devices(id)
            }
        }
    }
}

@Composable
private fun Devices(local: String) {
    var session by remember { mutableStateOf<RemoteSession?>(null) }
    var status by remember { mutableStateOf("") }
    val activity = LocalContext.current as MainActivity
    session?.let {
        RemoteScreen(it)
        return
    }
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    val context = LocalContext.current.applicationContext
    var refresh by remember { mutableIntStateOf(0) }
    var peers by remember { mutableStateOf(emptyList<Peer>()) }
    var pending by remember { mutableStateOf<Peer?>(null) }
    var discoveryError by remember { mutableStateOf("") }
    var updateMessage by remember { mutableStateOf("") }
    var offeredUpdate by remember { mutableStateOf<AndroidUpdate?>(null) }
    var updateJob by remember { mutableStateOf<Job?>(null) }
    val current = remember { activity.packageManager.getPackageInfo(activity.packageName, 0).versionName }
    var checkingUpdate by remember { mutableStateOf(false) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(lifecycle, refresh) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            peers = emptyList()
            discoveryError = ""
            try {
                DiscoveryClient(local, context).discover { peers = it }
            } catch (e: SecurityException) {
                discoveryError = "未获局域网访问权限"
            } catch (e: IOException) {
                discoveryError = "无法发现设备，请检查局域网连接"
            } finally {
                pending = null
                peers = emptyList()
            }
        }
    }
    LaunchedEffect(lifecycle, pending) {
        val peer = pending ?: return@LaunchedEffect
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            val result = try {
                SessionClient(local).verify(peer)
                "信令握手成功"
            } catch (_: TimeoutCancellationException) {
                "连接验证超时"
            } catch (e: CancellationException) {
                throw e
            } catch (_: SocketTimeoutException) {
                "连接验证超时"
            } catch (_: SecurityException) {
                "未获局域网访问权限"
            } catch (e: IllegalStateException) {
                e.message ?: "对端拒绝验证"
            } catch (_: IOException) {
                "连接失败或对端已断开"
            } catch (_: RuntimeException) {
                "信令确认无效"
            }
            ensureActive()
            if (pending == peer) {
                status = "${peer.name}：$result"
                pending = null
            }
        }
    }

    Surface(Modifier.fillMaxSize()) {
        Column(Modifier.safeDrawingPadding().padding(horizontal = 20.dp)) {
            Row(Modifier.fillMaxWidth().height(64.dp), verticalAlignment = Alignment.CenterVertically) {
                Text("Elink $current", style = MaterialTheme.typography.headlineSmall, color = MaterialTheme.colorScheme.primary)
                Spacer(Modifier.weight(1f))
                TextButton(enabled = !checkingUpdate, onClick = {
                    checkingUpdate = true
                    updateMessage = "正在检查更新…"
                    updateJob = scope.launch {
                        try {
                            offeredUpdate = UpdateClient.check(activity)
                            updateMessage = if (offeredUpdate == null) "当前已是最新版本" else ""
                        } catch (e: CancellationException) {
                            updateMessage = "已取消更新"
                            throw e
                        } catch (e: Exception) {
                            updateMessage = e.message ?: "检查更新失败"
                        } finally {
                            checkingUpdate = false
                        }
                    }
                }) { Text(if (checkingUpdate) "检查中" else "检查更新") }
                IconButton(onClick = { refresh++; status = "" }, enabled = pending == null) {
                    Icon(Icons.Default.Refresh, contentDescription = "刷新设备")
                }
            }
            Text("局域网设备", style = MaterialTheme.typography.titleMedium)
            if (discoveryError.isNotEmpty()) Text(discoveryError, color = MaterialTheme.colorScheme.error)
            if (status.isNotEmpty()) Text(status, Modifier.padding(vertical = 12.dp))
            if (checkingUpdate) TextButton({ updateJob?.cancel() }) { Text("取消更新") }
            if (updateMessage.isNotEmpty()) Text(updateMessage, Modifier.padding(vertical = 6.dp),
                color = MaterialTheme.colorScheme.onSurfaceVariant)
            pending?.let { target ->
                Row(verticalAlignment = Alignment.CenterVertically) {
                    CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp)
                    Text("正在验证 ${target.name}", Modifier.weight(1f).padding(12.dp), maxLines = 2)
                    TextButton(onClick = { pending = null; status = "已取消验证" }) { Text("取消") }
                }
            }
            if (peers.isEmpty() && discoveryError.isEmpty()) {
                Text("暂未发现设备", Modifier.padding(vertical = 24.dp), color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            LazyColumn {
                items(peers, key = { it.id }) { peer ->
                    val reason = peer.remoteError ?: if (Build.VERSION.SDK_INT < 31) "远控需要 Android 12 或更高版本" else null
                    Column(Modifier.fillMaxWidth().padding(vertical = 12.dp)) {
                        Row(verticalAlignment = Alignment.CenterVertically) {
                            Column(Modifier.weight(1f)) {
                                Text(peer.name, style = MaterialTheme.typography.titleMedium,
                                    maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text("${peer.address} · ${reason ?: "在线"}", style = MaterialTheme.typography.bodySmall)
                            }
                            TextButton(enabled = pending == null && peer.unavailable == null,
                                onClick = { status = ""; pending = peer }) { Text("验证连接") }
                        }
                        if (reason == null) {
                            fun open(control: Boolean) {
                                if (pending != null || session != null) return
                                status = ""
                                session = RemoteSession(activity, local, peer, control) { result ->
                                    status = result
                                    session = null
                                }
                            }
                            Row(Modifier.fillMaxWidth().padding(top = 10.dp), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                                OutlinedButton({ open(false) }, Modifier.weight(1f), enabled = pending == null) { Text("仅观看") }
                                Button({ open(true) }, Modifier.weight(1f), enabled = pending == null) { Text("远程控制") }
                            }
                        }
                    }
                    HorizontalDivider()
                }
            }
        }
    }
    offeredUpdate?.let { update ->
        AlertDialog(
            onDismissRequest = { offeredUpdate = null },
            title = { Text("发现 Elink ${update.version}") },
            text = { Text("当前 $current → ${update.version} · ${update.size / 1024} KiB\nSHA-256：${update.sha256}\n\n${update.notes}",
                Modifier.verticalScroll(rememberScrollState())) },
            confirmButton = {
                TextButton(onClick = {
                    offeredUpdate = null
                    updateMessage = "正在下载并校验安装包…"
                    checkingUpdate = true
                    updateJob = scope.launch {
                        try {
                            UpdateClient.downloadAndInstall(activity, update)
                            updateMessage = "已交给 Android 安装器继续处理"
                        } catch (e: CancellationException) {
                            updateMessage = "已取消更新"
                            throw e
                        } catch (e: Exception) {
                            updateMessage = e.message ?: "安装更新失败"
                        } finally {
                            checkingUpdate = false
                        }
                    }
                }) { Text("下载并安装") }
            },
            dismissButton = { TextButton(onClick = { offeredUpdate = null }) { Text("稍后") } }
        )
    }
}
