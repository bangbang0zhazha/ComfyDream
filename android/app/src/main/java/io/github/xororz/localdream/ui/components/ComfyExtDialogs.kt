package io.github.xororz.localdream.ui.components

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Delete
import androidx.compose.material.icons.filled.Edit
import androidx.compose.material.icons.filled.Search
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Slider
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import io.github.xororz.localdream.data.LoraLibrary
import kotlin.math.roundToInt

/**
 * ComfyDream: a modal picker for LoRA / VAE / text encoder.
 *
 * Candidates come from the connected ComfyUI host (per-model loras/vaes/
 * text_encoders). Selection is persisted by the caller into comfy_ext prefs.
 *
 * No explanatory paragraph is shown — the list and search speak for
 * themselves, matching the reference where the long comment was removed.
 */

private fun shortName(full: String): String = full.substringAfterLast('/').removeSuffix(".safetensors")

/** Parse a stored "a:0.8,b:0.6" string into (name, weight) pairs. */
private fun parseWeights(raw: String): Map<String, Float> = raw
    .split(',')
    .map { it.trim() }
    .filter { it.isNotEmpty() }
    .mapNotNull { part ->
        val i = part.lastIndexOf(':')
        if (i > 0) {
            val w = part.substring(i + 1).toFloatOrNull() ?: 1f
            part.substring(0, i).trim() to w
        } else {
            part to 1f
        }
    }
    .toMap()

private fun formatWeights(sel: Map<String, Float>): String = sel
    .entries.joinToString(",") { (name, w) ->
        if (w == 1f) name else "$name:${(w * 100).roundToInt() / 100f}"
    }

@Composable
fun LoraPickerDialog(
    candidates: List<String>,
    current: String,
    onConfirm: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    val context = LocalContext.current
    var query by remember { mutableStateOf("") }
    // Bumping this after an edit forces the whole list (names/triggers) to refresh.
    var libraryRevision by remember { mutableIntStateOf(0) }
    var editingFile by remember { mutableStateOf<String?>(null) }
    var showPresetLibrary by remember { mutableStateOf(false) }
    var showSavePreset by remember { mutableStateOf(false) }

    val initial = remember(current) { parseWeights(current) }
    val selected = remember(current) {
        mutableStateListOf<String>().also { it.addAll(initial.keys.filter { n -> n in candidates }) }
    }
    val weights = remember(current) { mutableStateOf(initial.toMutableMap()) }

    // libraryRevision read here so Compose recomputes names after an edit.
    libraryRevision
    val filtered = candidates.filter { file ->
        LoraLibrary.displayName(context, file).contains(query, ignoreCase = true) ||
            shortName(file).contains(query, ignoreCase = true)
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = {
            Column {
                Text("LoRA")
                Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                    TextButton(onClick = { showPresetLibrary = true }) {
                        Text("配置库")
                    }
                    TextButton(onClick = { showSavePreset = true }) {
                        Text("保存当前")
                    }
                }
            }
        },
        text = {
            Column {
                OutlinedTextField(
                    value = query,
                    onValueChange = { query = it },
                    label = { Text("搜索 LoRA") },
                    leadingIcon = { Icon(Icons.Default.Search, contentDescription = null) },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                LazyColumn(modifier = Modifier.fillMaxWidth().height(360.dp)) {
                    items(filtered, key = { it }) { file ->
                        val checked = file in selected
                        val entry = LoraLibrary.get(context, file)
                        val display = entry.name.ifBlank { shortName(file) }
                        Column(
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(vertical = 4.dp),
                        ) {
                            Row(
                                verticalAlignment = Alignment.CenterVertically,
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Checkbox(
                                    checked = checked,
                                    onCheckedChange = { now ->
                                        if (now) {
                                            if (file !in selected) selected.add(file)
                                        } else {
                                            selected.remove(file)
                                        }
                                    },
                                )
                                Column(modifier = Modifier.weight(1f)) {
                                    Text(
                                        text = display,
                                        style = MaterialTheme.typography.bodyLarge,
                                        maxLines = 2,
                                        overflow = TextOverflow.Ellipsis,
                                    )
                                    Text(
                                        text = if (entry.triggers.isNotBlank()) {
                                            "触发词: ${entry.triggers}"
                                        } else {
                                            shortName(file)
                                        },
                                        style = MaterialTheme.typography.labelSmall,
                                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                                        maxLines = 2,
                                        overflow = TextOverflow.Ellipsis,
                                    )
                                }
                                IconButton(onClick = { editingFile = file }) {
                                    Icon(
                                        Icons.Default.Edit,
                                        contentDescription = "编辑 LoRA",
                                    )
                                }
                            }
                            if (checked) {
                                var w by remember(file) {
                                    mutableFloatStateOf(weights.value[file] ?: 1f)
                                }
                                Row(
                                    verticalAlignment = Alignment.CenterVertically,
                                    modifier = Modifier.fillMaxWidth().padding(start = 48.dp, end = 8.dp),
                                ) {
                                    Text("强度", style = MaterialTheme.typography.bodySmall)
                                    Slider(
                                        value = w,
                                        onValueChange = {
                                            w = it
                                            weights.value[file] = it
                                        },
                                        valueRange = -1f..2f,
                                        steps = 29,
                                        modifier = Modifier
                                            .weight(1f)
                                            .padding(horizontal = 8.dp),
                                    )
                                    Text(
                                        text = String.format("%.2f", w),
                                        style = MaterialTheme.typography.bodySmall,
                                    )
                                }
                            }
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = {
                val chosen = selected.associateWith { weights.value[it] ?: 1f }
                onConfirm(formatWeights(chosen))
            }) { Text("完成") }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("取消") }
        },
    )

    editingFile?.let { file ->
        LoraEditDialog(
            file = file,
            onSave = { name, triggers ->
                LoraLibrary.save(context, file, name, triggers)
                editingFile = null
                libraryRevision++
            },
            onDismiss = { editingFile = null },
        )
    }

    if (showSavePreset) {
        SaveLoraPresetDialog(
            currentSelection = {
                val chosen = selected.associateWith { weights.value[it] ?: 1f }
                formatWeights(chosen)
            },
            onSave = { name, loras ->
                LoraLibrary.savePreset(context, name, loras)
                showSavePreset = false
            },
            onDismiss = { showSavePreset = false },
        )
    }

    if (showPresetLibrary) {
        LoraPresetLibraryDialog(
            onLoad = { loras ->
                // Replace the current selection with the saved stack.
                val parsed = parseWeights(loras)
                selected.clear()
                selected.addAll(parsed.keys.filter { it in candidates })
                weights.value = parsed.toMutableMap()
                showPresetLibrary = false
            },
            onDismiss = { showPresetLibrary = false },
        )
    }
}

/** Save the current LoRA stack as a named, reusable preset. */
@Composable
private fun SaveLoraPresetDialog(
    currentSelection: () -> String,
    onSave: (String, String) -> Unit,
    onDismiss: () -> Unit,
) {
    var name by remember { mutableStateOf("") }
    val loras = remember { currentSelection() }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("保存配置库") },
        text = {
            Column {
                Text(
                    text = if (loras.isBlank()) "当前未选择 LoRA" else "将当前 LoRA 组合保存为一个命名配置",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(modifier = Modifier.height(8.dp))
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it },
                    label = { Text("配置名称") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
            }
        },
        confirmButton = {
            TextButton(
                onClick = { if (name.isNotBlank()) onSave(name, loras) },
                enabled = name.isNotBlank(),
            ) { Text("保存") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("取消") } },
    )
}

/** Browse saved LoRA stacks: load / rename / delete. */
@Composable
private fun LoraPresetLibraryDialog(
    onLoad: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    val context = LocalContext.current
    var revision by remember { mutableIntStateOf(0) }
    var renaming by remember { mutableStateOf<LoraLibrary.Preset?>(null) }
    revision
    val presets = LoraLibrary.presets(context)

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("LoRA 配置库") },
        text = {
            if (presets.isEmpty()) {
                Text("还没有保存的配置。先在 LoRA 弹窗点「保存当前」。")
            } else {
                LazyColumn(modifier = Modifier.height(360.dp)) {
                    items(presets, key = { it.id }) { preset ->
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = preset.name,
                                    style = MaterialTheme.typography.bodyLarge,
                                    maxLines = 1,
                                    overflow = TextOverflow.Ellipsis,
                                )
                                Text(
                                    text = preset.loras.split(',')
                                        .map { LoraLibrary.displayName(context, it.substringBeforeLast(':')) }
                                        .joinToString(", "),
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    maxLines = 2,
                                    overflow = TextOverflow.Ellipsis,
                                )
                            }
                            TextButton(onClick = { onLoad(preset.loras) }) { Text("载入") }
                            IconButton(onClick = { renaming = preset }) {
                                Icon(Icons.Default.Edit, contentDescription = "重命名")
                            }
                            IconButton(onClick = {
                                LoraLibrary.deletePreset(context, preset.id)
                                revision++
                            }) {
                                Icon(Icons.Default.Delete, contentDescription = "删除")
                            }
                        }
                    }
                }
            }
        },
        confirmButton = { TextButton(onClick = onDismiss) { Text("关闭") } },
        dismissButton = {},
    )

    renaming?.let { preset ->
        var newName by remember(preset.id) { mutableStateOf(preset.name) }
        AlertDialog(
            onDismissRequest = { renaming = null },
            title = { Text("重命名配置") },
            text = {
                OutlinedTextField(
                    value = newName,
                    onValueChange = { newName = it },
                    label = { Text("配置名称") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
            },
            confirmButton = {
                TextButton(onClick = {
                    if (newName.isNotBlank()) {
                        LoraLibrary.renamePreset(context, preset.id, newName)
                        renaming = null
                        revision++
                    }
                }) { Text("保存") }
            },
            dismissButton = { TextButton(onClick = { renaming = null }) { Text("取消") } },
        )
    }
}

/** Edit the local display name and trigger words for one LoRA file. */
@Composable
private fun LoraEditDialog(
    file: String,
    onSave: (String, String) -> Unit,
    onDismiss: () -> Unit,
) {
    val context = LocalContext.current
    val entry = remember(file) { LoraLibrary.get(context, file) }
    var name by remember(file) { mutableStateOf(entry.name) }
    var triggers by remember(file) { mutableStateOf(entry.triggers) }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("编辑 LoRA") },
        text = {
            Column {
                Text(
                    text = LoraLibrary.shortName(file),
                    style = MaterialTheme.typography.labelMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
                Spacer(modifier = Modifier.height(8.dp))
                OutlinedTextField(
                    value = name,
                    onValueChange = { name = it },
                    label = { Text("显示名称（重命名）") },
                    singleLine = true,
                    modifier = Modifier.fillMaxWidth(),
                )
                Spacer(modifier = Modifier.height(8.dp))
                OutlinedTextField(
                    value = triggers,
                    onValueChange = { triggers = it },
                    label = { Text("触发词（英文逗号分隔）") },
                    modifier = Modifier.fillMaxWidth(),
                    minLines = 2,
                    maxLines = 4,
                )
            }
        },
        confirmButton = {
            TextButton(onClick = { onSave(name, triggers) }) { Text("保存") }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("取消") }
        },
    )
}

@Composable
fun SingleChoiceDialog(
    title: String,
    candidates: List<String>,
    current: String,
    onConfirm: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    var chosen by remember { mutableStateOf(current) }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(title) },
        text = {
            if (candidates.isEmpty()) {
                Text("无可选项（宿主未提供）")
            } else {
                LazyColumn(modifier = Modifier.height(360.dp)) {
                    items(candidates, key = { it }) { name ->
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            modifier = Modifier
                                .fillMaxWidth()
                                .padding(vertical = 2.dp),
                        ) {
                            RadioButton(
                                selected = chosen == name,
                                onClick = { chosen = name },
                            )
                            Text(
                                text = shortName(name),
                                style = MaterialTheme.typography.bodyLarge,
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis,
                            )
                        }
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { onConfirm(chosen) }) { Text("确定") }
        },
        dismissButton = {
            TextButton(onClick = onDismiss) { Text("取消") }
        },
    )
}
