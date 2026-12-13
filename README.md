# ComfyDream

把电脑上的 ComfyUI（秋叶整合包）变成手机 App 的远程生图后端。

- 手机端是基于 [Local Dream](https://github.com/xororz/local-dream) 官方源码改造的 **独立 App**：保留原版 Material You / 壁纸取色 / 布局与交互，只把"本地推理"换成"远程 ComfyUI"。
- 电脑端是一个纯 Python 标准库实现的网关：**不需要 pip 安装任何依赖**，把秋叶整合包的 ComfyUI（8188）桥接成 App 需要的接口，并顺带提供 Stable Diffusion WebUI 兼容接口给酒馆（SillyTavern）用。
- App 包名 `com.comfy.dream`、独立签名，可与原版 Local Dream 共存。
- 仓库不含任何预置 IP、Tailscale 地址、API Key 或签名私钥；首次使用由使用者自己填写电脑地址。

```
手机 ComfyDream ──LAN / Tailscale──> 电脑网关 8189/8808/8081 ──> ComfyUI 8188
                                          │
                                          └── sdapi (8081) ──> 本机酒馆 App
```

## 目录

```
android/   改造后的 Android 工程（Kotlin / Compose）
server/    Python 网关（gateway.py + ld_bridge.py + archs.py + 诊断网页）
```

## 一、电脑端：部署网关

前置条件：电脑上已安装并启动**秋叶 ComfyUI 整合包**，ComfyUI 监听 `127.0.0.1:8188`。模型放进整合包自己的 `models/` 目录即可，网关会从 ComfyUI 动态读取，无需在这里配置模型清单。

```bash
cd server
python gateway.py
```

看到三行即成功：

```
ComfyUI 网关已启动 ... v1.21.0
ComfyUI 兼容中继已启动 ... 8190
Local Dream 桥接已启动: 控制 8808 · 生成 8081
```

后台无窗口运行（Windows）：用整合包的 `pythonw.exe` 执行 `launch_gateway_detached.py`，日志写到 `server/logs/`，PID 写到 `server/gateway.pid`；脚本自带重复启动保护。可用环境变量覆盖路径与密钥：

- `COMFY_PYTHON`：整合包 `python.exe` 路径（默认用当前解释器）
- `COMFY_GATEWAY_KEY`：8189 业务口的 `X-API-Key`；留空则 8189 不鉴权
- `COMFY_BASE`：ComfyUI 地址，默认 `http://127.0.0.1:8188`
- `LD_CONTROL_PORT` / `LD_GENERATION_PORT`：默认 `8808` / `8081`

自检页：浏览器打开 `http://<电脑IP>:8189/diagnose`。

### 端口与防火墙

| 端口 | 用途 |
|---|---|
| 8188 | ComfyUI 本体（秋叶启动器） |
| 8189 | 网关业务 API / 诊断页（可选 `X-API-Key`） |
| 8190 | ComfyUI 原样中继，给酒馆直连（无鉴权） |
| 8808 | App 控制口 `/info` `/models` `/select` `/status` |
| 8081 | App 生成口 `/generate` `/upscale` + 酒馆 `sdapi`（无鉴权） |

> ⚠️ 8190 / 8808 / 8081 没有鉴权，**仅限局域网或 Tailscale 内使用，不要映射到公网**。

## 二、手机端：构建 App

需要 JDK 17、Android SDK（compileSdk 37）、Android Gradle Plugin（见 `android/gradle/libs.versions.toml`）。先在 `android/local.properties` 写入自己的 SDK 路径（该文件已被 git 忽略）：

```
sdk.dir=/path/to/Android/Sdk
```

命令行：

```bash
cd android
./gradlew clean assembleBasicDebug
# 产出：app/build/outputs/apk/basic/debug/ComfyDream-<版本>.apk
```

或用 Android Studio 打开 `android/` 目录，选择 `basic` variant 编译。

发行包**只发布 basic 版**（文件名不带 `_with_filter`）。源码里保留的 `filter` variant 仅供本地调试，不进 Release。

### 签名

仓库**不包含签名私钥和密码**。构建配置会自动检测：

- 本地有 `app/comfydream.jks` 且在 `local.properties` 里配置了 `comfy.storePassword` / `comfy.keyAlias` / `comfy.keyPassword`（也可用环境变量 `COMFY_STORE_PASSWORD`），就用该签名；
- 否则直接用 Android 默认 debug 签名，`git clone` 后无需任何额外配置即可构建。

> 想让已有安装正常覆盖升级，请使用与旧版相同的签名；否则需先卸载旧版。

## 三、连接与使用

1. 手机安装 APK；电脑按上面步骤启动网关和 ComfyUI。
2. 打开 App → 溢出菜单 →「智能连接」→ 填电脑的局域网 IP（同一 WiFi），或填对方 Tailscale IP / 主机名（异地需两边登录同一 tailnet）。**只填地址，不带端口**。
3. 连接成功后首页显示电脑上的模型；点进模型即可用原生界面生图。
4. 酒馆：图像 API 选 **Stable Diffusion WebUI**，地址填 `http://127.0.0.1:8081`。先在 App 里点进想用的模型——点进哪个，酒馆就用哪个（与原版 Local Dream 行为一致）。
   - 备用：酒馆直连电脑填 `http://<电脑IP>:8190`（ComfyUI 原样中继）。

高级设置里的采样器/调度器列表来自 KSampler 实时查询（本机为 45 / 9），网关按对方 ComfyUI 实际支持的列表校验后透传；App 内静态表用于离线展示。

架构按模型文件名关键词识别（含 `xl`/`pony`/`illustrious` 走 SDXL，含 `anima`/`moss` 走对应 DiT，其余按 SD1.5）；冷门架构可在 `server/archs.py` 的 `guess_arch_for()` 里增加规则。

## 致谢与许可

UI 与交互来自 [Local Dream](https://github.com/xororz/local-dream)（见 `android/LICENSE`）；后端工作流对接 ComfyUI。本项目仅做远程桥接改造，模型权重与第三方组件版权归各自作者所有。
