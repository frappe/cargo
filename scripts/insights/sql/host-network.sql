SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
WITH totals AS (
  SELECT resource_id AS machine, metric, ts, sum(value) AS value
  FROM samples
  WHERE resource_id IN (SELECT labels['machine'] FROM samples WHERE resource_id = 'cargo' AND metric = 'cargo_machine' AND labels['role'] IN ('storage', 'gateway') AND ts > now() - INTERVAL 7 DAY)
    AND metric IN ('system_network_receive_bytes_total', 'system_network_transmit_bytes_total') AND ts > now() - INTERVAL 7 DAY - INTERVAL 10 MINUTE
  GROUP BY machine, metric, ts
),
deltas AS (
  SELECT machine, metric, ts, value, lagInFrame(value) OVER w AS previous, lagInFrame(ts) OVER w AS previous_ts, row_number() OVER w AS position
  FROM totals
  WINDOW w AS (PARTITION BY machine, metric ORDER BY ts ROWS BETWEEN 1 PRECEDING AND CURRENT ROW)
)
SELECT ts AS time, machine AS host, concat(machine, if(metric = 'system_network_receive_bytes_total', ' in', ' out')) AS series,
  if(value < previous, value, value - previous) / dateDiff('millisecond', previous_ts, ts) * 1000 / 1048576 AS value
FROM deltas
WHERE position > 1 AND ts > now() - INTERVAL 7 DAY
)
