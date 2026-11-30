---
doc_id: pm-wikimedia-swift-issues-2022-11
title: 2022-11-04 Swift issues
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2022-11-04_Swift_issues
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2022-11-04 Swift issues
source_version: '2026597'
published: '2022-11-04'
---

## Summary
…

For 49 minutes the Swift/mediawiki file backend returned errors (how many? Which percentage?) for both reads and new uploads.

## Timeline
All times are in UTC.

14:32 (INCIDENT BEGINS)
14:32 jinxer-wm: (ProbeDown) firing: Service thumbor:8800 has failed probes (http_thumbor_ip4) #page - https://wikitech.wikimedia.org/wiki/Runbook#thumbor:8800 - https://grafana.wikimedia.org/d/O0nHhdhnz/network-probes-overview?var-job=probes/service&var-module=All - https://alerts.wikimedia.org/?q=alertname%3DProbeDown
14:32 icinga-wm: PROBLEM - Swift https backend on ms-fe1010 is CRITICAL: CRITICAL - Socket timeout after 10 seconds https://wikitech.wikimedia.org/wiki/Swift
14:38 Incident opened.  denisse becomes IC.
14:41 depool ms-fe2009 on eqiad
14:44 restart swift-proxy on ms-fe1010
14:48 restart swift-proxy on ms-fe1011
14:51 restart swift-proxy on ms-fe1012
14:52 repool ms-fe2009 on eqiad
14:54 Statuspage incident posted “Errors displaying or uploading media files.”
15:00 restart swift-proxy on codfw
15:01 recovery of the ms-fe2* instance
15:21 (INCIDENT RESOLVED) (Statuspage updated)

## Detection
The issue was detected automatically and the engineers On Call received a page from Splunk on Call
Alerts that fired during the incident:

Incident #3133
Incident #3134
Incident #3135
Incident #3136
Incident #3137
The alerts that fired were useful for the engineers to solve the incident.

## Conclusions
### What went well?
Automated monitoring detected the incident
Several engineers helped debug the issue

### What went poorly?
Our documentation for Swift could be updated.

### Where did we get lucky?
An expert in the Swift service was present
We had unused hardware laying around

## Links to relevant documentation
2022-11-01 Swift issues
2022-11-04 Swift issues (II)

## Actionables
Investigate why the alerts scalated to batphone even when the engineers on call have already ACK'd the initial alert.
Add runbooks, documentation on how to troubleshoot this issues.

## Scorecard
