import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from narration_text import KOKORO_CHUNK_LIMIT, OPENAI_CHUNK_LIMIT, prepare_narration_text


ROOT = Path(__file__).resolve().parents[1]
VECTORS = ROOT / "tools" / "pipeline-vectors.json"
INPUT_CAP = 400 * 1024   # app.MAX_INPUT, the largest source a Narration job accepts
CLEANUP_SECONDS = 10
CLEAN_STDIN = ("import sys\n"
               "from narration_text import KOKORO_CHUNK_LIMIT, prepare_narration_text\n"
               "sys.stdout.write(prepare_narration_text(sys.stdin.read(), KOKORO_CHUNK_LIMIT).cleaned)\n")


class NarrationTextTests(unittest.TestCase):
    def test_android_reference_cases(self):
        corpus = json.loads(VECTORS.read_bytes())
        self.assertEqual(len(corpus["cases"]), 24)
        self.assertEqual(KOKORO_CHUNK_LIMIT, corpus["_meta"]["kokoro_chunk_limit"])
        for case in corpus["cases"]:
            with self.subTest(case=case["name"]):
                result = prepare_narration_text(case["input"], KOKORO_CHUNK_LIMIT)
                self.assertEqual(result.cleaned, case["cleaned"])
                self.assertEqual(result.chunks, case["chunks"])
                self.assertEqual(result.words, len(case["cleaned"].split()))

    def test_long_document_groups_two_or_eight_paragraphs_per_full_chunk(self):
        cases = json.loads(VECTORS.read_bytes())["cases"]
        document = next(case for case in cases if case["name"] == "long-document")
        kokoro = prepare_narration_text(document["input"], KOKORO_CHUNK_LIMIT)
        openai = prepare_narration_text(document["input"], OPENAI_CHUNK_LIMIT)
        self.assertEqual((KOKORO_CHUNK_LIMIT, OPENAI_CHUNK_LIMIT), (1000, 3600))
        self.assertEqual((kokoro.words, openai.words), (888, 888))
        pairs = document["chunks"]
        self.assertEqual(kokoro.chunks, pairs)
        self.assertEqual(openai.chunks, ["\n\n".join(pairs[:4]), "\n\n".join(pairs[4:])])

    def test_cleanup_stays_fast_on_a_capped_line_that_nearly_matches(self):
        # A separate process bounds the wait, because a regex stuck backtracking holds the GIL.
        units = {"unclosed brackets": "[", "empty links": "[](", "link openers": "[a](",
                 "hyphenated words": "a-"}
        cases = {}
        for name, unit in units.items():
            line = unit * (INPUT_CAP // len(unit))
            cases[name] = (line, line)   # no whole link, table rule or ".md" name to clean
        cases["spaced table row"] = ("|" + " " * (INPUT_CAP - 2) + "x", "x.")
        for name, (line, cleaned) in cases.items():
            with self.subTest(case=name):
                try:
                    result = subprocess.run(
                        [sys.executable, "-B", "-c", CLEAN_STDIN], cwd=ROOT, input=line,
                        capture_output=True, text=True, timeout=CLEANUP_SECONDS)
                except subprocess.TimeoutExpired:
                    self.fail(f"cleaning {len(line)} characters took over {CLEANUP_SECONDS} s")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, cleaned)

    def test_generator_reproduces_reference_with_only_standard_library_and_no_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "checkout"
            tools = root / "tools"
            tools.mkdir(parents=True)
            for module in ROOT.glob("*.py"):
                shutil.copy2(module, root)
            script = "generate_pipeline_vectors.py"
            shutil.copy2(ROOT / "tools" / script, tools)
            output = Path(directory) / "vectors.json"
            before = set(root.rglob("*"))
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", f"tools/{script}"], cwd=root,
                env={**os.environ, "LECTOR_RESUME": "1", "VECTORS_OUT": str(output)},
                capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(output.read_bytes(), VECTORS.read_bytes())
            self.assertEqual(set(root.rglob("*")), before)
