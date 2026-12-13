package io.github.xororz.localdream.utils

/**
 * ComfyUI KSampler 的完整采样器/调度器清单，与网关从 /object_info/KSampler
 * 读到的列表保持一致（45 个 sampler_name + 9 个 scheduler）。
 *
 * 高级设置里选中的值编码成 "sampler|scheduler" 传给网关；网关识别到 "|"
 * 就拆开原样写进 KSampler 节点，不再经过旧的 LD 调度器映射。
 */
object ComfySamplers {
    /** id 必须与 ComfyUI sampler_name 完全一致，显示名沿用 SD 社区习惯。 */
    val SAMPLERS: List<Pair<String, String>> = listOf(
        "euler" to "Euler",
        "euler_cfg_pp" to "Euler CFG++",
        "euler_ancestral" to "Euler a",
        "euler_ancestral_cfg_pp" to "Euler a CFG++",
        "heun" to "Heun",
        "heunpp2" to "HeunPP2",
        "exp_heun_2_x0" to "Exp Heun 2 X0",
        "exp_heun_2_x0_sde" to "Exp Heun 2 X0 SDE",
        "dpm_2" to "DPM2",
        "dpm_2_ancestral" to "DPM2 a",
        "lms" to "LMS",
        "dpm_fast" to "DPM Fast",
        "dpm_adaptive" to "DPM Adaptive",
        "dpmpp_2s_ancestral" to "DPM++ 2S a",
        "dpmpp_2s_ancestral_cfg_pp" to "DPM++ 2S a CFG++",
        "dpmpp_sde" to "DPM++ SDE",
        "dpmpp_sde_gpu" to "DPM++ SDE GPU",
        "dpmpp_2m" to "DPM++ 2M",
        "dpmpp_2m_cfg_pp" to "DPM++ 2M CFG++",
        "dpmpp_2m_sde" to "DPM++ 2M SDE",
        "dpmpp_2m_sde_gpu" to "DPM++ 2M SDE GPU",
        "dpmpp_2m_sde_heun" to "DPM++ 2M SDE Heun",
        "dpmpp_2m_sde_heun_gpu" to "DPM++ 2M SDE Heun GPU",
        "dpmpp_3m_sde" to "DPM++ 3M SDE",
        "dpmpp_3m_sde_gpu" to "DPM++ 3M SDE GPU",
        "ddpm" to "DDPM",
        "lcm" to "LCM",
        "ipndm" to "iPNDM",
        "ipndm_v" to "iPNDM-V",
        "deis" to "DEIS",
        "cfgpp_ud10_ab" to "CFG++ UD10 AB",
        "res_multistep" to "Res Multistep",
        "res_multistep_cfg_pp" to "Res Multistep CFG++",
        "res_multistep_ancestral" to "Res Multistep a",
        "res_multistep_ancestral_cfg_pp" to "Res Multistep a CFG++",
        "gradient_estimation" to "Gradient Est",
        "gradient_estimation_cfg_pp" to "Gradient Est CFG++",
        "er_sde" to "ER SDE",
        "seeds_2" to "SEEDS2",
        "seeds_3" to "SEEDS3",
        "sa_solver" to "SA Solver",
        "sa_solver_pece" to "SA Solver PECE",
        "ddim" to "DDIM",
        "uni_pc" to "UniPC",
        "uni_pc_bh2" to "UniPC BH2",
    )

    /** id 必须与 ComfyUI scheduler 完全一致。 */
    val SCHEDULERS: List<Pair<String, String>> = listOf(
        "simple" to "Simple",
        "sgm_uniform" to "SGM Uniform",
        "karras" to "Karras",
        "exponential" to "Exponential",
        "ddim_uniform" to "DDIM Uniform",
        "beta" to "Beta",
        "normal" to "Normal",
        "linear_quadratic" to "Linear Quadratic",
        "kl_optimal" to "KL Optimal",
    )

    /** 旧版 LD 调度器 id → ComfyUI (sampler, scheduler)，用于兼容历史参数。 */
    private val LEGACY = mapOf(
        "dpm" to ("dpmpp_2m" to "normal"),
        "dpm_karras" to ("dpmpp_2m" to "karras"),
        "dpm_sde" to ("dpmpp_2m_sde" to "normal"),
        "dpm_sde_karras" to ("dpmpp_2m_sde" to "karras"),
        "euler" to ("euler" to "normal"),
        "euler_karras" to ("euler" to "karras"),
        "euler_a" to ("euler_ancestral" to "normal"),
        "euler_a_karras" to ("euler_ancestral" to "karras"),
        "lcm" to ("lcm" to "normal"),
    )

    fun encode(sampler: String, scheduler: String): String = "$sampler|$scheduler"

    /** 把 state 里的字符串解析成 (sampler, scheduler)。兼容旧 LD id。 */
    fun parse(value: String?): Pair<String, String> {
        val v = value.orEmpty()
        if (v.contains('|')) {
            val parts = v.split('|', limit = 2)
            return parts[0] to parts[1]
        }
        return LEGACY[v.lowercase()] ?: ("dpmpp_2m" to "normal")
    }

    /** 历史/分享里显示成 "DPM++ 2M / Karras"，旧 id 也走同样格式。 */
    fun display(value: String?): String {
        val (sampler, scheduler) = parse(value)
        val sLabel = SAMPLERS.firstOrNull { it.first == sampler }?.second ?: sampler
        val cLabel = SCHEDULERS.firstOrNull { it.first == scheduler }?.second ?: scheduler
        return "$sLabel / $cLabel"
    }
}
