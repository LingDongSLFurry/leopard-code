# Leopard Code

**极致轻量化的命令行 AI 编程助手。** 单文件运行包不到 0.5 MiB（不含 Python 解释器），只向模型提供一个 Bash 工具。模型直接调用系统已有的命令来读写文件、构建项目和验证结果，无需安装插件或常驻后台服务。

支持多模型切换、执行中补充指令、会话恢复和自动上下文压缩。

> [!WARNING]
> **模型与主机零距离接触。** Leopard Code 没有命令安全审查、人工确认或内置沙箱。模型生成的命令会以当前用户权限直接执行，可以读写或删除文件、访问环境变量、联网并启动进程。独立工作目录不提供隔离。
>
> **请只在充分信任模型及其服务端时直接使用。否则务必在受限沙箱或隔离虚拟机内运行**，限制目录挂载、凭据和网络权限，避免使用 root。

## Linux 一键安装

```bash
curl -fsSL -H 'Accept: application/vnd.github.raw+json' https://api.github.com/repos/LingDongSLFurry/leopard-code/contents/install.sh | bash
```

需要 Bash 和 curl。安装器会校验下载文件，优先使用 Python 3.11+，必要时为 x86_64 或 ARM64 安装独立 Python。无需 sudo 或 pip。重复运行可升级，已有配置和会话会保留。

首次安装会打开模型配置向导。选择服务、填写 API 根地址和认证方式，再从列表选择模型或手动输入 ID。支持 OpenAI 兼容 Chat、Responses、Anthropic Messages 和 Gemini；本地服务可选免密。请选择支持工具调用的模型。

## 开始使用

```bash
leopard-code                 # 开始对话
leopard-code setup           # 添加或更换模型
leopard-code -C .            # 在当前项目中工作
leopard-code resume --last   # 继续上次会话
```

对话中按 Enter 发送或补充指令，Ctrl+C 停止任务。用 `/model` 切换模型、`/resume` 查找历史、`/help` 查看命令。默认工作目录为 `~/Documents/LeopardCode`。

[下载便携包](https://github.com/LingDongSLFurry/leopard-code/releases/latest) · [MIT 许可证](LICENSE) · [第三方声明](NOTICE)

## 免责声明

本软件按现状提供，不保证模型输出准确或命令执行安全。对话、命令和工具结果可能发送至所选模型服务，并在本机保存以恢复会话。使用者应自行评估风险、限制权限并备份数据。在适用法律允许的范围内，作者及贡献者不对使用本软件造成的数据丢失、信息泄露、系统损坏、费用或其他损失承担责任。
