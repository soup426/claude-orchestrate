#!/usr/bin/env bash
# Runs every test. None of them needs a systemd session: the guard tests only pipe JSON into the hook.
cd "$(dirname "$0")/.." || exit 2
rc=0
for t in "bash tests/test_sandbox.sh" "bash tests/test_guard.sh" "bash tests/test_gate.sh" "bash tests/test_spawn_guard.sh" "bash tests/test_bash_cap_gate.sh" "bash tests/test_remote_cmd.sh" "bash tests/test_credential_gate.sh" "bash tests/test_grafana_api_guard.sh" "bash tests/test_review_stop_gate.sh" "bash tests/test_stop_judge.sh" "bash tests/test_drift.sh" "bash tests/test_agents.sh" "bash tests/test_web_allow.sh" "bash tests/test_permission_denied_log.sh" "bash tests/test_install.sh" "bash tests/test_grade.sh" "bash tests/test_copy_repo.sh" "bash tests/test_inspector_account.sh" "python3 -I tests/test_write_proposals.py"; do
  echo "== $t"
  $t || rc=1
done
[ "$rc" -eq 0 ] && echo "ALL PASS" || echo "SOME FAILED"
exit "$rc"
