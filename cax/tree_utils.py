"""Utilities for parsing cactus alignment trees and mapping them to plan rounds."""
from __future__ import annotations

import shlex
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

from .models import Plan, Round


class NewickParseError(RuntimeError):
    """Raised when a Newick tree cannot be parsed correctly."""


@dataclass(eq=False)
class AlignmentNode:
    """Node within the cactus alignment tree."""

    name: str
    children: list["AlignmentNode"] = field(default_factory=list)
    round: Optional[Round] = None
    parent: Optional["AlignmentNode"] = field(default=None, repr=False)
    length: Optional[float] = None
    support: Optional[float] = None

    def walk(self) -> Iterator["AlignmentNode"]:
        """Yield this node and all descendants."""

        yield self
        for child in self.children:
            yield from child.walk()

    def iter_rounds(self) -> Iterator[Round]:
        """Iterate over all rounds contained within this subtree."""

        if self.round is not None:
            yield self.round
        for child in self.children:
            yield from child.iter_rounds()

    def has_round(self) -> bool:
        """Return ``True`` if this subtree contains at least one round."""

        if self.round is not None:
            return True
        return any(child.has_round() for child in self.children)


@dataclass
class AlignmentTree:
    """Full cactus alignment tree rooted at ``root``."""

    root: AlignmentNode
    nodes_by_name: dict[str, AlignmentNode] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.nodes_by_name = {
            node.name: node for node in self.root.walk() if node.name
        }

    def find(self, name: str) -> Optional[AlignmentNode]:
        """Return the node with the given ``name`` if present."""

        return self.nodes_by_name.get(name)

    def iter_rounds(self) -> Iterator[Round]:
        """Iterate over rounds contained in the tree."""

        return self.root.iter_rounds()


def build_alignment_tree(plan: Plan, base_dir: Optional[Path] = None) -> Optional[AlignmentTree]:
    """Construct an alignment tree from a parsed ``Plan``.

    Prefer the annotated seqfile, falling back to the input tree.
    """

    newick = _read_newick(plan, base_dir=base_dir)
    if not newick:
        return None
    parser = _NewickParser(newick)
    try:
        root = parser.parse()
    except NewickParseError:
        return None
    round_map = {round_entry.root: round_entry for round_entry in plan.rounds}
    _attach_rounds(root, round_map)
    _attach_orphans_to_root(root, round_map)
    return AlignmentTree(root)


def _read_newick(plan: Plan, base_dir: Optional[Path]) -> str | None:
    """Return the Newick string for *plan*.

    Preferred source: ``plan.out_seq_file``. If missing, fall back to the input
    file path found in the first cactus-preprocess step.
    """

    # Primary: out_seq_file
    path = _resolve_path(plan.out_seq_file, base_dir)
    newick = _read_first_nonempty_line(path)
    if newick:
        return newick

    # Never try to read an absolute executable or a job store as Newick.
    for step in plan.preprocess:
        tokens = shlex.split(step.raw)
        if len(tokens) >= 2 and Path(tokens[0]).name == "cactus-preprocess":
            source = tokens[2] if len(tokens) >= 4 else tokens[1]
            newick = _read_first_nonempty_line(_resolve_path(source, base_dir))
            if newick:
                return newick
    tokens = shlex.split(plan.header.generated_by)
    if len(tokens) >= 2 and not tokens[1].startswith("-"):
        return _read_first_nonempty_line(_resolve_path(tokens[1], base_dir))
    return None


def _resolve_path(path_like: str, base_dir: Optional[Path]) -> Path:
    path = Path(path_like).expanduser()
    if path.is_absolute():
        return path
    base = Path(base_dir) if base_dir else Path.cwd()
    return (base / path).resolve()


def _read_first_nonempty_line(path: Path) -> str | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                stripped = line.strip()
                if stripped and not stripped.startswith("#"):
                    return stripped
    except (OSError, UnicodeError):
        return None
    return None


def _attach_rounds(node: AlignmentNode, round_map: dict[str, Round]) -> None:
    if node.name in round_map:
        node.round = round_map[node.name]
    for child in node.children:
        child.parent = node
        _attach_rounds(child, round_map)


def _attach_orphans_to_root(root: AlignmentNode, round_map: dict[str, Round]) -> None:
    """Match Cactus's breadth-first AncN numbering on an unannotated tree."""

    names = {node.name for node in root.walk() if node.name}
    unmatched = [rnd for rnd in round_map.values() if rnd.root not in names]
    if not unmatched:
        return

    # The padding width includes named internal nodes. Existing labels
    # reserve their names but do not advance the counter.
    width = len(str(sum(bool(node.children) for node in root.walk())))
    pending = deque([root])
    synthetic_names: dict[str, AlignmentNode] = {}
    index = 0
    while pending:
        node = pending.popleft()
        pending.extend(node.children)
        if not node.children or node.name:
            continue
        while f"Anc{index:0{width}d}" in names:
            index += 1
        synthetic_names[f"Anc{index:0{width}d}"] = node
        index += 1

    mapped_nodes = [(rnd, synthetic_names.get(rnd.root)) for rnd in unmatched]
    if all(node is not None and node.round is None for _, node in mapped_nodes):
        for rnd, node in mapped_nodes:
            assert node is not None
            node.name = rnd.root
            node.round = rnd
        return

    if len(unmatched) == 1 and len(synthetic_names) == 1:
        node = next(iter(synthetic_names.values()))
        node.name = unmatched[0].root
        node.round = unmatched[0]
        return

    existing_names = {child.name for child in root.children if child.name}
    for rnd in unmatched:
        if rnd.root in existing_names:
            continue
        child = AlignmentNode(name=rnd.root, children=[], round=rnd, parent=root)
        root.children.append(child)


def extract_newick_leaf_names(newick_text: str) -> set[str]:
    """Parse a Newick string and return the set of leaf taxon names."""

    root = _NewickParser(newick_text).parse()
    return {node.name for node in root.walk() if not node.children and node.name}


class _NewickParser:
    """Minimal recursive-descent parser for Newick tree strings."""

    def __init__(self, text: str):
        self.text = text.strip()
        self.length = len(self.text)
        self.index = 0

    def parse(self) -> AlignmentNode:
        node = self._parse_subtree()
        self._skip_ws()
        if self._peek() == ";":
            self.index += 1
        self._skip_ws()
        if self.index != self.length:
            raise NewickParseError(f"Unexpected trailing data at position {self.index}")
        return node

    def _parse_subtree(self) -> AlignmentNode:
        self._skip_ws()
        if self._peek() == "(":
            self.index += 1
            children: list[AlignmentNode] = []
            while True:
                children.append(self._parse_subtree())
                self._skip_ws()
                token = self._peek()
                if token == ",":
                    self.index += 1
                    continue
                if token == ")":
                    self.index += 1
                    break
                raise NewickParseError(f"Expected ',' or ')' at position {self.index}")
            label = self._parse_label()
            length = self._parse_branch_length_value()
            name, support = self._split_name_support(label, internal=True)
            node = AlignmentNode(name=name or "", children=children, length=length, support=support)
            for child in children:
                child.parent = node
            return node

        label = self._parse_label()
        if not label:
            raise NewickParseError(f"Missing leaf label at position {self.index}")
        length = self._parse_branch_length_value()
        name, _ = self._split_name_support(label, internal=False)
        return AlignmentNode(name=name.removeprefix("*"), length=length)

    def _parse_label(self) -> str:
        self._skip_ws()
        start = self.index
        while self.index < self.length:
            char = self.text[self.index]
            if char in ":,();":
                break
            if char.isspace():
                break
            self.index += 1
        label = self.text[start:self.index].strip()
        self._skip_ws()
        return label

    def _parse_branch_length_value(self) -> Optional[float]:
        self._skip_ws()
        if self._peek() != ":":
            return None
        self.index += 1
        start = self.index
        while self.index < self.length and self.text[self.index] not in ",(); \t\r\n":
            self.index += 1
        token = self.text[start:self.index].strip()
        self._skip_ws()
        if not token:
            return None
        try:
            return float(token)
        except ValueError:
            return None

    def _split_name_support(self, label: str, internal: bool) -> tuple[str, Optional[float]]:
        text = (label or "").strip()
        # Match Cactus/sonLib behavior: only integer numeric labels (isnumeric) are
        # treated as support values; decimal labels such as posterior probabilities
        # (e.g. "0.98") are preserved as ancestor names.
        if internal and text and text.isnumeric():
            try:
                return "", float(text)
            except ValueError:
                return "", None
        return text, None

    def _skip_ws(self) -> None:
        while self.index < self.length and self.text[self.index].isspace():
            self.index += 1

    def _peek(self) -> str | None:
        if self.index >= self.length:
            return None
        return self.text[self.index]
