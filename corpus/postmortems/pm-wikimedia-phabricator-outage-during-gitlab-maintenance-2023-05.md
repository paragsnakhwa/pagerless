---
doc_id: pm-wikimedia-phabricator-outage-during-gitlab-maintenance-2023-05
title: 2023-05-02 Phabricator outage during GitLab maintenance
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-05-02_Phabricator_outage_during_GitLab_maintenance
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-05-02 Phabricator outage during GitLab maintenance
source_version: '2085763'
published: '2023-05-02'
---

## Summary
During a planned GitLab maintenance to switch the main GitLab host from codfw to eqiad Phabricator users noticed that they were not able to load tasks, instead seeing an ""Unhandled Exception ("RuntimeException")" message.
The following errors were observed in the logs:

Based on the above findings a decision was made to abandon the planned maintenance and take GitLab out of maintenance mode. This resulted in Phabricator tasks loading as expected, other than a short caching period for already open tasks.

The most likely cause of the incident was a Phabricator widget deployed in T324149

## Timeline
All times in UTC.

2023-03-15 21:36: GitLab Phabricator widget is deployed T324149#8700128
2023-05-02 08:14 OUTAGE BEGINS: first notification of Phabricator outage on IRC
2023-05-02 08:20 Decision is made to stop the GitLab maintenance, GitLab is restarted to bring up all the services
2023-05-02 08:24 OUTAGE ENDS: confirmation that service has been restored
2023-05-04 17:12 Fix is deployed for Phabricator widget T333347#8827402

## Detection
The issue was brought to our attention by users in the #wikimedia-operations IRC channel. There were no automated alerts as the Phabricator service was up and pages were loading, but displaying an error instead of expected contents

## Conclusions
### What went well?
Stoping the maintenance and restoring the service was quick and straightforward
Fix was found and deployed fast

### What went poorly?
The Phabricator widget was deployed a few days after the previous longer GitLab maintenance (eqiad to codfw switch). Since then we had a few shorter downtimes (e.g. security updates) and even though they were noticed (see T333347), they were brief enough to not show on our radar.
T333347 was not on teams radar

### Where did we get lucky?
There was a running conference call for the GitLab maintenance so it was easy to coordinate the troubleshooting, make a decision and restore service.
GitLab maintenance was not urgent and could be postponed to a later date
Phabricator errors were detected fast, easy rollback was possible at that point in the maintenance

## Links to relevant documentation
GitLab/Failover

## Actionables
T333347 will be used to troublehoot the widget behavior.
Maybe create blackbox checks for certain tasks? (like https://phabricator.wikimedia.org/T1)

## Scorecard
