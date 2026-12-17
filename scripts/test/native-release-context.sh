# shellcheck shell=bash
# Sourced by machine validation only. No credentials, release authority,
# package operations or host effects are granted by this context check.
native_release_context() {
    local phase="${1:-}" actual
    [[ "$phase" == qualify || "$phase" == post-release ]] || return 2
    [[ "${RUNNER_ENVIRONMENT:-}" == github-hosted &&
       "${GITHUB_REPOSITORY:-}" == datarelay-labs/datarelay-control &&
       "${GITHUB_EVENT_NAME:-}" == workflow_dispatch &&
       "${GITHUB_WORKFLOW:-}" == 'Engineering Release Contract' &&
       "${AUTHORIZED_EXECUTION_CONTEXT:-}" == github-hosted &&
       "${RELEASE_PROFILE:-}" == .engineering/release.yaml &&
       "${RELEASE_PHASE:-}" == "$phase" &&
       "${EXPECTED_SHA:-}" =~ ^[0-9a-f]{40}$ &&
       "${GITHUB_SHA:-}" =~ ^[0-9a-f]{40}$ &&
       "${GITHUB_RUN_ID:-}" =~ ^[0-9]+$ &&
       "${GITHUB_RUN_ATTEMPT:-}" =~ ^[0-9]+$ &&
       -n "${CANDIDATE_ROOT:-}" && -n "${GITHUB_WORKSPACE:-}" &&
       -n "${RUNNER_TEMP:-}" ]] || { echo "Native release context refused" >&2; return 2; }
    actual="$(realpath -e -- "$CANDIDATE_ROOT")" || return 2
    [[ "$actual" == "$ROOT" && "$actual" == "$(realpath -e -- "$GITHUB_WORKSPACE/candidate")" &&
       "$(git -C "$ROOT" rev-parse HEAD)" == "$EXPECTED_SHA" &&
       -z "$(git -C "$ROOT" status --porcelain)" ]] || { echo "Native release candidate identity refused" >&2; return 2; }
}
