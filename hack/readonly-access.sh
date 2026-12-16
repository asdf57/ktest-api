#!/bin/sh
# Give an agent read-only access to a site. Proof of concept for the MCP server of ktest-api.
#
#   readonly-access.sh node <public-key-file>   as root on each node
#   readonly-access.sh check-node               as root on each node, after "node"
#   readonly-access.sh k8s                      with an admin kubeconfig (KUBECONFIG)
#   readonly-access.sh check-k8s                with the same kubeconfig, after "k8s"
#
# The node part makes the SSH user ktest-ro. It reads the journal and /var/log through the groups
# systemd-journal and adm. It has no general sudo: it may run only a few exact read commands as
# root (iptables-save -t <table>, crictl ps -a -o json, openssl x509 on the kubelet certificates),
# with no other arguments.
#
# The k8s part makes the ServiceAccount ktest-ro with the built-in "view" role, plus read access
# to nodes, namespaces and persistent volumes. It adds the context "readonly" to the kubeconfig.
# "view" does not include Secrets. The token expires after 24 hours: run "k8s" again for a new one.
set -eu

USER_NAME=ktest-ro
CONTEXT=readonly

node() {
	id "$USER_NAME" >/dev/null 2>&1 || useradd --create-home --shell /bin/sh "$USER_NAME"
	usermod --append --groups systemd-journal,adm "$USER_NAME"
	install -d -m 700 -o "$USER_NAME" -g "$USER_NAME" "/home/$USER_NAME/.ssh"
	keys="/home/$USER_NAME/.ssh/authorized_keys"
	[ ! -e "$keys" ] || echo "replace $keys" >&2
	install -m 600 -o "$USER_NAME" -g "$USER_NAME" "$1" "$keys"

	# Each rule is one exact command: sudo refuses other arguments. noexec: the command cannot
	# start another program. sudo ignores a file name with a dot, so the new file has no effect
	# until visudo accepts it and mv gives it its name.
	ipt=$(command -v iptables-save)
	new="/etc/sudoers.d/.$USER_NAME.new"
	{
		echo "Defaults:$USER_NAME noexec"
		for table in filter nat mangle raw; do
			echo "$USER_NAME ALL=(root) NOPASSWD: $ipt -t $table"
		done
		if crictl=$(command -v crictl); then
			echo "$USER_NAME ALL=(root) NOPASSWD: $crictl ps -a -o json"
		fi
		# The certificates in /var/lib/kubelet/pki: the same list as CERTIFICATES in mcp_server.py.
		openssl=$(command -v openssl)
		for cert in kubelet-client-current.pem kubelet.crt; do
			echo "$USER_NAME ALL=(root) NOPASSWD: $openssl x509 -noout -subject -issuer -enddate -in /var/lib/kubelet/pki/$cert"
		done
	} >"$new"
	chmod 440 "$new"
	visudo -cqf "$new"
	mv "$new" "/etc/sudoers.d/$USER_NAME"
}

# Each line is: the expected result (ok or refused), then the command as ktest-ro.
check_node() {
	fail=0
	while read -r want cmd; do
		if su "$USER_NAME" -c "$cmd" >/dev/null 2>&1; then got=ok; else got=refused; fi
		[ "$got" = "$want" ] || fail=1
		echo "$got (want $want): $cmd"
	done <<EOF
ok journalctl -n 1 --no-pager
ok sudo -n iptables-save -t nat
ok sudo -n crictl ps -a -o json
ok sudo -n openssl x509 -noout -subject -issuer -enddate -in /var/lib/kubelet/pki/kubelet.crt
refused sudo -n true
refused sudo -n cat /etc/shadow
refused sudo -n iptables-save
refused sudo -n iptables-save -t nat -f /tmp/ktest-ro
refused sudo -n crictl rmp -a
refused sudo -n crictl ps -a -o json --label x
refused sudo -n openssl x509 -noout -subject -issuer -enddate -in /etc/shadow
EOF
	return $fail
}

k8s() {
	kubectl apply -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata: {name: $USER_NAME, namespace: kube-system}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: $USER_NAME-cluster}
rules:
  - apiGroups: [""]
    resources: [nodes, namespaces, persistentvolumes]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: $USER_NAME-view}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: view}
subjects: [{kind: ServiceAccount, name: $USER_NAME, namespace: kube-system}]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: $USER_NAME-cluster}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: $USER_NAME-cluster}
subjects: [{kind: ServiceAccount, name: $USER_NAME, namespace: kube-system}]
EOF
	cluster=$(kubectl config view --minify -o jsonpath='{.contexts[0].context.cluster}')
	# A TokenRequest gives a token that expires. "kubectl create token" does the same, but only from 1.24.
	token=$(echo '{"apiVersion":"authentication.k8s.io/v1","kind":"TokenRequest","spec":{"expirationSeconds":86400}}' |
		kubectl create --raw "/api/v1/namespaces/kube-system/serviceaccounts/$USER_NAME/token" -f - |
		sed -n 's/.*"token":"\([^"]*\)".*/\1/p')
	kubectl config set-credentials "$USER_NAME" --token="$token" >/dev/null
	kubectl config set-context "$CONTEXT" --cluster="$cluster" --user="$USER_NAME"
}

# Each line is: the expected answer, the verb, the resource and the subresource (optional).
check_k8s() {
	fail=0
	while read -r want verb resource sub; do
		got=$(kubectl --context "$CONTEXT" auth can-i "$verb" "$resource" --subresource="$sub" -A 2>/dev/null || true)
		[ "$got" = "$want" ] || fail=1
		echo "$got (want $want): $verb $resource $sub"
	done <<EOF
yes list pods
yes list nodes
yes get pods log
no get secrets
no create pods
no create pods exec
no delete pods
no patch nodes
no get nodes proxy
no impersonate users
no impersonate serviceaccounts
EOF
	return $fail
}

case "${1:-}" in
node) node "$2" ;;
check-node) check_node ;;
k8s) k8s ;;
check-k8s) check_k8s ;;
*)
	sed -n '4,7p' "$0" >&2
	exit 2
	;;
esac
