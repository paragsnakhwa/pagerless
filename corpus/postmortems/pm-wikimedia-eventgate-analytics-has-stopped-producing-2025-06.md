---
doc_id: pm-wikimedia-eventgate-analytics-has-stopped-producing-2025-06
title: 2025-06-30 eventgate-analytics has stopped producing events
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-06-30_eventgate-analytics_has_stopped_producing_events
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-06-30 eventgate-analytics has stopped producing events
source_version: '2320832'
published: '2025-06-30'
---

## Summary
A mediawiki config change inadvertently disabled MediaWiki logging via EventBus The change was reverted and the event production rate is back to pre-incident levels. . This incident impacted all MediaWiki streams routed through eventgate-analytics:

api-gateway.request
mediawiki.api-request
mediawiki.cirrussearch-request
'/^swift\.(.+\.)?upload-complete$/'
wdqs and wcqs streams were not affected by this incident.

## Timeline
All times in UTC.

2025-06-25 09:46 OUTAGE BEGINS
2025-06-30 09:13 Martin Urbanec (Software Engineer - Growth) reports data loss for event.mediawiki_api_request. Gabriele Modena (Software Engineer - Data Platform Engineering) and Joseph Allemandou (Software Engineer - Data Platform Engineering) start an investigation. Data is missing for all eventgate-analytics streams.
2025-06-30 10:31 Ben Tullis  (SRE - Data Platform Engineering) Gabriele Modena Joseph Allemandou Sam Smith (Software Engineer - Data Platform Engineering) triage. Sam Smith identifies a mediawiki configuration change that caused the incident in this SAL log https://sal.toolforge.org/log/yf97ppcB8tZ8Ohr0dNWN . Gabriele Modena creates a revert. Sam Smith coordinates an emergency deployment https://sal.toolforge.org/log/I-2UwJcBvg159pQrvGdF .
2025-06-30 11:41 OUTAGE ENDS

## Detection
The EventBus MediaWiki extension publishes events to the Event Platform on certain state changes and user interactions. Those events are periodically collected into tables in the Data Lake.
event.mediawiki_api_request is one such table, containing logs for API requests that are often useful to MediaWiki developers troubleshooting errors or analyzing API usage patterns.
The issue was detected by Martin Urbanec as missing data in a hive table. No alert fired for this issue. Once we noticed that data was missing from Kafka, we investigated eventgate-analytics and EventBus producers. We realized that eventgate-analytics stopped producing events (event rate went to 0) on 2025-06-25 at 09:46UTC.  Sam Smith identified a MediaWiki configuration change that correlated with the incident start time. We observed that the traffic drop in eventgate-analytics correlated with a traffic drop, for the same streams, in EventBus suggesting that eventgate-analytics was not losing messages, but rather MediaWiki stopped producing. Moreover, the drop was not sudden but smoothed over a time window suggesting that a queue was draining rather than a loss of connectivity.

After inspecting the config change, we determined that was the root cause and reverted.

## Conclusions
Event production rate is back to pre-incident levels. We won't be able to backfill lost events for the following streams (and downstream hive datasets):

api-gateway.request
mediawiki.api-request
mediawiki.cirrussearch-request
'/^swift\.(.+\.)?upload-complete$/'
wdqs and wcqs streams were not affected by this incident.

### What went well?
Once detected, the issue was root caused and resolved quickly.

### What went poorly?
Detection was manual. No alert fired.
The issue has been ongoing for several days without being noticed.

### Where did we get lucky?
…
OPTIONAL: (Use bullet points) for example: user's error report was exceptionally detailed, incident occurred when the most people were online to assist, etc

## Links to relevant documentation
…
Add links to information that someone responding to this alert should have (runbook, plus supporting docs). If that documentation does not exist, add an action item to create it.

## Actionables
task T398187Add alerting to eventbus and eventgate for drastic changes in event rate production.

## Scorecard
