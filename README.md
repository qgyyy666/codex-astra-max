# Codex Astra Max

简体中文 · [English](README.en.md) | [安装](#安装与启用) · [验证](#在实际项目中验证) · [恢复](#恢复)

在本地 Codex 中，当前聊天的推理档位、子智能体默认值和上下文窗口各有自己的设置。Codex Astra Max 将这些选择整理成一套可恢复的非官方社区配置，让主智能体和常规子智能体均默认请求 **GPT-6.2 Astra / Max**，以便深入推理、并行核验或处理长输入。

![主智能体按需将查证来源、独立复算或检验假设交给最多 16 个并发的 Astra Max 子智能体，再核对证据并汇总结论](docs/assets/overview-zh.svg)

## 三项设置的实际效果

| 为什么需要 | 怎么配置 | 实际观察到什么 |
| --- | --- | --- |
| 复杂子问题交给另一智能体时，也需要相同的推理档位 | 为主、子智能体分别设置 Astra / Max | **1 个主智能体和 16 个子智能体**各自的回合记录均显示 Astra 和原生推理档 `max`。 |
| 独立的验算可以同时进行 | 按需委派，最多同时打开 **16** 个子线程，主智能体另计 | **16 个子回合**在同一时刻处于活动状态，16 个结果逐项验算正确。 |
| 一份长材料可能超过模型默认窗口 | 将标称窗口从 272,000 调到模型目录上限 **872,000** | 单次输入 **323,095 个 token**，模型找回了开头、中间和末尾的全部随机标记（**3/3**），全程无工具调用或上下文压缩。 |

以上记录来自 Windows 上独立 CLI `0.172.0` 的合成任务，分别验证了请求档位、客户端并发和长输入读取。要判断回答质量是否提高，需要用同一组代表性任务和评分标准比较输出。[验证方法与实测范围](docs/verification.md)

## 安装与启用

安装需要 Python 3.11 或更高版本，安装器会一并安装 TOML 编辑库 `tomlkit`。已有 Git 和 pipx 时，可以直接安装固定版本 `v0.1.0`，然后预览改动。

```sh
pipx install "git+https://github.com/qgyyy666/codex-astra-max.git@v0.1.0"
codex-astra-max plan
```

也可以下载或克隆源码，进入包含 `pyproject.toml` 的目录执行 `pipx install .`。如已激活 Python 虚拟环境，可在其中执行 `python -m pip install .` 安装。`plan` 只读。确认预览后应用配置，记下 `apply` 输出的备份 ID，再运行诊断。

```sh
codex-astra-max apply
codex-astra-max doctor
```

所有子命令都接受 `--home PATH`，可用它指定单独的 Codex 配置目录。默认使用 `CODEX_HOME` 指定的目录，未设置时使用 `~/.codex`。实际运行 Astra Max 需要支持该组合的客户端和账号。

## 配置内容

`apply` 只向用户级 `config.toml` 合并下列字段，并在生效的全局指令文件中维护一个标记段。同目录有非空的 `AGENTS.override.md` 时使用该文件，否则使用 `AGENTS.md`。指令要求主智能体按任务决定是否并行，并用原始资料、可复现计算或测试裁决分歧。[配置模板](src/codex_astra_max/data/profile.toml) · [协作指令](src/codex_astra_max/data/policy.md)

<details>
<summary>查看全部 14 项配置字段与取值</summary>

| 作用 | 字段与取值 |
| --- | --- |
| 主智能体与终端 Plan 模式 | `model = "gpt-6.2-astra"`，`model_reasoning_effort = "max"`，`plan_mode_reasoning_effort = "max"`。 |
| 常规子智能体 | `agents.enabled = true`，`agents.default_subagent_model = "gpt-6.2-astra"`，`agents.default_subagent_reasoning_effort = "max"`。 |
| 按需并发 | `agents.max_concurrent_threads_per_session = 16`。每个会话最多同时打开 16 个子线程，主智能体另计。实际数量取决于任务分工和可用资源。[子智能体设置][subagents] |
| 标准速度与原生代码审查 | `service_tier = "default"` 选用标准速度，也可在客户端手动选择其他可用速度。`review_model = "gpt-6.2-astra"` 固定审查模型，审查沿用父回合所选的推理档位，前提是审查模型支持该档位。[审查实现][review] |
| 上下文窗口 | `model_context_window = 872000` 使用已测试目录的标称上限，客户端报告的有效窗口为 828,400 个 token。 |
| 内置网页搜索 | `web_search = "live"` 开启实时检索，`tools.web_search.context_size = "high"` 为内置搜索请求较多检索上下文。 |
| 回答与摘要 | `model_verbosity = "high"` 请求较详细的回答，`model_reasoning_summary = "detailed"` 请求详细的可见推理摘要。实际展示取决于模型和客户端。 |

应用此配置时，用户级旧字段 `agents.max_threads` 会迁移到 `agents.max_concurrent_threads_per_session`。若新旧字段同时存在且值冲突，工具会在写入配置前报错。

</details>

### 长输入的有效窗口

![按同一刻度比较默认的 258,400 和启用后的 828,400 个可用 token，并标出实际输入 323,095 个 token、找回 3/3 个随机标记的请求](docs/assets/context-zh.svg)

已测试的 Astra 目录默认标称窗口为 272,000 个 token，最高可设到 872,000。客户端按 95% 折算，两个有效窗口分别为 **258,400** 和 **828,400** 个 token。项目可以提前触发上下文压缩。[模型目录][catalog] · [有效窗口计算][window]

## 为什么选 Max

Max 给模型更多时间深入处理单项任务。Ultra 可以主动把可分解的工作交给子智能体并行处理。桌面内置引擎 `0.171.0-alpha.13.2` 与独立 CLI `0.172.0` 的版本源码表明，两者在 Astra 的普通推理请求中都把 Max 解析为 `max`，把 Ultra 解析为模型目录中 `multi_agent_reasoning_effort` 的取值，当时为 `xhigh`。本配置为父、子智能体分别设置 Max，因此手动将父智能体切到 Ultra 时，常规子智能体仍有自己的 Max 默认值。客户端或模型目录更新后，这一映射可能改变。[OpenAI 的 Max 与 Ultra 说明][modes] · [Astra 模型目录][catalog] · [桌面引擎的档位解析][desktop-effort] · [CLI 的档位解析][cli-effort]

## 在实际项目中验证

`doctor` 通过原生 Codex 客户端读取项目生效配置和模型目录，并只读比对磁盘上的全局指令标记段与随包模板。检查通过时，14 个字段全部匹配（`14/14`），Astra 和 Max 均标为 `listed`，指令段也与模板一致。目录可能来自缓存或客户端内置数据。某一回合是否载入这段指令，仍需查看该回合的运行记录。

用 `--project PATH` 指定项目，用 `--codex PATH` 指定桌面自带或独立终端的 Codex 可执行文件，`--json` 输出结构化结果。下面的命令检查当前项目。

```sh
codex-astra-max doctor --project . --json
```

桌面与终端可能使用不同版本，可分别核对。新聊天最适合验证默认值，旧聊天可能保留原来选择的模型、档位和并发上限。按上述版本的配置逻辑，桌面 Plan 沿用当前聊天选择的模型和推理档位，终端 Plan 读取专用档位。受信项目的配置、角色文件和显式选择都可能覆盖相应默认值。[配置优先级][precedence] · [子智能体覆盖规则][subagents]

要核验一次实际推理，可在新聊天中发送一个小任务。这会发起真实的模型调用。

> 创建一个使用全新上下文的常规子智能体，让它独立计算 29 × 31。创建时省略模型和推理档位参数，沿用默认设置。等子智能体返回后报告结果。

预期结果为 **899**。确认子智能体确实运行并返回该值。要核对客户端请求的模型和档位，可分别查看父、子各自回合的 `turn_context` 与 `configuration_update` 记录，预期是 `gpt-6.2-astra` 和 `max`。这些记录的可见性因客户端而异。回答质量需要用自己的代表性任务评估。[运行核验方法与版本记录](docs/verification.md)

## 恢复

发生改动时，`apply` 会把备份保存在所选 Codex 目录下的 `backups/codex-astra-max/<ID>/`，并打印带有该目录路径的恢复命令。手动执行时，将下面的 `BACKUP_ID` 替换成当时输出的 ID。指定过 `--home` 时，恢复也使用同一个目录。

```sh
codex-astra-max restore BACKUP_ID
```

`restore` 比对受影响文件的完整内容。只要有一个文件与应用前、应用后两个版本都不同，命令就会停止。手动合并时，先另存当前文件，再对照备份逐项恢复需要撤回的字段和指令段。原先不存在的项可单独移除，保留后续需要的编辑。

如果进程中断时尚未打印备份 ID，再次运行 `apply`。发现待恢复的写入时，它会给出对应 ID，用该 ID 和相同的 `--home` 执行 `restore` 即可。

## 维护与贡献

在虚拟环境中从仓库根目录运行开发安装和测试。

```sh
python -m pip install -e .
python -m unittest discover -s tests
```

报告兼容问题时，请附客户端版本、复现步骤和经过脱敏的相关诊断字段。更新模型目录或配置行为时，请一并核对上游版本、测试和两份 README。仓库提供默认未启用的 GitHub Actions 工作流模板。[贡献说明](CONTRIBUTING.md) · [可选 CI 模板](ci/github-actions.yml) · [MIT 许可证](LICENSE)

[modes]: https://learn.chatgpt.com/docs/models?surface=app#know-when-to-use-max-or-ultra
[subagents]: https://learn.chatgpt.com/docs/agent-configuration/subagents#global-settings
[precedence]: https://learn.chatgpt.com/docs/config-file/config-basic#configuration-precedence
[catalog]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/models-manager/models.json
[desktop-effort]: https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L7-L38
[cli-effort]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L7-L38
[window]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/openai_models.rs
[review]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/session/review.rs#L11-L58
