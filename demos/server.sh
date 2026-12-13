#!/bin/sh
# The HTTP server, step by step with curl. Start the server first:
#     ktest-api serve --inventory hosts.yaml --ssh-key ~/.ssh/id_ed25519
# Then run: demos/server.sh NODE
# The demo opens a session, runs a command with an undo, applies a namespace, waits for the node,
# and closes the session. The close runs the undo of the command and deletes the namespace.
set -eu
node=${1:?usage: demos/server.sh NODE}
api=${KTEST_API_URL:-http://127.0.0.1:8765}
json='content-type: application/json'
auth="Authorization: Bearer ${KTEST_API_TOKEN:-}"

step() { printf '\n== %s\n' "$1"; }

step "open the session"
curl -sf -H "$auth" -X POST "$api/session"
step "the nodes"
curl -sf -H "$auth" "$api/nodes"
step "run a command on $node, with an undo"
curl -sf -H "$auth" -H "$json" -X POST "$api/nodes/$node/run" \
    -d '{"cmd": "touch /tmp/ktest-api-demo && uname -r", "undo": "rm -f /tmp/ktest-api-demo"}'
step "apply a namespace"
curl -sf -H "$auth" -H "$json" -X POST "$api/k8s/apply" \
    -d '{"manifest": "{\"apiVersion\": \"v1\", \"kind\": \"Namespace\", \"metadata\": {\"name\": \"ktest-api-demo\"}}"}'
curl -sf -H "$auth" "$api/k8s/object?api_version=v1&kind=Namespace&name=ktest-api-demo" | head -c 80
step "wait until $node is Ready"
curl -sf -H "$auth" -H "$json" -X POST "$api/wait/node_ready" -d "{\"node\": \"$node\", \"timeout\": 60}"
step "close the session: the undo removes the file and deletes the namespace"
curl -sf -H "$auth" -X DELETE "$api/session"
echo
