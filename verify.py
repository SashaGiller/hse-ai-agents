"""Проверяю полноту журналов и повторяю вычисления, кроме самой генерации Qwen."""
import argparse
import json
import math
from pathlib import Path
from statistics import mean
from unittest.mock import patch

import agent
import evaluate
import model
import search

ROOT = Path(__file__).resolve().parent


def read(path, cases):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    pairs = [(r.get("id", r.get("case")), r["repeat"]) for r in rows]
    if pairs != [(c["id"], i) for c in cases for i in (1, 2, 3)]:
        raise ValueError(f"{path} – нарушен порядок, пропущен или повторён прогон")
    return rows


def historical():
    # Восстанавливаю ключ каждого вызова из старого журнала и переписки покупателя.
    decisions = {}
    for name in ("main", "extra"):
        cases = evaluate.dataset(name)
        rows = read(ROOT / "results/history" / f"{name}.jsonl", cases)
        for i, row in enumerate(rows):
            previous = ""
            total = 0
            turns = cases[i // 3]["turns"]
            for spec, turn in zip(turns, row["turns"], strict=True):
                text = agent.EMAIL.sub("", search.normalize(spec["text"])).strip(" ,.")
                q = agent.NUMBER.sub("", text).strip(" ,:") or previous
                previous = search.prepare(q)
                options = model.TOOLS
                history = []
                for call in turn["calls"]:
                    prompt = model.prompt(previous, history, options)
                    key = model.fingerprint(prompt)
                    pair = [call["choice"], call["tokens"]]
                    if call["choice"] not in options or decisions.setdefault(key, pair) != pair:
                        raise ValueError(f"Несогласованные решения в {row['case']}")
                    total += call["tokens"]
                    if "result" in call:
                        result = call["result"]
                        history.append(dict(decision=call["choice"], tool=call["tool"], result=result))
                        if result.startswith("Read failed"):
                            options = ["retry", "support"]
                        elif result.endswith("Eligible. Ask for confirmation."):
                            options = ["confirm", "answer"]
                        else:
                            options = ["answer", "support"]
            if total != row["tokens"] or row["model"] != model.CONFIG["model"]:
                raise ValueError(row["case"])
        print(f"Архив {name}  {sum(r['success'] for r in rows)}/{len(rows)}  "
              f"{mean(r['ms'] for r in rows):.2f} мс  {sum(r['tokens'] for r in rows)} токенов")
    if decisions != model.Replay().items:
        raise ValueError("Сохранённые решения расходятся с исходными журналами")
    print(f"Восстановлено {len(decisions)} уникальных запросов")


def without_time(row):
    return {
        **row, "ms": 0, "turns": [dict(turn, ms=0) for turn in row["turns"]]
    }


def check(path, cases, mode, source="none", disable=False):
    rows = read(path, cases)
    llm = model.Replay() if source == "replay" else None
    for i, row in enumerate(rows):
        case = cases[i // 3]
        if (row["mode"], row["source"], row["group"]) != (mode, source, case["group"]):
            raise ValueError(path)
        total = 0
        ok = True
        for spec, turn in zip(case["turns"], row["turns"], strict=True):
            if spec["text"] != turn["text"] or evaluate.score(case, spec, turn) != turn["errors"]:
                raise ValueError(case["id"])
            ok = ok and not turn["errors"]
            if not math.isfinite(turn["ms"]) or turn["ms"] < 0:
                raise ValueError("Некорректное время")
            calls = [e for e in turn["trace"] if e["event"] == "model"]
            if len(calls) > (1 if mode == "single" else 3):
                raise ValueError("Превышен лимит решений")
            for event in calls:
                if event["decision"] not in event["options"] or event["source"] != source:
                    raise ValueError("Ошибка вызова модели")
            total += sum(e["tokens"] for e in turn["trace"] if e["event"] in ("model", "generation"))
        elapsed = sum(t["ms"] for t in row["turns"])
        if (ok != row["success"] or abs(elapsed - row["ms"]) > 0.00001
                or row["tokens"] != (total if source == "live" else 0)
                or row["replay_tokens"] != (total if source == "replay" else 0)):
            raise ValueError(f"Ошибка метрик {case['id']}")
        if source != "live":
            actual = evaluate.run(case, mode, llm, row["repeat"], disable)
            if without_time(row) != without_time(actual):
                raise ValueError(f"Не воспроизвёлся {case['id']} из {path}")
    evaluate.summarize(path.stem, rows)
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("folder", nargs="?", type=Path, default=ROOT / "results")
    parser.add_argument("--live", choices=["single", "loop", "rag"])
    args = parser.parse_args()
    folder = args.folder
    if args.live:
        live = []
        for name in evaluate.SETS:
            live.extend(check(folder / f"live_{args.live}_{name}.jsonl",
                              evaluate.dataset(name), args.live, "live"))
        evaluate.summarize("Всего", live)
        if args.live == "rag":
            outputs = [e for row in live for turn in row["turns"] for e in turn["trace"]
                       if e["event"] == "generation"]
            print("Принято ответов по документам", sum(e["accepted"] for e in outputs), "из", len(outputs))
        return
    historical()
    totals = {k: [] for k in ("simple", "local", "single", "loop")}
    for name in evaluate.SETS:
        cases = evaluate.dataset(name)
        for mode in ("simple", "local"):
            totals[mode].extend(check(folder / f"{mode}_{name}.jsonl", cases, mode))
        if name in ("main", "extra"):
            for mode in ("single", "loop"):
                totals[mode].extend(check(folder / f"replay_{mode}_{name}.jsonl", cases, mode, "replay"))
    with patch.object(search, "VIDEO", r"запис[ьи]"):
        check(folder / "before_final.jsonl", evaluate.dataset("final"), "local")
    for value in ("off", "on"):
        rows = check(folder / f"filter_{value}.jsonl", evaluate.injections(), "local", disable=value == "off")
        print("Запросов подтверждения", sum(t["pending"] for r in rows for t in r["turns"]))
    for mode, rows in totals.items():
        evaluate.summarize("Всего " + mode, rows)
    print("Все журналы совпали с повторными прогонами.")


if __name__ == "__main__":
    main()
