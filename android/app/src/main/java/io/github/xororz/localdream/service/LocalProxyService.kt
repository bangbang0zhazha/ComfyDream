package io.github.xororz.localdream.service

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.util.Log
import androidx.core.app.NotificationCompat
import io.github.xororz.localdream.MainActivity
import io.github.xororz.localdream.R
import io.github.xororz.localdream.utils.Http
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import okhttp3.Response
import java.io.BufferedInputStream
import java.io.BufferedOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.nio.charset.StandardCharsets
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 本机"后端"：完全对齐原版 Local Dream 的行为。
 *
 * 原版 BackendService 启动本地推理引擎后默认只监听 127.0.0.1:8081（不加 --listen_all），
 * 提供 SD WebUI(sdapi/v1 系列) 接口；用户点进哪个模型就加载哪个，酒馆填固定地址
 * http://127.0.0.1:8081 即用当前加载的模型——"给酒馆用"是后端的天然属性，无开关。
 *
 * ComfyDream 的推理在电脑 ComfyUI 上，本服务就是那座桥：
 *   酒馆 → 127.0.0.1:8081（本服务）→ 当前宿主:8081（网关 sdapi 接口）→ ComfyUI
 * 宿主从 app_prefs.remote_host 每次请求动态读取，切宿主/重连后自动跟随；
 * 当前模型由网关 SELECTED 决定（App 点进模型时调 /select 设置），故"点进模型即加载模型"。
 *
 * 本服务默认常驻（App 启动即拉起），只监听回环地址，不对外网卡开放。
 */
class LocalProxyService : Service() {

    companion object {
        private const val TAG = "LocalProxy"
        const val PROXY_PORT = 8081              // 与原版 Local Dream 后端端口一致
        private const val CHANNEL_ID = "local_proxy_channel"
        private const val NOTIFICATION_ID = 42

        const val ACTION_START = "com.comfy.dream.PROXY_START"
        const val ACTION_STOP = "com.comfy.dream.PROXY_STOP"

        private val running = AtomicBoolean(false)
        fun isRunning(): Boolean = running.get()

        fun start(context: Context) {
            val intent = Intent(context, LocalProxyService::class.java).setAction(ACTION_START)
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    context.startForegroundService(intent)
                } else {
                    context.startService(intent)
                }
            } catch (e: Exception) {
                Log.w(TAG, "启动被系统拒绝: ${e.message}")
            }
        }

        fun stop(context: Context) {
            context.startService(
                Intent(context, LocalProxyService::class.java).setAction(ACTION_STOP),
            )
        }

        /** 当前配置的远程宿主 IP（与 App 生图共用同一地址）。 */
        fun remoteHost(context: Context): String {
            return context.getSharedPreferences("app_prefs", Context.MODE_PRIVATE)
                .getString("remote_host", "") ?: ""
        }
    }

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private var serverSocket: ServerSocket? = null
    private var acceptJob: kotlinx.coroutines.Job? = null
    private val workers = Executors.newCachedThreadPool { r -> Thread(r, "local-proxy-worker") }

    // 转发客户端：读超时不设限（酒馆生图同步等待可达数分钟），连接超时短便于快速失败。
    private val client = Http.client.newBuilder()
        .connectTimeout(10, java.util.concurrent.TimeUnit.SECONDS)
        .readTimeout(0, java.util.concurrent.TimeUnit.MILLISECONDS)
        .writeTimeout(0, java.util.concurrent.TimeUnit.MILLISECONDS)
        .retryOnConnectionFailure(true)
        .build()

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
        startForeground(NOTIFICATION_ID, buildNotification("后端就绪 · 127.0.0.1:$PROXY_PORT"))
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_STOP -> {
                Log.d(TAG, "stop requested")
                stopSelf()
            }
            else -> startProxy()
        }
        // 常驻：被系统杀掉后自动重建，像原版后端那样始终可用。
        return START_STICKY
    }

    private fun startProxy() {
        if (running.get()) {
            refreshNotification()
            return
        }
        try {
            // 仅绑定回环地址；8081 与原版后端端口一致，酒馆按原版方式填即可。
            val socket = ServerSocket()
            socket.reuseAddress = true
            socket.bind(InetSocketAddress("127.0.0.1", PROXY_PORT))
            serverSocket = socket
            running.set(true)
            refreshNotification()

            acceptJob = scope.launch {
                while (running.get()) {
                    val conn = try {
                        socket.accept()
                    } catch (e: IOException) {
                        if (running.get()) Log.w(TAG, "accept: ${e.message}")
                        break
                    }
                    workers.execute { handle(conn) }
                }
            }
            Log.i(TAG, "listening on 127.0.0.1:$PROXY_PORT (SD WebUI backend)")
        } catch (e: Exception) {
            Log.e(TAG, "启动失败: ${e.message}", e)
            running.set(false)
            updateNotification("启动失败：${e.message}")
        }
    }

    /** 解析请求行 + 头，读取 body，构造发往远程的同构请求。 */
    private fun handle(incoming: Socket) {
        try {
            incoming.soTimeout = 600_000 // 酒馆生图同步等待可达数分钟，客户端期间不发数据
            incoming.use { sock ->
                val input = BufferedInputStream(sock.getInputStream())
                val output = BufferedOutputStream(sock.getOutputStream())

                val requestLine = readLine(input) ?: return
                val parts = requestLine.split(" ")
                if (parts.size < 2) return
                val method = parts[0].uppercase()
                // 保留 query（/view?filename=... 依赖 query string）
                val target = parts[1]

                var contentLength = 0
                val headers = LinkedHashMap<String, String>()
                while (true) {
                    val line = readLine(input) ?: break
                    if (line.isEmpty()) break
                    val idx = line.indexOf(':')
                    if (idx <= 0) continue
                    val name = line.substring(0, idx).trim()
                    val value = line.substring(idx + 1).trim()
                    headers[name.lowercase()] = value
                    if (name.lowercase() == "content-length") {
                        contentLength = try {
                            java.lang.Integer.parseInt(value.trim())
                        } catch (_: NumberFormatException) {
                            0
                        }
                    }
                }

                val body = if (contentLength > 0) {
                    val bytes = ByteArray(contentLength)
                    var read = 0
                    while (read < contentLength) {
                        val n = input.read(bytes, read, contentLength - read)
                        if (n < 0) break
                        read += n
                    }
                    bytes.copyOf(read)
                } else {
                    ByteArray(0)
                }

                // 每次请求动态读取宿主：切网络/重连后自动跟随，无需重启服务。
                val remoteHost = remoteHost(this@LocalProxyService)
                if (remoteHost.isEmpty()) {
                    writeSimpleError(sock, output, 503,
                        "尚未连接电脑宿主。请先在 ComfyDream 里用「智能连接」连上电脑。")
                    return
                }
                val url = "http://$remoteHost:$PROXY_PORT$target"
                val reqBuilder = Request.Builder().url(url)

                // 逐条复制对转发有意义的头；跳过 hop-by-hop 头。
                for ((name, value) in headers) {
                    when (name) {
                        "host", "connection", "content-length", "accept-encoding",
                        "transfer-encoding", "proxy-connection" -> continue
                    }
                    try {
                        reqBuilder.header(name, value)
                    } catch (_: Exception) {
                    }
                }
                if (body.isNotEmpty()) {
                    val media = headers["content-type"] ?: "application/json"
                    reqBuilder.method(method, body.toRequestBody(media.toMediaTypeOrNull()))
                } else if (method == "POST" || method == "PUT" || method == "PATCH") {
                    reqBuilder.method(method, ByteArray(0).toRequestBody(null))
                } else {
                    reqBuilder.method(method, null)
                }

                client.newCall(reqBuilder.build()).execute().use { resp ->
                    writeResponse(sock, output, resp)
                }
                refreshNotification()
            }
        } catch (e: Exception) {
            Log.w(TAG, "转发失败: ${e.message}")
        }
    }

    /** 流式回传响应：SSE / 大图边读边写，不做整块缓冲。 */
    private fun writeResponse(socket: Socket, output: OutputStream, resp: Response) {
        val status = resp.code
        val reason = when (status) {
            200 -> "OK"
            204 -> "No Content"
            206 -> "Partial Content"
            400 -> "Bad Request"
            404 -> "Not Found"
            422 -> "Unprocessable Entity"
            500 -> "Internal Server Error"
            503 -> "Service Unavailable"
            else -> "OK"
        }
        val head = StringBuilder()
        head.append("HTTP/1.1 $status $reason\r\n")
        // 浏览器页面驱动酒馆需要 CORS，与网关响应头保持一致。
        head.append("Access-Control-Allow-Origin: *\r\n")
        head.append("Access-Control-Allow-Methods: GET, POST, OPTIONS\r\n")
        head.append("Access-Control-Allow-Headers: Content-Type, Authorization, X-API-Key\r\n")
        head.append("Access-Control-Allow-Private-Network: true\r\n")

        var chunked = true
        var declaredLength: Long = -1
        val hs = resp.headers
        for (i in 0 until hs.size) {
            val name = hs.name(i)
            val value = hs.value(i)
            val n = name.lowercase()
            when (n) {
                "content-length" -> {
                    declaredLength = try {
                        java.lang.Long.parseLong(value.trim())
                    } catch (_: NumberFormatException) {
                        -1
                    }
                    head.append("Content-Length: $declaredLength\r\n")
                    chunked = false
                }
                "transfer-encoding", "connection", "content-encoding", "access-control-allow-origin" -> continue
                else -> head.append("$name: $value\r\n")
            }
        }
        if (status == 204) {
            head.append("Content-Length: 0\r\n")
            chunked = false
        }
        if (chunked) {
            head.append("Transfer-Encoding: chunked\r\n")
        }
        head.append("Connection: close\r\n\r\n")
        output.write(head.toString().toByteArray(StandardCharsets.ISO_8859_1))

        val source: InputStream? = resp.body?.byteStream()
        if (source == null) {
            if (chunked) output.write("0\r\n\r\n".toByteArray(StandardCharsets.ISO_8859_1))
            output.flush()
            return
        }
        val buf = ByteArray(16 * 1024)
        var total = 0L
        while (true) {
            val n = source.read(buf)
            if (n <= 0) break
            if (chunked) {
                output.write(Integer.toHexString(n).toByteArray(StandardCharsets.ISO_8859_1))
                output.write("\r\n".toByteArray(StandardCharsets.ISO_8859_1))
            }
            output.write(buf, 0, n)
            if (chunked) {
                output.write("\r\n".toByteArray(StandardCharsets.ISO_8859_1))
            }
            total += n
        }
        if (chunked) {
            output.write("0\r\n\r\n".toByteArray(StandardCharsets.ISO_8859_1))
        }
        output.flush()
        Log.d(TAG, "-> $status ${total}B")
    }

    private fun writeSimpleError(socket: Socket, output: OutputStream, code: Int, msg: String) {
        val body = org.json.JSONObject().put("error", msg).toString()
            .toByteArray(StandardCharsets.UTF_8)
        val head = StringBuilder()
            .append("HTTP/1.1 $code ").append(if (code == 503) "Service Unavailable" else "Error").append("\r\n")
            .append("Content-Type: application/json; charset=utf-8\r\n")
            .append("Content-Length: ").append(body.size).append("\r\n")
            .append("Access-Control-Allow-Origin: *\r\n")
            .append("Connection: close\r\n\r\n")
        output.write(head.toString().toByteArray(StandardCharsets.ISO_8859_1))
        output.write(body)
        output.flush()
    }

    private fun readLine(input: InputStream): String? {
        val sb = StringBuilder()
        while (true) {
            val c = input.read()
            if (c < 0) return if (sb.isEmpty()) null else sb.toString()
            if (c == '\n'.code) break
            if (c != '\r'.code) sb.append(c.toChar())
            if (sb.length > 16 * 1024) return null
        }
        return sb.toString()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val channel = NotificationChannel(
            CHANNEL_ID,
            "ComfyDream 后端",
            NotificationManager.IMPORTANCE_LOW,
        ).apply { description = "本机 SD WebUI 后端（给酒馆，127.0.0.1:8081）" }
        getSystemService(NotificationManager::class.java).createNotificationChannel(channel)
    }

    private fun buildNotification(text: String): Notification {
        val intent = Intent(this, MainActivity::class.java)
        val pi = PendingIntent.getActivity(
            this, 0, intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(R.drawable.ic_launcher_monochrome)
            .setContentTitle("ComfyDream 后端 · 127.0.0.1:$PROXY_PORT")
            .setContentText(text)
            .setContentIntent(pi)
            .setOngoing(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    private fun updateNotification(text: String) {
        try {
            val nm = getSystemService(NotificationManager::class.java)
            nm.notify(NOTIFICATION_ID, buildNotification(text))
        } catch (_: Exception) {
        }
    }

    private fun refreshNotification() {
        val host = remoteHost(this)
        updateNotification(if (host.isEmpty()) "待连接电脑宿主" else "已连接 · $host")
    }

    override fun onDestroy() {
        running.set(false)
        try {
            serverSocket?.close()
        } catch (_: IOException) {
        }
        serverSocket = null
        acceptJob?.cancel()
        workers.shutdownNow()
        scope.cancel()
        super.onDestroy()
    }
}
