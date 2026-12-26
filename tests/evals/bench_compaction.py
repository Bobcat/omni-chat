"""Offline Auto history estimates. See docs/compaction-token-estimates.md."""

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from statistics import median


def thirds(text):
    return (len(text.encode()) + 2) // 3


def density(text):
    return max(thirds(text), len(re.findall(r"[0-9]|[^\w\s]", text)))


def digit_pairs(text):
    units = len(re.findall(r"\d{1,2}|[^\w \t]{1,2}", text))
    return (len(text.encode()) + 4 * units + 4) // 5


def fallback(text):
    """Count each digit and each pair or singleton of symbols as a unit."""
    units = len(re.findall(r"\d|[^\w \t]{1,2}", text))
    return (len(text.encode()) + 4 * units + 4) // 5


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def estimate(header, messages, count):
    # Count raw contents once, without the escaping of the outer transport.
    return thirds(header) + sum(
        thirds(compact({**m, "content": ""})) + count(m["content"]) for m in messages
    )


def report(name, rows):
    # Rows are (prediction, observation, threshold) for the same request.
    errors = sorted(p - a for p, a, _ in rows)
    abs_errors = sorted(map(abs, errors))
    print(f"{name:23} n={len(rows):4}  med={median(abs_errors):6g}  "
          f"p95={abs_errors[(95 * len(rows) - 1) // 100]:5}  "
          f"range={errors[0]:+6}..{errors[-1]:+6}  "
          f"cross={sum(a > t for _, a, t in rows):3}  "
          f"miss={sum(p <= t < a for p, a, t in rows):3}  "
          f"early={sum(a <= t < p for p, a, t in rows):3}  "
          f"median predicted/actual={median(p for p, _, _ in rows):g}/{median(a for _, a, _ in rows):g}")


def digest(value):
    return hashlib.sha256(compact(value).encode()).hexdigest()


def recorded(root):
    def load(name):
        return json.loads((root / name).read_text())

    def trials(name):
        with (root / f"{name}.jsonl").open() as f:
            yield from (r for r in map(json.loads, f) if r.get("steps"))

    # Two distinct instruction formats, depending on clock placement.
    headers = {}
    for model in ("glimmer", "pilot"):
        for access in ("off", "on"):
            req = load(f"diagnostic-{model}-full-{access}.json")["request"]
            key = digest(req["instructions"]), digest(req["tools"])
            headers[key] = (req["instructions"] + compact(req["tools"]),
                            [m for m in req["messages"] if m["role"] == "system"])

    cases = load("cases.json")
    fillers = {n: load(f"gemma035/filler-{n}.json") for n in (180, 290)}
    standard = {r["case"] for r in trials("glimmer")}
    profiles = {
        "Qwen high": ["high", "remaining/qwen38"], "Qwen off": ["off"],
        "Glimmer": ["glimmer"], "Qwen 4": ["qwen4/qwen4"], "Inkling": ["remaining/inkling"],
        "Muse": ["remaining/muse"], "DeepSeek": ["remaining/deepseek"],
        "Gemma on": ["gemma035/gemma", "gemma035/gemma180"],
        "Gemma off": ["gemma035/gemmaOff", "gemma035/gemma290Off"],
    }
    fixture_ids = {digest([cases, filler]): n for n, filler in fillers.items()}
    groups = defaultdict(list)
    rejected = []
    savings = []
    assert len(standard) == 26
    for profile, files in profiles.items():
        pairs = {}
        for file in files:
            info = load(f"{file}.json")
            size = fixture_ids[info["fixtures"]]
            # The remote run used a configured window outside the vLLM settings.
            window = info["settings"]["vllm_max_model_len"]
            if window is None:
                assert info["model"] == "deepseek-flash"
                window = 262144
            for r in trials(file):
                if r["case"] in standard and r["condition"] in ("full-off", "placeholder-on"):
                    group = pairs.setdefault((r["case"], size, window), {})
                    assert r["condition"] not in group
                    group[r["condition"]] = r
        for (case, size, window), pair in pairs.items():
            full, short = pair["full-off"], pair["placeholder-on"]
            i = int(case[-2:]) - 1
            item = cases[i]
            history = list(fillers[size][i]) if case[1] == "L" else []
            history.insert(0 if full["position"] == "first" else len(history), item[case[0].lower()])
            question = item["question"] if case[0] == "A" else "Doe voor orders.csv over 2025 hetzelfde als voor 2024."

            def predict(record, count):
                step = record["steps"][0]
                header, clock = headers[step["instructions"], step["tools_hash"]]
                messages = [m for turn in history for m in turn["messages"]]
                if record is short:
                    messages = [{**m, "content": "[Tool succeeded. Result omitted.]"}
                                if m["role"] == "tool" else m for m in messages]
                return estimate(header, messages + clock + [{"role": "user", "content": question}], count)

            # The input budget is available before inference. Read usage only for scoring.
            ceiling = window - full["steps"][0]["cap"]
            base, guess, after = predict(full, thirds), predict(full, fallback), predict(short, fallback)
            if full["initial"] is None:
                assert full["error"] == "context_limit_exceeded"
                rejected.append((base, guess, ceiling))
                continue
            assert full["steps"][0]["metrics"]["engine_context_window"] == window
            actual = full["initial"]
            trigger = min(.7 * window, ceiling)
            groups["bytes/3"].append((base, actual, trigger))
            groups["fallback"].append((guess, actual, trigger))
            groups["fixed Placeholder+On"].append((after, short["initial"], .4 * window))
            groups["fallback 60%"].append((guess, actual, min(.6 * window, ceiling)))
            groups["fallback ceiling"].append((guess, actual, ceiling))
            if case[1] == "L":
                groups[profile].append((guess, actual, trigger))
                savings.append((guess - after) - (actual - short["initial"]))

    print("Recorded first prompts")
    assert len(rejected) == 26 and len(groups["fallback"]) == 234 and len(savings) == 117
    print("Rejected, predicted above ceiling", len(rejected),
          *(sum(r[c] > r[2] for r in rejected) for c in (0, 1)))
    for name, rows in groups.items():
        report(name, rows)
    print("Savings, N / median abs / min / max", len(savings), median(map(abs, savings)),
          min(savings), max(savings))


# Synthetic conversations. Render only local templates. No model or program runs.
TOOLS = [{"type": "function", "function": {"name": "run_python", "description": "Run Python",
          "parameters": {"type": "object", "properties": {"code": {"type": "string"}}}}}]
NOTICE = " Earlier results omitted from this request are available in /chat.json."
TEXT = {
    "prose": "Het museum leent drie schilderijen uit. Het grootste werk gaat volgende week naar Parijs. ",
    "code": "for i, item in enumerate(items):\n    if item.price > limit:\n        groups[i % 3].append(item)\n",
    "digits": "2,3,7,9,3,1,6,0,2,4,0,5\n",
    "mixed": 'Order €12,30 · a = 3042 / 2 · "résumé": 4 items.\n',
    "unicode": "Eén reis via Zürich, Москва, 北京 en 서울. 🚆 De rit duurde zeven uur.\n",
    "decimal": "2026-03-26;001572;Rotterdam;8924.35;12.05;19\n",
    "ids": "19f05b24-8f63-4ad0-91a6-436227d9a770\n",
    "json": '{"type":"ticket","id":18302,"subject":"Trein uit Gent","priority":3}\n',
}


def renderer(root):
    from tokenizers import Tokenizer
    from transformers.utils.chat_template_utils import render_jinja_template

    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    cfg = json.loads((root / "tokenizer_config.json").read_text())
    template = (root / "chat_template.jinja").read_text()

    assert tokenizer.truncation is None

    def tokens(text):
        return len(tokenizer.encode(text, add_special_tokens=False).ids)

    def render(messages, generate=True, tools=TOOLS):
        text = render_jinja_template(
            conversations=[messages], tools=tools, chat_template=template,
            add_generation_prompt=generate, enable_thinking=True,
            bos_token=cfg.get("bos_token") or "", eos_token=cfg["eos_token"],
        )[0][0]
        for message in messages:
            if "reasoning_content" in message:
                assert message["reasoning_content"].strip() in text
            if message["role"] == "tool":
                assert message["content"][:20] in text
        return tokens(text)

    return render, tokens


def probe(render, tokens, style, size, parallel, change):
    def message(role, text, **fields):
        return dict(role=role, content=text, **fields)

    def repeat(text, n):
        return (text * (1 + n // len(text.encode()))).encode()[:n].decode(errors="ignore")

    system = "Answer in Dutch. Use the available tools when needed."
    reason = TEXT["prose"] * 32
    history = [message("system", system)]
    for i in range(4):
        history += [message("user", f"Laat deel {i} zien."), message("assistant", repeat(TEXT[style], size))]
    history.append(message("user", "Controleer de uitkomst."))
    batch = [compact({"stdout": repeat(TEXT[style], 5100)})]
    if parallel:
        batch.append(compact({"stdout": "12.5" if change else repeat(TEXT["digits"], 3200)}))
    calls = [dict(id=str(n), type="function", function=dict(name="run_python", arguments={"code": f"print({n})"}))
             for n in range(len(batch))]
    ask = message("assistant", "", tool_calls=calls)
    live = history + [dict(ask, reasoning_content=reason)]
    results = [message("tool", body, name="run_python", tool_call_id=str(n)) for n, body in enumerate(batch)]
    answer = message("assistant", "Ik heb alle metingen gecontroleerd. De uitkomst klopt.")
    p0 = render(history)
    o0 = render(live, False) - p0
    p1 = render(live + results)
    o1 = render(live + results + [answer], False) - p1
    assert min(o0, o1, p1 - p0 - o0) > 0
    question = message("user", "Hoeveel metingen heb je precies gecontroleerd?")
    tools = None if change else TOOLS
    full = history + [ask] + results + [answer, question]
    notice = NOTICE if tools else ""
    short = [message("system", system + notice)] + history[1:] + [ask]
    for i, result in enumerate(results):
        address = f" Available in /chat.json at turns[4].messages[{i+2}].content" if tools else ""
        label = f"[Tool succeeded. Result omitted.{address}]"
        short.append(dict(result, content=label) if len(result["content"].encode()) > 500 else result)
    short += [answer, question]

    # Only previous rounds and current request fields are available to these estimates.
    header = compact(tools) if tools else ""
    warm = p1 + o1 + fallback(question["content"]) - (thirds(compact(TOOLS)) if change else 0)
    measured = warm - tokens(reason)
    delta = p1 - p0 - o0
    keep = sum(fallback(m["content"]) for m in short if m["role"] == "tool")
    after = measured - delta + keep + thirds(notice)
    cold = {fn.__name__: estimate(header, full, fn) for fn in (thirds, density, digit_pairs, fallback)}
    previous = {"no removal": warm, "reason bytes": warm - thirds(reason), "warm": measured}

    # Score the predictions against new renders only now.
    actual, reduced = render(full, tools=tools), render(short, tools=tools)
    return cold, previous, actual, after, reduced, p1 + o1


def synthetic(templates):
    groups = defaultdict(list)
    source_fit = set()
    for path, limit, reserve in templates:
        fits = set()
        window, ceiling = int(limit), int(limit) - int(reserve)
        trigger = min(.7 * window, ceiling)
        render, tokens = renderer(Path(path))
        print(f"Template {path}, window {window}, output {reserve}")
        for style in TEXT:
            for i, size in enumerate((2500, 5000, 9500, 14000, 18500)):
                cold, previous, actual, after, reduced, spent = probe(
                    render, tokens, style, size, parallel=i % 3 != 0, change=i % 2 == 0)
                for name, guess in cold.items():
                    groups[name].append((guess, actual, trigger))
                groups[style].append((cold["fallback"], actual, trigger))
                groups["cold ceiling"].append((cold["fallback"], actual, ceiling))
                # The same scripted history can move from the preceding template.
                if (style, size) in source_fit:
                    groups["switched model"].append((cold["fallback"], actual, trigger))
                if spent > window:
                    continue
                fits.add((style, size))
                groups["same cases cold"].append((cold["fallback"], actual, trigger))
                for name, guess in previous.items():
                    groups[name].append((guess, actual, trigger))
                groups["tools withdrawn" if i % 2 == 0 else "tools unchanged"].append(
                    (previous["warm"], actual, trigger))
                groups["warm ceiling"].append((previous["warm"], actual, ceiling))
                groups["after one batch"].append((after, reduced, .4 * window))
                groups["savings"].append((previous["warm"] - after, actual - reduced, 0))
                assert actual > reduced
                if previous["warm"] > trigger:
                    groups["after if triggered"].append((after, reduced, .4 * window))
        source_fit = fits
    print("Synthetic templates")
    for name, rows in groups.items():
        report(name, rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--template", nargs=3, action="append", metavar=("DIR", "WINDOW", "OUTPUT"))
    args = parser.parse_args()
    if not (args.archive or args.template):
        parser.error("provide --archive or at least one --template")
    if args.archive:
        recorded(args.archive)
    if args.template:
        synthetic(args.template)
