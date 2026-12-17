# Engagement

Giveaways and leveling for Bore. Three cogs share one package:

| Cog | Group | Purpose |
| --- | --- | --- |
| `Engagement` | — | schema bootstrap, shared member level lookups, guild cleanup |
| `Giveaway` | `giveaways` | timed giveaways, entry requirements, winner roles, rerolls |
| `Leveling` | `levels` | chat XP, rank cards, leaderboards, role rewards, level-up messages |

Commands are prefix-only (the bot's prefix is `,`) and use the bot's own
`Context` helpers, `has_permissions` checks and embed styling.

## Loading

The package is loaded like any other extension. `__init__.py` registers the
parent first (so the schema exists), then the two feature cogs:

```python
await bot.load_extension("cogs.engagement")
```

The live tables are created by `base/schema/schema.sql` before extensions load.
`cogs/engagement/schema.sql` mirrors that shape and is idempotent, so running it
again from `Engagement.cog_load` is a no-op.

## Giveaways

### Commands

| Command | Aliases | Permission | Description |
| --- | --- | --- | --- |
| `giveaways` | `giveaway`, `gw` | — | Guided setup: pick a channel, fill in the modal |
| `giveaways start <channel> <duration> <winners> <prize>` | `giveaways s` | Manage Channels | Start a giveaway |
| `giveaways end <message>` | — | Manage Channels or host | End early and draw winners |
| `giveaways reroll <message> <winners>` | — | Manage Channels or host | Draw new winners after ending |
| `giveaways cancel <message>` | `giveaways delete` | Manage Channels | Cancel without drawing |
| `giveaways list` | — | — | List active giveaways |

`<message>` accepts a Discord message link or a bare message id.

### Editing

`giveaways edit <subcommand> <message> …` (Manage Channels unless noted):

| Subcommand | Aliases | Argument |
| --- | --- | --- |
| `color` | — | `#rrggbb` or `reset` |
| `prize` | `name`, `rename`, `title` | new prize text (1–200 chars) |
| `description` | `desc` | new description (≤1,500 chars) |
| `winners` | — | 1–50 |
| `duration` | — | duration (`2h 30m`) or absolute UTC date |
| `host` | `hosts` | mentioned members (empty clears) |
| `image` | — | image URL, attachment, or empty to clear |
| `thumbnail` | — | image URL, attachment, or empty to clear |
| `roles` | — | roles awarded to winners (Manage Roles) |
| `requiredroles` | — | **any-of** entry roles |
| `minlevel` / `maxlevel` | — | level bounds (`0` clears) |
| `age` | `accountage` | minimum account age in days (`0` clears) |
| `stay` | `minimumstay` | minimum days in the server (`0` clears) |

Uploaded images are re-uploaded onto the giveaway message and the resulting CDN
URL is stored in `image_url` / `thumbnail_url`; no binary data is kept in the
database.

### Behaviour

- **Persistence.** Rows live in `giveaways` / `giveaway_entries`. The Enter
  button is a persistent view (`bore:engagement:enter`) registered in
  `cog_load`, so entries keep working across restarts.
- **Scheduling.** A single worker sleeps until the nearest `ends_at`; it never
  polls the whole table. Due giveaways are claimed with
  `UPDATE … SET status='ended' WHERE status='active' RETURNING *`, so a
  giveaway can only end once even if the scheduler and `giveaways end` race.
- **Entries.** Clicking Enter toggles entry. Live entry counts are refreshed on
  the message at most once every 10 seconds.
- **Requirements.** Required roles are any-of; level requirements use
  `level_users`; account-age/stay are computed at entry time and re-checked
  when winners are drawn. Entrants who left the server or no longer qualify are
  excluded from the draw.
- **Winners.** Winners are sampled with `secrets.SystemRandom`. Rerolls prefer
  members who have not already won. Award roles are re-verified against the
  bot's role hierarchy at award time and skipped if they cannot be granted.
- **Cleanup.** Deleting a giveaway message, deleting its channel, deleting a
  referenced role or removing the bot from the guild updates/cancels the
  affected rows.
- **Mentions.** Winner announcements set `allowed_mentions` explicitly, so a
  prize name can never ping `@everyone` or roles.

## Leveling

### Commands

| Command | Aliases | Permission | Description |
| --- | --- | --- | --- |
| `levels [member]` | `level`, `rank`, `ranks` | — | Rank card with progress bar |
| `levels leaderboard` | `levels top`, `levels lb` | — | Paginated XP leaderboard |
| `levels leaderboard rename <title>` | `levels leaderboard name` | Manage Server | Rename the leaderboard |
| `levels roles` | `levels rewards` | — | List role rewards |
| `levels add <level> <role>` | — | Manage Server + Manage Roles | Add a reward |
| `levels remove <level>` | — | Manage Server + Manage Roles | Remove a reward |
| `levels update <level> <role>` | — | Manage Server + Manage Roles | Change a reward |
| `levels message` | — | — | Show the level-up message |
| `levels message view` | — | — | Show the level-up message |
| `levels message set <script>` | — | Manage Server | Set a message (plain or embed code) |
| `levels message reset` | — | Manage Server | Restore the default |
| `levels messages` | — | — | Show the level-up message settings |
| `levels unlock` | `levels enable` | Manage Server | Enable XP |
| `levels lock` | `levels disable` | Manage Server | Disable XP |
| `levels config` | `levels settings` | — | Show current settings |
| `levels sync [member]` | — | Manage Server + Manage Roles | Re-apply role rewards |
| `levels stackroles [on/off]` | — | Manage Server | Toggle keeping lower rewards |
| `levels messagemode [mode]` | `levels mode` | Manage Server | `channel`, `context`, `pm`, `none` |
| `levels setrate <rate>` | — | Manage Server | XP multiplier (0.1–10) |
| `levels ignore [target]` | — | Manage Server | Toggle/list ignored channels, roles, members |
| `levels ignore add <target>` | — | Manage Server | Ignore a target |
| `levels ignore remove <target>` | — | Manage Server | Stop ignoring a target |
| `levels ignore list` | — | Manage Server | List ignored targets |
| `levels list` | `levels ignored` | Manage Server | List ignored targets |
| `levels reset [member]` | — | Manage Server | Confirm and reset XP (member or server) |
| `levels cleanup` | — | Manage Server | Confirm and delete data for departed members |
| `setxp <member> <amount>` | — | Manage Server | Set total XP |
| `removexp <member> <amount>` | — | Manage Server | Subtract XP |
| `setlevel <member> <level>` | — | Manage Server | Set level (sets matching total XP) |

### Behaviour

- **Opt-in.** `level_settings.enabled` defaults to `FALSE` in the live schema;
  a server must run `levels unlock` before XP is awarded.
- **XP awards.** 15–25 XP per eligible message, multiplied by `xp_rate`,
  rounded and floored at 1. Each member has a 60-second per-guild cooldown.
  Bot messages, commands, ignored channels/roles/members and disabled guilds
  earn nothing.
- **Atomic writes.** The cooldown is claimed in memory *before* any await, and
  the XP update uses `SELECT … FOR UPDATE` plus one upsert inside a
  transaction, so concurrent messages cannot lose XP or create duplicate rows.
- **Curve.** `xp_for_level(n) = 5n² + 50n + 100` is the XP needed to go from
  level `n` to `n+1`; stored `xp` is the cumulative total.
- **Role rewards.** Rewards at or below the new level are applied. With
  `stackroles` on, all earned rewards are kept; with it off, only the highest
  is kept and lower reward roles are removed. Managed roles, `@everyone` and
  roles above the bot's top role are never granted.
- **Level-up messages.** The template supports `{user.mention}`, `{user.name}`,
  `{user.avatar}`, `{guild.name}`, `{level}` and `{xp}`. If the template is an
  embed script (`{embed} … $v …`), it is rendered through the bot's
  `EmbedBuilder`. Delivery honours `messagemode` and
  `level_notify_optout`.
- **Cleanup.** Deleting a role removes its reward. `levels cleanup` removes
  rows for members who left, `levels reset` erases XP, and leaving a guild
  purges every Engagement row for that guild.

## Database

Live schema (`base/schema/schema.sql`) owns:

- `giveaways` — `status` (`active`/`ended`/`cancelled`), `winners`,
  `winner_ids`, `host_ids`, `ends_at`, `ended_at`, `message_id` (NOT NULL,
  unique), requirement and media columns.
- `giveaway_entries` — `(giveaway_id, user_id)` primary key.
- `level_settings` — `enabled`, `stack_roles`, `message_mode`, `xp_rate`,
  `levelup_message`, `leaderboard_title`.
- `level_users` — cumulative `xp`, cached `level`, `messages`,
  `last_message_at`, indexed by guild and XP.
- `level_roles` — `(guild_id, level)` primary key.
- `level_ignored` — `(guild_id, target_id)` with `target_type`.
- `level_notify_optout` — row presence means "do not send level-up messages".

The package schema mirrors this and renames a legacy `level_ignored.kind`
column to `target_type` when it finds one.

## Assumptions and limitations

- Giveaway hosts may use `giveaways end` and `giveaways reroll` on their own
  giveaway without Manage Channels; all other management needs the permission
  advertised on the command.
- Required roles are **any-of**. Account-age and server-stay requirements use
  whole days.
- Giveaway images are limited to 8 MB and are re-uploaded as message
  attachments rather than stored in Postgres.
- A giveaway is capped at 50 winners and 25 active giveaways per guild, and may
  run between 10 seconds and 90 days.
- XP cooldowns are in memory, so a bot restart clears the current 60-second
  window. XP itself is never lost.
- `levels cleanup` requires the member list to be fully cached; it refuses to
  run before `guild.chunked` is true to avoid deleting everybody.
- `levels sync` without a member processes at most the top 1,000 XP rows per
  invocation.
- There is no per-user opt-out command in this package; `level_notify_optout`
  is honoured if rows exist.
- The `levels reset` / `levels cleanup` confirmations are invoker-only and
  expire after 30 seconds.
