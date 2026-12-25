# Leopard Code

Leopard Code 是一个在终端操作的 AI Agent。它延续 Codex CLI 的交互：直接输入任务、用 `exec` 运行单次任务、在输入框用斜杠命令切换会话或模型。在其下面，Leopard Code 用同一个 Bash 工具连接不同的模型 API。

## 启动

安装后，在任意目录运行：

```sh
leopard-code
leopard-code '写一个待办事项网页'
leopard-code exec -C . '运行测试并概括结果'
```

便携包包含终端依赖。Linux/macOS 需要 Python 3.11 或更新版本和 Bash，不用 pip 安装。下载后可直接运行，也可复制进 PATH：

```sh
python3 ./leopard-code-1.6.0.pyz
mkdir -p ~/.local/bin
install -m 755 ./leopard-code-1.6.0.pyz ~/.local/bin/leopard-code
```

## 保存和继续会话

从 1.6 起，交互对话和 `exec` 任务结束后会自动保存。直接运行 `leopard-code` 仍然开启新会话。全屏界面中输入 **`/resume`** 回车，可按首条消息、模型配置名、日期或 ID 筛选；用 ↑↓ 选择，Enter 恢复，Esc 返回。也可以用 `/resume last` 或 `/resume 会话ID`。普通文本终端中，`/resume` 会列出会话，输入 ID 即可继续。

```sh
leopard-code sessions                     # 查看会话 ID、更新时间、模型和标题
leopard-code resume --last                # 继续最近一次会话，也可直接用 resume
leopard-code resume 9b2750ea410d          # 使用列表中的 ID 或唯一前缀
leopard-code resume --last '继续运行测试'   # 恢复后直接发送新消息
```

恢复会话会带回对话原文、当前模型配置名、原工作目录及已压缩的模型上下文。压缩后仍可翻阅早先的原文。只打开历史不会发起模型请求，也不会重复执行命令。恢复时可用 `-m` 指定其他模型，或用 `-C` 指定工作路径。若上次配置已删除，可运行 `leopard-code resume -m 新配置名 会话ID`。未提交的草稿、空会话、手动 `!命令` 和临时思考预览不会出现在历史对话中。

本地会话库默认位于 `~/.local/state/leopard-code/sessions.sqlite3`，尊重 `XDG_STATE_HOME`，以配置文件路径区分会话。文件仅当前用户可读写，包括恢复对话所需的消息、模型工具调用、回传结果和协议数据。模型密钥仍从环境变量读取。`/new`、`/clear` 和退出不会删除已保存对话。旧版只保留了工作目录里的文件，无法补回未保存的对话原文，可通过 `leopard-code -C 旧工作目录` 继续使用已有文件。

## 会话目录

每次开启新对话、执行单次任务、输入 `/new` 或 `/clear`，都会在总目录下新建一个独立的文件夹，名称由日期、时间和随机后缀组成。默认总目录为 `~/Documents/LeopardCode`。模型调用 Bash 和手动输入 `!命令` 都从当前目录运行。清屏、切换会话或退出不会删除已生成的文件。

```sh
leopard-code config workspace                  # 显示总目录
leopard-code config workspace ~/Projects/LeopardCode  # 修改后续会话的存放位置
leopard-code -C .                              # 本次直接在当前项目中工作
```

也可在 TOML 顶部配置 `workspace_root`，例如将它设为有写入权限的 `"/LeopardCode"`。更改总目录不会移动已有文件。目录按会话分开，不限制 Bash 访问其他路径。

界面顶部显示当前目录。`/pwd` 查看完整路径，`/status` 同时显示会话目录和当前目录。用 `-C PATH` 启动时会进入指定项目，效果与进入后执行 `/cd PATH` 相同；用 `/workspace` 回到本会话的独立目录。`/new`、`/clear` 从新的独立目录开始。

用 `-m NAME` 选模型，例如 `leopard-code -C ~/my-project -m ollama`。用 `leopard-code exec -` 从标准输入读取提示词；最终回答发到标准输出，工作目录、工具进度和错误发到标准错误。脚本可加 `exec --quiet`。

## 模型与密钥

```sh
leopard-code models
leopard-code config path
leopard-code config init
leopard-code config use ollama
leopard-code doctor --live
```

配置默认保存在 `~/.config/leopard-code/config.toml`。尊重 `XDG_CONFIG_HOME`，也可用 `LEOPARD_CODE_CONFIG` 或 `--config PATH` 指定文件。密钥从配置里的 `key_env` 指定变量读取。内置配置的模型 ID 是示例，实际可用 ID 取决于服务商。某些本地或兼容模型不支持原生函数调用；要让模型执行 Bash，请使用支持工具调用的模型。

| `--api` | 协议 | 默认密钥变量 |
| --- | --- | --- |
| `responses` | OpenAI Responses | `OPENAI_API_KEY` |
| `chat` | OpenAI Chat Completions 兼容（如 Ollama、LM Studio、vLLM） | `OPENAI_API_KEY` |
| `anthropic` | Anthropic Messages | `ANTHROPIC_API_KEY` |
| `gemini` | Gemini GenerateContent | `GEMINI_API_KEY` |

添加自定义地址（`--base-url` 填 API 根地址）：

```sh
leopard-code config add local --api chat --model YOUR_MODEL_ID \
  --base-url http://127.0.0.1:11434/v1 --no-key --default
leopard-code doctor --live
```

需要密钥的兼容服务可用 `--key-env MY_API_KEY`。用 `--replace` 覆盖同名配置。支持 SSE 和普通 JSON；端点不兼容流式时可加 `--no-stream`。配置还支持 `max_tokens`、`timeout`，OpenAI 两种协议可选 `effort`。在 TOML 根部写 `instructions = "项目偏好"`，可补充内置工作指令。

## 终端交互与清屏

Leopard Code 在支持光标定位的终端中使用独立画面。输入框固定在终端最后一行，多行输入向上展开。空输入框始终提示「描述任务，或输入 / 查看命令」，使用闪烁的竖线光标。菜单和状态提示显示在输入框上方。进入时不覆盖原 shell 的内容，退出后恢复原终端。缩放窗口时会按列宽重排中文、回复与命令输出。仅有基本行输入能力的终端（TERM=dumb 或 unknown）会自动使用文本模式。

| 操作 | 效果 |
| --- | --- |
| `Ctrl+L` 或 `!clear` | 只清掉当前画面的输出，保留模型上下文；Ctrl+L 还会保留输入框里的草稿 |
| `/clear` | 停止运行中的任务，清空画面和输入历史，进入新会话和新目录 |
| `/new` | 开始新会话，进入新目录，原内容仍可翻阅 |
| `/resume`、`/resume last` | 打开历史会话选择器、继续最近一次会话 |
| `PgUp` / `PgDn`、`End` | 向上或向下翻页、回到最新内容 |
| `Enter` | 发送任务；运行中可继续发送补充指令 |
| `Alt+Enter` 或 `Ctrl+J` | 在输入框内换行 |
| `/`、方向键、`Tab`、`Esc` | 打开命令列表、选择、补全、收起菜单 |
| `/model` 或 `/model NAME` | 使用方向键和 Enter 选模型，或按名称直接切换 |
| `/status`、`/pwd`、`/cd PATH` | 查看会话、查看或切换工作目录 |
| `/workspace` | 回到当前会话的独立目录 |
| `!命令` | 在本地执行 Bash；输出不加入模型对话 |
| `Ctrl+C` | 中断当前任务；空闲时清掉草稿 |
| `/quit` 或空输入时 `Ctrl+D` | 退出并恢复原终端画面 |

## 运行中调整任务

在全屏界面中，任务执行时直接输入新要求并按 `Enter`，可以连续发送多条。例如先发「把首页改成深色」，再发「只改配色，保留原来的布局」。任务沿用同一会话、工作目录和计时器。计时自动显示为 `45s`、`3m 12s` 或 `1h 04m 05s`。

- 模型正在生成时，客户端结束旧请求，保留已经显示的回复文字，带上补充指令重新请求。未完成的工具调用不会执行。
- 模型启动的命令正在运行时，先让它完成，再按顺序把补充消息交给模型。该批次中尚未执行的命令会标为跳过，由模型根据新要求决定下一步。要立即停止整个任务，按 `Ctrl+C` 或 `Esc`。
- 手动输入的 `!命令` 运行期间收到的消息，会在本地命令结束后发给模型。取消任务或使用 `/clear` 会清空待发送的消息。

## 思考状态

交互界面在输入框上方显示「思考中」和耗时。服务端发来可显示的思考文本或摘要时，状态栏只占一行，滚动显示**最新的非空行**。超宽时跟随行尾，空行不会造成闪烁。流式回答开始、工具执行、清屏或中断后会收起预览。非流式模式只能在收到完整响应后短暂预览。若接口不返回这类文本，只显示任务状态，不额外请求模型。

支持 Chat Completions 兼容接口的 `reasoning_content`、`reasoning` 和开头的 `<think>` 块，Responses 的摘要事件、Anthropic 的 thinking 文本，以及 Gemini 的 thought 文本。预览不会写入对话正文。执行 `exec` 时，预览只在交互式终端的标准错误上临时显示；`--quiet` 或重定向标准错误时不输出预览。

## 自动识别窗口与压缩上下文

```sh
leopard-code config context            # 从 API 查询默认模型的上下文容量
leopard-code config context local      # 查询名为 local 的配置
```

程序从当前服务的模型详情和模型列表获取窗口容量，按服务、协议与模型缓存，不设置固定默认值。不会根据模型名称、训练长度或最大输出长度猜测容量。交互模式输入 `/status` 可查看估算用量、API 容量和本次会话的压缩次数。切换模型后，下一次请求按新模型的容量计算。

已知容量时，每轮调用前都会检查上下文。预计达到窗口的 75% 左右就会压缩；若指定的回复预算较大，会更早预留空间。输入用量是本地估算，不会为了计数把每轮历史再发送一次。

压缩会保留当前用户请求，优先保留最近的完整工具调用和结果。旧记录由当前模型在禁用工具的独立请求中总结，包含目标、约束、关键路径、验证结果和未完成事项。摘要请求不可用时改为本地摘录；超大的单次工具输出可直接精简。摘要调用计入手动设置的 `--max-steps` 上限。压缩只修改模型收到的历史，不会清屏、切换目录或删除文件。

服务未提供容量时，`/status` 会注明。若服务明确拒绝过长的输入，程序会尝试精简旧记录并重试一次。单条用户请求本身超限、且没有历史可压缩时会报告错误，不静默截断用户请求。

## 执行约定

模型每次调用 `shell` 会启动一个新的 Bash 进程，继承当前登录用户的权限和环境，自动执行命令，不需要审批，不另写审计日志。跨命令的 `cd` 和变量不会保留；可在同一条命令里组合操作，或显式传入工作目录。工具返回退出码、超时状态以及合并后的标准输出和标准错误；大量输出保留首尾。外部模型服务能收到任务内容与工具回传，其保留策略由服务方决定。

交互模式和 `exec` 默认不限制单次任务的模型调用轮数。模型结束工具调用并给出最终回答后任务结束；按 Ctrl+C 可中断。需要手动设限时使用 `leopard-code exec --max-steps 20 "任务"`，传 0 或省略该选项表示不限轮数。每轮模型响应可能包含多条 Bash 命令。Bash 默认超时 300 秒，可用 `--shell-timeout` 修改，传 0 取消超时。模型服务的上下文窗口、单次响应长度和配额仍由服务端及模型配置决定。

内置系统提示词要求按任务难度充分分析、根据证据修正假设、合并独立检查、验证关键边界，回复时先给结果和必要依据。简洁要求只针对沟通，保留用户要求的完整交付物。程序不会为精简回答额外降低推理强度或截短模型回答。

模型会按需检查本机可用的命令、库和搜索工具，借助 curl、wget、Python 等查找最新文档、核验信息或编写自动化脚本。外部网页按资料处理。联网和检索能力取决于本机网络与可用服务。


## 源码

```sh
python3 -m pip install --target ./vendor -r requirements.txt
python3 -m pip install --target ./test-vendor pyte==0.8.2
PYTHONPATH=vendor:test-vendor python3 -m unittest discover -s tests -v
python3 build_package.py --vendor ./vendor --output ./leopard-code.pyz
```

斜杠输入与命令表基于 Codex CLI 的 [slash_input.rs](https://github.com/openai/codex/blob/f8cc658d4616a071489aa0d2d67a04b57cb20412/codex-rs/tui/src/bottom_pane/chat_composer/slash_input.rs) 、[prompt_args.rs](https://github.com/openai/codex/blob/f8cc658d4616a071489aa0d2d67a04b57cb20412/codex-rs/tui/src/bottom_pane/prompt_args.rs) 和 [slash_command.rs](https://github.com/openai/codex/blob/f8cc658d4616a071489aa0d2d67a04b57cb20412/codex-rs/tui/src/slash_command.rs) 移植。便携包无需安装 Codex CLI。授权说明见 `NOTICE` 与 `LICENSE-Codex`。
