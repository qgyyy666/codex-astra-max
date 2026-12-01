# Verifying a local installation

The profile controls Codex defaults. A saved choice in the chat, a project configuration, a custom agent role or an explicit launch parameter can change the settings used for a particular request.

| Question | Evidence |
| --- | --- |
| Would installation change anything? | Run `codex-astra-max plan` against the intended Codex home. |
| Which values does this project load? | Run `codex-astra-max doctor --project . --json` from the project. It queries the installed Codex app server and its model catalog. It also checks the managed global instructions on disk. |
| Which settings did this conversation use? | Check the current chat's selection and the runtime records for its own turns, including newly launched subagents. |
| Did this setting improve the answer? | Compare results on representative tasks using the same inputs and evaluation criteria. A configuration test measures settings and capacity. |

The executable used by `doctor` matters. To diagnose a different engine, supply the path to that engine's executable with `--codex`. User or project files can be loaded successfully even when the account or runtime has different model availability. A model catalog can also be cached.

## A small real task

For a direct test, open a new conversation in a disposable local project with the intended model and speed selected. The following prompt makes one real subagent call and consumes normal account usage.

> Create one regular subagent with a fresh context. Leave the model and reasoning-effort arguments unspecified. Ask it to compute 29 × 31 directly, then report its answer. Do not change any files.

The expected result is **899**. Verify that a subagent actually ran. On the tested local engines, the parent and child each have a `turn_context` with the selected model and effort. An emitted `configuration_update` carries the inference effort. Full-history children can contain copied parent records, so match each child's own turn before drawing a conclusion. Availability and names of diagnostic events may change between releases. A model's statement about its own configuration is insufficient for this check.

To compare Max and Ultra while preserving a saved default, launch a separate CLI process with a temporary override. Run this in the disposable project and use the same probe.

```sh
codex -c 'model_reasoning_effort="ultra"'
```

## Reference observations

These measurements used synthetic prompts on Windows with Codex desktop engine `0.171.0-alpha.13.2` and standalone CLI `0.172.0` in November 2026. Exact observations are versioned so maintainers can repeat them after a catalog or engine change.

| Probe | Observation |
| --- | --- |
| Default parent and child | A fresh Astra Max parent and child each recorded inference effort `max` and standard speed. |
| Concurrency | With the profile's sixteen-child limit, 16 direct child turns overlapped. All 16 returned distinct correct results. The runtime reported 17 total slots including the parent. |
| Context | The catalog advertised an 872,000-token ceiling and the runtime reported 828,400 usable tokens. A single request with 323,095 input tokens recovered three randomly generated markers without tools or compaction. |
| Temporary Ultra selection | The desktop engine recorded Ultra as the parent selection and `xhigh` as its ordinary inference effort. Two regular children, one with full history and one with a fresh context, both recorded `max` when the spawn calls supplied no model or effort. |

For this catalog, Max and Ultra share the same configured capacity. Max requests the model's highest native single-agent effort. Ultra adds the native proactive delegation behavior. The installed guidance also gives Max conversations explicit authorization to delegate useful work. Current official guidance and the version-matched implementation explain how these choices interact. [OpenAI's Max and Ultra guidance](https://learn.chatgpt.com/docs/models?surface=app#know-when-to-use-max-or-ultra) · [Codex effort resolution](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/protocol/src/openai_models/reasoning_effort.rs#L9-L38) · [Subagent defaults](https://learn.chatgpt.com/docs/agent-configuration/subagents#global-settings) · [Context limit handling](https://github.com/openai/codex/blob/rust-v0.172.0/codex-rs/models-manager/src/model_info.rs#L19-L43)
