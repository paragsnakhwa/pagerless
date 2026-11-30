---
doc_id: pm-wikimedia-gitlab-data-loss-2023-02
title: 2023-02-28 GitLab data loss
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-02-28_GitLab_data_loss
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-02-28 GitLab data loss
source_version: '2061476'
published: '2023-02-28'
---

## Summary
GitLab was switched to the other data center as a planned maintenance in T329931. During the switchover some configuration had to be changed depending on the instance state (production or replica). The daily restore job was not disabled on the new production host in codfw, resulting in a backup being restored on the production host. So all actions between the backup (Feb 28th 00:04:00) and the restore (Feb 28th 02:00:00) are lost.

## Timeline
All times in UTC.

27 Feb 10:00 gitlab1004 is switched over to gitlab2002 as part of the planned maintenance
27 Feb 12:00 maintenance is over
28 Feb 00:04 backup is triggered on gitlab2002 - Incident begins
28 Feb 02:00 restore is triggered on gitlab2002
28 Feb 02:03 monitoring "probe down" for production host: T330717
28 Feb 02:20: restore is finished - Incident ends

## Detection
The issue was detected by automatic monitoring and task creation (probeDown)  in https://phabricator.wikimedia.org/T330717

## Conclusions
### What went well?
automatic alerting caught the restore on the production host (probe down)
production instance was working normally after the restore (beside data loss)
rsync server was disabled on the production host, preventing restore of replica-backups (which would cause more data loss)

### What went poorly?
Manual configuration changes for the restore timer (profile::gitlab::enable_restore) were not adjusted on the new host
It was assumed backup is handled automatically, depending on the instance status similar to backups
Timers were not double checked after the switchover

### Where did we get lucky?
Only one and a half hours of data loss, could be even worse if backups from the replica would have been restored
Low usage during UTC night, no user reported issues
One connection over SSH during that time at: Feb 28 01:48:25
two merges/other actions in two other projects

## Links to relevant documentation
https://phabricator.wikimedia.org/T329931
GitLab/Failover

## Actionables
Enable and disable restore automatically depending on instance status (https://gerrit.wikimedia.org/r/c/operations/puppet/+/892892) - done
Automate failover/switchover using a cookbook - T330771
Add check of timers after a failover/switchover (manual or automated)?
Add safeguard to restore script for production/active host - T331295

## Scorecard
