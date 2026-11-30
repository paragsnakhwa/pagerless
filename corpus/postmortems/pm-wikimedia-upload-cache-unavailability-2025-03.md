---
doc_id: pm-wikimedia-upload-cache-unavailability-2025-03
title: 2025-03-29 Upload cache unavailability
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-03-29_Upload_cache_unavailability
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-03-29 Upload cache unavailability
source_version: '2301855'
published: '2025-03-29'
---

## Summary
…

Swift was overloaded in eqiad because of excessive download of .tiff files
Users accessing media from upload.wikimedia.org saw increased latency or error messages.
Traffic was throttled/blocked using existing tooling.
More details in the linked task and gdoc.

## Timeline
All times in UTC.
15:30 FIRING: VarnishUnavailable: varnish-upload has reduced HTTP availability #page - https://wikitech.wikimedia.org/wiki/Varnish#Diagnosing_Varnish_alerts - https://grafana.wikimedia.org/d/000000479/frontend-traffic?viewPanel=3 - https://alerts.wikimedia.org/?q=alertname%3DVarnishUnavailable
15:30 FIRING: HaproxyUnavailable: HAProxy (cache_upload) has reduced HTTP availability #page - https://wikitech.wikimedia.org/wiki/HAProxy#HAProxy_for_edge_caching - https://grafana.wikimedia.org/d/000000479/frontend-traffic?viewPanel=13 - https://alerts.wikimedia.org/?q=alertname%3DHaproxyUnavailable
15:42: FIRING: [4x] ATSBackendErrorsHigh: ATS: elevated 5xx errors from swift.discovery.wmnet #page
15:37: Status page update “Partial media unavailability”
15:47: Swift frontend in eqiad is restarted
16:03: Throttling rule is applied (/action/cache-upload/T390385)
16:16: Throttling rule is updated
16:10 Incident opened. Jelto becomes IC.
User impact stopped.
16:22 Status page update “A fix has been implemented and we are monitoring the results.“
16:45: Status page update “This incident has been resolved.”
Sunday 2025-03-30
02:00 recurrence [handled by swfrench-wmf urandom krinkle, self-resolved). Throttling rule updated to match slight change in UA
09:17 paged again
09:19 Throttling rule set to ban, swift recovers without other intervention
09:26 Throttling rule set to rate-limit instead of ban
09:34 paged again, rule re-set to ban
User impact stopped.

## Detection
This incident was detected via paging for cache_upload and swift:

## Conclusions
This was a somewhat common traffic incident, as we have seen similar issues in the past. More details in the linked task.

## Links to relevant documentation
https://phabricator.wikimedia.org/T390385

## Actionables
Revisit https://phabricator.wikimedia.org/T360913

## Scorecard
