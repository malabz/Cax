"""Tree reconstruction, pairwise distances and display for Cactus guide trees."""
import asyncio
from datetime import datetime
from itertools import combinations
from pathlib import Path

from cax import mash_auto, parser, planner, tree_utils
from cax.models import Plan, PrepareHeader, Round
from cax.ui import PlanUIApp

FIXTURES = Path(__file__).parent / "fixtures"


def test_input_tree_names_match_evolver_mammals(tmp_path):
    text = (FIXTURES / "prepare-v4.0.0.txt").read_text()
    plan = parser.parse_prepare_script(text)
    source = FIXTURES.parents[1] / "examples" / "evolverMammals.txt"
    (tmp_path / "evolverMammals.txt").write_text(source.read_text())
    tree = tree_utils.build_alignment_tree(plan, tmp_path)
    assert tree.find("Anc0") is tree.root
    for root, children in {
        "Anc0": ["Anc1", "Anc2"],
        "Anc1": ["simHuman_chr6", "mr"],
        "Anc2": ["simCow_chr6", "simDog_chr6"],
        "mr": ["simMouse_chr6", "simRat_chr6"],
    }.items():
        node = tree.find(root)
        assert node.round.root == root
        assert [child.name for child in node.children] == children


def test_breadth_first_numbering_skips_existing_names_and_pads(tmp_path):
    # Ten internal nodes. The deep left child must be numbered after all
    # its parent's siblings, and Anc01 already belongs to a named node.
    newick = "(((a,b),c),(d,e)Anc01,(f,g),(h,i),(j,k),(l,m),(n,o),(p,q));"
    (tmp_path / "input.txt").write_text(newick)
    plan = Plan(
        header=PrepareHeader(generated_by="cactus-prepare input.txt --outDir output", date=datetime.now()),
        out_seq_file="output/input.txt",
        rounds=[
            Round(name=f"R{i}", root=f"Anc{i:02d}", target_hal=f"{i}.hal", replace_with_ramax=True)
            for i in reversed(range(10))
        ],
    )
    tree = tree_utils.build_alignment_tree(plan, tmp_path)
    assert tree.root.name == "Anc00"
    assert tree.root.children[0].name == "Anc02"
    assert tree.root.children[1].name == "Anc01"
    assert tree.root.children[-1].name == "Anc08"
    assert tree.find("Anc09").parent is tree.find("Anc02")


def test_multifurcation_mash_planning_and_display(tmp_path, monkeypatch):
    plan = parser.parse_prepare_script((FIXTURES / "prepare-v4.0.0-multi.txt").read_text())
    seq = tmp_path / "multi.txt"
    seq.write_text("((a:0.1,b:0.1)AncX:0.1,c:0.2,d:0.2);\n*a a.fa\nb b.fa\nc c.fa\nd d.fa\n")
    for leaf in "abcd":
        (tmp_path / f"{leaf}.fa").write_text(f">{leaf}\nACGT\n")
    pairs = []

    def distance(mash, left, right, **kwargs):
        pair = tuple(sorted((left.stem, right.stem)))
        pairs.append(pair)
        return 0.06 if pair == ("c", "d") else 0.01

    with monkeypatch.context() as patch:
        patch.setattr(mash_auto.shutil, "which", lambda exe: exe)
        patch.setattr(mash_auto, "_mash_distance", distance)
        summary = mash_auto.apply_mash_distance_defaults(
            plan, base_dir=tmp_path, sequence_file=seq, threshold=0.04, max_workers=1,
        )
    assert sorted(pairs) == list(combinations("abcd", 2))
    assert summary.computed == 2 and summary.enabled_ramax == 1
    tree = tree_utils.build_alignment_tree(plan, tmp_path)
    assert len(tree.root.children) == 3
    assert tree.root.round.mash_distance == 0.06
    assert tree.find("AncX").round.replace_with_ramax
    commands = planner.build_execution_plan(plan, tmp_path)
    assert [cmd.category for cmd in commands] == [
        "preprocess", "ramax", "hal2fasta", "blast", "align", "hal2fasta", "halmerge",
    ]
    assert commands[-1].command[2:] == ["mf/Anc0.hal", "mf/AncX.hal", "mf/out.hal"]

    async def check_canvas():
        app = PlanUIApp(plan, base_dir=tmp_path)
        async with app.run_test(size=(120, 36)) as pilot:
            await pilot.pause()
            assert [node.name for node in app.canvas._visible_nodes()] == [
                "Anc0", "AncX", "a", "b", "c", "d",
            ]

    asyncio.run(check_canvas())
    tree.root.round.replace_with_ramax = True
    tree.root.round.ramax_opts = ["--subtree-mode"]
    commands = planner.build_execution_plan(plan, tmp_path)
    assert [cmd.category for cmd in commands] == ["preprocess", "ramax", "hal2fasta", "halmerge"]
    assert commands[-1].command == ["cp", "mf/Anc0.hal", "mf/out.hal"]


def test_decimal_internal_labels_preserved_as_ancestor_names(tmp_path):
    seq = tmp_path / "posterior.txt"
    seq.write_text("(((a,b)0.98,c)0.87,(d,e)1);\n")
    plan = Plan(
        header=PrepareHeader(generated_by="cactus-prepare posterior.txt --outDir out", date=datetime.now()),
        out_seq_file=str(seq),
        rounds=[
            Round(name="R0", root="0.98", target_hal="out/0.98.hal", replace_with_ramax=False,
                  blast_step=parser._parse_line_to_step("cactus-blast js/1 seq out/0.98.paf.gz --root 0.98"),
                  align_step=parser._parse_line_to_step("cactus-align js/2 seq out/0.98.paf.gz out/0.98.hal --root 0.98")),
            Round(name="R1", root="0.87", target_hal="out/0.87.hal", replace_with_ramax=True,
                  ramax_opts=["--subtree-mode"]),
            Round(name="R2", root="Anc1", target_hal="out/Anc1.hal", replace_with_ramax=False,
                  blast_step=parser._parse_line_to_step("cactus-blast js/3 seq out/Anc1.paf.gz --root Anc1"),
                  align_step=parser._parse_line_to_step("cactus-align js/4 seq out/Anc1.paf.gz out/Anc1.hal --root Anc1")),
            Round(name="R3", root="Anc0", target_hal="out/Anc0.hal", replace_with_ramax=False,
                  blast_step=parser._parse_line_to_step("cactus-blast js/5 seq out/Anc0.paf.gz --root Anc0"),
                  align_step=parser._parse_line_to_step("cactus-align js/6 seq out/Anc0.paf.gz out/Anc0.hal --root Anc0")),
        ],
        hal_merges=parser._parse_command_lines([
            "cactus-halAppendSubtrees js/7 out/Anc0.hal out/0.87.hal out/0.98.hal out/Anc1.hal out/final.hal"
        ]),
    )
    tree = tree_utils.build_alignment_tree(plan, tmp_path)
    node_87 = tree.find("0.87")
    node_98 = tree.find("0.98")
    assert node_87 is not None and node_98 is not None
    assert node_98.parent is node_87
    # Integer label "1" is still treated as support value and gets BFS Anc1 name.
    assert tree.find("Anc1") is not None
    # Subtree-mode RaMAx at 0.87 absorbs 0.98 and prunes out/0.98.hal from halAppendSubtrees.
    commands = planner.build_execution_plan(plan, tmp_path)
    assert not any(c.round_name == "R0" for c in commands)
    halmerge_cmd = [c.command for c in commands if c.category == "halmerge"][0]
    assert "out/0.98.hal" not in halmerge_cmd
    assert "out/0.87.hal" in halmerge_cmd
