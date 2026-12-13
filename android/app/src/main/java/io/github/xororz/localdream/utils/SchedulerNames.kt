package io.github.xororz.localdream.utils

fun schedulerDisplayName(id: String?): String {
    if (id.isNullOrBlank()) return ""
    // ComfyDream: 新格式 "sampler|scheduler" 与旧 LD id 都走统一显示。
    return ComfySamplers.display(id)
}
