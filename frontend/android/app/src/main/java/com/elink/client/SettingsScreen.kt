package com.elink.client

import androidx.activity.compose.BackHandler
import androidx.compose.foundation.ScrollState
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.selection.selectableGroup
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material.icons.filled.KeyboardArrowUp
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp

@Composable
internal fun GroupTitle(title: String) {
    Text(title, Modifier.padding(start = 2.dp, bottom = 10.dp),
        style = MaterialTheme.typography.titleSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
}

@Composable
internal fun <T> ChoiceRow(
    title: String, value: T, options: List<T>, label: (T) -> String,
    enabled: Boolean = true, onSelect: (T) -> Unit
) {
    var expanded by remember(title, enabled) { mutableStateOf(false) }
    BackHandler(expanded) { expanded = false }
    Row(Modifier.fillMaxWidth().clickable(enabled = enabled) { expanded = !expanded }
        .heightIn(min = 58.dp).padding(horizontal = 16.dp, vertical = 8.dp),
        verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Text(title, Modifier.weight(1f))
        Text(label(value), color = MaterialTheme.colorScheme.onSurfaceVariant, style = MaterialTheme.typography.bodyMedium)
        Icon(if (expanded) Icons.Default.KeyboardArrowUp else Icons.Default.KeyboardArrowDown,
            null, Modifier.size(20.dp), tint = MaterialTheme.colorScheme.onSurfaceVariant)
    }
    if (expanded) Column(Modifier.selectableGroup().padding(bottom = 8.dp)) {
        for (option in options) {
            Row(Modifier.fillMaxWidth().selectable(option == value, role = Role.RadioButton) {
                expanded = false
                if (option != value) onSelect(option)
            }.heightIn(min = 48.dp).padding(horizontal = 20.dp), verticalAlignment = Alignment.CenterVertically) {
                RadioButton(selected = option == value, onClick = null)
                Text(label(option), Modifier.padding(start = 12.dp), style = MaterialTheme.typography.bodyMedium)
            }
        }
    }
}

@Composable
internal fun SwitchRow(title: String, checked: Boolean, onChange: (Boolean) -> Unit) {
    Row(Modifier.fillMaxWidth().toggleable(checked, role = Role.Switch, onValueChange = onChange)
        .heightIn(min = 58.dp).padding(horizontal = 16.dp), verticalAlignment = Alignment.CenterVertically) {
        Text(title, Modifier.weight(1f))
        Switch(checked, onCheckedChange = null)
    }
}

@Composable
internal fun OrientationRow(value: Int, onChange: (Int) -> Unit) {
    ChoiceRow("屏幕方向", value, listOf(0, 1, 2), { when (it) {
        1 -> "锁定横屏"
        2 -> "锁定竖屏"
        else -> "跟随系统"
    } }, onSelect = onChange)
}

@Composable
internal fun SettingsScreen(
    prefs: AppSettings, scroll: ScrollState, version: String, updating: Boolean, percent: Int?,
    message: String, onCheck: () -> Unit, onCancel: () -> Unit
) {
    var mode by remember { mutableStateOf(prefs.mode) }
    var fullscreen by remember { mutableStateOf(prefs.fullscreen) }
    var orientation by remember { mutableIntStateOf(prefs.orientation) }
    Column(Modifier.fillMaxSize().verticalScroll(scroll).padding(horizontal = 20.dp).padding(bottom = 20.dp)) {
        Box(Modifier.heightIn(min = 76.dp), contentAlignment = Alignment.CenterStart) {
            Text("设置", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
        }
        GroupTitle("常规")
        Surface(shape = RoundedCornerShape(16.dp)) {
            Column {
                ChoiceRow("输入模式", mode, InputMode.entries, { it.label }) { prefs.mode = it; mode = it }
                HorizontalDivider(Modifier.padding(horizontal = 16.dp))
                SwitchRow("全屏", fullscreen) { prefs.fullscreen = it; fullscreen = it }
                HorizontalDivider(Modifier.padding(horizontal = 16.dp))
                OrientationRow(orientation) { prefs.orientation = it; orientation = it }
            }
        }
        Spacer(Modifier.height(24.dp))
        GroupTitle("关于")
        Surface(shape = RoundedCornerShape(16.dp)) {
            Column(Modifier.fillMaxWidth().padding(horizontal = 16.dp)) {
                Row(Modifier.heightIn(min = 58.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("当前版本", Modifier.weight(1f))
                    Text("Elink $version", color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                HorizontalDivider()
                Row(Modifier.heightIn(min = 58.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("应用更新", Modifier.weight(1f))
                    if (updating) TextButton(onCancel) { Text("取消更新") }
                    else TextButton(onCheck) { Text("检查更新") }
                }
                if (updating) {
                    if (percent == null) LinearProgressIndicator(Modifier.fillMaxWidth())
                    else LinearProgressIndicator(progress = { percent / 100f }, modifier = Modifier.fillMaxWidth())
                }
                if (message.isNotBlank()) Text(message + (percent?.let { " $it%" } ?: ""),
                    Modifier.padding(top = 6.dp, bottom = 14.dp), color = MaterialTheme.colorScheme.onSurfaceVariant,
                    style = MaterialTheme.typography.bodyMedium)
            }
        }
    }
}
