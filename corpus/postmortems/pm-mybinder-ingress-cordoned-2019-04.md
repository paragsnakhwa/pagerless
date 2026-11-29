---
doc_id: pm-mybinder-ingress-cordoned-2019-04
title: 2019-04-03, 30min outage during node pool upgrade
source_url: https://github.com/jupyterhub/mybinder.org-deploy/blob/2c31270c55351cf594ac39f16e21c247ebbf746f/docs/source/incident-reports/2019-04-03-ingress-cordoned.md
license: BSD-3-Clause
attribution: JupyterHub / mybinder.org operators
source_repo: https://github.com/jupyterhub/mybinder.org-deploy.git
source_path: docs/source/incident-reports/2019-04-03-ingress-cordoned.md
source_version: 2c31270c55351cf594ac39f16e21c247ebbf746f
published: '2019-04-03'
---

## Summary

During a Kubernetes version upgrade all nodes running our ingress-controller
pods were cordoned. This went unnoticed and caused 40min of total outage.

## Timeline

All times in GMT+2

### 2019-04-03 12:50

Start of incident. The final two nodes in the old user node pool are cordoned.

### 13:28

Investigation starts after a user reported that mybinder.org was down.

### 13:29

The ingress controller pods were deleted and rescheduled on uncordoned
nodes. Service resumes. Incident ends.

## Lessons learnt

### What went well

List of things that went well. For example,

1. service was quickly restored once outage was reported

### What went wrong

Things that could have gone better. Ideally these should result in concrete
action items that have GitHub issues created for them and linked to under
Action items.

1. Outage went unnoticed for 40minutes

### Where we got lucky

These are good things that happened to us but not because we had planned for them.
For example,

1. A user reported the outage on gitter and someone was around to see it and
   react to it

## Action items

These are only sample subheadings. Every action item should have a GitHub issue
(even a small skeleton of one) attached to it, so these do not get forgotten.

### Technical improvements

1. Update SRE guide to include guidance for moving ingress controller pods
2. Setup our ingress deployment to be robust against nodes being cordoned
