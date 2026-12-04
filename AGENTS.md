<!-- Published from the memory in Ponistra; written again on every change, so never edited here. Change it with the `memory_write` tool. -->

## Rules

The whole text of a rule in brackets: the `memory_read` tool.

### Working rules

- Keep Downloads a mechanism (`search`, `inspect`, `grab`, `jobs`, `cancel`): a job ends at its landing path, and scoring, choosing, the acceptance gate, naming and the move out of the landing zone stay in Library. `[opus-downloads/mechanism-only]`

### Further rules

- Give a bundled engine exactly the configuration Downloads declares: provisioning reconciles (creates the declared folders, removes the rest) and verifies by reading back; an adopted engine is touched only where Downloads made something. `[opus-downloads/bundled-config-declared]`
- Run every engine as the application's UID (`OPUS_APP_UID`, 1000), never root; an import failing with "Permission denied" over `/downloads/...` means an engine wrote as another user. `[opus-downloads/engine-uid]`
- Fail every in-process run still active at startup (`runner.recover()`) and never resume one; an in-process engine reports progress regularly, and cancel waits for the task to end before removing its folder. `[opus-downloads/in-process-runs]`
- Give a bundled engine no host port and no login of its own: it is reached only through Downloads, and an engine that publishes a port must keep its door. `[opus-downloads/no-engine-door]`
- Keep what Downloads generates or learns for a bundled engine under `<engine>_bundled_<key>`, apart from an adopted instance's settings, and give any other per-instance setting the same split. `[opus-downloads/per-instance-credentials]`
- Make saving a setting apply it: `PUT /api/settings` brings up every bundled engine whose definition changed, and nothing shows a "restart to apply" label. `[opus-downloads/saving-applies]`
- After a round of parallel chats run `./check.sh` from the repo root. `[opus-downloads/tests-after-consolidation]`
