# worker_launcher vs. caranci/hll_rcon_tool `feat/process-supervisor`

Comparing our `perf/preload-fork-launcher` branch against
`https://github.com/caranci/hll_rcon_tool/tree/feat/process-supervisor`.
Reviewed their core files: `manager.py`, `process.py`, `preload.py`,
`registry.py`, `rpc.py`, `states.py`, `config.py`, `worker/fork_child.py`.

It's a much larger undertaking than ours — a full from-scratch
reimplementation of supervisord itself, not an addition alongside it.

## Scope — full replacement vs. targeted addition

Their `entrypoint.sh` change is:

```
supervisord -c ... || python -m rcon.process_supervisor -c ...
```

Their Python code *is* PID-1's supervisor now, managing every program
(`workers`, `cron`, `scheduler`, everything), via their own INI parser,
state machine (`STARTING`/`RUNNING`/`BACKOFF`/`FATAL`/etc., mirroring
supervisord's own codes), and polling loop (`tick()` every 100ms).

We kept real supervisord in place and added one more program under it.
That has a real consequence: in their design, if their new code has a bug
that crashes the arbiter loop or the RPC bind fails, there's nothing
above it — the whole container's process supervision is gone, whereas in
ours a bug in `worker_launcher` still gets supervised and restarted by
real, battle-tested supervisord, and `workers`/`cron`/`scheduler` keep
running untouched regardless.

That's the design goal behind the PDEATHSIG/fork-retry/RPC-retry
hardening we added — none of that class of protection is visible in
their branch. Their `spawn()` does catch `OSError` into `BACKOFF`, which
is good, but there's no parent-death-signal equivalent for the forked
children, and nothing supervises the arbiter itself.

## The fork/preload mechanism — a real, verified gap

They use stdlib `multiprocessing.get_context("forkserver")` with:

```python
multiprocessing.set_forkserver_preload(["hllrcon", "rcon.maps"])
```

A forkserver process preloads just those two modules, then each managed
program forks from *that*, with its own specific imports (`LogLoop`,
`BlacklistCommandHandler`, `live_stats_loop`, etc.) happening
independently, post-fork, inside `run_program()`.

I checked what our own `rcon.cli` imports at module level — it directly
imports `rcon.blacklist`, `rcon.logs.loop`, `rcon.logs.recorder`,
`rcon.logs.stream`, `rcon.player_stats`, `rcon.automods.automod`,
`rcon.expiring_vips.service`, `rcon.seed_vip.service`,
`rcon.watch_killrate`, `rcon.broadcast`, `rcon.routines`,
`rcon.auto_settings` — i.e., every loop's specific dependency tree. Our
launcher shares *all* of that via copy-on-write because the parent
finishes importing `rcon.cli` in full before the first fork.

Theirs only shares `hllrcon` + `rcon.maps` (which, I confirmed, transitively
pulls in `rcon/__init__.py`'s own eager chain — `rcon.hooks`,
`rcon.settings`, `discord_chat`, etc., so it's not as thin as the two-item
list suggests) — but each program's *own* module (`rcon.blacklist`,
`rcon.logs.loop`, `rcon.player_stats`, ...) is imported separately by each
child, unshared.

**This is a real gap**: a meaningful fraction of the per-process import
cost this whole effort targets isn't actually being saved in their
design, whereas it is in ours.

## Command dispatch — duplication vs. reuse

`registry.py`'s `run_program()` reimplements each loop's dispatch from
scratch (its own try/except, its own `sys.exit()` calls) rather than
reusing `rcon.cli`'s click callbacks. That means their `log_stream`/
`watch_killrate` don't get the `_restart_on_rcon_error` retry wrapping we
added — they just call `stream.run()` directly and die on any RCON
hiccup. It also means two copies of this dispatch logic now exist in
their tree (`rcon/cli.py` for standalone `manage.py` invocation,
`registry.py` for supervised invocation) that can drift apart over time.

Our design deliberately points at `cli.X.callback` specifically to avoid
this — zero duplicated retry/exception-handling logic.

## Where theirs is genuinely better

- **Config compatibility** — their `supervisord.conf` stays in the normal
  one-`[program:X]`-stanza-per-program INI format; no Python-literal
  `ChildSpec` list to hand-maintain. Adding/removing a program is exactly
  as easy as it always was; opting a program into the fork path is a
  one-line addition to `REGISTERED_PROGRAMS`.
- **RPC compatibility** — they expose the exact same
  `supervisor.getAllProcessInfo`/`startProcess`/`stopProcess` XML-RPC
  namespace and state codes that real supervisord does, so
  `rconweb/api/services.py` needs **zero** changes — no dual-client merge
  like ours. (They also didn't add a `RESTART` action, so that gap we
  found and fixed still exists on their side.)
- **Test coverage** — ~1265 lines across 4 pytest files covering the
  state machine, registry, and fork worker main; actual automated tests,
  versus our live-container manual verification.
- They also independently folded `scoreboard` in (confirms it wasn't a
  crazy idea) — but did it by duplicating the engine-init logic inline in
  `registry.py` rather than refactoring `scoreboard.py`, leaving its old
  `__main__` engine-setup code dead. Our refactor (moving it into
  `_init_engine()`, called from `run()`) is the cleaner version of the
  same idea.

## Bottom line

It's an earlier-stage, much higher-risk rewrite (single point of failure,
likely smaller real RSS win than intended) with a couple of genuinely
better operability properties (config/RPC compatibility, test coverage)
that ours doesn't have.

**Possible follow-up**: pull their config-compatibility idea into ours —
teaching `build_default_child_specs()` to read per-program values back out
of `supervisord.conf`'s own `environment=`/`startretries=` lines instead
of hardcoding them in Python — without touching the bigger architectural
risk points.
