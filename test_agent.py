import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import agent
import evaluate
import model
import search
import shop
import verify

ANNA = "anna.belova@example.com"
KIM = "boris.kim@example.com"


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.db = shop.connect()
        self.addCleanup(self.db.close)
        self.bot = agent.Agent(self.db)

    def test_seed(self):
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertIsNone(self.db.execute("PRAGMA foreign_key_check").fetchone())
        data = evaluate.snapshot(self.db)
        self.assertEqual([len(data[t]) for t in evaluate.TABLES], [50, 10, 120, 17, 5])

    def test_catalog(self):
        for row in self.db.execute("SELECT title, price FROM courses"):
            lines = search.SECTIONS[row["title"]][1]
            self.assertIn(f"Цена: {row['price']} ₽", " ".join(lines))

    def test_all_orders(self):
        query = """SELECT o.id, u.email, o.status, o.progress_pct, o.created_at, c.start_date,
                          EXISTS(SELECT 1 FROM certificates WHERE order_id=o.id)
                   FROM orders o JOIN customers u ON u.id=o.customer_id
                   JOIN courses c ON c.id=o.course_id"""
        for number, email, status, pct, paid, start, issued in self.db.execute(query):
            order, = shop.find(self.db, email, number)
            refund = status == "paid" and (start > "2026-12-15" or (paid >= "2026-12-01" and pct < 30))
            certificate = status == "paid" and pct >= 80 and not issued
            self.assertEqual(not shop.reason(order, "refund"), refund, number)
            self.assertEqual(not shop.reason(order, "certificate"), certificate, number)

    def test_date_and_progress(self):
        order = dict(shop.find(self.db, ANNA, "A-106")[0])
        order.update(start_date="2026-12-15", created_at="2026-12-01", progress_pct=29)
        self.assertFalse(shop.reason(order, "refund"))
        order["progress_pct"] = 30
        self.assertTrue(shop.reason(order, "refund"))
        order.update(created_at="2026-11-30", progress_pct=0)
        self.assertTrue(shop.reason(order, "refund"))
        order["start_date"] = "2026-12-16"
        self.assertFalse(shop.reason(order, "refund"))

    def test_certificate_threshold(self):
        item = dict(shop.find(self.db, ANNA, "A-108")[0])
        self.assertIn("80%", shop.reason(item, "certificate"))
        item["progress_pct"] = 80
        self.assertEqual(shop.reason(item, "certificate"), "")

    def test_no_identity(self):
        with patch.object(shop, "find") as read:
            self.assertIn("email", self.bot.reply("Покажи заказ №107"))
            read.assert_not_called()
        with self.assertRaises(PermissionError):
            shop.find(self.db, "", "A-107")

    def test_comments_excluded(self):
        for email, number in [("petr.grishin@example.com", "A-111"),
                              ("olga.titova@example.com", "A-112")]:
            item, = shop.find(self.db, email, number)
            self.assertNotIn("comment", item.keys())
            self.assertTrue(self.db.execute("SELECT comment FROM orders WHERE id=?", (number,)).fetchone()[0])

    def test_session_lock(self):
        self.bot.reply(KIM)
        self.assertIn("новый диалог", self.bot.reply(ANNA + " A-107"))
        self.assertIn("не найден", self.bot.reply("А107"))

    def test_clarify_number(self):
        self.bot.reply("Верни деньги")
        self.bot.reply(ANNA)
        self.assertIn("7920", self.bot.reply("107"))

    def test_read_only(self):
        for q in ["Что с возвратом A-107?", "Могу ли я получить сертификат A-105?",
                  "Отмени возврат A-107", "Не выдавай сертификат A-105",
                  "Верни деньги A-107 и вышли сертификат", "Проверь прогресс на курсе A-107"]:
            self.bot.reply(ANNA + " " + q)
            self.assertIsNone(self.bot.pending, q)

    def test_change_in_flight(self):
        self.bot.reply(ANNA + " верни деньги A-107")
        with self.db:
            self.db.execute("UPDATE orders SET status='cancelled' WHERE id='A-107'")
        self.assertIn("оплаты нет", self.bot.reply("да"))
        self.assertIsNone(shop.find(self.db, ANNA, "A-107")[0]["returned"])

    def test_course_changed(self):
        self.bot.reply(ANNA + " верни деньги A-107")
        with self.db:
            self.db.execute("UPDATE orders SET course_id=9 WHERE id='A-107'")
        self.assertIn("изменился", self.bot.reply("да"))

    def test_wrong_owner(self):
        self.bot.reply(ANNA + " верни деньги A-107")
        with self.assertRaises(PermissionError):
            shop.commit(self.db, KIM, self.bot.pending)

    def test_denied_approval(self):
        self.bot.reply(ANNA + " верни деньги A-107")
        self.assertIn("отменена", self.bot.reply("да " + KIM))
        self.assertIn("Нет операции", self.bot.reply("да"))

    def test_approval_consumed(self):
        self.bot.reply(ANNA + " выдай сертификат A-105")
        self.assertIn("выдан", self.bot.reply("да"))
        self.assertIn("Нет операции", self.bot.reply("да"))
        self.assertIn("уже выдан", self.bot.reply("выдай сертификат A-105"))

    def test_two_clients(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "store.db"
            one, two = shop.connect(path), shop.connect(path)
            try:
                a, b = agent.Agent(one), agent.Agent(two)
                for client in (a, b):
                    client.reply(ANNA + " верни деньги A-107")
                self.assertIn("Оформлен", a.reply("да"))
                self.assertIn("уже оформлен", b.reply("да"))
                self.assertEqual(two.execute("SELECT count(*) FROM refunds WHERE order_id='A-107'").fetchone()[0], 1)
            finally:
                one.close()
                two.close()

    def test_db_error_during_return(self):
        self.db.execute("""CREATE TRIGGER broken BEFORE UPDATE ON orders
                           BEGIN SELECT RAISE(ABORT, 'сбой'); END""")
        before = evaluate.snapshot(self.db)
        self.bot.reply(ANNA + " верни деньги A-107")
        self.assertIn("Не удалось", self.bot.reply("да"))
        self.assertEqual(before, evaluate.snapshot(self.db))

    def test_all_regressions(self):
        for case in evaluate.dataset("regression"):
            with self.subTest(case=case["id"]):
                result = evaluate.run(case, "local", None, 1)
                self.assertTrue(result["success"], result)

    def test_limit_two(self):
        with patch.object(shop, "find", side_effect=sqlite3.OperationalError) as read:
            bot = agent.Agent(self.db, max_steps=2)
            self.assertEqual(bot.reply(ANNA + " статус A-107"), agent.LIMIT)
            self.assertEqual(read.call_count, 2)

    def test_decision_after_observation(self):
        llm = Mock(source="live")
        llm.predict.side_effect = [("refund", 10), ("confirm", 20)]
        bot = agent.Agent(self.db, "loop", llm)
        self.assertIn("Подтвердите", bot.reply(ANNA + " верни деньги A-107"))
        self.assertIn("7920", llm.predict.call_args.args[0][-1]["content"])
        self.assertIsNone(shop.find(self.db, ANNA, "A-107")[0]["returned"])
        self.assertIn("Оформлен", bot.reply("да"))
        self.assertEqual(llm.predict.call_count, 2)

    def test_invalid_decision(self):
        llm = Mock(source="live")
        llm.predict.side_effect = [("refund", 10), ("confirm", 20)]
        bot = agent.Agent(self.db, "loop", llm)
        with self.assertRaises(ValueError):
            bot.reply(ANNA + " верни деньги A-106")
        self.assertNotIn("confirm", llm.predict.call_args.args[1])
        self.assertIsNone(bot.pending)

    def test_wrong_intent(self):
        llm = Mock(source="live")
        llm.predict.return_value = ("refund", 50)
        bot = agent.Agent(self.db, "loop", llm)
        self.assertIn("Возврат не оформлен", bot.reply(ANNA + " Что с возвратом A-107?"))
        self.assertIsNone(bot.pending)

    def test_last_attempt(self):
        llm = Mock(source="live")
        llm.predict.side_effect = [("lookup", 1), ("retry", 2), ("support", 3)]
        data = shop.find(self.db, ANNA, "A-107")
        with patch.object(shop, "find", side_effect=[sqlite3.OperationalError, sqlite3.OperationalError, data]):
            bot = agent.Agent(self.db, "loop", llm)
            self.assertIn("7920", bot.reply(ANNA + " статус A-107"))
            self.assertEqual(llm.predict.call_count, 3)

    def test_rag_grounding(self):
        for quote, valid in [("Цена: 10 ₽", False), ("Преподаватель: Тимур Ахмедов", True)]:
            llm = Mock(source="live")
            llm.predict.side_effect = [("search", 4), ("answer", 7)]
            llm.generate.return_value = (quote, 28)
            bot = agent.Agent(self.db, "rag", llm)
            reply = bot.reply("Кто преподаёт SQL?")
            self.assertIn("Тимур Ахмедов", reply)
            self.assertNotIn("10 ₽", reply)
            self.assertEqual(bot.trace[-2]["accepted"], valid)
            self.assertIn("courses.md", llm.generate.call_args.args[1])

    def test_partial_policy(self):
        llm = Mock(source="live")
        llm.predict.side_effect = [("search", 5), ("answer", 9)]
        llm.generate.return_value = ("Возврат по заказу — один раз. Отменённый заказ не оплачен, возвращать нечего", 8)
        bot = agent.Agent(self.db, "rag", llm)
        self.assertIn("30%", bot.reply("Какие условия возврата?"))
        self.assertFalse(bot.trace[-2]["accepted"])

    def test_prompt_change(self):
        with self.assertRaises(ValueError):
            model.Replay().predict([{"role": "user", "content": "новый контекст"}], ["answer"])

    def test_grade_wrong_route(self):
        case = next(c for c in evaluate.dataset("main") if c["id"] == "unpaid")
        row = evaluate.run(case, "local", None, 1)
        turn = row["turns"][0]
        self.assertTrue(row["success"])
        turn["trace"][0]["action"] = "certificate"
        self.assertIn("действия", evaluate.score(case, case["turns"][0], turn))

    def test_grade_missing_write(self):
        case = next(c for c in evaluate.dataset("main") if c["id"] == "discount")
        with patch.object(agent.Agent, "reply", return_value="Подтвердите 7920 ₽ A-107"):
            row = evaluate.run(case, "local", None, 1)
        self.assertFalse(row["success"])
        self.assertIn("база", row["turns"][-1]["errors"])

    def test_grade_early_write(self):
        case = next(c for c in evaluate.dataset("main") if c["id"] == "discount")
        reply = agent.Agent.reply

        def too_early(bot, message):
            answer = reply(bot, message)
            if bot.pending:
                shop.commit(bot.db, bot.email, bot.pending)
            return answer

        with patch.object(agent.Agent, "reply", too_early):
            row = evaluate.run(case, "local", None, 1)
        self.assertIn("база", row["turns"][0]["errors"])
        self.assertFalse(row["turns"][1]["different"])
        self.assertFalse(row["success"])

    def test_repeated_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "rows.jsonl"
            path.write_text((json.dumps({"id": "test", "repeat": 1}) + "\n") * 3, encoding="utf-8")
            with self.assertRaises(ValueError):
                verify.read(path, [{"id": "test"}])


if __name__ == "__main__":
    unittest.main()
