# MaaFlowStudio · 项目立项与完整实现计划书

## 1. 立项背景与产品定位

在维护 `MaaPCR`、`M9A` 或为**其他新游戏**快速从零开发 MaaFramework 自动化项目时，最消耗精力的 80% 重复劳动是：
- 截屏、手动找按钮坐标、手动用画图工具一张张抠图；
- 反复手写 `roi` / `threshold` / `next` / `on_error` 状态机 JSON；
- 处理真实游玩时的**网络卡顿、点击吞包要复点、加载慢、偶发弹窗打断**等容错逻辑。

**MaaFlowStudio** 是一个**独立立项、零额外 pip 依赖、本地开箱即用**的通用游戏示教录制与自动化生成工作台。
它的核心设计原则只有 4 条：
1. **操作步骤极简**：`连游戏 → 玩一遍 → 试跑 & 一键导出`，全流程 3 步完成；
2. **人为介入极少**：自动优先用 OCR 免抠图、纯图标自动抠图自检去重、卡顿连点自动折叠、运行时自动复点；
3. **所见即所得、足够直观**：浏览器自动弹出暗色工作台，左边实时看游戏直接点、右边直观卡片看素材和进度；
4. **原生兼容整个 MaaFramework v5 生态**：直接对接 `MaaPCR`（Pipeline v1）、`M9A`（Pipeline v2），并支持一键生成**全新游戏的独立项目脚手架**。

---

## 2. 系统总体架构

```mermaid
flowchart LR
    U["用户玩一遍<br/>(画布透传 / 真窗口外挂监听)"] --> R["监管录制引擎<br/>RingBuffer 环形截屏池"]
    R -->|"Pre-Click 干净帧<br/>+ Post-Action 稳定帧"| A["全自动素材与流程分析器"]
    A -->|"1. 卡顿连点帧差折叠<br/>2. 原生 PaddleOCR 优先<br/>3. 边缘自适应抠图+TemplateMatch自检<br/>4. dHash 素材去重"| C["抗卡顿状态机编译器<br/>(Pipeline v1 & v2)"]
    C --> V["一键闭环试跑验证器<br/>(原生 MaaTasker)"]
    V -->|"遇到新弹窗超时暂停"| T["卡住接管补录<br/>点一下自动挂 [JumpBack]"]
    T --> C
    C --> E1["导出到 MaaPCR<br/>(assets/tasks + image)"]
    C --> E2["导出到 M9A / v5<br/>(Pipeline v2)"]
    C --> E3["新建其他游戏独立项目<br/>(含 interface + OCR + bat)"]
```

### 为什么做到“零依赖、所录即所识”？
- **直接复用本机 MaaFramework v5 C API (`MaaFramework.dll` + `MaaToolkit.dll`)**：
  录制离线分析时，直接调用 **MaaFramework 内置 PaddleOCR (`det.onnx` / `rec.onnx`)** 和 **内置 OpenCV `TemplateMatch`**，彻底杜绝“工具里能认出来、放进 MaaPCR 里认不出来”的引擎不一致问题。
- **零前端构建 / 零第三方重依赖**：
  后端基于 Python 标准库 + Pillow；前端为纯原生 HTML5 Canvas + SSE 实时事件流，双击 `start.bat` 秒开浏览器，不需要装 Node、CUDA、PyTorch 或拉取几 GB 模型。

---

## 3. 五大核心难点与落地机制

### 3.1 环形截屏缓冲（RingBuffer）解决“点击瞬间画面已变脏”
- 后台持续以 8 FPS 维护最近 24 帧画面池；
- 在画布透传点击或 Windows 真窗口外挂监听捕获鼠标按下瞬间，回溯锁定 **点击前 80~150ms 的干净画面（Pre-Click Frame）** 作为识别基准，同时后台追踪 0.2~2.0s 后的画面静止状态拿到 **Post-Action 稳定帧** 和真实切换耗时。

### 3.2 四级全自动识别与素材提取（零手工抠图）
1. **录制期卡顿连点清洗**：对比相邻两次点击的 `Pre-Frame` 帧差，若坐标距离 ≤ 32px 且画面变化率 < 1.5%，自动判定为“网络卡顿导致的无效连点”，自动折叠为 1 步并给该步标记 `lag_sensitive`，运行时自动加大容错；
2. **原生 PaddleOCR 优先**：在点击点周围局部跑 OCR，过滤纯数字、血条、体力比例、倒计时等动态文本，命中稳定 UI 文本（如“日常任务”“领取全部”“确认”）即自动生成 `OCR` 节点；全屏唯一则放大 `roi`，同屏多按钮则自动收紧 `roi`；
3. **纯图标自适应抠图 + 原生 TemplateMatch 闭环自检**：结合局部梯度边缘投影、点击前后差分框与多尺度候选框，逐一用 MaaFramework 原生 `TemplateMatch` 反向验分（校验命中中心误差、最高分 ≥ 0.85 及与次高干扰项的区分度），并用 64-bit `dHash` 自动去重复用相同图标；
4. **空白过渡区兜底**：对纯空白/黑屏继续点击安全降级为 `DirectHit` + `[x, y, 1, 1]`（严格规避 MaaFW v5 禁止的 `[x, y, 0, 0]`）。

### 3.3 抗卡顿 + 网络丢包自动复点状态机（核心亮点）
用户最痛的点是“中间网络卡顿要复点，但网速只是慢 3 秒时又不能乱狂点”。编译器为每一步自动生成如下标准 MaaFramework v5 状态机：

```mermaid
flowchart TD
    S1["主节点 Step_i<br/>识别并执行点击"] -->|"等待 post_wait_freezes + post_delay"| P["轮询 next (每 500ms)"]
    P -->|"命中下一步 Step_{i+1}"| S2["进入 Step_{i+1} (无误复点!)"]
    P -->|"命中 [JumpBack]全局弹窗"| G["关闭弹窗后自动回跳继续轮询"]
    G --> P
    P -->|"超过 retry_wait_ms 仍未跳转<br/>(点击吞包 / 卡顿无响应)"| E["进入 on_error: Step_i_Retry<br/>(max_hit=3 防死循环)"]
    E -->|"检测原按钮仍在画面上 -> 自动复点!"| P
```

- **末步消失确认守卫**：对流程最后一步 `Step_N`，自动生成 `Step_N_ConfirmGone`（`inverse: true`），确保最后一个按钮也确实点生效消失了，若没消失同样触发自动复点；
- **三档一键切换**：极速（3.5s/2次）、标准抗卡顿（6.5s/3次，默认推荐）、弱网强容错（12s/5次）。

### 3.4 闭环一键试跑 + 「卡住自动接管补录」
- 单次正常游玩很难覆盖所有偶发弹窗（公告、限时礼包、体力提示、断线重连）；
- 在工作台点 **【▶ 一键试跑验证】**，实时同步高亮每个节点与自动复点状态；
- 一旦遇到未录过的弹窗卡住超时，自动弹出接管横幅——用户只需**直接点一下画面里的弹窗关闭按钮**，系统立即自动抠图/OCR 并将其注册为全局 `[JumpBack]` 容错节点，跑两次就能把所有异常分支补齐。

### 3.5 多任务自动拆分与纯 MaaFW v5 一条龙串联
- 玩家一次录制常常顺手做完多个日常项（领礼物 → 行程表 → 探索 → 地下城）：
  1. **录制期实时分段**：点击「➕ 切分下一任务」给后续操作打分组标签；
  2. **主页回环自动检测（Home-Loop Detection）**：未打标记时，通过对比每步 `Pre-Frame` 与首步大厅帧差自动识别“做完一项回到主页开始下一项”的边界；
  3. **可视化任意步拆/合**：在步骤卡片上随时一键「从此步拆新任务」或「合并到上组」，每个子任务均可单独试跑；
  4. **纯 MaaFW v5 原生一条龙合集**：利用 `[JumpBack]` + `max_hit: 1` 门控节点将全部子任务无损串联为一个总入口，无需任何自定义 C++ Agent 代码即可在所有 MaaFramework 项目上直接运行！

### 3.6 无损导入现有项目（防重名冲突 + 自动校验）
- 通过 `inspect_target_project()` 自动识别目标仓库是 `MaaPCR`（`assets/tasks`）、`M9A`（`resource/base/pipeline`）还是通用 MaaFramework 项目（`resource/pipeline`）；
- 导入前先全量扫描目标项目现有 JSON 节点名，自动避让重名（零 `DUP NODE` 风险）；
- 自动备份 `interface.json` 后安全注册新任务入口，并可一键调用 `MaaPCR/tools/verify_pipeline.py` 当场完成官方合规复核。

### 3.7 可选联网多模态 AI 增强 & Agent Skill 协同
- **默认完全离线可用，无需任何 API Key**；
- 内置兼容 OpenAI / Gemini / 通义千问 Qwen-VL / 本地 Ollama 的一键预设，并预置精调 Prompt（[`prompts/vlm_flow_refine.md`](../prompts/vlm_flow_refine.md)、[`prompts/vlm_stuck_diagnose.md`](../prompts/vlm_stuck_diagnose.md)），一键即可让视觉大模型看图优化节点命名与弹窗分类；
- 附带标准 AI 编程助手 Skill（[`.agents/skills/maaflow-recorder-refiner/SKILL.md`](../.agents/skills/maaflow-recorder-refiner/SKILL.md)），方便随时让 Claude / Antigravity 直接接手录制会话做复杂逻辑改造或合入主仓。

---

## 4. 工程目录与里程碑规划

### 已直接落地交付（Phase 1 + Phase 2 核心全部完成）
- `studio/maa_bridge.py`：ADB + Win32 控制器自动发现/连接 + 离线原生 OCR/TemplateMatch 封装 + 原生 MaaTasker 试跑；
- `studio/recorder.py`：RingBuffer 环形缓冲 + 监看画布透传 + Windows 真窗口外挂监听；
- `studio/analyzer.py` & `studio/image_ops.py`：卡顿连点折叠 + OCR 优先 + 自适应智能抠图自检 + dHash 去重 + 可选 VLM 语义润色；
- `studio/compiler.py` & `studio/verifier.py`：抗卡顿复点状态机编译（v1/v2 双协议）+ 试跑与卡住接管补录；
- `studio/exporter.py`：MaaPCR / M9A / 全新游戏项目脚手架三合一导出；
- `studio/demo_game.py`：内置离线仿真靶场（支持模拟弱网丢包与注入偶发弹窗）；
- `web/` + `start.bat`：零构建中文暗色可视化工作台与一键启动脚本；
- `tests/test_e2e.py`：端到端自动化验证套件。

### 后续可选演进路线（Phase 3 扩展建议）
1. **循环任务自动折叠**：自动识别连续重复扫荡/刷本动作并一键生成带退出检测的循环子图；
2. **跨服/多语言素材一键追加**：在已有步骤卡片上点一下“追加日服/繁中素材”，自动把新截图素材追加进 `template: [...]` 数组；
3. **可选接入 MobileSAM / OmniParser 插件**：针对极度复杂的无边框透明图标按钮提供深度学习点选分割增强（保留现有轻量零依赖模式为默认）。
