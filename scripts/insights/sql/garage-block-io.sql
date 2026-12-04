SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
WITH deltas AS (
  SELECT ts, resource_id, metric, labels, value, lagInFrame(value) OVER w AS previous, lagInFrame(ts) OVER w AS previous_ts, row_number() OVER w AS position
  FROM samples
  WHERE metric IN ('garage_block_bytes_read', 'garage_block_bytes_written') AND ts > now() - INTERVAL 7 DAY - INTERVAL 15 MINUTE
  WINDOW w AS (PARTITION BY resource_id, metric, labels ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts AS time, resource_id AS host, concat(resource_id, if(metric = 'garage_block_bytes_read', ' read', ' write')) AS series,
  sum(if(value < previous, value, value - previous) * 1000 / dateDiff('millisecond', previous_ts, ts)) / 1048576 AS value
FROM deltas
WHERE position > 1 AND ts > now() - INTERVAL 7 DAY
GROUP BY time, host, series
)
