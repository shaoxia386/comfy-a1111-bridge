# comfy-a1111-bridge

把 **ComfyUI** 包成一个 **Automatic1111 `/sdapi/v1`** 兼容服务，让只认 A1111 的客户端能直接调到 ComfyUI。

> An A1111-compatible `/sdapi/v1` layer for ComfyUI. Single file, standard library only.

很多 AI 视觉小说 / 聊天前端（比如 [AnimaVN](https://github.com/JayziLi/AnimaVN)）的「本地 SD」
连接硬编码走 A1111 的 `/sdapi/v1/txt2img`，而 ComfyUI 的接口形状完全不同。这个桥负责翻译：
收 A1111 的请求 → 拼成 ComfyUI workflow → 提交 → 等画完 → 按 A1111 的格式把 base64 图回过去。

## 和另外两个方案的取舍

这块地不是没人踩过。现有两个都有真本事，但装到「我已经有 ComfyUI 了，只想让某个 A1111 客户端用上它」
这个场景里，门槛都偏高。下表的事实来自各自的 README 和文件树（2026-12 核实）：

| | [apitools-comfyui](https://github.com/BadCafeCode/apitools-comfyui) | [comfyUI-api-server](https://github.com/jongmin-oh/comfyUI-api-server) | 本桥 |
|---|---|---|---|
| 形态 | ComfyUI 自定义节点包 | 把 ComfyUI 引擎 **fork 进仓库**（文件树 509 个文件） | 独立单文件，25 KB |
| 接已有的 ComfyUI | 要装插件；README 首行注明**依赖一个至今未合并进 ComfyUI 主干的 PR** | 不能，要跑它自己那套（可 `extra_model_paths.yaml` 指模型） | 直接连，不动你的安装 |
| 运行依赖 | ComfyUI + Masquerade Nodes | Python 3.10+、FastAPI、torch、CUDA 12.4 | 只用 Python 标准库 |
| 自动拉起 ComfyUI | — | 它自己就是服务 | ✅ 找不到就替你开，关桥一起关 |
| `txt2img` | ✅ | ✅ | ✅ |
| `img2img` | ✅ | ✅（含 inpaint） | ❌ 不做 |
| ControlNet / hr_fix | ✅ | README 未声明 | ❌ 不做 |
| 采样器映射 | 未说明 | 17+，有对照表 | 27 个名字，A1111 / NovelAI 两种写法都认 |
| 连不上时的报错 | — | FastAPI 默认校验错误 | 中文说明 + 下一步该做什么 |
| 测试 | 文件树里没有 | 文件树里没有 | 26 个用例（含变异验证） |
| 最近提交 | 2023-09 | 2026-09 | 2026-12 |
| 许可 | MIT | GPL-3.0 | MIT |

**所以这个桥占的位置是：你已经有 ComfyUI、也不想为它改安装、更不想因为它去 fork 一个 ComfyUI 的时候，多一个零成本的选项。**

反过来讲清楚它的短板：**要 img2img、inpaint、ControlNet、CLIP skip、LRU 显存缓存、Docker 部署，去用
`comfyUI-api-server`**——那些它做得比这个桥完整得多，本桥不打算补。

这个桥的取舍很简单：**只做 `txt2img`，把「接上」这件事做到零门槛**。

## 特性

| 特性 | 说明 |
|---|---|
| 零依赖 | 只用 Python 标准库，不用 pip 装任何东西 |
| 单文件 | 就一个 `comfy_a1111.py`，拷走就能跑 |
| 自动拉起 ComfyUI | 没检查到 8188 时自己启动（无窗口），关桥时一起关掉 |
| 采样器名互认 | A1111 的 `DPM++ 2M Karras`、NovelAI 的 `k_dpmpp_2m` 都翻译成 ComfyUI 的 `dpmpp_2m` + `karras` |
| LoRA | 认 `<lora:名字:权重>` 写法，插入 `LoraLoader` 节点；找不到的会明确报告 |
| 中文错误文案 | 连不上时告诉你「去启动 ComfyUI 或加 `--comfy-root`」，不是甩一个 `URLError` |

## 快速开始

**Windows**：双击 `start.bat`。

它会：
1. 按 `COMFYUI_ROOT` 环境变量 → 常见目录 → 两层浅扫 的顺序找秋叶整合包
2. 找不到就用当前目录下你能拖进去的方式问一次
3. 找到就自己拉 ComfyUI，然后在 **7860** 开 A1111 兼容接口

**命令行**：

```bash
python comfy_a1111.py                                  # 自动找 + 自动拉起
python comfy_a1111.py --comfy-root "D:\ComfyUI-aki"    # 指定秋叶包根目录
python comfy_a1111.py --comfy http://192.168.1.10:8188 --no-spawn   # 连远程 ComfyUI
python comfy_a1111.py --port 7861                      # 换端口
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--comfy` | `http://127.0.0.1:8188` | ComfyUI 地址 |
| `--port` | `7860` | 本桥监听端口 |
| `--host` | `127.0.0.1` | 本桥监听地址（要局域网访问改 `0.0.0.0`） |
| `--comfy-root` | 空 | 秋叶包根目录（含 `python\` 和 `ComfyUI\`），给了就能自动拉起 |
| `--no-spawn` | 关 | 只转发，绝不自己启动 ComfyUI |

环境变量 `COMFYUI_ROOT` 等价于 `--comfy-root`。

## 客户端怎么连

任何认 A1111 的工具，地址填 `http://127.0.0.1:7860` 即可。

**AnimaVN**：设置 → AI 生图 → 连接 → 加一条「本地 SD」→ 地址 `http://127.0.0.1:7860`
→ 点「找一找」拿到模型 → 选一个 → 「测试出图」。

## 支持范围

| 接口 | 状态 |
|---|---|
| `POST /sdapi/v1/txt2img` | ✅ prompt / negative / width / height / steps / cfg / seed / sampler / scheduler / 切模型 / LoRA |
| `GET /sdapi/v1/sd-models` | ✅ 读 ComfyUI 的 checkpoint 列表 |
| `GET /sdapi/v1/samplers` / `schedulers` / `loras` | ✅ 给下拉用 |
| `POST /sdapi/v1/refresh-loras` | ✅ 清缓存重读 |
| `GET /sdapi/v1/progress` | ⚠️ 固定回 `0`（实时进度要 websocket，不编假数据） |
| `GET /sdapi/v1/options` | ✅ 自检用 |
| `GET /health` | ✅ 桥 + ComfyUI + GPU + checkpoint，排障入口 |
| `POST /sdapi/v1/img2img` | ❌ 不做 |

## 采样器映射

| 客户端写法 | ComfyUI |
|---|---|
| `Euler` / `k_euler` | `euler/normal` |
| `Euler a` / `k_euler_ancestral` | `euler_ancestral/normal` |
| `DPM++ 2M` / `k_dpmpp_2m` | `dpmpp_2m/normal` |
| `DPM++ 2M Karras` | `dpmpp_2m/karras` |
| `DPM++ SDE` / `DPM++ 2M SDE` | `dpmpp_sde/karras`、`dpmpp_2m_sde/karras` |
| `DDIM` / `LCM` / `UniPC` | 同名 |

认不出来的采样器会退回 `euler`，并在返回的 `info.notes` 里写明白——不会静默换掉。

## 已知限制

- **只做 txt2img**：不做 img2img / ControlNet / hires fix。
- **进度条是假的（0）**：不影响出图，只是客户端不会显示模糊预览。
- **LoRA 只认 `<lora:名字:权重>`**：不认 A1111 的 `--lyco` 之类写法。
- **默认关掉自定义节点**：秋叶包的 ComfyUI-Manager 启动时要拉 GitHub 注册表，国内会卡十几分钟。
  桥只用核心节点，所以自动拉起时加 `--disable-all-custom-nodes`。**自己要 Impact Pack 之类，就用绘世启动器开 ComfyUI**，桥检测到 8188 通了就不再自己拉。

## 排障

```powershell
curl.exe -s http://127.0.0.1:7860/health
```

| 你看到的 | 意思 |
|---|---|
| `"comfy": true` | 一切正常，`checkpoints` 里应该有模型 |
| `"comfy": false` + `连不上 ComfyUI` | ComfyUI 没起来 / 地址不对 / 端口被占 |
| 桥返回 `503` | 同上，按 `detail` 里的提示做 |
| 桥返回 `502` + `ComfyUI 报错` | 这单在 ComfyUI 里跑挂了，去它的窗口看节点报错 |
| 第一张特别慢（30–60 s） | 正常：几 GB 的 SDXL 要从磁盘读进显存 |

## 开发

```bash
python -m unittest discover -s tests -v
```

26 个用例，全部是纯逻辑（不需要开 ComfyUI）。其中采样器那一组是**回归测试**：
早期版本把 `DPM++` 里的 `+` 当符号删掉，`DPM++ 2M` 变成 `dpm2m` 于是退回 `euler`——
画风会飘，日志里只有一行小字。现在把 bug 放回去，这三个用例会立刻失败。

## 实测环境

| 项 | 值 |
|---|---|
| 系统 | Windows 11 |
| GPU | RTX 3070 Laptop 8 GB |
| ComfyUI | 0.30.2（秋叶 aki v3.2 整合包） |
| 模型 | Illustrious-XL-v1.0 / animagine-xl-4.0 / NoobAI-XL-v1.0 |
| 出图 | 1024×1024 / 24 步 / DPM++ 2M Karras：首次 29.7 s，之后 24.5–25.0 s |
| 客户端 | AnimaVN 2026.12.5 端到端（走它自己的 sdapi 后端）：24.5 s |

## 许可

MIT，见 [LICENSE](LICENSE)。

ComfyUI 本体是 GPL-3.0；本桥只通过它的 HTTP API 通信，不 import、不链接它的代码，
因此按独立作品发布（一般理解，不是法律意见）。Textual 说明只为把边界写清楚。

## 非官方

跟 ComfyUI、Automatic1111、AnimaVN 的作者都没有关系，是第三方工具。
