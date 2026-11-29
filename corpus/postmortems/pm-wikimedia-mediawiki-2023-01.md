---
doc_id: pm-wikimedia-mediawiki-2023-01
title: 2023-01-17 MediaWiki
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-01-17_MediaWiki
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-01-17 MediaWiki
source_version: '2061328'
published: '2023-01-17'
---

## Summary
An issue with inconsistent state of deployed code during a backport deployment caused MediaWiki to crash for all logged-in page views.
The root cause of this issue was MediaWiki re-reading and applying changes to extension.json before a php-fpm restart would have picked up changes to the PHP code.

## Timeline
All times in UTC.

18:16 A volunteer starts to backport five patches (3 config changes, one core change and one DiscussionTools change)
18:31 The patches get deployed to the canaries. Some errors are returned, although the canary checks don't prevent the patch from moving forwards presumably due to the short time between the file sync and php-fpm restarts.
18:33 Sync to the entire cluster starts. OUTAGE BEGINS
18:34:51 First user report on IRC
18:34:55 First automated alert: <+icinga-wm> PROBLEM - MediaWiki exceptions and fatals per minute for appserver on alert1001 is CRITICAL: 2.651e+04 gt 100
18:35:42 Backport is cancelled by the deployer. This was during the k8s sync phase, before php-fpm restarts started. This leaves the cluster in an inconsistent state between code on disk and code running until the revert is deployed.
18:37:43 First paging alert: <+jinxer-wm> (FrontendUnavailable) firing: varnish-text has reduced HTTP availability #page
18:39 Revert sync starts
18:48 Revert sync is done OUTAGE ENDS
~19:30 A revised patch is synced successfully

## Detection
Humans and automated alerts detected the issue quickly, and the alert volume was manageable.

## Conclusions
### What went well?
The issue was detected early and the offending patch could be isolated early
Technically in this case time-to-recovery would have been faster if the backport would not have been cancelled. However, in general, the author believes that it is a good thing that the deployer noticed the issue quickly and the first instinct was to deploy a revert, since that is the fastest way to recovery in most cases of faulty patches in this process.
The revert worked as is

### What went poorly?
Canary checks did not catch the issue
Due to the scap backport workflow, deployers don't think about sync order like scap sync-file forced them to do so.
Developers and deployers did not expect that PHP code and other files (extension.json) would not be synced exactly at the same time.
php-fpm restarts take ages to complete, and the Kubernetes deploys happen in between the file sync and php-fpm restarts
wikimediastatus.net was not updated

### Where did we get lucky?
not sure, I think everything went as expected

## Links to relevant documentation
Backport windows/Deployers

## Actionables
TODO: can canary checks detect this issue?

## Scorecard
