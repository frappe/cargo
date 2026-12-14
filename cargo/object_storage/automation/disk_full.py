from __future__ import annotations

import json
import math
import typing
from dataclasses import dataclass
from datetime import datetime, timedelta

import frappe
from frappe import _

from cargo.client_models import STORAGE
from cargo.object_storage.doctype.object_storage_cluster.utils import (
	ensure_no_running_pipeline,
	get_running_pipeline,
)
from cargo.object_storage.health.live import history_file

if typing.TYPE_CHECKING:
	from cargo.cargo.doctype.cargo_settings.cargo_settings import CargoSettings
	from cargo.object_storage.doctype.object_storage_cluster.object_storage_cluster import (
		ObjectStorageCluster,
	)


class DiskAtMaxCapacityError(frappe.ValidationError):
	"""The storage disks are already at the max size, so a node must be added by hand."""


@dataclass(frozen=True)
class Sample:
	"""A single reading of a node's storage usage."""

	timestamp: datetime
	used_bytes: int
	total_bytes: int


@dataclass(frozen=True)
class Extention:
	"""A single change to a node machine's capacity."""

	timestamp: datetime
	old: int
	new: int


class GrowStorageNodeDisks:
	"""Grows a cluster's storage disks in lockstep: Garage's capacity is its smallest disk."""

	def __init__(self, cluster: ObjectStorageCluster) -> None:
		self.cluster = cluster

	@property
	def settings(self) -> CargoSettings:
		return frappe.get_cached_doc("Cargo Settings")

	@property
	def storage_machines(self) -> list[dict]:
		return frappe.get_all(
			"Machine",
			filters={
				"reference_doctype": self.cluster.doctype,
				"reference_name": self.cluster.name,
				"role": STORAGE,
				"status": "Running",
				"provider": "Atlas",
			},
			fields=["name", "disk_size_gb"],
		)

	def grow(self) -> None:
		if not self.settings.max_storage_node_disk:
			frappe.throw(_("Set Max Storage Node Disk in Cargo Settings before growing storage disks."))

		ensure_no_running_pipeline(self.cluster)

		last_extention = self.get_last_extention()
		if last_extention and frappe.utils.now_datetime() - last_extention.timestamp < timedelta(
			hours=self.settings.storage_disk_min_hours_between_growth
		):
			frappe.throw("The cluster's disks were grown recently. Please wait before growing them again.")

		current_gb = min((machine["disk_size_gb"] for machine in self.storage_machines), default=0)
		if current_gb >= self.settings.max_storage_node_disk:
			raise DiskAtMaxCapacityError(
				_("The cluster's disks are already at {0}. Please add another node.").format(
					self.settings.max_storage_node_disk
				)
			)

		disk_size_gb = self.get_required_disk_size()
		if disk_size_gb <= current_gb:
			frappe.throw(
				_(
					"The required disk size is {0} GB, but every storage disk is already {1} GB. "
					"Check First Disk Growth and Predict Disk Usage Hours in Cargo Settings."
				).format(disk_size_gb, current_gb)
			)

		self.cluster._grow_storage_disks.run_as_pipeline(disk_size_gb)

	def get_samples(self) -> list[Sample]:
		"""Usage readings of the fullest storage node, oldest first, from LiveHealth's log."""
		path = history_file()
		if not path.exists():
			return []

		machines = {machine["name"] for machine in self.storage_machines}
		samples_by_machine: dict[str, list[Sample]] = {}
		for line in path.read_text().splitlines():
			try:
				entry = json.loads(line)
			except json.JSONDecodeError:
				# A line torn by a crash mid-write; the rest of the log is still good.
				continue

			if entry.get("cluster") != self.cluster.name:
				continue

			for node in entry.get("nodes") or []:
				tags = (node.get("role") or {}).get("tags") or []
				partition = node.get("dataPartition") or {}
				if not tags or tags[0] not in machines or not partition.get("total"):
					continue

				sample = Sample(
					timestamp=datetime.fromisoformat(entry["timestamp"]),
					used_bytes=partition["total"] - partition["available"],
					total_bytes=partition["total"],
				)
				samples_by_machine.setdefault(tags[0], []).append(sample)

		if not samples_by_machine:
			return []

		# Fullest by its latest reading, as a share of its own disk.
		return max(
			samples_by_machine.values(),
			key=lambda samples: samples[-1].used_bytes / samples[-1].total_bytes,
		)

	def get_required_disk_size(self) -> int:
		"""Disk size in GB: double the last growth, or what the fullest node needs Predict Disk
		Usage Hours ahead to keep the degraded free space, whichever is larger. Uneven disks
		mean an earlier growth was refused on some nodes, so that growth is finished first."""
		sizes = [machine["disk_size_gb"] for machine in self.storage_machines]
		current_gb = max(sizes, default=0)
		if current_gb > min(sizes, default=0):
			return min(current_gb, self.settings.max_storage_node_disk)

		last_extention = self.get_last_extention()
		if last_extention:
			doubled_gb = current_gb + 2 * (last_extention.new - last_extention.old)
		else:
			doubled_gb = current_gb + math.ceil(
				current_gb * self.settings.first_storage_disk_growth_percent / 100
			)

		keep_free = self.settings.disk_degraded_percent / 100
		# Already gets the fullest node, so the prediction is for that one.
		samples = [
			(sample.timestamp.timestamp(), sample.used_bytes, sample.total_bytes)
			for sample in self.get_samples()
		]
		used_bytes = predict_linear(samples, self.settings.storage_disk_predict_hours * 3600)
		predicted_gb = math.ceil(used_bytes / (1 - keep_free) / 1024**3)

		return min(max(doubled_gb, predicted_gb), self.settings.max_storage_node_disk)

	def get_last_extention(self) -> Extention | None:
		"""The latest disk growth of the storage machine with the smallest disk."""
		machines = self.storage_machines
		if not machines:
			return None

		smallest = min(machines, key=lambda machine: machine["disk_size_gb"])
		# Newest first: the latest version may change other fields, so walk back to a disk change.
		versions = frappe.get_all(
			"Version",
			filters={
				"ref_doctype": "Machine",
				"docname": smallest["name"],
				"data": ("like", "%disk_size_gb%"),
			},
			fields=["data", "creation"],
			order_by="creation desc",
		)
		for version in versions:
			for field, old, new in json.loads(version["data"]).get("changed") or []:
				if field != "disk_size_gb":
					continue

				# Versions store values as text. A growth only: setting the size first is not one.
				old, new = int(old or 0), int(new or 0)
				if old and new > old:
					return Extention(timestamp=version["creation"], old=old, new=new)

		return None


def increase_disk_size_if_required() -> None:
	"""Grow the active cluster's storage disks once the fullest is below the degraded free space."""
	cluster_name = frappe.db.get_value("Object Storage Cluster", {"status": "Active"})
	if not cluster_name:
		return

	cluster: ObjectStorageCluster = frappe.get_doc("Object Storage Cluster", cluster_name)
	if get_running_pipeline(cluster):
		return

	if any(node.status == "Pending" for node in cluster.storage_nodes):
		return

	grower = GrowStorageNodeDisks(cluster)
	samples = grower.get_samples()
	if not samples:
		return

	free_ratio = 1 - samples[-1].used_bytes / samples[-1].total_bytes
	if free_ratio < grower.settings.disk_degraded_percent / 100:
		grower.grow()


def predict_linear(samples: list[tuple[float, int, int]], seconds_ahead: float) -> float:
	"""Used bytes `seconds_ahead` past the last sample, on the least-squares line."""
	if len(samples) < 2:
		return samples[-1][1] if samples else 0

	count = len(samples)
	mean_x = sum(sample[0] for sample in samples) / count
	mean_y = sum(sample[1] for sample in samples) / count
	spread = sum((sample[0] - mean_x) ** 2 for sample in samples)
	if not spread:
		return mean_y

	slope = sum((sample[0] - mean_x) * (sample[1] - mean_y) for sample in samples) / spread
	return mean_y + slope * (samples[-1][0] + seconds_ahead - mean_x)
