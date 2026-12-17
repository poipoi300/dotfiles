#!/bin/sh
# ACTIONS_RUNNER_HOOK_JOB_STARTED: this runner only takes jobs started by a push to the
# repository's default branch or by workflow_dispatch. A pull request, even from a fork
# whose workflow file names this runner, fails here before any of its steps run.
set -eu
case "${GITHUB_EVENT_NAME:-}" in
  push | workflow_dispatch) ;;
  *) echo "::error::This self-hosted runner refuses '${GITHUB_EVENT_NAME:-unknown}' jobs (push and workflow_dispatch only)."; exit 1 ;;
esac
default=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["repository"]["default_branch"])' "$GITHUB_EVENT_PATH")
if [ "${GITHUB_REF:-}" != "refs/heads/$default" ]; then
  echo "::error::This self-hosted runner only runs jobs on refs/heads/$default, not ${GITHUB_REF:-unknown}."
  exit 1
fi
