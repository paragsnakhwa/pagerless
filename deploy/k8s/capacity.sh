#!/usr/bin/env bash
# Gateway capacity with k6 (Go, light on CPU), for when the Python load generator in
# loadtest.sh would be the bottleneck. Set the Gateway's replicas first, then:
#
#   deploy/k8s/capacity.sh <label> <virtual users>        # DUR=240s for a longer run
#
# Prints req/s, p50/p95 and failures; the full k6 summary goes to /tmp/k6-<label>.log.
# Results of 2026-12-07: packages/gateway/results/k8s-capacity-k6.json.
set -euo pipefail
cd "$(dirname "$0")/../.."
kubectl -n pagerless create configmap k6-script --from-file=deploy/k8s/k6-gateway.js \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
label=$1; vus=$2
kubectl -n pagerless delete job k6 --ignore-not-found >/dev/null
cat <<YAML | kubectl -n pagerless apply -f - >/dev/null
apiVersion: batch/v1
kind: Job
metadata: { name: k6 }
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      containers:
        - name: k6
          image: grafana/k6:latest
          imagePullPolicy: IfNotPresent
          args: [run, --quiet, --summary-export=/dev/stdout, -e, VUS=$vus, -e, DURATION=${DUR:-60s}, /scripts/k6-gateway.js]
          volumeMounts: [{ name: s, mountPath: /scripts }]
          resources: { requests: { cpu: 500m }, limits: { cpu: "1" } }
      volumes: [{ name: s, configMap: { name: k6-script } }]
YAML
kubectl -n pagerless wait --for=condition=complete job/k6 --timeout 5m >/dev/null
kubectl -n pagerless logs job/k6 > /tmp/k6-$label.log
python3 - /tmp/k6-$label.log $label <<'PY'
import json,sys
t=open(sys.argv[1]).read(); i=t.index("\n{")+1 if not t.startswith("{") else 0; d=json.loads(t[i:])
m=d["metrics"]; dur=m["http_req_duration"]
print(sys.argv[2], "req/s", round(m["http_reqs"]["rate"],1), "p50", round(dur["p(50)"]), "p95", round(dur["p(95)"]), "fails", m["checks"]["fails"], "of", m["checks"]["fails"]+m["checks"]["passes"])
PY
