"""
Работа с Postgres напрямую (без Google Apps Script).

Интерфейс функций (login / check_inn / attach / add_tt) специально оставлен
прежним: те же аргументы, те же ключи в ответе. Поэтому bot.py менять
из-за перехода на базу не пришлось.

Все функции возвращают словарь и НИКОГДА не бросают исключение наружу —
при проблеме с базой вернётся {"success": False, "message": "..."},
которое bot.py уже умеет показывать пользователю.
"""

import asyncio
import collections
import contextvars
import json
import logging
import re
import secrets

import asyncpg

import notify

from config import DATABASE_URL
# Рабочие дни недели берём из того же справочника, что и бот: если список
# когда-нибудь изменится (появится суббота), правило пересчёта визитов
# не должно остаться с прежними пятью днями.
from data import DAYS as WORK_DAYS

logger = logging.getLogger(__name__)

# Порог схожести названий (0..1). 0.35 ловит "MUXAYYO TRADE" против
# "MUHAYO TRADE" (сходство 0.5) и при этом не выдаёт случайные совпадения.
# Снизишь — будет больше ложных срабатываний, повысишь — опечатки начнут
# проскакивать мимо.
SIMILARITY_THRESHOLD = 0.35
SIMILAR_LIMIT = 3

POOL_MIN_SIZE = 1
POOL_MAX_SIZE = 10
COMMAND_TIMEOUT = 15  # секунд на один запрос

_pool: asyncpg.Pool | None = None


async def _init_connection(conn):
    """
    Выполняется для каждого нового соединения в пуле.

    pg_trgm сравнивает строки оператором %, а порог срабатывания хранится
    в настройке соединения. Без этой строки порог был бы 0.3 по умолчанию,
    и он бы не совпадал с SIMILARITY_THRESHOLD, по которому мы потом
    отсеиваем результаты.
    """
    await conn.execute(f"SET pg_trgm.similarity_threshold = {SIMILARITY_THRESHOLD}")


async def get_pool() -> asyncpg.Pool:
    """
    Пул соединений создаётся один раз при первом обращении и живёт до
    остановки бота. Открывать соединение на каждый запрос — дорого:
    это TCP + TLS + аутентификация каждый раз.
    """
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(
            DATABASE_URL,
            min_size=POOL_MIN_SIZE,
            max_size=POOL_MAX_SIZE,
            command_timeout=COMMAND_TIMEOUT,
            setup=_init_connection,
        )
        logger.info("Пул соединений с Postgres создан")
    return _pool


async def close_pool():
    """Вызывается при остановке бота (в finally у main в bot.py)."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None
        logger.info("Пул соединений с Postgres закрыт")


def _db_error(e: Exception) -> dict:
    """
    Отказ по базе — одинаковым текстом для всех экранов.

    Название класса ошибки в сообщении обязательно: у таймаута текста
    нет вовсе, и на экране оставалось «не отвечает ()» — по таким
    скобкам не понять, упал запрос или просто не дождался ответа.
    """
    logger.exception("Ошибка при обращении к базе данных")
    opisanie = str(e).strip() or type(e).__name__
    if isinstance(e, asyncio.TimeoutError):
        opisanie = f"запрос не уложился в {COMMAND_TIMEOUT} с"
    return {
        "success": False,
        "message": f"База данных сейчас не отвечает: {opisanie}. "
                   f"Попробуйте ещё раз через минуту.",
    }


# ======================================================================
# АВТОРИЗАЦИЯ
# ======================================================================

async def login(login_value: str, password: str) -> dict:
    login_value = (login_value or "").strip().lower()
    password = (password or "").strip()

    if not login_value or not password:
        return {"success": False, "message": "Заполните логин и пароль"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT login,
                       COALESCE(role, 'agent') AS role,
                       -- У агента бренд всегда есть: если колонка пустая,
                       -- берём первые две буквы логина. У админа и оператора
                       -- пустой бренд означает «все бренды», поэтому
                       -- подставлять туда буквы логина нельзя: иначе
                       -- у логина operator появился бы «бренд OP».
                       CASE WHEN COALESCE(role, 'agent') IN ('admin', 'operator', 'manager')
                            THEN brand
                            ELSE COALESCE(brand, upper(left(login, 2)))
                       END AS brand,
                       supervisor
                  FROM users
                 WHERE login = $1 AND password = $2
                """,
                login_value,
                password,
            )
    except Exception as e:
        return _db_error(e)

    if row is None:
        return {"success": False, "message": "Неверный логин или пароль"}

    return {
        "success": True,
        "message": "Успешный вход!",
        "role": row["role"],
        "brand": row["brand"],
        "supervisor": row["supervisor"],
        "user": {"login": row["login"], "role": row["role"], "brand": row["brand"]},
    }


async def change_password(login_value: str, current_password: str, new_password: str) -> dict:
    """
    Текущий пароль проверяется прямо в UPDATE (условие в WHERE), а не отдельным
    SELECT'ом: так между проверкой и записью не остаётся промежутка, и всё
    делается одним обращением к базе.

    RETURNING login возвращает строку только если UPDATE реально что-то изменил.
    Если пришло None — либо логина нет, либо текущий пароль не совпал.
    Пользователю не уточняем, что именно: это подсказка для перебора.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            updated = await conn.fetchval(
                """
                UPDATE users
                   SET password = $3
                 WHERE login = $1
                   AND password = $2
             RETURNING login
                """,
                (login_value or "").strip().lower(),
                current_password,
                new_password,
            )
    except Exception as e:
        return _db_error(e)

    if updated is None:
        return {"success": False, "message": "Текущий пароль неверный"}

    return {"success": True, "message": "Пароль изменён"}


# ======================================================================
# АДМИН-ПАНЕЛЬ
# ======================================================================

async def list_brands() -> dict:
    """
    Бренды, которые есть в базе, со счётчиками.

    Нужен общему админу: он входит одним логином и первым шагом выбирает,
    чей бренд смотреть.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH b AS (
                    SELECT COALESCE(brand, upper(left(login, 2))) AS brand,
                           upper(login) AS agent
                      FROM users
                     WHERE COALESCE(role, 'agent') IN ('agent', 'agent_bazar', 'agents_week')
                    UNION
                    SELECT upper(left(agent, 2)), upper(agent)
                      FROM attachments
                     WHERE agent IS NOT NULL AND agent <> ''
                )
                SELECT b.brand,
                       count(DISTINCT b.agent)        AS agents,
                       count(DISTINCT t.point_code)   AS points
                  FROM b
             LEFT JOIN attachments t ON upper(t.agent) = b.agent
                 WHERE b.brand IS NOT NULL AND b.brand <> ''
                 GROUP BY b.brand
                 ORDER BY agents DESC, b.brand
                """
            )
    except Exception as e:
        return _db_error(e)

    return {
        "success": True,
        "brands": [
            {"brand": r["brand"], "agents": r["agents"], "points": r["points"]}
            for r in rows
        ],
    }


# Нарушения считаются одинаково на всех трёх уровнях — бренд,
# супервайзер, агент. Если держать их тремя отдельными запросами, то
# рано или поздно уровни разойдутся: внутри агента проблема есть, а в
# бренде её нет, и доверять сводке станет нельзя. Поэтому определения
# лежат здесь одним куском и подставляются в оба запроса
_NARUSHENIYA_CTE = """
    -- Одна строка на пару «агент + точка»: сколько дней занято, ТОП ли
    -- точка, сетевая ли. Это единственный проход по attachments —
    -- дальше считаем уже по этой заготовке.
    --
    -- Раньше здесь было четыре отдельных набора, и два из них
    -- пересчитывали всю таблицу внутри подзапроса на каждого агента.
    -- На трёх сотнях точек это незаметно, на ста пятидесяти тысячах
    -- строк запрос переставал укладываться в отведённые ему секунды
    po_tochkam AS (
        SELECT upper(a.agent)                       AS agent,
               a.point_code,
               upper(left(a.agent, 2))              AS brand,
               -- Именно DISTINCT: дубль строки — это не второй день
               -- визита. Со счётом по строкам точка с продублированной
               -- записью выглядела нарушением на ровном месте
               count(DISTINCT a.visit_day)          AS dnei,
               COALESCE(max(c.is_top::int), 0) = 1  AS is_top,
               COALESCE(max(c.type), 'def')         AS tip
          FROM attachments a
     LEFT JOIN client_base c ON c.point_code = a.point_code
         WHERE a.agent IS NOT NULL AND btrim(a.agent) <> ''
         GROUP BY upper(a.agent), a.point_code, upper(left(a.agent, 2))
    ),
    -- Точка, где у одного бренда больше одного агента. Сетевые не в счёт
    mnogo_agentov AS (
        SELECT point_code, brand
          FROM po_tochkam
         WHERE tip <> 'chain'
         GROUP BY point_code, brand
        HAVING count(*) > 1
    ),
    -- Нагрузка по дням недели: день сверх нормы — тоже нарушение,
    -- и по недельной сумме его не видно
    po_dnyam AS (
        SELECT upper(a.agent) AS agent, a.visit_day,
               count(DISTINCT COALESCE(NULLIF(c.inn, ''), a.point_code)) AS n
          FROM attachments a
     LEFT JOIN client_base c ON c.point_code = a.point_code
         WHERE a.agent IS NOT NULL AND btrim(a.agent) <> ''
           AND a.visit_day IS NOT NULL AND a.visit_day <> ''
         GROUP BY upper(a.agent), a.visit_day
    ),
    pik AS (
        SELECT agent, max(n) AS peak FROM po_dnyam
         WHERE agent NOT IN (SELECT upper(login) FROM users WHERE role IN ('agent_bazar', 'agents_week'))
         GROUP BY agent
    ),
    -- Сводка по агенту. Нарушение — либо дней на точке больше нормы
    -- (у ТОП своя, у обычной своя), либо на точке второй агент бренда
    svodka AS (
        SELECT p.agent,
               count(*) FILTER (
                   -- Агент-базарщик ездит на точку каждый день: правило
                   -- «дней на точке» к нему не применяется
                   WHERE (p.dnei > CASE WHEN p.is_top
                                        THEN $2::int ELSE $3::int END
                          AND p.agent NOT IN (SELECT upper(login) FROM users WHERE role IN ('agent_bazar', 'agents_week')))
                      OR (p.point_code, p.brand) IN
                         (SELECT point_code, brand FROM mnogo_agentov)
               ) AS problems
          FROM po_tochkam p
         GROUP BY p.agent
    ),
    po_agentam AS (
        SELECT upper(u.login)           AS agent,
               upper(u.supervisor)      AS supervisor,
               COALESCE(s.problems, 0)  AS problems,
               COALESCE(k.peak, 0)      AS peak
          FROM users u
     LEFT JOIN svodka s ON s.agent = upper(u.login)
     LEFT JOIN pik    k ON k.agent = upper(u.login)
         WHERE COALESCE(u.role, 'agent') IN ('agent', 'agent_bazar', 'agents_week')
    )
"""


async def list_supervisors(search: str = "", brand: str = "") -> dict:
    """
    Супервайзеры со сводкой нарушений — для общего входа и для оператора.

    Нарушения нужны прямо здесь: без них список — просто перечень имён,
    и чтобы понять, где разбираться, пришлось бы открывать каждого.
    """
    pattern = f"%{(search or '').strip().upper()}%"
    brand = (brand or "").strip().upper()

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                WITH {_NARUSHENIYA_CTE}
                SELECT upper(u.login)              AS supervisor,
                       u.brand                     AS brand,
                       count(pa.agent)             AS agents,
                       COALESCE(sum(pa.problems), 0)                  AS problems,
                       count(*) FILTER (WHERE pa.problems > 0)        AS bad_agents,
                       count(*) FILTER (WHERE pa.peak > $4::int)      AS over_agents
                  FROM users u
             LEFT JOIN po_agentam pa ON pa.supervisor = upper(u.login)
                 WHERE u.role = 'supervisor'
                   AND upper(u.login) LIKE $1
                   AND ($5 = '' OR upper(COALESCE(u.brand, '')) = $5)
                 GROUP BY u.login, u.brand
                 ORDER BY u.brand, u.login
                """,
                pattern, MAX_VISIT_DAYS, MAX_VISIT_DAYS_REGULAR,
                MAX_VISITS_PER_DAY, brand,
            )
    except Exception as e:
        return _db_error(e)

    return {"success": True, "supervisors": [
        {"supervisor": r["supervisor"], "brand": r["brand"],
         "agents": r["agents"],
         # Проблемных точек всего у команды. int обязателен: sum() в
         # Postgres возвращает numeric, а Decimal в JSON не уходит —
         # ответ падал бы уже на отдаче, а не на запросе
         "problems": int(r["problems"] or 0),
         # Сколько агентов задеты — по этому числу понятно, разовая это
         # беда или у всей команды
         "badAgents": r["bad_agents"],
         # Сколько агентов перебрали норму дня
         "overAgents": r["over_agents"]}
        for r in rows
    ]}


async def list_brands(search: str = "") -> dict:
    """
    Бренды со сводкой — первый экран цепочки «бренд → супервайзер →
    агент → точка».

    Бренд берётся из карточки супервайзера, а не из первых двух букв
    логина: у супервайзера бренд записан явно, и один бренд может
    вести несколько человек.
    """
    pattern = f"%{(search or '').strip().upper()}%"
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                WITH {_NARUSHENIYA_CTE}
                SELECT upper(COALESCE(u.brand, '—'))     AS brand,
                       count(DISTINCT upper(u.login))    AS supervisors,
                       count(pa.agent)                   AS agents,
                       COALESCE(sum(pa.problems), 0)              AS problems,
                       count(*) FILTER (WHERE pa.problems > 0)    AS bad_agents,
                       count(*) FILTER (WHERE pa.peak > $4::int)  AS over_agents
                  FROM users u
             LEFT JOIN po_agentam pa ON pa.supervisor = upper(u.login)
                 WHERE u.role = 'supervisor'
                   AND upper(COALESCE(u.brand, '')) LIKE $1
                 GROUP BY upper(COALESCE(u.brand, '—'))
                 ORDER BY problems DESC, brand
                """,
                pattern, MAX_VISIT_DAYS, MAX_VISIT_DAYS_REGULAR,
                MAX_VISITS_PER_DAY,
            )
    except Exception as e:
        return _db_error(e)

    return {"success": True, "brands": [
        {"brand": r["brand"], "supervisors": r["supervisors"],
         "agents": r["agents"], "problems": int(r["problems"] or 0),
         "badAgents": r["bad_agents"], "overAgents": r["over_agents"]}
        for r in rows
    ]}


async def list_agents(supervisor: str, search: str = "") -> dict:
    """
    Агенты одного супервайзера со сводкой: сколько точек и сколько
    из них с проблемами. Проблемные точки показываются первыми, поэтому
    их счётчик нужен уже в списке агентов.
    """
    supervisor = (supervisor or "").strip().upper()
    if not supervisor:
        return {"success": False, "message": "Не указан супервайзер"}

    pattern = f"%{(search or '').strip().upper()}%"

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH my_agents AS (
                    SELECT upper(login) AS agent
                      FROM users
                     WHERE upper(supervisor) = $1
                ),
                -- Дней на точке больше нормы. Норма зависит от точки:
                -- ТОП — до трёх, обычная — один. Сравнение с тройкой для
                -- всех подряд показывало ноль проблем у агента, у которого
                -- каждая обычная точка стояла на двух днях.
                too_many AS (
                    SELECT upper(a.agent) AS agent, a.point_code
                      FROM attachments a
                 LEFT JOIN client_base c ON c.point_code = a.point_code
                     WHERE upper(a.agent) IN (SELECT agent FROM my_agents)
                       AND upper(a.agent) NOT IN (SELECT upper(login) FROM users WHERE role IN ('agent_bazar', 'agents_week'))
                     GROUP BY upper(a.agent), a.point_code, COALESCE(c.is_top, false)
                    -- Приведение к int обязательно: рядом стоит текстовый
                    -- параметр поиска, и без него драйвер решает, что
                    -- это тоже текст, и падает на «bigint > text»
                    HAVING count(DISTINCT a.visit_day)
                           > CASE WHEN COALESCE(c.is_top, false)
                                  THEN $3::int ELSE $4::int END
                ),
                -- на точке несколько агентов ТОГО ЖЕ бренда, что и наш агент
                -- (чужие бренды к его проблемам отношения не имеют,
                --  сетевые точки не считаются)
                same_brand AS (
                    SELECT a.point_code, upper(left(a.agent, 2)) AS brand
                      FROM attachments a
                 LEFT JOIN client_base c ON c.point_code = a.point_code
                     WHERE COALESCE(c.type, 'def') <> 'chain'
                       AND a.agent IS NOT NULL
                     GROUP BY a.point_code, upper(left(a.agent, 2))
                    HAVING count(DISTINCT upper(a.agent)) > 1
                ),
                -- Нагрузка по дням недели. Нужна с тех пор, как смена дня
                -- перестала упираться в норму: перенести точку на занятый
                -- день теперь можно, и перегруженный день обязан быть
                -- виден в списке, а не только внутри карточки агента
                po_dnyam AS (
                    SELECT upper(a.agent) AS agent, a.visit_day,
                           count(DISTINCT COALESCE(NULLIF(c.inn, ''),
                                                   a.point_code)) AS n
                      FROM attachments a
                 LEFT JOIN client_base c ON c.point_code = a.point_code
                     WHERE upper(a.agent) IN (SELECT agent FROM my_agents)
                       AND upper(a.agent) NOT IN (SELECT upper(login) FROM users WHERE role IN ('agent_bazar', 'agents_week'))
                       AND a.visit_day IS NOT NULL AND a.visit_day <> ''
                     GROUP BY upper(a.agent), a.visit_day
                ),
                -- Самый тяжёлый день каждого агента
                pik AS (
                    SELECT DISTINCT ON (agent) agent, visit_day, n
                      FROM po_dnyam
                     ORDER BY agent, n DESC, visit_day
                )
                -- Точки считаются по уникальным ИНН — тем же счётом, что
                -- и лимит внутри карточки агента. Иначе в списке было бы
                -- одно число, а на экране самого агента другое.
                SELECT m.agent,
                       count(DISTINCT COALESCE(NULLIF(cb.inn, ''), t.point_code)) AS points,
                       -- Визиты за неделю: одна поездка на одну точку в один
                       -- день. Три кода одного магазина в понедельник — это
                       -- один визит, поэтому пара (день, ИНН), а не строки.
                       --
                       -- FILTER обязателен: соединение внешнее, и у агента
                       -- без точек пара выходит (NULL, NULL). Сама пара при
                       -- этом не NULL, и count посчитал бы её за единицу —
                       -- агент с нулём точек показывал «1 визит».
                       count(DISTINCT (t.visit_day,
                             COALESCE(NULLIF(cb.inn, ''), t.point_code)))
                           FILTER (WHERE t.point_code IS NOT NULL) AS visits,
                       count(DISTINCT t.point_code) FILTER (
                           WHERE (t.point_code, left(m.agent, 2)) IN
                                 (SELECT point_code, brand FROM same_brand)
                              OR (m.agent, t.point_code) IN
                                 (SELECT agent, point_code FROM too_many)
                       ) AS problems,
                       max(pk.visit_day) AS peak_day,
                       COALESCE(max(pk.n), 0) AS peak_count
                  FROM my_agents m
             LEFT JOIN attachments t  ON upper(t.agent) = m.agent
             LEFT JOIN client_base cb ON cb.point_code = t.point_code
             LEFT JOIN pik pk         ON pk.agent = m.agent
                 WHERE m.agent LIKE $2
                 GROUP BY m.agent
                 ORDER BY problems DESC, visits DESC, m.agent
                """,
                supervisor, pattern, MAX_VISIT_DAYS, MAX_VISIT_DAYS_REGULAR,
            )
            bazar = {r["l"] for r in await conn.fetch(
                "SELECT upper(login) AS l FROM users WHERE role IN ('agent_bazar', 'agents_week')")}
    except Exception as e:
        return _db_error(e)

    capacity = MAX_VISITS_PER_DAY * len(WORK_DAYS)

    return {
        "success": True,
        "supervisor": supervisor,
        "weekCapacity": capacity,
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
        "agents": [
            {
                "agent": r["agent"],
                "points": r["points"],
                "visits": r["visits"],
                "problems": r["problems"],
                # Перебор по визитам — отдельная беда, не «проблемная точка»:
                # в списке он должен быть виден сразу, без открытия агента
                # У базарщика норма — 180 ТОЧЕК, визиты не считаются
                "isBazar": r["agent"] in bazar,
                "overBy": (max(0, r["points"] - BAZAR_MAX_POINTS)
                           if r["agent"] in bazar
                           else max(0, r["visits"] - capacity)),
                # Самый тяжёлый день и насколько он выше нормы. Неделя
                # может быть в порядке, а один день — забит вдвое: по
                # недельной сумме этого не видно
                "peakDay": r["peak_day"] or "",
                "peakCount": r["peak_count"],
                "dayOverBy": max(0, r["peak_count"] - MAX_VISITS_PER_DAY),
            }
            for r in rows
        ],
    }


async def agent_points(agent: str, brand: str = "", search: str = "") -> dict:
    """
    Точки агента с пометкой проблем.

    Проблемы бывают двух видов:
      days  — у агента на точке больше трёх дней визита;
      brand — на точке стоит ещё один агент того же бренда.

    Сетевые точки (type='chain') из второй проверки исключены: там несколько
    агентов одного бренда — норма.

    Проблемные точки идут первыми: ради них панель и открывают.
    """
    agent = (agent or "").strip().upper()
    if not agent:
        return {"success": False, "message": "Не указан агент"}

    like = f"%{search.strip().upper()}%" if (search or "").strip() else ""

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                WITH mine AS (
                    SELECT t.point_code,
                           -- Счёт и перечень дней обязаны сходиться:
                           -- строка «2 дня» под списком из одного дня
                           -- означала бы дубль, а не второй день
                           count(DISTINCT t.visit_day)           AS day_count,
                           string_agg(DISTINCT t.visit_day, ', ') AS days,
                           max(t.point_name)                     AS fallback_name
                      FROM attachments t
                     WHERE upper(t.agent) = $1
                     GROUP BY t.point_code
                ),
                conflicts AS (
                    SELECT a.point_code,
                           count(DISTINCT upper(a.agent)) AS agents_same_brand
                      FROM attachments a
                     WHERE a.point_code IN (SELECT point_code FROM mine)
                       AND a.agent IS NOT NULL
                       AND upper(left(a.agent, 2)) = left($1, 2)
                     GROUP BY a.point_code
                )
                SELECT m.point_code,
                       COALESCE(c.point_name, m.fallback_name) AS point_name,
                       c.inn,
                       COALESCE(c.status, 0)      AS status,
                       COALESCE(c.type, 'def')    AS type,
                       COALESCE(c.is_top, false)  AS is_top,
                       m.days,
                       m.day_count,
                       COALESCE(f.agents_same_brand, 1) AS agents_same_brand
                  FROM mine m
             LEFT JOIN client_base c ON c.point_code = m.point_code
             LEFT JOIN conflicts  f ON f.point_code = m.point_code
                 WHERE $2 = ''
                    OR upper(COALESCE(c.point_name, m.fallback_name)) LIKE $2
                    OR m.point_code LIKE $2
                    OR c.inn LIKE $2
                 ORDER BY point_name
                """,
                agent, like,
            )
    except Exception as e:
        return _db_error(e)

    bazar = await is_bazar(agent)
    points = []
    for r in rows:
        problems = []
        is_top = bool(r["is_top"])
        # Сколько дней разрешено именно здесь: ТОП — до трёх, обычной — один.
        # Базарщик ездит на точку каждый день — ограничения по дням нет
        max_here = len(BAZAR_DAYS) if bazar else max_days_for(is_top)

        if r["day_count"] > max_here:
            problems.append("days")
        if r["agents_same_brand"] > 1 and r["type"] != "chain":
            problems.append("brand")

        points.append({
            "pointCode": r["point_code"],
            "pointName": r["point_name"] or "—",
            "inn": r["inn"] or "",
            "status": r["status"],
            "type": r["type"],
            "isTop": is_top,
            "days": r["days"] or "",
            "dayCount": r["day_count"],
            "maxDaysHere": max_here,
            "problems": problems,
        })

    # Изменения, которые ждут оператора: супервайзер видит их сразу — на
    # своей точке пометкой, а входящие точки (прикрепление, новая ТТ,
    # передача этому агенту) — отдельными карточками сверху
    pend = await pending_for_agent(agent)
    by_code = {p["pointCode"]: p for p in points}
    incoming = []
    for q in pend:
        if q["pointCode"] in by_code and not q["incoming"]:
            by_code[q["pointCode"]]["pending"] = q["label"]
        elif q["incoming"] and q["pointCode"] not in by_code:
            incoming.append({
                "pointCode": q["pointCode"] or "новая ТТ",
                "pointName": q["pointName"] or "—", "inn": q["inn"], "status": 0,
                "type": "def", "isTop": False, "days": q["days"],
                "dayCount": len(split_days(q["days"])), "maxDaysHere": 1,
                "problems": [], "pending": q["label"], "incoming": True,
            })

    # Сверху — то, что ждёт оператора, потом проблемные, внутри по алфавиту
    points.sort(key=lambda p: (not p.get("pending"), not p["problems"], p["pointName"]))
    points = incoming + points

    # Нагрузка считается по ВСЕЙ базе агента, а не по показанному списку:
    # при поиске в списке остаётся пара точек, а лимит всё равно про все
    load = await agent_load(agent)

    return {
        "success": True,
        "agent": agent,
        "points": points,
        "problemCount": sum(1 for p in points if p["problems"]),
        "pendingCount": len(pend),
        # Правила и факт для шапки панели
        "pointCount": load.get("pointCount", 0),
        "dayLoad": load.get("dayLoad", {}),
        "workDays": await free_work_days(agent),
        "isBazar": bazar,
        "pointCapacity": BAZAR_MAX_POINTS if bazar else None,
        "weekVisits": load.get("weekVisits", 0),
        "weekCapacity": load.get("weekCapacity", 0),
        "topCount": sum(1 for p in points if p["isTop"]),
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
        "maxDays": MAX_VISIT_DAYS,
        "maxDaysRegular": MAX_VISIT_DAYS_REGULAR,
    }


async def pending_for_agent(agent: str) -> list:
    """Заявки, которые ждут оператора и касаются этого агента — для панели."""
    agent = (agent or "").strip().upper()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT kind, agent, point_code, point_name, inn, visit_day, payload
                  FROM operator_requests
                 WHERE status = 'pending'
                   AND (upper(agent) = $1
                        OR upper(payload->'_op'->'args'->>'to_agent') = $1)
                 ORDER BY created_at, id
                """, agent)
    except Exception:
        logger.exception("Не удалось получить заявки агента %s", agent)
        return []
    out = []
    for r in rows:
        payload = json.loads(r["payload"]) if r["payload"] else {}
        a = (payload.get("_op") or {}).get("args") or {}
        fn = (payload.get("_op") or {}).get("fn")
        days = r["visit_day"] or ""
        incoming = False
        if r["kind"] == "add":
            label, incoming = f"новая ТТ на {days}", True
        elif fn == "attach":
            label, incoming = f"прикрепление на {days}", True
        elif fn == "transfer_point" and (a.get("to_agent") or "").upper() == agent:
            label, incoming = f"передаётся от {(r['agent'] or '').upper()} на {days}", True
        elif fn == "transfer_point":
            label = f"передаётся агенту {(a.get('to_agent') or '').upper()}"
        elif fn == "set_visit_days":
            label = f"дни: {payload.get('Было', '')} → {payload.get('Станет', '')}"
        elif fn == "unattach_days":
            label = f"снять дни: {', '.join(a.get('days') or [])}"
        elif fn == "unattach_agent":
            label = "открепление агента"
        else:
            continue
        out.append({"pointCode": r["point_code"] or "", "pointName": r["point_name"] or "",
                    "inn": r["inn"] or "", "days": days, "label": label,
                    "incoming": incoming})
    return out


async def point_details(point_code: str, agent: str = "") -> dict:
    """
    Разбор одной точки: кто на ней стоит, с какими днями и в чём проблема.
    Используется окном, которое открывается по клику на проблемную точку.
    """
    point_code = (point_code or "").strip()
    if not point_code:
        return {"success": False, "message": "Не указана точка"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            info = await conn.fetchrow(
                """
                SELECT point_name, inn, COALESCE(type, 'def') AS type,
                       COALESCE(status, 0) AS status,
                       COALESCE(is_top, false) AS is_top
                  FROM client_base WHERE point_code = $1
                """,
                point_code,
            )
            rows = await conn.fetch(
                """
                SELECT upper(agent) AS agent,
                       string_agg(DISTINCT visit_day, ', ') AS days,
                       count(DISTINCT visit_day) AS day_count,
                       max(point_name) AS point_name
                  FROM attachments
                 WHERE point_code = $1 AND agent IS NOT NULL
                 GROUP BY upper(agent)
                 ORDER BY 1
                """,
                point_code,
            )
    except Exception as e:
        return _db_error(e)

    point_type = (info["type"] if info else "def")
    is_top = bool(info["is_top"]) if info else False
    # Норма дней зависит от точки: ТОП — до трёх, обычная — один
    max_here = max_days_for(is_top)
    bazar_set = await bazar_logins()

    agents = [
        {
            "agent": r["agent"],
            "days": r["days"] or "",
            "dayList": split_days(r["days"]),
            "dayCount": r["day_count"],
            "tooManyDays": r["day_count"] > max_here and r["agent"] not in bazar_set,
        }
        for r in rows
    ]

    # Всё считаем в рамках бренда открытого агента: агенты других брендов
    # на этой же точке — не его проблема и не должны попадать в окно разбора
    brand = agent_brand(agent) if agent else ""
    same_brand = [a for a in agents if agent_brand(a["agent"]) == brand] if brand else agents

    # Лишние дни — персональная проблема конкретного агента
    over_days = [a for a in (
        [x for x in agents if x["agent"] == agent] if agent else agents
    ) if a["tooManyDays"]]

    problems = []
    if over_days:
        problems.append("days")
    if point_type != "chain" and len(same_brand) > 1:
        problems.append("brand")

    return {
        "success": True,
        "pointCode": point_code,
        "pointName": (info["point_name"] if info else None) or (rows[0]["point_name"] if rows else "—"),
        "inn": (info["inn"] if info else "") or "",
        "type": point_type,
        "isTop": is_top,
        "status": (info["status"] if info else 0),
        "agents": agents,
        "sameBrandAgents": same_brand,
        "overDaysAgents": over_days,
        "problems": problems,
        "maxDays": max_here,
        "maxDaysTop": MAX_VISIT_DAYS,
        "workDays": await free_work_days(agent),
    }


# ----------------------------------------------------------------------
# ВСЕ ИЗМЕНЕНИЯ ПРИКРЕПЛЕНИЙ ИДУТ ЧЕРЕЗ ЗАЯВКУ ОПЕРАТОРУ.
#
# База бота синхронизируется с CRM, поэтому менять attachments напрямую
# нельзя: сначала оператор проводит изменение в CRM и нажимает «Готово»,
# и только тогда оно применяется здесь.
#
# Как это устроено: функции attach / set_visit_days / transfer_point /
# unattach_* проверяют правила как обычно, а в самый момент записи, если
# APPLYING не включён, вместо записи кладут заявку в operator_requests
# (queue_change). При «Готово» тот же вызов выполняется ещё раз с
# APPLYING = True — уже по-настоящему, с повторной проверкой правил.
# ----------------------------------------------------------------------
APPLYING = contextvars.ContextVar("applying_change", default=False)

# Заявки, созданные супервайзером из панели (агенту о них не пишем)
PANEL_KINDS = {"days": "Смена дней", "transfer": "Передача точки",
               "unattach": "Открепление"}
KIND_LABELS = {"add": "Добавление ТТ", "attach": "Прикрепление", **PANEL_KINDS}


async def _point_title(point_code: str) -> str:
    """Название точки для карточки заявки."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            name = await conn.fetchval(
                "SELECT point_name FROM client_base WHERE point_code = $1 "
                "ORDER BY (point_name IS NULL OR point_name = '') LIMIT 1",
                point_code)
            if not name:
                name = await conn.fetchval(
                    "SELECT max(point_name) FROM attachments WHERE point_code = $1",
                    point_code)
    except Exception:
        return ""
    return name or ""


async def queue_change(kind: str, agent: str, point_code: str, point_name: str,
                       visit_day: str, op: dict, readable: dict,
                       by_login: str = "", tg_id=None, source: str = "",
                       ok_message: str = "", warning: str = "") -> dict:
    """
    Кладёт изменение в лист оператора вместо прямой записи в базу.

    op — что выполнить при «Готово»: {"fn": имя, "args": {...}}.
    readable — строки для карточки оператора (было / стало и т. п.).
    """
    agent = (agent or "").strip().upper()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            dup = await conn.fetchval(
                """
                SELECT id FROM operator_requests
                 WHERE status = 'pending' AND payload ? '_op'
                   AND upper(agent) = $1 AND point_code = $2
                 LIMIT 1
                """,
                agent, point_code)
    except Exception as e:
        return _db_error(e)
    if dup:
        return {"success": False,
                "message": "По этой точке уже есть заявка, которая ждёт "
                           "оператора. Дождитесь её проведения."}

    payload = dict(readable)
    payload["_op"] = op
    if by_login:
        payload["Кто изменил"] = by_login.upper()
    res = await create_request({
        "kind": kind, "agent": agent, "pointCode": point_code,
        "pointName": point_name, "visitDay": visit_day, "tgId": tg_id,
        "source": source or ("panel" if kind in PANEL_KINDS else ""),
        "payload": payload,
    })
    if not res.get("success"):
        return {"success": False,
                "message": "Не удалось отправить заявку оператору. "
                           "Попробуйте ещё раз."}
    return {"success": True, "queued": True, "requestId": res["id"],
            "message": ok_message or ("Заявка отправлена оператору. В базе "
                                      "изменение появится после проведения."),
            "warning": warning}


async def apply_change(op: dict) -> dict:
    """Выполняет сохранённое изменение по-настоящему (при «Готово»)."""
    fn, a = op.get("fn"), op.get("args") or {}
    token = APPLYING.set(True)
    try:
        if fn == "attach":
            return await attach(a["agent"], a["point_code"], a.get("point_name", ""),
                                a["visit_day"], source=a.get("source", ""))
        if fn == "set_visit_days":
            return await set_visit_days(a["agent"], a["point_code"], a["days"],
                                        by_login=a.get("by", ""))
        if fn == "transfer_point":
            return await transfer_point(a["point_code"], a["from_agent"],
                                        a["to_agent"], a["days"], by_login=a.get("by", ""))
        if fn == "unattach_days":
            return await unattach_days(a["agent"], a["point_code"], a["days"],
                                       by_login=a.get("by", ""))
        if fn == "unattach_agent":
            return await unattach_agent(a["agent"], a["point_code"],
                                        by_login=a.get("by", ""))
        return {"success": False, "message": f"Неизвестное действие: {fn}"}
    finally:
        APPLYING.reset(token)


async def unattach_days(agent: str, point_code: str, days: list,
                        by_login: str = "") -> dict:
    """Снимает у агента конкретные дни визита на точке."""
    agent = (agent or "").strip().upper()
    days = [d.strip() for d in (days or []) if d and d.strip()]
    if not agent or not point_code or not days:
        return {"success": False, "message": "Не указан агент, точка или дни"}

    if not APPLYING.get():
        return await queue_change(
            "unattach", agent, point_code, await _point_title(point_code),
            ", ".join(days),
            {"fn": "unattach_days", "args": {"agent": agent, "point_code": point_code,
                                              "days": days, "by": by_login}},
            {"Действие": "Снять дни визита", "Снять дни": ", ".join(days)},
            by_login=by_login,
            ok_message="Заявка на открепление дней отправлена оператору. "
                       "Дни снимутся после проведения.")

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM attachments
                 WHERE point_code = $1 AND upper(agent) = $2 AND visit_day = ANY($3::text[])
                """,
                point_code, agent, days,
            )
    except Exception as e:
        return _db_error(e)

    removed = int(result.split()[-1]) if result else 0
    return {"success": True, "removed": removed,
            "message": f"Откреплено дней: {removed}"}


async def unattach_agent(agent: str, point_code: str,
                         by_login: str = "") -> dict:
    """Полностью снимает агента с точки."""
    agent = (agent or "").strip().upper()
    if not agent or not point_code:
        return {"success": False, "message": "Не указан агент или точка"}

    if not APPLYING.get():
        return await queue_change(
            "unattach", agent, point_code, await _point_title(point_code), "",
            {"fn": "unattach_agent", "args": {"agent": agent, "point_code": point_code,
                                               "by": by_login}},
            {"Действие": "Открепить агента от точки полностью"},
            by_login=by_login,
            ok_message=f"Заявка на открепление {agent} отправлена оператору. "
                       "Агент снимется после проведения.")

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            result = await conn.execute(
                "DELETE FROM attachments WHERE point_code = $1 AND upper(agent) = $2",
                point_code, agent,
            )
    except Exception as e:
        return _db_error(e)

    removed = int(result.split()[-1]) if result else 0
    return {"success": True, "removed": removed,
            "message": f"{agent} откреплён от точки (снято дней: {removed})"}


async def set_point_type(point_code: str, point_type: str) -> dict:
    """
    Помечает точку сетевой или обычной.

    Сетевая точка снимает проблему «несколько агентов одного бренда»:
    в сети это нормальная ситуация, а не ошибка прикрепления.
    """
    point_type = (point_type or "").strip().lower()
    if point_type not in ("def", "chain"):
        return {"success": False, "message": "Тип точки может быть только def или chain"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            updated = await conn.fetchval(
                "UPDATE client_base SET type = $2 WHERE point_code = $1 RETURNING point_code",
                point_code, point_type,
            )
    except Exception as e:
        return _db_error(e)

    if updated is None:
        return {"success": False, "message": "Точка не найдена в клиентской базе"}

    return {"success": True, "type": point_type,
            "message": "Точка отмечена как сетевая" if point_type == "chain"
                       else "Точка отмечена как обычная"}


async def set_point_top(point_code: str, is_top: bool) -> dict:
    """
    Помечает точку ТОП или обычной.

    От этого зависит, сколько дней визита на ней можно занять: ТОП — до
    трёх, обычная — ровно один. Отметка отдельная от «сетевой»: точка
    бывает и той, и другой сразу.

    Уже прикреплённые дни при снятии отметки НЕ трогаются: снять лишние —
    осознанное решение супервайзера, и делать это молча за него нельзя.
    Точка просто станет проблемной в списке.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            updated = await conn.fetchval(
                "UPDATE client_base SET is_top = $2 WHERE point_code = $1 RETURNING point_code",
                point_code, bool(is_top),
            )
    except Exception as e:
        return _db_error(e)

    if updated is None:
        return {"success": False, "message": "Точка не найдена в клиентской базе"}

    return {"success": True, "isTop": bool(is_top),
            "message": f"Точка отмечена как ТОП — до {MAX_VISIT_DAYS} дней визита"
                       if is_top else
                       "Точка отмечена как обычная — один день визита в неделю"}


async def transfer_candidates(from_agent: str, point_code: str,
                              supervisor: str = "", any_agent: bool = False) -> dict:
    """
    Кому можно передать точку: агенты того же бренда с запасом до лимита.

    Отдаём вместе с их нагрузкой, чтобы супервайзер выбирал не вслепую:
    сколько у кандидата точек, сколько визитов в каждый день и какие дни
    у него ещё свободны.

    any_agent=True — для общего админа: он видит агентов бренда независимо
    от того, кому они подчиняются. Супервайзер видит только своих.
    """
    from_agent = (from_agent or "").strip().upper()
    brand = agent_brand(from_agent)
    if not brand:
        return {"success": False, "message": "Не указан агент"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT upper(login) AS agent
                  FROM users
                 WHERE COALESCE(role, 'agent') IN ('agent', 'agent_bazar', 'agents_week')
                   AND upper(left(login, 2)) = $1
                   AND upper(login) <> $2
                   AND ($3 OR upper(COALESCE(supervisor, '')) = $4)
                 ORDER BY login
                """,
                brand, from_agent, any_agent, (supervisor or "").strip().upper(),
            )
    except Exception as e:
        return _db_error(e)

    candidates = []
    for r in rows:
        load = await agent_load(r["agent"])
        if not load.get("success"):
            continue

        # Отдающего на точке как бы нет: его снимут при передаче
        check = await check_attach_allowed(point_code, r["agent"],
                                           ignore_agent=from_agent)
        candidates.append({
            "agent": r["agent"],
            "pointCount": load["pointCount"],
            # Чем ещё может нагрузиться агент — это свободные ВИЗИТЫ:
            # отдельного запаса по точкам больше нет
            "freeVisits": max(0, load["weekCapacity"] -
                              (load["pointCount"] if load.get("isBazar")
                               else load["weekVisits"])),
            "isBazar": bool(load.get("isBazar")),
            "dayLoad": load["dayLoad"],
            "fullDays": load["fullDays"],
            "weekVisits": load["weekVisits"],
            # Может ли он вообще взять эту точку и какие дни ему доступны
            "canTake": bool(check.get("allowed")),
            "reason": check.get("reason"),
            "freeDays": check.get("freeDays", []),
            "maxDaysHere": check.get("maxDaysHere", MAX_VISIT_DAYS),
        })

    # Сначала те, кто реально может взять, и у кого больше запаса
    candidates.sort(key=lambda c: (not c["canTake"], -c["freeVisits"], c["agent"]))

    return {
        "success": True,
        "brand": brand,
        "fromAgent": from_agent,
        "candidates": candidates,
        "weekCapacity": MAX_VISITS_PER_DAY * len(WORK_DAYS),
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
    }


async def transfer_point(point_code: str, from_agent: str, to_agent: str,
                         days: list, by_login: str = "") -> dict:
    """
    Передаёт точку от одного агента другому.

    Делается одной транзакцией: если новые дни не записались, старые
    должны остаться на месте — иначе точка повиснет ничьей, и агент
    просто перестанет на неё ездить, никого не предупредив.

    Дни выбирает супервайзер: у принимающего агента свой маршрут, и дни
    отдающего могут у него не подойти.
    """
    from_agent = (from_agent or "").strip().upper()
    to_agent = (to_agent or "").strip().upper()
    days = [d.strip() for d in (days or []) if d and d.strip()]

    if not point_code or not from_agent or not to_agent:
        return {"success": False, "message": "Не указана точка или агенты"}

    if from_agent == to_agent:
        return {"success": False, "message": "Это тот же самый агент"}

    if not days:
        return {"success": False, "message": "Не выбран ни один день визита"}

    repeated = [d for d in set(days) if days.count(d) > 1]
    if repeated:
        return {"success": False,
                "message": f"День выбран дважды: {', '.join(repeated)}"}

    denied = await _require_agent(to_agent.lower())
    if denied:
        return {"success": False,
                "message": f"{to_agent}: {denied['message']}"}

    if agent_brand(to_agent) != agent_brand(from_agent):
        return {"success": False,
                "message": f"{to_agent} другого бренда — точка обслуживается "
                           f"агентом бренда {agent_brand(from_agent)}"}

    # Те же правила, что и при обычном прикреплении: передача не должна
    # быть дырой, через которую у агента появляется 151-я точка
    check = await check_attach_allowed(point_code, to_agent,
                                       ignore_agent=from_agent)
    if not check.get("success"):
        return check
    if not check.get("allowed"):
        return {"success": False, "message": f"{to_agent}: {attach_denied_text(check)}"}

    max_here = check.get("maxDaysHere", MAX_VISIT_DAYS)
    if len(days) > max_here:
        return {"success": False,
                "message": f"Выбрано дней: {len(days)}. На эту точку разрешено "
                           f"{'не больше ' + str(max_here) if max_here > 1 else 'ровно один'}."}

    overloaded = [d for d in days if d in check.get("fullDays", [])]
    if overloaded:
        return {"success": False,
                "message": f"У {to_agent} в {', '.join(overloaded)} уже "
                           f"{MAX_VISITS_PER_DAY} ТРТ. Выберите другие дни."}

    if not APPLYING.get():
        return await queue_change(
            "transfer", from_agent, point_code, await _point_title(point_code),
            ", ".join(days),
            {"fn": "transfer_point", "args": {"point_code": point_code,
                                               "from_agent": from_agent, "to_agent": to_agent,
                                               "days": days, "by": by_login}},
            {"Действие": f"Передать точку {from_agent} → {to_agent}",
             "Дни у нового агента": ", ".join(days)},
            by_login=by_login,
            ok_message=f"Заявка на передачу {from_agent} → {to_agent} отправлена "
                       "оператору. Точка перейдёт после проведения.")

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                info = await conn.fetchrow(
                    """
                    SELECT max(point_name) AS point_name,
                           string_agg(DISTINCT visit_day, ', ') AS days
                      FROM attachments
                     WHERE point_code = $1 AND upper(agent) = $2
                    """,
                    point_code, from_agent,
                )
                if info is None or info["point_name"] is None:
                    return {"success": False,
                            "message": f"{from_agent} не закреплён за этой точкой"}

                point_name = info["point_name"]
                old_days = info["days"] or ""

                await conn.execute(
                    "DELETE FROM attachments WHERE point_code = $1 AND upper(agent) = $2",
                    point_code, from_agent,
                )
                await conn.executemany(
                    """
                    INSERT INTO attachments
                        (point_code, point_name, agent_brand, agent, visit_day)
                    VALUES ($1, $2, $3, $4, $5)
                    -- Повтор той же тройки «точка + агент + день» просто
                    -- пропускаем. Проверки выше его и так не допускают,
                    -- но при двух одновременных нажатиях обе проверки
                    -- успевают пройти — и без этой строки второе
                    -- нажатие показало бы агенту ошибку базы
                    ON CONFLICT DO NOTHING
                    """,
                    [(point_code, point_name, agent_brand(to_agent), to_agent, d)
                     for d in days],
                )
                await conn.execute(
                    """
                    INSERT INTO transfer_log
                        (point_code, point_name, from_agent, to_agent, days, by_login)
                    VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                    point_code, point_name, from_agent, to_agent,
                    ", ".join(days), (by_login or "").upper(),
                )
    except Exception as e:
        return _db_error(e)

    # Оба агента должны узнать: один потерял точку из маршрута,
    # другой получил её вместе с днями
    await _notify_transfer(from_agent, to_agent, point_name, point_code,
                           old_days, ", ".join(days))

    return {"success": True,
            "message": f"Точка передана: {from_agent} → {to_agent} ({', '.join(days)})"}


async def day_options(agent: str, point_code: str) -> dict:
    """
    Какие дни визита можно поставить агенту на этой точке.

    Загрузка по дням считается БЕЗ самой точки: иначе день, на котором
    она сейчас стоит, выглядел бы занятым ею же, и переставить точку
    внутри её собственного дня было бы нельзя.
    """
    agent = (agent or "").strip().upper()
    if not agent or not point_code:
        return {"success": False, "message": "Не указан агент или точка"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            info = await conn.fetchrow(
                """
                SELECT point_name, COALESCE(is_top, false) AS is_top,
                       NULLIF(inn, '') AS inn
                  FROM client_base WHERE point_code = $1
                """,
                point_code,
            )
            point_key = (info["inn"] if info and info["inn"] else point_code)

            current = await conn.fetch(
                """
                SELECT DISTINCT visit_day FROM attachments
                 WHERE point_code = $1 AND upper(agent) = $2
                   AND visit_day IS NOT NULL AND visit_day <> ''
                """,
                point_code, agent,
            )
            rows = await conn.fetch(
                f"""
                SELECT a.visit_day, count(DISTINCT {POINT_KEY}) AS visits
                  FROM attachments a
             LEFT JOIN client_base c ON c.point_code = a.point_code
                 WHERE upper(a.agent) = $1
                   AND {POINT_KEY} <> $2
                   AND a.visit_day IS NOT NULL AND a.visit_day <> ''
                 GROUP BY a.visit_day
                """,
                agent, point_key,
            )
    except Exception as e:
        return _db_error(e)

    if not current:
        return {"success": False,
                "message": f"{agent} не закреплён за этой точкой"}

    is_top = bool(info["is_top"]) if info else False
    bazar = await is_bazar(agent)
    wd = await free_work_days(agent)
    max_here = len(BAZAR_DAYS) if bazar else max_days_for(is_top)
    load = {r["visit_day"].strip(): r["visits"] for r in rows if r["visit_day"]}

    current_days = sorted((c["visit_day"].strip() for c in current),
                          key=lambda d: wd.index(d) if d in wd else 99)
    full = [] if bazar else [d for d, n in load.items() if n >= MAX_VISITS_PER_DAY]

    return {
        "success": True,
        "agent": agent,
        "pointCode": point_code,
        "pointName": (info["point_name"] if info else "") or "—",
        "isTop": is_top,
        "maxDays": max_here,
        "currentDays": current_days,
        "workDays": wd,
        "isBazar": bazar,
        # Загрузка без этой точки — её же день не должен считаться занятым
        "dayLoad": load,
        # Дни, где норма уже выбрана. Выбрать такой день МОЖНО: это
        # пометка для человека, а не запрет. Запрет здесь означал бы, что
        # перегруженный день нельзя разгрузить, не разгрузив его сначала
        "fullDays": sorted(full),
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
    }


async def set_visit_days(agent: str, point_code: str, days: list,
                         by_login: str = "") -> dict:
    """
    Заменяет дни визита агента на точке.

    Открепить и прикрепить заново супервайзер не может — прикрепляет только
    сам агент через бота. Поэтому перенести точку с перегруженного дня на
    свободный без этой операции было нечем.

    Старые дни удаляются и новые пишутся одной транзакцией: иначе при сбое
    точка осталась бы вообще без дня, и агент просто перестал бы на неё
    ездить, ничего не заметив.
    """
    agent = (agent or "").strip().upper()
    days = [d.strip() for d in (days or []) if d and d.strip()]

    if not agent or not point_code:
        return {"success": False, "message": "Не указан агент или точка"}
    if not days:
        return {"success": False, "message": "Не выбран ни один день визита"}

    repeated = [d for d in set(days) if days.count(d) > 1]
    if repeated:
        return {"success": False,
                "message": f"День выбран дважды: {', '.join(repeated)}"}

    unknown = [d for d in days if d not in await free_work_days(agent)]
    if unknown:
        return {"success": False,
                "message": f"Неизвестный день: {', '.join(unknown)}"}

    opts = await day_options(agent, point_code)
    if not opts.get("success"):
        return opts

    if len(days) > opts["maxDays"]:
        limit_text = (f"не больше {opts['maxDays']} дней" if opts["maxDays"] > 1
                      else "ровно один день")
        return {"success": False,
                "message": f"Выбрано дней: {len(days)}. На эту точку — {limit_text}."}

    # Переполненный день больше не запрещён.
    #
    # Запрет здесь мешал ровно тому, ради чего смену дня и делали. Чтобы
    # перенести точку на четверг, в четверге должно быть место; места нет,
    # значит сначала убрать оттуда другую точку, а для неё нужен свободный
    # день — и так по цепочке. Разгрузкой занимается супервайзер, то есть
    # запрет стоял на пути у того, кто перегрузку и чинит.
    #
    # Норма осталась: её считают и показывают, но решение за человеком.
    perebor = [(d, opts["dayLoad"].get(d, 0) + 1) for d in days
               if opts["dayLoad"].get(d, 0) + 1 > MAX_VISITS_PER_DAY]
    warning = ""
    if perebor:
        warning = (f"Норма дня превышена: "
                   + ", ".join(f"{d} — {n} ТРТ" for d, n in perebor)
                   + f" (норма {MAX_VISITS_PER_DAY}).")

    old_days = opts["currentDays"]
    if sorted(days) == sorted(old_days):
        return {"success": False, "message": "Это те же самые дни"}

    if not APPLYING.get():
        return await queue_change(
            "days", agent, point_code, opts.get("pointName") or await _point_title(point_code),
            ", ".join(days),
            {"fn": "set_visit_days", "args": {"agent": agent, "point_code": point_code,
                                               "days": days, "by": by_login}},
            {"Было": ", ".join(old_days), "Станет": ", ".join(days)},
            by_login=by_login, warning=warning,
            ok_message=f"Заявка на смену дней ({', '.join(old_days)} → "
                       f"{', '.join(days)}) отправлена оператору. "
                       "Дни изменятся после проведения.")

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT max(point_name) AS point_name, max(agent_brand) AS brand
                      FROM attachments
                     WHERE point_code = $1 AND upper(agent) = $2
                    """,
                    point_code, agent,
                )
                point_name = (row["point_name"] if row else None) or opts["pointName"]
                brand = (row["brand"] if row else None) or agent_brand(agent)

                await conn.execute(
                    "DELETE FROM attachments WHERE point_code = $1 AND upper(agent) = $2",
                    point_code, agent,
                )
                await conn.executemany(
                    """
                    INSERT INTO attachments
                        (point_code, point_name, agent_brand, agent, visit_day)
                    VALUES ($1, $2, $3, $4, $5)
                    -- Повтор той же тройки «точка + агент + день» просто
                    -- пропускаем. Проверки выше его и так не допускают,
                    -- но при двух одновременных нажатиях обе проверки
                    -- успевают пройти — и без этой строки второе
                    -- нажатие показало бы агенту ошибку базы
                    ON CONFLICT DO NOTHING
                    """,
                    [(point_code, point_name, brand, agent, d) for d in days],
                )
                # В журнал пишем и смену дня: агент спросит, почему маршрут
                # изменился, и ответ должен быть в базе. Отдающий и
                # принимающий здесь один и тот же человек
                await conn.execute(
                    """
                    INSERT INTO transfer_log
                        (point_code, point_name, from_agent, to_agent, days, by_login)
                    VALUES ($1, $2, $3, $3, $4, $5)
                    """,
                    point_code, point_name, agent,
                    f"{', '.join(old_days)} → {', '.join(days)}",
                    (by_login or "").upper(),
                )
    except Exception as e:
        return _db_error(e)

    await _notify_day_change(agent, point_name, point_code,
                             ", ".join(old_days), ", ".join(days))

    return {"success": True,
            "message": f"День визита изменён: {', '.join(old_days)} → {', '.join(days)}",
            # Не отказ, а предупреждение: перенос состоялся, но норма дня
            # превышена, и супервайзер должен это увидеть сразу, а не
            # узнать через неделю из списка агентов
            "warning": warning}


async def _notify_day_change(agent: str, point_name: str, point_code: str,
                             old_days: str, new_days: str) -> None:
    """Сообщает агенту, что день визита на точке изменился."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            tg_id = await conn.fetchval(
                "SELECT tg_id FROM users WHERE upper(login) = $1", agent)
    except Exception:
        logger.exception("Не удалось найти Telegram агента %s", agent)
        return

    if not tg_id:
        return

    await notify.notify_user(tg_id, (
        "📅 ИЗМЕНЁН ДЕНЬ ВИЗИТА\n\n"
        f"🏪 {point_name}\n"
        f"🔢 Код: {point_code}\n\n"
        f"Было: {old_days}\n"
        f"Стало: {new_days}\n\n"
        "Маршрут изменил супервайзер. Новый день уже виден "
        "во вкладке «Мои точки»."
    ))


async def _notify_transfer(from_agent: str, to_agent: str, point_name: str,
                           point_code: str, old_days: str, new_days: str) -> None:
    """Сообщает обоим агентам о передаче точки."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT upper(login) AS login, tg_id FROM users "
                " WHERE upper(login) = ANY($1::text[]) AND tg_id IS NOT NULL",
                [from_agent, to_agent],
            )
    except Exception:
        logger.exception("Не удалось найти Telegram агентов для уведомления о передаче")
        return

    tg = {r["login"]: r["tg_id"] for r in rows}

    if tg.get(from_agent):
        await notify.notify_user(tg[from_agent], (
            "📤 ТОЧКА ПЕРЕДАНА ДРУГОМУ АГЕНТУ\n\n"
            f"🏪 {point_name}\n"
            f"🔢 Код: {point_code}\n"
            + (f"📅 Было: {old_days}\n" if old_days else "")
            + f"👤 Теперь её ведёт: {to_agent}\n\n"
            "Точка убрана из вашего маршрута."
        ))

    if tg.get(to_agent):
        await notify.notify_user(tg[to_agent], (
            "📥 ВАМ ПЕРЕДАНА ТОЧКА\n\n"
            f"🏪 {point_name}\n"
            f"🔢 Код: {point_code}\n"
            f"📅 Дни визита: {new_days}\n"
            f"👤 Передана от: {from_agent}\n\n"
            "Точка добавлена в ваш маршрут — она уже видна во вкладке «Мои точки»."
        ))


# Сколько живёт пропуск в панель. Сутки: смена достаточно длинная,
# а вечных пропусков быть не должно.
PANEL_SESSION_HOURS = 24


# Кто вообще может войти в панель. Менеджер — смотрит обзор только своего бренда
PANEL_ROLES = ("supervisor", "admin", "operator", "manager")


async def _ensure_sessions_table(conn):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS panel_sessions (
            token      TEXT PRIMARY KEY,
            login      TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)


async def panel_login(login_value: str, password: str) -> dict:
    """
    Вход в панель: проверяет пароль и выдаёт пропуск (токен).

    Дальше панель работает по токену, а логин с паролем больше никуда не
    передаются. Это и позволяет открывать панель из приложения агента без
    повторного ввода: пароль не пришлось бы тащить через адресную строку.
    """
    auth = await _check_panel(login_value, password)
    if not auth.get("success"):
        return auth

    token = secrets.token_urlsafe(24)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await _ensure_sessions_table(conn)
            await conn.execute(
                """
                INSERT INTO panel_sessions (token, login, expires_at)
                VALUES ($1, $2, now() + ($3 || ' hours')::interval)
                """,
                token, login_value.strip().lower(), str(PANEL_SESSION_HOURS),
            )
            # Заодно подчищаем просроченные, чтобы таблица не росла
            await conn.execute("DELETE FROM panel_sessions WHERE expires_at < now()")
    except Exception as e:
        return _db_error(e)

    return {**auth, "token": token}


async def _check_token(token: str) -> dict:
    """Кто пришёл с этим пропуском."""
    token = (token or "").strip()
    if not token:
        return {"success": False, "message": "Нужно войти заново"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await _ensure_sessions_table(conn)
            login_value = await conn.fetchval(
                "SELECT login FROM panel_sessions WHERE token = $1 AND expires_at > now()",
                token,
            )
    except Exception as e:
        return _db_error(e)

    if not login_value:
        return {"success": False, "message": "Сессия истекла — войдите заново", "expired": True}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT COALESCE(role, 'agent') AS role, brand
                  FROM users WHERE login = $1
                """,
                login_value,
            )
    except Exception as e:
        return _db_error(e)

    if row is None or row["role"] not in PANEL_ROLES:
        return {"success": False, "message": "Недостаточно прав"}
    # Менеджер привязан к бренду. Без бренда «его бренд» не определён, и
    # пустое значение нельзя понимать как «все бренды»
    if row["role"] == "manager" and not (row["brand"] or "").strip():
        return {"success": False,
                "message": "У менеджера не указан бренд — обратитесь к администратору"}

    return {
        "success": True,
        "role": row["role"],
        "isAdmin": row["role"] == "admin",
        "isOperator": row["role"] == "operator",
        "isManager": row["role"] == "manager",
        "supervisor": login_value.upper() if row["role"] == "supervisor" else "",
        "brand": row["brand"] or "",
        "login": login_value,
    }


async def panel_logout(token: str) -> dict:
    """Гасит пропуск при выходе."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await _ensure_sessions_table(conn)
            await conn.execute("DELETE FROM panel_sessions WHERE token = $1", (token or "").strip())
    except Exception as e:
        return _db_error(e)
    return {"success": True}


async def _check_panel(login_value: str, password: str) -> dict:
    """
    Проверяет доступ в панель и возвращает роль ИЗ БАЗЫ.

    Супервайзер видит только своих агентов, общий админ — всех.
    Роль и подчинённые берутся из базы, а не из запроса: иначе супервайзер,
    подставив чужой код, увидел бы чужих людей.
    """
    auth = await login(login_value, password)
    if not auth.get("success"):
        return {"success": False, "message": "Неверный логин или пароль"}

    role = auth.get("role")
    if role not in PANEL_ROLES:
        return {"success": False, "message": "Недостаточно прав"}
    if role == "manager" and not (auth.get("brand") or "").strip():
        return {"success": False,
                "message": "У менеджера не указан бренд — обратитесь к администратору"}

    return {
        "success": True,
        "role": role,
        "isAdmin": role == "admin",
        "isOperator": role == "operator",
        "isManager": role == "manager",
        "supervisor": login_value.strip().upper() if role == "supervisor" else "",
        "brand": auth.get("brand") or "",
    }


def _deny_operator(auth: dict) -> dict | None:
    """
    Отказ оператору и менеджеру на любой правке.

    Проверка явная и в каждом изменяющем действии, а не выведенная из
    того, что у них нет подчинённых агентов. Раньше оператора не
    пускали именно так — _agent_allowed возвращал False, — и стоило
    открыть просмотр чужих агентов, как вместе с просмотром
    открылись бы и открепление с переносом.
    """
    if auth.get("isOperator"):
        return {"success": False,
                "message": "Оператор может только смотреть — "
                           "изменения делает супервайзер"}
    if auth.get("isManager"):
        return {"success": False,
                "message": "Менеджер может только смотреть — "
                           "изменения делает супервайзер"}
    return None


async def _agent_in_brand(brand: str, agent: str) -> bool:
    """Относится ли агент к бренду — по бренду его супервайзера,
    так же, как считается экран «Обзор»."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT 1
                  FROM users a
                  JOIN users s ON upper(s.login) = upper(a.supervisor)
                 WHERE upper(a.login) = $1
                   AND s.role = 'supervisor'
                   AND upper(COALESCE(s.brand, '')) = $2
                """,
                (agent or "").strip().upper(), (brand or "").strip().upper(),
            )
        return row is not None
    except Exception:
        return False


async def _read_allowed(auth: dict, agent: str) -> bool:
    """
    Можно ли СМОТРЕТЬ этого агента.

    Оператору видны все: он разбирает заявки со всех брендов, и чтобы
    понять заявку, ему нужно видеть, как у агента устроен маршрут.
    На правки это не распространяется — там _deny_operator.
    """
    if auth.get("isOperator"):
        return True
    # Менеджер — только агенты своего бренда
    if auth.get("isManager"):
        return await _agent_in_brand(auth.get("brand", ""), agent)
    return await _agent_allowed(auth, agent)


async def _agent_allowed(auth: dict, agent: str) -> bool:
    """Свой ли это агент для вошедшего супервайзера."""
    if auth.get("isAdmin"):
        return True
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT 1 FROM users WHERE upper(login) = $1 AND upper(supervisor) = $2",
                (agent or "").strip().upper(), auth.get("supervisor", ""),
            )
        return row is not None
    except Exception:
        return False


async def panel_start(token: str) -> dict:
    """
    Первый экран зависит от роли:
      оператор    — лист заявок, больше ему ничего не нужно;
      админ       — список супервайзеров (и доступ к заявкам через вкладки);
      супервайзер — его агенты.
    """
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth

    if auth["isOperator"]:
        result = await pending_requests()
        if result.get("success"):
            result.update({"isAdmin": False, "isOperator": True,
                           "login": auth["login"]})
        return result

    if auth["isManager"]:
        # Сразу команды своего бренда: выбирать бренд ему не из чего
        result = await list_supervisors("", auth["brand"])
        if result.get("success"):
            result.update({"isAdmin": False, "isOperator": False,
                           "isManager": True, "brand": auth["brand"].upper(),
                           "login": auth["login"]})
        return result

    if auth["isAdmin"]:
        result = await list_supervisors()
        if result.get("success"):
            result.update({"isAdmin": True, "isOperator": False,
                           "supervisor": "", "login": auth["login"]})
        return result

    result = await list_agents(auth["supervisor"])
    if result.get("success"):
        result.update({"isAdmin": False, "isOperator": False,
                       "brand": auth["brand"], "login": auth["login"]})
    return result


async def panel_brands(token: str, search: str = "") -> dict:
    """Бренды со сводкой — первый шаг обзора для оператора и админа."""
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    # Супервайзеру этот экран не нужен: он видит только своих агентов,
    # и выбирать ему не из чего
    if not (auth["isAdmin"] or auth["isOperator"] or auth["isManager"]):
        return {"success": False, "message": "Недостаточно прав"}
    result = await list_brands(search)
    if auth["isManager"] and result.get("success"):
        # Менеджеру виден только его бренд, чужие в ответ не попадают вовсе
        mine = auth["brand"].strip().upper()
        result["brands"] = [b for b in result["brands"]
                            if (b["brand"] or "").upper() == mine]
    return result


async def panel_supervisors(token: str, search: str = "",
                            brand: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not (auth["isAdmin"] or auth["isOperator"] or auth["isManager"]):
        return {"success": False, "message": "Недостаточно прав"}
    if auth["isManager"]:
        # Бренд из запроса игнорируется: менеджер не должен суметь
        # подставить чужой
        brand = auth["brand"]
    return await list_supervisors(search, brand)


async def panel_agents(token: str, supervisor: str = "", search: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    # Супервайзер всегда смотрит свою команду, кто бы ни был указан в
    # запросе. Админ и оператор — ту, которую выбрали на прошлом экране
    target = (supervisor if (auth["isAdmin"] or auth["isOperator"] or auth["isManager"])
              else auth["supervisor"])
    if auth["isManager"]:
        # Супервайзер должен быть из бренда менеджера
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                ok = await conn.fetchval(
                    "SELECT 1 FROM users WHERE upper(login) = $1 AND role = 'supervisor'"
                    " AND upper(COALESCE(brand, '')) = $2",
                    (target or "").strip().upper(), auth["brand"].strip().upper())
        except Exception as e:
            return _db_error(e)
        if not ok:
            return {"success": False, "message": "Этот супервайзер не из вашего бренда"}
    return await list_agents(target, search)


async def panel_agent_points(token: str, agent: str, search: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not await _read_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    return await agent_points(agent, "", search)


async def panel_point_details(token: str, point_code: str, agent: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if agent and not await _read_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    if auth.get("isManager") and not agent:
        return {"success": False, "message": "Не указан агент"}
    result = await point_details(point_code, agent)
    if result.get("success") and auth.get("isManager"):
        # На точке могут стоять агенты других брендов — менеджеру они не видны
        mine = []
        for a in result.get("agents", []):
            if await _agent_in_brand(auth["brand"], a.get("agent", "")):
                mine.append(a)
        result["agents"] = mine
    if result.get("success"):
        # Панель по этому признаку прячет кнопки правок: кнопка, которая
        # всегда отвечает отказом, — это обещание, которого нет
        result["readOnly"] = bool(auth["isOperator"] or auth["isManager"])
    return result


async def panel_unattach_days(token: str, agent: str, point_code: str, days: list) -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    if not await _agent_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    return await unattach_days(agent, point_code, days, by_login=auth["login"])


async def panel_unattach_agent(token: str, agent: str, point_code: str) -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    # Чужого агента супервайзер может открепить только на точке, где стоит
    # кто-то из его подчинённых
    if not auth["isAdmin"] and not await _agent_allowed(auth, agent):
        detail = await point_details(point_code)
        mine = False
        for a in detail.get("agents", []):
            if await _agent_allowed(auth, a["agent"]):
                mine = True
                break
        if not mine:
            return {"success": False, "message": "На этой точке нет ваших агентов"}
    return await unattach_agent(agent, point_code, by_login=auth["login"])


async def panel_set_point_type(token: str, point_code: str, point_type: str) -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    # Проверки роли здесь не было совсем: с действующим пропуском тип
    # точки мог поменять кто угодно, включая оператора
    denied = _deny_operator(auth)
    if denied:
        return denied
    return await set_point_type(point_code, point_type)


async def panel_set_point_top(token: str, point_code: str, is_top: bool) -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    return await set_point_top(point_code, is_top)


async def panel_day_options(token: str, agent: str, point_code: str) -> dict:
    """Какие дни можно поставить — для окна смены дня."""
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    if not await _agent_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    return await day_options(agent, point_code)


async def panel_set_visit_days(token: str, agent: str, point_code: str,
                               days: list) -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    if not await _agent_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    return await set_visit_days(agent, point_code, days, by_login=auth["login"])


async def panel_transfer_candidates(token: str, agent: str, point_code: str) -> dict:
    """Кому супервайзер может отдать точку."""
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied
    if not await _agent_allowed(auth, agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}

    return await transfer_candidates(
        agent, point_code,
        supervisor=auth.get("supervisor", ""),
        any_agent=auth["isAdmin"],
    )


async def panel_transfer_point(token: str, point_code: str, from_agent: str,
                               to_agent: str, days: list) -> dict:
    """
    Передача точки. Проверяются ОБА агента: и тот, у кого забираем,
    и тот, кому отдаём. Иначе супервайзер, подставив чужой логин, мог бы
    сгрузить точку в другую команду.
    """
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    denied = _deny_operator(auth)
    if denied:
        return denied

    if not await _agent_allowed(auth, from_agent):
        return {"success": False, "message": "Этот агент не в вашем подчинении"}
    if not await _agent_allowed(auth, to_agent):
        return {"success": False,
                "message": f"{to_agent.upper()} не в вашем подчинении — "
                           f"передать точку можно только своему агенту"}

    return await transfer_point(point_code, from_agent, to_agent, days,
                                by_login=auth["login"])


async def panel_change_password(token: str, current_password: str, new_password: str) -> dict:
    """Смена пароля из панели — по пропуску, логин берётся из сессии."""
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    return await change_password(auth["login"], current_password, new_password)


# ======================================================================
# ПОИСК ТОЧКИ ПО ИНН
# ======================================================================

# Приставки и суффиксы организационных форм: при сравнении названий они
# только мешают — "OSIYO MARKET" и "OSIYO MARKET MCHJ" это одна точка.
LEGAL_FORMS = re.compile(r"\b(OOO|MCHJ|YATT|YTT|XK|QK|MSHJ|ООО|МЧЖ|ЯТТ)\b", re.I)


def normalize_name(name: str) -> str:
    """Приводит название к виду, удобному для сравнения."""
    val = (name or "").upper()
    val = LEGAL_FORMS.sub(" ", val)
    val = re.sub(r"[^A-Z0-9\s]", " ", val)
    return re.sub(r"\s+", " ", val).strip()


# ----------------------------------------------------------------------
# АДРЕС И ГЕОМЕТКА НОВОЙ ТОЧКИ
#
# Оператор переносит адрес в LOGO как есть, поэтому он приводится к виду
# LOGO: заглавные буквы, без запятых, точек, кавычек и прочих знаков.
# Остаются буквы, цифры, пробелы и «/» (номер дома «12/3» без неё станет
# «123»). Апострофы узбекской латиницы убираются: G'ALABA -> GALABA.
#
# Геометка — «широта, долгота» с точкой в дробной части, как её отдаёт
# телефон: 39.759751, 64.457834. Проверяется, что это Узбекистан и что
# точность не хуже ~10 м (не меньше 5 знаков после точки).
# ----------------------------------------------------------------------
UZ_LAT = (37.0, 46.0)
UZ_LON = (55.0, 74.0)
GEO_RE = re.compile(r"^\s*(-?\d{1,3}\.\d+)\s*[,;\s]\s*(-?\d{1,3}\.\d+)\s*$")
CODE_RE = re.compile(r"^\d+(\.\d+)+$")


def clean_address(raw: str) -> str:
    s = (raw or "").upper()
    s = re.sub(r"[ʻʼ'`‘’´]", "", s)
    s = re.sub(r"[^0-9A-ZА-ЯЁЎҚҒҲ/ ]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def address_error(addr: str, inn: str = "", phone: str = "") -> str:
    """
    Проверка смысла адреса (после clean_address). Агенты вписывали в адрес
    телефон, ИНН или одно-два слова — такие адреса не проходят.
    """
    words = addr.split()
    letters = sum(ch.isalpha() for ch in addr)
    digits = sum(ch.isdigit() for ch in addr)
    if any(len(w) >= 6 and w.isdigit() for w in words) or \
            re.search(r"\d{6,}", addr.replace(" ", "")) and digits > letters:
        return "В поле адреса — номер телефона или ИНН. Укажите адрес: улицу или махаллю и дом"
    if len(addr) < 10 or letters < 6 or len([w for w in words if any(c.isalpha() for c in w)]) < 2:
        return "Адрес слишком короткий. Укажите полностью: улицу или махаллю и номер дома"
    return ""


def parse_geo(raw: str):
    """Возвращает (геометка "lat, lon", None) или (None, текст ошибки)."""
    m = GEO_RE.match(raw or "")
    if not m:
        return None, ("Геометка должна быть в формате 39.759751, 64.457834 — "
                      "широта, запятая, долгота, дробная часть через точку")
    lat_s, lon_s = m.group(1), m.group(2)
    lat, lon = float(lat_s), float(lon_s)
    in_uz = lambda a, b: UZ_LAT[0] <= a <= UZ_LAT[1] and UZ_LON[0] <= b <= UZ_LON[1]
    if not in_uz(lat, lon):
        if in_uz(lon, lat):
            return None, "Широта и долгота перепутаны местами: сначала широта (37–46), потом долгота (55–74)"
        return None, "Эта точка не в Узбекистане. Проверьте геометку"
    if min(len(lat_s.split(".")[1]), len(lon_s.split(".")[1])) < 5:
        return None, "Геометка слишком неточная: нужно не меньше 5 знаков после точки"
    return f"{lat:.6f}, {lon:.6f}", None


async def check_inn(inn: str) -> dict:
    """
    Ищет точки по ИНН или по коду контрагента.

    ИНН — 9 или 14 цифр. Код — цифры через точку (120.01.104.0021).
    Возвращает СПИСОК: у одной точки бывает несколько кодов контрагента
    с одним ИНН (KALINA, UNILEVER, NIVEA — разные категории поставки),
    и агент должен выбрать нужный код сам.
    """
    query = (inn or "").strip()
    by_code = bool(CODE_RE.match(query))
    if not by_code:
        query = re.sub(r"[^0-9]", "", query)
        if not query:
            return {"success": False, "message": "Введите ИНН цифрами или код точки"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT point_code, point_name, status, inn
                  FROM client_base
                 WHERE {"point_code" if by_code else "inn"} = $1
                 ORDER BY point_code
                """,
                query,
            )
    except Exception as e:
        return _db_error(e)

    if not rows:
        # По коду новую точку не заводят — у новой точки кода ещё нет
        return {"success": True, "exists": False, "byCode": by_code,
                "message": f"Точка с кодом {query} не найдена в базе" if by_code else ""}

    points = [
        {
            "pointCode": r["point_code"],
            "pointName": r["point_name"],
            "status": r["status"] or 0,
        }
        for r in rows
    ]

    first = points[0]
    return {
        "success": True,
        "exists": True,
        "byCode": by_code,
        "inn": (rows[0]["inn"] or "") if by_code else query,
        "points": points,
        # Поля ниже — для случая с единственным кодом
        "pointCode": first["pointCode"],
        "pointName": first["pointName"],
        "status": first["status"],
    }


# ----------------------------------------------------------------------
# ЛИМИТЫ НАГРУЗКИ АГЕНТА
#
# Правила установлены менеджментом и проверяются ЗДЕСЬ, на сервере, а не
# в интерфейсе: бот и сайт — два независимых клиента, и любой из них может
# отправить запрос в обход формы.
#
# Старые перекосы (у кого уже 200 точек) правилами не ломаются: лимит
# останавливает только НОВОЕ прикрепление. Разбирать накопленное —
# работа супервайзера в панели.
# ----------------------------------------------------------------------
# Единственный лимит нагрузки — визиты. Отдельного лимита на число точек
# нет и не нужно: каждая точка требует хотя бы одного визита, поэтому
# 36 визитов × 5 рабочих дней уже ограничивают агента 180 точками сверху.
#
# Так агент сам выбирает, чем занять неделю: 180 обычных точек, или
# 150 обычных плюс 15 ТОП по три дня, или 60 ТОП-точек — все три варианта
# дают ровно 180 визитов и все три законны.
MAX_VISITS_PER_DAY = 36         # не больше 36 визитов в один день недели

# Сколько дней визита агент может занять на ОДНОЙ точке.
#
# Обычный ритейл объезжают раз в неделю: агент проходит территорию по
# маршруту и заходит на точку один раз. Когда точка стояла на нескольких
# днях, заказы начинали пробивать вне маршрута — ради этого правило
# и вводится.
#
# Три дня оставлены только ТОП-точкам: к ним ездят чаще по обороту.
MAX_VISIT_DAYS = 3              # ТОП-точка
MAX_VISIT_DAYS_REGULAR = 1      # обычная точка


def max_days_for(is_top: bool) -> int:
    """Сколько дней визита разрешено на этой точке."""
    return MAX_VISIT_DAYS if is_top else MAX_VISIT_DAYS_REGULAR


# ----------------------------------------------------------------------
# Агент-базарщик (users.role IN ('agent_bazar', 'agents_week')).
# Работает с воскресенья: понедельник — выходной, вместо него Воскресенье.
# Считаются только ТОЧКИ — не больше 180. Визиты не ограничиваются ни по
# дням недели, ни по числу дней на одной точке: на базар ездят каждый день.
# Всё остальное (бренд на точке, передача, заявки) — как у обычного агента.
# ----------------------------------------------------------------------
BAZAR_ROLE = "agent_bazar"
AGENT_ROLES = ("agent", "agent_bazar", "agents_week")
BAZAR_DAYS = ["Воскресенье", "Вторник", "Среда", "Четверг", "Пятница"]
BAZAR_MAX_POINTS = 180
ALL_WEEK = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница",
            "Суббота", "Воскресенье"]


# Роли «свободных дней»: точка может стоять на всех рабочих днях подряд,
# нормы по визитам и дням на точке нет, считаются только точки (до 180).
#   agent_bazar — Вс, Вт–Пт (понедельник выходной)
#   agents_week — Пн–Пт (один клиент во все дни недели, Сб и Вс — нет)
FREE_ROLES = {"agent_bazar": BAZAR_DAYS, "agents_week": list(WORK_DAYS)}


def work_days_for(bazar: bool) -> list:
    """Рабочие дни агента (старая форма: bazar=True — базарщик)."""
    return list(BAZAR_DAYS if bazar else WORK_DAYS)


async def free_work_days(agent: str) -> list:
    """Рабочие дни агента с учётом роли."""
    agent = (agent or "").strip().upper()
    if not agent:
        return list(WORK_DAYS)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            role = await conn.fetchval(
                "SELECT role FROM users WHERE upper(login) = $1", agent)
    except Exception:
        logger.exception("Не удалось определить роль агента")
        return list(WORK_DAYS)
    return list(FREE_ROLES.get(role, WORK_DAYS))


async def bazar_logins() -> set:
    """Логины всех агентов-базарщиков (верхний регистр)."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT upper(login) AS l FROM users WHERE role IN ('agent_bazar', 'agents_week')")
    except Exception:
        logger.exception("Не удалось получить список базарщиков")
        return set()
    return {r["l"] for r in rows}


async def is_bazar(agent: str) -> bool:
    """Агент — базарщик?"""
    agent = (agent or "").strip().upper()
    if not agent:
        return False
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            role = await conn.fetchval(
                "SELECT role FROM users WHERE upper(login) = $1", agent)
    except Exception:
        logger.exception("Не удалось определить роль агента")
        return False
    return role in FREE_ROLES

# Узбекистан круглый год живёт в UTC+5, перевода часов нет.
# Нужен для «сегодняшнего дня визита» и для архива по дням.
TIMEZONE = "Asia/Tashkent"


def agent_brand(agent: str) -> str:
    """
    Бренд агента — РОВНО первые два символа логина.

    Логины бывают разной длины (OR0114, ORTP0101, UL0112, ULTP0101), но
    бренд определяют именно две первые буквы: UL0112 и ULTP0101 — один и
    тот же бренд UL, и на одной точке они стоять не могут.
    """
    return (agent or "").strip()[:2].upper()


def split_days(visit_day: str) -> list[str]:
    """'Понедельник, Среда' → ['Понедельник', 'Среда']"""
    return [d.strip() for d in (visit_day or "").split(",") if d.strip()]


# Чем считается «одна точка» для лимитов.
#
# У одной физической точки бывает несколько кодов контрагента с общим ИНН
# (KALINA, UNILEVER, NIVEA — разные категории поставки). Агент приезжает
# туда ОДИН раз, поэтому и место в лимите должно занимать одно. Считаем
# по ИНН; у служебных строк без ИНН место считается по коду, иначе все
# они слились бы в одну «точку» с пустым ИНН.
POINT_KEY = "COALESCE(NULLIF(c.inn, ''), a.point_code)"


async def agent_load(agent: str) -> dict:
    """
    Текущая нагрузка агента: сколько у него точек и сколько визитов
    в каждый день недели.

    И точки, и визиты считаются по уникальным ИНН (см. POINT_KEY):
    три кода одной точки — одно место в лимите и один визит в день.
    """
    agent = (agent or "").strip().upper()
    if not agent:
        return {"success": False, "message": "Не указан агент"}

    applying = APPLYING.get()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT DISTINCT {POINT_KEY} AS k, COALESCE(a.visit_day, '') AS d
                  FROM attachments a
             LEFT JOIN client_base c ON c.point_code = a.point_code
                 WHERE upper(a.agent) = $1
                """,
                agent,
            )
            pending = [] if applying else await conn.fetch(
                """
                SELECT r.kind, r.agent, r.point_code, r.inn, r.visit_day, r.payload,
                       NULLIF(c.inn, '') AS cb_inn
                  FROM operator_requests r
             LEFT JOIN LATERAL (SELECT inn FROM client_base
                                 WHERE point_code = r.point_code LIMIT 1) c ON true
                 WHERE r.status = 'pending'
                 ORDER BY r.created_at, r.id
                """)
    except Exception as e:
        return _db_error(e)

    # Что уже стоит у агента: пары (точка, день). Точка — ИНН (см. POINT_KEY)
    pairs = {(r["k"], r["d"].strip()) for r in rows}

    # Заявки, которые ждут оператора, считаются так, как будто уже проведены,
    # — пока по ним не отказали. Тогда агент сразу видит место, которое
    # освободил супервайзер (открепление, передача, смена дней), и может
    # прикрепить новую точку, не дожидаясь «Готово». А при «Готово» лимит
    # уже учтён, и оператор не получает «нет свободных дней».
    # Заявки применяются по порядку поступления, как их будет проводить оператор.
    pending_n = 0
    up = lambda x: (x or "").strip().upper()
    for r in pending:
        payload = json.loads(r["payload"]) if r["payload"] else {}
        op = payload.get("_op") or {}
        a = op.get("args") or {}
        fn = op.get("fn")
        key = r["cb_inn"] or r["point_code"] or ""
        add_days, drop_days, drop_all = [], [], False
        if r["kind"] == "add" and up(r["agent"]) == agent:
            key = "".join(ch for ch in (r["inn"] or "") if ch.isdigit())
            add_days = split_days(r["visit_day"] or "")
        elif fn == "attach" and up(a.get("agent")) == agent:
            add_days = split_days(a.get("visit_day") or "")
        elif fn == "transfer_point" and up(a.get("to_agent")) == agent:
            add_days = a.get("days") or []
        elif fn == "transfer_point" and up(a.get("from_agent")) == agent:
            drop_all = True
        elif fn == "set_visit_days" and up(a.get("agent")) == agent:
            drop_all, add_days = True, a.get("days") or []
        elif fn == "unattach_agent" and up(a.get("agent")) == agent:
            drop_all = True
        elif fn == "unattach_days" and up(a.get("agent")) == agent:
            drop_days = a.get("days") or []
        else:
            continue
        if not key:
            continue
        pending_n += 1
        if drop_all:
            pairs = {(k, d) for k, d in pairs if k != key}
        if drop_days:
            pairs -= {(key, d) for d in drop_days}
        pairs |= {(key, d) for d in add_days}

    points = len({k for k, _ in pairs})
    day_load = dict(collections.Counter(d for _, d in pairs if d))
    used = sum(day_load.values())
    bazar = await is_bazar(agent)

    return {
        "success": True,
        "agent": agent,
        "isBazar": bazar,
        "workDays": await free_work_days(agent),
        "pointCount": points or 0,
        "pendingRequests": pending_n,
        "dayLoad": day_load,
        # У базарщика дневной нормы визитов нет. При «Готово» (APPLYING)
        # лимит не проверяется: он уже учтён, когда заявку принимали
        "fullDays": [] if bazar or applying else sorted(
            d for d, n in day_load.items() if n >= MAX_VISITS_PER_DAY),
        "weekVisits": used,
        # У базарщика недельная норма — 180 точек (pointCount), не визитов
        "weekCapacity": (BAZAR_MAX_POINTS if bazar
                         else MAX_VISITS_PER_DAY * len(WORK_DAYS)),
        "pointCapacity": BAZAR_MAX_POINTS if bazar else None,
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
        "maxDays": len(BAZAR_DAYS) if bazar else MAX_VISIT_DAYS,
        "maxDaysRegular": len(BAZAR_DAYS) if bazar else MAX_VISIT_DAYS_REGULAR,
    }


async def check_attach_allowed(point_code: str, agent: str,
                               ignore_agent: str = "") -> dict:
    """
    Можно ли агенту прикрепиться к этой точке.

    ignore_agent — агент, которого на этой точке как бы нет. Нужен при
    передаче: принимающего проверяем так, будто отдающий уже снят, иначе
    он сам себя и заблокирует правилом «один агент бренда на точке».

    Правила:
      1. Точка занята другим агентом того же бренда — прикрепление запрещено
         (OR0104 блокирует OR0111, но не UL1111). На сетевой точке разрешено.
      2. Сколько дней можно занять на точке, зависит от неё самой:
         ТОП-точка — до MAX_VISIT_DAYS, обычная — ровно один день.
         Обычный ритейл объезжают раз в неделю, и лишние дни приводили
         к заказам вне маршрута.
      3. Не больше MAX_VISITS_PER_DAY визитов в один день недели.
         Переполненные дни не запрещают прикрепление целиком — они просто
         исчезают из выбора (fullDays). Запрет только если свободных
         дней не осталось совсем.

    Отдельного лимита на число точек нет: он не нужен. Каждая точка
    требует хотя бы одного визита, поэтому дневной лимит сам держит
    потолок в 180 точек на агента.

    Возвращает:
      allowed         — можно ли продолжать
      reason          — 'brand' | 'limit' | 'day_limit' | None
      blockedBy       — логин агента, занявшего точку (для reason='brand')
      myDays          — дни, которые агент уже занял на этой точке
      remaining       — сколько дней ещё можно выбрать
      fullDays        — дни, где у агента уже лимит визитов (выбирать нельзя)
      freeDays        — дни, которые реально доступны к выбору
      isTop           — ТОП ли эта точка
      maxDaysHere     — сколько дней разрешено именно на этой точке
      pointCount      — сколько точек у агента сейчас
      weekVisits      — сколько визитов занято за неделю
      weekCapacity    — сколько визитов помещается в неделю
      maxVisitsPerDay — лимит визитов в день
    """
    brand = agent_brand(agent)

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT agent, visit_day
                  FROM attachments
                 WHERE point_code = $1
                """,
                point_code,
            )
            # На сетевой точке несколько агентов одного бренда — норма,
            # а ТОП определяет, сколько дней можно занять
            info = await conn.fetchrow(
                """
                SELECT COALESCE(type, 'def')    AS type,
                       COALESCE(is_top, false)  AS is_top,
                       NULLIF(inn, '')          AS inn
                  FROM client_base WHERE point_code = $1
                """,
                point_code,
            )

            # Дни, которые агент уже занял на ЭТОЙ ЖЕ физической точке —
            # то есть на любом коде контрагента с тем же ИНН. Иначе агент
            # взял бы код KALINA на понедельник, код NIVEA того же магазина
            # на вторник и приезжал бы туда дважды в неделю, обойдя правило.
            inn = info["inn"] if info else None
            sibling_days = []
            if inn:
                sibling_days = await conn.fetch(
                    """
                    SELECT DISTINCT a.visit_day
                      FROM attachments a
                      JOIN client_base c ON c.point_code = a.point_code
                     WHERE upper(a.agent) = $1
                       AND NULLIF(c.inn, '') = $2
                       AND a.point_code <> $3
                       AND a.visit_day IS NOT NULL AND a.visit_day <> ''
                    """,
                    (agent or "").upper(), inn, point_code,
                )
    except Exception as e:
        return _db_error(e)

    load = await agent_load(agent)
    if not load.get("success"):
        return load

    is_top = bool(info["is_top"]) if info else False
    bazar = bool(load.get("isBazar"))
    max_days_here = len(BAZAR_DAYS) if bazar else max_days_for(is_top)

    limits = {
        "isBazar": bazar,
        "pointCapacity": load.get("pointCapacity"),
        "workDays": load["workDays"],
        "pointCount": load["pointCount"],
        "weekVisits": load["weekVisits"],
        "weekCapacity": load["weekCapacity"],
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
        "maxDays": max_days_here,
        "maxDaysHere": max_days_here,
        "isTop": is_top,
        "dayLoad": load["dayLoad"],
        "fullDays": load["fullDays"],
    }

    is_chain = (info["type"] if info else "def") == "chain"

    ignore = (ignore_agent or "").strip().upper()

    my_days, other_agent = [], None
    for r in rows:
        row_agent = (r["agent"] or "").upper()
        if row_agent == ignore:
            # Этого агента с точки снимают прямо сейчас — он не помеха
            continue
        if row_agent == (agent or "").upper():
            my_days.extend(split_days(r["visit_day"]))
        elif agent_brand(row_agent) == brand and brand and not is_chain:
            # Точку уже занял коллега по бренду (на сетевой это разрешено)
            other_agent = other_agent or row_agent

    # Дни на других кодах того же ИНН — это те же поездки на ту же точку
    my_days.extend(d["visit_day"].strip() for d in sibling_days if d["visit_day"])

    # Один и тот же день мог попасть в две записи — считаем уникальные
    my_days = list(dict.fromkeys(my_days))

    def answer(allowed, reason, **extra):
        return {
            "success": True, "allowed": allowed, "reason": reason,
            "blockedBy": None, "myDays": my_days, "remaining": 0,
            "freeDays": [], **limits, **extra,
        }

    if other_agent:
        return answer(False, "brand", blockedBy=other_agent)

    # Базарщик: новая точка сверх 180 не прикрепляется (старый перебор
    # не трогаем — останавливается только новое прикрепление)
    if bazar and not my_days and not APPLYING.get() and load["pointCount"] >= BAZAR_MAX_POINTS:
        return answer(False, "points_limit")

    remaining = max_days_here - len(my_days)
    if remaining <= 0:
        # На обычной точке это значит «день уже есть», на ТОП — «занято три»
        return answer(False, "limit")

    # Правило 4. Дни, где агент уже выбрал норму визитов, недоступны
    free_days = [d for d in load["workDays"]
                 if d not in my_days and d not in load["fullDays"]]
    if not free_days:
        return answer(False, "day_limit")

    return answer(True, None, remaining=min(remaining, len(free_days)),
                  freeDays=free_days)


async def search_similar_points(name: str, limit: int = SIMILAR_LIMIT) -> dict:
    """
    Ищет в базе точки с похожим названием.

    Нужно для случая, когда агент ошибся в ИНН и пошёл добавлять точку,
    которая на самом деле уже есть: "MUHAYO TRADE" против "MUXAYYO TRADE"
    в базе. Сравнение идёт по нормализованным названиям (без MCHJ, YATT
    и знаков препинания) через pg_trgm.
    """
    normalized = normalize_name(name)
    if len(normalized) < 3:
        # По двум буквам похожим окажется пол-базы
        return {"success": True, "matches": []}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT point_code, point_name, inn, status,
                       similarity(upper(point_name), $1) AS sim
                  FROM client_base
                 WHERE upper(point_name) % $1
                 ORDER BY sim DESC
                 LIMIT $2
                """,
                normalized, limit,
            )
    except Exception as e:
        return _db_error(e)

    matches = [
        {
            "pointCode": r["point_code"],
            "pointName": r["point_name"],
            "inn": r["inn"],
            "status": r["status"] or 0,
            "similarity": round(float(r["sim"]), 3),
        }
        for r in rows if float(r["sim"]) >= SIMILARITY_THRESHOLD
    ]
    return {"success": True, "matches": matches}


# ======================================================================
# ПРИКРЕПЛЕНИЕ ТОЧКИ
# ======================================================================

async def attach(agent: str, point_code: str, point_name: str, visit_day: str,
                 tg_id: int | None = None, source: str = "") -> dict:
    """
    Прикрепляет точку к агенту.

    Правила проверяются ЗДЕСЬ, а не только в интерфейсе: бот и сайт — это
    два независимых клиента, и любой из них может отправить запрос с лишними
    днями (так и случилось: сайт ограничивал выбор занятых дней, но не их
    количество, и у агента набралось пять дней вместо трёх).
    """
    denied = await _require_agent(agent)
    if denied:
        return denied

    brand = agent_brand(agent)
    days = split_days(visit_day)

    if not days:
        return {"success": False, "message": "Не выбран ни один день визита"}

    # Один и тот же день дважды в одном запросе — не ошибка агента, а недосмотр
    # формы, но в базу он попасть не должен: два визита в понедельник займут
    # два места из трёх
    repeated = [d for d in set(days) if days.count(d) > 1]
    if repeated:
        return {"success": False,
                "message": f"Один и тот же день выбран несколько раз: {', '.join(repeated)}"}

    check = await check_attach_allowed(point_code, agent)
    if not check.get("success"):
        return check

    if not check.get("allowed"):
        return {"success": False, "message": attach_denied_text(check)}

    my_days = check.get("myDays", [])
    remaining = check.get("remaining", MAX_VISIT_DAYS)
    full_days = check.get("fullDays", [])

    duplicates = [d for d in days if d in my_days]
    if duplicates:
        return {"success": False,
                "message": f"Эти дни у вас уже заняты на этой точке: {', '.join(duplicates)}"}

    # Лимит визитов в день — вторая проверка после check_attach_allowed:
    # там дни только помечаются переполненными, а здесь уже приходит
    # конкретный выбор, и его нужно сверить с этой пометкой
    overloaded = [d for d in days if d in full_days]
    if overloaded:
        return {"success": False,
                "message": f"В {', '.join(overloaded)} у вас уже {MAX_VISITS_PER_DAY} ТРТ — "
                           f"это предел на один день. Выберите другой день."}

    max_here = check.get("maxDaysHere", MAX_VISIT_DAYS)
    if len(days) > remaining:
        limit_text = (f"не больше {max_here} дней" if max_here > 1
                      else "ровно один день в неделю")
        return {"success": False,
                "message": f"Можно выбрать ещё {remaining}, а выбрано {len(days)}. "
                           f"На эту точку — {limit_text}."}

    if not APPLYING.get():
        return await queue_change(
            "attach", agent, point_code, point_name, ", ".join(days),
            {"fn": "attach", "args": {"agent": agent, "point_code": point_code,
                                       "point_name": point_name,
                                       "visit_day": ", ".join(days), "source": source}},
            {}, tg_id=tg_id, source=source,
            ok_message="Заявка отправлена оператору. Точка закрепится за вами "
                       "после того, как оператор проведёт её в системе.")

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            # Каждый день визита — отдельная строка: так их удобно
            # фильтровать и считать, не разбирая текст через запятую
            await conn.executemany(
                """
                INSERT INTO attachments
                    (point_code, point_name, agent_brand, agent, visit_day)
                VALUES ($1, $2, $3, $4, $5)
                -- Повтор той же тройки пропускаем: см. пояснение выше
                ON CONFLICT DO NOTHING
                """,
                [(point_code, point_name, brand, agent, day) for day in days],
            )
    except Exception as e:
        return _db_error(e)

    # Заявка в лист оператора. Прикрепление в базе уже состоялось — оператору
    # остаётся провести его в учётной системе, и «Готово» отмечает именно это.
    # Дошли сюда только при проведении заявки (APPLYING): сама заявка уже есть
    return {"success": True, "message": "Точка прикреплена"}


async def _require_agent(login_value: str) -> dict | None:
    """
    Точки прикрепляет и добавляет только агент.

    Проверка на сервере, а не в интерфейсе: перенаправление в панель — это
    удобство, и одна забытая роль в списке на странице уже приводила к тому,
    что оператор оказывался на экране агента. Здесь роль берётся из базы,
    поэтому подставить чужой логин в запрос бесполезно.

    Возвращает None, если всё в порядке, иначе готовый отказ.
    """
    login_value = (login_value or "").strip().lower()
    if not login_value:
        return {"success": False, "message": "Не указан агент"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            role = await conn.fetchval(
                "SELECT COALESCE(role, 'agent') FROM users WHERE lower(login) = $1",
                login_value,
            )
    except Exception as e:
        return _db_error(e)

    if role is None:
        return {"success": False, "message": "Такого агента нет в базе"}

    if role not in AGENT_ROLES:
        return {"success": False,
                "message": "Этот логин не агентский — точки прикрепляют только агенты"}

    return None


def attach_denied_text(check: dict) -> str:
    """
    Один текст отказа для всех клиентов: бот, сайт и повторная проверка
    внутри attach() должны объяснять запрет одинаково.
    """
    reason = check.get("reason")

    if reason == "brand":
        return (f"В этой точке закреплён другой агент вашего бренда "
                f"({check.get('blockedBy')})")

    if reason == "points_limit":
        return (f"У вас уже {BAZAR_MAX_POINTS} точек — это предел. "
                f"Новую точку можно взять, только освободив одну из прежних.")

    if reason == "day_limit":
        return (f"Во всех рабочих днях у вас уже по {MAX_VISITS_PER_DAY} ТРТ — "
                f"это предел на один день. Свободных дней не осталось.")

    # reason == 'limit' — дни на точке кончились. Причина разная:
    # обычную точку посещают раз в неделю, ТОП — до трёх раз
    days = ", ".join(check.get("myDays", []))
    if not check.get("isTop"):
        return (f"Эта точка уже закреплена за вами на {days}. "
                f"Обычная торговая точка закрепляется на один день в неделю — "
                f"территорию обходят раз в неделю. Три дня бывают только "
                f"у ТОП-точек, отметить такую может супервайзер.")

    return f"У вас уже {MAX_VISIT_DAYS} дня в этой ТОП-точке: {days}"


# ======================================================================
# ДОБАВЛЕНИЕ НОВОЙ ТОЧКИ
# ======================================================================

async def add_tt(data: dict) -> dict:
    """
    data приходит из bot.py в тех же ключах, что раньше уходили в Apps Script
    (clientName, deliveryCode, visitDay), поэтому здесь они раскладываются
    по колонкам таблицы add_requests.
    """
    denied = await _require_agent(data.get("agent"))
    if denied:
        return denied

    # Адрес и геометка проверяются здесь, а не только в форме: бот и сайт —
    # два клиента, и любой может прислать что угодно
    data = dict(data)

    # Исправление отклонённой заявки: проверяем, что она этого агента и
    # действительно отклонена, — оператор увидит, после какого отказа
    resubmit_of = int(data.get("resubmitOf") or 0)
    old_reason = ""
    if resubmit_of:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                old = await conn.fetchrow(
                    "SELECT agent, status, reason, payload FROM operator_requests WHERE id = $1",
                    resubmit_of)
        except Exception as e:
            return _db_error(e)
        old_payload = json.loads(old["payload"]) if old and old["payload"] else {}
        if (old is None or (old["agent"] or "").upper() != (data.get("agent") or "").strip().upper()
                or old["status"] != "rejected"):
            return {"success": False, "message": "Эту заявку нельзя исправить — обновите «Мои заявки»"}
        if old_payload.get("_resubmitted"):
            return {"success": False, "message": "Эта заявка уже исправлена и отправлена заново"}
        old_reason = old["reason"] or ""

    data["address"] = clean_address(data.get("address"))
    err = address_error(data["address"])
    if err:
        return {"success": False, "message": err}
    geo, err = parse_geo(data.get("geo"))
    if err:
        return {"success": False, "message": err}
    data["geo"] = geo

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO add_requests (
                    client_name, geo, address, phone, inn,
                    region, oblast, okrug, rayon,
                    "format", channel, "type", category, delivery_code,
                    agent, visit_day, comments
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9,
                        $10, $11, $12, $13, $14, $15, $16, $17)
                """,
                data.get("clientName"),
                data.get("geo"),
                data.get("address"),
                data.get("phone"),
                data.get("inn"),
                data.get("region"),
                data.get("oblast"),
                data.get("okrug"),
                data.get("rayon"),
                data.get("format"),
                data.get("channel"),
                data.get("type"),
                data.get("category"),
                data.get("deliveryCode"),
                data.get("agent"),
                data.get("visitDay"),
                data.get("comments"),
            )
    except Exception as e:
        return _db_error(e)

    # Заявка в лист оператора: новую точку кто-то должен завести в учётной
    # системе, и до этого момента агент должен видеть её как «в обработке»
    await create_request({
        "kind": "add",
        "agent": data.get("agent"),
        "pointName": data.get("clientName"),
        "inn": data.get("inn"),
        "visitDay": data.get("visitDay"),
        "tgId": data.get("tgId"),
        "source": data.get("source"),
        "payload": ({**data, "Исправлено после отказа": old_reason} if resubmit_of else data),
    })

    if resubmit_of:
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    "UPDATE operator_requests SET payload = COALESCE(payload, '{}'::jsonb) "
                    "|| '{\"_resubmitted\": true}'::jsonb WHERE id = $1", resubmit_of)
        except Exception:
            logger.exception("Не удалось пометить заявку %s исправленной", resubmit_of)

    return {"success": True,
            "message": ("Исправленная заявка отправлена оператору." if resubmit_of else
                        "Заявка на новую точку отправлена оператору. Точка появится "
                        "у вас после того, как оператор заведёт её в системе.")}


# ======================================================================
# ЗАЯВКИ ОПЕРАТОРА
#
# Очередь обработки: агент отправил заявку — оператор провёл её в учётной
# системе и отметил «Готово». Сами данные лежат в attachments и
# add_requests, здесь только состояние обработки.
# ======================================================================

# Поля, которые в карточке заявки показывать не нужно: агент и дни визита
# выведены отдельными строками, а служебные ключи запроса оператору
# ни о чём не говорят
PAYLOAD_SKIP = {"action", "token", "agent", "tgId", "source", "kind", "visitDay", "resubmitOf"}


async def create_request(data: dict) -> dict:
    """
    Кладёт заявку в очередь оператора.

    Ошибка здесь НЕ ломает основной сценарий: прикрепление или добавление
    точки уже записаны в базу, и агент не должен получить «не получилось»
    из-за очереди. Поэтому ответ не проверяется вызывающей стороной,
    а сбой уходит в лог.
    """
    agent = (data.get("agent") or "").strip().upper()
    if not agent:
        return {"success": False, "message": "Не указан агент"}

    payload = data.get("payload") or {}
    clean = {k: v for k, v in payload.items()
             if k not in PAYLOAD_SKIP and v not in (None, "")}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            request_id = await conn.fetchval(
                """
                INSERT INTO operator_requests
                    (kind, agent, agent_brand, tg_id, point_code, point_name,
                     inn, visit_day, source, payload)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb)
             RETURNING id
                """,
                data.get("kind") or "attach",
                agent,
                agent_brand(agent),
                data.get("tgId"),
                data.get("pointCode"),
                data.get("pointName"),
                data.get("inn"),
                data.get("visitDay"),
                data.get("source") or "",
                json.dumps(clean, ensure_ascii=False),
            )
    except Exception as e:
        logger.exception("Заявку не удалось положить в очередь оператора")
        return {"success": False, "message": str(e)}

    return {"success": True, "id": request_id}


async def remember_tg_id(login_value: str, tg_id: int) -> None:
    """
    Запоминает Telegram-адрес агента при входе в бота.

    Без него бот не может написать агенту первым: уведомление о готовности
    заявки приходит, когда никакого входящего сообщения нет.
    """
    if not tg_id:
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET tg_id = $2 WHERE login = $1",
                (login_value or "").strip().lower(), int(tg_id),
            )
    except Exception:
        # Вход важнее: если не записалось — агент просто не получит
        # уведомление, но работать сможет
        logger.exception("Не удалось запомнить tg_id агента %s", login_value)


def _logo_links(kind: str, agent: str, visit_day: str, payload: dict) -> list:
    """
    Строки для окна «Связи отчетов продаж» в LOGO: [агент, день].
    У передачи — новый агент, у смены дней — новые дни, у открепления — нечего.
    """
    if kind == "unattach":
        return []
    args = (payload.get("_op") or {}).get("args") or {}
    who = (args.get("to_agent") if kind == "transfer" else agent) or agent or ""
    days = args.get("days") if kind in ("days", "transfer") else None
    if not days:
        days = split_days(visit_day or "")
    return [[who.strip().upper(), d] for d in days if d]


def _request_row(r) -> dict:
    payload = json.loads(r["payload"]) if r["payload"] else {}
    return {
        "id": r["id"],
        "kind": r["kind"],
        "kindLabel": KIND_LABELS.get(r["kind"], "Прикрепление"),
        "agent": r["agent"],
        "pointCode": r["point_code"] or "",
        "pointName": r["point_name"] or "—",
        "inn": r["inn"] or "",
        "visitDay": r["visit_day"] or "",
        "source": r["source"] or "",
        "status": r["status"],
        "createdAt": r["created_at"].isoformat() if r["created_at"] else "",
        "doneAt": r["done_at"].isoformat() if r["done_at"] else "",
        "doneBy": r["done_by"] or "",
        # Причина отказа. У проведённых заявок пусто
        "reason": (r["reason"] or "") if "reason" in r.keys() else "",
        "details": {k: v for k, v in payload.items() if not k.startswith("_")},
        # Отклонённую заявку агент исправил и отправил заново — кнопку
        # «Исправить» больше не показываем
        "resubmitted": bool(payload.get("_resubmitted")),
        "logoLinks": _logo_links(r["kind"], r["agent"] or "", r["visit_day"] or "", payload),
    }


REQUEST_COLUMNS = """
    id, kind, agent, point_code, point_name, inn, visit_day,
    source, status, created_at, done_at, done_by, reason, payload
"""


async def pending_requests(search: str = "", limit: int = 200) -> dict:
    """Лист оператора: заявки, которые ждут обработки. Новые сверху."""
    like = f"%{(search or '').strip().upper()}%" if (search or "").strip() else ""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {REQUEST_COLUMNS}
                  FROM operator_requests
                 WHERE status = 'pending'
                   AND ($1 = ''
                        OR upper(agent) LIKE $1
                        OR upper(COALESCE(point_name, '')) LIKE $1
                        OR COALESCE(point_code, '') LIKE $1
                        OR COALESCE(inn, '') LIKE $1)
                 ORDER BY created_at DESC
                 LIMIT $2
                """,
                like, limit,
            )
    except Exception as e:
        return _db_error(e)

    return {"success": True, "requests": [_request_row(r) for r in rows]}


async def apply_new_point(row, point_code: str) -> dict:
    """
    «Готово» по заявке на НОВУЮ точку: точка получает код из CRM, попадает
    в client_base и прикрепляется к агенту на выбранный день.
    """
    code = (point_code or "").strip()
    agent = (row["agent"] or "").strip().upper()
    name = (row["point_name"] or "").strip()
    inn = "".join(ch for ch in str(row["inn"] or "") if ch.isdigit())
    days = split_days(row["visit_day"] or "")
    if not days:
        return {"success": False, "message": "В заявке не указан день визита"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            exists = await conn.fetchrow(
                "SELECT point_name, inn FROM client_base WHERE point_code = $1 LIMIT 1",
                code)
            if exists is None:
                await conn.execute(
                    """
                    INSERT INTO client_base (point_code, point_name, inn, status, type, is_top)
                    VALUES ($1, $2, $3, 0, 'def', false)
                    """,
                    code, name, inn)
            elif inn and exists["inn"] and str(exists["inn"]).strip() != inn:
                # Код уже занят точкой с другим ИНН — почти наверняка опечатка
                return {"success": False,
                        "message": f"Код {code} уже есть в базе у другой точки: "
                                   f"{exists['point_name']} (ИНН {exists['inn']}). "
                                   "Проверьте код"}
    except Exception as e:
        return _db_error(e)

    token = APPLYING.set(True)
    try:
        result = await attach(agent, code, name, ", ".join(days))
        note = ""
        if not result.get("success") and len(days) > 1:
            # В заявке больше дней, чем разрешено на обычную точку, —
            # прикрепляем на первый, остальные оператор видит в сообщении
            result = await attach(agent, code, name, days[0])
            note = (f" Прикреплена только на {days[0]}: на обычную точку — "
                    "один день в неделю.")
    finally:
        APPLYING.reset(token)

    if not result.get("success"):
        # Точка остаётся в client_base (в CRM она уже заведена), но заявка
        # вернётся в лист: оператор увидит причину
        return result

    try:
        async with pool.acquire() as conn:
            await conn.execute(
                "UPDATE operator_requests SET point_code = $2 WHERE id = $1",
                row["id"], code)
    except Exception:
        logger.exception("Не удалось записать код точки в заявку %s", row["id"])
    return {"success": True, "note": note}


async def mark_request_done(request_id: int, operator_login: str,
                            point_code: str = "") -> dict:
    """
    Отмечает заявку выполненной и уведомляет агента через бота.

    Условие status = 'pending' в UPDATE защищает от двойного нажатия:
    если заявку уже закрыл другой оператор, RETURNING вернёт пусто,
    и второе уведомление агенту не уйдёт.
    """
    try:
        request_id = int(request_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Не указана заявка"}

    point_code = (point_code or "").strip()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            # Новая точка: без кода из CRM её нельзя ни внести в базу, ни
            # прикрепить — поэтому код обязателен ДО закрытия заявки
            kind = await conn.fetchval(
                "SELECT kind FROM operator_requests WHERE id = $1 AND status = 'pending'",
                request_id)
            if kind == "add" and not point_code:
                return {"success": False, "needCode": True,
                        "message": "Введите код контрагента, который точка "
                                   "получила в CRM"}
            row = await conn.fetchrow(
                """
                UPDATE operator_requests
                   SET status = 'done', done_at = now(), done_by = $2
                 WHERE id = $1 AND status = 'pending'
             RETURNING id, kind, agent, point_name, point_code, visit_day, tg_id,
                       payload, inn
                """,
                request_id, (operator_login or "").strip().upper(),
            )
    except Exception as e:
        return _db_error(e)

    if row is None:
        return {"success": False, "message": "Заявка уже обработана — обновите лист"}

    # Изменение применяется в базе ТОЛЬКО сейчас, после «Готово». Заявка
    # уже занята (status = done) — это защита от двойного нажатия: второй
    # оператор получит «уже обработана» и ничего не применит повторно.
    # Если применить не вышло (правила за это время нарушились), заявку
    # возвращаем в очередь, а оператору показываем причину: он может
    # отказать с пояснением.
    op = (json.loads(row["payload"]) if row["payload"] else {}).get("_op")
    note = ""
    if op or row["kind"] == "add":
        result = (await apply_new_point(row, point_code) if row["kind"] == "add"
                  else await apply_change(op))
        note = result.get("note", "")
        if not result.get("success"):
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "UPDATE operator_requests SET status = 'pending', "
                        "done_at = NULL, done_by = NULL WHERE id = $1",
                        request_id)
            except Exception:
                logger.exception("Не удалось вернуть заявку %s в очередь", request_id)
            return {"success": False,
                    "message": "Не удалось применить изменение: "
                               f"{result.get('message')}. Заявка осталась в "
                               "листе — можно отказать с причиной."}

    # Уведомление агенту. Сбой отправки заявку не отменяет: она уже закрыта,
    # и оператор не должен нажимать «Готово» второй раз из-за Telegram.
    # Об изменениях супервайзера агента уведомляют сами операции
    # (смена дня, передача), поэтому общее сообщение — только по заявкам агента
    if row["kind"] not in PANEL_KINDS:
        row = dict(row)
        if row["kind"] == "add":
            row["point_code"] = point_code   # агенту в уведомлении — уже с кодом
        await _notify_agent_done(row)
    else:
        await _notify_supervisor(row, done=True)

    if row["kind"] == "add":
        return {"success": True, "id": row["id"],
                "message": f"Точка {point_code} добавлена в базу и прикреплена "
                           f"к {row['agent']}.{note}"}
    return {"success": True, "message": "Заявка перенесена в архив", "id": row["id"]}


async def reject_request(request_id: int, operator_login: str,
                         reason: str) -> dict:
    """
    Отказывает в заявке с указанием причины.

    Прикрепление снимается. Это не самоочевидно, поэтому вот почему:
    точка ложится в attachments в момент, когда агент нажал кнопку, —
    ещё до того, как оператор заявку увидел. Если при отказе её
    оставить, в базе бота она есть, а в CRM её нет, потому что туда
    заявку как раз не провели. Такое расхождение мы уже разбирали
    неделю; второй раз заводить его не стоит.

    Снятие пишется в журнал передач: через месяц будет видно, почему
    точка пропала у агента, и что это отказ, а не чья-то ошибка.
    """
    try:
        request_id = int(request_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Не указана заявка"}

    reason = (reason or "").strip()
    if not reason:
        return {"success": False,
                "message": "Укажите причину отказа — агент должен понять, "
                           "что исправить"}
    if len(reason) > 500:
        reason = reason[:500]

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    UPDATE operator_requests
                       SET status = 'rejected', done_at = now(),
                           done_by = $2, reason = $3
                     WHERE id = $1 AND status = 'pending'
                 RETURNING id, kind, agent, point_name, point_code,
                           visit_day, tg_id, reason, payload
                    """,
                    request_id, (operator_login or "").strip().upper(), reason,
                )

                snyato = 0
                # Заявка нового образца в базу ещё не попадала — снимать
                # нечего, а старое прикрепление (того же агента, те же дни)
                # трогать нельзя. Снимаем только у заявок старого образца
                is_new = bool(row is not None and row["payload"]
                              and "_op" in json.loads(row["payload"]))
                if (row is not None and not is_new and row["kind"] == "attach"
                        and row["point_code"]):
                    # Снимаем ровно те дни, что были в заявке. Если
                    # супервайзер успел переставить точку, здесь не
                    # совпадёт ничего — и это правильнее, чем снести
                    # его работу заодно с отказом
                    dni = [d.strip() for d in (row["visit_day"] or "").split(",")
                           if d.strip()]
                    if dni:
                        result = await conn.execute(
                            """
                            DELETE FROM attachments
                             WHERE point_code = $1
                               AND upper(agent) = $2
                               AND visit_day = ANY($3::text[])
                            """,
                            row["point_code"],
                            (row["agent"] or "").strip().upper(), dni,
                        )
                        snyato = int(result.split()[-1]) if result else 0

                    if snyato:
                        await conn.execute(
                            """
                            INSERT INTO transfer_log
                                (point_code, point_name, from_agent, to_agent,
                                 days, by_login)
                            VALUES ($1, $2, $3, $3, $4, $5)
                            """,
                            row["point_code"], row["point_name"],
                            (row["agent"] or "").strip().upper(),
                            f"отказ по заявке: {', '.join(dni)} — {reason}",
                            (operator_login or "").strip().upper(),
                        )
    except Exception as e:
        return _db_error(e)

    if row is None:
        return {"success": False,
                "message": "Заявка уже обработана — обновите лист"}

    if row["kind"] not in PANEL_KINDS:
        await _notify_agent_rejected(row, snyato)
    else:
        await _notify_supervisor(row, done=False, reason=reason)

    hvost = (f" Точка снята с {row['agent']}." if snyato
             else " В базу изменение не вносилось."
             if is_new
             else " Прикрепление уже изменено — снимать было нечего."
             if row["kind"] == "attach" else "")
    return {"success": True, "id": row["id"], "removed": snyato,
            "message": f"Отказано.{hvost}"}


async def _notify_supervisor(row, done: bool, reason: str = "") -> None:
    """
    Супервайзеру — итог его заявки (смена дней, передача, открепление):
    «Готово» или «Отказ» с причиной. Кто отправил — в payload заявки.
    Сообщение дойдёт, если супервайзер хоть раз входил в Telegram-бота.
    """
    payload = json.loads(row["payload"]) if row["payload"] else {}
    args = (payload.get("_op") or {}).get("args") or {}
    sup = (args.get("by") or payload.get("Кто изменил") or "").strip().upper()
    if not sup:
        return
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            tg_id = await conn.fetchval(
                "SELECT tg_id FROM users WHERE upper(login) = $1", sup)
    except Exception:
        logger.exception("Не удалось найти Telegram супервайзера %s", sup)
        return
    if not tg_id:
        logger.info("У супервайзера %s нет Telegram — итог заявки не отправлен", sup)
        return

    kind = row["kind"]
    agent = (row["agent"] or "").upper()
    if kind == "days":
        what = (f"📅 Смена дней · {agent}\n"
                f"Было: {payload.get('Было', '—')}\nСтало: {payload.get('Станет', '—')}")
    elif kind == "transfer":
        what = (f"🔄 Передача точки · {agent} → {(args.get('to_agent') or '').upper()}\n"
                f"Дни у нового агента: {', '.join(args.get('days') or []) or '—'}")
    else:
        snyat = ", ".join(args.get("days") or [])
        what = (f"➖ Открепление · {agent}\n"
                + (f"Снять дни: {snyat}" if snyat else "Снять агента с точки полностью"))

    text = (
        ("✅ ВАША ЗАЯВКА ВЫПОЛНЕНА\n\n" if done else "❌ ВАША ЗАЯВКА ОТКЛОНЕНА\n\n")
        + what + "\n"
        + f"🏪 {row['point_name'] or '—'}\n"
        + (f"🔢 Код: {row['point_code']}\n" if row["point_code"] else "")
        + ("\nОператор провёл изменение — оно уже в базе." if done
           else f"\n💬 Причина: {reason}\n\nВ базе ничего не изменилось.")
    )
    await notify.notify_user(tg_id, text)


async def _notify_agent_rejected(row, snyato: int) -> None:
    """Сообщение агенту об отказе. Причина — обязательная часть."""
    tg_id = row["tg_id"]
    if not tg_id:
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                tg_id = await conn.fetchval(
                    "SELECT tg_id FROM users WHERE upper(login) = $1",
                    (row["agent"] or "").upper(),
                )
        except Exception:
            logger.exception("Не удалось найти Telegram агента %s", row["agent"])
            return

    if not tg_id:
        logger.info("У агента %s нет Telegram — отказ не отправлен",
                    row["agent"])
        return

    what = "Добавление новой ТТ" if row["kind"] == "add" else "Прикрепление точки"
    text = (
        "❌ ЗАЯВКА ОТКЛОНЕНА\n\n"
        f"📋 {what}\n"
        f"🏪 {row['point_name'] or '—'}\n"
        + (f"🔢 Код: {row['point_code']}\n" if row["point_code"] else "")
        + (f"📅 Дни визита: {row['visit_day']}\n" if row["visit_day"] else "")
        + f"\n💬 Причина: {row['reason']}\n"
        + ("\nТочка снята с вас — в маршруте её больше нет.\n"
           if snyato else "")
        + ("\nИсправьте заявку в приложении: «Мои заявки» → «✏️ Исправить» — "
           "форму заново заполнять не нужно. Вопросы — супервайзеру."
           if row["kind"] == "add" else
           "\nЕсли причина устранима, отправьте заявку заново. "
           "Вопросы — супервайзеру.")
    )

    await notify.notify_user(tg_id, text)


async def _notify_agent_done(row) -> None:
    """Текстовое сообщение агенту о том, что его заявку провели."""
    tg_id = row["tg_id"]
    if not tg_id:
        # Заявка пришла с сайта и агент ни разу не входил в бота —
        # берём адрес из его учётной записи
        try:
            pool = await get_pool()
            async with pool.acquire() as conn:
                tg_id = await conn.fetchval(
                    "SELECT tg_id FROM users WHERE upper(login) = $1",
                    (row["agent"] or "").upper(),
                )
        except Exception:
            logger.exception("Не удалось найти Telegram агента %s", row["agent"])
            return

    if not tg_id:
        logger.info("У агента %s нет Telegram — уведомление не отправлено", row["agent"])
        return

    what = "Добавление новой ТТ" if row["kind"] == "add" else "Прикрепление точки"
    text = (
        "✅ ВАША ЗАЯВКА ВЫПОЛНЕНА\n\n"
        f"📋 {what}\n"
        f"🏪 {row['point_name'] or '—'}\n"
        + (f"🔢 Код: {row['point_code']}\n" if row["point_code"] else "")
        + (f"📅 Дни визита: {row['visit_day']}\n" if row["visit_day"] else "")
        + "\nОператор провёл заявку в системе. В приложении она стала зелёной."
    )

    await notify.notify_user(tg_id, text)


async def archive_requests(day: str = "", search: str = "", limit: int = 300) -> dict:
    """
    Архив: обработанные заявки за один день.

    day — 'ГГГГ-ММ-ДД' по ташкентскому времени. Без него берётся сегодня:
    архив открывают в первую очередь, чтобы посмотреть текущую смену.

    Сравнение идёт через AT TIME ZONE: done_at хранится в UTC, и без
    перевода заявки, закрытые вечером, попадали бы в следующий день.
    """
    day = (day or "").strip()
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            if not day:
                day = str(await conn.fetchval(
                    "SELECT (now() AT TIME ZONE $1)::date", TIMEZONE))

            # Двойное приведение $2::text::date обязательно. При простом
            # $2::date драйвер решает, что аргумент — объект даты Python,
            # и отказывается принимать строку '2026-09-18' из запроса.

            like = f"%{(search or '').strip().upper()}%" if (search or "").strip() else ""

            rows = await conn.fetch(
                f"""
                SELECT {REQUEST_COLUMNS}
                  FROM operator_requests
                 WHERE status IN ('done', 'rejected')
                   AND (done_at AT TIME ZONE $1)::date = $2::text::date
                   AND ($3 = ''
                        OR upper(agent) LIKE $3
                        OR upper(COALESCE(point_name, '')) LIKE $3
                        OR COALESCE(point_code, '') LIKE $3
                        OR COALESCE(inn, '') LIKE $3)
                 ORDER BY done_at DESC
                 LIMIT $4
                """,
                TIMEZONE, day, like, limit,
            )

            # Дни, в которые вообще что-то делали: календарь помечает их
            # точкой, чтобы не тыкать в пустые даты наугад
            busy = await conn.fetch(
                f"""
                SELECT (done_at AT TIME ZONE $1)::date AS d, count(*) AS n
                  FROM operator_requests
                 WHERE status = 'done'
                   AND done_at > now() - interval '120 days'
                 GROUP BY 1
                 ORDER BY 1 DESC
                """,
                TIMEZONE,
            )
    except Exception as e:
        return _db_error(e)

    return {
        "success": True,
        "day": day,
        "requests": [_request_row(r) for r in rows],
        "busyDays": {str(b["d"]): b["n"] for b in busy},
    }


async def my_requests(agent: str, limit: int = 60) -> dict:
    """
    «Мои заявки» в приложении агента: что отправлено и что уже проведено.

    Выполненные не скрываются — агент должен увидеть, что заявка позеленела.
    """
    agent = (agent or "").strip().upper()
    if not agent:
        return {"success": False, "message": "Не указан агент"}

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT {REQUEST_COLUMNS}
                  FROM operator_requests
                 WHERE upper(agent) = $1
                   AND COALESCE(source, '') <> 'panel'
                 ORDER BY (status = 'pending') DESC, created_at DESC
                 LIMIT $2
                """,
                agent, limit,
            )
    except Exception as e:
        return _db_error(e)

    requests = [_request_row(r) for r in rows]
    return {
        "success": True,
        "requests": requests,
        "pendingCount": sum(1 for r in requests if r["status"] == "pending"),
    }


# Порядковый номер дня недели у Postgres (isodow): 1 = понедельник.
# Совпадает с порядком в WORK_DAYS, поэтому индекс берётся вычитанием.
async def today_name(agent: str = "") -> str:
    """
    Название сегодняшнего дня по-русски, по ташкентскому времени.
    Для базарщика воскресенье — рабочий день, для остальных — пусто.
    """
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            dow = await conn.fetchval(
                "SELECT extract(isodow FROM (now() AT TIME ZONE $1))::int", TIMEZONE)
    except Exception:
        logger.exception("Не удалось определить текущий день")
        return ""

    idx = int(dow) - 1
    name = ALL_WEEK[idx] if 0 <= idx < len(ALL_WEEK) else ""
    return name if name in await free_work_days(agent) else ""


async def day_points(agent: str, day: str = "") -> dict:
    """
    Точки агента на один день визита — третья вкладка приложения.

    day пустой  → сегодняшний день (в выходной список будет пуст, и это
                  честно: визитов в этот день нет).
    day = 'all' → все точки агента.
    """
    agent = (agent or "").strip().upper()
    if not agent:
        return {"success": False, "message": "Не указан агент"}

    today = await today_name(agent)
    day = (day or "").strip()
    if not day:
        day = today or "all"

    all_days = day == "all"

    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT t.point_code,
                       COALESCE(c.point_name, max(t.point_name))   AS point_name,
                       c.inn,
                       COALESCE(c.status, 0)                       AS status,
                       string_agg(DISTINCT t.visit_day, ', ')      AS days
                  FROM attachments t
             LEFT JOIN client_base c ON c.point_code = t.point_code
                 WHERE upper(t.agent) = $1
                   AND ($2 OR t.visit_day = $3)
                 GROUP BY t.point_code, c.point_name, c.inn, c.status
                 ORDER BY point_name
                """,
                agent, all_days, day,
            )
    except Exception as e:
        return _db_error(e)

    load = await agent_load(agent)

    return {
        "success": True,
        "agent": agent,
        "day": day,
        "today": today,
        "workDays": load.get("workDays") or list(WORK_DAYS),
        "isBazar": bool(load.get("isBazar")),
        "points": [
            {
                "pointCode": r["point_code"],
                "pointName": r["point_name"] or "—",
                "inn": r["inn"] or "",
                "status": r["status"],
                "days": r["days"] or "",
            }
            for r in rows
        ],
        "pointCount": load.get("pointCount", 0),
        "dayLoad": load.get("dayLoad", {}),
        "weekVisits": load.get("weekVisits", 0),
        "weekCapacity": load.get("weekCapacity", 0),
        "maxVisitsPerDay": MAX_VISITS_PER_DAY,
    }


# ---------- Обёртки для панели: всё по пропуску ----------

async def panel_requests(token: str, search: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not (auth["isOperator"] or auth["isAdmin"]):
        return {"success": False, "message": "Недостаточно прав"}
    result = await pending_requests(search)
    if result.get("success"):
        result["login"] = auth["login"]
    return result


async def panel_request_done(token: str, request_id: int,
                             point_code: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not (auth["isOperator"] or auth["isAdmin"]):
        return {"success": False, "message": "Недостаточно прав"}
    return await mark_request_done(request_id, auth["login"], point_code)


async def panel_request_reject(token: str, request_id: int,
                               reason: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not (auth["isOperator"] or auth["isAdmin"]):
        return {"success": False, "message": "Недостаточно прав"}
    return await reject_request(request_id, auth["login"], reason)


async def panel_archive(token: str, day: str = "", search: str = "") -> dict:
    auth = await _check_token(token)
    if not auth.get("success"):
        return auth
    if not (auth["isOperator"] or auth["isAdmin"]):
        return {"success": False, "message": "Недостаточно прав"}
    return await archive_requests(day, search)
