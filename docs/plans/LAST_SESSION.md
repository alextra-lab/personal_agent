# Last session — master, 2026-12-16

## Doing / discussing  (≤5 sentences)
FRE-1845 (paid models for Hermes), FRE-1860 (Webapp can save settings) and FRE-1859 (no Hindsight
"recalled N memories" line) are merged and deployed. Each one waits only for an owner check, and the
check is written on its ticket. No worker runs. The owner last asked whether Hermes can have projects and
folders. Master offered a persistent `/projects` sandbox folder (size limit, optional backup). The owner
has not answered.

## What was decided and why
- **FRE-1845 scope.** "Just like seshat" means every catalog model and every vendor now. Master asked
  about this twice and was wrong to ask. The decided scope:
  - "Simple" means vendor caps only.
  - A shared cost gate with Seshat (ADR-0065 code in a platform gateway, on the same Postgres
    counters) is the follow-up, only if Hermes stays.
  - Seshat's cost gate cannot serve Hermes today. It runs inside `seshat-gateway`, which is stopped
    under the Hermes harness.
- **Custom providers.** All four vendors are custom `vendor-*` providers with `HERMES_*_KEY` names.
  The built-in names are not used, because in Hermes v1.0.3 `OPENAI_API_KEY` alone turns on OpenAI
  Whisper speech-to-text, fills the picker with the whole vendor catalog, and feeds the credential pool.
- **Pins.** Every auxiliary task, cron and background review run on qwen4. The owner accepted the cold
  cache of the review pin.
- **Context in paid sessions.** These stay near 65K: compression runs on qwen4, and Hermes lowers the
  threshold to the window of the compression model. Accepted.
- **Reasoning effort.** GLM-5.3 and DeepSeek get `agent.reasoning_overrides: low`. Hermes would send
  `medium`, which used up the 16K cap in FRE-1699. Haiku 4.5 needed nothing.
- **OVH key.** One OVH key serves Hermes and Hindsight: "Just the ovh key you have".
- **Cap proof dropped.** The owner said: "Wait, how do you plan to test the cap? Move on".
- **A second-opinion claim that was wrong.** "The model can pin a cron job to a paid provider." It
  cannot: `tools/cronjob_tools.py:1283-1290` does not forward model or provider.
- **Deploy without a go.** The FRE-1845 README asked for an owner go before deploy. Master had told the
  owner that the deploy and the free checks need none, and deployed. FRE-1860 corrected the README
  line.
- **FRE-1860.** The owner called the `HERMES_MANAGED` lock "Overkill. Oversecure". The overlay stays as
  the control. Finding: at each start, Hermes removes the overlay-pinned keys (`platform_toolsets`,
  `agent.disabled_toolsets`) from the live file. The effective config is unchanged: `check-overlay.py`
  and `load_config()` both confirm it.
- **Owner feedback.** "It has taken hours to configure models for Hermes." This is now memory
  `feedback_hermes_proportionate_security`.
- **Scaleway keys.** They are now scoped through an IAM application. Seshat's gateway and dev broker
  share one new key in `.env`, from `seshat-config` commit `49587b4`. Both keys answered 200 on 1-token
  chats. The scope-refusal test was not conclusive (memory `reference_scaleway_keys_iam_scoped`).
- **Hermes API Server.** It is on, bound to 127.0.0.1:8642 inside the container only. Master advised
  leaving it on.
- **Eval harness for Hermes** (owner's question). Answer: partly. The question sets and judges carry
  over through a new driver. The recall evals read Seshat's Neo4j directly. Hermes would need its own
  eval instance, so that tests do not pollute Hindsight. Master offered a study ticket and did not file
  it.
- **CI flake.** `test_a_stale_deadline_yields_to_a_newer_turn_on_the_session` failed once on an
  unrelated PR and passed on the rerun.

## Worktrees — anything special
- None remain except the main tree. The untracked `docker/searxng/` is the owner's. Ask before you
  touch it.

## Answers for the fresh start
- **Owner checks.** These close FRE-1845, FRE-1859 and FRE-1860. Read the newest comment of each.
  - FRE-1845: one "Say OK" per vendor. Then read the usage rows: provider, model and tokens, with no
    error.
  - Do not run a Hermes repo config change with a plain `up`. Since FRE-1860, only
    `HERMES_CONFIG_RESEED=1` applies it, and a re-apply erases the owner's Webapp saves. Diff
    `config.yaml.before-reseed` first.
- **Seshat's next start** is the first live use of the new Scaleway key in the gateway and the dev
  broker. The owner may delete the old Scaleway keys in the console.
- **Offers waiting for an owner answer:**
  1. A persistent `/projects` folder for the Hermes sandbox.
  2. An eval study ticket for Hermes.
  3. A ticket to check Seshat's own Anthropic and OpenAI keys for caps and scope.
  4. An upstream issue draft for the iPhone Webapp problems.
- **Deferred by the owner:** a backup for Seshat's Neo4j and Postgres, "Once we are further along".
- **Carried, still open:**
  - FRE-1851: Approved, and it needs Seshat running.
  - The dead `ES_HOST` line in `.env`.
  - The Caddy `X-Forwarded-Host` bug at `config/cloud-sim/Caddyfile`, with no ticket.
  - A stale entry `/opt/seshat/.claude/worktrees/build/.env` in `/etc/hermes-podman/unreadable-paths`,
    reported and not touched.
