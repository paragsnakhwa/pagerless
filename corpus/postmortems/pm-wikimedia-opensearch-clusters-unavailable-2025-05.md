---
doc_id: pm-wikimedia-opensearch-clusters-unavailable-2025-05
title: 2025-05-29 OpenSearch clusters unavailable
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-05-29_OpenSearch_clusters_unavailable
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-05-29 OpenSearch clusters unavailable
source_version: '2307568'
published: '2025-05-29'
---

## Summary
## Timeline
2025-05-28 15:17 inflatador (aka bking, Data Platform SRE), bans 15 elastic/opensearch hosts (SAL link) in preparation for decommission (Phab task).
2025-05-28  21:08 inflatador merges this Puppet patch, which removes access to the cluster for all hosts targeted by the patch (elastic/cirrussearch10[53-67]). Because some of these hosts still hold primary shards, removing the hosts causes ~60 indices to go into red (unwriteable) state.
2025-05-28  21:27 CirrusStreamingUpdaterFlinkJobUnstable alerts begin to fire, as the update pipeline is unable to write to these indices
2025-05-29  07:24 dcausse starts troubleshooting (source: #wikimedia-search IRC)
2025-05-29  08:56 dcausse opens this Slack thread in #data-platform-sre. btullis (Data Platform SRE) begins to assist.
2025-05-29  09:29 dcausse deletes red indices, which restores the cluster to green (writeable) status. The update pipeline begins to recover.
2025-05-29  09:47 dcausse begins work on restoring the broken indices.
2025-05-29  14:50 all indices are recovered. Incident ends

## Detection
Human or automated alert? Human (dcausse)
Alerts that fired CirrusStreamingUpdaterFlinkJobUnstable , see above
Where the alerts appropriate? Yes, but many alerts did not fire because they were suppressed (and they were suppressed because we were doing maintenance work on the cluster, ref https://phabricator.wikimedia.org/T388610)

## Conclusions
### What went well?
### What went poorly?
Banning the nodes didn't work as expected (banning is a best-effort action)
No maintenance plan/runbook for a fairly large operation (we probably won't ever need to decommission more than 5 of the same type of server at the same time again)
Important tools (snapshots, dashboards and logging) were not available or insufficiently documented

### Where did we get lucky?
The datacenter was depooled, so there was no user impact

## Links to relevant documentation
Search/Elasticsearch Administration#Operations

## Actionables
T395356 Re-enable snapshot repos in production Cirrussearch
T392222 Create ops-focused OpenSearch dashboard
T395571 Verify/fix Logstash pipeline for Search Platform-owned OpenSearch clusters
Add the #Sustainability (Incident Followup) and the #SRE-OnFire  Phabricator tag to these tasks.

## Scorecard
