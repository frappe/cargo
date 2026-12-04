SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT ts AS time, resource_id AS host, resource_id AS series, max(value) AS value
FROM samples
WHERE metric = 'garage_cluster_connected_nodes' AND ts > now() - INTERVAL 7 DAY
GROUP BY time, host, series
)
