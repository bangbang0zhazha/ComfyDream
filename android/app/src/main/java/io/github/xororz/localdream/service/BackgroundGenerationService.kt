package io.github.xororz.localdream.service

import android.app.*
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.os.IBinder
import android.os.SystemClock
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.graphics.createBitmap
import io.github.xororz.localdream.R
import io.github.xororz.localdream.data.ModelExtConfig
import io.github.xororz.localdream.utils.Http
import java.io.BufferedReader
import java.io.File
import java.io.IOException
import java.io.InputStreamReader
import java.util.Base64
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.*
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.first
import okhttp3.*
import okhttp3.MediaType.Companion.toMediaTypeOrNull
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject

class BackgroundGenerationService : Service() {
    private val serviceScope = CoroutineScope(Dispatchers.IO + Job())
    private val notificationManager by lazy { getSystemService(NOTIFICATION_SERVICE) as NotificationManager }
    private var lastProgressNotifyAt = 0L

    // In-flight /generate call; cancelled by ACTION_STOP. Cancelling closes the
    // socket, which the backend detects at the next progress event and aborts
    // the generation instead of computing a result nobody will read.
    @Volatile
    private var activeCall: okhttp3.Call? = null

    @Volatile
    private var cancelRequested = false

    // ComfyDream: backend that owns the in-flight /generate call. Remembered so
    // ACTION_STOP can send an explicit interrupt request; cancelling the HTTP
    // call alone is not enough — the backend cannot reliably detect a dropped
    // SSE connection during model loading / queueing, so the job keeps running.
    @Volatile
    private var currentBackendHost: String = LOCAL_BACKEND_HOST

    companion object {
        private const val CHANNEL_ID = "image_generation_channel"
        private const val NOTIFICATION_ID = 1
        const val ACTION_STOP = "stop_generation"
        const val LOCAL_BACKEND_HOST = "localhost:8081"

        // Shared across generations; the long timeouts cover a single SDXL
        // request that can stream for many minutes.
        private val generationClient: OkHttpClient by lazy {
            Http.client.newBuilder()
                .connectTimeout(3600, TimeUnit.SECONDS)
                .readTimeout(3600, TimeUnit.SECONDS)
                .writeTimeout(3600, TimeUnit.SECONDS)
                .callTimeout(3600, TimeUnit.SECONDS)
                .retryOnConnectionFailure(true)
                .build()
        }

        // 高清图下载专用：短握手超时 + 每条分片独立重试。复用全局 dispatcher/连接池，
        // 但不用 generationClient 那个 3600s 超时——异网链路抖动时它会把界面挂死。
        private val downloadClient: OkHttpClient by lazy {
            Http.client.newBuilder()
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(30, TimeUnit.SECONDS)
                .writeTimeout(15, TimeUnit.SECONDS)
                .callTimeout(60, TimeUnit.SECONDS)
                .retryOnConnectionFailure(true)
                .build()
        }

        // 按字节范围抓取单个分片；range 为 null 时整张下载。
        private fun fetchRange(url: String, from: Int?, to: Int?): ByteArray? {
            val builder = Request.Builder().url(url)
            if (from != null && to != null) {
                builder.header("Range", "bytes=$from-$to")
            }
            downloadClient.newCall(builder.build()).execute().use { resp ->
                if (!resp.isSuccessful) return null
                return resp.body?.bytes()
            }
        }

        /**
         * 探测整条链路（含中间代理）是否真的透传 Range。
         * 取第 0 字节：只有服务端回 206 且 Content-Range 与 total 一致才算支持；
         * 回 200（代理剥离 Range）则必须放弃分片，否则会下载 N 份整图。
         */
        private fun rangeSupported(url: String, total: Int): Boolean {
            return try {
                val req = Request.Builder().url(url).header("Range", "bytes=0-0").build()
                downloadClient.newCall(req).execute().use { resp ->
                    if (resp.code != 206) return false
                    val cr = resp.header("Content-Range") ?: return false
                    // 形如 "bytes 0-0/488878"，校验分母与 full_bytes 一致
                    val slash = cr.substringAfterLast('/')
                    val declared = slash.toLongOrNull() ?: return false
                    declared == total.toLong()
                }
            } catch (e: Exception) {
                Log.w("BgGenService", "Range 探测失败: ${e.message}")
                false
            }
        }

        /**
         * 异网分片并行下载。整图切成 N 片并发抓，单片失败只重试那一片，
         * 最后按偏移拼回；任一片最终失败则返回 null，交给上层回退缩略图。
         * total<=0（老后端没给 full_bytes）时退化为整张下载。
         */
        private fun downloadHiRes(url: String, total: Int): ByteArray? {
            if (total <= 0) return fetchRange(url, null, null)

            // 小图没必要分片，多连接握手反而更慢
            val parts = when {
                total < 80_000 -> 1
                total < 400_000 -> 4
                else -> 6
            }
            if (parts == 1) return fetchRange(url, 0, total - 1)

            // 异网常经代理，代理会剥掉 Range 头，服务端于是回 200 整张图。
            // 若盲目并发 6 片，每片都会下到完整 477KB（共 6 倍流量），校验失败后
            // 又整张重下 —— 这正是"百 KB 几十秒"的元凶。先用 1 字节探测链路
            // 是否真的支持 Range（必须 206 + Content-Range），否则直接单连接。
            if (!rangeSupported(url, total)) {
                Log.w("BgGenService", "链路不支持 Range（代理可能已剥离），退化为单连接整张下载")
                return fetchRange(url, null, null)
            }

            val chunk = (total + parts - 1) / parts
            val executor = Executors.newFixedThreadPool(parts)
            val futures: MutableList<Future<ByteArray?>> = mutableListOf()
            for (i in 0 until parts) {
                val from = i * chunk
                val to = minOf(from + chunk - 1, total - 1)
                if (from > to) continue
                futures.add(
                    executor.submit<ByteArray?> {
                        var last: ByteArray? = null
                        repeat(3) { attempt ->
                            try {
                                val b = fetchRange(url, from, to)
                                if (b != null && b.isNotEmpty()) {
                                    last = b
                                    return@submit b
                                }
                            } catch (e: Exception) {
                                Log.w("BgGenService", "分片 $i 第${attempt + 1}次失败: ${e.message}")
                            }
                        }
                        last
                    }
                )
            }
            executor.shutdown()

            val pieces = arrayOfNulls<ByteArray>(parts)
            var idx = 0
            for (f in futures) {
                try {
                    pieces[idx] = f.get(75, TimeUnit.SECONDS)
                } catch (e: Exception) {
                    Log.w("BgGenService", "分片 $idx 等待超时: ${e.message}")
                }
                idx++
            }
            if (pieces.any { it == null }) {
                Log.w("BgGenService", "有分片失败，回退整张下载")
                return fetchRange(url, null, null)
            }
            // 异网常经过代理；若中间层剥掉 Range 头，服务端会回 200 整张图，
            // 各片长度就不符合预期。此时直接合并会得到错乱图像，回退整张下载。
            var expectOffset = 0
            for (i in 0 until parts) {
                val expect = minOf(chunk, total - expectOffset)
                val actual = pieces[i]?.size ?: -1
                if (actual != expect) {
                    Log.w("BgGenService", "分片 $i 长度异常 $actual != $expect，回退整张下载")
                    return fetchRange(url, null, null)
                }
                expectOffset += expect
            }

            val merged = ByteArray(total)
            var offset = 0
            for (b in pieces) {
                val piece = b ?: continue
                val n = minOf(piece.size, total - offset)
                if (n <= 0) break
                System.arraycopy(piece, 0, merged, offset, n)
                offset += n
            }
            return merged
        }

        private val _generationState = MutableStateFlow<GenerationState>(GenerationState.Idle)
        val generationState: StateFlow<GenerationState> = _generationState

        private val _bitmapConsumed = MutableStateFlow(false)

        private val _isServiceRunning = MutableStateFlow(false)
        val isServiceRunning: StateFlow<Boolean> = _isServiceRunning

        fun resetState() {
            _generationState.value = GenerationState.Idle
            _bitmapConsumed.value = false
        }

        fun clearCompleteState() {
            if (_generationState.value is GenerationState.Complete) {
                _generationState.value = GenerationState.Idle
            }
        }

        fun markBitmapConsumed() {
            _bitmapConsumed.value = true
        }

        /** Interrupts the in-flight generation (if any) and stops the service. */
        fun stop(context: Context) {
            context.startService(
                Intent(context, BackgroundGenerationService::class.java)
                    .setAction(ACTION_STOP),
            )
        }
    }

    sealed class GenerationState {
        object Idle : GenerationState()
        data class Progress(val progress: Float, val intermediateImage: Bitmap? = null) : GenerationState()

        // ComfyDream: genMs = request start -> complete frame (generation on
        // the computer); transferMs = complete frame -> image ready (download
        // + decode to the phone). Both are -1 when unknown (e.g. old backend).
        data class Complete(
            val bitmap: Bitmap,
            val seed: Long?,
            val genMs: Long = -1,
            val transferMs: Long = -1,
        ) : GenerationState()
        data class Error(val message: String) : GenerationState()
    }

    private fun updateState(newState: GenerationState) {
        _generationState.value = newState
    }

    override fun onCreate() {
        super.onCreate()
        Log.d("GenerationService", "service created")
        _isServiceRunning.value = true
        createNotificationChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        Log.d("GenerationService", "service execute: ${intent?.extras}")

        startForeground(NOTIFICATION_ID, createNotification(0f))

        when (intent?.action) {
            ACTION_STOP -> {
                Log.d("GenerationService", "generation interrupted by user")
                cancelRequested = true
                // Tell the backend to actually interrupt ComfyUI, not just drop
                // our socket. Fire-and-forget in a short-lived request so we
                // stop the service promptly even if the host is unreachable.
                val host = currentBackendHost
                // enqueue (not serviceScope) so the request survives stopSelf().
                val req = Request.Builder()
                    .url("http://$host/sdapi/v1/interrupt")
                    .post("{}".toRequestBody("application/json".toMediaTypeOrNull()))
                    .build()
                generationClient.newCall(req).enqueue(object : Callback {
                    override fun onFailure(call: okhttp3.Call, e: IOException) {
                        Log.w("GenerationService", "interrupt request failed: ${e.message}")
                    }
                    override fun onResponse(call: okhttp3.Call, response: Response) {
                        response.close()
                        Log.d("GenerationService", "sent interrupt to $host: ${response.code}")
                    }
                })
                activeCall?.cancel()
                updateState(GenerationState.Idle)
                stopSelf()
                return START_NOT_STICKY
            }
        }

        val prompt = intent?.getStringExtra("prompt")
        Log.d("GenerationService", "prompt: $prompt")

        if (prompt == null) {
            Log.e("GenerationService", "empty prompt")
            stopSelf()
            return START_NOT_STICKY
        }

        val negativePrompt = intent.getStringExtra("negative_prompt") ?: ""
        val steps = intent.getIntExtra("steps", 28)
        val cfg = intent.getFloatExtra("cfg", 7f)
        val seed = if (intent.hasExtra("seed")) intent.getLongExtra("seed", 0) else null
        val width = intent.getIntExtra("width", 512)
        val height = intent.getIntExtra("height", 512)
        // Effective dimensions = target crop size for SDXL aspect-pad mode,
        // or equal to width/height otherwise. Used for decoding progress
        // previews which the backend already crops to the visible region.
        val effectiveWidth = intent.getIntExtra("effective_width", width)
        val effectiveHeight = intent.getIntExtra("effective_height", height)
        val denoiseStrength = intent.getFloatExtra("denoise_strength", 0.6f)
        val useOpenCL = intent.getBooleanExtra("use_opencl", false)
        val scheduler = intent.getStringExtra("scheduler") ?: "dpm"
        val aspectRatio = intent.getStringExtra("aspect_ratio") ?: "1:1"
        // ComfyDream: model id scopes LoRA / VAE / text-encoder, so each model
        // keeps its own extension selection instead of a shared global one.
        val comfyModelId = intent.getStringExtra("modelId") ?: ""
        // Ultrafix: tiled img2img repair over an upscaled image. Uses its own
        // base-image file so a pending img2img selection in tmp.txt survives.
        val ultrafix = intent.getBooleanExtra("ultrafix", false)
        val ultrafixTileSize = intent.getIntExtra("ultrafix_tile_size", 512)
        // Backend to talk to: the local backend by default, or a remote host's
        // generation port when running in connected-device mode.
        val backendHost = intent.getStringExtra("backend_host") ?: LOCAL_BACKEND_HOST
        currentBackendHost = backendHost

        val image = if (ultrafix) {
            try {
                val ultrafixFile = File(applicationContext.filesDir, "ultrafix.txt")
                if (ultrafixFile.exists()) {
                    ultrafixFile.readText()
                } else {
                    null
                }
            } catch (e: Exception) {
                Log.e("GenerationService", "Failed to read ultrafix image data", e)
                null
            }
        } else if (intent.getBooleanExtra("has_image", false)) {
            try {
                val tmpFile = File(applicationContext.filesDir, "tmp.txt")
                if (tmpFile.exists()) {
                    tmpFile.readText()
                } else {
                    null
                }
            } catch (e: Exception) {
                Log.e("GenerationService", "Failed to read image data", e)
                null
            }
        } else {
            null
        }
        val mask = if (intent.getBooleanExtra("has_mask", false)) {
            try {
                val maskFile = File(applicationContext.filesDir, "mask.txt")
                if (maskFile.exists()) {
                    maskFile.readText()
                } else {
                    Log.w(
                        "GenerationService",
                        "has_mask is true but mask.txt not found",
                    )
                    null
                }
            } catch (e: Exception) {
                Log.e("GenerationService", "Failed to read mask data", e)
                null
            }
        } else {
            null
        }
        val referenceImages = if (intent.getBooleanExtra("has_reference_images", false)) {
            try {
                val refsFile = File(applicationContext.filesDir, "dit_references.json")
                if (refsFile.exists()) JSONArray(refsFile.readText()) else null
            } catch (e: Exception) {
                Log.e("GenerationService", "Failed to read DiT reference images", e)
                null
            }
        } else {
            null
        }

        Log.d("GenerationService", "params: steps=$steps, cfg=$cfg, seed=$seed")

        if (_generationState.value is GenerationState.Complete) {
            updateState(GenerationState.Idle)
        }
        _bitmapConsumed.value = false
        cancelRequested = false

        serviceScope.launch {
            Log.d("GenerationService", "start generation")
            runGeneration(
                prompt,
                negativePrompt,
                steps,
                cfg,
                seed,
                width,
                height,
                effectiveWidth,
                effectiveHeight,
                image,
                mask,
                referenceImages,
                denoiseStrength,
                useOpenCL,
                scheduler,
                aspectRatio,
                ultrafix,
                ultrafixTileSize,
                backendHost,
                comfyModelId,
            )
        }

        return START_NOT_STICKY
    }

    @Suppress("LongParameterList")
    private suspend fun runGeneration(
        prompt: String,
        negativePrompt: String,
        steps: Int,
        cfg: Float,
        seed: Long?,
        width: Int,
        height: Int,
        effectiveWidth: Int,
        effectiveHeight: Int,
        image: String?,
        mask: String?,
        referenceImages: JSONArray?,
        denoiseStrength: Float,
        useOpenCL: Boolean,
        scheduler: String,
        aspectRatio: String,
        ultrafix: Boolean,
        ultrafixTileSize: Int,
        backendHost: String,
        comfyModelId: String = "",
    ) = withContext(Dispatchers.IO) {
        // Set once the complete event is fully handled; a socket teardown
        // racing the service shutdown after that point is not an error.
        var completed = false
        // ComfyDream: timing split — generation on the computer vs transfer
        // (download + decode) to the phone.
        val genStartMs = System.currentTimeMillis()
        var completeFrameMs = -1L
        try {
            updateState(GenerationState.Progress(0f))

            val preferences =
                applicationContext.getSharedPreferences("app_prefs", Context.MODE_PRIVATE)
            val showProcess = preferences.getBoolean("show_diffusion_process", false)
            val showStride = preferences.getInt("show_diffusion_stride", 1)

            val jsonObject = JSONObject().apply {
                put("prompt", prompt)
                put("negative_prompt", negativePrompt)
                put("steps", steps)
                put("cfg", cfg)
                // Per-step previews come back as base64 JPEG (tiny) instead of
                // raw RGB; the final image stays raw (lossless, loopback-cheap).
                put("preview_format", "jpeg")
                put("width", width)
                put("height", height)
                put("denoise_strength", denoiseStrength)
                put("use_opencl", useOpenCL)
                put("scheduler", scheduler)
                // Ultrafix never streams previews: each one would tile-decode
                // the full image (the backend rejects it as well).
                put("show_diffusion_process", if (ultrafix) false else showProcess)
                put("show_diffusion_stride", showStride)
                if (ultrafix) {
                    put("ultrafix", true)
                    put("tile_size", ultrafixTileSize)
                    // The result is 4x-class resolution; raw RGB would be a
                    // ~67 MB base64 payload at 4096x4096. It is persisted as
                    // JPEG by the history manager anyway.
                    put("output_format", "jpeg")
                } else {
                    put("aspect_ratio", aspectRatio)
                }
                seed?.let { put("seed", it) }
                image?.let { put("image", it) }
                mask?.let { put("mask", it) }
                referenceImages?.let { put("reference_images", it) }
                // ComfyUI 扩展：按当前模型读取它自己的 LoRA / VAE / TE，
                // 随请求发给桥接；切模型时不会把别的模型配置带进来。
                val loraStr = ModelExtConfig.getLoras(applicationContext, comfyModelId)
                val vaeStr = ModelExtConfig.getVae(applicationContext, comfyModelId)
                val teStr = ModelExtConfig.getTextEncoder(applicationContext, comfyModelId)
                if (loraStr.isNotBlank()) put("loras", loraStr)
                if (vaeStr.isNotBlank()) put("vae", vaeStr)
                if (teStr.isNotBlank()) put("text_encoder", teStr)
            }

            val request = Request.Builder()
                .url("http://$backendHost/generate")
                .post(jsonObject.toString().toRequestBody("application/json".toMediaTypeOrNull()))
                .build()

            val call = generationClient.newCall(request)
            activeCall = call
            call.execute().use { response ->
                if (!response.isSuccessful) {
                    throw IOException(
                        this@BackgroundGenerationService.getString(
                            R.string.error_request_failed,
                            response.code.toString(),
                        ),
                    )
                }

                response.body?.let { responseBody ->
                    Log.d("BgGenService", "Reading streaming response")

                    val reader = BufferedReader(InputStreamReader(responseBody.byteStream()))
                    var messageCount = 0
                    // Reused across progress previews: with the diffusion
                    // process shown every step would otherwise allocate a
                    // fresh width*height IntArray (4 MB at 1024x1024).
                    var previewPixels: IntArray? = null

                    // Read line by line for efficiency
                    readLoop@ while (isActive) {
                        val readLineStart = System.currentTimeMillis()
                        val line = reader.readLine() ?: break
                        val readLineTime = System.currentTimeMillis() - readLineStart

                        if (line.startsWith("data: ")) {
                            val data = line.substring(6).trim()
                            if (data == "[DONE]") break

                            val jsonParseStart = System.currentTimeMillis()
                            val message = JSONObject(data)
                            val jsonParseTime = System.currentTimeMillis() - jsonParseStart
                            messageCount++

                            when (message.optString("type")) {
                                "progress" -> {
                                    val step = message.optInt("step")
                                    val totalSteps = message.optInt("total_steps")
                                    val progress = step.toFloat() / totalSteps

                                    val b64Img = message.optString("image")
                                    var bitmap: Bitmap? = null
                                    if (b64Img.isNotEmpty()) {
                                        try {
                                            val imageBytes = Base64.getDecoder().decode(b64Img)
                                            bitmap = if (message.optString("format", "raw") == "raw") {
                                                // Progress previews are cropped to (effectiveWidth,
                                                // effectiveHeight) by the backend so the SDXL aspect-pad
                                                // path doesn't ship the 1024 canvas every step.
                                                val pw = effectiveWidth
                                                val ph = effectiveHeight
                                                val pixels = previewPixels
                                                    ?.takeIf { it.size == pw * ph }
                                                    ?: IntArray(pw * ph).also {
                                                        previewPixels = it
                                                    }
                                                rgbBytesToPixels(imageBytes, pixels)
                                                createBitmap(pw, ph).also {
                                                    it.setPixels(pixels, 0, pw, 0, 0, pw, ph)
                                                }
                                            } else {
                                                // jpeg/png: native decode.
                                                BitmapFactory.decodeByteArray(
                                                    imageBytes,
                                                    0,
                                                    imageBytes.size,
                                                )
                                            }
                                        } catch (e: Exception) {
                                            Log.e(
                                                "BgGenService",
                                                "Failed to decode intermediate image",
                                                e,
                                            )
                                        }
                                    }

                                    updateState(GenerationState.Progress(progress, bitmap))
                                    updateNotification(progress)
                                }

                                "complete" -> {
                                    Log.d(
                                        "BgGenService",
                                        "=== Received complete message, parsing... ===",
                                    )
                                    Log.d(
                                        "BgGenService",
                                        "readLine took: ${readLineTime}ms, line length: ${line.length}",
                                    )
                                    Log.d(
                                        "BgGenService",
                                        "JSONObject parsing took: ${jsonParseTime}ms, data length: ${data.length}",
                                    )
                                    val completeStartTime = System.currentTimeMillis()
                                    completeFrameMs = completeStartTime

                                    // 1. Extract fields from JSON
                                    val extractStart = System.currentTimeMillis()
                                    val base64Image = message.optString("image")
                                    val returnedSeed =
                                        message.optLong("seed", -1).takeIf { it != -1L }
                                    val resultWidth = message.optInt("width", 512)
                                    val resultHeight = message.optInt("height", 512)
                                    val resultChannels = message.optInt("channels", 3)
                                    // 网关回报的电脑侧真实生图耗时（毫秒）；>0 时用它
                                    // 作"生成"，其余（上行+下载+解码）算"传输"。
                                    val reportedGenMs = message.optLong("gen_ms", -1)
                                    Log.d(
                                        "BgGenService",
                                        "JSON extraction took: ${System.currentTimeMillis() - extractStart}ms, Base64 length: ${base64Image.length}",
                                    )

                                    val imageUrl = message.optString("image_url")

                                    if (base64Image.isEmpty() && imageUrl.isBlank()) {
                                        throw IOException("no image data")
                                    }

                                    val bitmapStartTime = System.currentTimeMillis()
                                    var resultBitmap: Bitmap? = null

                                    // 1. Preferred: download the full-resolution result over a
                                    // binary HTTP link (WebP, near-lossless). No base64 bloat,
                                    // no SSE single-line limit — this is the high-quality path.
                                    if (imageUrl.isNotBlank()) {
                                        try {
                                            val dlStart = System.currentTimeMillis()
                                            val fullBytes = message.optInt("full_bytes", 0)
                                            val hiBytes = downloadHiRes(imageUrl, fullBytes)
                                            if (hiBytes != null && hiBytes.isNotEmpty()) {
                                                val decoded = BitmapFactory.decodeByteArray(hiBytes, 0, hiBytes.size)
                                                if (decoded != null) {
                                                    resultBitmap = decoded
                                                    Log.d(
                                                        "BgGenService",
                                                        "Hi-res download ${hiBytes.size} bytes in ${System.currentTimeMillis() - dlStart}ms (parts for ${fullBytes}B) -> ${decoded.width}x${decoded.height}",
                                                    )
                                                }
                                            } else {
                                                Log.w("BgGenService", "Hi-res download failed, fallback to embedded thumbnail")
                                            }
                                        } catch (e: Exception) {
                                            Log.w("BgGenService", "Hi-res download failed, fallback to thumbnail: ${e.message}")
                                        }
                                    }

                                    // 2. Fallback: decode the embedded base64 (thumbnail on the new
                                    // bridge, full image on an old backend). Covers raw RGB/RGBA
                                    // packets (Qwen native alpha) and jpeg/webp bytes.
                                    if (resultBitmap == null) {
                                        val decodeStartTime = System.currentTimeMillis()
                                        val imageBytes = Base64.getDecoder().decode(base64Image)
                                        Log.d(
                                            "BgGenService",
                                            "Base64 decoding took: ${System.currentTimeMillis() - decodeStartTime}ms, decoded size: ${imageBytes.size} bytes",
                                        )

                                        resultBitmap = if (message.optString("format", "raw") == "raw") {
                                            if (resultChannels != 3 && resultChannels != 4) {
                                                throw IOException(
                                                    "Unsupported result channel count: $resultChannels",
                                                )
                                            }
                                            val expectedBytes =
                                                resultWidth.toLong() * resultHeight * resultChannels
                                            if (expectedBytes > Int.MAX_VALUE || imageBytes.size != expectedBytes.toInt()) {
                                                throw IOException(
                                                    "Invalid raw image size: expected $expectedBytes bytes, got ${imageBytes.size}",
                                                )
                                            }
                                            val pixels = IntArray(resultWidth * resultHeight)
                                            if (resultChannels == 4) {
                                                rgbaBytesToPixels(imageBytes, pixels)
                                            } else {
                                                rgbBytesToPixels(imageBytes, pixels)
                                            }
                                            createBitmap(resultWidth, resultHeight).also {
                                                it.setPixels(
                                                    pixels,
                                                    0,
                                                    resultWidth,
                                                    0,
                                                    0,
                                                    resultWidth,
                                                    resultHeight,
                                                )
                                                it.setHasAlpha(resultChannels == 4)
                                            }
                                        } else {
                                            BitmapFactory.decodeByteArray(imageBytes, 0, imageBytes.size)
                                        }
                                    }

                                    val bitmap = resultBitmap
                                        ?: throw IOException("Failed to decode result image")
                                    Log.d(
                                        "BgGenService",
                                        "Result bitmap ready in ${System.currentTimeMillis() - bitmapStartTime}ms",
                                    )

                                    Log.d(
                                        "BgGenService",
                                        "=== Total processing time for complete message: ${System.currentTimeMillis() - completeStartTime}ms, size: ${resultWidth}x$resultHeight ===",
                                    )

                                    val imageReadyMs = System.currentTimeMillis()
                                    val totalMs = imageReadyMs - genStartMs
                                    // 生成耗时优先用网关回报的电脑侧真实时长；
                                    // 传输 = 端到端总时长 - 生成耗时（含请求上行、
                                    // 结果下载与解码）。老后端无 gen_ms 时回退到
                                    // "发请求->收到完成帧" 作为生成、"完成帧->就绪"
                                    // 作为传输。
                                    val genMs: Long
                                    val transferMs: Long
                                    if (reportedGenMs > 0 && totalMs >= reportedGenMs) {
                                        genMs = reportedGenMs
                                        transferMs = totalMs - reportedGenMs
                                    } else {
                                        genMs = if (completeFrameMs > genStartMs) {
                                            completeFrameMs - genStartMs
                                        } else {
                                            -1
                                        }
                                        transferMs = if (completeFrameMs > 0 && imageReadyMs >= completeFrameMs) {
                                            imageReadyMs - completeFrameMs
                                        } else {
                                            -1
                                        }
                                    }
                                    updateState(
                                        GenerationState.Complete(
                                            bitmap,
                                            returnedSeed,
                                            genMs,
                                            transferMs,
                                        ),
                                    )

                                    Log.d(
                                        "BgGenService",
                                        "Generation completed, waiting for UI to consume bitmap",
                                    )

                                    // Wait for UI to consume the bitmap with timeout
                                    val waitStartTime = System.currentTimeMillis()
                                    val consumed = withTimeoutOrNull(5000L) {
                                        _bitmapConsumed.first { it }
                                    }
                                    if (consumed == null) {
                                        Log.w(
                                            "BgGenService",
                                            "Timeout waiting for bitmap consumption",
                                        )
                                    }

                                    Log.d(
                                        "BgGenService",
                                        "Bitmap consumed, stopping service. Wait time: ${System.currentTimeMillis() - waitStartTime}ms",
                                    )
                                    completed = true
                                    stopSelf()
                                    // The stream carries nothing after complete; leaving
                                    // the loop here avoids a blocked readLine() racing the
                                    // service shutdown (stopSelf -> onDestroy cancels the
                                    // call, which would surface as "Socket closed").
                                    break@readLoop
                                }

                                "error" -> {
                                    val errorMsg =
                                        message.optString("message", "unknown error")
                                    Log.e(
                                        "BgGenService",
                                        "Received error message: $errorMsg",
                                    )
                                    throw IOException(errorMsg)
                                }
                            }
                        }
                    }
                }
            }
        } catch (e: Exception) {
            if (completed) {
                // Result already delivered; a teardown exception from the
                // closing socket must not overwrite the Complete state.
                Log.d("GenerationService", "post-completion teardown: ${e.message}")
            } else if (cancelRequested) {
                // User interrupted: the cancelled call throws on its blocked
                // read; this is the expected exit, not an error.
                Log.d("GenerationService", "generation cancelled")
                updateState(GenerationState.Idle)
            } else {
                Log.e("GenerationService", "generation error", e)
                updateState(
                    GenerationState.Error(
                        e.message ?: this@BackgroundGenerationService.getString(R.string.unknown_error),
                    ),
                )
            }
            stopSelf()
        } finally {
            activeCall = null
        }
    }

    // Expands packed RGB bytes into ARGB ints; stops at whichever buffer ends
    // first so a short payload can never index out of bounds.
    private fun rgbBytesToPixels(rgb: ByteArray, pixels: IntArray) {
        val count = minOf(pixels.size, rgb.size / 3)
        for (i in 0 until count) {
            val index = i * 3
            val r = rgb[index].toInt() and 0xFF
            val g = rgb[index + 1].toInt() and 0xFF
            val b = rgb[index + 2].toInt() and 0xFF
            pixels[i] = (0xFF shl 24) or (r shl 16) or (g shl 8) or b
        }
    }

    private fun rgbaBytesToPixels(rgba: ByteArray, pixels: IntArray) {
        val count = minOf(pixels.size, rgba.size / 4)
        for (i in 0 until count) {
            val index = i * 4
            val r = rgba[index].toInt() and 0xFF
            val g = rgba[index + 1].toInt() and 0xFF
            val b = rgba[index + 2].toInt() and 0xFF
            val a = rgba[index + 3].toInt() and 0xFF
            pixels[i] = (a shl 24) or (r shl 16) or (g shl 8) or b
        }
    }

    private fun createNotificationChannel() {
        val name = "Image Generation"
        val descriptionText = "Background image generation"
        val importance = NotificationManager.IMPORTANCE_LOW
        val channel = NotificationChannel(CHANNEL_ID, name, importance).apply {
            description = descriptionText
        }
        notificationManager.createNotificationChannel(channel)
    }

    private fun createNotification(progress: Float): Notification {
        val openAppIntent = packageManager.getLaunchIntentForPackage(packageName)?.apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_NEW_TASK
        }
        val pendingIntent = PendingIntent.getActivity(
            this,
            0,
            openAppIntent,
            PendingIntent.FLAG_IMMUTABLE,
        )

        return NotificationCompat.Builder(this, CHANNEL_ID)
            .setContentTitle(this.getString(R.string.generating_notify))
            .setContentText("Progress: ${(progress * 100).toInt()}%")
            .setProgress(100, (progress * 100).toInt(), false)
            .setSmallIcon(R.drawable.ic_launcher_monochrome)
            .setContentIntent(pendingIntent)
            .setOngoing(true)
            .build()
    }

    private fun updateNotification(progress: Float) {
        // The system rate-limits notification updates; posting one per
        // diffusion step just gets dropped, so throttle to ~2 per second.
        val now = SystemClock.elapsedRealtime()
        if (now - lastProgressNotifyAt < 500) return
        lastProgressNotifyAt = now
        notificationManager.notify(NOTIFICATION_ID, createNotification(progress))
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onTimeout(startId: Int) {
        super.onTimeout(startId)
        handleTimeout(0)
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        super.onTimeout(startId, fgsType)
        handleTimeout(fgsType)
    }

    private fun handleTimeout(fgsType: Int) {
        Log.e("GenerationService", "Foreground service timeout (fgsType=$fgsType)")
        updateState(GenerationState.Error("Service timeout"))
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        super.onDestroy()
        activeCall?.cancel()
        serviceScope.cancel()

        if (_generationState.value is GenerationState.Error) {
            resetState()
        }

        _isServiceRunning.value = false
        Log.d("GenerationService", "service destroyed, isServiceRunning set to false")
    }
}
