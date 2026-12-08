# Sightline: instructions for Claude Code

## Agent workflow

Three project subagents live in `.claude/agents/`:

| Agent         | Model | Role                                          | Edits files |
|---------------|-------|-----------------------------------------------|-------------|
| `architect`   | opus  | Plans the change and makes design decisions   | No          |
| `implementer` | haiku | Writes code and tests for one plan step       | Yes         |
| `reviewer`    | opus  | Reviews the diff, runs tests, reports issues  | No          |

The main session is the orchestrator and has the final say: it hands work to
the subagents, checks their reports, and asks the user when a decision is
the user's to make.

For features, bug fixes that touch more than one file, and refactors, use the
subagents without waiting to be asked:

1. Send the task to `architect` for a plan. If the plan has open questions,
   ask the user before going further.
2. For each plan step, in order, send that step (with the plan's file list,
   decisions and test command) to `implementer`.
3. After the steps are done, send the plan and the list of changed files to
   `reviewer`.
4. If the verdict is CHANGES REQUESTED, send the blocking findings back to
   `implementer`, then review again. Repeat until APPROVE.
5. Before reporting completion, the main session runs the test suite itself.

Do small work directly, without subagents: questions, explanations,
one-line fixes, typos, config tweaks.

## Commands

```bash
pytest tests/ -q                      # full test suite
pytest tests/test_<name>.py -q        # one file
ruff check . && ruff format --check . # Python lint
npm run lint && npm run build         # frontend lint and bundle
```

## Gotchas

- `.gitattributes` routes `*.png` / `*.webp` to Git LFS, but some files in
  `static/` were committed as plain binaries. They can show up as modified
  right after checkout although their content is unchanged. Do not commit
  them: that would replace the real images with LFS pointer files.
