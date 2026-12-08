# MaaFlowStudio

> **⚠️ 免责声明（Disclaimer）**
>
> 1. 本项目为开源第三方通用自动化辅助开发工具，**与任何游戏开发商、发行商或运营方均无任何关联**，未获任何游戏官方授权或认可。
> 2. 本项目仅用于个人学习、图像处理与 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) 任务流水线开发研究，**严禁用于任何商业牟利、外挂售卖、破坏游戏公平性或违反法律法规的用途**。
> 3. 使用自动化脚本操作游戏可能违反部分游戏的用户服务协议（ToS），由此产生的任何账号封禁、数据损失或其他法律与合规风险，均由使用者自行承担，本项目作者与贡献者不承担任何直接或间接责任。
> 4. 本项目不会主动绕过任何游戏的反作弊、加密或风控系统；请在自行确认合规且符合游戏规则的前提下使用。

---

> **玩一遍游戏，自动抠图、自动 OCR、自动拆分多日常任务、自带网络卡顿自动复点，一键无损导入 MaaPCR / M9A 或生成全新游戏 MaaFramework 项目。**

## 核心亮点

- **零额外 pip 依赖，所录即所识**：直接通过 C API 调用本机 [MaaFramework](https://github.com/MaaXYZ/MaaFramework) v5 内核（原生 PaddleOCR + OpenCV TemplateMatch），录制期识别结果与运行时 100% 一致；
- **3 步极简工作流**：`① 连游戏（ADB 模拟器 / PC 窗口 / 内置演示靶场）` → `② 玩一遍自动录制` → `③ 一键试跑 & 无损导入导出`；
- **一次性录制 · 智能多任务拆分**：
  - 一次连着做完多个日常任务，支持**录制中一键切分下一任务**、**停止后主页回环自动识别拆分**，以及**任意步骤一键拆分/合并**；
  - 每个子任务既可在客户端单独勾选，也自动生成纯 MaaFramework v5 原生 `[JumpBack] + max_hit=1` 串联的**「一条龙全执行」合集任务**；
- **内置抗卡顿 + 网络丢包自动复点**：
  - 录制时因网络卡顿产生的无效手动连点自动按帧差折叠；
  - 编译时自动生成 `post_wait_freezes` + `timeout` 轮询 + `on_error` 自动复点（`max_hit` 防死循环）+ 末步消失确认（`inverse: true`）；
- **试跑卡住一键接管补录**：试跑遇到未录过的偶发弹窗自动暂停，点一下画面即自动补录为所有子任务共用的全局 `[JumpBack]` 容错分支；
- **无缝对接现有与新建 MaaFramework 项目**：
  - 自动探测目标项目结构（`MaaPCR` / `M9A` / 通用 MaaFramework 项目），**自动扫描已有全部节点名避让冲突**，自动备份并注册 `interface.json`，导出 MaaPCR 时支持直接调用官方 `verify_pipeline.py` 校验；
  - 支持一键立项生成**全新游戏的独立可运行项目**（自带 `interface.json`、OCR 模型、`run_task.py` 与 `start_task.bat`）。
- **吸收 MaaFramework 社区最佳实践的省心利器**：
  - **一键绿幕去背（`green_mask: true`）**：借鉴 `Auto-Green-Background`，自动涂绿圆形/异形图标周边动态背景并保留原图随时可还原；
  - **单步「🎯 测画面（仅识别）」与「▶ 从此续跑」**：借鉴 `MaaPipelineEditor` / `MaaDebugger`，调参数不发点击立刻看得分与画框，长流程支持断点续跑；
  - **五大原生算法 + 跨服换肤一键追加变体**：支持 `OCR` / `TemplateMatch` / `FeatureMatch`（抗流光）/ `ColorMatch`（一键吸色测开关红点）/ `DirectHit`，换服换皮肤点一下自动追加数组变体；
  - **试跑复盘时间轴 + 失败证据包 + `--doctor` 环境体检**：借鉴 `MaaTrace` / `MaaEvidenceKit` / `create-maa-project`，自动留存 `last_trace.json` 与失败现场截图，导出的 JSON 按 `prettier-plugin-maafw-sort` 生命周期顺序优雅排版。

## 快速开始

1. 确保本机已安装 Python 3.10+ 与 Pillow（`pip install pillow`）；
2. 双击 **`start.bat`**（或命令行运行 `python run_studio.py`），浏览器将自动打开中文工作台；
3. 如本机尚无 MaaFramework 运行库，可将官方 release DLL 放入 `runtime/maafw/`，PaddleOCR 模型放入 `runtime/model/ocr/`（若同级目录已有 `MaaPCR` / `M9A`，软件会自动零配置探测）。

## 文档与扩展

- 项目立项与技术实现计划：[docs/PROJECT_PLAN.md](docs/PROJECT_PLAN.md)
- 保姆级中文操作手册（含多任务拆分与导入 MaaPCR/新项目详解）：[docs/USER_MANUAL.md](docs/USER_MANUAL.md)
- 可选联网 AI 视觉整理提示词：[prompts/vlm_flow_refine.md](prompts/vlm_flow_refine.md) · [prompts/vlm_stuck_diagnose.md](prompts/vlm_stuck_diagnose.md)
- AI 编程助手协作 Skill：[.agents/skills/maaflow-recorder-refiner/SKILL.md](.agents/skills/maaflow-recorder-refiner/SKILL.md)

## 开源协议

本项目基于 **GNU Lesser General Public License v3.0 (LGPL-3.0)** 开源，详见 [LICENSE](LICENSE)。
底层视觉识别与控制能力依托开源项目 [MaaFramework](https://github.com/MaaXYZ/MaaFramework)（LGPL-3.0），特此致谢。
