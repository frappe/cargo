SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT toStartOfInterval(ts, INTERVAL 15 MINUTE) AS time, resource_id AS host, concat(resource_id, ' ', service, ' ', level) AS series, count() AS value
FROM logs
WHERE resource_id IN (SELECT labels['machine'] FROM samples WHERE resource_id = 'cargo' AND metric = 'cargo_machine' AND labels['role'] IN ('storage', 'gateway') AND ts > now() - INTERVAL 7 DAY)
  AND level NOT IN ('info', 'debug') AND ts > now() - INTERVAL 7 DAY
GROUP BY time, host, series
)
