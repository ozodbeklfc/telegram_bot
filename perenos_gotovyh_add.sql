-- =====================================================================
--  Перенос УЖЕ ВЫПОЛНЕННЫХ заявок «Добавление ТТ» в базу бота
--
--  Раньше «Готово» по новой точке ничего не писало в базу. Этот скрипт
--  берёт такие заявки (kind = 'add', status = 'done', без кода), находит
--  точку в client_base по ИНН и прикрепляет её к агенту из заявки.
--
--  Прикрепляется только то, что однозначно:
--    • по ИНН в client_base ровно одна точка;
--    • у агента этой точки ещё нет;
--    • на точке нет другого агента того же бренда.
--  День — первый из заявки (обычная точка — один день в неделю).
--  Остальные заявки скрипт не трогает и показывает с причиной.
--
--  Запуск в Railway (Console), файл положите в репозиторий или вставьте
--  содержимое в psql:
--      psql "$DATABASE_URL" -f perenos_gotovyh_add.sql              (просмотр)
--      psql "$DATABASE_URL" -v apply=1 -f perenos_gotovyh_add.sql   (запись)
--  Без  -v apply=1  скрипт только показывает и в базе ничего не меняет.
-- =====================================================================

-- Рабочий список (временная таблица, живёт до конца сеанса)
CREATE TEMP TABLE _perenos AS
WITH z AS (
    SELECT r.id, upper(trim(r.agent)) AS agent, r.point_name,
           regexp_replace(COALESCE(r.inn, ''), '\D', '', 'g') AS inn,
           trim(split_part(COALESCE(r.visit_day, ''), ',', 1)) AS den
      FROM operator_requests r
     WHERE r.kind = 'add' AND r.status = 'done'
       AND COALESCE(r.point_code, '') = ''
),
cb AS (
    SELECT regexp_replace(COALESCE(inn::text, ''), '\D', '', 'g') AS inn,
           count(DISTINCT point_code) AS n, min(point_code) AS point_code,
           max(point_name) AS point_name
      FROM client_base
     GROUP BY 1
)
SELECT z.*, cb.point_code, COALESCE(NULLIF(cb.point_name, ''), z.point_name) AS name_cb,
       CASE
         WHEN z.inn = ''                     THEN 'нет ИНН в заявке'
         WHEN z.den = ''                     THEN 'нет дня визита в заявке'
         WHEN cb.inn IS NULL                 THEN 'точки с таким ИНН нет в client_base'
         WHEN cb.n > 1                       THEN 'по ИНН несколько точек — нужен код'
         WHEN EXISTS (SELECT 1 FROM attachments a
                       WHERE a.point_code = cb.point_code AND upper(a.agent) = z.agent)
                                             THEN 'уже прикреплена к этому агенту'
         WHEN EXISTS (SELECT 1 FROM attachments a
                       WHERE a.point_code = cb.point_code
                         AND left(upper(a.agent), 2) = left(z.agent, 2))
                                             THEN 'на точке другой агент этого бренда'
         ELSE 'ПЕРЕНЕСТИ'
       END AS itog
  FROM z LEFT JOIN cb ON cb.inn = z.inn AND z.inn <> '';

-- Один агент мог подать две заявки на одну точку — переносим одну
UPDATE _perenos p SET itog = 'повтор заявки'
 WHERE itog = 'ПЕРЕНЕСТИ'
   AND EXISTS (SELECT 1 FROM _perenos q
                WHERE q.itog = 'ПЕРЕНЕСТИ' AND q.agent = p.agent
                  AND q.point_code = p.point_code AND q.id < p.id);

-- ---------- ШАГ 1. Просмотр: что будет сделано ----------
SELECT itog, count(*) AS zayavok FROM _perenos GROUP BY 1 ORDER BY 2 DESC;

SELECT id, agent, inn, point_code, name_cb AS tochka, den
  FROM _perenos WHERE itog = 'ПЕРЕНЕСТИ' ORDER BY agent, id;

-- ---------- ШАГ 2. Запись (только при запуске с  -v apply=1) ----------
\if :{?apply}
BEGIN;

INSERT INTO attachments (point_code, point_name, agent_brand, agent, visit_day)
SELECT point_code, name_cb, left(agent, 2), agent, den
  FROM _perenos WHERE itog = 'ПЕРЕНЕСТИ';

-- В заявке запоминаем код: повторный запуск эти заявки уже не возьмёт
UPDATE operator_requests r SET point_code = p.point_code
  FROM _perenos p
 WHERE p.id = r.id AND p.itog IN ('ПЕРЕНЕСТИ', 'уже прикреплена к этому агенту', 'повтор заявки');

COMMIT;
\echo 'ЗАПИСАНО В БАЗУ'
\else
\echo 'ЭТО ТОЛЬКО ПРОСМОТР: в базе ничего не изменено. Для записи добавьте  -v apply=1'
\endif

-- ---------- ШАГ 3. Что НЕ перенесено и почему ----------
SELECT id, agent, inn, point_name, den, itog
  FROM _perenos
 WHERE itog NOT IN ('ПЕРЕНЕСТИ', 'уже прикреплена к этому агенту', 'повтор заявки')
 ORDER BY itog, agent;
