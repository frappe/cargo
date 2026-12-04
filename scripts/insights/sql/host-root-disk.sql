SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT time, series AS host, series, 100 * (1 - available / size) AS value
FROM (
  SELECT ts AS time, resource_id AS series,
    maxIf(value, metric = 'system_filesystem_available_bytes') AS available, maxIf(value, metric = 'system_filesystem_size_bytes') AS size
  FROM samples
  WHERE resource_id IN (SELECT labels['machine'] FROM samples WHERE resource_id = 'cargo' AND metric = 'cargo_machine' AND labels['role'] IN ('storage', 'gateway') AND ts > now() - INTERVAL 7 DAY)
    AND metric IN ('system_filesystem_available_bytes', 'system_filesystem_size_bytes') AND labels['mountpoint'] = '/' AND ts > now() - INTERVAL 7 DAY
  GROUP BY time, series
)
WHERE size > 0
)
