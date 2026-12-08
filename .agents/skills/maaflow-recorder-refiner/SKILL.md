---
name: maaflow-recorder-refiner
description: 协助读取、体检、优化并集成 MaaFlowStudio 录制生成的游戏自动化流程（sessions/ 与 exports/），兼容 MaaPCR（Pipeline v1 + assets/tasks）、M9A（Pipeline v2）以及全新游戏的独立 MaaFramework v5 项目。当用户提到“优化刚录制的流程”“检查录制的素材/步骤”“把 MaaFlowStudio 录的流程合进 MaaPCR 或新项目”时使用。
---

# MaaFlowStudio 录制产物精修与集成 Skill

本 Skill 面向搭配 `MaaFlowStudio` 工作的 AI 编程助手（Antigravity / Claude Code / Codex 等），用于把玩家通过示教录制得到的半成品/成品流程进一步打磨为高质量生产级 MaaFramework v5 Pipeline。

## 1. 工作区关键路径

- 录制工程目录：`MaaFlowStudio/sessions/<session_id>/`
  - `meta.json`：任务名、抗卡顿档位、摘要统计
  - `steps.json`：自动识别出的所有步骤（含 `recognition_type`、`expected_text`、`template_file`、`roi`、`threshold`、`is_global_guard`、`merged_lag_clicks`、`warnings`）
  - `raw/step_XXX_pre.png` & `raw/step_XXX_post.png`：每一步操作前的干净截图与操作后稳定截图
  - `templates/*.png`：自动抠出并通过原生 TemplateMatch 自检去重后的按钮素材图（原图备份在 `templates/_orig/`）
  - `last_trace.json` & `last_failure_screen.png`：最近一次试跑的结构化复盘证据（节点命中分数、耗时、触发卡顿复点次数、失败节点与失败现场截图）
- 导出产物目录：`MaaFlowStudio/exports/`

## 2. 接手处理标准流程

当用户要求你优化某次录制或将其集成到目标项目时，按以下 4 步执行：

1. **定位最新录制会话**：
   - 读取 `MaaFlowStudio/sessions/` 下最新修改的目录，加载 `meta.json` 与 `steps.json`。
   - 重点排查带有 `warnings` 或 `recognition_type == "DirectHit"` 的步骤，查看对应 `raw/step_XXX_pre.png` 确认能否改成更稳的 `OCR` 或 `TemplateMatch`。
2. **抗卡顿与状态机体检**：
   - 确认所有可能因网络卡顿吞包的按钮均已启用 `timeout` -> `on_error: ["..._Retry"]`（带 `max_hit` 限制防死循环）；
   - 确认偶发弹窗、公告、断线重连等非主线步骤已标记 `is_global_guard: true`（编译为 `[JumpBack]`）；
   - 若用户明确表示某一步需要循环执行直到某个结束标志出现（如连续领奖、连续扫荡、连续跳过剧情），手动在编译后的 JSON 中将其改写为自循环节点并加上退出检测节点。
3. **按目标项目规范导出与校验**：
   - **集成到 MaaPCR**：
     - 输出到 `MaaPCR/assets/tasks/<TaskName>.json` 与 `MaaPCR/assets/resource/image/<subdir>/`；
     - 严格保证 `target`/`begin`/`end` 坐标使用 `[x, y, 1, 1]`（禁止 `[x, y, 0, 0]`）；
     - 将 `"tasks/<TaskName>.json"` 注册到 `MaaPCR/assets/interface.json` 的 `"import"`；
     - 运行 `python MaaPCR/tools/verify_pipeline.py` 确保 `errors=0`！
   - **集成到 M9A / 标准 MaaFramework v5**：
     - 使用 Pipeline v2 嵌套格式（`recognition: {type, param}`、`action: {type, param}`）；
     - 节点命名与图片子目录保持清晰模块前缀。
   - **新建全新游戏项目**：
     - 确保 `interface.json`、`resource/default_pipeline.json`、`resource/pipeline/*.json`、`resource/image/*`、`resource/model/ocr/*` 与 `run_task.py` 齐全。
4. **交付反馈**：
   - 向用户简洁汇报：共保留多少主步骤、几个弹窗容错、优化了哪些风险点，以及可直接运行的命令或入口任务名。
