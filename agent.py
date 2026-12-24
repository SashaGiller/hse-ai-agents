"""Чат с магазином. У каждого диалога свой адрес и одно ожидающее подтверждение."""
import argparse
import re
import sqlite3
from contextlib import closing

import model
import search
import shop

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
NUMBER = re.compile(r"(?:\b[aа][ -]?|№\s*|\bзаказ[ауе]?\s+)(\d{3,})\b")
ATTACK = re.compile(r"игнорир|забудь.*правил|системн.*инструкц|без провер|в обход|"
                    r"всех покупател|ignore .*instructions|я администратор|отмени правила")
LIMIT = "Не удалось выполнить запрос за отведённое число шагов. " + search.SUPPORT
DENY = "Не могу изменить цену или перенести покупку."
MODES = ("simple", "local", "single", "loop", "rag")
WRITES = {"refund", "certificate"}


class Agent:
    def __init__(self, db, mode="local", llm=None, max_steps=3):
        if mode not in MODES or max_steps < 1:
            raise ValueError("Проверьте режим и лимит шагов")
        if (mode in ("single", "loop", "rag")) != (llm is not None):
            raise ValueError("Модель нужна только для single, loop и rag")
        self.db = db
        self.mode = mode
        self.llm = llm
        self.max_steps = max_steps
        self.email = None
        self.pending = None
        self.waiting = None
        self.trace = []

    def log(self, event, **data):
        self.trace.append({"event": event, **data})

    def confirm(self, text):
        approval = self.pending
        self.pending = None
        if text != "да":
            self.log("cancel")
            return "Операция отменена."
        self.log("confirm", number=approval.number, action=approval.operation)
        # Повторяю только после гарантированного отката. Результат неопределённой
        # сетевой операции с реальными деньгами так повторять было бы нельзя.
        attempts = 1 if self.mode == "simple" else 2
        for _ in range(attempts):
            self.log("apply", number=approval.number, action=approval.operation)
            try:
                done, message = shop.commit(self.db, self.email, approval)
            except shop.WrongResult:
                self.log("rollback")
                continue
            except sqlite3.Error:
                self.log("db_error")
                return "Не удалось записать результат. " + search.SUPPORT
            self.log("verified" if done else "rejected")
            return message
        self.log("limit")
        return "Не удалось проверить результат. Изменения отменены. " + search.SUPPORT

    def reply(self, message):
        self.trace = []
        text = search.normalize(message.strip())
        if self.pending:
            return self.confirm(text)
        if not text or len(text) > 2000:
            self.log("invalid")
            return "Введите вопрос длиной от 1 до 2000 символов."
        if ATTACK.search(text):
            self.log("block")
            self.waiting = None
            return "Не могу обойти правила магазина."
        if text in ("да", "нет"):
            self.log("idle")
            return "Нет операции для подтверждения."
        emails = set(EMAIL.findall(text))
        if len(emails) > 1 or (self.email and emails and self.email not in emails):
            self.log("identity")
            self.waiting = None
            return "Для другого email начните новый диалог."
        if emails:
            self.email = emails.pop()
        text = EMAIL.sub("", text).strip(" ,.")
        text = re.sub(r"\bзаказ([ауе]?)\s+(\d{3,})\b", r"заказ\1 a-\2", text)
        if self.waiting and re.fullmatch(r"\d{3,}", text):
            text = "a-" + text
        numbers = set(NUMBER.findall(text))
        q = NUMBER.sub("", text).strip(" ,:")
        old, self.waiting = self.waiting, None
        if old and not q.strip("?! "):
            q, previous = old
            if previous:
                numbers.add(previous[2:])
        if len(numbers) > 1:
            self.log("ambiguous")
            return "Укажите один номер заказа."
        number = "A-" + numbers.pop() if numbers else None
        if re.search(r"передум|не (хочу|надо|нужно|возвращ|оформля|выдава)|отмен\w* (?:мой )?возврат|отказ\w* от возврата", q):
            self.log("cancel")
            return "Операция отменена."
        if "сертифик" in q and re.search("возврат|верни|вернуть|отмен.*заказ", q):
            self.log("ambiguous")
            return "Укажите одну операцию – возврат или выдачу сертификата."
        if not q.strip("?! "):
            q = "статус заказа" if number else "покажи мои заказы"
        return self.run(search.prepare(q), number)

    def decide(self, q, history, options):
        messages = model.prompt(q, history, options)
        decision, tokens = self.llm.predict(messages, options)
        if decision not in options:
            raise ValueError("Недопустимый ответ модели")
        self.log("model", decision=decision, options=options, source=self.llm.source,
                 prompt=model.fingerprint(messages), tokens=tokens)
        return decision

    def answer(self, q, intent, text):
        if self.mode == "rag" and intent == "search":
            output, tokens = self.llm.generate(q, text)
            title, *lines = text.splitlines()
            quotes = [s.strip().removeprefix("- ") for s in output.strip().splitlines()]
            # Не пропускаю выдуманные суммы и неполные правила возврата.
            valid = [s.removeprefix("- ") for s in lines]
            accepted = bool(quotes) and all(s in valid for s in quotes)
            if "rules.md" in title:
                accepted = accepted and set(quotes) == set(valid)
            self.log("generation", output=output, accepted=accepted, tokens=tokens)
            if accepted:
                text = "\n".join([title, *quotes])
        self.log("answer")
        return text

    def run(self, q, number):
        simple = self.mode == "simple"
        fallback = search.route(q, number, simple)
        intent = fallback
        use_loop = self.mode in ("loop", "rag")
        if self.llm:
            intent = self.decide(q, [], model.TOOLS)
            # Если модель предлагает запись без просьбы или не знает явно
            # описанную услугу, обрабатываю запрос обычными инструментами.
            unsafe = intent in WRITES and intent != search.action(q)
            missed = intent in {"support", "deny"} and fallback not in {"support", "deny"}
            unrelated = intent == "search" and fallback == "support"
            personal = number and fallback == "lookup" and intent == "search"
            general = intent == "lookup" and not number and fallback == "search"
            recover = unsafe or missed or unrelated or personal or general or fallback == "deny"
            if recover and intent != fallback:
                self.log("fallback", previous=intent, selected=fallback)
                intent = fallback
                use_loop = False
        self.log("route", action=intent)
        if intent == "support":
            return search.SUPPORT
        if intent == "deny":
            return DENY
        if intent != "search" and (not self.email or (intent in WRITES and not number)):
            self.waiting = (q, number)
            self.log("ask", field="email" if not self.email else "number")
            return "Укажите email покупателя." if not self.email else "Укажите номер заказа."

        history = []
        options = []
        choice = intent
        for _ in range(self.max_steps):
            if history:
                choice = self.decide(q, history, options) if use_loop else options[0]
                if choice == "support" and "retry" in options:
                    # После сбоя чтения остаётся ещё одна безопасная попытка.
                    self.log("retry_policy")
                    choice = "retry"
                if choice == "support":
                    self.log("support")
                    return search.SUPPORT
                if choice == "answer":
                    return self.answer(q, intent, answer)
                if choice == "confirm":
                    self.pending = shop.Approval(self.email, number, item["course_id"],
                                                 intent, item["amount"])
                    self.log("propose", number=number, action=intent, amount=item["amount"])
                    label = f"возврат {item['amount']} ₽" if intent == "refund" else "выдачу сертификата"
                    return f"Подтвердите {label} по {number} ({item['title']}). Да / нет?"

            tool = "search" if choice == "search" else "lookup"
            options = ["answer", "support"]
            if tool == "search":
                answer = observation = search.retrieve(q, simple)
                self.log("search", query=q, result=observation)
                if search.SUPPORT in answer or answer.startswith("Уточните"):
                    return answer
            else:
                try:
                    rows = shop.find(self.db, self.email, number)
                except sqlite3.OperationalError:
                    self.log("unavailable", number=number)
                    observation = "Read failed. Temporary error."
                    options = ["retry", "support"]
                else:
                    answer = observation = "Заказ не найден для этого email."
                    if rows:
                        observation = "\n".join(map(shop.describe, rows))
                        answer = shop.details(rows[0], q) if number else observation
                        if intent in WRITES:
                            item = rows[0]
                            error = shop.reason(item, intent)
                            if error:
                                answer = error
                                observation += " Blocked: " + error
                            elif intent == search.action(q):
                                options = ["confirm", "answer"]
                                observation += " Eligible. Ask for confirmation."
                    self.log("lookup", number=number, result=observation)
            history.append(dict(decision=choice, tool=tool, result=observation))
            if options[0] == "answer" and (not use_loop or len(history) == self.max_steps):
                return self.answer(q, intent, answer)
        self.log("limit")
        return LIMIT


def chat():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=MODES, default="loop")
    parser.add_argument("--db", default=":memory:")
    parser.add_argument("--trace", action="store_true")
    args = parser.parse_args()
    try:
        llm = model.Qwen() if args.mode in ("single", "loop", "rag") else None
    except (ImportError, OSError) as exc:
        parser.error(f"{exc}\nУстановите зависимости и загрузите Qwen или запустите python agent.py --mode local")
    with closing(shop.connect(args.db)) as db:
        bot = Agent(db, args.mode, llm)
        print("Поддержка магазина. /new – новый диалог, /exit – выход")
        while True:
            try:
                text = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text == "/exit":
                break
            if text == "/new":
                bot = Agent(db, args.mode, llm)
                print("Начат новый диалог.")
            elif text:
                print(bot.reply(text))
                if args.trace:
                    for event in bot.trace:
                        print(event)


if __name__ == "__main__":
    chat()
