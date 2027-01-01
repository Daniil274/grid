# Grid 文档

[English](../en/README.md) · [Русский](../ru/README.md) · [简体中文](../zh-CN/README.md)

Grid 用来运行由 AI 智能体组成的系统：一个 YAML 配置描述智能体、模型、工具和提示词；路由目录为每条消息选择系统和智能体；Web 聊天和命令行负责执行，并保存对话、工作区、日志和运行轨迹。

## 按任务查找

| 任务 | 章节 |
|---|---|
| 从干净的 checkout 开始，在 Linux、macOS 或 Windows 上创建 Python/venv，配置密钥，得到第一个回答 | [快速开始](quickstart.md) |
| 提供商、密钥、模型、路由、fallback、限制、登录方式和常见错误 | [配置](configuration.md) |
| 工作目录、文件、上传、记忆、任务跟踪器和代码索引 | [工作区](workspace.md) |
| MCP 服务器、网络搜索、Telegram 和设备 | [集成](integrations.md) |
| 系统配置结构、示例系统、个人系统和已发布系统 | [系统](systems.md) |
| 内置工具、项目工具和工具包，以及工具调用权限 | [工具](tools.md) |
| Docker 镜像、systemd 和 Caddy、带账号的服务器 | [部署](deployment.md) |
| 日志、轨迹、备份、更新和重启 | [维护](maintenance.md) |
| 测试、lint、仓库结构、迁移边界和发布流程 | [开发](development.md#layout) |

## 组件入口

代码旁的简短 README，不在本指南之内：

| 组件 | README |
|---|---|
| 示例系统 | [coder](../../examples/coder/README.md)、[context-review](../../examples/context-review/README.md)、[system-admin](../../examples/system-admin/README.md)、[system-builder](../../examples/system-builder/README.md)、[video-editor](../../examples/video-editor/README.md)、[voice-assistant](../../examples/voice-assistant/README.md) 及其 [eval](../../examples/voice-assistant/eval/README.md)、[windows-computer-use](../../examples/windows-computer-use/README.md) |
| 系统存储 | [systems/README.md](../../systems/README.md) |
| 记忆 | [src/grid/core/memory/README.md](../../src/grid/core/memory/README.md) |
| BBR ingress | [deploy/bbr-ingress/README.md](../../deploy/bbr-ingress/README.md)、[PILOT.md](../../deploy/bbr-ingress/PILOT.md) |
| 自我改进评估 | [evals/self_improvement/README.md](../../evals/self_improvement/README.md) |
