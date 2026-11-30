---
doc_id: pm-wikimedia-elasticsearch-omega-cluster-failure-2024-03
title: 2024-03-27 Elasticsearch Omega Cluster Failure
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2024-03-27_Elasticsearch_Omega_Cluster_Failure
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2024-03-27 Elasticsearch Omega Cluster Failure
source_version: '2169013'
published: '2024-03-27'
---

## Summary
## Timeline
All times in UTC.

2024-03-27 21:34:03 2024 Brian King (Search Platform SRE) merges a puppet patch that removes omega masters in preparation for decom. Once Puppet is run, soon-to-be-decommed master hosts are firewalled off from the cluster, making it impossible for them to participate in leader election.
2024-03-27 21:45:42 Brian King (Search Platform SRE) runs sre.hosts.decommission cookbook for elastic2037-2054.
~2024-03-27 22:00  Ryan Kemper (Search Platform SRE) notices a "master not discovered exception" (503) from the CODFW omega endpoint
2024-03-27 23:04:41,721 realizing the problem is related to decom work, Brian types "abort" into the cookbook prompt. It stops the network change that it was displaying, but it continues to wipe the disk of one of the active masters (elastic2052).
After several attempts to fix cluster state, Brian, Ryan, and Erik (Search Platform SWE) decide to depool CODFW omega and reconvene the next day.
~Wed Mar 27 23:59 2024 Patch is merged to force omega traffic to eqiad; impact ends
Thurs Mar 28 1300 UTC CODFW Brian restores quorum to the cluster using this procedure
TBA CODFW omega repooled (depends on this patch being merged/deployed)

## Detection
Humans noticed the problem immediately, as it was directly caused by operator error.
No alerts had time to fire.

## Conclusions
### What went well?
Humans noticed the problem immediately and were able to mitigate it.

### What went poorly?
Unexpected cookbook behavior
Too many hosts decommissioned at once, should probably have broken these up into batches.

### Where did we get lucky?
The problem only affected a small cluster in the inactive datacenter.

## Links to relevant documentation
Search#Cluster Quorum Loss Recovery Procedure
Search#Adding new masters/removing old masters

## Actionables
Update docs (done, see "relevant documentation" section above)
All other action items listed in https://phabricator.wikimedia.org/T361288

## Scorecard
