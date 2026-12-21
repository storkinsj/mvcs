#!/bin/bash
# Run every check in the project that needs no cluster, no container runtime and no network:
#   test/run-all.sh
# - every test/*-checks.py (found by name, so a new one is picked up without editing this file), each with python3 -I
# - the Go checks in ctr-init/ (gofmt, go vet, go test -race) when `go` is installed
# - gitleaks when it is installed
# - an instance-data check: if a file called site-patterns.local exists in the repository root, its lines are extended regular
#   expressions (names of your nodes, addresses, your own VM ids...) and no file git would commit may match any of them.
#   That file is ignored by git (*.local), so the public repository never lists your site's names.
# The shell tests in test/ (run.sh, *-in-container.sh, boot-*) need Docker images, a kernel or a cluster and are run by hand.
# Exit status: 0 when everything that ran passed.
here=$(cd "$(dirname "$0")" && pwd)
repo=$(dirname "$here")
cd "$repo" || exit 2
limit=()
command -v timeout >/dev/null && limit=(timeout 600)
pass=0
fail=0
failed=()

for f in "$here"/*-checks.py; do
    name=${f#"$repo"/}
    if "${limit[@]}" python3 -I "$f" >/tmp/run-all.$$ 2>&1; then
        echo "pass  $name ($(grep -c '^ok' /tmp/run-all.$$) checks)"
        pass=$((pass + 1))
    else
        echo "FAIL  $name"
        grep -v '^ok' /tmp/run-all.$$ | tail -15 | sed 's/^/        /'
        fail=$((fail + 1))
        failed+=("$name")
    fi
done
rm -f /tmp/run-all.$$

if [ -d ctr-init ] && command -v go >/dev/null; then
    if [ -z "$(cd ctr-init && gofmt -l .)" ] && (cd ctr-init && go vet ./... && go test -race -count=1 ./...) >/tmp/run-all-go.$$ 2>&1; then
        echo "pass  ctr-init (gofmt, go vet, go test -race)"
        pass=$((pass + 1))
    else
        echo "FAIL  ctr-init (gofmt, go vet or go test)"
        tail -15 /tmp/run-all-go.$$ | sed 's/^/        /'
        fail=$((fail + 1))
        failed+=("ctr-init")
    fi
    rm -f /tmp/run-all-go.$$
else
    echo "skip  ctr-init (go is not installed)"
fi

if command -v gitleaks >/dev/null; then
    if gitleaks dir --no-banner --redact . >/tmp/run-all-gl.$$ 2>&1; then
        echo "pass  gitleaks"
        pass=$((pass + 1))
    else
        echo "FAIL  gitleaks"
        tail -15 /tmp/run-all-gl.$$ | sed 's/^/        /'
        fail=$((fail + 1))
        failed+=("gitleaks")
    fi
    rm -f /tmp/run-all-gl.$$
else
    echo "skip  gitleaks (not installed)"
fi

if [ -f site-patterns.local ]; then
    patterns=$(grep -vE '^\s*(#|$)' site-patterns.local)
    hits=$(git ls-files -z -c -o --exclude-standard | xargs -0 grep -InE "$(echo "$patterns" | paste -sd'|')" 2>/dev/null)
    if [ -z "$hits" ]; then
        echo "pass  instance data (no file matches site-patterns.local)"
        pass=$((pass + 1))
    else
        echo "FAIL  instance data: these lines match site-patterns.local"
        echo "$hits" | head -20 | cut -c1-160 | sed 's/^/        /'
        fail=$((fail + 1))
        failed+=("instance data")
    fi
else
    echo "skip  instance data (no site-patterns.local; make one with a regular expression per line to check your own names)"
fi

echo
echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ] || { printf 'failed: %s\n' "${failed[*]}"; exit 1; }
