---
doc_id: pm-wikimedia-s4-x1-write-overload-2024-07
title: 2024-07-21 s4 and x1 write overload
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2024-07-21_s4_and_x1_write_overload
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2024-07-21 s4 and x1 write overload
source_version: '2211344'
published: '2024-07-21'
---

## Summary
Database servers became unavailable with errors like Wikimedia\Rdbms\DBUnexpectedError: Database servers in extension1 are overloaded. In order to protect application servers, the circuit breaking to databases of this section have been activated. Please try again a few seconds.
This is because s4 gets overloaded and it brings down x1 with itself, bringing down services.
A previous incarnation of this incident occurred on 2024-07-13.

## Timeline
SAL log
All times in UTC.
2024-07-21

20:57 Write queries begin to exceed 400 wr/s
20:59 5XX errors begin being served (OUTAGE BEGINS)
21:01 Metrics no longer collected due to server overwhelm
21:03 Metrics begin collecting again
21:09 5XX errors return to nominal rates (OUTAGE ENDS)
22:14 Gerrit change 1055629 merged in to reduce write load
22:44 Gerrit change 1055629 deployed

## Detection
Automated alerting fired at 21:00 and 21:01:

<jinxer-wm> FIRING: PHPFPMTooBusy: Not enough idle PHP-FPM workers for Mediawiki mw-api-ext at eqiad: 0.06649% idle - https://bit.ly/wmf-fpmsat - https://grafana.wikimedia.org/d/U7JT--knk/mw-on-k8s?orgId=1&viewPanel=84&var-dc=eqiad%20prometheus/k8s&var-service=mediawiki&var-namespace=mw-api-ext&var-container_name=All - https://alerts.wikimedia.org/?q=alertname%3DPHPFPMTooBusy

<jinxer-wm> FIRING: MediaWikiHighErrorRate: Elevated rate of MediaWiki errors - kube-mw-api-ext - https://wikitech.wikimedia.org/wiki/Application_servers/Runbook - https://grafana.wikimedia.org/d/000000438/mediawiki-exceptions-alerts?panelId=18&fullscreen&orgId=1&var-datasource=codfw%20prometheus/ops - https://alerts.wikimedia.org/?q=alertname%3DMediaWikiHighErrorRate

At 21:04, Amir became active on the channel (<Amir1> we just had another one)

## Actionables
Switchover s4 master (db1238 -> db1160)

## Scorecard
