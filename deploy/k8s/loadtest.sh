#!/usr/bin/env bash
# Gateway load test on the kind cluster: 1 fixed replica, 4 fixed replicas, then the HPA
# (1 to 4). Each run is a Job inside the cluster (pagerless_gateway.cluster_loadtest) that
# sends requests to the Gateway's `loadtest` route (the in-cluster model stub, 0.3 s per
# answer) and samples the Deployment and HPA every 5 s. Writes
# packages/gateway/results/k8s-hpa.json. Takes about 12 minutes. Run from the repo root
# after deploy/k8s/up.sh.
#
#   USERS=48 FIXED_S=120 HPA_S=240 deploy/k8s/loadtest.sh
#   RUNS=hpa-no-recycle OUT=packages/gateway/results/k8s-hpa-no-recycle.json deploy/k8s/loadtest.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
NS=pagerless
USERS=${USERS:-48}
FIXED_S=${FIXED_S:-120}
HPA_S=${HPA_S:-240}
OUT=${OUT:-packages/gateway/results/k8s-hpa.json}
TMP=$(mktemp -d)

kubectl -n $NS apply -f - >/dev/null <<YAML
apiVersion: v1
kind: ServiceAccount
metadata: { name: loadtest }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: { name: loadtest-read }
rules:  # read the Gateway's replica count and HPA status, nothing else
  - { apiGroups: [apps], resources: [deployments], verbs: [get] }
  - { apiGroups: [autoscaling], resources: [horizontalpodautoscalers], verbs: [get] }
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: { name: loadtest-read }
subjects: [{ kind: ServiceAccount, name: loadtest, namespace: $NS }]
roleRef: { apiGroup: rbac.authorization.k8s.io, kind: Role, name: loadtest-read }
YAML

gateway() {  # helm flags for the Gateway's scaling; waits until the replicas are ready
  helm upgrade pagerless deploy/helm/pagerless -n $NS --reset-then-reuse-values "$@" >/dev/null
  kubectl -n $NS rollout status deployment/gateway --timeout 3m >/dev/null
}

run() {  # label stages hpa-name
  local label=$1 stages=$2 hpa=$3
  echo "== $label ($stages)"
  kubectl -n $NS delete job loadtest --ignore-not-found >/dev/null
  kubectl -n $NS apply -f - >/dev/null <<YAML
apiVersion: batch/v1
kind: Job
metadata: { name: loadtest }
spec:
  backoffLimit: 0
  template:
    spec:
      serviceAccountName: loadtest
      restartPolicy: Never
      containers:
        - name: loadtest
          image: pagerless-gateway:dev
          imagePullPolicy: IfNotPresent
          command: [python, -m, pagerless_gateway.cluster_loadtest, --url, "http://gateway:8090",
                    --stages, "$stages", --label, "$label", --hpa, "$hpa"]
          resources:
            requests: { cpu: 500m, memory: 128Mi }
            limits: { cpu: 1000m, memory: 256Mi }
YAML
  kubectl -n $NS wait --for=condition=complete job/loadtest --timeout 15m >/dev/null
  kubectl -n $NS logs job/loadtest | sed -n 's/^RESULT //p' > "$TMP/$label.json"
  python3 -c "import json,sys; d=json.load(open(sys.argv[1])); s=d['last_stage_second_half']; \
print(f\"   {s['rps']} req/s, p50 {s['p50_ms']} ms, p95 {s['p95_ms']} ms, {s['errors_5xx']} errors\")" "$TMP/$label.json"
}

hpa_from_one() {  # HPA on; start from one idle replica, as after a quiet night
  gateway --set gateway.autoscaling.enabled=true "$@"
  for _ in $(seq 60); do
    [[ $(kubectl -n $NS get deployment gateway -o jsonpath='{.status.replicas}') == 1 ]] && break
    sleep 5
  done
  sleep 20  # let metrics-server report the idle replica before load starts
}

for name in ${RUNS:-fixed-4 fixed-1 hpa}; do
  case $name in
    fixed-4) gateway --set gateway.autoscaling.enabled=false --set gateway.replicas=4
             run fixed-4 "15:4,$FIXED_S:$USERS" "" ;;
    fixed-1) gateway --set gateway.autoscaling.enabled=false --set gateway.replicas=1
             run fixed-1 "15:4,$FIXED_S:$USERS" "" ;;
    hpa)     hpa_from_one
             run hpa "15:4,$HPA_S:$USERS" gateway ;;
    # The first version: clients keep their connections, so new replicas sit idle.
    hpa-no-recycle)
             hpa_from_one --set gateway.maxRequestsPerConnection=0
             run hpa-no-recycle "15:4,$HPA_S:$USERS" gateway
             gateway --set gateway.maxRequestsPerConnection=20 ;;
  esac
done

python3 - "$TMP" "$OUT" <<'PY'
import json, pathlib, platform, subprocess, sys
tmp, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
runs = {p.stem: json.loads(p.read_text()) for p in sorted(tmp.glob("*.json"))}
nodes = json.loads(subprocess.check_output(["kubectl", "get", "nodes", "-o", "json"]))
cap = nodes["items"][0]["status"]["capacity"]
hpa = next((r for k, r in runs.items() if k.startswith("hpa")), {})
first = {}
for s in hpa.get("kube_samples", []):  # seconds until each replica count was first ready
    if s.get("ready") and s["ready"] not in first:
        first[s["ready"]] = s["t"]
result = {
    "runs": runs,
    "hpa_first_ready_at_s": {str(k): v for k, v in sorted(first.items())},
    "_meta": {"node_cpus": cap.get("cpu"), "node_memory": cap.get("memory"),
              "host": platform.platform()},
}
out.write_text(json.dumps(result, indent=1) + "\n")
print(f"wrote {out}; HPA replicas first ready at (s): {result['hpa_first_ready_at_s']}")
PY
