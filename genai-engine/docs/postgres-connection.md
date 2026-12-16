# PostgreSQL Connection Settings

Arthur GenAI Engine reads its database connection from these environment variables. The migrations at container start and the server use the same settings.

| Variable | Default | Description |
|---|---|---|
| `POSTGRES_URL` | *(required)* | Host name of the database server |
| `POSTGRES_PORT` | *(required)* | Port, usually `5432` |
| `POSTGRES_DB` | *(required)* | Database name |
| `POSTGRES_USER` | *(required)* | Database user. See [Special Characters](#special-characters-in-the-user-and-password). |
| `POSTGRES_PASSWORD` | *(required)* | The user's password. See [Special Characters](#special-characters-in-the-user-and-password). Not needed with [RDS IAM authentication](rds-iam-auth.md). |
| `POSTGRES_USE_SSL` | `false` | Set to `true` to connect with TLS and verify the server's certificate and host name (`sslmode=verify-full`) |
| `POSTGRES_SSL_CERT_DOWNLOAD_URL` | *(unset)* | Where to download the CA certificate bundle used for that verification, fetched at container start. Unset, the bundle in the image is used: the Amazon RDS global bundle. |
| `POSTGRES_IAM_AUTH_ENABLED` | `false` | Sign in with RDS IAM tokens instead of a password. See [RDS IAM authentication](rds-iam-auth.md). |
| `POSTGRES_CLIENT_CONNECTION_POOL_SIZE` | `5` | Connections kept open per server worker |
| `POSTGRES_CLIENT_CONNECTION_POOL_MAX_OVERFLOW` | `15` | Extra connections a worker may open under load |

## Special Characters in the User and Password

The engine places `POSTGRES_USER` and `POSTGRES_PASSWORD` in a connection URL, so they are read as parts of a URL rather than as plain text:

- **Percent-escapes are decoded.** `%40` is read as `@`. For a literal `%` followed by two hexadecimal digits, write the `%` as `%25` (`%2541` is read as `%41`).
- **An `@` in the password must be written as `%40`.** Unencoded, it is taken as the end of the password and the engine cannot connect.
- **A `:` or `/` in the user must be written as `%3A` or `%2F`.**
- Everything else can be written as it is. In the password that includes `:` `/` `?` `#` `&` `=` `+` and spaces.

If in doubt, percent-encode every character that is not a letter, a digit, or one of `-` `.` `_` `~`. An encoded character is always read correctly.
