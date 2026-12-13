package io.github.xororz.localdream.data

import android.content.Context
import androidx.core.content.edit

// User-authored notes for models, persisted in SharedPreferences.
//
// Stored as one line per model:  <id>|<note>
// Model ids are directory names and never contain '|' or '\n'. Notes may
// contain '|' but not newlines (the editor is single-line), so '|' is a safe
// separator: split at the FIRST '|' only.
object ModelNotes {
    private const val PREFS_NAME = "app_prefs"
    private const val KEY = "model_notes"

    private fun prefs(context: Context) =
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private fun readAll(context: Context): Map<String, String> =
        prefs(context).getString(KEY, "").orEmpty()
            .lineSequence()
            .mapNotNull { line ->
                val i = line.indexOf('|')
                if (i <= 0) null else line.substring(0, i) to line.substring(i + 1)
            }
            .toMap()

    fun get(context: Context, id: String): String = readAll(context)[id].orEmpty()

    fun snapshot(context: Context): Map<String, String> = readAll(context)

    fun set(context: Context, id: String, note: String) {
        val all = readAll(context).toMutableMap()
        val clean = note.replace('\n', ' ').replace('\r', ' ')
        if (clean.isBlank()) {
            all.remove(id)
        } else {
            all[id] = clean
        }
        save(context, all)
    }

    fun remove(context: Context, id: String) {
        val all = readAll(context).toMutableMap()
        if (all.remove(id) != null) save(context, all)
    }

    // Keep a note attached to a model when its id changes on rename.
    fun rename(context: Context, oldId: String, newId: String) {
        val all = readAll(context)
        val note = all[oldId] ?: return
        val next = all.toMutableMap().apply {
            remove(oldId)
            put(newId, note)
        }
        save(context, next)
    }

    private fun save(context: Context, all: Map<String, String>) {
        val encoded = all.entries.joinToString("\n") { (id, note) -> "$id|$note" }
        prefs(context).edit { putString(KEY, encoded) }
    }
}
