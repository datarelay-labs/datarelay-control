#!/usr/bin/env bash
# Real restore regression in an owned disposable hosted PG16 cluster only.
# This never calls the installed-host lifecycle or the legacy test stack.
set -Eeuo pipefail
umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
source "$ROOT/scripts/test/native-release-context.sh"
[[ $# -le 1 ]] || exit 2
case "${1:-ci}" in
    ci) admitted_sha="${GITHUB_SHA:-}";;
    release-contract) native_release_context qualify || exit 2; admitted_sha="$EXPECTED_SHA";;
    *) exit 2;;
esac
[[ "$(id -u)" != 0 && "${RUNNER_ENVIRONMENT:-}" == github-hosted &&
   "${GITHUB_REPOSITORY:-}" == datarelay-labs/datarelay-control &&
   "$admitted_sha" =~ ^[0-9a-f]{40}$ && "$(git rev-parse HEAD)" == "$admitted_sha" &&
   -z "$(git status --porcelain)" && -n "${RUNNER_TEMP:-}" &&
   -d "$RUNNER_TEMP" && ! -L "$RUNNER_TEMP" && -O "$RUNNER_TEMP" ]] || {
    echo 'NATIVE_RESTORE_TEST=REFUSED: clean exact-commit unprivileged hosted fixture required' >&2; exit 2;
}
for executable in initdb pg_ctl psql pg_dump pg_restore; do
    [[ -x "/usr/lib/postgresql/16/bin/$executable" ]] || exit 2
done
[[ "$(/usr/lib/postgresql/16/bin/initdb --version)" == *" 16."* ]] || exit 2
# No inherited database connection, test selection or external PG endpoint.
for name in $(compgen -e); do case "$name" in PG*) unset "$name";; esac; done
unset DATABASE_URL TEST_DATABASE_URL PYTEST_ADDOPTS PYTEST_PLUGINS TEST_METRIC_ONTOLOGY PYTHONOPTIMIZE
export NATIVE_TEST_PG16_ROOT=/ PYTHONDONTWRITEBYTECODE=1
work="$(mktemp -d "$RUNNER_TEMP/native-restore-test.XXXXXX")"
rc=0
(umask 022; python3 -m pytest --noconftest -q -p no:cacheprovider \
    --basetemp "$work/pytest" --junitxml "$work/result.xml" \
    tests/test_native_backup_contract.py::test_real_postgres_backup_and_empty_restore) > "$work/private.log" 2>&1 || rc=$?
# The real fixture must run exactly once and pass; pytest skip is not proof.
python3 "$ROOT/scripts/test/native-restore-report.py" "$work/result.xml" "$rc" "$admitted_sha"
