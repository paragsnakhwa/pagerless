---
doc_id: pm-wikimedia-wmcs-toolforge-redis-refusing-connections-2024-04
title: 2024-04-28 WMCS Toolforge Redis refusing connections
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2024-04-28_WMCS_Toolforge_Redis_refusing_connections
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2024-04-28 WMCS Toolforge Redis refusing connections
source_version: '2192385'
published: '2024-04-28'
---

## Summary
Toolforge Redis refused new connections because there were too many active connections. This happened intermittently for 1 hour until the service was restarted manually.

## Timeline
All times in UTC.

13:39 OUTAGE BEGINS. Toolschecker detects a problem and sends a page
13:44 Francesco Negri acks the page and starts investigating. During the investigation (no actions performed) the alert resolves by itself, then triggers again, for 6 times.
14:15 redis-cli info replication shows "slave" on 2 hosts (tools-redis-[56]), and "ERR max number of clients reached" on the third host (tools-redis-7)
14:24 Taavi Väänänen suggests restarting the service
14:26 A Toolforge user (Sohom Datta) reports in #wikimedia-cloud that their tool is unable to connect to Redis
14:35 Francesco Negri fails over Redis from tools-redis-7 to tools-redis-6
14:36 Francesco Negri restarts the service on tools-redis-7 with systemctl restart redis-instance-tcp_6379.service
14:36 OUTAGE ENDS.

## Detection
Toolschecker detected a problem with Redis and Icinga fired an alert. This was routed to Alertmanager and to VictorOps. VictorOps sent a page to the on-call engineer (User:FNegri).

## Conclusions
### What went well?
The alert fired instantly, and we started looking at the issue before receiving any reports from end users.

### What went poorly?
The runbook for the alert did not mention a similar problem happened before and how it was fixed.

### Where did we get lucky?
Taavi happened to be online and was able to provide advice, being the person who resolved the previous occurrence.

## Links to relevant documentation
Portal:Toolforge/Admin/Runbooks/Redis

## Actionables
 Done phab:T363709

## Scorecard
