package io.github.xororz.localdream.data

import android.content.Context
import androidx.core.content.edit
import org.json.JSONArray
import org.json.JSONObject

/**
 * ComfyDream: a device-wide library for LoRA files reported by the ComfyUI host.
 *
 * A LoRA file is identified by the exact candidate string supplied by the host
 * (e.g. "loras/foo.safetensors"). For each file the user can store:
 *   - a display name (rename, purely local — never sent to the host)
 *   - trigger words (comma separated), prepended to the prompt at generation
 *
 * The library is global (not per model) because the same LoRA file can be used
 * by several models; renaming / trigger words belong to the file, not to one
 * model's selection. Stored as a JSON array under "comfy_ext" -> "lora_library".
 */
object LoraLibrary {
    private const val PREFS = "comfy_ext"
    private const val KEY_LIBRARY = "lora_library"
    private const val KEY_PRESETS = "lora_presets"

    data class Entry(val file: String, val name: String, val triggers: String)

    /** A saved, reusable LoRA stack (the current selection + weights). */
    data class Preset(val id: Long, val name: String, val loras: String)

    fun shortName(file: String): String =
        file.substringAfterLast('/').removeSuffix(".safetensors")

    /**
     * ComfyDream: parse a stored "file:weight,file:weight" selection into
     * display pairs (display name, weight string). Used by the generation
     * params detail dialog and the reproduce/share dialogs so LoRA shows up
     * as "name … weight" instead of being absent.
     */
    fun displayEntries(context: Context, lorasRaw: String): List<Pair<String, String>> =
        lorasRaw.split(',')
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .map { part ->
                val i = part.lastIndexOf(':')
                if (i > 0 && part.substring(i + 1).toFloatOrNull() != null) {
                    val file = part.substring(0, i).trim()
                    val w = part.substring(i + 1).trim()
                    displayName(context, file) to w
                } else {
                    displayName(context, part) to ""
                }
            }

    /** Human-readable one-line summary of a LoRA selection for previews. */
    fun displaySummary(context: Context, lorasRaw: String): String =
        displayEntries(context, lorasRaw).joinToString(", ") { (name, w) ->
            if (w.isBlank()) name else "$name $w"
        }

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    private fun readAll(context: Context): MutableList<Entry> {
        val raw = prefs(context).getString(KEY_LIBRARY, "").orEmpty()
        if (raw.isBlank()) return mutableListOf()
        val result = mutableListOf<Entry>()
        runCatching {
            val arr = JSONArray(raw)
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                val file = o.optString("f")
                if (file.isBlank()) continue
                result += Entry(
                    file = file,
                    name = o.optString("n"),
                    triggers = o.optString("t"),
                )
            }
        }
        return result
    }

    private fun writeAll(context: Context, entries: List<Entry>) {
        val arr = JSONArray()
        entries.forEach { e ->
            arr.put(
                JSONObject()
                    .put("f", e.file)
                    .put("n", e.name)
                    .put("t", e.triggers),
            )
        }
        prefs(context).edit { putString(KEY_LIBRARY, arr.toString()) }
    }

    fun all(context: Context): Map<String, Entry> = readAll(context).associateBy { it.file }

    fun get(context: Context, file: String): Entry =
        readAll(context).firstOrNull { it.file == file } ?: Entry(file, "", "")

    /** Display name with rename applied; falls back to the file's short name. */
    fun displayName(context: Context, file: String): String =
        get(context, file).name.ifBlank { shortName(file) }

    fun triggers(context: Context, file: String): String = get(context, file).triggers

    fun save(context: Context, file: String, name: String, triggers: String) {
        if (file.isBlank()) return
        val all = readAll(context)
        val idx = all.indexOfFirst { it.file == file }
        val entry = Entry(file, name.trim(), triggers.trim())
        if (idx >= 0) all[idx] = entry else all.add(entry)
        writeAll(context, all)
    }

    // ----- trigger word helpers -----

    /** Parse a stored "a:0.8,b:0.6" lora selection into plain file names. */
    private fun selectedFiles(lorasRaw: String): List<String> = lorasRaw
        .split(',')
        .map { it.trim() }
        .filter { it.isNotEmpty() }
        .map { part ->
            val i = part.lastIndexOf(':')
            if (i > 0 && part.substring(i + 1).toFloatOrNull() != null) {
                part.substring(0, i).trim()
            } else {
                part
            }
        }

    /** All distinct trigger tokens known to the library, longest first. */
    fun knownTriggerTokens(context: Context): List<String> = readAll(context)
        .flatMap { it.triggers.split(',') }
        .map { it.trim() }
        .filter { it.isNotEmpty() }
        .distinctBy { it.lowercase() }
        .sortedByDescending { it.length }

    /** Ordered, de-duplicated trigger words for the currently selected LoRAs. */
    private fun triggerTokensFor(context: Context, lorasRaw: String): List<String> {
        val map = all(context)
        return selectedFiles(lorasRaw)
            .flatMap { file -> (map[file]?.triggers ?: "").split(',') }
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .distinctBy { it.lowercase() }
    }

    /**
     * Prepend the selected LoRAs' trigger words to [userPrompt].
     *
     * Stored triggers are plain English tokens ("girl, best quality"). At
     * injection each token gets an "@" prefix and tokens are joined with a
     * comma + space, e.g. "@girl, @best quality, <user prompt>".
     * Already-present injected triggers are not added a second time.
     */
    fun composePrompt(context: Context, lorasRaw: String, userPrompt: String): String {
        val triggers = triggerTokensFor(context, lorasRaw)
        if (triggers.isEmpty()) return userPrompt
        val injected = triggers.map { "@$it" }
        val present = userPrompt.split(',')
            .map { it.trim().removePrefix("@").trim().lowercase() }
            .toSet()
        val missing = injected.filterNot { it.removePrefix("@").lowercase() in present }
        if (missing.isEmpty()) return userPrompt
        return if (userPrompt.isBlank()) {
            missing.joinToString(", ") + ", "
        } else {
            missing.joinToString(", ") + ", " + userPrompt.trimStart()
        }
    }

    /**
     * Remove known trigger tokens from a reused prompt (reproduce / import),
     * so triggers are not duplicated when generation re-adds them from the
     * current LoRA selection. Matches both "@token" and bare "token".
     */
    fun stripTriggers(context: Context, text: String): String {
        val known = knownTriggerTokens(context).map { it.lowercase() }.toSet()
        if (known.isEmpty()) return text
        val kept = text.split(',')
            .map { it.trim() }
            .filter { it.isNotEmpty() }
            .filterNot { tok -> tok.removePrefix("@").trim().lowercase() in known }
        return kept.joinToString(", ")
    }

    /** Trigger words already present in a stored prompt (for the params detail). */
    fun triggersInPrompt(context: Context, prompt: String): List<String> {
        val known = knownTriggerTokens(context)
        val tokens = prompt.split(',')
            .map { it.trim().removePrefix("@").trim().lowercase() }
            .toSet()
        return known.filter { it.lowercase() in tokens }
    }

    // ----- LoRA stack presets ("库") -----

    private fun readPresets(context: Context): MutableList<Preset> {
        val raw = prefs(context).getString(KEY_PRESETS, "").orEmpty()
        val result = mutableListOf<Preset>()
        if (raw.isBlank()) return result
        runCatching {
            val arr = JSONArray(raw)
            for (i in 0 until arr.length()) {
                val o = arr.optJSONObject(i) ?: continue
                result += Preset(
                    id = o.optLong("i"),
                    name = o.optString("n"),
                    loras = o.optString("l"),
                )
            }
        }
        return result
    }

    private fun writePresets(context: Context, presets: List<Preset>) {
        val arr = JSONArray()
        presets.forEach { p ->
            arr.put(JSONObject().put("i", p.id).put("n", p.name).put("l", p.loras))
        }
        prefs(context).edit { putString(KEY_PRESETS, arr.toString()) }
    }

    fun presets(context: Context): List<Preset> = readPresets(context).toList()

    /** Save the current LoRA stack as a new named preset. */
    fun savePreset(context: Context, name: String, loras: String): Long {
        val id = System.currentTimeMillis()
        val all = readPresets(context)
        all.add(0, Preset(id, name.trim(), loras))
        writePresets(context, all)
        return id
    }

    fun renamePreset(context: Context, id: Long, name: String) {
        val all = readPresets(context)
        val idx = all.indexOfFirst { it.id == id }
        if (idx >= 0) {
            all[idx] = all[idx].copy(name = name.trim())
            writePresets(context, all)
        }
    }

    fun deletePreset(context: Context, id: Long) {
        writePresets(context, readPresets(context).filterNot { it.id == id })
    }
}
