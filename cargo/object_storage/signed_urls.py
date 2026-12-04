from __future__ import annotations

import typing
from urllib.parse import urlsplit

import boto3
import frappe
from botocore.auth import S3SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.config import Config
from botocore.credentials import Credentials
from frappe import _

if typing.TYPE_CHECKING:
	from cargo.object_storage.doctype.bucket.bucket import Bucket
	from cargo.object_storage.doctype.signable_operation.signable_operation import SignableOperation


def get_signed_url(bucket: Bucket, region: str, endpoint_url: str, operation: str, params: dict) -> str:
	"""A short-lived S3 URL for one operation on `bucket`, signed with a key Cargo holds. The
	caller makes the request itself, so no secret and no object passes through Cargo."""
	allowed = get_signable_operation(operation)
	if unknown := set(params) - allowed.parameter_names:
		frappe.throw(_("{0} does not take {1}.").format(operation, ", ".join(sorted(unknown))))
	if not bucket.bucket_credentials:
		frappe.throw(_("Bucket {0} has no key.").format(bucket.bucket_name))

	credential = bucket.bucket_credentials[0]
	credentials = Credentials(credential.access_key, credential.get_password("secret_access_key"))
	endpoint_url = validate_endpoint_url(endpoint_url)
	if operation == "delete_objects":
		return sign_batch_delete(
			credentials, region, f"{endpoint_url}/{bucket.bucket_name}?delete", allowed.expiry_seconds
		)

	client = boto3.client(
		"s3",
		endpoint_url=endpoint_url,
		aws_access_key_id=credentials.access_key,
		aws_secret_access_key=credentials.secret_key,
		region_name=region,
		config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
	)

	return client.generate_presigned_url(
		operation,
		Params={**params, "Bucket": bucket.bucket_name},
		ExpiresIn=allowed.expiry_seconds,
	)


def get_signable_operation(operation: str) -> SignableOperation:
	"""The Cargo Settings row that lets a caller sign `operation`, or a refusal."""
	for row in frappe.get_cached_doc("Cargo Settings").signable_operations:
		if row.operation == operation:
			return row

	frappe.throw(_("Cargo does not sign {0}.").format(operation))


def sign_batch_delete(credentials: Credentials, region: str, url: str, expires_in: int) -> str:
	"""boto3 cannot presign a request with a body. The caller POSTs the S3 `<Delete>` body, up to
	1000 keys, to this URL; the body is not signed, so the URL deletes any key in the bucket."""
	request = AWSRequest(method="POST", url=url)
	S3SigV4QueryAuth(credentials, "s3", region, expires=expires_in).add_auth(request)

	return request.url


def validate_endpoint_url(endpoint_url: str) -> str:
	"""The region's public S3 gateway. A URL is signed for its host, so it must be the one the caller uses."""
	url = urlsplit(endpoint_url or "")
	if url.scheme not in ("http", "https") or not url.netloc or url.path not in ("", "/"):
		frappe.throw(_("{0} is not an S3 endpoint URL.").format(endpoint_url))

	return f"{url.scheme}://{url.netloc}"
