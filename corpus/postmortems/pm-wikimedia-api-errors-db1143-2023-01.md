---
doc_id: pm-wikimedia-api-errors-db1143-2023-01
title: 2023-01-09 API errors - db1143
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-01-09_API_errors_-_db1143
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-01-09 API errors - db1143
source_version: '2130064'
published: '2023-01-09'
---

## Summary
## Effect for users
We served elevated 5xx to end users for about 10 minutes, between 21:04 and 21:14
Wikidata users noticed they could not get suggestions anymore and created T326590

## Probable cause / chain of events
Someone edited a page or refreshlinks on any of the wikis.
This triggers public static function onLinksUpdateComplete which tries to see if a commons file usage has changed.
A database server in cluster S4 which hosts commons, gets overloaded with 300 queries that are not slow individually but overwhelm the system.
Hundreds of queries of the type SELECT * MediaWiki\Extension\GlobalUsage\GlobalUsage::getLinksFromPage ... are created.
The number of queries on s1 (en.wp) drops.
The affected server db1143 gets depooled, things recover almost instantly.
A massive spike of reads happens on the s1 database cluster, which hosts en.wikipedia, due to the recovery.
A spike of POST traffic to Parsoid happened after after api-appserver recovered, which then saturated parsoid.

## Graphs
5xx spike on appservers

## Timeline
21:02 - first alerts show up on IRC, bot notifies about 'High average GET latency on API appservers'
21:02 - an alerting page was sent for "ProbeDown (ip4_api-https) (3215)". It was ACKed within the same minute (46241)
21:03 - an alerting page was sent for: "PHPFPMTOOBusy api_appserver (3216)"
21:04 - An incident was opened.  dzahn becomes IC.
21:07 - dzahn sends manual page to SRE via Klaxon to ask for help.
21:09 - DBA marostegui joins and immediately identifies db1143 as non-response, depools it from service
21:10 - A shower of recoveries starts almost instantly, traffic recovers.
21:10 - https://phabricator.wikimedia.org/T326590 is created by users noticing broken suggestions service on Wikidata.
21:12 - recovery page is sent for event 3215
21:13 - recovery page is sent for event 3216
21:17 - recovery page is sent for event 3218 *ipv4 probes prometheus eqiad*, api-https has failed probes
21:18 - recovery page is sent for event 3219, *PHPFPMTooBusy parsoid*
21:24 - recovery page is sent for event 3220 *MariaDB Replica Lag: s4*

## Detection
alerting via icinga/alertmanager/victorops - SMS was sent to SREs on on-call duty shift. manual escalation via Klaxon to more SREs.

## Conclusions
Maybe onLinksUpdateComplete should not always lok for commons file usage changes or have some throttle.

### What went well?
alerting worked, reaction time was fast
DBA was available and able to identify and depool the relevant server quickly which almost instantly solved the issue

### What went poorly?
We got more recovery pages than original alert pages or at least some of us and we are not sure why.

### Where did we get lucky?
That this doesn't happen more often.

## Links to relevant documentation
Dbctl#Completely depool a host

## Actionables
Ticket for MediaWiki? - possibly https://phabricator.wikimedia.org/T314020?

## Scorecard
