---
doc_id: pm-wikimedia-s6-master-failure-2022-10
title: 2022-10-15 s6 master failure
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2022-10-15_s6_master_failure
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2022-10-15 s6 master failure
source_version: '2033652'
published: '2022-10-15'
---

## Summary
The s6 master, db1131, went offline due to a bad DIMM. We rebooted it via ipmitool and restarted mariadb, then failed over to db1173 and depooled db1131.

## Timeline
All times in UTC, 2022-10-15.

17:19 db1131 records a SEL entry: Correctable memory error logging disabled for a memory device at location DIMM_A6. At this point the DIMM has started to fail but the errors are still correctable.
22:37 Last pre-outage edits on frwiki, jawiki, ruwiki.
22:37 db1131, s6 master, experiences multi-bit memory errors in DIMM A6. The machine reboots and then locks up. [OUTAGE BEGINS]
22:40 First paging alert: <icinga-wm> PROBLEM - Host db1131 #page is DOWN: PING CRITICAL - Packet loss = 100%
22:43 Amir1 begins working on an emergency switchover. (task T320879)
22:43 Pages for “error connecting to master” from replicas db1173, db1098, db1113, db1168.
22:44 Amir1 downtimes A:db-section-s6 for the switchover, suppressing any further replica pages.
22:48 Incident opened; rzl becomes IC.
22:48 Amir1 asks for db1131 to be power-cycled (which is much faster than switching over with the master offline).
22:50 rzl posts a new incident as “Investigating” to statuspage.
22:54 Amir1 sets s6 to read-only
22:54 rzl powercycles db1131 via ipmitool
22:57 db1131 begins answering ping; Amir1 starts mariadb
22:59 <Amir1> it should be rw now
23:01 rzl notes no activity on frwiki's RecentChanges, tries a test edit, and gets "The primary database server is running in read-only mode." as MediaWiki is still set to read-only.
23:01 Amir1 turns off read-only mode. [OUTAGE ENDS]
23:01 First post-outage edits on affected wikis.
23:02 Amir1 resumes the originally-planned master switchover from db1131 to db1173, now to prevent recurrence.
23:22 Replicas are finished moving to db1173. Amir1 begins the critical phase of the switchover, which requires another minute of read-only time.
23:24 s6 switchover complete.
23:27 Amir1 depools db1131.
23:47 Incident closed. rzl resolves the statuspage incident.

## Detection
We were paged once for Host db1131 #page is DOWN: PING CRITICAL - Packet loss = 100% about three minutes after user impact began.
We also got paged for MariaDB Replica IO: s6 #page on db1173 is CRITICAL: CRITICAL slave_io_state Slave_IO_Running: No, Errno: 2003, Errmsg: error reconnecting to master repl@db1131.eqiad.wmnet:3306 - retry-time: 60 maximum-retries: 86400 message: Cant connect to MySQL server on db1131.eqiad.wmnet (110 Connection timed out) and identical errors for db1098, db1113, and db1168. Those alerts were redundant but the volume wasn't unmanageable.

## Conclusions
### What went well?
The paging alerts for ping lossage on DB masters meant we got paged within a few minutes, with an immediately clear and actionable signal about the problem and severity.

### What went poorly?
The switchover script is slow to restore the site when a master is hard-down. It’s difficult to get the switchover script to skip its preflight checks, and moving individual replicas takes ~20 minutes, during which the affected section is still read-only. We were able to recover more quickly in this case by rebooting the host, but there’s no guarantee that works.

### Where did we get lucky?
Amir was available to respond promptly when paged at 12:40 AM, even though we have no DBAs in an appropriate time zone.
We were able to bring the machine back up, which shortened the outage. A different hardware failure could have left the machine offline, leaving s6 wikis read-only for the duration of the switchover process.

## Links to relevant documentation
MariaDB/troubleshooting#Emergency failover
MariaDB#Production section failover checklist

## Actionables
task T320994: Check and replace the suspected-failed DIMM.
task T196366: Implement (or refactor) a script to move replicas when the master is not available

## Scorecard
