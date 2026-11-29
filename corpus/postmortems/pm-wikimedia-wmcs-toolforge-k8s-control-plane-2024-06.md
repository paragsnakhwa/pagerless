---
doc_id: pm-wikimedia-wmcs-toolforge-k8s-control-plane-2024-06
title: 2024-06-12 WMCS toolforge k8s control plane
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2024-06-12_WMCS_toolforge_k8s_control_plane
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2024-06-12 WMCS toolforge k8s control plane
source_version: '2202118'
published: '2024-06-12'
---

## Summary
System-wide renaming of Kyverno policies overloaded Toolforge Kubernetes control nodes rendering API unresponsive
Lack of working Kubernetes API prevented rollback

## Timeline
14:00 (approximately) resource limits for kyverno are lifted in response to frequent kyverno pod death https://gitlab.wikimedia.org/repos/cloud/toolforge/toolforge-deploy/-/commit/682256e974c5f17f01c1838bb057de9eefeeb492
16:35 Arturo applies https://gitlab.wikimedia.org/repos/cloud/toolforge/maintain-kubeusers/-/merge_requests/42 which results in an epic (and slow) renaming of many resources. This combined with lifted resource limits on Kyverno allows Kyverno to overload the k8s api server
16:40 Incident opened. Andrew  becomes IC.
16:44 Arturo gets shell access on tool control nodes, removes kyverno policies
16:46 Some recovery (test services load) but API remains unresponsive due to CPU overload
16:50 Taavi resizes k8s control nodes from 4 CPUs to 8 CPUs (tools-k8s-control-[7,8,9])
17:00 Lots of kubelet errors saying ‘node not found,’ services failing to register, all services fail on the registry admission webhook
17:04 taavi fixes the registry webhook (maybe?)
17:09 taavi forces everything onto tools-k8s-control-7 which was working, that results in all nodes recovering
17:13 incident resolved
17:25: maintain-kubeusers re-enabled (but kyverno left turned off for now)

## Detection
This issue was detected by Arturo -- during ongoing deployment work he noticed that the k8s API had become unresponsive.
Some alerts followed but only after the incident was open and fixes in progress.

## Conclusions
### What went well?
Quick response, good teamwork, relatively quick diagnosis of the issue

### What went poorly?
An incorrect + undeployed incorrect registry controller config interfered with immediate fixing. It probably should have been deployed immediately after roll-out rather than waiting in place for later discovery.

## Actionables
Fix HA proxy load-balancer health check monitor to not poll nodes where the API is not responding (phab:T367349)
Fix incorrect registry controller config  https://gitlab.wikimedia.org/repos/cloud/toolforge/registry-admission/-/merge_requests/5
Do some more load testing with kyverno before deploying
scale up coredns replicas (phab:T333934)
Verify that kyverno policies match our namespace (phab:T367350)

## Scorecard
