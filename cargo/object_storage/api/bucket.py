import frappe
from frappe import _

from cargo.auth import verify_token
from cargo.object_storage import signed_urls
from cargo.object_storage.doctype.bucket.bucket import Bucket
from cargo.object_storage.models import (
	AllowedOriginsResponse,
	BucketCredentials,
	BucketUsageResponse,
	CreateBucketResponse,
	DeleteBucketResponse,
	RemoveKeyResponse,
	RotateCredentialsResponse,
	SetQuotaResponse,
	SignedUrlResponse,
)


def check_region(region: str) -> None:
	"""One Cargo serves one region, so a call naming another is refused rather than answered
	from this one."""
	own = frappe.db.get_single_value("Cargo Settings", "region", cache=True)
	if region != own:
		frappe.throw(
			_("This Cargo serves region {0}, not {1}.").format(own or "(none)", region),
			frappe.PermissionError,
		)


def serving_cluster() -> str:
	"""The cluster a new bucket goes on. Named here rather than defaulted on the record, so
	the choice stays visible at the one call that makes it."""
	serving = frappe.get_all(
		"Object Storage Cluster", filters={"status": "Active", "health": ("!=", "Critical")}, pluck="name"
	)
	if not serving:
		frappe.throw(_("No object storage cluster here is serving."))

	# If we have more than one bucket cluster we need to pass the cluster or smarter logic to get the right one.
	if len(serving) > 1:
		frappe.throw(_("This region has more than one serving cluster: {0}.").format(", ".join(serving)))

	return serving[0]


def bucket_for(name: str, region: str) -> Bucket:
	"""The record for a bucket this Cargo keeps, or a not-found for one it does not."""
	check_region(region)

	# These routes run as Guest, and Frappe answers a Guest's missing document with a 403.
	if not frappe.db.exists("Bucket", name):
		frappe.throw(_("Bucket {0} not found.").format(name), frappe.DoesNotExistError)

	# Row locked until commit, so an overlapping call loads this one's saved keys.
	return frappe.get_doc("Bucket", name, for_update=True)


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def create_bucket(name: str, region: str, tags: dict[str, str] | None = None) -> dict:
	"""A bucket and the first key that opens it. The secret is handed back here and nowhere
	else: Cargo keeps no copy a caller can read back. Tags stay on the record, not in Garage."""
	check_region(region)
	bucket: Bucket = frappe.get_doc(
		{
			"doctype": "Bucket",
			"bucket_name": name,
			"cluster": serving_cluster(),
			"tags": [{"key": key, "value": value} for key, value in (tags or {}).items()],
		}
	)
	try:
		bucket.insert(ignore_permissions=True)
	except Exception:
		bucket.discard_provisioned()
		raise

	credential = bucket.bucket_credentials[0]
	return CreateBucketResponse(
		name=name,
		region=region,
		credentials=BucketCredentials(
			# Frappe masks the field once it is encrypted, so the secret is read back out.
			access_key=credential.access_key,
			secret_access_key=credential.get_password("secret_access_key"),
		),
	).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def delete_bucket(name: str, region: str) -> dict:
	"""Drop a bucket and its keys. Garage refuses a non-empty bucket, so objects are safe."""
	bucket_for(name, region).delete(ignore_permissions=True)

	return DeleteBucketResponse(name=name, region=region).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def add_credentials(name: str, region: str) -> dict:
	"""One more key for this bucket. The others keep working. Returned once."""
	bucket = bucket_for(name, region)
	# verify_token authenticated the caller, but the request still runs as Guest.
	credentials = bucket.add_key(ignore_permissions=True)

	return RotateCredentialsResponse(name=name, region=region, credentials=credentials).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def rotate_credentials(name: str, region: str, access_key: str) -> dict:
	"""A new key for this bucket, and the end of the one it replaces. Returned once."""
	bucket = bucket_for(name, region)
	# verify_token authenticated the caller, but the request still runs as Guest.
	credentials = bucket.rotate_key(access_key, ignore_permissions=True)

	return RotateCredentialsResponse(name=name, region=region, credentials=credentials).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def remove_credentials(name: str, region: str, access_key: str) -> dict:
	"""Take one key out of service. The bucket, its objects and its other keys stay."""
	bucket = bucket_for(name, region)
	# verify_token authenticated the caller, but the request still runs as Guest.
	bucket.remove_key(access_key, ignore_permissions=True)

	return RemoveKeyResponse(name=name, region=region, access_key=access_key).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def get_usage(name: str, region: str) -> dict:
	"""What this bucket holds, against its caps. A counter read, not a scan."""
	return BucketUsageResponse(name=name, region=region, usage=bucket_for(name, region).get_usage()).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def set_quota(name: str, size_gib: int, region: str, max_objects: int) -> dict:
	"""This buckets quota in GIB and object count."""
	if size_gib < 0 or max_objects < 0:
		frappe.throw(_("A bucket quota cannot be negative. Zero lifts the cap."))

	bucket = bucket_for(name, region)
	bucket.max_size_gib = size_gib
	bucket.max_objects = max_objects
	bucket.save(ignore_permissions=True)

	return SetQuotaResponse(name=name, region=region, size_gib=size_gib).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def get_allowed_origins(name: str, region: str) -> dict:
	"""The websites that may call this bucket from a browser. The Central dashboard always may."""
	bucket = bucket_for(name, region)

	return AllowedOriginsResponse(name=name, region=region, allowed_origins=bucket.origins).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def set_allowed_origins(name: str, region: str, origins: list[str]) -> dict:
	"""Replace the websites that may call this bucket from a browser. An empty list leaves the
	Central dashboard alone."""
	bucket = bucket_for(name, region)
	bucket.set("allowed_origins", [{"origin": origin} for origin in origins])
	bucket.save(ignore_permissions=True)

	return AllowedOriginsResponse(name=name, region=region, allowed_origins=bucket.origins).asdict()


# nosemgrep: guest-whitelisted-method -- verify_token authenticates the caller below.
@frappe.whitelist(allow_guest=True, methods=["POST"])
@verify_token
def get_signed_url(
	name: str, region: str, endpoint_url: str, operation: str, params: dict | None = None
) -> dict:
	"""A short-lived S3 URL for one list, read, upload or batch delete on this bucket, signed
	with a key Cargo holds."""
	url = signed_urls.get_signed_url(bucket_for(name, region), region, endpoint_url, operation, params or {})

	return SignedUrlResponse(name=name, region=region, operation=operation, url=url).asdict()
