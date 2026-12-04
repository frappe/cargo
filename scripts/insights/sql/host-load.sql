SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT time, series AS host, series, load / cpus AS value
FROM (
  SELECT ts AS time, resource_id AS series,
    maxIf(value, metric = 'system_load_average') AS load, maxIf(value, metric = 'system_cpu_count') AS cpus
  FROM samples
  WHERE resource_id IN (SELECT labels['machine'] FROM samples WHERE resource_id = 'cargo' AND metric = 'cargo_machine' AND labels['role'] IN ('storage', 'gateway') AND ts > now() - INTERVAL 7 DAY)
    AND (metric = 'system_cpu_count' OR (metric = 'system_load_average' AND labels['window'] = '5m')) AND ts > now() - INTERVAL 7 DAY
  GROUP BY time, series
)
WHERE cpus > 0
)
