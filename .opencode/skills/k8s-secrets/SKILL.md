---
name: Kubernetes Secrets
description: Use when a task needs the value of a Kubernetes Secret to run a command — discovery of contexts, Secret names and key names, and injecting values into a single command — without ever printing a value into the session context.
---

# Using Kubernetes Secret values safely

Direct `kubectl get secret`, `kubectl describe secret`, `kubectl exec`, `kubectl cp` and
`helm get values` are denied by the agent permission set, and the values must not reach the session
context. The only sanctioned path is `scripts/k8s-secret.py`, which reads the Secret, injects the
mapped keys into one child process, and discards the output unless you explicitly ask for a redacted
stream.

Design and threat model: `design/adr/0013-agent-secret-access.md`.

## 1. Discover (metadata only)

```bash
./scripts/k8s-secret.py contexts                        # allowlisted contexts
./scripts/k8s-secret.py list picluster-prod elastic     # Secret names and types
./scripts/k8s-secret.py list picluster-prod elastic efk-es-elastic-user   # key names
```

Contexts are hardcoded in the helper (`picluster-prod`, `k3d-picluster`). There is no implicit
"current context": always pass one.

## 2. Run a command with the value injected

```bash
./scripts/k8s-secret.py run <context> <namespace> <secret> <KEY>=<ENV> -- <command> [args...]
```

The Key is the key inside the Secret; `ENV` is the environment variable the command expects. The
value never appears in the command line, so it never appears in the transcript.

```bash
./scripts/k8s-secret.py run picluster-prod elastic efk-es-elastic-user \
  elastic=ES_PW -- curl -s -u "elastic:$ES_PW" https://elasticsearch.homelab.ricsanfre.com/_cluster/health
```

## 3. Choose an output policy deliberately

| Flag | Behaviour | Use when |
| --- | --- | --- |
| `--output=none` (default) | Output discarded; only `exit`, duration and bytes suppressed are returned | The command's result is its side effect: `helm upgrade`, `tofu apply`, `kubectl apply`, `psql -c`, `curl -X POST` |
| `--output=redacted` | Output forwarded after whole-buffer redaction and a fail-closed verification pass | You need to read the result: `psql -c '\dt'`, a health JSON, a listing |

`--output=redacted` refuses Secrets whose mapped values are shorter than 8 characters, and drops the
entire output if verification finds a surviving value. It cannot recognise an arbitrary *substring* of
a value, so keep the default unless the output is needed.

Other flags: `--timeout=SECONDS` (default 300, kills the process group), `--pass-env=NAME` (inherit
one more caller variable; the child otherwise gets a minimal environment).

## Rules

- Never reimplement the read with `python3 -c`, `kubectl ... -o jsonpath`, `base64 -d` or any other
  inline trick. If the helper refuses, stop and ask the operator.
- Never copy a value into a file, a commit, a PR body, an issue, a comment, a runbook edit or the
  chat — including as a "verification" step.
- Never widen the output policy to inspect a value; `--output=redacted` is for command results, not
  for reading credentials.
- If `kubectl failed: Forbidden` appears, the credential is not the problem — report it and stop.
- Every invocation appends a values-free record (context, namespace, Secret name, key names, exit
  code) to `~/.local/state/pi-cluster/secret-audit.jsonl`.
