---
doc_id: runbook-kubernetes-node-not-ready
title: Kube Node Not Ready
source_url: https://github.com/prometheus-operator/runbooks/blob/a685d14cf5128bb30e2bf935c3983decd772d885/content/runbooks/kubernetes/KubeNodeNotReady.md
license: Apache-2.0
attribution: prometheus-operator/runbooks contributors
source_repo: https://github.com/prometheus-operator/runbooks.git
source_path: content/runbooks/kubernetes/KubeNodeNotReady.md
source_version: a685d14cf5128bb30e2bf935c3983decd772d885
published: null
---

## Meaning

KubeNodeNotReady alert is fired when a Kubernetes node is not in `Ready`
state for a certain period. In this case, the node is not able to host any new
pods as described [here][KubeNode].

## Impact

The performance of the cluster deployments is affected, depending on the overall
workload and the type of the node.

## Diagnosis

The notification details should list the node that's not ready. For Example:

```txt
 - alertname = KubeNodeNotReady
...
 - node = node1.example.com
...
```

Login to the cluster. Check the status of that node:

```shell
$ kubectl get node $NODE -o yaml
```

The output should describe why the node isn't ready (e.g.: timeouts reaching the
API or kubelet).

## Mitigation

Once, the problem was resolved that prevented node from being replaced,
the instance should be terminated.

See [KubeNode](https://kubernetes.io/docs/concepts/architecture/nodes/#condition)
See [node problem detector](https://github.com/kubernetes/node-problem-detector)
