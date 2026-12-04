# Copyright (c) 2026, Aradhya-Tripathi and contributors
# For license information, please see license.txt

import botocore.session
import frappe
from botocore import xform_name
from frappe import _
from frappe.model.document import Document


class SignableOperation(Document):
	"""One S3 operation Cargo signs a URL for, the parameters a caller may set on it, and how
	long its URL stays valid."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		expiry_seconds: DF.Int
		operation: DF.Data
		parameters: DF.Data | None
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
	# end: auto-generated types

	@property
	def parameter_names(self) -> set[str]:
		return {name.strip() for name in (self.parameters or "").split(",") if name.strip()}

	def validate_operation(self) -> None:
		"""Refuse an operation S3 does not have, a parameter it does not take, a caller-set
		Bucket, or an expiry S3 would not honour."""
		operations = {xform_name(name): name for name in s3_model().operation_names}
		if self.operation not in operations:
			frappe.throw(_("Row {0}: S3 has no operation {1}.").format(self.idx, self.operation))

		inputs = s3_model().operation_model(operations[self.operation]).input_shape
		known = set(inputs.members) if inputs else set()
		if "Bucket" in self.parameter_names:
			frappe.throw(_("Row {0}: Cargo sets Bucket itself.").format(self.idx))
		if unknown := self.parameter_names - known:
			frappe.throw(
				_("Row {0}: {1} does not take {2}.").format(
					self.idx, self.operation, ", ".join(sorted(unknown))
				)
			)

		# A batch delete's keys travel in the body, which the URL does not sign.
		if self.operation == "delete_objects" and self.parameter_names:
			frappe.throw(
				_("Row {0}: delete_objects takes its keys in the body, not as parameters.").format(self.idx)
			)

		# S3 signatures last at most 7 days.
		if not 1 <= self.expiry_seconds <= 604800:
			frappe.throw(_("Row {0}: expiry must be between 1 and 604800 seconds.").format(self.idx))


def s3_model():
	return botocore.session.get_session().get_service_model("s3")
