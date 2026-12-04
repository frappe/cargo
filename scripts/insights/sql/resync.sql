SELECT * REPLACE (time + toIntervalSecond(timeZoneOffset(toTimeZone(time, 'Asia/Kolkata'))) AS time) FROM (
SELECT ts AS time, resource_id AS host, concat(resource_id, if(metric = 'garage_block_resync_queue_length', ' queue', ' errored')) AS series, max(value) AS value
FROM samples
WHERE metric IN ('garage_block_resync_queue_length', 'garage_block_resync_errored_blocks') AND ts > now() - INTERVAL 7 DAY
GROUP BY time, host, series
)
