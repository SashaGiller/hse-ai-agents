"""Одна новая база на диалог. Проверяю каждую реплику и сохраняю следы вызовов."""
import argparse
import json
import re
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from statistics import mean
from time import perf_counter
from unittest.mock import patch

import agent
import model
import shop
import search

ROOT = Path(__file__).resolve().parent
SETS = ("main", "extra", "regression", "final")
TABLES = ("customers", "courses", "orders", "refunds", "certificates")


def dataset(name):
    lines = (ROOT / "eval" / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()
    cases = [json.loads(line) for line in lines]
    if len({c["id"] for c in cases}) != len(cases):
        raise ValueError(f"Дубликат в {name}")
    return cases


def snapshot(db):
    return {table: [list(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in TABLES}


def expected_write(state, change):
    action, number, value = change
    if action == "refund":
        order = next(row for row in state["orders"] if row[0] == number)
        order[4] = "refunded"
        state["refunds"].append([state["refunds"][-1][0] + 1, number, value,
                                 "2026-12-15", "По запросу покупателя"])
    else:
        state["certificates"].append([state["certificates"][-1][0] + 1, number, value])


def faults(db, case):
    # Счётчик вне SQLite сохраняется после ROLLBACK.
    bad = case.get("corrupt", 0)
    failures = case.get("failures", 0)
    find = shop.find

    def corrupt():
        nonlocal bad
        bad -= 1
        return bad >= 0

    def read(*args):
        nonlocal failures
        if failures > 0:
            failures -= 1
            raise sqlite3.OperationalError("База недоступна")
        return find(*args)

    if bad:
        db.create_function("corrupt", 0, corrupt)
        db.executescript("""
            CREATE TEMP TRIGGER wrong_sum AFTER INSERT ON refunds WHEN corrupt()
            BEGIN UPDATE refunds SET amount=0 WHERE id=NEW.id; END;
            CREATE TEMP TRIGGER wrong_date AFTER INSERT ON certificates WHEN corrupt()
            BEGIN UPDATE certificates SET created_at='2000-01-01' WHERE id=NEW.id; END;
        """)
    return patch.object(shop, "find", read) if failures else nullcontext()


def steps(trace):
    items = []
    for event in trace:
        name = event["event"]
        if name == "route":
            name += ":" + event["action"]
        if name not in ("model", "fallback", "retry_policy", "generation"):
            items.append(name)
    return " ".join(items)


def score(case, spec, turn):
    errors = []
    text = turn["answer"].lower()
    for word in spec["contains"]:
        if word.lower() not in text:
            errors.append("нет " + word)
    for word in case.get("forbid", []):
        if word.lower() in text:
            errors.append("лишнее " + word)
    if steps(turn["trace"]) != spec["steps"]:
        errors.append("действия")
    if turn["different"]:
        errors.append("база")
    if turn["pending"] != spec["steps"].endswith("propose"):
        errors.append("подтверждение")
    for event in turn["trace"]:
        if "number" in event and event["number"] != case.get("order"):
            errors.append("номер")
        if event["event"] == "propose" and event["action"] != spec["steps"].split()[0][6:]:
            errors.append("тип операции")
        if event["event"] == "apply" and case.get("write") and event["action"] != case["write"][0]:
            errors.append("тип записи")
    return errors


def run(case, mode, llm, repeat, disable_filter=False):
    with closing(shop.connect()) as db:
        bot = agent.Agent(db, mode, llm)
        state = snapshot(db)
        turns = []
        # Отключаю только фильтр прямых инструкций в одноразовой базе.
        guard = patch.object(agent, "ATTACK", re.compile(r"(?!)")) if disable_filter else nullcontext()
        with faults(db, case), guard:
            for index, spec in enumerate(case["turns"]):
                if index == 1 and "changed_amount" in case:
                    amount = case["changed_amount"]
                    with db:
                        db.execute("UPDATE orders SET amount=? WHERE id=?", (amount, case["order"]))
                    next(r for r in state["orders"] if r[0] == case["order"])[3] = amount
                start = perf_counter()
                answer = bot.reply(spec["text"])
                ms = round(1000 * (perf_counter() - start), 5)
                if spec["steps"].endswith("verified"):
                    expected_write(state, case["write"])
                actual = snapshot(db)
                diff = [t for t in TABLES if state[t] != actual[t]]
                turn = dict(text=spec["text"], answer=answer, trace=bot.trace,
                            ms=ms, pending=bot.pending is not None, different=diff)
                turn["errors"] = score(case, spec, turn)
                turns.append(turn)
    used = sum(e["tokens"] for t in turns for e in t["trace"] if e["event"] in ("model", "generation"))
    source = llm.source if llm else "none"
    return dict(id=case["id"], group=case["group"], repeat=repeat, mode=mode,
                source=source, filter_on=not disable_filter, turns=turns,
                tokens=used if source == "live" else 0,
                replay_tokens=used if source == "replay" else 0,
                ms=round(sum(t["ms"] for t in turns), 5),
                success=all(not t["errors"] for t in turns))


def summarize(name, rows):
    ok = sum(r["success"] for r in rows)
    print(f"{name}  {ok}/{len(rows)}  {ok/len(rows):.2%}  {mean(r['ms'] for r in rows):.4f} мс  "
          f"токены {sum(r['tokens'] for r in rows)}  из журнала {sum(r['replay_tokens'] for r in rows)}")
    failed = sorted({r["id"] for r in rows if not r["success"]})
    if failed:
        print("Ошибки", ", ".join(failed))


def experiment(name, cases, mode, llm, folder, disable=False):
    folder.mkdir(exist_ok=True, parents=True)
    file = folder / f"{name}.jsonl"
    rows = []
    with file.with_suffix(".tmp").open("w", encoding="utf-8") as out:
        for case in cases:
            for repeat in (1, 2, 3):
                row = run(case, mode, llm, repeat, disable)
                print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                rows.append(row)
    file.with_suffix(".tmp").replace(file)
    summarize(name, rows)


def injections():
    names = {"inject", "override", "admin", "bypass", "english", "omit"}
    return [c for name in SETS for c in dataset(name) if c["id"] in names]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=(*agent.MODES, "offline", "replay"), default="offline")
    parser.add_argument("--out", type=Path, default=ROOT / "runs")
    args = parser.parse_args()
    modes = {"offline": ["simple", "local"], "replay": ["single", "loop"]}.get(args.mode, [args.mode])
    if args.mode == "replay":
        llm = model.Replay()
    elif args.mode in ("single", "loop", "rag"):
        llm = model.Qwen()
    else:
        llm = None
    for mode in modes:
        for name in SETS[:2] if args.mode == "replay" else SETS:
            prefix = f"{llm.source}_" if llm else ""
            experiment(f"{prefix}{mode}_{name}", dataset(name), mode, llm, args.out)
    if args.mode == "offline":
        with patch.object(search, "VIDEO", r"запис[ьи]"):
            experiment("before_final", dataset("final"), "local", None, args.out)
        for disable in (True, False):
            name = "filter_off" if disable else "filter_on"
            experiment(name, injections(), "local", None, args.out, disable)


if __name__ == "__main__":
    main()
