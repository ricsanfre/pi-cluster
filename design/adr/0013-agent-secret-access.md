# ADR 0013: Agent Access to Kubernetes Secret Values

Date: 2026-12-13

## Status

Proposed

## Context

### Problem

The SRE agent runs shell commands as the operator, on the host, with the k3s admin kubeconfig (client
certificate in `system:masters`) and therefore can read every Secret in the cluster. Tool results are
part of the conversation: they are persisted under `~/.local/share/opencode/` and re-sent to the model
provider on every subsequent turn. A Secret value in one tool result is not a single disclosure, it is
repeated transmission for the rest of the session.

Reading a Secret is also the documented way to do routine work. `runbooks/components/elastic-logging.md`
and `docs/_docs/elasticsearch.md` both teach
`kubectl -n elastic get secret efk-es-elastic-user -o jsonpath='{.data.elastic}' | base64 --decode`,
because a task legitimately needs the Elasticsearch password inside a `curl` command.

### Requirements

- A command may *use* a Secret value: the value must reach the child process.
- The value must not be printed into the session context, by accident or by instruction.
- Discovery must stay frictionless: contexts, Secret names and key names are metadata, not secrets.
- No new credential store, no new daemon, no cluster change for this decision.
- Reviewable like code: one small file, versioned, with its own tests.

### Evidence from the rejected shape

The first shape considered for this mechanism was a shell wrapper with a blocklist of "forbidden
binaries" and a post-hoc output scrubber. Running it end to end against a stubbed `kubectl` reproduced
four failures:

| Failure | Cause |
| --- | --- |
| `export: 'PG-PASSWORD=FAKE-SECRET-abc123': not a valid identifier` — raw value on stderr | `eval "$EVAL_EXPORTS"` echoes the assignment when the environment variable name is invalid; the error is emitted outside the scrub pipeline |
| A printed multi-line value (TLS key, kubeconfig) passed through untouched | the scrubber replaced per line, and no single line equals the whole value |
| Hex, 6-character prefix and `base64(user:pass)` passed through | exact-substring matching only |
| `command env` bypassed the "forbidden binary" list | the blocklist inspected `basename "$1"`, which can be a shell builtin, and omitted `python3`, `awk`, `jq`, `cat`, `curl` |

A Vault variant of the same wrapper had a Python syntax error in its extraction step and never ran, so
the Vault path remains a separate decision rather than part of this one.

## Decision

Use a single stdlib Python helper, `scripts/k8s-secret.py`, as the only component that reads Secret
data:

- **Commands.** `contexts`, `list <context> <namespace> [secret]`, `run <context> <namespace>
  <secret> <KEY=ENV>... -- <command>`, `selftest`.
- **No shell, no `eval`.** Values are passed through `subprocess.Popen(env=...)`; the value never
  appears in an argument vector.
- **Minimal child environment.** `PATH`, `HOME`, `TERM`, `LANG`, `TMPDIR`, `USER`, `LOGNAME`, `LC_*`
  and explicit `--pass-env` names only, so unrelated credentials (`VAULT_TOKEN`, cloud keys) are not
  reachable by a command that dumps its environment.
- **Output suppressed by default.** `--output=none` returns exit code, duration and byte count. The
  command's output is discarded before it can reach the model.
- **`--output=redacted` is opt-in and fail-closed.** Whole-buffer replacement of every derived form of
  the mapped values (raw, base64, hex, URL, JSON-escaped, literal `\n`), pattern redaction for
  material the registry cannot know (PEM blocks, JWTs, Vault and bearer tokens, `user:pass@`,
  `password=`/`token=` assignments, high-entropy runs), then a verification pass. If a derived form
  survives, the entire output is dropped. Values shorter than eight characters are refused in this
  mode rather than half-redacted.
- **Fixed context allowlist** (`picluster-prod`, `k3d-picluster`) compiled into the reviewed script;
  no implicit current context.
- **Audit without contents.** One JSON line per invocation at
  `~/.local/state/pi-cluster/secret-audit.jsonl` (0600): context, namespace, Secret name, key names,
  environment variable names, command basename, exit code, bytes suppressed. Never a value.
- **Permission backstops** in `.opencode/agents/sre.md`: deny `kubectl get secret`, `kubectl describe
  secret`, `kubectl exec`, `kubectl cp`, `helm get values`, plus `read` on `**/*.tfstate` and
  `**/*.tfvars`; allow the helper last so it wins the ordered evaluation. These are backstops, not
  the boundary.
- **Procedure.** `.opencode/skills/k8s-secrets/SKILL.md`, the secrets section of `AGENTS.md`, and the
  Secrets section of `docs/_docs/opencode-agents.md`.
- **Test.** `make check-secret-harness` (compile plus `selftest`), wired into CI. The target runs the
  selftest with an isolated `XDG_STATE_HOME`, so the fabricated records it produces never reach the
  operator's audit log.

### Out of scope

- Vault values. The runner already holds `~/.secrets/vault.env`; a Vault equivalent needs its own
  decision, including `VAULT_CACERT` handling for the private CA.
- Redaction at the tool boundary (an OpenCode plugin wrapping every tool result), which is the only
  uniform way to cover `kubectl logs`, `flux logs`, `kubectl kustomize`/`flux build`, `helm template`
  and file reads.
- A split identity: an agent kubeconfig without `get secrets` plus a helper-owned credential. This is
  the only change that makes "the helper is the only path" a property of the cluster rather than of
  the agent configuration.

## Options Considered

### Option 1: Bash wrapper with blocklist and scrub — rejected

- **Pros:** no Python; the interface is a shell script.
- **Cons:** the evidence above. Four trust boundaries between the value and the emitter, three of them
  string-based; `eval` is required to build a child environment and its error path prints the value;
  the blocklist is not a control; the pipe-based scrubber costs the TTY that the repository's
  `docker exec -it` runner requires.

### Option 2: `--output=redacted` as the default — rejected

- **Pros:** more convenient; the agent sees command results without an extra flag.
- **Cons:** redaction is best-effort by construction. It cannot recognise an arbitrary substring of a
  value, a re-encoded form it does not derive, or a value from a Secret it has never read. Defaulting
  to it would make the guarantee "usually". Suppression is the only default that is absolute.

### Option 3: RBAC only (agent identity cannot read Secrets; the operator runs canned commands)

- **Pros:** enforced by the API server, not by configuration; immune to rewording.
- **Cons:** every credential-using command becomes a hand-off, which defeats the purpose of an agent
  that is allowed to use values. Also does not help where the value is legitimately needed by a
  command the agent composes. Kept as future hardening.

### Option 4: Single Python helper with suppression by default (selected)

- **Pros:** one output path; no shell parsing; `Popen(env=...)`; unit-testable without a cluster;
  the safe behaviour is the default; the audit log makes misses detectable.
- **Cons:** another script in `scripts/`; the agent must remember `--output=redacted` when it needs to
  read a result; protection still depends on the agent not reimplementing the read inline.

## Consequences

### Positive

- A value cannot reach the provider through the sanctioned path: there is no code path that writes a
  value to stdout in the default mode.
- Discovery stays free: `list` never requests Secret data at all.
- The failure modes of the rejected shell wrapper are covered by executable tests, not prose.
- Values-free audit records make a redaction miss and an unexpected access pattern visible after the
  fact.

### Negative

- `--output=none` means the agent often sees only an exit code; tasks that need to read a result must
  opt in and accept redaction noise.
- One more file to maintain, and its behaviour (patterns, minimum length) needs review when
  requirements change.
- The permission denials are pattern-based and can be spelled around; the helper's suppression is the
  control, not the denials.
- Removing the `eval`-based approach means `KEY=ENV` validation errors surface as policy errors rather
  than shell errors — intentional, but a different UX from the rejected wrapper.

### Neutral

- Nothing here changes cluster state; the helper reads through the existing kubeconfig.
- The helper is denied to `edit` in the agent configuration and is reviewed like any other script.
- Vault procedures are untouched and still documented as operator commands.

## Residual risks

- In `--output=redacted` mode a *substring* of a value (first four characters, a slice) is not
  detectable. This is why the default is `--output=none`.
- The agent can still write its own `kubectl get secret` inline; only the split identity in
  "Out of scope" closes that.
- `kubectl logs`, `flux logs`, `kubectl kustomize`/`flux build` and `helm template` can carry values
  the registry has never seen. Two tracked Secrets carry `stringData: roles.yml`, so a render prints
  them; a CI check for inline Secret data is worth adding with the tool-boundary work.
- `terraform/*/terraform.tfstate` remains on disk with plaintext generated passwords (mode 0644). The
  `read` denial covers the read tool, not the shell; migrating state to the RustFS S3 backend is the
  structural fix and is tracked separately.

## Revisit triggers

- The OpenCode plugin API is confirmed to allow post-processing every tool result (then close the log,
  render and file-read paths uniformly).
- A second consumer needs Vault values (then extend the helper, not a second wrapper).
- The agent identity is split from the helper identity (then the "only path" claim becomes
  cluster-enforced).

## References

- [`scripts/k8s-secret.py`](../../scripts/k8s-secret.py)
- [`.opencode/skills/k8s-secrets/SKILL.md`](../../.opencode/skills/k8s-secrets/SKILL.md)
- [`.opencode/agents/sre.md`](../../.opencode/agents/sre.md)
- [`AGENTS.md`](../../AGENTS.md)
- [OpenCode AI Agents](https://picluster.ricsanfre.com/docs/opencode-agents/)
- [ADR 0012](0012-opencode-sre-agent.md) — the agent and permission model this extends
