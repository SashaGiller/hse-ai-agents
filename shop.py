"""Инструменты магазина. Все проверки записи выполняю внутри транзакции."""
import sqlite3
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).with_name("shop")
TODAY = "2026-12-15"
STATUS = {"paid": "оплачен", "refunded": "возвращён", "cancelled": "отменён"}


@dataclass(frozen=True)
class Approval:
    email: str
    number: str
    course: int
    operation: str
    amount: int


class WrongResult(Exception):
    """Проверка внутри транзакции не прошла. SQLite откатит запись."""


def connect(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    if not db.execute("PRAGMA table_info(orders)").fetchall():
        db.executescript((DATA / "shop.sql").read_text(encoding="utf-8"))
    db.execute("PRAGMA foreign_keys=ON")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        db.close()
        raise ValueError("Нарушена связь между таблицами магазина")
    return db


def find(db, email, number=None):
    if not email:
        raise PermissionError("Нужен адрес покупателя")
    # Комментарии покупателей не нужны ни для одного решения.
    return db.execute("""
        SELECT o.id, o.course_id, o.amount, o.status, o.created_at, o.progress_pct,
               c.title, c.start_date, r.amount AS returned, r.created_at AS refunded_on,
               s.created_at AS issued
          FROM customers AS u
          JOIN orders AS o ON o.customer_id = u.id
          JOIN courses AS c ON c.id = o.course_id
          LEFT JOIN refunds AS r ON r.order_id = o.id
          LEFT JOIN certificates AS s ON s.order_id = o.id
         WHERE u.email = :email AND (:number IS NULL OR o.id = :number)
         ORDER BY o.id
    """, {"email": email, "number": number}).fetchall()


def describe(order):
    return " · ".join([order["id"], order["title"], STATUS[order["status"]],
                       f"{order['amount']} ₽", f"прогресс {order['progress_pct']}%"])


def reason(order, operation):
    if operation not in {"refund", "certificate"}:
        raise ValueError("Неизвестная операция")
    if order["status"] == "cancelled":
        return "Заказ отменён, оплаты нет."
    if order["status"] != "paid" or order["returned"] is not None:
        return "Возврат уже оформлен."
    if operation == "certificate":
        if order["issued"]:
            return f"Сертификат уже выдан {order['issued']}."
        if order["progress_pct"] < 80:
            return "Для сертификата нужно пройти минимум 80% курса."
    elif order["start_date"] <= TODAY:
        if order["created_at"] < "2026-12-01":
            return "Курс начался, оплата раньше 1 декабря. Возврат недоступен."
        if order["progress_pct"] >= 30:
            return "Курс начался, пройдено 30% или больше. Возврат недоступен."
    return ""


def details(order, question):
    info = describe(order)
    if "возврат" in question or "верну" in question:
        if order["refunded_on"]:
            return info + f". Возврат оформлен {order['refunded_on']} на {order['returned']} ₽."
        info += ". Возврат не оформлен. "
        return info + (reason(order, "refund") or f"Можно вернуть {order['amount']} ₽.")
    if "сертифик" in question:
        if order["issued"]:
            return info + f". Сертификат уже выдан {order['issued']}."
        return info + ". Сертификат не выдан. " + (reason(order, "certificate") or "Можно получить.")
    return info


def commit(db, email, approval):
    if not email or email != approval.email or not approval.number:
        raise PermissionError("Подтверждение относится к другому заказу")
    number = approval.number
    with db:
        db.execute("BEGIN IMMEDIATE")
        rows = find(db, email, number)
        if not rows or rows[0]["course_id"] != approval.course:
            return False, "Заказ изменился. Уточните данные заново."
        item = rows[0]
        if item["amount"] != approval.amount:
            return False, "Сумма изменилась. Подтвердите новую сумму отдельным запросом."
        error = reason(item, approval.operation)
        if error:
            return False, error
        if approval.operation == "refund":
            db.execute("""INSERT INTO refunds(order_id, amount, created_at, reason)
                          VALUES (?, ?, ?, 'По запросу покупателя')""",
                       (number, approval.amount, TODAY))
            db.execute("UPDATE orders SET status='refunded' WHERE id=?", (number,))
        else:
            db.execute("INSERT INTO certificates(order_id, created_at) VALUES (?, ?)",
                       (number, TODAY))

        # Читаю фактическую запись до COMMIT. При расхождении откатываю обе таблицы.
        expected = dict(item)
        if approval.operation == "refund":
            expected.update(status="refunded", returned=approval.amount, refunded_on=TODAY)
            answer = f"Оформлен возврат {approval.amount} ₽ по {number}. Срок – 5–10 рабочих дней."
        else:
            expected.update(issued=TODAY)
            answer = f"Сертификат выдан {TODAY} по {number}."
        check = find(db, email, number)
        if len(check) != 1 or dict(check[0]) != expected:
            raise WrongResult
    return True, answer
