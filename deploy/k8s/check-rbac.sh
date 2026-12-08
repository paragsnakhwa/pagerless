#!/usr/bin/env bash
# Ask the API server what Triage's service account may do. Every "no" row must say no.
# Prints a table and exits 1 if any answer differs from the expected one.
set -uo pipefail
SA=system:serviceaccount:pagerless:triage
SB=pagerless-sandbox
fail=0
check() {  # expected verb resource namespace
  local want=$1; shift
  local got
  got=$(kubectl auth can-i --as="$SA" "$@" 2>/dev/null) || true
  [[ "$got" == "$want" ]] && mark=ok || { mark=WRONG; fail=1; }
  printf '%-5s %-4s  kubectl %s\n' "$mark" "$got" "$*"
}
check yes list pods -n $SB
check yes get pods/log -n $SB
check yes list events -n $SB
check no  delete pods -n $SB
check no  create pods/exec -n $SB
check no  patch deployments -n $SB
check no  update deployments/scale -n $SB
check no  get secrets -n $SB
check no  get configmaps -n $SB
check no  list pods -n pagerless
check no  get secrets -n pagerless
check no  list pods -n kube-system
check no  list nodes
check no  create pods -n $SB
exit $fail
