#!/usr/bin/env bash
# Create the kind cluster and install Pagerless with Helm. Run from the repo root:
#
#   deploy/k8s/up.sh                 # with GEMINI_API_KEY set, the Triage agent is on
#
# Needs docker, kind, kubectl and helm (`brew install kind kubectl helm`). Takes about
# 5 minutes the first time (image builds). Overrides, for unusual machines:
#   KIND_CONFIG, KIND_IMAGE   cluster config / node image
#   BUILD                     image build command, called as: $BUILD <Dockerfile> <tag>
#   METRICS_SERVER_IMAGE      if registry.k8s.io is unreachable
set -euo pipefail
cd "$(dirname "$0")/../.."

CLUSTER=pagerless
NS=pagerless
KIND_CONFIG=${KIND_CONFIG:-deploy/kind/cluster.yaml}
MS_VERSION=v0.8.0
THIRD_PARTY=(prom/prometheus:v3.16.0 prom/alertmanager:v0.28.0
  otel/opentelemetry-collector-contrib:0.166.0 redis:7.4-alpine)

# `kind load` fails on multi-platform images pulled into Docker's containerd store ("content
# digest not found"); then save just this machine's platform and import it into the node.
load() {
  local platform
  platform=$(docker version -f '{{.Server.Os}}/{{.Server.Arch}}')
  for img in "$@"; do
    kind load docker-image --name "$CLUSTER" "$img" >/dev/null 2>&1 ||
      docker save --platform "$platform" "$img" |
      docker exec -i "$CLUSTER-control-plane" ctr -n k8s.io images import --digests - >/dev/null
  done
}
build() { if [[ -n "${BUILD:-}" ]]; then $BUILD "$1" "$2"; else docker build -q -f "$1" -t "$2" .; fi; }

if ! kind get clusters | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --config "$KIND_CONFIG" ${KIND_IMAGE:+--image "$KIND_IMAGE"}
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null

echo "== images (built here, loaded into the node: no registry needed)"
for svc in demo triage copilot gateway; do
  build "packages/$svc/Dockerfile" "pagerless-$svc:dev"
done
for img in "${THIRD_PARTY[@]}"; do docker image inspect "$img" >/dev/null 2>&1 || docker pull -q "$img"; done
load pagerless-{demo,triage,copilot,gateway}:dev "${THIRD_PARTY[@]}"

echo "== metrics-server (the HPA reads pod CPU from it)"
ms=https://github.com/kubernetes-sigs/metrics-server/releases/download/$MS_VERSION/components.yaml
if [[ -n "${METRICS_SERVER_IMAGE:-}" ]]; then
  docker image inspect "$METRICS_SERVER_IMAGE" >/dev/null 2>&1 || docker pull -q "$METRICS_SERVER_IMAGE"
  load "$METRICS_SERVER_IMAGE"
  curl -fsSL "$ms" | sed "s|image: registry.k8s.io/metrics-server/metrics-server:.*|image: $METRICS_SERVER_IMAGE|" | kubectl apply -f - >/dev/null
else
  kubectl apply -f "$ms" >/dev/null
fi
# kind's kubelets use self-signed certificates.
kubectl -n kube-system patch deployment metrics-server --type=json -p \
  '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]' \
  >/dev/null 2>&1 || true

echo "== Pagerless"
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
gemini=false
if [[ -n "${GEMINI_API_KEY:-}" ]]; then
  kubectl -n "$NS" create secret generic gemini --from-literal=GEMINI_API_KEY="$GEMINI_API_KEY" \
    --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  gemini=true
else
  echo "   GEMINI_API_KEY not set: every route goes to the model stub and the agent is off"
fi
helm upgrade --install pagerless deploy/helm/pagerless -n "$NS" --set gemini.enabled=$gemini \
  --wait --timeout 5m "$@"
kubectl -n kube-system rollout status deployment metrics-server --timeout 3m >/dev/null

kubectl get pods -n "$NS" -o wide
kubectl get pods -n pagerless-sandbox
cat <<'MSG'

Ready. In separate terminals:
  kubectl -n pagerless port-forward svc/triage 8080:8080      # http://localhost:8080 (incidents + approve)
  kubectl -n pagerless port-forward svc/copilot 8100:8100     # http://localhost:8100
  kubectl -n pagerless-sandbox port-forward svc/checkout 8000:8000
Then: uv run pagerless-demo inject pool     # an alert reaches Triage in about a minute
Load test: deploy/k8s/loadtest.sh            Read-only check: deploy/k8s/check-rbac.sh
Tear down: kind delete cluster --name pagerless
MSG
