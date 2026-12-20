# ReflexKernel — Module Rules

## Package layout

```
src/reflexkernel/
  perception/       # Sensors (SimulationSensor primary; vision/audio stubs)
  bridge/           # Thought/emotion fusion → AffectiveContext
  reflex_core/      # Fast involuntary reflexes + state machines
  learner/          # Imitation + RL, persisted to data/
  output/           # VirtualBody, pygame avatar, structured logger
  interface/        # PythonAPI, stdio JSON-lines, FastAPI/WebSocket server
  abstraction/      # Feature extraction layer (Event + Feature schema)
  types.py          # Stimulus, AffectiveContext, ReflexTrace, etc.
```

## Change workflow

1. Read the relevant layer before editing — do not cross layer boundaries without reason.
2. Prefer extending `SimulationSensor` / `VirtualSensorSimulator` over adding hardware deps.
3. Add or update tests in `tests/test_<layer>.py` for every behavior change.
4. Run `python -m pytest tests/ -v` from this directory before finishing.
5. Use `configs/sim_only.yaml` for verification without peripherals.

## Config

- Default: `configs/default.yaml`
- Simulation-only: `configs/sim_only.yaml`
- Optional feature groups in `pyproject.toml`: `viz`, `vision`, `audio`, `ml`, `server`, `dev`

## Interface contract (higher intelligence)

Stdio / WebSocket messages use JSON-lines. Common types:

- `thought_seed` — affective priming from higher mind
- `begin_demo` / `end_demo` — imitation learning episodes
- `reward` — RL signal for recent behavior
- `inject_stimulus` — direct perception input (sim or abstracted)

## Testing

| Test file | Covers |
|-----------|--------|
| `test_types.py` | Pydantic models and serialization |
| `test_perception_sim.py` | SimulationSensor |
| `test_fusion.py` | Thought/emotion bridge |
| `test_reflex_core.py` | Reflex primitives and state machines |
| `test_learner.py` | Imitation + RL persistence |
| `test_tick_door.py` | Tick-Door HardwareSensor + One-Body |
| `test_pad_read.py` | Pad-Read B: fake AIN0 bus, feel-cache, no second Sensor |
| `test_afferent_d0.py` | AfferentBus D0: topology park/reserve, no Stimulus |
| `test_afterglow.py` | Two-path feel-cache: fast value + slow afterglow |
| `test_afferent_pr1.py` | PR1 wrap: fixture software-green, no twin Sensor |
| `test_c1_record.py` | C1-record (sim): failed read is NOT_REACHED/NOT_THERE, not a physical 0.0 (c1 c2 c4 c5); g1 felt output unchanged vs base commit |
| `test_q1_absence.py` | Q1 carry lane + Coherence (same tick): only NOT_CONNECTED is missing; absence at 5 consecutive polls, noticed above the kernel |
| `test_reader_reconnect.py` | Reader: a raised read is READ_ERROR; one reconnect on the declared bus before latching NOT_CONNECTED; no I2C scan |
| `test_resting_line.py` | R149-R150 (sim): signed unclamped raw counts + config word on the record; witnessed rest sitting; q7, q9 (q8 sits beside g1) |
| `test_rest_tiers.py` | Coherence rest tiers (sim): REST / FAINT_DEPARTURE / TOUCH gradient / UNKNOWN; edges unset by default; no band on the record |
| `test_awake_and_awaiting.py` | Awake-and-awaiting boot unit (`scripts/pi/embodi_awake.py` + `scripts/pi/systemd/`): 14 brief §6 fixtures, fakes only |

## MCP server (agent tooling)

Headless profile: `configs/mcp_headless.yaml`. Run locally:

```powershell
.\.venv\Scripts\python.exe -m reflexkernel.mcp_server
```

Grok project MCP: `reflexkernel` in `I:\grokbuild\.grok\config.toml` (8 tools: inject_stimulus, read_affective_state, run_demo_episode, query_logs, etc.).

## Key docs

- `README.md` — quick start
- `PLAN.md` — full architecture diagram
- `docs/EMBODIED_AUTONOMIC_SYSTEM_IMPLEMENTATION.md` — abstraction layer plan
- `docs/REMOTE_INTERFACE_ENHANCEMENT_PLAN.md` — remote server enhancements
- `VERIFICATION.md` — manual verification checklist