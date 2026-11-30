#!/usr/bin/env bash
# Install the free5gc umbrella chart directly on a microk8s node (no OSM).
# Usage: scripts/deploy-helm.sh [release] [namespace]
# Env:   MASTER_IF  interface used as ipvlan master (default: the default-route interface)
#        CHART      chart archive (default: packages/free5gc-1.1.7.tgz)
#        HELM, KUBECTL  commands (default: microk8s helm3, enabled on demand / microk8s kubectl)
#        WAIT_S     seconds to wait for all pods to be ready (default 900, 0 = do not wait)
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
release=${1:-free5gc}
namespace=${2:-free5gc}
chart=${CHART:-$root/packages/free5gc-1.1.7.tgz}
helm=${HELM:-}
if [ -z "$helm" ]; then
  sudo microk8s enable helm3 >/dev/null
  helm="sudo microk8s helm3"
fi
kubectl=${KUBECTL:-sudo microk8s kubectl}
wait_s=${WAIT_S:-900}
iface=${MASTER_IF:-$(ip -o route show default | awk '{print $5; exit}')}
[ -n "$iface" ] || { echo "cannot determine the master interface; set MASTER_IF" >&2; exit 2; }

sets=()
for n in n2 n3 n4 n6 n9; do
  sets+=(--set "global.${n}network.masterIf=${iface}")
done

echo "==> installing $release in $namespace (ipvlan master: $iface)"
$helm upgrade --install "$release" "$chart" --namespace "$namespace" --create-namespace \
  -f "$root/values/mongodb-legacy-image.yaml" "${sets[@]}" --timeout 5m

[ "$wait_s" -gt 0 ] || exit 0
end=$((SECONDS + wait_s))
while [ "$SECONDS" -lt "$end" ]; do
  pods=$($kubectl -n "$namespace" get pods --no-headers 2>/dev/null | grep -v Completed || true)
  total=$(printf '%s\n' "$pods" | grep -c . || true)
  ready=$(printf '%s\n' "$pods" | awk '{split($2,a,"/"); if ($3=="Running" && a[1]==a[2]) n++} END{print n+0}')
  echo "pods ready $ready/$total"
  if [ "$total" -gt 0 ] && [ "$ready" -eq "$total" ]; then exit 0; fi
  sleep 20
done
echo "pods not ready within ${wait_s}s" >&2
$kubectl -n "$namespace" get pods >&2 || true
exit 1
