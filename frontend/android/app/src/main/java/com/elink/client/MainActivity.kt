package com.elink.client

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.SystemBarStyle
import androidx.activity.enableEdgeToEdge
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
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
        enableEdgeToEdge(statusBarStyle = SystemBarStyle.light(android.graphics.Color.TRANSPARENT, android.graphics.Color.BLACK))
        val prefs = getSharedPreferences("device", MODE_PRIVATE)
        val id = prefs.getString("id", null) ?: Wire.newId().also {
            prefs.edit().putString("id", it).apply()
        }
        setContent {
            MaterialTheme(colorScheme = lightColorScheme(
                primary = Color(0xFF2864EA), onPrimary = Color.White,
                background = Color(0xFFF5F7FB), surface = Color.White,
                onBackground = Color(0xFF18233A), onSurface = Color(0xFF18233A),
                onSurfaceVariant = Color(0xFF63718A), outlineVariant = Color(0xFFE2E8F1),
                primaryContainer = Color(0xFFEAF1FF), onPrimaryContainer = Color(0xFF184EC3)
            )) {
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
    var onSettings by rememberSaveable { mutableStateOf(false) }
    var selectedId by rememberSaveable { mutableStateOf<String?>(null) }
    val devicesScroll = rememberLazyListState()
    val settingsScroll = rememberScrollState()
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
    var downloadPercent by remember { mutableStateOf<Int?>(null) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(lifecycle, refresh) {
        lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) {
            peers = emptyList()
            discoveryError = ""
            try {
                DiscoveryClient(local, context).discover { currentPeers, error ->
                    peers = currentPeers
                    discoveryError = error
                    if (error.isNotEmpty()) status = ""
                }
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
            } catch (e: RouteChanged) {
                e.message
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

    session?.let {
        RemoteScreen(it)
        return
    }
    BackHandler(!onSettings && selectedId != null) { selectedId = null }
    fun checkUpdate() {
        if (checkingUpdate) return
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
    }
    Scaffold(
        contentWindowInsets = WindowInsets.safeDrawing,
        bottomBar = {
            NavigationBar(containerColor = MaterialTheme.colorScheme.surface, tonalElevation = 0.dp) {
                val colors = NavigationBarItemDefaults.colors(
                    selectedIconColor = MaterialTheme.colorScheme.primary,
                    selectedTextColor = MaterialTheme.colorScheme.primary,
                    indicatorColor = MaterialTheme.colorScheme.primaryContainer
                )
                NavigationBarItem(!onSettings, onClick = {
                    if (!onSettings) selectedId = null
                    onSettings = false
                }, icon = { MonitorIcon() }, label = { Text("设备") }, colors = colors)
                NavigationBarItem(onSettings, onClick = { onSettings = true },
                    icon = { Icon(Icons.Default.Settings, null) }, label = { Text("设置") }, colors = colors)
            }
        }
    ) { padding ->
        Box(Modifier.fillMaxSize().padding(padding).consumeWindowInsets(padding)) {
            if (onSettings) {
                SettingsScreen(settingsScroll, current.orEmpty(), checkingUpdate, downloadPercent,
                    updateMessage, ::checkUpdate, onCancel = { updateJob?.cancel() })
            } else {
                DevicesScreen(
                    peers, devicesScroll, selectedId, pending, status, discoveryError,
                    onSelect = { selectedId = it },
                    onRefresh = { refresh++; status = "" },
                    onVerify = { status = ""; pending = it },
                    onCancel = { pending = null; status = "已取消验证" },
                    onOpen = { peer, control ->
                        if (pending == null && session == null && peer.connectionError == null) {
                            status = ""
                            selectedId = null
                            session = RemoteSession(activity, local, peer, control) { result ->
                                status = result
                                session = null
                            }
                        }
                    }
                )
            }
        }
    }
    if (!onSettings) return
    offeredUpdate?.let { update ->
        AlertDialog(
            onDismissRequest = { offeredUpdate = null },
            title = { Text("发现 Elink ${update.version}") },
            text = { Text("当前 $current → ${update.version} · ${update.size / 1024} KiB\nSHA-256：${update.sha256}\n\n${update.notes}",
                Modifier.verticalScroll(rememberScrollState())) },
            confirmButton = {
                TextButton(onClick = {
                    offeredUpdate = null
                    updateMessage = "正在下载安装包…"
                    downloadPercent = 0
                    checkingUpdate = true
                    updateJob = scope.launch {
                        try {
                            UpdateClient.downloadAndInstall(activity, update) { percent ->
                                downloadPercent = percent
                                if (percent == 100) updateMessage = "正在校验安装包…"
                            }
                            updateMessage = "已交给 Android 安装器继续处理"
                        } catch (e: CancellationException) {
                            updateMessage = "已取消更新"
                            throw e
                        } catch (e: Exception) {
                            updateMessage = e.message ?: "安装更新失败"
                        } finally {
                            checkingUpdate = false
                            downloadPercent = null
                        }
                    }
                }) { Text("下载并安装") }
            },
            dismissButton = { TextButton(onClick = { offeredUpdate = null }) { Text("稍后") } }
        )
    }
}
