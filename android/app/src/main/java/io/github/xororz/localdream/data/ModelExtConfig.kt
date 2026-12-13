package io.github.xororz.localdream.data

import android.content.Context
import androidx.core.content.edit

/**
 * Per-model ComfyUI extension settings: the LoRA stack, VAE and text encoder
 * chosen for one specific model.
 *
 * Historically these lived in three GLOBAL keys in "comfy_ext"
 * ("loras" / "vae" / "text_encoder"), so every model shared one selection.
 * Switching models then injected another architecture's LoRA/VAE/TE into the
 * graph, which is the source of the "switch model -> generation error" bug.
 *
 * Everything is now keyed by model id:
 *   <field>|<modelId>  ->  value
 * stored under a single preference blob, mirroring ModelNotes. Model ids are
 * ComfyUI filenames (no '|' / newline), so '|' is a safe separator; split at
 * the FIRST '|' only.
 *
 * On first access the legacy global values are migrated into the currently
 * requested model and then removed, so an existing install keeps its last
 * selection without leaking it to every other model afterwards.
 */
object ModelExtConfig {
    private const val PREFS_NAME = "comfy_ext"
    private const val KEY_DATA = "model_ext"

    private const val FIELD_LORAS = "loras"
    private const val FIELD_VAE = "vae"
    private const val FIELD_TE = "text_encoder"

    // Legacy global keys, migrated once.
    private const val LEGACY_LORAS = "loras"
    private const val LEGACY_VAE = "vae"
    private const val LEGACY_TE = "text_encoder"

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    // Map<(field, modelId), value> encoded as "field|modelId|value" lines.
    // LoRA strings may contain '|'? They are "name:strength,name:strength";
    // filenames can contain '|' only in theory — split at the first two '|'.
    private fun readAll(context: Context): MutableMap<Pair<String, String>, String> =
        prefs(context).getString(KEY_DATA, "").orEmpty()
            .lineSequence()
            .mapNotNull { line ->
                val first = line.indexOf('|')
                if (first <= 0) return@mapNotNull null
                val second = line.indexOf('|', first + 1)
                if (second <= first + 1) return@mapNotNull null
                val field = line.substring(0, first)
                val id = line.substring(first + 1, second)
                val value = line.substring(second + 1)
                (field to id) to value
            }
            .toMap()
            .toMutableMap()

    private fun save(context: Context, all: Map<Pair<String, String>, String>) {
        val encoded = all.entries.joinToString("\n") { (k, v) -> "${k.first}|${k.second}|$v" }
        prefs(context).edit { putString(KEY_DATA, encoded) }
    }

    /**
     * Migrate the old global selection into [modelId] exactly once, then drop
     * the global keys so they can never leak into another model again.
     */
    private fun migrateLegacy(context: Context, modelId: String) {
        val p = prefs(context)
        if (!p.contains(LEGACY_LORAS) && !p.contains(LEGACY_VAE) && !p.contains(LEGACY_TE)) return
        val all = readAll(context)
        val fields = listOf(
            FIELD_LORAS to (p.getString(LEGACY_LORAS, "") ?: ""),
            FIELD_VAE to (p.getString(LEGACY_VAE, "") ?: ""),
            FIELD_TE to (p.getString(LEGACY_TE, "") ?: ""),
        )
        for ((field, value) in fields) {
            if (value.isNotBlank() && !all.containsKey(field to modelId)) {
                all[field to modelId] = value
            }
        }
        save(context, all)
        p.edit {
            remove(LEGACY_LORAS)
            remove(LEGACY_VAE)
            remove(LEGACY_TE)
        }
    }

    fun getLoras(context: Context, modelId: String): String {
        if (modelId.isBlank()) return ""
        migrateLegacy(context, modelId)
        return readAll(context)[FIELD_LORAS to modelId].orEmpty()
    }

    fun getVae(context: Context, modelId: String): String {
        if (modelId.isBlank()) return ""
        migrateLegacy(context, modelId)
        return readAll(context)[FIELD_VAE to modelId].orEmpty()
    }

    fun getTextEncoder(context: Context, modelId: String): String {
        if (modelId.isBlank()) return ""
        migrateLegacy(context, modelId)
        return readAll(context)[FIELD_TE to modelId].orEmpty()
    }

    fun setLoras(context: Context, modelId: String, value: String) =
        set(context, modelId, FIELD_LORAS, value)

    fun setVae(context: Context, modelId: String, value: String) =
        set(context, modelId, FIELD_VAE, value)

    fun setTextEncoder(context: Context, modelId: String, value: String) =
        set(context, modelId, FIELD_TE, value)

    private fun set(context: Context, modelId: String, field: String, value: String) {
        if (modelId.isBlank()) return
        // Prime migration first so a brand-new per-model write doesn't get
        // overwritten by a later legacy migration for the same model.
        migrateLegacy(context, modelId)
        val all = readAll(context)
        val key = field to modelId
        if (value.isBlank()) {
            all.remove(key)
        } else {
            all[key] = value.replace('\n', ' ').replace('\r', ' ')
        }
        save(context, all)
    }
}
