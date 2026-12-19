# Cloud discovery setup

Grants the access an Arthur discovery connection reads with: one Google Cloud or AWS
credential that scans every service on that platform.

| Platform | Services | Use |
|---|---|---|
| Google Cloud | Vertex AI, Compute Engine, Cloud Run and GKE | [`gcp/arthur-discovery-gcp.sh`](gcp/arthur-discovery-gcp.sh), or the Terraform module in [`gcp/terraform/`](gcp/terraform/) |
| AWS | Bedrock, EC2, ECS and EKS | [`aws/arthur-discovery.cfn.yaml`](aws/arthur-discovery.cfn.yaml), then [`aws/grant-eks-access.sh`](aws/grant-eks-access.sh) for EKS |

Everything is read-only. No grant reads secrets (Secret Manager, Parameter Store, Kubernetes
Secrets), Bedrock agents' prompts or EC2 instance user data. Some grants do return
configuration that can hold sensitive values: `roles/compute.viewer` returns each VM's
metadata, startup scripts included, and these return containers' environment variables with
the rest of a workload's definition: `roles/run.viewer` (Cloud Run
services and jobs), `roles/container.viewer` and `AmazonEKSViewPolicy` (Kubernetes pod specs,
and on EKS pod logs and ConfigMaps), and `ecs:DescribeTaskDefinition`. The connectors need
those reads, keep only images, roles, names, guest attributes and timestamps from them, and
never store or log startup scripts, other instance metadata or the environment. The grants are
the ones each connector's field help in Arthur names, and the ones
[the ML Engine's standalone discovery doc](../../ml-engine/docs/standalone-discovery.md) lists
for each connector; `test/lint.sh` fails if they drift apart.

## Google Cloud

Google has no customer-installable managed role, so the script grants Google's
predefined viewer roles. There is no custom role to keep up to date. The roles are listed once,
in [`gcp/roles.txt`](gcp/roles.txt), which the script and the Terraform module both read, so
run the script from a checkout of this folder.

| Role | For |
|---|---|
| `roles/aiplatform.viewer` | Vertex AI: list Agent Engines |
| `roles/cloudasset.viewer` | Vertex AI: find the regions that hold Agent Engines. Without it, each project is listed in `us-central1` only |
| `roles/compute.viewer` | Compute Engine: list VMs and read the endpoint collector's guest attributes |
| `roles/run.viewer`, `roles/container.viewer` | Cloud Run and GKE: list services, jobs, clusters and the workloads in them (not Secrets) |
| `roles/browser` | Organization or folder scope only: list the projects under it |
| `roles/logging.privateLogViewer` | Optional (`--audit-log-callers`): find workloads that call Vertex AI models, from Data Access audit logs |

Run it in Cloud Shell, or anywhere `gcloud` is signed in as someone who can:

- grant roles at the scope: `roles/resourcemanager.organizationAdmin` or
  `roles/iam.securityAdmin` on an organization, `roles/resourcemanager.folderIamAdmin` on a
  folder, or `roles/resourcemanager.projectIamAdmin` on a project;
- enable APIs in the service account's own project (`serviceusage.services.enable`, in
  `roles/serviceusage.serviceUsageAdmin` or `roles/editor`). Cloud Asset Inventory and Resource
  Manager charge their calls to that project, so the script enables the Cloud Asset API there
  when Vertex AI is scanned, and the Resource Manager API for an organization or folder scope.
  Without Resource Manager, listing the projects answers 403 and every scan fails;
- with `--create-service-account`, create accounts in that project
  (`roles/iam.serviceAccountAdmin`), and with `--create-key`, create keys for the account
  (`roles/iam.serviceAccountKeyAdmin`).

```bash
# A whole organization, with a new service account and a key for the connection
./gcp/arthur-discovery-gcp.sh --organization 123456789012 \
  --create-service-account my-admin-project --create-key arthur-key.json

# Two projects, read by the engine's own workload identity (no key)
./gcp/arthur-discovery-gcp.sh --projects prod-apps,data-platform \
  --service-account arthur-engine@my-infra.iam.gserviceaccount.com
```

`--dry-run` prints the `gcloud` commands without running them, and needs no `gcloud`. Google's
Compute Engine and App Engine default accounts work with `--service-account` too, and so do
domain-scoped projects (`example.com:my-project`); for any account whose email names no project,
give `--service-account-project`. `--services` limits the
grants to some of `vertex`, `compute` and `containers`. Running it again changes nothing that
is already granted.

Then add a **Google Cloud** connection in Arthur with the same organization, folders or
projects, and paste the key into **Service account key** (then delete the file). Leave the key
empty when the engine reads with its own workload identity.

The Terraform module makes the same grants and enables the same APIs. Pin `REF` to a release
tag of this repository, such as `2.1.1195`, never a branch: the module grants roles across your
organization, so it should change only when you change the tag.

```hcl
module "arthur_discovery" {
  source = "git::https://github.com/arthur-ai/arthur-engine.git//integrations/cloud-discovery-setup/gcp/terraform?ref=REF&depth=1"

  scope_type                        = "organization"
  scope_ids                         = ["123456789012"]
  create_service_account_in_project = "my-admin-project"
}
```

## AWS

The CloudFormation template creates one role, `arthur-ai-discovery`, that trusts only the
principal Arthur reads as, and only with the connection's External ID. Its policies list each
action the connectors call. AWS's read-only managed policies are not used: they also read
instance user data, Parameter Store, and Bedrock agents' prompts and environment variables.

| Parameter | Value |
|---|---|
| `ArthurPrincipalArn` | The IAM user whose access key the connection holds, or the engine's own role when the connection holds no key |
| `ExternalId` | A value you choose, at least 2 characters. Put the same one in the connection |
| `ScanEc2`, `ScanBedrock`, `ScanContainers`, `ReadCloudTrail` | `true` by default. Set one to `false` to leave that service's actions out |

One stack per account, in any one region (IAM is global):

```bash
aws cloudformation deploy --stack-name arthur-discovery \
  --template-file aws/arthur-discovery.cfn.yaml --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides ArthurPrincipalArn=arn:aws:iam::111122223333:user/arthur ExternalId=pick-one
```

An AWS connection reads one account: the role's. EC2 can read more, through its own source:

- **EC2 across an AWS Organization.** Deploy the template as a service-managed StackSet to the
  member accounts, in one region, and as a stack in the management account if it runs
  instances (a service-managed StackSet skips it). `ArthurPrincipalArn` is the principal the
  EC2 source reads as before it assumes the member role: the role in its **Role ARN** field, or
  its access key's user when that field is empty. Set the source's `accounts` to the account IDs,
  or `all`, and leave `member_role_name` empty: it defaults to `arthur-ai-discovery`, the
  template's default `RoleName`. Give the stack another `RoleName` and `member_role_name` must
  name it. That principal needs `sts:AssumeRole` on the member roles, and
  `organizations:ListAccounts` for `all`: they are its own permissions, which this template,
  creating the role it assumes, does not grant.
- **Bedrock, ECS and EKS** read one account each, so each account needs its own connection.

**Beside the endpoint collector's template.** The EC2 collector's template
([`arthur-ai-discovery.cfn.yaml`](../endpoint-ai-discovery/deploy/arthur-ai-discovery.cfn.yaml))
can create a member role of the same name, with EC2's actions only. Deploy one of the two roles
per account, not both: they would collide on the name. Where this template is deployed, leave
that template's `ArthurPrincipalArn` empty, so it installs the collector and creates no role;
this role reads EC2 and the rest.

**EKS.** IAM does not reach inside a cluster. Give the role an access entry with
`AmazonEKSViewPolicy` on each cluster:

```bash
./aws/grant-eks-access.sh --role-arn arn:aws:iam::444455556666:role/arthur-ai-discovery \
  --regions us-east-1,us-west-2
```

A cluster that authenticates with the `aws-auth` ConfigMap only is skipped and named; map the
role there to a group bound to the `view` ClusterRole instead. The engine must also be able to
reach each cluster's API endpoint.

Then add an **AWS** connection in Arthur with the stack's `RoleArn` output as **Role ARN**,
the External ID, the regions, and the access key of `ArthurPrincipalArn` if it is a user.

**EC2** reads what Arthur's endpoint collector reports through SSM. Deploying the collector
is [the EC2 runbook](../endpoint-ai-discovery/docs/mdm/ec2.md); **Compute Engine**'s is
[the GCE runbook](../endpoint-ai-discovery/docs/mdm/gce.md).

## Tests

```bash
test/lint.sh         # shellcheck, cfn-lint, terraform validate and test, and the grants against the doc
test/run-scripts.sh  # the scripts against stand-in gcloud and aws commands
```
