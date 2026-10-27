# AGENTS.md

## Production rules

- Production is the server checkout at `/opt/wechat-points`.
- This Windows checkout is for development, tests, and deliberate `-LocalOnly` verification.
- Do not publish from Windows or use it as a silent production fallback.
- Commit before every production deployment. Never deploy a dirty working tree.
- Record the deployed commit in `/opt/wechat-points/.runtime/deployed-commit` and verify the server content matches it.
- Do not restart the WeChat client unless login or client recovery is explicitly required. Restart only the smallest service that loads a changed component.
- Account databases, tokens, mail authorization codes, `.env`, `data/wechat-ai`, `.runtime`, and generated workbooks must not enter Git or delivery archives.

## Project map

- `src/wechat_group_stats/`: scoring, workbooks, bot commands, realtime processing, Linux services.
- `src/plugins/group-stats-plugin/`: wechat-ai collector plugin source.
- `config/`: versioned room, alias, season, adjustment, online-document, and Linux service configuration.
- `deploy/`: deployment build assets such as the Docker image definition.
- `tools/windows/`: Windows setup, local export, and local-only publishing tools.
- `tools/linux/`: native Linux setup and systemd operation entry points.
- `tools/delivery/`, `tools/migration/`, `tools/legacy/`: release builder, one-off migration, and retired tooling.
- `lib/`: pinned upstream and third-party support material. Never modify `lib/wechat-ai`.
- `src/web/`, `src/wechat_group_stats/tavern_web.py`, `deploy/web/`: deprecated tavern website demo. It is not part of production; do not deploy or extend it.
- `docs/operations/`: current runbooks. `docs/archive/` is historical and may contain obsolete paths.

See `docs/architecture.md` for the data flow and `docs/operations/linux.md` for production operations.

## Runtime model

The collector plugin is the only writer of `data/wechat-ai/group_stats/group_stats.db`. Host analysis opens it read-only; date-range recall re-check requests go to the separate `recall_reconcile_requests.db` queue beside it. The database is the authoritative source for message content and validity; any Hook signal is only a wake-up hint.

Linux installs `lib/wechat-ai` and `src/plugins/group-stats-plugin` editable into `.venv-bot`. Docker installs the plugin during image build, so plugin changes require an image rebuild in Docker environments. The high-risk `lib/wechat-rt-hook` is disabled by default and requires explicit approval before use.

## Commands

```bash
# Full test suite
PYTHONPATH=src/plugins/group-stats-plugin/src uv run --with pytest pytest tests -q

# Linux native entry point
bash tools/linux/run.sh doctor
bash tools/linux/run.sh start
bash tools/linux/publish_points_online.sh -Trust -LocalOnly

# Windows local verification
.\tools\windows\export_points_excel.ps1 -Trust
.\tools\windows\publish_points_online.ps1 -Trust -LocalOnly
```

The plugin package is not installed in the root test environment, so keep the `PYTHONPATH` prefix for tests importing `wechat_group_stats_plugin`.

## Change discipline

- Preserve unrelated user changes and inspect the worktree before editing.
- Use `rg`/`rg --files` for repository search and `apply_patch` for manual edits.
- Keep generated build directories and `*.egg-info` out of Git.
- After a path move, update code, tests, runbooks, delivery allowlists, and production service generation together.
- Verify changes proportionally: focused tests, full suite, syntax checks, and service/log checks after deployment.
