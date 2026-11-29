---
doc_id: pm-wikimedia-prometheus-down-in-ulsfo-eqsin-2023-05
title: 2023-05-05 prometheus down in ulsfo and eqsin
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-05-05_prometheus_down_in_ulsfo_and_eqsin
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-05-05 prometheus down in ulsfo and eqsin
source_version: '2079440'
published: '2023-05-05'
---

## Summary
### Summary
Two Prometheus instances were updated from Buster to Bullseye.
The services were not working as expected in two data centers.
The Bullseye instances were down for 8 hours, causing loss of observability in two data centers.
The cause of the issue was identified as a corrupted WAL and/or "chunks_heads" directory after synchronization.
The team investigated the issue and found that the corrupted files were preventing the Prometheus instances from starting up properly.
The corrupted files were deleted, and Prometheus was restarted.
The team monitored the services to ensure they were working as expected and observability was restored.

##### Hypothesis:
A race condition may have prevented the Prometheus process from shutting down gracefully in the Buster host, leading to corrupted files being written to disk and then copied to the Bullseye host

## Timeline
All times in UTC.
Step by step outline of what happened:
May 2, 2023
16:00 Data is synchronized from prometheus4001 to prometheus4002 for a Bullseye upgrade
16:43 Failover DNS from prometheus5001 to prometheus5002 in ulsfo [Patch #913194]
21:00 prometheus4002 prometheus@ops[2098503]: level=error ts=2023-05-02T21:00:04.686Z caller=db.go:745 component=tsdb msg="compaction failed" err="WAL truncation in Compact: get segment range: segments are not sequential
May 4, 2023
23:00 Data is synchronized from prometheus5001 to prometheus5002 for a Bullseye upgrade
May 5, 2023
00:27 Outage starts: Failover DNS from prometheus5001 to prometheus5002 in eqsin [Patch #913196]
01:32 denisse@cumin1001: END (PASS) - Cookbook sre.ganeti.reboot-vm (exit_code=0) for VM prometheus4002.ulsfo.wmnet
01:39 denisse@cumin1001: END (PASS) - Cookbook sre.ganeti.reboot-vm (exit_code=0) for VM prometheus5002.eqsin.wmnet
08:15 godog: delete wal and chunks_head from prometheus5002 and prometheus4002 to let prometheus start back up and not crashloop
08:15 Outage ends

## Detection
Automated monitoring detected the alert but a human noticed the outage and triaged it with the alert.

## Conclusions
To prevent similar incidents from happening in the future, the team reviewed their upgrade and alerting procedures to ensure that all necessary checks and tests are performed before updates are applied in production.

### What went well?
Automated monitoring detected the incident

### What went poorly?
Log level for alerts indicating that Prometheus may be down could be increased to CRITICAL.
No paging for Prometheus down

### Where did we get lucky?
No incidents happened at the same time.

## Links to relevant documentation
Sync data from an existing Prometheus host

## Actionables
ThanosCompactHalted error on overlapping blocks. Find and nuke the non-aligned blocks. T335406
Ensure that the replica label is set for all Prometheus hosts. Make puppet fail when replica=unset. T335406
Alert when no data is received from Prometheus in a certain amount of time. T336448
Update the migration procedure on Wikitech. T309979

## Scorecard
