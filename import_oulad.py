"""Импорт датасета OULAD (zip-архив с CSV) в таблицу учебных сессий.

Одна запись = одна активная неделя обучающегося на курсе.
В OULAD нет игровых элементов, поэтому они СОПОСТАВЛЕНЫ с преобладающим типом активности
(как в репозитории morl-engagement-learning). Вовлечённость — активность на СЛЕДУЮЩЕЙ неделе:
min(log(1 + клики) / log(1 + c95), 1).

Запуск:
  python -m scripts.import_oulad /tmp/oulad.zip                  # 200 случайных траекторий
  python -m scripts.import_oulad /tmp/oulad.zip --students 1000  # больше
  python -m scripts.import_oulad /tmp/oulad.zip --course BBB     # один курс
  python -m scripts.import_oulad --remove                        # удалить данные OULAD
"""

import argparse
import csv
import io
import math
import random
import zipfile
from collections import Counter, defaultdict
from collections.abc import Iterator

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.modules.sessions.models import LearningSession

PREFIX = "OU-"
ELEMENTS = ["progress_bar", "challenge", "leaderboard"]  # контент, квизы, форум
GROUP_OF_TYPE = {
    "quiz": 1, "externalquiz": 1, "questionnaire": 1,
    "forumng": 2, "ouwiki": 2, "oucollaborate": 2, "ouelluminate": 2,
}  # остальные типы -> 0 (контент)  # fmt: skip
BATCH = 2000

Enrolment = tuple[str, str, str]  # курс, поток, id обучающегося


def rows(archive: zipfile.ZipFile, name: str) -> Iterator[list[str]]:
    """Строки CSV без заголовка; файл читается прямо из архива, без распаковки на диск."""
    member = next((m for m in archive.namelist() if m.rsplit("/", 1)[-1] == name), None)
    if member is None:
        raise SystemExit(f"В архиве нет файла {name}")
    with archive.open(member) as raw:
        reader = csv.reader(io.TextIOWrapper(raw, encoding="utf-8"))
        next(reader)
        yield from reader


def build_sessions(
    path: str, students: int = 200, course: str | None = None, seed: int = 42
) -> tuple[list[dict], Counter]:
    with zipfile.ZipFile(path) as archive:
        results = {(r[0], r[1], r[2]): r[11] for r in rows(archive, "studentInfo.csv")}
        group = {r[0]: GROUP_OF_TYPE.get(r[3], 0) for r in rows(archive, "vle.csv")}
        presentation = {r[2]: (r[0], r[1]) for r in rows(archive, "assessments.csv")}

        submitted: Counter = Counter()
        for id_assessment, student, day, banked, _ in rows(archive, "studentAssessment.csv"):
            if banked == "0":  # перезачтённые с прошлого потока работы не считаем
                key = (*presentation[id_assessment], student)
                submitted[key, max(int(day), 0) // 7] += 1

        print("Чтение журнала действий (около 10 млн строк)...", flush=True)
        clicks: dict[Enrolment, dict[int, int]] = defaultdict(lambda: defaultdict(int))
        for module, pres, student, site, day, count in rows(archive, "studentVle.csv"):
            if day[0] != "-":  # дни до начала курса не учитываются
                slot = int(day) // 7 * 3 + group.get(site, 0)
                clicks[module, pres, student][slot] += int(count)

    # Клики по неделям: {траектория: {неделя: [контент, квизы, форум]}}
    weekly: dict[Enrolment, dict[int, list[int]]] = {}
    totals: list[int] = []
    last_week: dict[tuple[str, str], int] = defaultdict(int)
    for key, slots in clicks.items():
        weeks: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0])
        for slot, count in slots.items():
            weeks[slot // 3][slot % 3] = count
        weekly[key] = dict(weeks)
        totals += [sum(w) for w in weeks.values()]
        last_week[key[:2]] = max(last_week[key[:2]], max(weeks))
    totals.sort()
    scale = math.log1p(totals[int(0.95 * (len(totals) - 1))])  # c95 по всему датасету

    chosen = sorted(k for k in weekly if course is None or k[0] == course)
    if not chosen:
        raise SystemExit(f"Курс {course} не найден. Есть: AAA, BBB, CCC, DDD, EEE, FFF, GGG")
    if 0 < students < len(chosen):
        chosen = sorted(random.Random(seed).sample(chosen, students))

    stats: Counter = Counter(students=len(chosen))
    sessions = []
    for key in chosen:
        module, pres, student = key
        weeks = weekly[key]
        # отчисленные — до последней активной недели, остальные — до конца курса
        end = max(weeks) if results[key] == "Withdrawn" else last_week[module, pres]
        for week in sorted(w for w in weeks if w < end):
            by_group = weeks[week]
            total = sum(by_group)
            if max(by_group) * 2 < total:  # ни один тип не набрал 50 %
                stats["mixed"] += 1
                continue
            next_clicks = sum(weeks.get(week + 1, ()))
            engagement = round(min(math.log1p(next_clicks) / scale, 1.0), 3)
            element = ELEMENTS[by_group.index(max(by_group))]
            stats[element] += 1
            sessions.append(
                {
                    "session_code": f"{PREFIX}{module}-{pres}-{student}-W{week:02d}",
                    "student_code": f"{PREFIX}{student}",
                    "course_topic": f"OULAD {module} {pres}",
                    "gamification_element": element,
                    "time_on_task_min": 0,  # в OULAD время не измеряется
                    "tasks_completed": submitted[key, week],
                    "engagement_score": engagement,
                    "reward": round(engagement - 0.5, 3),
                    "notes": (
                        f"OULAD, неделя {week}: кликов {total}, на следующей {next_clicks}; "
                        f"итог курса: {results[key]}. Элемент сопоставлен с типом активности, "
                        "время не измерялось."
                    ),
                }
            )
    return sessions, stats


def remove_oulad(db: Session) -> int:
    stmt = delete(LearningSession).where(LearningSession.session_code.startswith(PREFIX))
    return db.execute(stmt).rowcount


def main() -> None:
    parser = argparse.ArgumentParser(description="Импорт OULAD в базу приложения")
    parser.add_argument("archive", nargs="?", help="путь к zip-архиву OULAD")
    parser.add_argument("--students", type=int, default=200, help="число траекторий, 0 = все")
    parser.add_argument("--course", help="только один курс, например BBB")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--remove", action="store_true", help="удалить данные OULAD из базы")
    args = parser.parse_args()

    if args.remove:
        with SessionLocal() as db:
            count = remove_oulad(db)
            db.commit()
        print(f"Удалено записей OULAD: {count}")
        return
    if not args.archive:
        parser.error("укажите путь к архиву")

    sessions, stats = build_sessions(args.archive, args.students, args.course, args.seed)
    with SessionLocal() as db:  # одна транзакция: при ошибке база не изменится
        removed = remove_oulad(db)
        for start in range(0, len(sessions), BATCH):
            db.execute(insert(LearningSession), sessions[start : start + BATCH])
        db.commit()
        total = db.scalar(select(func.count()).select_from(LearningSession))
    if removed:
        print(f"Прежние записи OULAD заменены: {removed}")
    print(f"Добавлено записей: {len(sessions)} (траекторий: {stats['students']})")
    for element in ELEMENTS:
        print(f"  {element}: {stats[element]}")
    print(f"Пропущено смешанных недель: {stats['mixed']}. Всего записей в базе: {total}")
    if sessions:
        print(f"Пример кода обучающегося: {sessions[0]['student_code']}")


if __name__ == "__main__":
    main()
