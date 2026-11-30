# RDS IAM Database Authentication

Arthur GenAI Engine can sign in to Amazon RDS or Aurora PostgreSQL with short-lived IAM tokens instead of a database password. With it enabled, the engine needs no `POSTGRES_PASSWORD` at all: the migrations at container start and the server both sign in as one database user, using the AWS credentials the container already has (for example its ECS task role).

It is off by default. Password authentication is unchanged.

## Enabling IAM Authentication

| Variable | Value | Description |
|---|---|---|
| `POSTGRES_IAM_AUTH_ENABLED` | `true` | Sign in with IAM tokens. Default `false`. |
| `POSTGRES_USE_SSL` | `true` | Required. The engine refuses to start with IAM authentication over a connection it cannot verify. |
| `POSTGRES_SSL_CERT_DOWNLOAD_URL` | *(unset)* | Optional. The image already contains the RDS global certificate bundle and verifies the server with it. Set this only to replace that bundle at container start. |
| `POSTGRES_URL` | the cluster or instance endpoint | The token is signed for this host name, so it must be the endpoint RDS gave you. A DNS alias pointing at it fails. |
| `POSTGRES_PORT` | usually `5432` | |
| `POSTGRES_DB` | the engine's database | |
| `POSTGRES_USER` | the database user | See [Database Setup](#database-setup). |
| `AWS_REGION` | the database's region | Used to sign the token. On ECS Fargate the container already has it. Set it wherever neither it nor `AWS_DEFAULT_REGION` is present. |
| `POSTGRES_PASSWORD` | *(unset)* | Not needed. It is ignored if set. |

## How It Works

- Each new database connection signs in with a fresh token, signed locally with credentials from the default AWS chain. Signing makes no AWS API call.
- Getting those credentials is separate, and depends on where the engine runs. An ECS task role is served from inside the task. A web identity role, such as IAM roles for service accounts on EKS, is fetched from AWS STS, so the engine must be able to reach STS.
- A token is valid for 15 minutes, but the database only checks it when a connection is opened. Pooled connections stay usable after that, and are replaced after an hour with a connection that uses a new token.
- TLS is always `verify-full`: the token is a bearer credential, so it is only ever sent to a server whose certificate and host name were verified.

## Database Setup

**Cluster.** Turn on IAM database authentication for the cluster or instance.

**Database user.** One user that can log in, owns the engine's database, and is a member of `rds_iam`. The engine runs its migrations and serves requests as this user. The name is an example:

```sql
-- as the cluster admin
CREATE ROLE genai_engine_iam LOGIN;
GRANT genai_engine_iam TO CURRENT_USER;          -- CREATE DATABASE ... OWNER needs it
CREATE DATABASE arthur_genai_engine OWNER genai_engine_iam;
REVOKE genai_engine_iam FROM CURRENT_USER;
GRANT rds_iam TO genai_engine_iam;               -- last
```

Grant `rds_iam` last. Membership is inherited, and a user that signs in with a password can no longer do so once it is a member of `rds_iam`, directly or through another role.

**IAM policy.** Allow the role the engine runs as to connect as that user only:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "rds-db:connect",
      "Resource": "arn:aws:rds-db:<region>:<account-id>:dbuser:<resource-id>/genai_engine_iam"
    }
  ]
}
```

`<resource-id>` is a resource ID, not a name. For Aurora it is the cluster's (`cluster-XXXX`). For an RDS for PostgreSQL instance it is the instance's (`db-XXXX`).

**Chat feature.** On a new database, leave `CHAT_ENABLED` unset, which is the default. With `CHAT_ENABLED=enabled` the first migrations run `CREATE EXTENSION IF NOT EXISTS vector`, and on RDS and Aurora only a member of `rds_superuser` may create that extension. The database user above is not one, so the migration fails and the container exits.

## Switching an Existing Install

**The engine has its own database user.** Keep it. Grant it `rds_iam`, name it in the IAM policy, and restart the engine with `POSTGRES_IAM_AUTH_ENABLED=true`:

```sql
GRANT rds_iam TO <user>;
```

From the moment of the grant the user can no longer sign in with its password. An engine still running in password mode keeps the connections it has open, and every new one fails, so do the grant and the restart together. `REVOKE rds_iam FROM <user>;` brings password sign-in back.

**The engine signs in as the cluster's master user.** Never grant `rds_iam` to the master user. Create a user as in [Database Setup](#database-setup), and make it the owner of the engine's database and of everything in it before switching: tables created under the master user stay owned by the master user.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `PAM authentication failed for user "..."` and the container exits while running the migrations | IAM authentication is off on the cluster, the policy names the cluster instead of its resource ID, the role the container runs as is not allowed `rds-db:connect` for this user, the user is not a member of `rds_iam`, or `POSTGRES_URL` is a DNS alias. |
| `PAM authentication failed for user "..."` with `POSTGRES_IAM_AUTH_ENABLED` off | The user is a member of `rds_iam`, so its password no longer works. See [Switching an Existing Install](#switching-an-existing-install). |
| `POSTGRES_USE_SSL must be true when POSTGRES_IAM_AUTH_ENABLED is true` | Set `POSTGRES_USE_SSL=true`. |
| `certificate verify failed` | The certificate bundle in use does not cover the server's certificate authority. If `POSTGRES_SSL_CERT_DOWNLOAD_URL` is set, it replaced the bundle in the image: check what it points at. |
| `permission denied to create extension "vector"` | `CHAT_ENABLED=enabled` with a database user that is not a member of `rds_superuser`. See [Database Setup](#database-setup). |
| `You must specify a region` | Set `AWS_REGION`. |
