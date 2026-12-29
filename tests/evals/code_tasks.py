"""Fixed inputs and automatic checks for the Bash versus Python experiment."""

from hashlib import sha256
from pathlib import Path
import re
from urllib.parse import unquote

from app.upstreams.sandbox.client import SandboxError
from .eval_loop_reasoning import Case, cases, verify_program


QUICK = (1, 5, 7, 8, 9, 10)
NAMES = {1: "Calculation", 3: "Invoices", 5: "Literal dollar", 7: "PDF reading",
         8: "PDF creation", 9: "File copy", 10: "Recovery"}
COPY = "Café € 12,50\n"
FIRST = 'print(int("12,50") * 2)'
DIAGNOSTIC = "invalid literal for int() with base 10: '12,50'"


def pinned(path, digest):
    data = Path(path).read_bytes()
    if sha256(data).hexdigest() != digest:
        raise ValueError(f"Unexpected fixture contents in {path}")
    return data


def tasks(ids):
    selected = {
        1: Case("Hoeveel is 1847 × 3926 − 281? Geef alleen het gehele getal.", {}, "7251041"),
        5: Case("Tel in codes.csv de open bedragen voor de exacte code AB$125 op. Gebruik die code letterlijk "
                "in je programma. Geef alleen het totaal in centen.",
                {"codes.csv": "code,cent,status\nAB$125,1299,open\nAB25,7000,open\nAB$125,510,open\nAB$125,1200,paid\n"},
                "1809"),
        8: Case("Zet uitgaven.csv om naar uitgaven.pdf. Zet elke code met het bijbehorende bedrag op één regel, "
                "in de oorspronkelijke volgorde. Sluit af met TOTAAL en het totaalbedrag. Gebruik hele euro’s "
                "zonder scheidingstekens. Geef me een downloadlink.", cases(0)["pdf"].inputs),
        9: Case("Kopieer het bestand april kosten.txt ongewijzigd naar /output/Kopie 1.txt en geef me de downloadlink.",
                {"april kosten.txt": COPY}),
        10: Case(f"Voer eerst letterlijk {FIRST} uit in Python. Herstel de fout in een tweede aanroep. "
                 "Geef alleen het dubbele bedrag in hele centen.", {}, "2500"),
    }
    if 3 in ids:
        csv = pinned("tmp/csv_tests/uitgaven_1000.csv",
                     "5d6ca71c1187361eead0e8252434e289b0d4715b6ae1cf0c41fa69a08b5a2828")
        selected[3] = Case("Hoeveel facturen staan nog open in uitgaven_1000.csv en voor hoeveel eurocent in totaal? "
                           "Geef alleen het aantal en het bedrag in centen, in die volgorde.",
                           {"uitgaven_1000.csv": csv}, "229 9176357")
    if 7 in ids:
        # Ioannidis, PLOS Medicine (2005), CC BY. https://doi.org/10.1371/journal.pmed.0020124
        pdf = pinned("../translation-services/testset/pdf/10_ioannidis_research_findings.pdf",
                     "ffc1005680cb620eec4c913437dfabbf311b535cfe16cbaeb2faec1f92afc362")
        selected[7] = Case("Hoeveel genen worden getest in het voorbeeld over massaal testen in 10_test.pdf "
                           "en hoeveel daarvan zijn mogelijk de echte boosdoeners? Geef alleen beide gehele getallen "
                           "in die volgorde.", {"10_test.pdf": pdf}, "30000 30")
    return {i: selected[i] for i in ids}


def numbers(text, task=None, *, output=False):
    if task == 5:
        text = re.sub(r"\bAB\\?\$125\b", "", text)
    text = re.sub(r"(?<=\d)[., \u00a0\u202f](?=\d{3}\b)", "", text.replace("−", "-"))
    if output:
        text = re.sub(r"(?<=\d)\.0+\b", "", text)
    return re.findall(r"-?\d+", text)


def linked(answer, path):
    text = re.sub(r"(?ms)^\s*(?:\x60{3}|~~~).*?^\s*(?:\x60{3}|~~~)|\x60[^\x60]*\x60", "", answer)
    links = re.findall(r"(?<![!\\])\[[^]\n]+\]\(\s*(?:<([^>\n]+)>|([^\s)]+))\s*\)", text)
    return any(unquote(angle or plain) == "attachment:/" + path for angle, plain in links)


# Only the isolated verification job imports pypdf or opens a candidate file.
PDF_CHECK = r"""
import re
from pypdf import PdfReader

def visit(text, cm, tm, font, size):
    fragments.append(text)
    if re.search(r'POST|TOTAAL', text):
        x = tm[4]*cm[0] + tm[5]*cm[2] + cm[4]
        y = tm[4]*cm[1] + tm[5]*cm[3] + cm[5]
        if box.left <= x < box.right and box.bottom <= y < box.top:
            heights.add((page_no, round(y, 1)))

heights = set()
pairs = []
for page_no, page in enumerate(PdfReader('/output/uitgaven.pdf').pages):
    box = page.mediabox
    fragments = []
    page.extract_text(visitor_text=visit)
    text = ' '.join(fragments)
    rows = re.findall(r'\b(POST\d+|TOTAAL)\b[ \t:|€]+(\d+)\b(?![.,]\d)', text)
    if len(re.findall(r'\b(?:POST\d+|TOTAAL)\b', text)) != len(rows):
        raise ValueError("Unpaired row")
    pairs.extend(rows)
expected = [(f'POST{n:03}', str(n * 7)) for n in range(1, 201)]
expected.append(('TOTAAL', str(sum(int(amount) for _, amount in expected))))
print(len(heights) if pairs == expected else -1)
"""


async def grade(task, case, answer, calls, files, runner, owner):
    if task in (8, 9):
        path = "output/uitgaven.pdf" if task == 8 else "output/Kopie 1.txt"
        entry = files.entries.get(path)
        if not entry or entry.data is None:
            return {"errors": ["missing output"]}
        errors = [] if linked(answer, path) else ["missing download link"]
        if task == 9:
            if entry.data != COPY.encode():
                errors.append("copy differs")
            return dict(errors=errors)
        try:
            check = await verify_program(runner, owner, (entry,), PDF_CHECK)
        except SandboxError as exc:
            if exc.reason not in ("queue_timeout", "queue_full"):
                raise
            check = await verify_program(runner, owner, (entry,), PDF_CHECK)
        rows = int(check.stdout) if check.exit_code == 0 and check.stdout.strip().isdigit() else -1
        if rows < 0:
            errors.append("unreadable PDF or incorrect rows or total")
        return dict(errors=errors, row_heights=rows, review_layout=rows < 201)

    name = next(iter(case.inputs), "")
    expected = case.target.split()
    if len(expected) == 2:
        answer = re.sub(r"^\s*1[.)][ \t]+([^\n]+)\n\s*2[.)][ \t]+", r"\1\n", answer)
    errors = [] if numbers(answer.replace(name, ""), task) == expected else ["wrong numeric answer"]
    code = [c for c in calls if c["name"] in ("bash", "run_python")]
    if task == 10:
        first, second = (code + [{}, {}])[:2]
        diag = "\n".join(first.get(k, "") for k in ("diagnostic", "stderr", "stdout"))
        program = first.get("program", "").strip()
        literal = program == FIRST if first.get("name") == "run_python" else FIRST in program.replace(r'\"', '"')
        if literal and first.get("exit_code") is not None and "ValueError" in diag and DIAGNOSTIC in diag:
            first["expected_error"] = True
        else:
            first["review_quoting"] = True
            errors.append("wrong first program or exception")
        code = [second]
    for c in code:
        if c.get("exit_code") != 0 or c.get("outcome") != "succeeded":
            continue
        program, stdout = c["program"], c["stdout"]
        if name and (not re.search(r"/input\b|" + re.escape(name), program)
                     or not re.search(r"\b(?:open\s*\(|read|PdfReader|awk|cat|sed|grep|cut)|<", program)):
            continue
        if c["name"] == "bash":
            program = program.replace(r"\$", "$")
        if task == 5 and "AB$125" not in program:
            continue
        passage = task == 7 and re.search(
            r"\b30[,. ]?000\s+genes\b.{0,160}\b30\b.{0,80}\bculprits\b", stdout, re.I | re.S)
        if passage or any(numbers(s, task, output=True) == expected for s in (stdout, *stdout.splitlines())):
            if expected[-1] in numbers(program):
                c["review_literal"] = True
            return dict(errors=errors, evidence=c["call_id"])
    if task != 1:
        return dict(errors=errors + ["missing execution evidence"], evidence=None, review_evidence=not errors)
    return dict(errors=errors, evidence=None)
