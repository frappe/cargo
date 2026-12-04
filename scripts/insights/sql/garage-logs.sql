SELECT * REPLACE (last_seen + toIntervalSecond(timeZoneOffset(toTimeZone(last_seen, 'Asia/Kolkata'))) AS last_seen) FROM (
SELECT max(ts) AS last_seen, resource_id AS host, service, level,
  substring(replaceRegexpAll(splitByChar('\n', message)[1], '\\d{4}-\\d{2}-\\d{2}[ T][0-9:.,]+Z?', '…'), 1, 300) AS message,
  count() AS count
FROM logs
WHERE resource_id IN (SELECT labels['machine'] FROM samples WHERE resource_id = 'cargo' AND metric = 'cargo_machine' AND labels['role'] IN ('storage', 'gateway') AND ts > now() - INTERVAL 7 DAY)
  AND level NOT IN ('info', 'debug') AND ts > now() - INTERVAL 7 DAY
GROUP BY host, service, level, message
ORDER BY last_seen DESC
LIMIT 500
)
