-- =====================================================================
--  ШАГ 2. ЗАПИСЬ (меняет базу)
--  Выполняйте только после просмотра. Прикрепляет к агентам точки
--  с итогом ПЕРЕНЕСТИ и записывает код в заявку. Повторный запуск
--  ничего не дублирует. Покажет, сколько прикреплено.
-- =====================================================================
WITH z AS (
    SELECT r.id, upper(trim(r.agent)) AS agent, r.point_name,
           regexp_replace(COALESCE(r.inn, ''), '[^0-9]', '', 'g') AS inn,
           trim(split_part(COALESCE(r.visit_day, ''), ',', 1)) AS den
      FROM operator_requests r
     WHERE r.kind = 'add' AND r.status = 'done'
       AND COALESCE(r.point_code, '') = ''
),
cb AS (
    SELECT regexp_replace(COALESCE(inn::text, ''), '[^0-9]', '', 'g') AS inn,
           count(DISTINCT point_code) AS n, min(point_code) AS point_code,
           max(point_name) AS point_name
      FROM client_base
     GROUP BY 1
),
p0 AS (
    SELECT z.*, cb.point_code, COALESCE(NULLIF(cb.point_name, ''), z.point_name) AS name_cb,
           CASE
             WHEN z.inn = ''     THEN 'нет ИНН в заявке'
             WHEN z.den = ''     THEN 'нет дня визита в заявке'
             WHEN cb.inn IS NULL THEN 'точки с таким ИНН нет в client_base'
             WHEN cb.n > 1       THEN 'по ИНН несколько точек — нужен код'
             WHEN EXISTS (SELECT 1 FROM attachments a
                           WHERE a.point_code = cb.point_code AND upper(a.agent) = z.agent)
                                 THEN 'уже прикреплена к этому агенту'
             WHEN EXISTS (SELECT 1 FROM attachments a
                           WHERE a.point_code = cb.point_code
                             AND left(upper(a.agent), 2) = left(z.agent, 2))
                                 THEN 'на точке другой агент этого бренда'
             ELSE 'ПЕРЕНЕСТИ'
           END AS itog0
      FROM z LEFT JOIN cb ON cb.inn = z.inn AND z.inn <> ''
),
p AS (
    SELECT p0.*,
           CASE WHEN itog0 = 'ПЕРЕНЕСТИ'
                 AND row_number() OVER (PARTITION BY itog0, agent, point_code ORDER BY id) > 1
                THEN 'повтор заявки' ELSE itog0 END AS itog
      FROM p0
),
ins AS (
    INSERT INTO attachments (point_code, point_name, agent_brand, agent, visit_day)
    SELECT point_code, name_cb, left(agent, 2), agent, den
      FROM p WHERE itog = 'ПЕРЕНЕСТИ'
    RETURNING 1
),
upd AS (
    UPDATE operator_requests r SET point_code = p.point_code
      FROM p
     WHERE p.id = r.id
       AND p.itog IN ('ПЕРЕНЕСТИ', 'уже прикреплена к этому агенту', 'повтор заявки')
    RETURNING 1
)
SELECT (SELECT count(*) FROM ins) AS prikrepleno_tochek,
       (SELECT count(*) FROM upd) AS zayavok_pomecheno;
