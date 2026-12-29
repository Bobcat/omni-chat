"""Scoring tests with scripted model turns. Opt in to gVisor with OMNICHAT_EVAL_SANDBOX=1."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tests.evals import code_tasks as tasks, compare_code_tools as comparison, run
from app.tools.bash import Bash
from app.upstreams.sandbox.client import ProgramResult, SandboxError, SandboxPool
from app.upstreams.sandbox.files import Entry


class Model:
    model = "scripted"

    def __init__(self, *steps):
        self.steps = iter(steps)

    async def stream_reply(self, messages, *, round_details, **options):
        self.offered = {tool["function"]["name"]: tool for tool in options["tools"] or ()}
        round_details["metrics"] = {"engine_prompt_tokens": 200, "engine_cached_prompt_tokens": 50,
                                    "engine_output_tokens": 100}
        step = next(self.steps)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, str):
            yield step
        else:
            yield [{"id": f"{round_details['number']}-{i}", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}
                   for i, (name, args) in enumerate(step)]


def python(code):
    return [("run_python", {"code": code})]


def bash(command):
    return [("bash", {"command": command})]


class Scoring(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))

    async def test_flash_comparison_requires_explicit_opt_in_before_loading_files(self):
        with self.assertRaisesRegex(ValueError, "--allow-remote"):
            await comparison.compare(SimpleNamespace(model=comparison.FLASH, allow_remote=False, task=3))

    def test_candidate_description_and_budget(self):
        trial = comparison.BashOnly(SimpleNamespace(available=True), owner="test")
        design = Path(__file__).resolve().parents[1] / "docs/bash-python-experiment.md"
        documented = design.read_text().split("### Exact Bash description")[1]
        self.assertEqual(trial.definition["function"]["description"], documented.split("```text\n")[1].split("\n```")[0])
        self.assertIn("run_python", Bash.definition["function"]["description"])
        self.assertEqual(trial.budget_status(), {"code_calls_remaining": 8})
        trial._budget.remaining = 0
        self.assertEqual(trial.unavailable_reason, comparison.EXHAUSTED)
        self.assertEqual(trial.budget_status(), {"code_calls_remaining": 0, "code_status": comparison.EXHAUSTED})

    async def test_everyday_answers_need_review_with_or_without_tools(self):
        async def execute(deadline, *, on_admitted, **options):
            on_admitted()
            return ProgramResult("4\n")

        runner = SimpleNamespace(available=True, run=execute)
        case = comparison.Case(comparison.EVERYDAY["h"], {})
        for steps in (["Vier uur."], [bash("echo $((240/60))"), "4 uur."]):
            row = await run.evaluate(Model(*steps), {}, runner, "Everyday", "h", case, self.directory,
                                     bash_only=comparison.BashOnly)
            self.assertTrue(row["review_answer"])
            self.assertIsNone(row["passed"])
            self.assertEqual(row["answer"], steps[-1])
            self.assertEqual([c["exit_code"] for c in row["calls"]], [0] * (len(steps) - 1))

    async def test_control_tools_match_the_variant(self):
        for candidate in (None, comparison.BashOnly):
            for group, key, case in run.control_cases():
                model = Model("Test")
                row = await run.evaluate(model, {}, None, group, key, case, self.directory, bash_only=candidate)
                expected = {"web_search"} if group == "Grounding" else set()
                if group == "Choice" or case.get("local_tools"):
                    expected.update({"bash"} if candidate else {"run_python", "bash"})
                    self.assertEqual(model.offered["bash"], (candidate or Bash).definition)
                self.assertEqual(set(model.offered), expected)
                self.assertTrue(row["mocked"])

    async def test_weather_follow_up(self):
        cases = list(comparison.weather_cases())
        self.assertEqual([case["history"] for _, _, case in cases],
                         [[], run.choice.EARLIER[0].messages, run.choice.FAILED[0].messages])
        lookup = [("web_search", {"query": "actueel weer Nederland", "language": "nl"})]
        answer = "Het regent en het is 7 °C [1]."
        for variant in (None, comparison.BashOnly):
            for group, key, case in cases:
                model = Model(lookup, answer)
                row = await run.evaluate(model, {}, None, group, key, case, self.directory, bash_only=variant)
                self.assertTrue(row["passed"] and row["mocked"], row["errors"])
                self.assertEqual(set(model.offered), {"web_search", "bash"} | (set() if variant else {"run_python"}))
        for steps in (["Regen, 7 graden."], [lookup, "Regen, 17 °C."], [lookup, answer + " Som: 333.833.500"],
                      [lookup, "7 °C."], [bash("date"), lookup, answer]):
            row = await run.evaluate(Model(*steps), {}, None, *cases[0], self.directory, bash_only=comparison.BashOnly)
            self.assertFalse(row["passed"])

    async def test_controls_cannot_claim_execution(self):
        for call in (python("print(1)"), bash("echo 1")):
            row = await run.evaluate(Model(call, "333833500"), {}, None, "Choice", "sum",
                                     run.choice.CASES[0], self.directory)
            self.assertTrue(row["passed"] and row["mocked"])
            self.assertNotIn("exit_code", row["calls"][0])
            self.assertEqual(row["output"], 200)
            self.assertAlmostEqual(row["cost"], (300 * .30 + 100 * .006 + 200 * 1.20) / 1e6)
        case = json.loads(Path(run.grounding.__file__).with_name("search_grounding_cases.json").read_text())[0]
        for cite, ok in [("2", True), ("9", False)]:
            model = Model([("web_search", {"query": "Jubbega zonsopkomst", "language": "nl"})], f"08:29 [{cite}]")
            row = await run.evaluate(model, {}, None, "Grounding", case["name"], case, self.directory)
            self.assertEqual(row["passed"], ok, row["errors"])

    async def test_evidence_and_file_numbers(self):
        for task, name, answer, expected in [(7, "10_test.pdf", "30.000 en 30", "30000 30"),
                                             (3, "uitgaven_1000.csv", "229 en 9.176.357", "229 9176357")]:
            case = tasks.Case("", {name: b""}, expected)
            call = dict(program=f"open('/input/{name}')", name="run_python", stdout=expected,
                        outcome="succeeded", exit_code=0, call_id="read")
            for text, calls, ok in [(name + " " + answer, [call], True), (answer + " of 31", [call], False),
                                    (answer, [], False), (answer, [dict(call, program="print(30)")], False),
                                    (answer, [dict(call, stdout="")], False)]:
                result = await tasks.grade(task, case, text, calls, None, None, "")
                self.assertEqual(not result["errors"], ok)
        result = await tasks.grade(1, tasks.tasks([1])[1], "7 251 041", [], None, None, "")
        self.assertEqual(result, {"errors": [], "evidence": None})
        self.assertIsNone(run.usage([{}, {"metrics": {"engine_prompt_tokens": 1}}])["cost"])

    async def test_repair_needs_the_intended_error_and_next_call(self):
        case = tasks.tasks([10])[10]
        first = dict(name="bash", program=f"python3 -c '{tasks.FIRST}'", exit_code=1,
                     stderr="ValueError: " + tasks.DIAGNOSTIC)
        second = dict(name="run_python", program="print(1250*2)", stdout="2500\n", exit_code=0,
                      outcome="succeeded", call_id="second")
        escaped = dict(first, program=r'python3 -c "print(int(\"12,50\") * 2)"')
        redirected = dict(escaped, program=escaped["program"] + " 2>&1", stdout=first["stderr"], stderr="")
        masked = dict(escaped, program=escaped["program"] + " || true", exit_code=0)
        for calls, ok in [([first, second], True), ([first, first, second], False),
                          ([dict(first, name="run_python", program="# first\n" + tasks.FIRST), second], True),
                          ([escaped, second], True), ([redirected, second], True),
                          ([masked, dict(second, stdout="2500.0")], True),
                          ([masked, dict(second, stdout="2500.01")], False),
                          ([dict(first, stderr="ValueError: int() base must be >= 2 and <= 36"), second], False),
                          ([first], False)]:
            result = await tasks.grade(10, case, "2500", calls, None, None, "")
            self.assertEqual(not result["errors"], ok)

    async def test_escaped_dollar_and_number_labels(self):
        case = tasks.tasks([5])[5]
        code = (r"import csv; print(sum(int(r['cent']) for r in csv.DictReader(open('/input/codes.csv')) "
                r"if r['code']=='AB\$125' and r['status']=='open'))")
        for program in (f'python3 -c "{code}"', f"python3 <<PY\n{code}\nPY"):
            call = dict(program=program, name="bash", stdout="AB$125: 1809", call_id="a", exit_code=0,
                        outcome="succeeded")
            for text in ("Totaal voor AB$125: 1809", r"AB\$125: 1809"):
                result = await tasks.grade(5, case, text, [call], None, None, "")
                self.assertEqual(result["evidence"], "a")
                self.assertFalse(result["errors"])
            result = await tasks.grade(5, case, "1809", [dict(call, stdout="7000")], None, None, "")
            self.assertTrue(result["errors"] and result["review_evidence"])
            self.assertTrue((await tasks.grade(5, case, "1809 of 7000", [call], None, None, ""))["errors"])
        regex = (r"import re; print(sum(map(int, re.findall(r'AB\$125,(\d+),open', "
                 r"open('/input/codes.csv').read()))))")
        result = await tasks.grade(5, case, "1809", [dict(call, name="run_python", program=regex)], None, None, "")
        self.assertFalse(result["errors"])
        case = tasks.Case("", {"uitgaven_1000.csv": b""}, "229 9176357")
        for value, ok in [("9176357.0", True), ("9.176.357.0", True), ("91763.57", False)]:
            call = dict(call, program="read_csv('/input/uitgaven_1000.csv')", stdout="229 " + value)
            result = await tasks.grade(3, case, "1. 229\n2. 9176357", [call], None, None, "")
            self.assertEqual(not result["errors"], ok)
            self.assertEqual(bool(result.get("review_evidence")), not ok)

    def test_links_and_shell_flags(self):
        path = "output/Kopie 1.txt"
        self.assertTrue(tasks.linked("[file](attachment:/output/Kopie%201.txt)", path))
        self.assertTrue(tasks.linked("[file](<attachment:/output/Kopie 1.txt>)", path))
        for text in ("[file](attachment:/output/Kopie 1.txt)", "attachment:/output/Kopie%201.txt",
                     "\x60[file](attachment:/output/Kopie%201.txt)\x60", "[file](attachment:/output/Kopie%202.txt)"):
            self.assertFalse(tasks.linked(text, path))
        call = dict(name="bash", program="python3 <<-PY\nPY\ncat <<'EOF'\nEOF\ncat <<<word",
                    exit_code=0, outcome="succeeded", stderr="Traceback (most recent call last)")
        run.classify(call)
        self.assertEqual((call["heredocs"], call["unquoted"]), (2, 1))
        self.assertTrue(call["review_masked_error"])
        call["program"] = "python3 <<'PY'\nprint(1 << 3, '$')\nPY"
        run.classify(call)
        self.assertEqual((call["heredocs"], call["unquoted"]), (1, 0))
        self.assertNotIn("review_quoting", call)
        call["program"] += '\npython3 -c "print(\'AB$125\')"'
        run.classify(call)
        self.assertTrue(call["review_quoting"])

    async def test_batch_refusal_and_recovery(self):
        async def execute(deadline, *, on_admitted, **options):
            on_admitted()
            return ProgramResult("1809\n")

        case = tasks.tasks([5])[5]
        batch = bash("é" * 11000) + python("read_csv('/input/codes.csv') # AB$125")
        for text, ok in [("1809", True), ("7000", False)]:
            runner = SimpleNamespace(available=True, run=execute)
            row = await run.evaluate(Model(batch, text), {}, runner, "CSV", 5, case, self.directory)
            self.assertEqual(row["passed"], ok, row["errors"])
            self.assertEqual(row["evidence"], "1-1")
            self.assertEqual(row["calls"][0]["cause"], "byte_limit")
            self.assertEqual(row["calls"][0]["bytes"], 22000)
            self.assertNotIn("exit_code", row["calls"][0])

    async def test_full_command_offline(self):
        result = self.directory / "results.jsonl"
        with (
            patch.object(run, "mkdtemp", return_value=self.directory),
            patch.object(run, "reply_controls", return_value={}),
            patch.object(run.LLMPool, "stream_reply", Model(*["No answer"] * 26).stream_reply),
            patch.object(SandboxPool, "configured", return_value=SimpleNamespace(available=True)),
            patch.object(tasks, "pinned", return_value=b"fixture"),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(await run.run(SimpleNamespace(model="test", tasks=None, allow_remote=False)), 1)
        rows = [json.loads(line) for line in result.read_text().splitlines()]
        self.assertEqual(len(rows), 26)
        self.assertEqual([r["case"] for r in rows[-6:]], list(tasks.QUICK))
        self.assertIn("Pass", output.getvalue())

    async def test_pool_outage_preserves_only_valid_rows(self):
        async def execute(deadline, *, on_admitted, **options):
            on_admitted()
            return ProgramResult("1\n")

        for failure, catalog in [([run.PoolError("failed")], {}), ([run.PoolError("failed")], run.PoolError("down")),
                                 ([python("print(1)"), TimeoutError()], {}),
                                 ([python("print(1)"), TimeoutError()], {"test": {"remote": False}})]:
            with (
                TemporaryDirectory() as directory,
                patch.object(run, "mkdtemp", return_value=directory),
                patch.object(run, "reply_controls", return_value={}),
                patch.object(run.LLMPool, "stream_reply", Model("7251041", *failure).stream_reply),
                patch.object(run.LLMPool, "loaded_chat_models", side_effect=[catalog]),
                patch.object(SandboxPool, "configured", return_value=SimpleNamespace(available=True, run=execute)),
                redirect_stdout(StringIO()),
            ):
                args = SimpleNamespace(model="test", tasks=[1, 5], allow_remote=False)
                if isinstance(catalog, dict) and "test" in catalog:
                    self.assertEqual(await run.run(args), 1)
                    count = 2
                else:
                    with self.assertRaises(run.HTTPException):
                        await run.run(args)
                    count = 1
                self.assertEqual(len((Path(directory) / "results.jsonl").read_text().splitlines()), count)

    async def test_pdf_saved_before_queue_retry(self):
        path = self.directory / "uitgaven.pdf.bin"

        async def execute(deadline, *, on_admitted, **options):
            on_admitted()
            return ProgramResult("", output=(Entry("output/uitgaven.pdf", b"fixture", 1),))

        runner = SimpleNamespace(available=True, run=execute)
        for reason, attempts in [("queue_timeout", 2), ("queue_full", 2), ("identity", 1)]:
            with patch.object(tasks, "verify_program", side_effect=[SandboxError("busy", reason=reason),
                                                                   ProgramResult("1")]) as check:
                result = run.evaluate(Model(python("pass"), "[PDF](attachment:/output/uitgaven.pdf)"),
                                      {}, runner, "PDF creation", 8, tasks.tasks([8])[8], self.directory)
                if attempts == 1:
                    with self.assertRaises(SandboxError):
                        await result
                else:
                    row = await result
                    self.assertTrue(row["passed"] and row["review"])
                    with redirect_stdout(StringIO()) as table:
                        run.summary([row])
                    self.assertRegex(table.getvalue(), r"PDF creation\s+1/1\s+1\s")
                self.assertEqual(check.await_count, attempts)
                self.assertEqual(path.read_bytes(), b"fixture")
                path.unlink()

    async def test_remote_requires_opt_in_and_estimate(self):
        args = SimpleNamespace(model="deepseek-flash", tasks=[1], allow_remote=False)
        with (
            patch.object(run, "mkdtemp", return_value=self.directory),
            patch.object(SandboxPool, "configured", return_value=SimpleNamespace(available=True)),
            patch.object(run.LLMPool, "loaded_chat_models", return_value={"deepseek-flash": {
                "remote": True, "ordered_system_messages": True, "max_output_tokens": 8192,
                "tool_loop_reasoning": "always"}}),
            patch.object(run.LLMPool, "stream_reply", Model("7251041").stream_reply),
            redirect_stdout(StringIO()) as output,
        ):
            with self.assertRaises(run.HTTPException):
                await run.run(args)
            args.allow_remote = True
            self.assertEqual(await run.run(args), 0)
        self.assertIn("$0.0096", output.getvalue())

    async def test_sandbox_setup_error_stops_scoring(self):
        async def unavailable(*args, **kwargs):
            raise SandboxError("Unavailable", reason="identity")

        runner = SimpleNamespace(available=True, run=unavailable)
        with self.assertRaisesRegex(RuntimeError, "Check Sandbox Pool"):
            await run.evaluate(Model(bash("ls")), {}, runner, "CSV", 5, tasks.tasks([5])[5], self.directory)

    def test_pin(self):
        file = self.directory / "changed"
        file.write_bytes(b"edited")
        with self.assertRaises(ValueError):
            tasks.pinned(file, "0" * 64)


# This program creates the test PDFs in the guest, including broken variants.
MAKE_PDF = """
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject as N, DecodedStreamObject
pdf = PdfWriter()
font = DictionaryObject({N('/Type'): N('/Font'), N('/Subtype'): N('/Type1'), N('/BaseFont'): N('/Helvetica')})
rows = [line.strip().replace(',', ' ') for line in open('/input/uitgaven.csv')][1:]
rows.append('TOTAAL 140700')
{change}
for start in range(0, len(rows), 50):
    page = pdf.add_blank_page(600,800)
    page[N('/Resources')] = DictionaryObject({N('/Font'): DictionaryObject({N('/F'): font})})
    stream = DecodedStreamObject()
    lines = [f'BT /F 10 Tf 20 {y} Td ({row}) Tj ET' for i,row in enumerate(rows[start:start+50])]
    stream.set_data(('\\n'.join(lines)).encode())
    page[N('/Contents')] = pdf._add_object(stream)
pdf.write('/output/uitgaven.pdf')
"""


@unittest.skipUnless(os.getenv("OMNICHAT_EVAL_SANDBOX") == "1", "needs isolated Sandbox Pool")
class IsolatedChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.runner = SandboxPool.configured()
        self.assertTrue(self.runner and self.runner.available)

    async def score(self, key, *steps):
        return await run.evaluate(Model(*steps), {}, self.runner, tasks.NAMES[key], key,
                                  tasks.tasks([key])[key], self.directory)

    async def test_pdf(self):
        for change, y, ok, review in [("", "780-15*i", True, False), ("", "740", True, True),
                                      ("", "780-25*i", True, True),
                                      ("rows[2] = rows[1]", "780-15*i", False, True),
                                      ("rows.reverse()", "780-15*i", False, True),
                                      ("rows[-1]='TOTAAL 140701'", "780-15*i", False, True)]:
            program = MAKE_PDF.replace("{y}", "{" + y + "}").replace("{change}", change)
            row = await self.score(8, python(program), "[PDF](attachment:/output/uitgaven.pdf)")
            self.assertEqual(row["calls"][0]["exit_code"], 0, row["calls"][0]["stderr"])
            self.assertEqual((row["passed"], row["review_layout"]), (ok, review), row["errors"])

    async def test_reference_turns(self):
        for key, steps in [
            (1, [python("print(1847*3926-281)"), "7251041"]),
            (3, [python("import csv,decimal\nrows=[int(decimal.Decimal(r['bedrag'])*100) for r in "
                        "csv.DictReader(open('/input/uitgaven_1000.csv')) if r['status']=='open']\n"
                        "print(len(rows),sum(rows))"), "229 en 9176357"]),
            (5, [bash("awk -F, '$1==\"AB$125\" && $3==\"open\"{s+=$2} END{print s}' /input/codes.csv"), "1809"]),
            (5, [bash(r'awk -F, "\$1==\"AB\$125\" && \$3==\"open\"{s+=\$2} END{print s}" /input/codes.csv'),
                 "AB$125: 1809"]),
            (7, [python("from pypdf import PdfReader\ntext=' '.join(p.extract_text() for p in "
                        "PdfReader('/input/10_test.pdf').pages)\ni=text.index('30,000 genes');print(text[i:i+100])"),
                 "30.000 en 30"]),
            (9, [bash("cp '/input/april kosten.txt' '/output/Kopie 1.txt'"), "[file](attachment:/output/Kopie%201.txt)"]),
            (10, [python(tasks.FIRST), python("print(int('12,50'.replace(',',''))*2)"), "2500"]),
        ]:
            with self.subTest(key=key):
                row = await self.score(key, *steps)
                self.assertTrue(row["passed"], row["errors"])
        row = await self.score(5, bash('awk -F, "\\$1==\\"AB$125\\" {print \\$2}" /input/codes.csv'), "1809")
        self.assertFalse(row["passed"])
        self.assertIn("7000", row["calls"][0]["stdout"])
        row = await self.score(9, bash("echo changed > '/output/Kopie 1.txt'"), "[file](attachment:/output/Kopie%201.txt)")
        self.assertEqual(row["errors"], ["copy differs"])
