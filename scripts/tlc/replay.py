"""Confirm a native checker's invariant violation with a separate, constrained TLC run."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def invariant(log: Path) -> str:
    with log.open(errors="replace") as lines:
        for line in lines:
            match = re.fullmatch(r"Error: Invariant (\S+) is violated(?:\.| by the initial state:)", line.strip())
            if match:
                return match[1]
    raise ValueError("missing invariant name")


def tla_value(value: str | int | bool, models: dict[str, str] | None = None) -> str:
    """Canonicalize printed literals. TLA+ tuples and records are functions too."""
    if not isinstance(value, str):
        return str(value).upper()
    tokens = re.findall(r'"(?:\\.|[^"\\])*"|<<|>>|\|->|:>|@@|-?\w+|\S', value)
    tokens.reverse()

    def take(expected: str) -> None:
        if not tokens or tokens.pop() != expected:
            raise ValueError("unsupported TLA+ value")

    def parse() -> str:
        op = tokens.pop()
        if op not in ("(", "[", "<<", "{"):
            if re.fullmatch(r'"(?:\\.|[^"\\])*"|-?[0-9]+|TRUE|FALSE', op):
                return op
            if re.fullmatch(r"[a-zA-Z_]\w*", op):
                return op if models is None else models.setdefault(op, f"SpecularMV{len(models)}")
            raise ValueError("unsupported TLA+ value")
        end = {"(": ")", "[": "]", "<<": ">>", "{": "}"}[op]
        entries = {}
        while tokens[-1] != end:
            if entries:
                take("@@" if op == "(" else ",")
            if op == "{":
                entries[parse()] = None
                continue
            if op == "(":
                key = parse()
                take(":>")
            elif op == "[":
                key = json.dumps(tokens.pop())
                take("|->")
            else:
                key = str(len(entries) + 1)
            if key in entries:
                raise ValueError("duplicate function key")
            entries[key] = parse()
        take(end)
        if op == "{":
            return "{" + ", ".join(sorted(entries)) + "}"
        if not entries:
            return "<<>>"
        return "(" + " @@ ".join(f"{k} :> {entries[k]}" for k in sorted(entries)) + ")"

    try:
        result = parse()
    except IndexError as exc:
        raise ValueError("incomplete TLA+ value") from exc
    if tokens:
        raise ValueError("unsupported TLA+ value")
    return result


def log_states(log: Path) -> list:
    """Read TLC's numbered states or the unnumbered initial-state violation."""
    trace = []
    values = None
    key = None
    with log.open(errors="strict") as lines:
        for line in lines:
            line = line.strip()
            header = re.fullmatch(r"State (\d+):.*", line)
            if header or re.fullmatch(r"Error: Invariant \S+ is violated by the initial state:", line):
                level = int(header[1]) if header else 1
                values = {}
                trace.append([level, values])
                key = None
            elif not line:
                values = None
            elif values is not None:
                assignment = re.fullmatch(r"(?:/\\\s+)?(\w+)\s*=\s*(.*)", line)
                if assignment:
                    key, value = assignment.groups()
                    if key in values:
                        raise ValueError("duplicate state variable")
                    values[key] = value
                elif key:
                    values[key] += " " + line
                else:
                    raise ValueError("invalid state assignment")
    for _, values in trace:
        for key, value in values.items():
            if re.fullmatch(r"-?\d+", value):
                values[key] = int(value)
            elif value in ("TRUE", "FALSE"):
                values[key] = value == "TRUE"
    return trace


def states(log: Path, dump: Path | None) -> list:
    trace = log_states(log) if dump is None else json.loads(dump.read_bytes())["counterexample"]["state"]
    if not isinstance(trace, list) or not trace:
        raise ValueError("empty trace")
    for i, (level, values) in enumerate(trace, 1):
        if (
            type(level) is not int
            or level != i
            or not isinstance(values, dict)
            or not values
            or values.keys() != trace[0][1].keys()
        ):
            raise ValueError(f"invalid state {i}")
    return trace


def constrain_printed_values(
    spec: Path, config: Path, trace: list, names: list[str], directory: Path
) -> tuple[Path, Path]:
    """Supplement the JSON guide with the values JSON cannot represent faithfully."""
    models: dict[str, str] = {}
    constraints = []
    for key in trace[0][1]:
        if key in names:
            continue
        if not re.fullmatch(r"[A-Za-z_]\w*", key):
            raise ValueError("invalid variable name")
        values = [tla_value(state[key], models) for _, state in trace]
        constraints.append(f'{key} = <<{", ".join(values)}>>[TLCGet("level")]')
    if not constraints:
        return spec, config

    # Keep the model and its imports available without writing into the project.
    if not re.fullmatch(r"\w+", spec.stem):
        raise ValueError("invalid module name")
    module = directory / "SpecularReplay.tla"
    cfg = directory / "SpecularReplay.cfg"
    for source in spec.absolute().parent.glob("*.tla"):
        (directory / source.name).symlink_to(source)
    definition = ["---- MODULE SpecularReplay ----", f"EXTENDS {spec.stem}, TLC, Integers"]
    settings = [config.read_text(), "CONSTRAINT SpecularReplayPath"]
    if models:
        definition.append("CONSTANTS " + ", ".join(models.values()))
        settings.extend(f"CONSTANT {alias} = {value}" for value, alias in models.items())
    definition.append(f'SpecularReplayPath == IF TLCGet("level") > {len(trace)} THEN FALSE ELSE')
    definition.extend("    /\\ " + condition for condition in constraints)
    with module.open("x") as output:
        output.write("\n".join([*definition, "====\n"]))
    cfg.write_text("\n".join(settings) + "\n")
    return module, cfg


def replay(spec: str, config: str, log: Path, candidate: Path | None, directory: Path, seconds: int) -> None:
    if seconds <= 0:
        raise ValueError("time budget exhausted")
    # A previous run may have used the same -j or log path.
    if candidate and (
        not candidate.is_file() or candidate.stat().st_mtime_ns < (directory / "start").stat().st_mtime_ns
    ):
        raise ValueError("no fresh JSON trace")
    if not shutil.which("java") or not (Path(__file__).parents[2] / "lib/tla2tools.jar").is_file():
        raise ValueError("TLC unavailable")
    expected = invariant(log)
    trace = states(log, candidate)
    # JSON conflates sets with tuples and model values with strings. Use
    # unambiguous variables for the guide and compare every value below.
    names = [k for k in trace[0][1] if all(type(s[k]) in (bool, int) for _, s in trace)]
    if candidate:
        names = names or list(trace[0][1])
    else:
        module, cfg = constrain_printed_values(Path(spec), Path(config), trace, names, directory)
        spec, config = str(module), str(cfg)
    guide = directory / "guide.json"
    guide.write_text(json.dumps({"vars": names, "counterexample": {"state": trace, "action": []}}))

    # Reuse the normal resource guard, cancellation and watchdog. Keep the
    # replay's admission handshake and logs separate from the original run.
    env = dict(os.environ, SPECULAR_TLC_BACKEND="tlc")
    env.pop("SPECULAR_TLC_ADMISSION_STATUS", None)
    env.pop("SPECULAR_TLC_BINARY", None)
    fd = env.get("SPECULAR_TLC_TOOL_LIFELINE_FD")
    result = directory / "replayed.json" if candidate else None
    replay_log = directory / "tlc.log"
    runner = Path(__file__).with_name("run_model_check.sh")
    cmd = [str(runner), "--replay", str(guide), str(min(seconds, 60)), "-s", spec, "-c", config]
    cmd += ["-w", "1", "-k", "0", "-m", "256M", "-M", "128M", "-o", str(replay_log)]
    if result:
        cmd += ["-j", str(result)]
    launcher = directory / "launcher.log"
    with launcher.open("w") as output:
        rc = subprocess.run(
            cmd, env=env, stdout=output, stderr=subprocess.STDOUT, pass_fds=(int(fd),) if fd else ()
        ).returncode
    if rc == 124:
        raise ValueError("replay timed out")
    if rc == 0:
        raise ValueError("TLC did not report a violation")
    if rc == 2 and "result: rejected" in launcher.read_text(errors="replace"):
        raise ValueError("insufficient resource budget")
    if rc != 12:
        raise ValueError(f"TLC exited with code {rc}")
    actual = invariant(replay_log)
    if actual != expected:
        raise ValueError(f"TLC reported {actual} instead of {expected}")
    reproduced = states(replay_log, result)
    if len(reproduced) != len(trace):
        raise ValueError(f"TLC reported {len(reproduced)} states instead of {len(trace)}")
    for (i, original), (_, checked) in zip(trace, reproduced, strict=True):
        if original.keys() != checked.keys():
            raise ValueError(f"different variables in state {i}")
        for key, value in original.items():
            other = checked[key]
            # JSON comparison distinguishes true from 1, even inside collections.
            if json.dumps(value, sort_keys=True) == json.dumps(other, sort_keys=True):
                continue
            if (
                not candidate
                and isinstance(value, str)
                and isinstance(other, str)
                and tla_value(value) == tla_value(other)
            ):
                continue
            raise ValueError(f"different state sequence at state {i}, variable {key}")


if __name__ == "__main__":
    _, spec, config, log, candidate, control, seconds = sys.argv
    try:
        replay(spec, config, Path(log), Path(candidate) if candidate else None, Path(control).resolve(), int(seconds))
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        print(f"TLC replay: unconfirmed ({exc})")
