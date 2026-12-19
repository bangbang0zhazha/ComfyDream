package io.github.xororz.localdream.ui.screens

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.widget.Toast
import androidx.compose.foundation.gestures.detectVerticalDragGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Link
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Checkbox
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import io.github.xororz.localdream.data.RemoteConnectResult
import io.github.xororz.localdream.data.RemoteRepository
import io.github.xororz.localdream.remote.RemoteApiClient
import io.github.xororz.localdream.remote.RemoteProtocol
import kotlinx.coroutines.launch
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * ComfyDream "Smart Connect" dialog.
 *
 * Keeps the Local Dream visual language (Material You colors, Material3
 * components) while adding the old standalone client's dual-address feature:
 * a LAN address and a Tailscale address, probed in order — whoever answers
 * the host control API first wins. Every probe is appended to an on-screen
 * log (copyable) and to logcat, so connection problems are diagnosable.
 */
@Composable
fun SmartConnectDialog(
    repository: RemoteRepository,
    onDismiss: () -> Unit,
) {
    val context = LocalContext.current
    val scope = rememberCoroutineScope()

    val prefs = remember {
        context.getSharedPreferences("smart_connect", Context.MODE_PRIVATE)
    }
    // 不预置任何地址：由使用者在智能连接里填自己的电脑 IP / Tailscale 地址。
    var lan by remember {
        mutableStateOf(prefs.getString("lan", "") ?: "")
    }
    var tailscale by remember {
        mutableStateOf(prefs.getString("tailscale", "") ?: "")
    }
    var auto by remember { mutableStateOf(prefs.getBoolean("auto", true)) }
    var busy by remember { mutableStateOf(false) }
    var status by remember { mutableStateOf("") }
    val log = remember { mutableStateListOf<String>() }

    fun addLog(line: String) {
        val time = SimpleDateFormat("HH:mm:ss", Locale.getDefault()).format(Date())
        log.add("[$time] $line")
        android.util.Log.i("SmartConnect", line)
    }

    suspend fun probeAndConnect(host: String, kind: String): Boolean {
        addLog("探测 $host:${RemoteProtocol.CONTROL_PORT} ...")
        val info = RemoteApiClient(host).fetchInfo()
        if (info == null) {
            addLog("  ✗ 无响应")
            return false
        }
        addLog("  ✓ 可连接：${info.deviceName.ifBlank { host }}")
        // 探活成功即建立连接并保存，不等待模型目录（ComfyUI 忙时 /models 很慢）；
        // 目录由屏幕后台异步刷新。这样智能连接可以秒级识别可用地址。
        when (val result = repository.connectFast(host, info.deviceName)) {
            is RemoteConnectResult.Success -> {
                addLog("已连接：${result.deviceName}（$host）")
                prefs.edit()
                    .putString("last", host)
                    .putString("last_kind", kind)
                    .apply()
                // 目录后台刷新，不阻塞连接与弹窗关闭。
                scope.launch { repository.refresh() }
                return true
            }
            RemoteConnectResult.Unreachable -> {
                addLog("  ✗ 连接失败，跳过")
            }
        }
        return false
    }

    AlertDialog(
        // Always dismissible: tapping outside / pressing back / swiping the
        // header down closes the dialog, even while a connect probe is running.
        onDismissRequest = onDismiss,
        icon = { Icon(Icons.Default.Link, contentDescription = null) },
        title = {
            Text(
                "智能连接",
                modifier = Modifier.pointerInput(Unit) {
                    detectVerticalDragGestures { _, dragAmount ->
                        if (dragAmount > 24f) onDismiss()
                    }
                },
            )
        },
        text = {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text(
                    "按局域网、Tailscale 顺序探测，谁通用谁。",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                OutlinedTextField(
                    value = lan,
                    onValueChange = { lan = it },
                    label = { Text("局域网地址") },
                    singleLine = true,
                    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Text),
                    modifier = Modifier.fillMaxWidth(),
                )
                OutlinedTextField(
                    value = tailscale,
                    onValueChange = { tailscale = it },
                    label = { Text("Tailscale 地址") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Checkbox(
                        checked = auto,
                        onCheckedChange = { auto = it },
                    )
                    Text("自动选择可用地址", style = MaterialTheme.typography.bodyMedium)
                }

                TextButton(onClick = {
                    val cm = context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager
                    cm.setPrimaryClip(ClipData.newPlainText("smart_connect_log", log.joinToString("\n")))
                    Toast.makeText(context, "日志已复制", Toast.LENGTH_SHORT).show()
                }) { Text("复制日志") }

                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(180.dp)
                        .verticalScroll(rememberScrollState())
                        .horizontalScroll(rememberScrollState())
                        .padding(8.dp),
                ) {
                    if (log.isEmpty()) {
                        Text(
                            "尚无日志。点「连接」开始探测。",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    } else {
                        log.forEach {
                            Text(it, style = MaterialTheme.typography.bodySmall.copy(fontFamily = FontFamily.Monospace))
                        }
                    }
                }
                if (status.isNotBlank()) {
                    Text(status, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.primary)
                }
            }
        },
        confirmButton = {
            TextButton(
                enabled = !busy,
                onClick = {
                    busy = true
                    status = ""
                    log.clear()
                    addLog("开始智能连接" + if (auto) "（自动选择）" else "（仅局域网）")
                    prefs.edit()
                        .putString("lan", lan.trim())
                        .putString("tailscale", tailscale.trim())
                        .putBoolean("auto", auto)
                        .apply()
                    val hosts = linkedMapOf("局域网" to lan.trim(), "Tailscale" to tailscale.trim())
                    val ordered = if (auto) {
                        val last = prefs.getString("last", "") ?: ""
                        hosts.toList().sortedByDescending { it.second == last }
                    } else {
                        hosts.toList().take(1)
                    }
                    scope.launch {
                        var ok = false
                        for ((label, host) in ordered) {
                            if (host.isBlank()) continue
                            addLog("— $label —")
                            val kind = if (label == "Tailscale") "tailscale" else "lan"
                            if (probeAndConnect(host, kind)) {
                                ok = true
                                status = "连接成功：$host"
                                break
                            }
                        }
                        if (!ok) {
                            status = "连接失败：所有地址均不可用"
                            addLog("连接失败：所有地址均不可用")
                        }
                        busy = false
                        if (ok) onDismiss()
                    }
                },
            ) { Text(if (busy) "连接中…" else "连接") }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("关闭") }
        },
    )
}
