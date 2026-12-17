# AGENTS.md

Rules for any AI agent working in this repo. This is a discord.py 2.x bot named "bore" (`AutoShardedBot`, asyncpg, prefix `,`) that clones bleed. Follow these rules on every task.

## 1. Read before you write

1. Read the code that already exists before writing anything. Do not work from memory or assumptions about discord.py.
2. Always read these first:
   - `base/context.py` (`Context`, `approve`, `warn`, `deny`, `paginate`, `Confirmation`)
   - `base/bore.py` (loader, error handler, caches, `verify_alias_collisions`)
   - `base/managers/` (`predicates.py`, `types.py`, `EmbedBuilder.py`, `paginator.py`, `command.py`)
   - `base/config.py` (`EMOJIS`, `COLORS`)
3. Then read one existing cog close to what you are building (for example `cogs/information` for simple commands, `cogs/engagement` for a multi-file cog with a schema and listeners) and copy its patterns.
4. Before adding any helper, grep the repo. If a converter, parser, paginator, duration parser or check already exists, reuse it. Known ones: `engagement/utils.parse_duration`, `EmbedBuilder` (the `$v` embed-code parser), `Snipe` deques, `Antinuke._check_admin`.
5. Never edit a file you have not read in full.

## 2. Read your own code after writing it

After every change, stop and review it as if someone else wrote it:

1. Re-read the full diff line by line. Fix anything unclear, unused or wrong.
2. Check every name you used exists: imports, attributes, helper functions, table and column names (check `base/schema/schema.sql`).
3. Run `python -m py_compile` on each changed file. Run the repo's linter if there is one.
4. Check for startup breakers: duplicate command names or aliases (the bot raises on these at boot), a missing `setup()`, a helper module that gets loaded as an extension.
5. Trace each command by hand with a bad input, a missing permission, a missing member, and a user who left the guild.
6. Grep your changed files for `—` and for unbolded action text (section 3).
7. Do not report a task done until all of the above pass. If you could not run something, say so.

## 3. Response style (all `ctx.*` replies)

`ctx.approve`, `ctx.warn` and `ctx.deny` already add the emoji and the author mention. **Never** add either yourself. Write only the message.

- **Bold the action and the thing acted on.** Bold the key word a reader scans for.
- **No em dashes (`—`) anywhere.** Not in replies, embeds, comments, docstrings or docs. Use a comma, colon, period or parentheses. Write ranges with a hyphen (`1-50`).
- Short, plain sentences. End with a period. Wrap user input, commands and IDs in backticks.
- Use the context method that matches the outcome: `approve` for success, `warn` for bad input or invalid state, `deny` for a hard refusal. Match what nearby commands do.

Good:

```python
await ctx.warn(f"{user} doesn't have a **server banner** set.")
await ctx.approve(f"{member.mention} has been **banned**.")
await ctx.approve(f"Level **{level}** now awards {role.mention}.")
await ctx.warn("That role is **managed** or above my top role.")
await ctx.warn(f"No results found for `{query}`.")
```

Bad:

```python
await ctx.warn(f"{ctx.author.mention}: {user} doesn't have a server banner set.")   # extra mention, nothing bolded
await ctx.approve(f"{member.mention} was banned — reason saved")                    # em dash, no bold, no period
await ctx.deny("Error!")                                                            # vague, no bold
```

Existing code still has some `—` and unbolded text. Do not mass rewrite files you were not asked to touch, but fix any line you edit.

## 4. No bloat

- Write the smallest code that fully does the job. If a line does not earn its place, delete it.
- No dead code, no commented-out code, no unused imports or variables, no placeholder or TODO stubs.
- No speculative features, config options, abstractions or helper classes "for later".
- No wrapper functions that only call one other function. No try/except that only hides an error. Catch specific exceptions (`Forbidden`, `NotFound`, `HTTPException`) and handle them for real.
- No docstring or comment that restates the code. Comment only the non-obvious why. One short line is enough.
- Prefer one clear query over several. Prefer existing caches on `bot` over new ones.
- Do not add new dependencies without asking. Do not refactor, rename or reformat code unrelated to the task.
- If you can solve it by editing 10 lines, do not write 100.

## 5. Repo conventions

- **Cogs:** subclass `CogMeta` (`base/managers/types.py`). Each cog folder has an `__init__.py` with `async def setup(bot)`. The loader skips a module named after its folder, so the `__init__.py` is the entry point. Helper modules must not define `setup`.
- **Mixins:** shared command groups are mixed into one cog (see `Integration(RobloxService, CogMeta)`). Do not define `cog_load`, `cog_unload` or `__init__` in a mixin.
- **Commands:** always set `name`, `aliases` and `description` (the `/commands` route in `main.py` reads them). Name the function parameters after the spec argument names, because the help syntax is built from the signature. Add `example=` when useful.
- **Permissions:** use `base.managers.predicates.has_permissions`, not discord.py's, so fake permissions work. Use `guild_owner_only()` for server-owner commands.
- **Types:** annotate `ctx: Context` (from `base.context`) and `bot: Bot`.
- **Database:** use `bot.pool` with parameterized queries (`$1`, `$2`). Never format SQL with f-strings. `base/schema/schema.sql` runs at boot. Cog-level tables use `CREATE TABLE IF NOT EXISTS` in `cog_load`. Every row is keyed by `guild_id`.
- **Lifecycle:** cancel every task and remove every listener you add in `cog_unload`. Reloading a cog must not leave duplicates.
- **Moderation actions:** check hierarchy (target is not the owner, not the invoker, not above the invoker or the bot) and handle `Forbidden`, `NotFound`, `HTTPException`. Never let user text ping `@everyone` or roles.
- **Embeds:** use `COLORS` and `EMOJIS` from `base/config.py`, not raw values. Use `ctx.paginate` for lists.

## 6. Secrets

`base/config.py` holds credentials. Treat them as radioactive.

- Never print, log, echo, copy or commit the token, DB URL, API keys or Lavalink password. Never paste them into a reply, comment, test or doc.
- Do not add new secrets to source files. Read new ones from environment variables.
- If a task needs the config values, import `CLIENT` or `CONFIG`. Do not inline them.

## 7. Scope and reporting

- Do only what was asked. If something outside the task is broken, mention it at the end. Do not fix it unprompted.
- If a requirement is ambiguous, pick the option that matches existing behavior and state the assumption.
- Final report must be short: files changed, commands added or changed, assumptions, and anything you could not verify. No long recap of the code.
