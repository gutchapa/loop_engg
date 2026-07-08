# Automated Multi-Agent Handoff with Loop Engineering 🔄

Large-project development often involves switching between different AI agents (e.g., Claude Code, Codex, Cursor, or Cline). Typically, keeping agents aligned requires tedious manual handoffs, log-writing, or copy-pasting progress summaries.

The **Loop Engineering (`loop-engg`)** framework completely automates this. It treats your project workspace as a standardized, machine-readable state machine. When an agent boots up, it reads the directory state and instantly resumes exactly where the previous agent left off—no manual handoff required.

---

## 🚀 How it Works

Instead of relying on human-written text descriptions, `loop-engg` structures your workspace using 4 files that serve as the "ground truth" of your active development loop:

1. **`autoresearch.config.json`** — The strict schema of project targets, the metric being optimized, active guardrails, and LLM configuration.
2. **`autoresearch.md`** — The active mission log. It contains the current objective, the current hypothesis, and steps of engagement.
3. **`autoresearch.jsonl`** — The automated experiment log. It records every run, metric changes, command outputs, and **Actionable Side Information (ASI)**.
4. **`autoresearch.knowledge.json`** — The persistent memory database. It stores proven coding strategies, blacklist anti-patterns, and environmental infrastructure fixes.

Since this state lives inside the repository, any agent entering the workspace reads these files and immediately understands what has been tried, what failed, and what to do next.

---

## 🛠️ Step-by-Step Cross-Project Setup

You can set up `loop-engg` as the unified handoff standard across all your software repositories.

### 1. Build the Unified CLI Binary
Clone and build the `loop` binary from the official repository:
```bash
git clone https://github.com/gutchapa/loop_engg.git
cd loop_engg
go build -o loop ./cmd/loop/
```
Add the compiled `loop` binary to your system PATH, or copy it directly into your target projects.

### 2. Configure a Target Project
Navigate to the project where you want to automate agent handoffs (e.g., a Next.js web app, a backend service, etc.) and initialize the loop config:

Copy the template configuration into your target project:
```bash
cp /path/to/loop_engg/autoresearch.config.json /path/to/your-project/
```

Modify the `autoresearch.config.json` in your project to define your primary metric and target criteria:
```json
{
  "metricName": "test_count",
  "direction": "higher",
  "command": "npm run test",
  "maxIterations": 20,
  "termination": {
    "conditions": [
      { "metric": "test_count", "operator": ">=", "value": 50 }
    ]
  },
  "ai": {
    "maxIterations": 10,
    "filesInScope": ["src/**/*.ts", "src/**/*.tsx"]
  }
}
```

### 3. Initialize the Active Session
Before booting up your agent, initialize the active experiment loop. This generates your workspace context:
```bash
/path/to/loop init "Implement JWT User Authentication" test_count --direction higher
```
This scaffolds the `autoresearch.md` file, which is the exact contract the agent will follow.

### 4. Direct Your Agents
When starting your coding agent (Claude Code, Codex, or Cursor), instruct them with a simple directive:
> *"Read `autoresearch.md` and `autoresearch.config.json`. Formulate a hypothesis, make changes, run tests via `./loop run "npm run test"`, and iterate until the target termination conditions in the config are met."*

Each time an agent runs a command via the loop, the results and state are automatically saved to `autoresearch.jsonl`. When you close that agent and open another, the new agent will pick up where the last one left off immediately by reading the exact same workspace files.

---

## 🔌 Integrating as an MCP Server (e.g., Claude Code)

You can run `loop-engg` as a live **Model Context Protocol (MCP)** server. This exposes standardized loop tools directly to any compatible LLM client.

To register the loop server with **Claude Code (CC)**, execute:
```bash
claude mcp add -- stdio -- /path/to/loop_engg/loop mcp
```

### Exposed MCP Tools
Once connected, your agents can call these tools natively:
* `read_config` — Inspects targets, guardrails, and goals.
* `get_metrics` — Retrieves test results and benchmark scores.
* `check_termination` — Evaluates if goals are met and if the agent should exit.
* `run_command` — Safely runs tests, compiles code, and parses metric results.

This removes the need for agents to guess file locations or write their own shell loops, making multi-agent automation incredibly smooth, deterministic, and fast!
