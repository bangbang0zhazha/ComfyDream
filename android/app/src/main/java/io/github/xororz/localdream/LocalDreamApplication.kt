package io.github.xororz.localdream

import android.app.Application
import io.github.xororz.localdream.data.HistoryMigration
import io.github.xororz.localdream.data.MigrationState
import io.github.xororz.localdream.data.db.AppDatabase
import io.github.xororz.localdream.service.LocalProxyService
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch

class LocalDreamApplication : Application() {

    private val appScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    private val _migrationState = MutableStateFlow<MigrationState>(MigrationState.Idle)
    val migrationState: StateFlow<MigrationState> = _migrationState.asStateFlow()

    private var migrationJob: Job? = null

    override fun onCreate() {
        super.onCreate()
        // ComfyDream 改造：不预置任何宿主地址。首次打开请在「智能连接」里
        // 填电脑的局域网 IP 或 Tailscale 地址；地址会保存在本机，不会随包分发。
        val prefs = getSharedPreferences("app_prefs", MODE_PRIVATE)
        if (!prefs.contains("remote_host")) {
            prefs.edit()
                .putString("remote_host", "")
                .putInt("remote_port", 8808)
                .putString("remote_device_name", "ComfyUI 宿主")
                .apply()
        }
        // 原版 Local Dream 的后端默认只监听 127.0.0.1:8081，点进模型即为酒馆加载模型。
        // ComfyDream 的"后端"是本机到电脑 ComfyUI 的桥：默认常驻、无开关。
        // 冷启动即拉起本机 8081 监听，转发到网关的 SD WebUI(/sdapi/v1/*) 接口。
        try {
            LocalProxyService.start(this)
        } catch (e: Exception) {
            // 后台自启在某些厂商 ROM 上受限；进入模型页会再尝试拉起。
        }
        startMigration()
    }

    private fun startMigration() {
        migrationJob?.cancel()
        migrationJob = appScope.launch {
            try {
                if (HistoryMigration.isDone(this@LocalDreamApplication)) {
                    _migrationState.value = MigrationState.NotNeeded
                    return@launch
                }
                HistoryMigration.migrate(
                    this@LocalDreamApplication,
                    AppDatabase.get(this@LocalDreamApplication),
                    _migrationState,
                )
            } catch (e: Throwable) {
                _migrationState.value = MigrationState.Failed(e)
            }
        }
    }

    fun retryMigration() {
        _migrationState.value = MigrationState.Idle
        startMigration()
    }

    fun skipMigration() {
        migrationJob?.cancel()
        appScope.launch {
            try {
                HistoryMigration.markDoneExternal(this@LocalDreamApplication)
            } catch (_: Throwable) {
                // ignore — UI will still proceed
            }
            _migrationState.value = MigrationState.Done
        }
    }
}
