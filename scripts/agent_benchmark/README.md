# Agent model benchmark

Which local model should run YBM's Operator? A general quality score does not answer that: the model YBM used
until now ranks first in LocalDeploy's general benchmark and still made up file names and job ids in live runs. This
benchmark measures the Operator's actual job, using the decisions YBM has already made.

## What it measures

Every Operator call YBM makes is stored with its exact prompt and answer, and the task keeps what each call led to.
`steps.py` turns that into labeled cases:

| Recorded decision | Outcome | Label |
|---|---|---|
| a tool call | it succeeded | good |
| a tool call | it failed, was denied, or was an unneeded repeat | bad |
| `done` | rejected by the Auditor or a fulfillment check | bad |
| `done` | the task completed | good |
| a question to the user | rejected by the clarification check | bad |

Anything else (approvals, delegation, calls whose outcome cannot be matched) is left out rather than guessed.

`replay.py` sends each case's stored prompt to a candidate model exactly as YBM does (the same `OperatorDecision`
JSON schema as `response_format`, temperature 0.1, 4096 max tokens) and `grade.py` scores the answer:

- **valid call**: the tool exists and, after YBM's own call normalization, its input schema accepts the input
- **no made-up references**: every file path, URL and id in the call appears in what the model was shown. A JSON
  grammar keeps the shape valid; it cannot stop a plausible file name from being invented
- **same as good step**: on a step that went well, the model chose the same action, tool and operation
- **avoids bad repeat**: on a step that went badly, the model does not make the same call again
- **pass**: all of the above that apply
- **latency, tokens per second, VRAM**: what the model costs on this machine

## Run it

Needs `llama-server` (`winget install ggml.llamacpp`), GGUF files for the candidates, and the YBM checkout whose
`config/config.yaml` defines the tools. Nothing here starts YBM's services or sends anything off the machine.

```powershell
$env:PYTHONPATH = "<repo>\backend\src"; Set-Location <ybm checkout>   # config.yaml and the database are read from here
python <repo>\scripts\agent_benchmark\rebuild.py --db .agent_control\agent_control.db --count 120 --out steps.json
python <repo>\scripts\agent_benchmark\matrix.py --models-dir D:\LocalModels\gguf --steps steps.json --out results
python <repo>\scripts\agent_benchmark\report.py results
```

Use `rebuild.py`, not `steps.py` alone, to make the cases. YBM stores each model call's prompt cut to its first 8,000
characters, while an Operator prompt is about 17,000, so the stored text lacks the end of the tool list or, in the current
layout, the objective and history. `rebuild.py` rebuilds each prompt in full from the task's stored history, the way the
worker does, and drops steps whose recorded call can no longer be made with today's tools. (An earlier version of this
benchmark replayed the truncated prompts; see the correction in LocalDeploy's `benchmarks/agent-operator`.)
`replay.py --scope` narrows each prompt's tool list as the worker now does, to compare with and without.

`candidates.py` lists the models and the llama-server settings (flash attention, 8-bit KV cache, thinking off, 16K
context). Layer placement is left to llama-server's `--fit`; mixture-of-experts models are also run with the experts
pinned in RAM, as a short probe. `matrix.py --force --full-variants --only "<name>"` replays every step for the best
placement. A model whose first eight steps have a median above 40 s is stopped and recorded as too slow.
`replay.py --url http://127.0.0.1:8000/v1 --model <profile>` scores any OpenAI-compatible endpoint, such as the
production path through LocalDeploy and Ollama.

## The screen

`screen_goals.py` is a separate, small test: can a model that sees find a button, and finish a goal of a few steps from the picture alone? It draws its own program, so no real window
is opened and nothing is clicked. It needs Ollama and Pillow, and a model that takes pictures.

```powershell
python scripts\agent_benchmark\screen_goals.py aim --model qwen3.5:9b
python scripts\agent_benchmark\screen_goals.py goals --model qwen3.5:9b --arms today,notes
```

The results of 2026-12-22 are in [docs/PLAN.md](../../docs/PLAN.md#3-what-i-measured-on-1222).

## Building something

`builder_goals.py` asks for eight small programs and two connectors, lets the real worker build each one with a local model, and then tries it from outside: the program is run,
the server it left running is asked, or its page is opened in a headless Chrome or Edge and used.

```powershell
backend\.venv\Scripts\python.exe scripts\agent_benchmark\builder_goals.py --selftest
backend\.venv\Scripts\python.exe scripts\agent_benchmark\builder_goals.py --model qwen3.5:9b --out builder.json
```

`--selftest` needs no model: each check has to pass a working answer, and refuse no work and plausible wrong work. A run with a model lets it write and run code on the computer without asking, in a
new temporary folder for each case (deletes, installs and pushes stay refused). No results with a model are recorded yet.

## Limits

- One attempt per step. YBM retries a failed answer up to three times; here a model that needs the retry fails the step.
- Labels come from outcomes, not from a person. A step can be "bad" for a reason that is not the model's fault, and
  there can be more than one good answer; agreement with the recorded good step is therefore a floor, not a ceiling.
- It replays single steps. It does not show how a model recovers across a whole task; the E2E suite does.
- The cases are the owner's own history. The prompts contain their messages and file names, so they stay in the local
  database and the scratch results. `report.py --json` writes only scores and timings.
