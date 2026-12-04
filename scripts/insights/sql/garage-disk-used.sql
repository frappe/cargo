SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT ts AS time, resource_id AS host, resource_id AS series, 100 * (1 - maxIf(value, metric = 'garage_local_disk_avail') / maxIf(value, metric = 'garage_local_disk_total')) AS value
FROM samples
WHERE metric IN ('garage_local_disk_avail', 'garage_local_disk_total') AND labels['volume'] = 'data' AND ts > now() - INTERVAL 7 DAY
GROUP BY time, host, series
)
