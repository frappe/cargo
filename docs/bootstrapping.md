# Set up a Cargo host

## Purpose

Cargo runs on one virtual machine in each Atlas region. Atlas creates the virtual machine, installs Cargo, and publishes the Cargo route through the regional Proxy.

```text
Atlas SSH ----------------------> Cargo public IPv4
cargo.<wildcard-domain> -> Proxy -> Cargo mesh IPv6
cargo-pilot.<wildcard-domain> -> Proxy -> Cargo mesh IPv6
```

The public IPv4 address is for SSH and operations. The Proxy route must use the WireGuard mesh IPv6 address.

## Requirements

Atlas must have an Active Proxy Server, an Available Virtual Machine Image, and an unattached Allocated Metal Server IP Address. Atlas Settings must contain the region values, wildcard domain, public SSH key, Proxy cluster password, and JSON Web Token signing key.

## Atlas provisioning

Open the Cargo Server Single DocType and select Provision. Select the image and public IPv4 address. Confirm the default size or enter another size.

Atlas creates a privileged tenant `0` virtual machine with `uplink` egress. Atlas waits for SSH on the public IPv4 address and runs `atlas/scripts/install-cargo.sh` with a synchronous SSH Task.

Atlas generates the site password, Pilot admin password, Atlas token, and Proxy token immediately before installation. The SSH Task stores the environment and command output for operator visibility.

After installation, Atlas maps the `cargo` and `cargo-pilot` sites to the virtual machine mesh IPv6 address. Atlas then checks `https://cargo.<wildcard-domain>/api/method/ping` through the Proxy. The Cargo Server becomes Active only after this request returns `pong`.

## Manual installation

Use `setup.sh` when you must test or install Cargo without the Atlas provisioning action.

```bash
PILOT_ADMIN_PASSWORD=... \
SITE_PASSWORD=... \
ADMIN_DOMAIN=cargo-pilot.example.com \
SITE=cargo.example.com \
CENTRAL_URL=https://central.invalid \
JWKS_URL=https://atlas.example.com/api/atlas/jwks.json \
ATLAS_URL=https://atlas.example.com \
ATLAS_TOKEN=... \
ATLAS_TENANT_ID=0 \
WILDCARD_DOMAIN=example.com \
CARGO_URL=https://cargo.example.com \
CENTRAL_WEBHOOK_SECRET=not-configured \
REGION=blr \
REGION_ID=3 \
./setup.sh
```

`setup.sh` refuses to start when a required value is empty. Both passwords must contain at least eight characters, an uppercase letter, a lowercase letter, a number, and a symbol.

The installation contract has these values:

| Variable | Purpose |
|---|---|
| `PILOT_ADMIN_PASSWORD` | Password for the Pilot administration site. |
| `SITE_PASSWORD` | Password for the Cargo Frappe Administrator. |
| `SITE` | Cargo site name and public domain. |
| `ADMIN_DOMAIN` | Pilot administration domain. Atlas uses `cargo-pilot.<wildcard-domain>`. |
| `ATLAS_URL` | Atlas base URL. |
| `ATLAS_TOKEN` | Encrypted bearer token for the Atlas tenant API. |
| `ATLAS_TENANT_ID` | Atlas tenant. The regional Cargo service uses `0`. |
| `WILDCARD_DOMAIN` | Regional wildcard domain used for public service routes. |
| `JWKS_URL` | Atlas merged JSON Web Key Set route. |
| `CARGO_URL` | Public Cargo URL through the Proxy. |
| `REGION` and `REGION_ID` | Atlas region name and numeric region ID. |
| `CENTRAL_URL` | Central URL. Atlas uses `https://central.invalid` until this interface is available. |
| `CENTRAL_WEBHOOK_SECRET` | Central webhook secret. Atlas uses `not-configured` until this interface is available. |
| `LETSENCRYPT_EMAIL` | Optional. The Let's Encrypt account email for service certificates. Atlas sends the email from Atlas Settings. Without it, set Cargo Settings `letsencrypt_email` before Cargo issues a certificate. |

## Installation operation

The script creates a `frappe` system user, installs Pilot, creates the bench and site, installs Cargo, deploys the workload, and restarts its workers. The Cargo install hook writes the configuration to Cargo Settings and completes the Frappe setup wizard. It also sets System Settings `dormant_days` to 0. Frappe pauses the scheduler of a site under a Frappe Cloud domain, such as `frappe.cloud` or `frappe.dev`, when no user signs in for that many days. Nobody signs in to Cargo, and its scheduled jobs build and repair the region.

Cargo Settings stores `atlas_token` and `central_webhook_secret` as encrypted Password fields. Cargo reads these values with `get_password` when it makes an authenticated request.

Set `CI` to make the install hook skip configuration. Use this only when CI installs the app without service endpoints.

## Domains

The Cargo site and Pilot administration site listen on plain HTTP port 80 inside the virtual machine. The regional Proxy terminates public TLS and forwards traffic to the mesh IPv6 address.

The existing regional wildcard DNS record covers `cargo.<wildcard-domain>` and `cargo-pilot.<wildcard-domain>`. Do not create direct A records for these domains.

## Service domains

Before setup installs Garage or datum on a machine, it installs auditd with the rules in `cargo/conf/auditd/install.sh`. Each Pilot image build runs the same script, as [Pilot images](image.md) explains. auditd records changes to accounts, sudo, sshd, time, the hostname, AppArmor and kernel modules, and each command that a logged-in user runs. The rules are not locked, so a later run can change them without a reboot. Garage setup runs only on a machine that has not joined, so a node that joined earlier does not get auditd from **Set Up Again**. The datum host gets it on each setup.

The object storage gateway and the datum host each get a public IPv4 from Atlas and run nginx. Before it installs nginx, setup gets the service's **Service Certificate** (`object-storage` or `telemetry`) from Let's Encrypt over dns-01, with the challenge TXT records set through Atlas, and copies it to `/etc/nginx/tls/<name>.crt` and `.key` on each machine. Set **Let's Encrypt Email** in Cargo Settings first; the ACME account key is created on the first issue. A daily job re-issues each certificate within 30 days of expiry, then copies it to every machine of its Active service and reloads nginx; a certificate that is not due is left alone, so a machine that missed the copy keeps the old certificate until **Set Up Again** copies it. A failed issue or renewal marks the certificate Failed and is in the Error Log. After nginx is installed, setup asks Atlas to point `s3-svc` and `s3-admin-svc` at every gateway, and `telemetry-svc` and `telemetry-read-svc` at the datum host. Each name gets an A record for the public IPv4, and its `internal-` name gets an AAAA record for the mesh address, which tenant VMs use. Both VMs are privileged, so tenant VMs can reach them over the mesh. Setup also replaces each VM's Atlas firewall: it admits TCP 80, TCP 443 and ICMP from any address, and all traffic from tenant-0 VMs in the region. Setup marks the service Active only once its domains answer over HTTPS, and Failed when they do not. To publish the records again without a full setup, select **Update DNS Records** on the Object Storage Cluster or the Datum Server.

Cargo permits only one Active Object Storage Cluster. Other cluster records can remain for archival history, but setup stops while another cluster is Active.

A host builds its own cluster when the site config holds `default_storage_cluster_config`. Without that key, an operator builds it from the desk. Read [object storage](object-storage.md).

## Authentication

Cargo calls Atlas with `Authorization: Bearer <atlas_token>` and `X-Tenant-ID: 0`. The token has audience `atlas-admin:<region-id>`, subject `cargo`, scope `*`, tenant `0`, and a 365-day lifetime.

Cargo installs datum with `DATUM_JWKS_URL` set to `<cargo_url>/api/method/cargo.api.jwks.get_jwks` and `DATUM_REGION_ID` from Cargo Settings, written to `/etc/datum.env`. That key set is the set at `jwks_url` and the Cargo signing key. Datum verifies against it, and requires the audience `atlas-datum:<region-id>`, so a pilot in another region cannot write to this region's telemetry. Without either variable datum answers 401 to everything, and the installer refuses to run.

Cargo signs the Datum tokens of its region's services with its own Ed25519 key. Cargo creates the key at install, or with `bench migrate`, and keeps it in Cargo Settings. Its key ID starts with `cargo:<region-id>:`. The Cargo site sends as `cargo`. The Pilot of the Cargo VM, the object storage machines and the Datum host send as their Atlas Virtual Machine. Each machine gets a machine token in its `datum_telemetry_token` metadata. A daily timer on the machine trades it at `cargo.api.telemetry.datum_token` for a Datum token that is valid for 7 days. Cargo refuses the machine token when the Machine is not Running or has another Virtual Machine.

Inbound Cargo API tokens use the `X-Cargo-Access-Token` header. Cargo verifies them with the merged Atlas key set and requires the audience `atlas-cargo:<region-id>`, the Ed25519 (`EdDSA`) algorithm, and a key ID namespaced to the issuer the token declares -- `central:` or `atlas:<region-id>:`. Cargo holds no verification secret of its own. Read [the Central contract](central-contract.md#central-calling-cargo).

## Validation

Run `tools/e2e/run.sh` to install the current Cargo worktree in a temporary Ubuntu container. The check confirms the bench, Cargo site, Cargo Settings, systemd units, and nginx response.
