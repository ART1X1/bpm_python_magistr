"""Недельная выручка и сравнение учебных баз."""

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import closing, contextmanager
from datetime import date, datetime, time as midnight, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

LOG = logging.getLogger(__name__)

PG_SQL = """
SELECT (paid_at AT TIME ZONE 'UTC')::date AS day,
       count(*), count(*) FILTER (WHERE status = 'success'),
       round(coalesce(sum(amount) FILTER (WHERE status = 'success'), 0) * 100)::bigint
FROM prime.payments
WHERE paid_at >= :start AND paid_at < :end
GROUP BY 1 ORDER BY 1
"""

CH_SQL = """
SELECT toDate(paid_at, 'UTC') AS day, count(), countIf(status = 'success'),
       toInt64(round(sumIf(amount, status = 'success') * 100))
FROM prime.payments
WHERE paid_at >= toDateTime({start:UInt32}, 'UTC') AND paid_at < toDateTime({end:UInt32}, 'UTC')
GROUP BY day ORDER BY day
"""


def week(variant):
    if variant < 1:
        raise ValueError("Вариант должен быть положительным")
    first = date(2025, 4, 7) + timedelta(days=variant - 1)
    days = [first + timedelta(days=i) for i in range(7)]
    return days, ("USD", "CNY", "JPY")[(variant - 1) % 3]


@contextmanager
def connect(name):
    if name == "pg":
        from sqlalchemy import text
        from prime.config import get_engine

        engine = get_engine()
        try:
            with engine.connect() as conn:
                conn.execute(text("SET TIME ZONE 'UTC'"))
                yield lambda bounds: conn.execute(text(PG_SQL), bounds).fetchall()
        finally:
            engine.dispose()
    else:
        import clickhouse_connect
        from dotenv import find_dotenv, load_dotenv

        load_dotenv(find_dotenv(usecwd=True))
        client = clickhouse_connect.get_client(
            host=os.environ["CH_HOST"], port=int(os.environ["CH_PORT"]),
            username=os.getenv("CH_USER") or os.environ["CH_USERNAME"],
            password=os.environ["CH_PASSWORD"], secure=True,
        )
        try:
            def query(bounds):
                params = {key: int(value.timestamp()) for key, value in bounds.items()}
                return client.query(CH_SQL, parameters=params).result_rows
            yield query
        finally:
            client.close()


def bounds_for(days):
    return {key: datetime.combine(day, midnight.min, tzinfo=timezone.utc)
            for key, day in [("start", days[0]), ("end", days[-1] + timedelta(days=1))]}


def normalize(rows, days):
    values = {day: [int(x) for x in (attempts, successful, revenue)]
              for day, attempts, successful, revenue in rows}
    return [values.get(day, [0, 0, 0]) for day in days]


def compare(days, pg, ch):
    for day, left, right in zip(days, pg, ch, strict=True):
        if left != right:
            raise ValueError(f"Расхождение за {day}: PostgreSQL {left}, ClickHouse {right}")


def open_cbr(url, timeout):
    import ssl
    import truststore

    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return urlopen(url, timeout=timeout, context=context)
    

def fetch_rate(day, currency):
    url = "https://www.cbr.ru/scripts/XML_daily.asp?date_req=" + day.strftime("%d/%m/%Y")
    for attempt in range(1, 4):
        retry = True
        try:
            with open_cbr(url, timeout=8) as response:
                root = ET.fromstring(response.read())
            rate_day = datetime.strptime(root.attrib["Date"], "%d.%m.%Y").date()
            item = next(v for v in root.findall("Valute") if v.findtext("CharCode") == currency)
            unit = item.findtext("VunitRate")
            if unit:
                rate = Decimal(unit.replace(",", "."))
            else:
                rate = Decimal(item.findtext("Value", "").replace(",", ".")) / Decimal(item.findtext("Nominal", ""))
            if not rate.is_finite() or rate <= 0:
                raise ValueError("Некорректный курс")
            return str(rate_day), str(rate), ""
        except HTTPError as exc:
            exc.close()
            reason = f"HTTP {exc.code}"
            retry = exc.code == 429 or 500 <= exc.code < 600
        except (URLError, OSError) as exc:
            reason = type(exc).__name__
        except (ET.ParseError, KeyError, ValueError, ArithmeticError, StopIteration) as exc:
            reason = f"Некорректный XML или курс ({type(exc).__name__})"
            retry = False
        LOG.warning("%s %s попытка %d: %s", day, currency, attempt, reason)
        if not retry or attempt == 3:
            return None, None, reason
        time.sleep(attempt)


def report_rows(days, currency, payments, cache):
    rows = []
    with closing(sqlite3.connect(cache)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS rates (
            day TEXT, currency TEXT, rate_day TEXT NOT NULL, unit TEXT NOT NULL,
            PRIMARY KEY (day, currency))""")
        for day, (attempts, successful, kop) in zip(days, payments, strict=True):
            key = (str(day), currency)
            stored = db.execute("SELECT rate_day, unit FROM rates WHERE day=? AND currency=?", key).fetchone()
            reason = ""
            if stored:
                rate_day, unit = stored
            else:
                rate_day, unit, reason = fetch_rate(day, currency)
                if unit:
                    with db:
                        db.execute("INSERT OR IGNORE INTO rates VALUES (?, ?, ?, ?)", (*key, rate_day, unit))
            rub = Decimal(kop).scaleb(-2)
            foreign = (rub / Decimal(unit)).quantize(Decimal(".01"), rounding=ROUND_HALF_UP) if unit else ""
            rows.append([day, attempts, successful, kop, rub, currency, rate_day or "", unit or "", foreign, reason])
    return rows


def table(headers, rows):
    print("| " + " | ".join(headers) + " |")
    print("|" + "---|" * len(headers))
    for row in rows:
        print("| " + " | ".join(map(str, row)) + " |")


def peak_mib():
    import resource  # macOS и Linux
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 1024)


def run_db(name, days, repeats=0):
    bounds = bounds_for(days)
    times = []
    try:
        with connect(name) as query:
            rows = query(bounds)  # в режиме замеров это прогрев
            baseline = normalize(rows, days)
            for _ in range(repeats):
                start = time.perf_counter()
                rows = query(bounds)
                times.append((time.perf_counter() - start) * 1000)
                compare(days, baseline, normalize(rows, days))
    except ValueError as exc:
        if str(exc).startswith("Расхождение за "):
            raise
        raise RuntimeError(f"{name}: {type(exc).__name__}, проверьте параметры запроса и подключения") from None
    except Exception as exc:
        raise RuntimeError(f"{name}: {type(exc).__name__}, проверьте доступ и настройки подключения") from None
    return baseline, times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["report", "bench", "_worker"])
    parser.add_argument("--variant", type=int, required=True)
    parser.add_argument("--cache", default="rates.sqlite3")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--db", choices=["pg", "ch"])
    args = parser.parse_args()
    days, currency = week(args.variant)
    if args.command == "report":
        pg, _ = run_db("pg", days)
        ch, _ = run_db("ch", days)
        compare(days, pg, ch)
        rows = report_rows(days, currency, pg, args.cache)
        table(["День UTC", "Попытки", "Успешные", "Копейки", "Рубли", "Валюта",
               "Дата курса", "₽ за единицу", "В валюте", "Причина пропуска"], rows)
        return
    if args.repeats < 3:
        parser.error("Для сравнения нужны минимум три повтора")
    if args.command == "_worker":
        values, times = run_db(args.db, days, args.repeats)
        print(json.dumps([values, times, peak_mib()]))
        return
    result = []
    for name in ("pg", "ch"):
        cmd = [sys.executable, "-m", "prime.hw4", "_worker", "--db", name,
               "--variant", str(args.variant), "--repeats", str(args.repeats)]
        output = subprocess.check_output(cmd, text=True)
        result.append(json.loads(output))
    compare(days, result[0][0], result[1][0])
    print(f"Период UTC: {days[0]} — {days[-1]}. Python: {sys.platform}, {sys.version.split()[0]}.")
    table(["База", "Повторы, мс", "Медиана, мс", "Пик RSS клиента, МиБ"],
          [[name, ", ".join(f"{t:.2f}" for t in times), f"{median(times):.2f}", f"{rss:.2f}"]
           for name, (_, times, rss) in zip(("PostgreSQL", "ClickHouse"), result)])


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")
    try:
        main()
    except (RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        LOG.error("%s", error)
        sys.exit(1)
