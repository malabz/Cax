"""Translate plans into executable command sequences."""
from __future__ import annotations

import os
import shlex
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from . import resources, tree_utils
from .models import Plan, Round, Step
from .parser import (
    HAL_PATH_RE,
    INTERMEDIATE_HAL_RE,
    option_value,
    plural_halmerge_path_indices,
)


@dataclass
class PlannedCommand:
    """Concrete command to be executed as part of a plan."""

    command: List[str]
    category: str
    display_name: str
    log_path: Optional[Path] = None
    round_name: Optional[str] = None
    step: Optional[Step] = None
    is_ramax: bool = False
    workdir: Optional[Path] = None

    def shell_preview(self) -> str:
        """Return a shell-friendly preview of the command."""

        return shlex.join(self.command)


def build_execution_plan(
    plan: Plan,
    base_dir: Optional[Path] = None,
    thread_count: Optional[int] = None,
    memory_limit_bytes: Optional[int] = None,
) -> list[PlannedCommand]:
    """Materialise the full list of commands that should be executed."""

    base_dir = base_dir or Path.cwd()
    commands: list[PlannedCommand] = []
    tree = tree_utils.build_alignment_tree(plan, base_dir=base_dir)

    for step in plan.preprocess:
        commands.append(
            _from_step(
                step,
                category=step.kind,
                base_dir=base_dir,
                thread_count=thread_count,
                memory_limit_bytes=memory_limit_bytes,
            )
        )

    for round_entry in plan.rounds:
        if _is_absorbed_by_subtree_ramax(round_entry, tree):
            # Ancestor subtree-mode RaMAx already covers this round; skip all steps here.
            continue
        if _is_descendant_ramax(round_entry, tree):
            # An ancestor already uses RaMAx; running it again here would be redundant.
            continue
        commands.extend(
            _round_commands(
                plan,
                round_entry,
                base_dir,
                thread_count,
                memory_limit_bytes,
            )
        )

    for step in _rewrite_hal_merges(plan, tree, base_dir):
        commands.append(
            _from_step(
                step,
                category=step.kind,
                base_dir=base_dir,
                thread_count=thread_count,
                memory_limit_bytes=memory_limit_bytes,
            )
        )

    return commands


def _round_commands(
    plan: Plan,
    round_entry: Round,
    base_dir: Path,
    thread_count: Optional[int],
    memory_limit_bytes: Optional[int],
) -> list[PlannedCommand]:
    cmds: list[PlannedCommand] = []
    round_name = round_entry.name

    if round_entry.replace_with_ramax:
        cmds.append(
            _ramax_command(
                plan,
                round_entry,
                base_dir,
                thread_count,
            )
        )
    else:
        if round_entry.blast_step:
            cmds.append(
                _from_step(
                    round_entry.blast_step,
                    category="blast",
                    base_dir=base_dir,
                    round_name=round_name,
                    thread_count=thread_count,
                    memory_limit_bytes=memory_limit_bytes,
                )
            )
        if round_entry.align_step:
            cmds.append(
                _from_step(
                    round_entry.align_step,
                    category="align",
                    base_dir=base_dir,
                    round_name=round_name,
                    thread_count=thread_count,
                    memory_limit_bytes=memory_limit_bytes,
                )
            )

    for hal_step in round_entry.hal2fasta_steps:
        cmds.append(
            _from_step(
                hal_step,
                category="hal2fasta",
                base_dir=base_dir,
                round_name=round_name,
                thread_count=thread_count,
                memory_limit_bytes=memory_limit_bytes,
            )
        )

    return cmds


def _from_step(
    step: Step,
    category: str,
    base_dir: Path,
    round_name: Optional[str] = None,
    thread_count: Optional[int] = None,
    memory_limit_bytes: Optional[int] = None,
) -> PlannedCommand:
    command = _split_command(step.raw)
    if command and Path(command[0]).name in {
        "cactus-preprocess", "cactus-blast", "cactus-hal2fasta", "hal2fasta",
    }:
        # Some prepare releases forward this HAL writer option to readers too.
        command = _without_codec(command)
    if step.kind == "hal2fasta":
        command = _normalize_hal2fasta(command)
    command = _apply_cactus_resource_limits(
        command,
        thread_count=thread_count,
        memory_limit_bytes=memory_limit_bytes,
    )
    log_path = Path(step.log_file) if step.log_file else None
    display_name = step.short_label()
    return PlannedCommand(
        command=command,
        category=category,
        display_name=display_name,
        log_path=_resolve_path(log_path, base_dir) if log_path else None,
        round_name=round_name,
        step=step,
    )


SUBTREE_FLAG = "--subtree-mode"


def ramax_seqfile_path(plan: Plan) -> str:
    """Return the deterministic leaf-only seqfile path derived for RaMAx."""

    source = Path(plan.out_seq_file)
    suffix = source.suffix or ".txt"
    return str(source.with_name(f"{source.stem}.ramax{suffix}"))


def ensure_ramax_seqfile(plan: Plan, *, base_dir: Optional[Path] = None) -> Optional[Path]:
    """Write a leaf-only seqfile for RaMAx beside ``plan.out_seq_file``.

    Cactus ``outSeqFile`` lists future ancestral FASTA paths (e.g. ``Anc1.fa.gz``)
    that do not exist yet when RaMAx runs. Recent RaMAx builds validate every path
    in the seqfile before applying ``--root`` subtree filtering, so RaMAx must be
    given the named guide tree paired only with leaf genome mappings.
    """

    base = base_dir or Path.cwd()
    source_path = _resolve_path(Path(plan.out_seq_file), base)
    if not source_path.is_file():
        return None

    try:
        lines = source_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None

    tree_line: Optional[str] = None
    mapping_lines: list[str] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if tree_line is None:
            tree_line = stripped
            continue
        mapping_lines.append(stripped)

    if tree_line is None or not mapping_lines:
        return None

    leaf_names: Optional[set[str]] = None
    try:
        parsed_leaves = tree_utils.extract_newick_leaf_names(tree_line)
        if parsed_leaves:
            leaf_names = parsed_leaves
    except tree_utils.NewickParseError:
        leaf_names = None

    internal_roots = {entry.root for entry in plan.rounds if entry.root}
    kept_lines: list[str] = []
    for line in mapping_lines:
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        clean_name = parts[0].lstrip("*")
        path_value = parts[1].strip()
        if not clean_name or not path_value:
            continue
        if leaf_names is not None:
            if clean_name not in leaf_names:
                continue
        elif clean_name in internal_roots:
            continue
        kept_lines.append(f"{clean_name} {path_value}")

    if not kept_lines:
        return None

    content = "\n".join([tree_line, *kept_lines]) + "\n"
    target_path = _resolve_path(Path(ramax_seqfile_path(plan)), base)
    if target_path.is_file():
        try:
            if target_path.read_text(encoding="utf-8") == content:
                return target_path
        except OSError:
            pass

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp_name, target_path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target_path


def _ramax_command(
    plan: Plan,
    round_entry: Round,
    base_dir: Path,
    thread_count: Optional[int],
) -> PlannedCommand:
    workdir = round_entry.workdir
    if not workdir and plan.out_dir:
        workdir = str(Path(plan.out_dir) / "temps" / f"blast-{round_entry.root}")

    if round_entry.manual_ramax_command:
        command = _split_command(round_entry.manual_ramax_command)
    else:
        command = [
            "ramax",
            "-i",
            ramax_seqfile_path(plan),
            "-o",
            round_entry.target_hal,
            "--root",
            round_entry.root,
        ]
        if workdir:
            command.extend(["-w", workdir])
        command.extend(_filtered_ramax_opts(plan.global_ramax_opts))
        command.extend(_filtered_ramax_opts(round_entry.ramax_opts))
    command = _ensure_ramax_threads(command, thread_count)

    log_path = _guess_ramax_log_path(plan, round_entry, base_dir)

    workdir_path = Path(workdir).expanduser() if workdir else None
    if workdir_path and not workdir_path.is_absolute():
        workdir_path = (base_dir / workdir_path).resolve()

    # 为 RaMAx 命令补齐 out_files，使断点续跑能检查 HAL 产物是否存在。
    ramax_step = Step(
        raw=shlex.join(command),
        kind="ramax",
        out_files=[round_entry.target_hal],
        root=round_entry.root,
        log_file=str(log_path) if log_path else None,
    )
    return PlannedCommand(
        command=command,
        category="ramax",
        display_name=f"ramax-{round_entry.root}",
        log_path=log_path,
        round_name=round_entry.name,
        step=ramax_step,
        is_ramax=True,
        workdir=workdir_path,
    )


def _guess_ramax_log_path(plan: Plan, round_entry: Round, base_dir: Path) -> Optional[Path]:
    if round_entry.align_step and round_entry.align_step.log_file:
        align_log = Path(round_entry.align_step.log_file)
        ramax_name = align_log.name.replace("align", "ramax")
        return _resolve_path(align_log.with_name(ramax_name), base_dir)
    if plan.out_dir:
        return _resolve_path(Path(plan.out_dir) / "logs" / f"ramax-{round_entry.root}.log", base_dir)
    return None


def _resolve_path(path: Path, base_dir: Path) -> Path:
    expanded = path.expanduser()
    if expanded.is_absolute():
        return expanded
    return (base_dir / expanded).resolve()


def _split_command(raw: str) -> List[str]:
    try:
        return shlex.split(raw)
    except ValueError:
        return raw.split()


def _without_codec(command: list[str]) -> list[str]:
    result = []
    tokens = iter(command)
    for token in tokens:
        if token == "--hdf5Codec":
            next(tokens, None)
        elif not token.startswith("--hdf5Codec="):
            result.append(token)
    return result


def _normalize_hal2fasta(command: List[str]) -> List[str]:
    """Normalize a hal2fasta invocation to avoid shell redirection.

    cactus-prepare emits commands like:
        hal2fasta in.hal Anc0 --hdf5InMemory > out.fa

    Since we execute with ``shell=False``, the '>' token is treated as an
    argument and hal2fasta fails. This helper converts the redirection to the
    explicit ``--outFaPath`` option that hal2fasta supports.
    """

    if ">" not in command and ">>" not in command:
        return command

    # Identify redirection token and the output path following it
    redirect_token = ">" if ">" in command else ">>"
    try:
        redirect_index = command.index(redirect_token)
    except ValueError:
        return command

    out_path = command[redirect_index + 1] if redirect_index + 1 < len(command) else None
    # Keep the main part of the command before redirection
    main = command[:redirect_index]

    # Remove any existing --outFaPath occurrences to avoid duplicates
    cleaned: List[str] = []
    skip_next = False
    for token in main:
        if skip_next:
            skip_next = False
            continue
        if token == "--outFaPath":
            skip_next = True
            continue
        cleaned.append(token)

    if out_path:
        cleaned.extend(["--outFaPath", out_path])
    return cleaned


def _apply_cactus_resource_limits(
    command: List[str],
    *,
    thread_count: Optional[int],
    memory_limit_bytes: Optional[int],
) -> List[str]:
    if not command:
        return command
    name = Path(command[0]).name
    if name not in resources.TOIL_COMMANDS:
        return command
    adjusted = list(command)
    if thread_count is not None:
        adjusted = _cap_integer_option(adjusted, "--maxCores", thread_count, ensure=True)
        adjusted = _cap_integer_option(adjusted, "--consCores", thread_count)
        adjusted = _cap_integer_option(adjusted, "--lastzCores", thread_count)
    if memory_limit_bytes is not None:
        adjusted = _cap_memory_option(
            adjusted,
            "--maxMemory",
            memory_limit_bytes,
            ensure=True,
        )
    max_memory = option_value(adjusted, "--maxMemory")
    if max_memory and option_value(adjusted, "--defaultMemory"):
        try:
            parsed_max = resources.parse_memory_size(max_memory)
        except ValueError as exc:
            raise resources.ResourceLimitError(
                f"Invalid --maxMemory value {max_memory!r}."
            ) from exc
        adjusted = _cap_memory_option(adjusted, "--defaultMemory", parsed_max)
    if name == "cactus-align" and "--validate" in adjusted:
        adjusted.remove("--validate")
        adjusted.append("--validate")
    return adjusted


def _filtered_ramax_opts(options: List[str]) -> List[str]:
    """Drop CAX-only sentinel flags before invoking ramax."""

    return [opt for opt in options if opt != SUBTREE_FLAG]


def _ensure_ramax_threads(command: List[str], thread_count: Optional[int]) -> List[str]:
    if thread_count is None or not command:
        return command
    name = Path(command[0]).name.lower()
    if name != "ramax":
        return command
    return _cap_integer_option(command, "--threads", thread_count, ensure=True)


def _cap_integer_option(
    command: List[str],
    flag: str,
    limit: int,
    *,
    ensure: bool = False,
) -> List[str]:
    adjusted = list(command)
    found = False
    index = 0
    while index < len(adjusted):
        token = adjusted[index]
        if token == flag:
            if index + 1 >= len(adjusted):
                raise resources.ResourceLimitError(f"{flag} requires a value.")
            found = True
            raw = adjusted[index + 1]
            try:
                value = int(raw)
            except ValueError as exc:
                raise resources.ResourceLimitError(
                    f"{flag} must be a positive integer, got {raw!r}."
                ) from exc
            if value <= 0:
                raise resources.ResourceLimitError(f"{flag} must be at least 1.")
            if value > limit:
                adjusted[index + 1] = str(limit)
            index += 2
            continue
        if token.startswith(flag + "="):
            found = True
            raw = token.split("=", 1)[1]
            try:
                value = int(raw)
            except ValueError as exc:
                raise resources.ResourceLimitError(
                    f"{flag} must be a positive integer, got {raw!r}."
                ) from exc
            if value <= 0:
                raise resources.ResourceLimitError(f"{flag} must be at least 1.")
            if value > limit:
                adjusted[index] = f"{flag}={limit}"
        index += 1
    if ensure and not found:
        adjusted.extend([flag, str(limit)])
    return adjusted


def _cap_memory_option(
    command: List[str],
    flag: str,
    limit: int,
    *,
    ensure: bool = False,
) -> List[str]:
    adjusted = list(command)
    found = False
    index = 0
    formatted_limit = resources.format_memory_size(limit)
    while index < len(adjusted):
        token = adjusted[index]
        if token == flag:
            if index + 1 >= len(adjusted):
                raise resources.ResourceLimitError(f"{flag} requires a value.")
            found = True
            raw = adjusted[index + 1]
            try:
                value = resources.parse_memory_size(raw)
            except ValueError as exc:
                raise resources.ResourceLimitError(
                    f"Invalid {flag} value {raw!r}."
                ) from exc
            if value > limit:
                adjusted[index + 1] = formatted_limit
            index += 2
            continue
        if token.startswith(flag + "="):
            found = True
            raw = token.split("=", 1)[1]
            try:
                value = resources.parse_memory_size(raw)
            except ValueError as exc:
                raise resources.ResourceLimitError(
                    f"Invalid {flag} value {raw!r}."
                ) from exc
            if value > limit:
                adjusted[index] = f"{flag}={formatted_limit}"
        index += 1
    if ensure and not found:
        adjusted.extend([flag, formatted_limit])
    return adjusted


def _ramax_ancestors(
    entry: Round, tree: tree_utils.AlignmentTree | None
) -> Iterator[Round]:
    node = tree.find(entry.root) if tree else None
    while node and node.parent:
        node = node.parent
        if node.round and node.round.replace_with_ramax:
            yield node.round


def _rewrite_hal_merges(
    plan: Plan, tree: tree_utils.AlignmentTree | None, base_dir: Path
) -> Iterator[Step]:
    """Rewrite each merge chain independently, following its intermediate HALs."""

    def key(path: str) -> Path:
        return _resolve_path(Path(path), base_dir)

    if not plan.hal_merges:
        return
    rounds = {key(entry.target_hal): entry for entry in plan.rounds}
    # An intermediate inherits every RaMAx subtree already appended to it.
    coverage: dict[Path, set[str]] = {}
    bypassed: dict[Path, str] = {}
    for step in plan.hal_merges:
        command = _split_command(step.raw)
        name = Path(command[0]).name
        if name == "rm":
            if bypassed and "-f" in command:
                command = [
                    token for token in command
                    if not HAL_PATH_RE.search(token) or key(token) not in bypassed
                ]
                if not any(not token.startswith("-") for token in command[1:]):
                    continue
                step = step.model_copy(update={"raw": shlex.join(command)})
            yield step
            continue

        indices = (
            plural_halmerge_path_indices(command)
            if name == "cactus-halAppendSubtrees"
            else [i for i, token in enumerate(command) if HAL_PATH_RE.search(token)]
        )
        if len(indices) < 2:
            yield step
            continue

        source = command[indices[0]]
        source_key = key(source)
        source_round = rounds.get(source_key)
        if name in {"halAppendSubtree", "cactus-halAppendSubtree"}:
            # Singular append updates the FIRST HAL in place. The second one
            # is an input and must never be overwritten with the first.
            child = rounds.get(key(command[indices[1]]))
            if child is None and tree and step.root:
                node = tree.find(step.root)
                child = node.round if node else None
            if source_round and source_round.replace_with_ramax:
                continue
            if child and any(_ramax_ancestors(child, tree)):
                continue
            yield step
            continue

        if name != "cactus-halAppendSubtrees":
            yield step
            continue

        output = command[indices[-1]]
        output_key = key(output)
        if source_key in bypassed:
            source = bypassed[source_key]
            source_round = rounds.get(key(source))

        # A RaMAx root already contains all descendants. Bypass every
        # temporary batch and copy directly to the chain's final output.
        root_covered = source_round is not None and source_round.replace_with_ramax
        if root_covered and INTERMEDIATE_HAL_RE.search(output):
            bypassed[output_key] = source
            continue

        covered = coverage.pop(source_key, set())
        children = {i: rounds.get(key(command[i])) for i in indices[1:-1]}
        covered.update(r.root for r in children.values() if r and r.replace_with_ramax)
        coverage[output_key] = covered
        remove = {
            i for i, entry in children.items()
            if entry and any(r.root in covered for r in _ramax_ancestors(entry, tree))
        }
        if root_covered or len(remove) == len(children):
            if key(source) != output_key:
                yield Step(
                    raw=shlex.join(["cp", source, output]),
                    kind="halmerge",
                    out_files=[output],
                    root=source_round.root if source_round else step.root,
                    log_file=step.log_file,
                    label=f"halmerge-{Path(output).name}",
                )
        elif remove:
            yield step.model_copy(update={
                "raw": shlex.join([token for i, token in enumerate(command) if i not in remove]),
                "out_files": [command[i] for i in indices if i not in remove],
            })
        else:
            yield step


def _is_descendant_ramax(round_entry: Round, tree: Optional[tree_utils.AlignmentTree]) -> bool:
    """Skip this round when any ancestor round already uses RaMAx and this round also requests RaMAx, avoiding duplicate alignments."""

    return round_entry.replace_with_ramax and any(_ramax_ancestors(round_entry, tree))


def _is_absorbed_by_subtree_ramax(
    round_entry: Round, tree: Optional[tree_utils.AlignmentTree]
) -> bool:
    """Subtree mode also suppresses descendant Cactus rounds."""

    return any(SUBTREE_FLAG in entry.ramax_opts for entry in _ramax_ancestors(round_entry, tree))
