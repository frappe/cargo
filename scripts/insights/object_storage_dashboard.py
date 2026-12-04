from workbook import (
	MB_PER_SECOND,
	PERCENT,
	RED_LINE_AT_20,
	RED_LINE_AT_80,
	WHOLE,
	Dashboard,
	Workbook,
	dimension,
	line,
	measure,
	table,
)

OVERVIEW = [
	("healthy", "Cluster Healthy", WHOLE),
	("reporting_nodes", "Nodes Reporting", WHOLE),
	("storage_nodes_ok", "Storage Nodes Up", WHOLE),
	("connected_nodes", "Connected Nodes", WHOLE),
	("max_disk_used", "Fullest Disk", PERCENT),
	("requests_per_second", "S3 Requests / s", {"decimals": 2}),
	("errors_per_second", "S3 Errors / s", {"decimals": 3}),
	("latency_ms", "S3 Avg Latency", {"decimals": 0, "suffix": " ms"}),
	("max_cpu", "Busiest CPU", PERCENT),
	("max_memory", "Highest Memory", PERCENT),
]

NODES = table(
	rows=[
		dimension("cluster"),
		dimension("machine"),
		dimension("role"),
		dimension("node_id"),
		dimension("last_seen", "Datetime", "second"),
		dimension("last_restart", "Datetime", "second"),
	],
	values=[
		measure("Reporting", "reporting"),
		measure("Restarts 7d", "restarts_7d"),
		measure("Missed Scrapes 7d", "missed_scrapes_7d"),
		measure("Seen Disconnected 7d", "disconnects_7d"),
	],
	order_by="Restarts 7d",
)

CLUSTERS = table(
	rows=[dimension("cluster")],
	values=[
		measure("Healthy", "healthy", "min"),
		measure("Available", "available", "min"),
		measure("Storage Nodes OK", "storage_nodes_ok", "min"),
		measure("Storage Nodes", "storage_nodes"),
		measure("Partitions Quorum", "partitions_quorum", "min"),
		measure("Partitions", "partitions"),
		measure("Connected Nodes", "connected_nodes", "min"),
		measure("Known Nodes", "known_nodes"),
		measure("Reporting Machines", "reporting_machines"),
	],
)

DISK_USAGE = table(
	rows=[dimension("cluster"), dimension("machine"), dimension("role"), dimension("volume")],
	values=[
		measure("Total GB", "total_gb"),
		measure("Free GB", "free_gb", "min"),
		measure("Used %", "used_percent"),
	],
	order_by="Used %",
)

NODE_EVENTS = table(
	rows=[
		dimension("ts", "Datetime", "second"),
		dimension("machine"),
		dimension("role"),
		dimension("event"),
		dimension("detail"),
	],
	values=[{**measure("Events", "count", "count"), "data_type": "Integer"}],
	order_by="ts",
)

MACHINES = table(
	rows=[
		dimension("cluster"),
		dimension("machine"),
		dimension("role"),
		dimension("last_seen", "Datetime", "second"),
	],
	values=[
		measure("CPU %", "cpu_percent"),
		measure("Memory %", "memory_percent"),
		measure("Load / Core", "load_per_core"),
		measure("Root Disk %", "root_disk_percent"),
		measure("In MB/s", "received_mb"),
		measure("Out MB/s", "sent_mb"),
	],
	number_formats={
		"CPU %": PERCENT,
		"Memory %": PERCENT,
		"Load / Core": {"decimals": 2},
		"Root Disk %": PERCENT,
		"In MB/s": {"decimals": 3},
		"Out MB/s": {"decimals": 3},
	},
)

LOAD_LINE_AT_1 = [{"axis": "y", "value": 1, "label": "1", "color": "#e03636", "dashed": True}]


GARAGE_LOGS = table(
	rows=[
		dimension("last_seen", "Datetime", "second"),
		dimension("host"),
		dimension("service"),
		dimension("level"),
		dimension("message"),
	],
	values=[measure("Count", "count", "sum")],
	order_by="last_seen",
)

TIME_SERIES = [
	"s3-errors", "rpc-errors", "garage-log-volume", "resync", "connected-nodes", "host-cpu", "host-memory", "host-load",
	"host-root-disk", "garage-disk-used", "host-disk", "garage-block-io", "host-network", "s3-latency", "s3-requests",
	"host-iowait",
]  # fmt: skip
PERIOD_COLUMNS = dict.fromkeys(TIME_SERIES, "time") | {"garage-logs": "last_seen", "node-events": "ts"}
MACHINE_COLUMNS = dict.fromkeys(TIME_SERIES, "host") | {
	"garage-logs": "host",
	"machines": "machine",
	"nodes": "machine",
	"node-events": "machine",
	"disk-usage": "machine",
}


def add_object_storage_dashboard(workbook: Workbook) -> None:
	"""Garage cluster health and errors, node failures, the machines it runs on, disk, network and S3 latency."""
	dashboard = Dashboard(workbook, "Cargo - Object Storage", "cargo-object-storage")
	chart = dashboard.chart

	dashboard.filter("Period", "Datetime", "calendar", "within", PERIOD_COLUMNS, "last 24 hours")
	dashboard.filter("Machine", "String", "type", "=", MACHINE_COLUMNS)

	dashboard.heading("Now")
	dashboard.numbers(
		"overview",
		"Overview",
		OVERVIEW,
		"Health is the worst across nodes over the last 15 minutes. S3 covers the last 15 minutes, CPU the last 5.",
	)

	dashboard.heading("Errors")
	chart("s3-errors", "S3 Errors / s", "Line", line("err/s", "errors / s", {"decimals": 3}, "sum"),
		"Errors per second by status code and endpoint. Empty means no errors.")  # fmt: skip
	chart("rpc-errors", "RPC Errors and Timeouts / s", "Line", line("per s", "per s", {"decimals": 2}, "sum"),
		"Failed and timed out calls between Garage nodes, per second. Should stay at 0.")  # fmt: skip
	chart("garage-log-volume", "Warnings and Errors", "Line", line("Lines", "lines", WHOLE, "sum"),
		"Log lines above info from each node, per 15 minutes, by service and level.")  # fmt: skip
	chart("resync", "Resync Queue / Errored Blocks", "Line", line("Blocks", "blocks", WHOLE),
		"Blocks waiting to be copied between nodes, and blocks that failed. Errored should stay at 0.")  # fmt: skip
	chart("garage-logs", "Recent Warnings and Errors", "Table", GARAGE_LOGS,
		"Distinct warning and error lines of each node, last 7 days. Timestamps are masked so repeats group.", width=20)  # fmt: skip

	dashboard.heading("Node Failures")
	chart("nodes", "Nodes", "Table", NODES,
		"Each Garage node, whether it sent its last minute, and its trouble over the last 7 days.", width=20, height=9)  # fmt: skip
	chart("node-events", "Node Events", "Table", NODE_EVENTS,
		"Restarts, missed minutes, peer disconnects and cluster-unhealthy minutes, last 7 days.")  # fmt: skip
	chart("connected-nodes", "Connected Nodes", "Line", line("Connected", "nodes", WHOLE),
		"Peers each node can see. A dip on one node only shows which link broke.")  # fmt: skip
	chart("clusters", "Clusters", "Table", CLUSTERS,
		"Latest Garage cluster state per object storage cluster.", width=20, height=6)  # fmt: skip

	dashboard.heading("Machines")
	chart("machines", "Machines", "Table", MACHINES,
		"Latest metrics of each Garage machine. CPU and network cover the last 5 minutes.", width=20, height=9)  # fmt: skip
	chart("host-cpu", "CPU Busy", "Line", line("CPU", "%", PERCENT, max=100, reference_lines=RED_LINE_AT_80),
		"Share of CPU time not idle and not waiting on disk, per machine.")  # fmt: skip
	chart("host-memory", "Memory Used", "Line", line("Memory", "%", PERCENT, max=100, reference_lines=RED_LINE_AT_80),
		"Memory in use (total minus available), per machine.")  # fmt: skip
	chart("host-load", "Load per Core", "Line", line("Load", "per core", {"decimals": 2}, reference_lines=LOAD_LINE_AT_1),
		"5 minute load average divided by CPU count. Above 1 means work is queuing.")  # fmt: skip
	chart("host-root-disk", "Root Disk Used", "Line", line("Used", "%", PERCENT, max=100, reference_lines=RED_LINE_AT_80),
		"Root filesystem used share, per machine.")  # fmt: skip

	dashboard.heading("Disk")
	chart("garage-disk-used", "Garage Disk Used", "Line", line("Used", "%", PERCENT, max=100, reference_lines=RED_LINE_AT_80),
		"Garage data volume used share per node.")  # fmt: skip
	chart("disk-usage", "Disk Usage", "Table", DISK_USAGE,
		"Latest disk usage per machine and Garage volume.")  # fmt: skip
	chart("host-disk", "Disk I/O", "Line", line("MB/s", "MB / s", MB_PER_SECOND),
		"MB per second read from and written to the machine disk.")  # fmt: skip
	chart("garage-block-io", "Garage Block I/O", "Line", line("MB/s", "MB / s", MB_PER_SECOND, "sum"),
		"MB per second Garage read from and wrote to its data blocks, per node.")  # fmt: skip
	chart("host-iowait", "Disk Wait", "Line", line("Wait", "%", PERCENT, max=100, reference_lines=RED_LINE_AT_20),
		"Share of CPU time spent waiting on disk, per machine. High wait with low MB/s means the disk is saturated by small synced writes.",
		width=20)  # fmt: skip

	dashboard.heading("Network")
	chart("host-network", "Network", "Line", line("MB/s", "MB / s", MB_PER_SECOND),
		"MB per second received (in) and sent (out), per machine.", width=20)  # fmt: skip

	dashboard.heading("Latency")
	chart("s3-latency", "S3 Avg Latency", "Line", line("Latency", "ms", {"decimals": 0, "suffix": " ms"}, "avg"),
		"Average request time by endpoint. Gaps mean no requests to that endpoint.")  # fmt: skip
	chart("s3-requests", "S3 Requests / s", "Line", line("req/s", "requests / s", {"decimals": 2}, "sum"),
		"Requests per second by S3 endpoint, between Garage scrapes (every minute).")  # fmt: skip
