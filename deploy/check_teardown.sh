#!/bin/sh
# Runs make tf-destroy in a fresh tree with no build output (make
# check-teardown runs it in a container). A stub terraform records which files
# destroy would miss, and a stub docker stands in for make render. Every Lambda
# zip terraform hashes and the rendered files must exist when destroy starts,
# a zip built earlier must keep its bytes, and with the rendered files in place
# a second run must not render again. After destroy stubs a missing handler
# zip, build-interlock must rebuild.
set -u

STUB_DIR=$(mktemp -d)
trap 'rm -rf "$STUB_DIR"' EXIT
LOG="$STUB_DIR/calls"
status=0

# What destroy reads: the zips the root module hashes, the six handler zips
# the Interlock module hashes under dist_path (its lambda.tf), and the render
# output that interlock.tf and rollup.tf read.
root_zips=$(grep -ho 'filebase64sha256("[^"]*")' deploy/terraform/*.tf | sed 's|.*/\.\./\.\./||; s|")$||')
[ -n "$root_zips" ] || { echo "FAIL: no filebase64sha256 zip found in deploy/terraform/*.tf" >&2; exit 1; }
{
	printf '%s\n' "$root_zips"
	for h in stream-router orchestrator sla-monitor watchdog event-sink alert-dispatcher; do
		echo "build/interlock/$h.zip"
	done
	echo build/rendered/environment
	echo build/rendered/mapping.yaml
} >"$STUB_DIR/needed"

cat >"$STUB_DIR/terraform" <<EOF
#!/bin/sh
[ "\$*" = destroy ] || { echo "stub terraform: unexpected arguments: \$*" >&2; exit 1; }
while read -r f; do [ -e "../../\$f" ] || echo "missing \$f"; done <"$STUB_DIR/needed" >>"$LOG"
echo "terraform destroy" >>"$LOG"
EOF

cat >"$STUB_DIR/docker" <<EOF
#!/bin/sh
cat >/dev/null
echo docker >>"$LOG"
out=\$(mktemp -d)
mkdir "\$out/pipelines"
echo dev >"\$out/environment"
: >"\$out/mapping.yaml"
tar -C "\$out" -cf - .
EOF
chmod +x "$STUB_DIR/terraform" "$STUB_DIR/docker"

fail() {
	echo "FAIL: $1"
	status=1
}

# Runs make tf-destroy with the stubs first on PATH and a fresh call log.
destroy() {
	: >"$LOG"
	if ! out=$(PATH="$STUB_DIR:$PATH" make tf-destroy 2>&1); then
		fail "make tf-destroy failed"
		printf '%s\n' "$out" | tail -n 5 | sed 's/^/    /'
	fi
}

# make render streams the tree from git ls-files.
git init -q .
[ -e build ] && { echo "FAIL: build/ exists before the check" >&2; exit 1; }

mkdir build
echo "built before destroy" >build/rollup.zip
before=$(sha256sum build/rollup.zip)

destroy
if grep '^missing ' "$LOG"; then
	fail "terraform destroy ran with the files above missing"
elif ! grep -qx "terraform destroy" "$LOG"; then
	fail "make tf-destroy did not run terraform destroy"
else
	echo "ok: every file destroy reads exists when it runs"
fi
grep -qx docker "$LOG" && echo "ok: the first run renders" || fail "the first run did not render"
[ "$(sha256sum build/rollup.zip)" = "$before" ] && echo "ok: the built rollup.zip kept its bytes" ||
	fail "build/rollup.zip was overwritten"
[ -e build/interlock/.ref ] && fail "build/interlock/.ref was written, so build-interlock would keep the stand-ins" ||
	echo "ok: no build/interlock/.ref"

destroy
grep -qx docker "$LOG" && fail "the second run rendered again over build/rendered" ||
	echo "ok: the second run keeps build/rendered"
grep -qx "terraform destroy" "$LOG" || fail "the second run did not run terraform destroy"

# A build at INTERLOCK_REF with one handler zip missing: destroy stubs it
# empty, and build-interlock must rebuild rather than keep the empty stand-in.
rm -rf build
mkdir -p build/interlock
sed -n 's/^INTERLOCK_REF := //p' Makefile >build/interlock/.ref
[ -s build/interlock/.ref ] || { echo "FAIL: INTERLOCK_REF not found in Makefile" >&2; exit 1; }
for h in stream-router orchestrator sla-monitor watchdog event-sink; do
	echo "built $h" >"build/interlock/$h.zip"
done
destroy
: >"$LOG"
if ! out=$(PATH="$STUB_DIR:$PATH" make build-interlock 2>&1 </dev/null); then
	fail "make build-interlock failed"
	printf '%s\n' "$out" | tail -n 5 | sed 's/^/    /'
fi
grep -qx docker "$LOG" && echo "ok: build-interlock rebuilds over an empty stand-in" ||
	fail "build-interlock kept the empty stand-in for alert-dispatcher.zip"

exit "$status"
