# Codex 执行等待与阶段换线

- `cortex-watch list` 与 `python -m cortex.integration status JOB` 默认给人和模型读紧凑文本，包括通过管道调用时。脚本或 `jq` 使用 `cortex-watch list --json` / `python -m cortex.integration status JOB --json`；返回原有 JSON。遗留 C2C 投递 ID 继续用原投递状态格式。
- `python -m cortex.integration wait JOB [--timeout 180] [--interval 3] [--json]` 本地轮询集成作业，不调用模型。退出 0 仅代表队列已部署；1 表示失败、被拒或已转异常处理等；124 表示超时，同时报告最后观察到的状态。排空中的单元单列，不把 `draining_units` 当作已经切换。
- `cortex-ctx check [SESSION_ID] [--json]` 缺省使用当前会话。读取前用当前任务租约校验目标会话权限；越界与不存在返回相同提示。Core 轮数是该会话的全部 Core 轮；上下文、峰值和压缩次数是**当前 native session** 的历史窗口，不把其他 native 历史或累计计费 tokens 算进来。200k 看最近一跳，峰值独立显示；缺原生证据时是 unknown，不等于零。GPU 清单只包含旧会话的活跃、超窗待协调及排队预约；GPU 工具不可用时单独标记。
- `cortex-handoff --from SESSION_ID --to-channel CHANNEL --brief-file /abs/phase.md --dry-run` 只预览。正式换线用同一命令去掉 `--dry-run`，可按需加 `--transfer-bookings` 和 `--cancel-old-watches`。先在阶段边界把结果、下一步和权限范围写进共享可读的简报，换线消息附简报路径，不复制旧会话正文。默认开 `codex / gpt-6.2-sol` 新线程。收到已投递并绑定目标的回执才迁移预约或取消旧提醒。迁的是预约归属，不迁 GPU 租约和运行中进程；旧 watch 不会自动搬到新线，按需在新线重新注册。预约迁移失败时保留该预约对应的旧提醒，其余逐条回执。若投递未确认，先查回执里的原投递 ID，不盲目重跑；若已确认但后处理部分失败，针对回执列出的项目补处理，不再开一条新线程。
- 安装与 `cortex-watch` 同方式：将共享 Python `bin/cortex-ctx`、`bin/cortex-handoff` 链接到正式 `runtime-checkout/bin/` 对应文件。不修改 Controller Center。换线工具用于私有工作区，不是公开群工具。
