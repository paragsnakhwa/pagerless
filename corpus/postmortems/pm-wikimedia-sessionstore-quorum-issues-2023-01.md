---
doc_id: pm-wikimedia-sessionstore-quorum-issues-2023-01
title: 2023-01-24 sessionstore quorum issues
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-01-24_sessionstore_quorum_issues
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-01-24 sessionstore quorum issues
source_version: '2113171'
published: '2023-01-24'
---

## Summary
Session storage is provided by an HTTP service (Kask) that uses Cassandra for persistence. As part of routine maintenance, one of the Cassandra hosts in eqiad (sessionstore1001) was rebooted.  While the host was down, connections were removed (de-pooled) by Kask, and requests rerouted to the remaining two, as expected.  However, once the host rejoined the cluster, clients that selected sessionstore1001 as coordinator encountered errors (an inability to achieve LOCAL_QUORUM consistency).
This is likely (at least) similar to Incidents/2022-09-15 sessionstore quorum issues (if not in fact, the same issue).

## Timeline
All times in UTC.

20:50 urandom reboots sessionstore1001.eqiad.wmnet (task T325132)
20:54 Cassandra on sessionstore1001 comes back online; Successful wiki edits drop to below half of expected number (OUTAGE BEGINS)
20:57 TheresNoTime notices drop in successful wiki edits, mentions in #wikimedia-operations
21:07 urandom rolling restarts sessionstore service (Kask)
21:09 Manual Critical page in VictorOps from taavi
21:10 Successful wiki edits climb back up to expected levels (OUTAGE ENDS)
21:14 De-pooling eqiad suggested but not yet executed
21:15 urandom notices cessation of issues, announces to #wikimedia-operations

## Detection
Monitoring did not alert; A manual page was issued once TheresNoTime noticed an issue/Users started reporting issues:

21:57:42 <TheresNoTime> Successful wiki edits has just started to drop, users reported repeated "loss of session data" persisting a refresh

As alerts did not fire, manual debugging was used to determine the issue at hand. It took little time to determine that SessionStorage was the issue.

## Conclusions
### What went well?
Once the issue was identified, resolution was relatively quick

### What went poorly?
The dramatic detected session loss should have probably paged automatically

### Where did we get lucky?
TheresNoTime was able to catch the issue before any users/alerting systems alerted us.

## Links to relevant documentation
There is limited documentation on Kask debugging and behaviour.

## Actionables
Setup notifications for elevated 500 error rate (sessionstore) (task T327960)  Done
Notifications from service error logs(?) (task T320401)  Done
Determine root cause of unavailable errors (i.e. "cannot achieve consistency level") (task T327954)  Done
De-pool datacenter prior to hosts reboots (as an interim to properly fixing the connection pooling)  Done

## Scorecard
