# Skills

Custom agent skills for Claude Code.

## Available Skills

### trident

Execution-first code review: builds a persistent map of how the system works, proves affected flows end to end with stress cases, and reports only bugs a replayed run confirms.

```bash
npx skills add vitorsoratto/skills --skill trident --skill trident-fix --skill trident-converge
```

Install the three together:

- **trident** reviews and proves the bugs.
- **trident-fix** fixes what a review confirmed.
- **trident-converge** runs the "review and fix until clean" loop, with at most two corrections. It needs `trident` from the same version, in the folder next to it.

[`trident-eval`](trident-eval/README.md) is not a skill: it is the harness that measures whether a change to Trident made it better or worse. Clone the repository to use it.

### mongodb-expert

MongoDB expert advisor with fact-checked, version-aware guidance. Enforces a research pipeline against official documentation before any recommendation. Covers ReplicaSets, WiredTiger, oplog, TimeSeries, data modeling, performance, aggregation, and production hardening. Focused on MongoDB 8.x+.

```bash
npx skills add vitorsoratto/skills --skill mongodb-expert
```

### criar-ticket

Entrevista objetiva para o suporte transformar uma solicitação em um ticket claro, pronto para copiar no ClickUp.

```bash
npx skills add vitorsoratto/skills --skill criar-ticket
```

### implement

Implement what the conversation settled (a grill spec or plain chat) as an orchestrator: writes a brief, splits the work into blocks, routes each block to the right model per role, and verifies before closing. Say "economia" for a lean, low-token run.

```bash
npx skills add vitorsoratto/skills --skill implement
```

## Install

List all available skills:

```bash
npx skills add vitorsoratto/skills --list
```

## License

[MIT](LICENSE). Skills adapted from other projects carry their original notice in `THIRD_PARTY_NOTICES.md`.
