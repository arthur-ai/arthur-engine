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

**The engine signs in as the cluster's master user.** Arthur's CloudFormation templates set it up this way. Never grant `rds_iam` to the master user. Create a user and hand the engine's database over to it. Run this as the master user, connected to the engine's database; the names are examples:

```sql
CREATE ROLE genai_engine_iam LOGIN;

BEGIN;
GRANT genai_engine_iam TO CURRENT_USER;
CREATE TEMP TABLE other_databases ON COMMIT DROP AS
    SELECT datname FROM pg_database
    WHERE datdba = current_user::regrole AND datname <> current_database();
ALTER DATABASE arthur_genai_engine OWNER TO genai_engine_iam;
REASSIGN OWNED BY CURRENT_USER TO genai_engine_iam;
DO $$
DECLARE d text;
BEGIN
    FOR d IN SELECT datname FROM other_databases LOOP
        EXECUTE format('ALTER DATABASE %I OWNER TO %I', d, current_user);
    END LOOP;
END $$;
REVOKE genai_engine_iam FROM CURRENT_USER;
COMMIT;

GRANT rds_iam TO genai_engine_iam;
```

`REASSIGN OWNED` moves everything the master user owns in this database, and also every other database it owns, so the block gives those back. The master user is a member of the new user only inside the transaction, so it never inherits `rds_iam`.

The handover does not interrupt an engine that still signs in as the master user. On Aurora PostgreSQL 15 the master user keeps full access to tables it no longer owns, through `rds_superuser`: after the handover it still read, wrote and altered them, and the engine kept serving requests. So run the handover first, then restart the engine with `POSTGRES_IAM_AUTH_ENABLED=true` and `POSTGRES_USER=genai_engine_iam`. On another engine or version, check that this holds before relying on it, or do the handover and the restart together.

Whatever the engine creates as the master user after the handover belongs to the master user, and `genai_engine_iam` cannot use it. If the engine ran migrations as the master user in between, run the block again from `BEGIN` before the restart.

**Going back to the master user.** The handover can be undone. Restart the engine in password mode as the master user first, then run this as the master user, connected to the engine's database:

```sql
REVOKE rds_iam FROM genai_engine_iam;            -- first

BEGIN;
GRANT genai_engine_iam TO CURRENT_USER;
ALTER DATABASE arthur_genai_engine OWNER TO CURRENT_USER;
REASSIGN OWNED BY genai_engine_iam TO CURRENT_USER;
REVOKE genai_engine_iam FROM CURRENT_USER;
COMMIT;
```

Revoke `rds_iam` first, for the same reason it is granted last: the master user must never be a member of a role that is a member of `rds_iam`. From that statement on `genai_engine_iam` can open no new connections, and from the `COMMIT` on it owns nothing, so an engine still signing in as it fails every request. That is why the engine goes back to the master user first. The master user then owns the database again, including whatever the engine created in IAM mode. `genai_engine_iam` itself stays, so to switch to IAM again, run the handover from `BEGIN`.

## CloudFormation

Arthur's CloudFormation templates take these parameters, under *Advanced - Database*:

| Parameter | Default | Description |
|---|---|---|
| `PostgresIAMAuthEnabled` | `false` | `true` turns on IAM database authentication on the Aurora cluster the stack provisions, allows the task role the stack provisions `rds-db:connect` for the user below, and starts the engine with `POSTGRES_IAM_AUTH_ENABLED=true`, that user, and no password. |
| `PostgresIAMAuthUsername` | `genai_engine_iam` | The database user the engine signs in as. The stack does not create it. |
| `PostgresBYOResourceID` | *(empty)* | Only with a bring-your-own Postgres: its resource ID (`cluster-XXXX` or `db-XXXX`). Required there, because the stack cannot look it up. |

**The stack provisions the Aurora cluster.** The engine starts out signing in as the master user, and the database user cannot exist before the cluster does, so this takes two steps:

1. Create the stack, or leave the existing one, with `PostgresIAMAuthEnabled=false`.
2. Run the SQL under [The engine signs in as the cluster's master user](#switching-an-existing-install), then update the stack with `PostgresIAMAuthEnabled=true`. The engine stays available: the tasks that sign in as the master user keep working after the SQL, and the update replaces them only once the new tasks are healthy. The update first turns on IAM authentication on the cluster, which took about 90 seconds in a test and did not interrupt connections.

A failed update leaves the engine running as the master user, which keeps working. To go back on purpose, update the stack with `PostgresIAMAuthEnabled=false` first, then run the SQL under [Going back to the master user](#switching-an-existing-install). The stack leaves IAM authentication turned on on the cluster. Password sign-in is unaffected by it.

**Bring-your-own Postgres.** Create the user as in [Database Setup](#database-setup), turn on IAM database authentication on the cluster or instance, and set `PostgresIAMAuthEnabled=true` and `PostgresBYOResourceID`. This can be done when the stack is created.

**Bring-your-own task role** (`GenaiEngineBYOTaskRoleIAMArn`). The stack does not change it. Add the statement under [IAM policy](#database-setup) to it yourself.

The master user's secret stays in Secrets Manager. The engine no longer reads it.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `PAM authentication failed for user "..."` and the container exits while running the migrations | IAM authentication is off on the cluster, the policy names the cluster instead of its resource ID, the role the container runs as is not allowed `rds-db:connect` for this user, the user is not a member of `rds_iam`, or `POSTGRES_URL` is a DNS alias. |
| `PAM authentication failed for user "..."` with `POSTGRES_IAM_AUTH_ENABLED` off | The user is a member of `rds_iam`, so its password no longer works. See [Switching an Existing Install](#switching-an-existing-install). |
| `permission denied for table ...` on every request, or `permission denied for table alembic_version` and the container exits while running the migrations | The user the engine signs in as does not own the engine's tables. Under IAM authentication: the handover has not been run, the master user created tables after it, or the database was handed back. See [Switching an Existing Install](#switching-an-existing-install). |
| `POSTGRES_USE_SSL must be true when POSTGRES_IAM_AUTH_ENABLED is true` | Set `POSTGRES_USE_SSL=true`. |
| `certificate verify failed` | The certificate bundle in use does not cover the server's certificate authority. If `POSTGRES_SSL_CERT_DOWNLOAD_URL` is set, it replaced the bundle in the image: check what it points at. |
| `permission denied to create extension "vector"` | `CHAT_ENABLED=enabled` with a database user that is not a member of `rds_superuser`. See [Database Setup](#database-setup). |
| `You must specify a region` | Set `AWS_REGION`. |
