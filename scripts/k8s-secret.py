#!/usr/bin/env python3
"""Use Kubernetes Secret values without printing them.

The agent may discover Secret metadata and run a command with Secret values
injected into its environment, but no Secret value -- raw or derived -- is
allowed to appear in a tool result sent to the model provider.

Design and threat model: design/adr/0013-agent-secret-access.md

    scripts/k8s-secret.py contexts
    scripts/k8s-secret.py list  <context> <namespace>
    scripts/k8s-secret.py list  <context> <namespace> <secret>
    scripts/k8s-secret.py run   <context> <namespace> <secret> <KEY=ENV>... \\
                                [--output=none|redacted] [--pass-env=NAME]... \\
                                [--timeout=SECONDS] -- <command> [args...]
    scripts/k8s-secret.py selftest

`--output=none` is the default: the command's output is discarded and only an
exit-code summary is returned. `--output=redacted` forwards output after
whole-buffer redaction and a fail-closed verification pass.

Exit codes: the child's own code for `run`; 2 for usage or policy errors.
"""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

# Contexts the helper may talk to. Deliberately hardcoded: the model must not
# be able to point this at another cluster.
ALLOWED_CONTEXTS = ("k3d-picluster", "picluster-prod")

# Values shorter than this cannot be redacted reliably: replacing a 3-character
# value would shred the output, and the verifier cannot distinguish it from
# ordinary text. Refuse `--output=redacted` for them instead of leaking.
MIN_REDACT_LEN = 8

DEFAULT_TIMEOUT = 300
MAX_OUTPUT_BYTES = 16 * 1024 * 1024

# The child gets a minimal environment, not the caller's. Otherwise unrelated
# credentials (VAULT_TOKEN, AWS_*, ...) would be readable by any command.
BASE_ENV_KEYS = ("PATH", "HOME", "TERM", "LANG", "TMPDIR", "USER", "LOGNAME")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RESERVED_ENV = frozenset(BASE_ENV_KEYS)

AUDIT_LOG = (
    Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state")))
    / "pi-cluster"
    / "secret-audit.jsonl"
)

# Patterns that need no knowledge of the mapped values. They cover the values
# the helper has never seen: tokens in logs, credentials echoed by a client.
PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.S),
     "[REDACTED:private-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),
     "[REDACTED:jwt]"),
    (re.compile(r"\bhvs\.[A-Za-z0-9_-]{10,}"), "[REDACTED:vault-token]"),
    (re.compile(r"(?i)(authorization\s*:\s*(?:basic|bearer)\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://[REDACTED]@"),
    (re.compile(r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)"
                r"(\s*[:=]\s*)\S+"), r"\1\2[REDACTED]"),
)

# Mixed-case, mixed-class base64-ish runs. Catches bearer tokens and encoded
# material the registry cannot know about. Deliberately aggressive: in
# `--output=redacted` mode over-redaction is the correct failure direction.
ENTROPY_RE = re.compile(
    r"\b(?=[A-Za-z0-9+/=_-]{24,}\b)(?=[^\s]*[A-Z])(?=[^\s]*[a-z])(?=[^\s]*\d)"
    r"[A-Za-z0-9+/=_-]{24,}\b"
)


class PolicyError(Exception):
    """A usage or policy violation. The message must never contain a value."""


# --------------------------------------------------------------------------- #
# output redaction
# --------------------------------------------------------------------------- #

def _derived_forms(values):
    """Every encoding of a value that the helper knows how to recognise."""
    forms = set()
    for value in values:
        if not value:
            continue
        forms.add(value)
        raw = value.encode("utf-8", "replace")
        forms.add(base64.b64encode(raw).decode("ascii"))
        forms.add(base64.b64encode(raw).decode("ascii").rstrip("="))
        forms.add(raw.hex())
        forms.add(raw.hex().upper())
        forms.add(urllib.parse.quote(value, safe=""))
        forms.add(json.dumps(value)[1:-1])
        forms.add(value.replace("\n", "\\n"))
    return sorted(forms, key=len, reverse=True)


def _redact(text, forms):
    for form in forms:
        text = text.replace(form, "[REDACTED]")
    for regex, replacement in PATTERNS:
        text = regex.sub(replacement, text)
    text = ENTROPY_RE.sub("[REDACTED:high-entropy]", text)
    return text


def _verify(text, forms):
    """True when no known encoding of a mapped value survived redaction."""
    return not any(form in text for form in forms if form)


# --------------------------------------------------------------------------- #
# audit
# --------------------------------------------------------------------------- #

def _audit(**fields):
    """Append a values-free record. Names, not contents."""
    try:
        AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(AUDIT_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
            record.update(fields)
            handle.write(json.dumps(record) + "\n")
    except OSError:
        pass  # auditing must never block the operation


# --------------------------------------------------------------------------- #
# kubectl access
# --------------------------------------------------------------------------- #

def _kubectl(args, timeout=60):
    try:
        completed = subprocess.run(
            ["kubectl", *args], capture_output=True, text=True, timeout=timeout
        )
    except FileNotFoundError:
        raise PolicyError("kubectl not found in PATH")
    except subprocess.TimeoutExpired:
        raise PolicyError("kubectl timed out")
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else f"kubectl exit {completed.returncode}"
        raise PolicyError(f"kubectl failed: {reason}")
    return completed.stdout


def _check_context(context):
    if context not in ALLOWED_CONTEXTS:
        raise PolicyError(
            f"context '{context}' is not allowed (allowed: {', '.join(ALLOWED_CONTEXTS)})"
        )


def _fetch_data(context, namespace, name):
    """Decoded Secret data. The only place a value enters this process."""
    raw = _kubectl(
        ["--context", context, "get", "secret", name, "-n", namespace, "-o", "json"]
    )
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        raise PolicyError(f"could not parse Secret '{name}'")
    data = {}
    for key, encoded in (obj.get("data") or {}).items():
        data[key] = base64.b64decode(encoded).decode("utf-8", "replace")
    for key, value in (obj.get("stringData") or {}).items():
        data[key] = value
    return data


# --------------------------------------------------------------------------- #
# child execution
# --------------------------------------------------------------------------- #

def _child_env(mappings, extra_env):
    env = {key: os.environ[key] for key in BASE_ENV_KEYS if key in os.environ}
    env.update({key: value for key, value in os.environ.items() if key.startswith("LC_")})
    for name in extra_env:
        if name in os.environ:
            env[name] = os.environ[name]
    env.update(mappings)
    return env


def _execute(argv, env, timeout):
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout)
        return process.returncode, output
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.communicate()
        return 124, b""
    except KeyboardInterrupt:
        try:
            os.killpg(process.pid, signal.SIGINT)
        except ProcessLookupError:
            pass
        return 130, b""


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #

USAGE = """usage:
  k8s-secret.py contexts
  k8s-secret.py list  <context> <namespace>
  k8s-secret.py list  <context> <namespace> <secret>
  k8s-secret.py run   <context> <namespace> <secret> <KEY=ENV>... \\
                      [--output=none|redacted] [--pass-env=NAME]... \\
                      [--timeout=SECONDS] -- <command> [args...]
  k8s-secret.py selftest"""


def cmd_contexts(_args):
    available = {
        line.strip()
        for line in _kubectl(["config", "get-contexts", "-o", "name"]).splitlines()
        if line.strip()
    }
    for context in ALLOWED_CONTEXTS:
        print(f"{context}{'' if context in available else ' (not configured)'}")
    return 0


def cmd_list(args):
    if len(args) not in (2, 3):
        raise PolicyError(USAGE)
    context, namespace = args[0], args[1]
    _check_context(context)
    if len(args) == 2:
        # Metadata only: no Secret data crosses the API boundary.
        out = _kubectl([
            "--context", context, "get", "secrets", "-n", namespace,
            "-o", r'jsonpath={range .items[*]}{.metadata.name}{"\t"}{.type}{"\n"}{end}',
        ])
        for line in out.splitlines():
            if line.strip():
                print(line)
        return 0
    name = args[2]
    data = _fetch_data(context, namespace, name)
    _audit(action="list-keys", context=context, namespace=namespace, secret=name,
           keys=sorted(data))
    if not data:
        print("(no data keys)")
    for key in sorted(data):
        print(key)
    return 0


def _parse_mappings(tokens):
    mappings, pass_env, output, timeout = {}, [], "none", DEFAULT_TIMEOUT
    for token in tokens:
        if token.startswith("--output="):
            output = token.split("=", 1)[1]
            if output not in ("none", "redacted"):
                raise PolicyError("--output must be 'none' or 'redacted'")
        elif token.startswith("--timeout="):
            try:
                timeout = int(token.split("=", 1)[1])
            except ValueError:
                raise PolicyError("--timeout must be an integer")
        elif token == "--pass-env":
            raise PolicyError("--pass-env needs a value: --pass-env NAME")
        elif token.startswith("--pass-env="):
            pass_env.append(token.split("=", 1)[1])
        elif "=" in token:
            key, name = token.split("=", 1)
            if not key:
                raise PolicyError("mapping needs a Secret key before '='")
            if not ENV_NAME_RE.match(name):
                raise PolicyError(f"'{name}' is not a valid environment variable name")
            if name in RESERVED_ENV:
                raise PolicyError(f"refusing to overwrite reserved variable {name}")
            mappings[name] = key
        else:
            raise PolicyError(f"unexpected argument '{token}'")
    return mappings, pass_env, output, timeout


def _run_mapped(context, namespace, name, mappings, pass_env, output, timeout,
                argv, data=None):
    """Shared implementation for `run` and `selftest`."""
    if data is None:
        data = _fetch_data(context, namespace, name)

    missing = sorted({key for key in mappings.values() if key not in data})
    if missing:
        raise PolicyError(
            f"key(s) not in Secret '{name}': {', '.join(missing)}"
            f" (available: {', '.join(sorted(data)) or 'none'})"
        )

    values = [data[key] for key in mappings.values()]
    if output == "redacted":
        too_short = sorted(key for key, value in zip(mappings.values(), values)
                           if len(value) < MIN_REDACT_LEN)
        if too_short:
            raise PolicyError(
                "cannot redact short value(s) for key(s) "
                f"{', '.join(too_short)}; use --output=none"
            )

    env = _child_env({name: data[key] for name, key in mappings.items()}, pass_env)
    forms = _derived_forms(values)
    started = time.monotonic()
    code, raw = _execute(argv, env, timeout)
    duration = time.monotonic() - started

    emitted = 0
    dropped = False
    if output == "redacted" and raw:
        if len(raw) > MAX_OUTPUT_BYTES:
            dropped = True
        else:
            text = _redact(raw.decode("utf-8", "replace"), forms)
            if _verify(text, forms):
                sys.stdout.write(text)
                emitted = len(text)
            else:
                dropped = True
        if dropped:
            print("[output dropped: redaction verification failed or size limit]")
    elif output == "none":
        emitted = 0

    summary = {
        "exit": code,
        "secs": round(duration, 2),
        "output": output,
        "bytes_suppressed": len(raw) if output == "none" else 0,
        "redaction_failed": dropped,
        "command": os.path.basename(argv[0]),
        "keys": sorted(mappings.values()),
        "env": sorted(mappings),
    }
    _audit(action="run", context=context, namespace=namespace, secret=name, **summary)
    if output == "none":
        print(
            f"exit={code} secs={summary['secs']} output=none "
            f"bytes_suppressed={summary['bytes_suppressed']} command={summary['command']}",
            file=sys.stdout,
        )
    return code


def cmd_run(args):
    if "--" not in args:
        raise PolicyError(USAGE)
    split = args.index("--")
    head, argv = args[:split], args[split + 1:]
    if len(head) < 3 or not argv:
        raise PolicyError(USAGE)
    context, namespace, name = head[0], head[1], head[2]
    _check_context(context)
    mappings, pass_env, output, timeout = _parse_mappings(head[3:])
    if not mappings:
        raise PolicyError("at least one KEY=ENV mapping is required")
    return _run_mapped(context, namespace, name, mappings, pass_env, output,
                       timeout, argv)


# --------------------------------------------------------------------------- #
# selftest
# --------------------------------------------------------------------------- #

FAKE_VALUE = "FAKE-SECRET-abc123"
FAKE_MULTI = ("-----BEGIN PRIVATE KEY-----\n"
              "MIIFAKEKEYMATERIALline2\n"
              "-----END PRIVATE KEY-----")


def cmd_selftest(_args):
    failures = []

    def check(name, condition):
        print(f"{'ok  ' if condition else 'FAIL'} {name}")
        if not condition:
            failures.append(name)

    data = {
        "password": FAKE_VALUE,
        "tls.key": FAKE_MULTI,
        "user": "appuser",
    }
    forms = _derived_forms([FAKE_VALUE, FAKE_MULTI, "appuser"])

    # 1. direct disclosure is redacted and verifies clean
    text = _redact(f"password={FAKE_VALUE}", forms)
    check("raw value redacted", FAKE_VALUE not in text and _verify(text, forms))

    # 2. base64 of the value
    b64 = base64.b64encode(FAKE_VALUE.encode()).decode()
    text = _redact(f"export PGPASSWORD={b64}", forms)
    check("base64 value redacted", b64 not in text and _verify(text, forms))

    # 3. hex of the value
    text = _redact(FAKE_VALUE.encode().hex(), forms)
    check("hex value redacted", FAKE_VALUE.encode().hex() not in text)

    # 4. multi-line value: whole-buffer replacement, not line-at-a-time
    text = _redact(f"key:\n{FAKE_MULTI}\nend", forms)
    check("multi-line value redacted",
          "MIIFAKEKEYMATERIALline2" not in text and _verify(text, forms))

    # 5. composite Basic auth is not base64(value); the pattern covers it
    basic = base64.b64encode(f"appuser:{FAKE_VALUE}".encode()).decode()
    text = _redact(f"Authorization: Basic {basic}", forms)
    check("Basic auth header redacted", basic not in text)

    # 6. an unknown bearer token is redacted by the entropy pass
    token = "Ab3" + "dEf9" * 8
    text = _redact(f"Authorization: Bearer {token}", forms)
    check("unknown bearer token redacted", token not in text)

    # 7. verifier rejects output that still contains a derived form
    check("verifier detects a surviving value", not _verify(f"x {FAKE_VALUE} y", forms))

    # 8. invalid environment variable names are refused, with no value in the error
    for bad in ("PG-PASSWORD", "1BAD", "PG PASSWORD"):
        try:
            _parse_mappings([f"password={bad}"])
            check(f"invalid env name refused: {bad}", False)
        except PolicyError as error:
            check(f"invalid env name refused: {bad}", FAKE_VALUE not in str(error))

    # 9. `--output=none` returns no bytes even when the child prints the value
    code, raw = _execute(
        [sys.executable, "-c",
         "import os;print(os.environ['PGPASSWORD'])"],
        _child_env({"PGPASSWORD": FAKE_VALUE}, []),
        10,
    )
    check("child can read the mapped value", code == 0 and FAKE_VALUE.encode() in raw)
    # ...and the default path discards it
    import contextlib
    import io
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured):
        _run_mapped("picluster-prod", "demo", "fake-secret",
                    {"PGPASSWORD": "password"}, [], "none", 10,
                    [sys.executable, "-c",
                     "import os;print(os.environ['PGPASSWORD'])"],
                    data=data)
    summary = captured.getvalue()
    check("output=none emits no value", FAKE_VALUE not in summary)
    check("output=none reports suppression", "bytes_suppressed=" in summary)

    # 10. short values cannot be redacted reliably
    try:
        _run_mapped("picluster-prod", "demo", "fake-secret",
                    {"PGPASSWORD": "user"}, [], "redacted", 10, ["true"],
                    data=data)
        check("short value refused for redacted output", False)
    except PolicyError as error:
        check("short value refused for redacted output", "appuser" not in str(error))

    # 11. minimal child environment keeps unrelated credentials out
    os.environ["VAULT_TOKEN"] = "leak-me"
    try:
        env = _child_env({"PGPASSWORD": FAKE_VALUE}, [])
        check("unrelated env not inherited", "VAULT_TOKEN" not in env)
    finally:
        del os.environ["VAULT_TOKEN"]
    env = _child_env({"PGPASSWORD": FAKE_VALUE}, [])
    check("mapped env present", env.get("PGPASSWORD") == FAKE_VALUE)

    # 12. unknown context refused
    try:
        _check_context("production")
        check("unknown context refused", False)
    except PolicyError:
        check("unknown context refused", True)

    print()
    if failures:
        print(f"{len(failures)} failure(s)")
        return 1
    print("all checks passed")
    return 0


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

COMMANDS = {
    "contexts": cmd_contexts,
    "list": cmd_list,
    "run": cmd_run,
    "selftest": cmd_selftest,
}


def main(argv):
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0 if argv else 2
    command = COMMANDS.get(argv[0])
    if command is None:
        print(f"unknown command '{argv[0]}'\n\n{USAGE}", file=sys.stderr)
        return 2
    try:
        return command(argv[1:])
    except PolicyError as error:
        print(f"k8s-secret: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
