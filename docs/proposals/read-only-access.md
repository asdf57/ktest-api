# Proposal: read-only access to the server

Status: proposal. Nothing in this document exists yet.

## 1. Problem

The server gives each client full access. A client can run any command on a
node, apply objects and delete objects. An agent that only investigates a
problem does not need these actions. Today, there is no way to give it less.

A filter on shell commands does not solve the problem. Many read commands can
start other commands, for example `find -exec`, `awk 'BEGIN{system(...)}'` and
`less`. A filter cannot find all of them.

## 2. Goal

- Give a client access that cannot change a node or the cluster.
- Keep the current full access unchanged.
- Add no configuration file and no policy language.

## 3. Design

### 3.1 Two roles

The server has two roles. Each role has one bearer token.

| Role    | Token (environment variable) | Access                                 |
|---------|------------------------------|----------------------------------------|
| `write` | `KTEST_API_TOKEN` (exists)   | All endpoints, as today.               |
| `read`  | `KTEST_API_READ_TOKEN` (new) | Only the endpoints in section 3.2.     |

Rules:

- If one or more tokens are set, each request must send a token. This also
  applies to loopback.
- If no token is set, the server accepts loopback requests with the `write`
  role, as today.
- An address other than loopback needs one or more tokens, as today.
- If only `KTEST_API_READ_TOKEN` is set, no client can write. This is a
  read-only server.
- An endpoint that the role does not allow returns 403.

### 3.2 The endpoints of the `read` role

The `read` role has no endpoint that takes a command. Each node read is a
fixed command with typed parameters. The server quotes each parameter.

Endpoints that exist now:

| Endpoint                     | Note                                       |
|------------------------------|--------------------------------------------|
| `POST /session`              | Opening a session does not change anything.|
| `GET /nodes`                 |                                            |
| `GET /k8s/objects`           | Not for the kind `Secret`.                 |
| `GET /k8s/object`            | Not for the kind `Secret`.                 |
| `POST /wait/node_ready`      | A wait only reads.                         |
| `POST /wait/pods_settled`    | A wait only reads.                         |

New endpoints. Each one calls a `Node` method that exists:

| Endpoint                         | Method              | Parameters                                    |
|----------------------------------|---------------------|-----------------------------------------------|
| `GET /nodes/{name}/file`         | `node.file()`       | `path`                                        |
| `GET /nodes/{name}/journal`      | `node.journal()`    | `units`, `grep`, `boot`, `since`, `until`, `priority`, `max_entries` |
| `GET /nodes/{name}/processes`    | `node.processes()`  | `comm`                                        |

The `write` role can also use the new endpoints.

### 3.3 No sudo for the `read` role

A node read of the `read` role runs without sudo. The file permissions of the
node then apply to the SSH user. `node.file()` and `node.journal()` get a
`sudo` keyword, with the same meaning as in `node.run()`.

### 3.4 Changes to the code

- `server.py`:
  - `authorize` returns the role of the token.
  - Two dependencies, `reader` and `writer`, are attached to the routes.
  - Three new routes.
- `_api.py`: the `sudo` keyword on `Node.file()` and `Node.journal()`.
- `cli.py`: `serve` reads `KTEST_API_READ_TOKEN`.
- Tests:
  - Each route with each role.
  - The 403 responses.
  - The `Secret` refusal.
  - Loopback with a token.
- `README.md`: the roles.
- `demos/read_only.sh`: the same steps as `demos/server.sh` with the read
  token. The write steps return 403.

## 4. Limits

- The kubeconfig is the same for both roles. The `read` role cannot apply or
  delete through the server, but the kubeconfig itself can.
- If the SSH user is `root`, the `read` role can read each file on the node,
  including keys. For read-only access, use an SSH user that is not `root`.
- Without the group `systemd-journal` (or `adm`), the SSH user sees only its
  own journal entries.
- A read can be large or slow. The current timeouts apply. There is no rate
  limit.

## 5. Not in this proposal

- More than two roles, or roles for each node.
- An allowlist of paths for `file`.
- A separate kubeconfig or SSH user for each role.
- Enforcement on the node, for example an SSH certificate with
  `force-command`.

A real need can add one of these later. The two roles do not prevent them.

## 6. Alternatives that were rejected

- **A filter on shell commands** (an allowlist or a parser). Section 1 gives
  the reason.
- **A policy file in the style of Kubernetes RBAC.** It is too large for two
  roles.
- **A separate read-only server.** It repeats the server code. One server with
  two roles is smaller.
