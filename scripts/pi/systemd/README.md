# Awake-and-awaiting boot unit (Embodi, Pi)

Source of truth: Crosstalk `papers/2026-10-07-madwizard-awake-and-awaiting-workshop-brief.md`
(builds on `papers/2026-10-06-madwizard-awake-and-awaiting-lattice-s6-lock.md`).

**Shipped, not installed.** These files ride along with `git pull`. Pulling does
**not** copy, enable or start anything; nothing in this repo runs
`systemctl enable`. Workshop green ≠ installed ≠ witnessed.

| File | Role |
|------|------|
| `embodi-awake.service` | Body oneshot: I2C node presence (bounded wait) → configured services → one `boot_health` line. `Restart=no`. No network-online dependency. |
| `embodi-awake-ping.service` | Separate later oneshot. Off by default. Writes its own `boot_ping` line; never stops/restarts/edits the body unit. |
| `awake.env.example` | Optional overrides → `/etc/embodi/awake.env`. |
| `../embodi_awake.py` | The script (stdlib only; `boot` / `ping`). |

Fixtures: `EmbodI/ReflexKernel/tests/test_awake_and_awaiting.py` (14 cases from brief §6; fakes only).

## Trail

- Default: `/var/lib/embodi/awake/boot_trail.jsonl` (systemd `StateDirectory=embodi/awake`).
- Configure: `EMBODI_AWAKE_TRAIL` in `/etc/embodi/awake.env`, or `--trail PATH` on the script.
- Append-only JSON Lines, one `boot_health` per boot (plus one `boot_ping` when the ping is on).
- Must be outside the git working tree: a trail path inside the repo is refused (`fail:write_note`).

`boot_health` fields, in order: `kind, lane, state, boot_utc, boot_ct, uptime_s, head, saddle, hi,
feel_tap, binds, i2c_nodes, ack, probe, unit_result`. `head` is local `HEAD`, read from `.git` files
(no git command, no fetch). `boot_ct` is computed from UTC with US Central rules and labelled
(`CDT`/`CST`); the host's local zone is never consulted.

## Fail-and-stop

| `unit_result` | When | Then |
|---------------|------|------|
| `ok` | node present, services started, note written | exit 0, `state=awake-awaiting` |
| `fail:i2c_node` | node still missing after the bounded wait | note + exit 1; `ack` stays `unprobed` |
| `fail:service:<name>` | a listed service fails to start, or is Saddle/HI/feel tap | stop services this boot started, note, exit 1 |
| `fail:write_note` | trail cannot be appended | stop services this boot started, journal line, exit 1 |

Not a fail: clock skew, ping failure. No retry, no watchdog, no self-heal.

## Install (Tender, only on Bob's word, after the pin is pulled)

Not done by any script here. For reference only:

```bash
sudo install -m 0644 scripts/pi/systemd/embodi-awake.service /etc/systemd/system/
sudo systemctl daemon-reload
# Enable is a separate, named step on Bob's word:
#   sudo systemctl enable embodi-awake.service
```

Off switch: `sudo systemctl disable --now embodi-awake.service` → next boot is `BODY_STACK_OFF`.
Re-enable is Human only.
