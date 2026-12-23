# utils-cloud

Small scripts for working with cloud services: AWS cost reporting, bootstrapping
Terraform remote state on Azure, and discovering what is running on a Linux server
before a migration.

## Contents

| Path | Language | What it does |
| --- | --- | --- |
| [`aws_cost_report.py`](aws_cost_report.py) | Python | Pulls AWS Cost Explorer data and writes a per-service monthly cost CSV |
| [`bootstraps/bs-tf-az-state.sh`](bootstraps/bs-tf-az-state.sh) | Bash | Creates an Azure storage backend (plus a managed identity) for Terraform state |
| [`linux_discovery.sh`](linux_discovery.sh) | Bash | Writes an inventory report of a Linux host: OS, network, services, ports, hardware, users |
| [`discovery.py`](discovery.py) | Python | Quick check for which web server (nginx / apache) is running under systemd |
| [`artifacts/services.txt`](artifacts/services.txt) | Text | Sample output from `linux_discovery.sh` on a RHEL 8 instance |

## AWS cost report

`aws_cost_report.py` calls Cost Explorer (`ce:GetCostAndUsage`) with monthly granularity,
grouped by service, and writes a CSV pivot: one row per service (highest spend first),
one column per month, a `Total` column and a final `TOTAL` row. Months that AWS still
reports as estimated (usually the current month) get an ` (estimated)` suffix in the header.

The report always runs from a fixed start date up to today, so running it on a schedule
(for example weekly) gives a report that grows over time.

### Requirements

- Python 3.10 or later
- `boto3` (not needed when reading a saved response with `--from-json`)
- AWS credentials allowed to call `ce:GetCostAndUsage`

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install boto3
```

Each Cost Explorer API request is billed by AWS (about $0.01), so weekly runs cost very little.

### Usage

```bash
./aws_cost_report.py                                   # start date to today, default settings
./aws_cost_report.py --start 2026-01-01 --metric AmortizedCost
./aws_cost_report.py --profile my-profile              # use a named AWS profile
./aws_cost_report.py --save-json raw.json              # also keep the raw API response
./aws_cost_report.py --from-json raw.json              # rebuild the CSV offline, no AWS call
```

Every option can also be set with an environment variable:

| Flag | Environment variable | Default |
| --- | --- | --- |
| `--start` | `COST_START_DATE` | `2026-08-28` (inclusive, `YYYY-MM-DD`) |
| `--end` | `COST_END_DATE` | today (exclusive) |
| `--output-dir` | `COST_OUTPUT_DIR` | `./cost_reports` |
| `--decimals` | `COST_DECIMALS` | `2` |
| `--metric` | `COST_METRIC` | `UnblendedCost` (also `BlendedCost`, `AmortizedCost`, `NetUnblendedCost`, `NetAmortizedCost`) |
| `--profile` | `AWS_PROFILE` | boto3 default credential chain |
| `--log-level` | `LOG_LEVEL` | `INFO` |

`--save-json` and `--from-json` cannot be used together.

### Output

Each run writes two files to the output directory:

- `aws_cost_latest.csv`, overwritten every run
- `aws_cost_YYYY-MM-DD.csv`, a dated snapshot that is kept

The layout looks like this (illustrative numbers):

```csv
Service,2026-01-01 to 2026-02-01,2026-02-01 to 2026-02-15 (estimated),Total
Amazon Elastic Compute Cloud - Compute,12.40,6.10,18.50
Amazon Simple Storage Service,1.05,0.52,1.57
TOTAL,13.45,6.62,20.07
```

Generated reports under `cost_reports/` are git-ignored so cost data is not committed.

To run it weekly with cron (Mondays at 08:00):

```cron
0 8 * * 1 cd /path/to/utils-cloud && .venv/bin/python aws_cost_report.py
```

## Azure Terraform state bootstrap

`bootstraps/bs-tf-az-state.sh` sets up everything a Terraform project needs to keep its
state in Azure Blob Storage:

1. A resource group
2. A user-assigned managed identity, meant to be attached to an Azure-hosted CI runner
3. A StorageV2 account (Standard_LRS, HTTPS only, TLS 1.2 minimum)
4. A blob container for the state files, with blob versioning turned on
5. A `Storage Blob Data Contributor` role assignment for the managed identity, scoped to that container only

### Requirements

- Azure CLI, signed in with `az login` to the subscription you want to use
- Permission to create resource groups, identities and storage accounts, and to create role
  assignments (for example Owner, or Contributor plus User Access Administrator)
- A blob data role such as `Storage Blob Data Contributor` for your own sign-in, because the
  container is created with `--auth-mode login`

### Usage

Export the required variables, then run the script:

```bash
export TFSTATE_LOCATION=eastus
export TFSTATE_RG=rg-tfstate
export TFSTATE_SA=<globally-unique-name>     # 3-24 lowercase letters and numbers
export TFSTATE_CONTAINER=tfstate
export TFSTATE_UAMI_NAME=uami-terraform

bash bootstraps/bs-tf-az-state.sh
```

Optional hardening toggles:

| Variable | Default | Effect |
| --- | --- | --- |
| `DISABLE_PUBLIC_BLOB_ACCESS` | `true` | Turns off anonymous (public) blob access on the storage account |
| `ENABLE_BLOB_VERSIONING` | `true` | Keeps earlier versions of state blobs so a bad write can be rolled back |
| `DISABLE_SHARED_KEY_ACCESS` | `false` | Turns off storage account key access so only Microsoft Entra ID auth works. Some tooling breaks without keys, so test end to end before turning this on |

When it finishes, the script prints the values to use in later Terraform projects: resource
group, storage account, container, tenant ID, the managed identity's name, client ID and
principal ID, and the container's full resource scope.

### Using the backend in Terraform

```hcl
terraform {
  backend "azurerm" {
    resource_group_name  = "rg-tfstate"
    storage_account_name = "<storage-account>"
    container_name       = "tfstate"
    key                  = "<project>.terraform.tfstate"
    use_azuread_auth     = true
  }
}
```

On a runner that has the managed identity attached, set `ARM_USE_MSI=true` and
`ARM_CLIENT_ID` to the identity's client ID printed by the script.

## Linux server discovery

`linux_discovery.sh` collects an inventory of a Linux host, which is useful when assessing
a server before migrating it. Run it on the server itself:

```bash
sudo ./linux_discovery.sh
```

It writes `services_<hostname>.out` in the current directory, with these sections:

- Hostname and FQDN
- OS name and version (from `/etc/os-release`)
- IP addresses
- Web servers: a process count for nginx, apache and apache2
- Services, from both `systemctl list-units --type=service` and `service --status-all`
- Ports in use (`ss` on Red Hat, `netstat -punta` elsewhere)
- CPU (`lscpu`), memory (`lsmem`, `/proc/meminfo`), disks (`lsblk`) and hardware (`lshw`)
- Users and groups (`/etc/passwd`, `/etc/group`)
- Running processes (`ps aux`)

Notes:

- Run it as root for complete output: `lshw` and the process names in `netstat -p` need root.
- On Red Hat systems it reads the IP address from `eth0`. Hosts with another interface name
  (such as `ens5`) will show an empty IP section.
- On other distributions it uses `ifconfig` and `netstat`, which come from the `net-tools` package.
- The report contains host names, IP addresses, accounts and process lists. Treat it as
  sensitive and don't commit reports from real systems.

See [`artifacts/services.txt`](artifacts/services.txt) for a sample report from a RHEL 8.6 instance.

## Web server check

`discovery.py` is a minimal Python version of the web server check. It runs
`systemctl status` for nginx, apache and apache2 and prints the ones that are active:

```bash
python3 discovery.py
# web-server is nginx
```

It needs a systemd-based Linux host and prints nothing if none of them are running.
