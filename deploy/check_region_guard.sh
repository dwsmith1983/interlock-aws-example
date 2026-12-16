#!/bin/sh
# Dry runs make in a tree with no Terraform state (make check-region-guard runs
# it in a container). restart-schedules and a harness target must stop at the
# region guard, even with AWS_REGION exported in the shell, and must take a
# region passed as AWS_REGION= on the make command line. make -n deploy must
# reach terraform apply before the guard stops it. A stub terraform first on
# PATH then stands in for an applied stack: its aws_region output must win
# over an AWS_REGION exported in the shell.
set -u

GUARD="no aws_region output"
REGION="example-region-1"
STUB_REGION="stub-region-1"
status=0

STUB_DIR=$(mktemp -d)
trap 'rm -rf "$STUB_DIR"' EXIT
cat >"$STUB_DIR/terraform" <<EOF
#!/bin/sh
case "\$*" in
*" output -raw aws_region") printf '%s' "$STUB_REGION" ;;
*) echo "stub terraform: unexpected arguments: \$*" >&2; exit 1 ;;
esac
EOF
chmod +x "$STUB_DIR/terraform"

# Runs the command with the stub terraform first on PATH.
with_stub() {
	PATH="$STUB_DIR:$PATH" "$@"
}

fail() {
	echo "FAIL: $1"
	printf '%s\n' "$out" | tail -n 5 | sed 's/^/    /'
	status=1
}

# Runs the command and expects it to fail with the guard message.
stops_at_guard() {
	if out=$("$@" 2>&1); then
		fail "$* ran with no region"
	elif printf '%s\n' "$out" | grep -qF "$GUARD"; then
		echo "ok: $* stops at the region guard"
	else
		fail "$* failed without the region guard message"
	fi
}

# Runs the command and expects it to succeed with $1 in its output.
uses_region() {
	want=$1
	shift
	if ! out=$("$@" 2>&1); then
		fail "$* failed"
	elif printf '%s\n' "$out" | grep -qF -- "$want"; then
		echo "ok: $* shows $want"
	else
		fail "$* does not show $want"
	fi
}

stops_at_guard make -n restart-schedules
stops_at_guard env AWS_REGION="$REGION" make -n restart-schedules
uses_region "--region $REGION" make -n restart-schedules AWS_REGION="$REGION"

stops_at_guard make -n verify
stops_at_guard env AWS_REGION="$REGION" make -n verify
uses_region "AWS_REGION=$REGION" make -n verify AWS_REGION="$REGION"

stops_at_guard make -n deploy
if printf '%s\n' "$out" | grep -qF "terraform apply"; then
	echo "ok: make -n deploy reaches terraform apply before the guard"
else
	fail "make -n deploy stops before terraform apply"
fi

uses_region "--region $STUB_REGION" with_stub env AWS_REGION=other-region-1 make -n restart-schedules
uses_region "AWS_REGION=$STUB_REGION" with_stub make -n verify

exit "$status"
