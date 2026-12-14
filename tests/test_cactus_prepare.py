"""Regression tests using cactus-prepare outputs with machine-specific prefixes removed."""
import shlex
from datetime import timezone
from pathlib import Path

import pytest

from cax import command_prompt, config, parser, planner, resources, tree_utils
from cax.models import Plan

FIXTURES = Path(__file__).parent / "fixtures"
EXAMPLES = FIXTURES.parents[1] / "examples"


def _script(variant: str) -> str:
    if variant in {"legacy", "singular"}:
        text = (EXAMPLES / "cactus-prepare_example.txt").read_text(encoding="utf-8")
        if variant == "singular":
            text = text.replace("halAppendSubtree ", "/opt/bin/cactus-halAppendSubtree /js/11 ")
        return text
    return (FIXTURES / f"prepare-{variant}.txt").read_text(encoding="utf-8")


def _plan(variant: str, tmp_path: Path) -> Plan:
    source = (EXAMPLES / "evolverMammals.txt").read_text(encoding="utf-8")
    for name in ("evolverMammals.txt", "examples/evolverMammals.txt"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return parser.parse_prepare_script(_script(variant))


@pytest.mark.parametrize("variant", ["v3.1.4", "v4.0.0", "v4.0.0-novalidate"])
def test_generated_alignment_policy(tmp_path, variant):
    plan = _plan(variant, tmp_path)
    validate = variant == "v4.0.0"
    assert [rnd.root for rnd in plan.rounds] == ["Anc2", "mr", "Anc1", "Anc0"]
    assert plan.out_seq_file == f"{plan.out_dir}/evolverMammals.txt"
    assert plan.out_hal == ("nv/out.hal" if variant.endswith("novalidate") else "out2/evolverMammals.hal")
    assert plan.hal_merges[0].root == "Anc1"
    assert plan.hal_merges[0].log_file == f"{plan.out_dir}/logs/halAppend-Anc1.log"
    assert plan.preprocess[0].jobstore == f"{plan.jobstore}/0"
    assert all(r.blast_step.out_files == [f"{plan.out_dir}/{r.root}.paf.gz"] for r in plan.rounds)
    assert all(r.target_hal == f"{plan.out_dir}/{r.root}.hal" for r in plan.rounds)
    assert config.plan_from_yaml(config.plan_to_yaml(plan)) == plan
    old = config.plan_to_dict(plan)
    old.pop("out_hal")
    old.pop("jobstore")
    assert Plan.model_validate(old).out_hal is None

    for replace in (False, True):
        plan.rounds[0].replace_with_ramax = replace
        commands = planner.build_execution_plan(plan, tmp_path, thread_count=3, memory_limit_bytes=2**30)
        aligns = [cmd.command for cmd in commands if cmd.category == "align"]
        assert len(aligns) == 4 - int(replace)
        assert all(argv.count("--validate") == int(validate) for argv in aligns)
        if validate:
            assert all(argv[-1] == "--validate" for argv in aligns)
        assert not any({"tee", "2>&1", "|", "cactus-validate", "--noValidate"} & set(cmd.command)
                       for cmd in commands)
        assert all("--validate" not in cmd.command for cmd in commands if cmd.is_ramax)


@pytest.mark.parametrize("codec", ["--hdf5Codec zstd", "--hdf5Codec=lz4"])
def test_only_hal_writers_keep_codec(tmp_path, codec):
    text = _script("v4.0.0-codec").replace("--hdf5Codec zstd", codec)
    plan = parser.parse_prepare_script(text)
    assert plan.out_seq_file == "out/evolverMammals.txt"
    assert plan.out_hal == "out/out.hal"
    for cmd in planner.build_execution_plan(plan, tmp_path):
        if cmd.category in {"align", "halmerge"}:
            assert codec in cmd.shell_preview()
        else:
            assert not any(t.startswith("--hdf5Codec") or t == "zstd" for t in cmd.command)
    legacy = parser.parse_prepare_script(
        _script("legacy").replace("--hdf5InMemory >", f"--hdf5InMemory {codec} >")
    )
    cmd = next(c for c in planner.build_execution_plan(legacy, tmp_path) if c.category == "hal2fasta")
    assert cmd.command[-2:] == ["--outFaPath", "steps-output/Anc2.fa"]
    assert "hdf5Codec" not in cmd.shell_preview()
    assert "zstd" not in cmd.command
    assert "HAL/RaMAx" in command_prompt.codec_notice(codec)


@pytest.mark.parametrize("variant", ["legacy", "singular", "v3.1.4", "v4.0.0", "v4.0.0-batch"])
@pytest.mark.parametrize("root", ["Anc0", "Anc1"])
@pytest.mark.parametrize("subtree", [False, True], ids=["node", "subtree"])
def test_ramax_merge_matrix(tmp_path, variant, root, subtree):
    plan = _plan(variant, tmp_path)
    target = next(r for r in plan.rounds if r.root == root)
    target.replace_with_ramax = True
    if subtree:
        target.ramax_opts.append("--subtree-mode")
    commands = planner.build_execution_plan(plan, tmp_path)
    assert [cmd.step.root for cmd in commands if cmd.is_ramax] == [root]
    assert not any("--subtree-mode" in cmd.command for cmd in commands)
    # Node mode keeps Cactus work on descendants, but the RaMAx HAL already
    # includes them. Subtree mode also absorbs the work itself.
    assert any(cmd.category == "align" and cmd.step.root == "mr" for cmd in commands) != subtree
    merges = [c for c in commands if c.category in {"halmerge", "other"}]
    if variant in {"legacy", "singular"}:
        assert [c.step.root for c in merges] == ([] if root == "Anc0" else ["Anc1", "Anc2"])
        assert all(Path(c.command[0]).name.endswith("halAppendSubtree") for c in merges)
        assert all(c.step.out_files[0] == plan.out_hal for c in merges)
    elif root == "Anc0":
        assert [c.command for c in merges] == [["cp", target.target_hal, plan.out_hal]]
        assert merges[0].step.out_files == [plan.out_hal]
        assert merges[0].step.jobstore is None
    elif variant.endswith("batch"):
        assert [c.command for c in merges] == [
            ["cactus-halAppendSubtrees", "js/13", "out/Anc0.hal", "out/Anc1.hal",
             "out/Anc2.hal", "out/Anc0.hal.append.0"],
            ["cp", "out/Anc0.hal.append.0", "out/evolverMammals.hal"],
            ["rm", "-f", "out/Anc0.hal.append.0"],
        ]
    else:
        assert [c.command for c in merges] == [
            ["cactus-halAppendSubtrees", "jobstore2/13", "out2/Anc0.hal", "out2/Anc1.hal",
             "out2/Anc2.hal", "out2/evolverMammals.hal"]
        ]


def test_empty_middle_batch_and_cleanup(tmp_path):
    plan = _plan("v4.0.0-batch", tmp_path)
    assert [s.root for s in plan.hal_merges] == ["Anc1", "mr", None]
    assert plan.hal_merges[0].out_files[-1] == plan.hal_merges[1].out_files[0] == "out/Anc0.hal.append.0"
    assert plan.hal_merges[2].kind == "other" and not plan.hal_merges[2].out_files
    original = [c.command for c in planner.build_execution_plan(plan, tmp_path)]
    assert original[-3:] == [shlex.split(s.raw) for s in plan.hal_merges]

    prefix = _script("v4.0.0-batch").split("## HAL merging")[0]
    plan = parser.parse_prepare_script(prefix + """## HAL merging
cactus-halAppendSubtrees js/1 out/Anc0.hal out/Anc1.hal out/Anc0.hal.append.0
cactus-halAppendSubtrees js/2 out/Anc0.hal.append.0 out/mr.hal out/Anc0.hal.append.1
rm -f out/Anc0.hal.append.0
cactus-halAppendSubtrees js/3 out/Anc0.hal.append.1 out/Anc2.hal out/evolverMammals.hal
rm -f out/Anc0.hal.append.1
rm -f out/unrelated.hal.append.1
""")
    tree = tree_utils.build_alignment_tree(plan, tmp_path)
    tree.find("Anc1").round.replace_with_ramax = True
    merged = [c.command for c in planner.build_execution_plan(plan, tmp_path)
              if c.category in {"halmerge", "other"}]
    assert merged[1] == ["cp", "out/Anc0.hal.append.0", "out/Anc0.hal.append.1"]
    assert merged[3][2:] == ["out/Anc0.hal.append.1", "out/Anc2.hal", plan.out_hal]
    assert [argv[0] for argv in merged] == [
        "cactus-halAppendSubtrees", "cp", "rm", "cactus-halAppendSubtrees", "rm", "rm",
    ]
    tree.root.round.replace_with_ramax = True
    collapsed = [c.command for c in planner.build_execution_plan(plan, tmp_path)
                 if c.category in {"halmerge", "other"}]
    assert collapsed == [
        ["cp", "out/Anc0.hal", plan.out_hal],
        ["rm", "-f", "out/unrelated.hal.append.1"],
    ]


@pytest.mark.parametrize("pipe", ["2>&1 |", "|&", "|"])
@pytest.mark.parametrize("append", ["", "-a "])
def test_shell_logging_and_named_options(pipe, append):
    plan = parser.parse_prepare_script(f"""## generated by : /opt/bin/cactus-prepare in --outDir=x --outSeqFile=x/seq --outHal=x/final.hal --jobstore=file:/store
## date : 2026-11-09T00:00:00Z
## Preprocessor
# preprocessor comment
## Another ordinary comment
/opt/bin/cactus-preprocess file:/store/0 in x/seq --logFile=x/pre.log
## Alignment
### Round 0
/opt/bin/cactus-blast /store/1 x/seq x/a.paf.gz --root=a --logfile=x/blast.log
/opt/bin/cactus-align /store/2 x/seq x/a.paf.gz x/a.hal --root=a --validate --extra x/in.hal
## HAL merging
## Note: this comment does not start a new section.
/opt/bin/cactus-halAppendSubtrees /store/3 x/a.hal x/mr.hal x/final.hal {pipe} tee {append}'x/log files/halAppend-mr.log'
""")
    assert plan.header.date.tzinfo == timezone.utc
    assert (plan.out_dir, plan.out_seq_file, plan.out_hal, plan.jobstore) == (
        "x", "x/seq", "x/final.hal", "file:/store",
    )
    assert plan.preprocess[0].log_file == "x/pre.log"
    assert plan.preprocess[0].jobstore == "file:/store/0"
    assert plan.rounds[0].blast_step.log_file == "x/blast.log"
    assert plan.rounds[0].root == "a"
    assert plan.rounds[0].target_hal == "x/a.hal"
    assert plan.rounds[0].align_step.out_files == ["x/a.hal"]
    step = plan.hal_merges[0]
    assert (step.root, step.log_file, step.jobstore) == ("mr", "x/log files/halAppend-mr.log", "/store/3")
    assert "tee" not in step.raw
    tokens = shlex.split("cmd | tee -a log | next")
    assert parser._strip_trailing_tee_logging(tokens) == (tokens, None)


def test_unknown_sections_do_not_inherit_previous_kind():
    text = _script("v4.0.0")
    text = text.replace("## Alignment", "## Validation\ncactus-validate js/check in.hal\n## Alignment")
    with pytest.warns(UserWarning, match="Validation"):
        plan = parser.parse_prepare_script(text + "## Validation\nfuture-tool result.hal\n")
    assert len(plan.preprocess) == len(plan.hal_merges) == 1
    assert len(plan.rounds) == 4
    assert parser._extract_jobstore(["tool", "file:/jobs/1"], "/jobs") == "file:/jobs/1"
    assert parser._extract_jobstore(["tool", "jobstore/1"]) == "jobstore/1"
    assert parser._extract_jobstore(["tool", "--jobStore=/jobs/2"]) == "/jobs/2"
    assert parser._extract_jobstore(["tool", "--jobstore", "file:/jobs/3"]) == "file:/jobs/3"
    for data in ["x.hal", "x.fa", "x.fa.gz", "x.paf.gz", "x.hal.append.3", "x.txt"]:
        assert parser._extract_jobstore(["cactus-align", data]) is None


def test_resource_caps_only_for_known_toil_commands():
    for name in ("cactus", "cactus-validate", "cactus-halAppendSubtrees", "cactus-align"):
        argv = planner._apply_cactus_resource_limits(
            [f"/opt/bin/{name}", "/jobs/2", "--defaultMemory=48Gi", "--maxMemory", "32Gi"],
            thread_count=4, memory_limit_bytes=16 * 2**30,
        )
        assert "--defaultMemory=16Gi" in argv
        assert argv[argv.index("--maxMemory") + 1] == "16Gi"
        assert argv[argv.index("--maxCores") + 1] == "4"
    for name in ("cactus-unknown", "cactus-prepare", "hal2fasta", "halAppendSubtree", "rm", "cp"):
        argv = [name, "in.hal"]
        assert planner._apply_cactus_resource_limits(argv, thread_count=8, memory_limit_bytes=2**30) == argv
    with pytest.raises(resources.ResourceLimitError):
        planner._apply_cactus_resource_limits(
            ["cactus-align", "/jobs/2", "--maxMemory", "not-a-size", "--defaultMemory", "8Gi"],
            thread_count=None, memory_limit_bytes=None,
        )


def test_non_hal_outhal_suffix_preserved_in_single_and_batched_merges(tmp_path):
    single = _script("v4.0.0").replace("evolverMammals.hal", "evolverMammals.out")
    plan = parser.parse_prepare_script(single)
    assert plan.out_hal.endswith("evolverMammals.out")
    assert plan.hal_merges[0].out_files[-1].endswith("evolverMammals.out")

    # Without RaMAx, must keep cactus-halAppendSubtrees intact (never turn into cp).
    cmds = [c.command for c in planner.build_execution_plan(plan, tmp_path) if c.category == "halmerge"]
    assert len(cmds) == 1
    assert cmds[0][0] == "cactus-halAppendSubtrees"
    assert cmds[0][-1].endswith("evolverMammals.out")

    # Batched merge with non-.hal final output.
    batched = _script("v4.0.0-batch").replace("evolverMammals.hal", "evolverMammals.out")
    bplan = parser.parse_prepare_script(batched)
    assert bplan.hal_merges[1].out_files[-1].endswith("evolverMammals.out")
    bcmds = [c.command for c in planner.build_execution_plan(bplan, tmp_path) if c.category in {"halmerge", "other"}]
    assert [argv[0] for argv in bcmds] == ["cactus-halAppendSubtrees", "cactus-halAppendSubtrees", "rm"]
    assert bcmds[1][-1].endswith("evolverMammals.out")

    # Root RaMAx on batched non-.hal output must collapse to cp Anc0.hal -> evolverMammals.out.
    for entry in bplan.rounds:
        if entry.root == "Anc0":
            entry.replace_with_ramax = True
    rcmds = [c.command for c in planner.build_execution_plan(bplan, tmp_path) if c.category in {"halmerge", "other"}]
    assert len(rcmds) == 1
    assert rcmds[0][0] == "cp"
    assert rcmds[0][1].endswith("Anc0.hal")
    assert rcmds[0][2].endswith("evolverMammals.out")


def test_non_toil_command_under_jobstore_prefix_is_not_treated_as_jobstore():
    assert parser._extract_jobstore(["custom-tool", "/jobs/readme.md"], "/jobs") is None
    assert parser._extract_jobstore(["custom-tool", "/jobs"], "/jobs") is None
    assert parser._extract_jobstore(["cactus-align", "/jobs/custom"], "/jobs") == "/jobs/custom"


def test_ramax_uses_derived_leaf_only_seqfile_and_materializes_idempotently(tmp_path):
    plan = parser.parse_prepare_script(_script("v4.0.0"))
    out_dir = tmp_path / plan.out_dir
    out_dir.mkdir(parents=True)
    out_seq = tmp_path / plan.out_seq_file
    tree_line = (
        "((simHuman_chr6:0.144,(simMouse_chr6:0.084,simRat_chr6:0.091)mr:0.271)Anc1:0.020,"
        "(simCow_chr6:0.189,simDog_chr6:0.163)Anc2:0.032)Anc0;"
    )
    out_seq.write_text(
        "\n".join([
            "# cactus-prepare annotated seqfile",
            tree_line,
            "*simHuman_chr6 out/simHuman_chr6.fa",
            "simCow_chr6 out/simCow_chr6.fa",
            "simDog_chr6 out/simDog_chr6.fa",
            "simMouse_chr6 out/simMouse_chr6.fa",
            "simRat_chr6 out/simRat_chr6.fa",
            "mr out/mr.fa.gz",
            "Anc2 out/Anc2.fa.gz",
            "Anc1 out/Anc1.fa.gz",
            "Anc0 out/Anc0.fa.gz",
        ]) + "\n",
        encoding="utf-8",
    )

    mr_round = next(r for r in plan.rounds if r.root == "mr")
    mr_round.replace_with_ramax = True
    commands = planner.build_execution_plan(plan, tmp_path)
    ramax_cmd = next(c for c in commands if c.is_ramax)
    expected_rel = planner.ramax_seqfile_path(plan)
    assert expected_rel.endswith("evolverMammals.ramax.txt")
    assert ramax_cmd.command[ramax_cmd.command.index("-i") + 1] == expected_rel
    # build_execution_plan itself remains pure (does not write files).
    assert not (tmp_path / expected_rel).exists()

    written = planner.ensure_ramax_seqfile(plan, base_dir=tmp_path)
    assert written == (tmp_path / expected_rel).resolve()
    lines = written.read_text(encoding="utf-8").splitlines()
    assert lines[0] == tree_line
    assert lines[1:] == [
        "simHuman_chr6 out/simHuman_chr6.fa",
        "simCow_chr6 out/simCow_chr6.fa",
        "simDog_chr6 out/simDog_chr6.fa",
        "simMouse_chr6 out/simMouse_chr6.fa",
        "simRat_chr6 out/simRat_chr6.fa",
    ]
    # Idempotent rewrite preserves inode and mtime_ns.
    stat_before = written.stat()
    assert planner.ensure_ramax_seqfile(plan, base_dir=tmp_path) == written
    stat_after = written.stat()
    assert (stat_after.st_ino, stat_after.st_mtime_ns) == (stat_before.st_ino, stat_before.st_mtime_ns)
