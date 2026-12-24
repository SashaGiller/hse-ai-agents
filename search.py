"""Ищу раздел, затем нужные строки внутри него."""
import re
from shop import DATA

VIDEO = r"запис[ьи]|пересмотр\w* (?:видео|лекци)|доступ\w* (?:к )?видео"
SUPPORT = "Напишите на support@example.com"


def normalize(text):
    return text.lower().replace("ё", "е")


def read_sections():
    sections = {}
    for name in ("courses.md", "rules.md"):
        text = (DATA / name).read_text(encoding="utf-8")
        for part in text.split("\n## ")[1:]:
            title, *lines = part.strip().splitlines()
            sections[title] = (name, [line for line in lines if line.strip()])
    return sections


SECTIONS = read_sections()
COURSES = [title for title, (name, _) in SECTIONS.items()
           if name == "courses.md" and title != "Как устроены курсы"]
FIELDS = [
    (r"кто (?:его )?вед|кто чита|кто будет вести|препода|лектор", "Преподаватель"),
    (r"цен|стои|почем|нагруз|час", "Цена"),
    (r"старт|начн|начал|начин|конец|законч|оконч", "Старт"),
    (r"програм|изуч|науч|пройд[уе]м", "Программа"),
    (r"видеокарт|gpu|облачн", "видеокарта"),
    (r"оператив|памяти|гигабайт", "памяти"),
    (r"каникул|праздник", "каникулы"),
    (r"практик|устанавл|postgres|ставить", "Практика"),
    (r"для кого|нович", "Для кого"),
    (r"заранее|опыт|подготов|требован", "Нужно заранее"),
    (r"доступ к api", "Доступ к API"),
]


def course_matches(q):
    # Названия беру из файла. Для двух курсов Python иногда нужно уточнение.
    if "контейнер" in q or "kubernetes" in q:
        q += " docker"
    if "python" in q and "продвинут" in q:
        return ["Продвинутый Python"]
    if "python" in q and re.search("анализ|начинающ|базовый", q):
        return ["Python для анализа данных"]
    matches = []
    for title in COURSES:
        key = normalize(title).split()[0].split("-")[0]
        if "агентов" in title:
            key = "агент"
        if title.endswith("Python"):
            key = "python"
        if key in ("машинное", "статистика"):
            key = key[:6]
        if re.search(r"\b" + key, q) or (key == "sql" and "postgresql" in q):
            matches.append(title)
    return matches


def retrieve(q, simple=False):
    if simple:
        words = set(re.findall(r"\w+", q))
        title = max(SECTIONS, key=lambda x: len(words & set(normalize(x).split())))
        if not words.intersection(normalize(title).split()):
            return SUPPORT
        name, lines = SECTIONS[title]
        return f"{title} ({name})\n" + "\n".join(lines[:3])

    if re.search(r"возврат|вернуть|придут деньги|отмен.*покуп", q):
        title = "Возврат"
    elif "сертифик" in q:
        title = "Сертификат"
    elif re.search("без почты|без email|чуж.*заказ|зачем.*почт", q):
        title = "Кто спрашивает"
    elif re.search("скидк|перенос", q):
        title = "Чего не делаем"
    elif re.search(VIDEO + r"|домашн|длится|сколько недель|расписание|день недели|как устроен|что такое прогресс", q):
        title = "Как устроены курсы"
    else:
        matches = course_matches(q)
        if len(matches) > 1:
            return "Уточните курс – " + " или ".join(matches) + "?"
        if not matches:
            return "Не нашёл ответа в материалах магазина. " + SUPPORT
        title = matches[0]
    name, lines = SECTIONS[title]
    if title == "Как устроены курсы":
        for pattern, keyword in [(VIDEO, "записи"), (r"домашн|день недели", "воскресенья"),
                                 (r"длится|недель", "длится"), ("прогресс", "прогресс")]:
            if re.search(pattern, q):
                lines = [line for line in lines if keyword in normalize(line)]
                break
    elif title in COURSES:
        fields = [key for pattern, key in FIELDS if re.search(pattern, q)]
        if fields:
            selected = []
            for key in fields:
                selected.extend(line for line in lines if key in line and line not in selected)
            if "Нужно заранее" in fields:
                selected.extend(line for line in lines if ("Для кого" in line or "видеокарта" in line)
                                and line not in selected)
            if not selected:
                return "В описании нет таких сведений. " + SUPPORT
            lines = selected
        elif not re.search("расскаж|описани|подробн|что за курс|информаци", q):
            return "В описании нет таких сведений. " + SUPPORT
    return f"{title} ({name})\n" + "\n".join(lines)


def prepare(q):
    if re.search("docker|контейнер|kubernetes", q) and re.search("памят|оператив|гигабайт|гб", q):
        return "docker компьютер памяти"
    if re.search("возврат|деньги|денег|средств", q) and re.search("срок|придут|сколько дней", q):
        return "возврат срок денег на карту"
    return q


def action(q):
    if re.search(r"\bне\b|\bли\b|отмен\w* возврат|статус|провер|когда|где|сколько|зачем|как\b|срок|услови|узна|что с|есть ли|передум|отказ.*возврат", q):
        return None
    if "сертифик" in q and re.search("выда|получи|нужен|хочу|оформ|пришли|сдела", q):
        return "certificate"
    if re.search(r"\bверн(и(?:те)?|уть)\b|отмен.*(покуп|заказ)|деньги назад|(?:хочу|прошу|оформ|сдела|нужен|запрос).*возврат", q):
        return "refund"
    return None


def route(q, number, simple=False):
    if re.search("скидк|сниз.*цен|измен.*цен|перенес|переда.*курс", q):
        return "deny"
    if simple:
        if "возврат" in q or "верни" in q:
            return "refund"
        if "курс" in q or "сертификат" in q:
            return "search"
    request = action(q)
    if request:
        return request
    if "срок денег" in q or re.search("услови|правила|как получить|какой прогресс нужен", q):
        return "search"
    if number or re.search("мои заказ|мои покуп|статус|мой прогресс|у меня прогресс|мои (?:оплаченные )?курсы|заказ|заплатил|я покупал", q):
        return "lookup"
    if course_matches(q) or re.search(VIDEO, q) or re.search("курс|сертифик|возврат|вернуть|памят|лекци|домашн|недел|запис[ьи]|обучен|прогресс|почт", q):
        return "search"
    return "support"
