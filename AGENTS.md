# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Deployment roles (mandatory)

- **Production is the server checkout** at `/opt/wechat-points`. Apply production fixes, manage
  services, log in to the customer WeChat account, and upload online workbooks there.
- **This Windows checkout is a test and occasional synchronization-verification copy.** Default all
  local publishing to `-LocalOnly`; do not treat it as a production fallback or silently publish
  from it.
- There is no assumed Git remote synchronization path. Compare files deliberately, test locally
  when useful, then synchronize and verify the server checkout before calling a production change
  complete.
- **Commit before every production deployment.** After finishing and testing a change, create a
  local Git commit before copying any changed project file to `/opt/wechat-points`, restarting a
  service that loads it, or otherwise applying it in production. Never deploy a dirty working-tree
  version. Record the commit SHA used for the deployment, synchronize that committed content, and
  verify the server is running the same version before calling the deployment complete.

## What this is

A local WeChat group-message collection and scoring pipeline for a Hearthstone Battlegrounds
community. It runs upstream [ChisBread/wechat-ai](https://github.com/ChisBread/wechat-ai) (pinned as
the `lib/wechat-ai` submodule and as an image digest) inside Docker, adds an in-container collector
plugin that mirrors group messages into a SQLite database, and analyses that database on the host to
produce a points/rank workbook.

Upstream code in `lib/wechat-ai` is reference only — never modify it. All project behaviour lives in
`plugins/`, `src/`, `docker/`, and `scripts/`.

## Architecture

Three layers, each with a different runtime and lifecycle:

1. **Container / upstream** — `docker/wechat-ai.Dockerfile` builds `FROM` a digest-pinned upstream
   image, `pip install`s the collector plugin into `/opt/venv-bot`, and runs
   `docker/patch_default_config.py` to inject a `plugins.group-stats-collector` block into
   `/app/config.example.yaml`. Compose binds all ports to `127.0.0.1` only. Host `./data/wechat-ai`
   is the container's `/config` (WeChat account DBs, logs, keys — gitignored).

2. **Collector plugin** (`plugins/group-stats-plugin/src/wechat_group_stats_plugin/`) — a
   `wechat_ai.plugins` entry point registered as `group-stats-collector`. `plugin.py` hooks
   `handle_message`, snapshots each message onto a queue, and a daemon thread drains it into
   `store.py`'s `CollectorStore`. It does *not* depend on a browser page staying open. Key
   behaviours:
   - Members are re-read every `member_refresh_seconds` by re-querying the live `contact/contact.db`
     `chat_room` protobuf (`_current_chat_room`) rather than reusing the bot's startup cache, so
     joins/leaves/nickname edits are picked up.
   - Room nickname vs. global nickname are stored separately;
     `sender_room_nickname_is_explicit` records whether the room nickname was real or a fallback.
   - On first ready-state it backfills `backfill_limit` messages in chronological order.
   - System messages are run through `revoke.parse_recall`; matches write `recall_events` and set
     the original message `is_valid=0, invalid_reason='recalled'`. Matching is exact by server ID,
     else `heuristic` via a unique actor nickname within the time window, else `unmatched`.

3. **Host analysis** (`src/wechat_group_stats/`) — opens the collector DB **read-only**
   (`file:...?mode=ro`, WAL) so the container can keep writing.
   - `cli.py` (`wechat-acceptance`) is a thin FastMCP client against the container's MCP endpoint;
     used for login smoke tests and controlled send/receive. `send` is a dry run unless `--execute`.
   - `stats_cli.py` (`wechat-stats`) runs SQL queries plus the points analysis.
   - `points.py` is the bulk of the logic (~2000 lines): parsing scoring templates, resolving player
     IDs to members, deduplication, car (game session) construction, and matrix/CSV building.
   - `scripts/export_points_excel.ps1` orchestrates `wechat-stats points --json-output` →
     `scripts/build_points_workbook.mjs` (Node, `@oai/artifact-tool`) → `outputs/points/*.xlsx`.

Data flow: WeChat container → plugin → `data/wechat-ai/group_stats/group_stats.db`
(`groups`, `group_members`, `messages`, `recall_events`, `collector_meta`) → host read-only queries
→ analysis JSON → Excel.

## Points domain model (`points.py`)

- A message is a scoring candidate only if it contains the full mention `@隐蔽之裤#566925`
  (`MENTION_RE`) and is a valid text message (`local_type in (1,2)`, `is_valid=1`).
- Two templates: `积分叠加日模板` (weekend overlay — two players per line, raw score 1–8 maps to rank
  8–1, and the pair's raw scores are *summed* into both players' points) and `八排内战车队`
  (weekday — first through eighth place score 8–1 directly, no pairing).
- A record must yield exactly 8 entries with distinct identities and ranks 1–8, or it is rejected
  with a `ParseError` reason that surfaces in the "rejected" output.
- Identity resolution is `MemberIndex.resolve`. Only `room_id_exact`, `room_nickname_exact`, and
  `confirmed_alias` count as `is_confirmed` (i.e. scored in strict mode). Everything else
  (`contact_name_exact`, `unique_contains`, `unique_reverse_contains`, `unique_subsequence`,
  `fuzzy`) carries a confidence < 1.0 and lands in "pending" unless `--trust` is passed, which
  accepts confidence ≥ 0.75. Ties within 0.03 collapse to `ambiguous` (unmatched).
- `enhance_records_with_context` raises confidence using surrounding chat: captain-template sender,
  incremental score-fill sender, name introducer, and relay (接龙) roster. Context is read from a
  window starting 2 hours before the requested period.
- Identity is keyed on the **BattleTag** (`name#digits`, `extract_battle_id`), not the raw WeChat
  nickname; points, ranks, and member counts all aggregate by BattleTag.
- `config/积分别名表.csv` is the persistent alias table, fixed columns `模板中ID,群昵称ID,战网ID`.
  `战网ID` is mandatory; one of the other two may be blank. `wechat-stats points` writes back into
  this file when it can auto-fill a room-nickname ID, and `wechat-stats confirm` appends manual
  confirmations. (`config/points_aliases.toml` is a leftover stub of the older format.)
- Cars are ordered and numbered by `car_timestamp` — the relay's 8-player completion moment when
  available, else the first score message of that car — and labelled `车NN_MM-DD_HH-mm`.
- Same participant set re-submitted within `--duplicate-window` (default 600s) keeps only the last.

## Commands

Docker (Linux containers; QR login must be done by a human at `https://localhost:3101`):

```bash
git submodule update --init --recursive
docker compose up -d
docker compose up -d --build   # required after ANY change under plugins/
```

The plugin is pip-installed at image build time — the `./plugins:/plugins:ro` mount does not make
edits take effect. Rebuild, then restart.

Acceptance / MCP client (needs `.env` copied from `.env.example` with real secrets):

```bash
uv run wechat-acceptance status
uv run wechat-acceptance chats --limit 20
uv run wechat-acceptance contacts "群名"
uv run wechat-acceptance receive "群名" --limit 5
uv run wechat-acceptance send "文件传输助手" "text"             # dry run
uv run wechat-acceptance send "文件传输助手" "text" --execute   # actually sends
```

Statistics and points:

```bash
uv run wechat-stats status
uv run wechat-stats summary <room@chatroom> --limit 50
uv run wechat-stats members <room@chatroom> --limit 20
uv run wechat-stats recalls <room@chatroom> --limit 20
uv run wechat-stats points <room@chatroom> --date 2026-08-30 [--trust] [--progress]
uv run wechat-stats points <room@chatroom> --start "... 20:00:00" --end "... 23:00:00"
uv run wechat-stats confirm <room@chatroom> "模板中ID" "准确完整群昵称"
```

Omitting `--date`/`--start`/`--end` analyses the whole history in the database.

Excel export (PowerShell; hardcodes host-specific Node paths in its `param` block):

```powershell
.\scripts\export_points_excel.ps1 [-Room <id>] [-Date 2026-08-30] [-Trust] [-WatchSeconds 30]
```

Tests — the plugin package is not installed in the root venv, so it must be on `PYTHONPATH`:

```bash
PYTHONPATH="plugins/group-stats-plugin/src" uv run --with pytest pytest tests -q
PYTHONPATH="plugins/group-stats-plugin/src" uv run --with pytest pytest \
  tests/test_points.py::PointTemplateTest::test_weekend_overlay_builds_rank_and_pair_points -q
```

Tests are `unittest.TestCase` classes; pytest is only the runner and is not a declared dependency.

## Gotchas

- Target rooms live in **three** places that can drift: `docker/patch_default_config.py` (build-time
  default, one room), the live `data/wechat-ai/config.yaml` (currently two rooms — this is what the
  running container actually reads; the example config is only copied on first start), and the
  `-Room` default in `scripts/export_points_excel.ps1`. Changing the collected rooms means editing
  the runtime config, not just the Dockerfile patch script.
- `fastmcp==2.10.1` / `mcp<2` / `pydantic-settings` are pinned deliberately (see the comments in
  `pyproject.toml`); the stack is not compatible with the MCP SDK 2.x line. `cli.py` silences
  Authlib/deprecation warnings after import specifically to keep its output parseable JSON.
- Both CLIs `reconfigure(encoding="utf-8")` stdout/stderr — the data is Chinese and the host is
  Windows. Keep that in mind when adding new entry points.
- Message IDs are 19-digit; the workbook writes them as `msg-<id>` text so Excel does not coerce
  them to scientific notation.
- `plugins/group-stats-plugin/build/` and `src/*.egg-info/` are stale build artifacts, not sources.
- `.env` and everything under `data/` hold real account credentials and databases; both are
  gitignored and must stay that way.
