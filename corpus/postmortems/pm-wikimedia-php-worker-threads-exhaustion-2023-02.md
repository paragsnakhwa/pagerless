---
doc_id: pm-wikimedia-php-worker-threads-exhaustion-2023-02
title: 2023-02-23 PHP worker threads exhaustion
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-02-23_PHP_worker_threads_exhaustion
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-02-23 PHP worker threads exhaustion
source_version: '2061321'
published: '2023-02-23'
---

## Summary
db1127 was too busy to respond even to the simple statistics queries that the mysql prometheus exporter runs. The MariaDB query killer has a bug in 10.6.10 where queries were not properly killed. This was fixed in 10.6.12. db1127 was one of the remaining hosts to still be on 10.6.10.

## Timeline
SAL log
All times in UTC.

17:17 - Splunk on-call page
17:17 - brett acknowledges
17:23 - Page automatically resolved by SYSTEM
17:24 - Second page fires
17:24 - brett acknowledges
17:25 - DBs identified as culprit (<hnowlan> seems all s7)
17:26 - <cdanis> […] we're not [serving many errors] *yet*, but we need to figure out what's causing this and get it to stop
17:27 - Brett becomes IC
17:29 - <cdanis> […] looks like db1127 is a bit out to lunch
17:31 - cdanis lowers db1127 weight from 400 to 200 via https://wikitech.wikimedia.org/wiki/Dbctl#Changing_weights_for_a_host (<+logmsgbot> !log cdanis@cumin1001 dbctl commit (dc=all): 'db1127 running very hot', diff saved to https://phabricator.wikimedia.org/P44752 and previous config saved to /var/cache/conftool/dbconfig/20230223-173127-cdanis.json)
17:32 - <cdanis> if it doesn't improve shortly I'll depool it entirely
17:33 - <cdanis> […] I think it's mostly under control probably
17:36 - cdanis depools db1127 entirely (<+logmsgbot> !log cdanis@cumin1001 dbctl commit (dc=all): 'so hot right now', diff saved to https://phabricator.wikimedia.org/P44753 and previous config saved to /var/cache/conftool/dbconfig/20230223-173608-cdanis.json)
17:42 - Errors drop to pre-incident rates

## Detection
Automated alert via VictorOps:

Critical: PHPFPMTooBusy api_appserver (php7.4-fpm.service eqiad)

https://grafana.wikimedia.org/d/RIA1lzDZk/application-servers-red-dashboard?panelId=54&fullscreen&orgId=1&from=now-3h&to=now&var-datasource=eqiad%20prometheus/ops&var-cluster=api_appserver The MediaWiki cluster api_appserver in eqiad is experiencing saturation of php7.4-fpm.service workers 9.851% https://bit.ly/wmf-fpmsat Not enough idle php7.4-fpm.service workers for Mediawiki api_appserver at eqiad #page
Alerts Firing:
Labels:
 - alertname = PHPFPMTooBusy
 - cluster = api_appserver
 - prometheus = ops
 - service = php7.4-fpm.service
 - severity = page
 - site = eqiad
 - source = prometheus
 - team = sre
Annotations:
 - dashboard = https://grafana.wikimedia.org/d/RIA1lzDZk/application-servers-red-dashboard?panelId=54&fullscreen&orgId=1&from=now-3h&to=now&var-datasource=eqiad%20prometheus/ops&var-cluster=api_appserver
 - description = The MediaWiki cluster api_appserver in eqiad is experiencing saturation of php7.4-fpm.service workers 9.851%
 - runbook = https://bit.ly/wmf-fpmsat
 - summary = Not enough idle php7.4-fpm.service workers for Mediawiki api_appserver at eqiad #page
Source: https://prometheus-eqiad.wikimedia.org/ops/graph?g0.expr=sum+by%28cluster%2C+service%29+%28phpfpm_statustext_processes%7Bcluster%3D~%22%28api_appserver%7Cappserver%7Cparsoid%29%22%2Cstate%3D%22idle%22%7D%29+%2F+sum+by%28cluster%2C+service%29+%28phpfpm_statustext_processes%7Bcluster%3D~%22%28api_appserver%7Cappserver%7Cparsoid%29%22%7D%29+%3C%3D+0.3&g0.tab=1

### Graphs
## Conclusions
### What went well?
Detection of the issue
Identification of the issue
Remedy of the issue before it became a larger problem

### What went poorly?
### Where did we get lucky?
## Links to relevant documentation
## Actionables
Report this issue upstream (MDEV-30760)  Done

## Scorecard
