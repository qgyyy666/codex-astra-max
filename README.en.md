# Codex Astra Max

[简体中文](README.md) · English | [Install](#install-and-apply) · [Verify](#verify-in-a-project) · [Restore](#restore)

A local Codex chat’s reasoning effort, its subagent defaults, and its context window are separate settings. Codex Astra Max brings them together in one reversible, unofficial community profile for deep reasoning, parallel checks, and long inputs. Both the primary agent and regular subagents default to **GPT-6.2 Astra at Max**.

![The primary agent can delegate source checks, calculations, or tests of assumptions to up to 16 concurrent Astra Max subagents, then verify and combine their findings](docs/assets/overview-en.svg)

## What changed in the tests

| Why it matters | Profile choice | Observed result |
| --- | --- | --- |
| A difficult question may still need deep reasoning after it is delegated | Set Astra and Max separately for the primary agent and its regular subagents | **One parent and 16 children** each recorded Astra and native effort `max` in their own turns. |
| Independent calculations can run at the same time | Delegate on demand with up to **16** open child threads, plus the primary agent | **16 child turns** were active at the same instant. All 16 results passed individual checks. |
| A long document can exceed the model’s default window | Raise the nominal window from 272,000 to the catalog maximum of **872,000** tokens | Astra recovered **3/3 random markers** placed at the start, middle, and end of one **323,095-token** input, without tools or compaction. |

These synthetic tasks ran on Windows with standalone CLI `0.172.0`. They checked request settings, overlapping client turns, and retrieval from a long input. To measure a change in answer quality, compare outputs on the same representative tasks with the same evaluation criteria. [Verification methods and scope](docs/verification.md)

## Install and apply

The tool requires Python 3.11 or later. Installation pulls in `tomlkit` for editing TOML. With Git and pipx installed, install the pinned `v0.1.0` release and preview the changes.

```sh
pipx install "git+https://github.com/qgyyy666/codex-astra-max.git@v0.1.0"
codex-astra-max plan
```

You can also download or clone the source and run `pipx install .` in the directory containing `pyproject.toml`. In an active Python virtual environment, use `python -m pip install .`. The preview is read-only. After reviewing it, apply the profile, save the backup ID printed by `apply`, and run diagnostics.

```sh
codex-astra-max apply
codex-astra-max doctor
```

Every subcommand accepts `--home PATH` for an alternate Codex configuration directory. The default is `CODEX_HOME` if set, otherwise `~/.codex`. Running Astra at Max requires a client and account with access to that combination.

## Profile settings

`apply` merges only the fields below into the user-level `config.toml` and manages one marked block in the active global instructions file. It uses a nonempty `AGENTS.override.md` in the same directory when present, otherwise `AGENTS.md`. That block authorizes delegation when useful and asks the primary agent to resolve disagreements using original sources, reproducible calculations, or tests. [TOML profile](src/codex_astra_max/data/profile.toml) · [Agent instructions](src/codex_astra_max/data/policy.md)

<details>
<summary>View all 14 configuration fields and values</summary>

| Scope | Settings and effect |
| --- | --- |
| Primary agent and CLI Plan mode | `model = "gpt-6.2-astra"`, `model_reasoning_effort = "max"`, and `plan_mode_reasoning_effort = "max"`. |
| Regular subagents | `agents.enabled = true`, `agents.default_subagent_model = "gpt-6.2-astra"`, and `agents.default_subagent_reasoning_effort = "max"`. |
| On-demand concurrency | `agents.max_concurrent_threads_per_session = 16` allows up to 16 open child threads per session, plus the primary agent. The task and available capacity determine how many are used. [Subagent settings][subagents] |
| Standard speed and native code review | `service_tier = "default"` selects standard speed. You can explicitly select another available speed in your client. `review_model = "gpt-6.2-astra"` pins the review model. A review uses the parent turn’s reasoning effort when the review model supports it. [Review implementation][review] |
| Context window | `model_context_window = 872000` selects the tested catalog’s nominal maximum. The client reported an effective window of 828,400 tokens. |
| Built-in web search | `web_search = "live"` selects live retrieval. `tools.web_search.context_size = "high"` requests more search context for the built-in tool. |
| Output and summaries | `model_verbosity = "high"` requests more detailed answers. `model_reasoning_summary = "detailed"` requests a detailed visible reasoning summary where the model and client support it. |

Applying this profile migrates the legacy user-level `agents.max_threads` key to `agents.max_concurrent_threads_per_session`. Conflicting values for the two spellings stop the operation before the configuration is written.

</details>

### How much context is usable

![The default 258,400-token and configured 828,400-token usable windows on the same scale, with the tested 323,095-token input and its 3/3 recovered markers](docs/assets/context-en.svg)

The tested Astra catalog advertised a default window of 272,000 tokens and a maximum of 872,000. After the client applied its 95% factor, the usable windows were **258,400** and **828,400** tokens respectively. A project can trigger compaction earlier. [Model catalog][catalog] · [Window calculation][window]

## Why Max

OpenAI describes Max as giving a model more time to reason through one task. Ultra adds proactive delegation for work that can run in parallel. For ordinary Astra inference requests, the tagged source for desktop engine `0.171.0-alpha.13.2` and standalone CLI `0.172.0` retains `max` for Max and resolves Ultra using the catalog’s `multi_agent_reasoning_effort`, which was `xhigh` in the tested catalog. This profile sets Max separately for the primary agent and its regular subagents, so manually switching the parent to Ultra still leaves regular children with their own Max default. A different client release or model catalog may resolve those settings differently. [OpenAI’s Max and Ultra guide][modes] · [Astra catalog][catalog] · [Desktop engine resolver][desktop-effort] · [CLI resolver][cli-effort]

## Verify in a project

`doctor` reads the effective project settings and model catalog from the native Codex client. It also performs a read-only comparison of the managed global instructions block on disk with the packaged template. A successful check shows `14/14` matching fields, `listed` for both Astra and Max, and a matching instructions block. The catalog may come from a cache or ship with the client. To establish whether a particular turn loaded the guidance, check that turn’s runtime record.

Use `--project PATH` to select a project, `--codex PATH` to select a desktop-bundled or standalone Codex executable, and `--json` for structured output. For example, check the current project with the following command.

```sh
codex-astra-max doctor --project . --json
```

The desktop app and CLI can ship different engines, so check each executable you use. Start a new chat to check the defaults. Existing chats can retain their model, effort, and concurrency settings. In these versions, desktop Plan reads the model and effort selected in the chat. CLI Plan reads its dedicated effort setting. Trusted project configuration, custom role files, and explicit selections can override the corresponding defaults. [Configuration precedence][precedence] · [Subagent overrides][subagents]

For an optional runtime check, send this small task in a new chat. It makes real model requests.

> Start one regular subagent with a fresh context and ask it to calculate 29 × 31 independently. Leave the model and reasoning-effort arguments unset so the defaults apply. Wait for the subagent and report its result.

The expected result is **899**. Verify that the child actually ran and returned that answer. To check which model and effort the client requested, inspect the parent’s and child’s own `turn_context` and `configuration_update` records, where available. Expect `gpt-6.2-astra` and `max`. Assess answer quality on tasks representative of your work. [Runtime checks and version-specific observations](docs/verification.md)

## Restore

When `apply` makes changes, it stores a backup in `backups/codex-astra-max/<ID>/` under the selected Codex home and prints a restore command for that home. To enter the command yourself, replace `BACKUP_ID` with the printed ID. If you passed `--home` when applying, use the same home when restoring.

```sh
codex-astra-max restore BACKUP_ID
```

`restore` compares whole files. If any affected file differs from both the pre-apply and post-apply versions, it stops. To merge manually, save a separate copy of the current files and compare them with the backup. Restore the previous values and instruction text you want back, remove managed entries that were originally absent, and retain the later edits you need.

If the process stops before it prints the backup ID, run `apply` again. It reports the ID of any pending write. Use that ID and the same `--home` with `restore` to recover.

## Maintenance and contributions

From the repository root, install an editable copy in a virtual environment and run the tests.

```sh
python -m pip install -e .
python -m unittest discover -s tests
```

For compatibility reports, include the client version, reproduction steps, and a redacted excerpt of the relevant diagnostic fields. When updating model or configuration behavior, check the upstream release, tests, and both READMEs together. The repository includes an optional GitHub Actions workflow template that is inactive by default. [Contributing](CONTRIBUTING.md) · [Optional CI template](ci/github-actions.yml) · [MIT license](LICENSE)

[modes]: https://learn.chatgpt.com/docs/models?surface=app#know-when-to-use-max-or-ultra
[subagents]: https://learn.chatgpt.com/docs/agent-configuration/subagents#global-settings
[precedence]: https://learn.chatgpt.com/docs/config-file/config-basic#configuration-precedence
[catalog]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/models-manager/models.json
[desktop-effort]: https://github.com/openai/codex/blob/rust-v0.171.0-alpha.13.2/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L7-L38
[cli-effort]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L7-L38
[window]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/openai_models.rs
[review]: https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/core/src/session/review.rs#L11-L58
