---
doc_id: pm-wikimedia-wdqs-500-errors-2025-02
title: 2025-02-27 wdqs 500 errors
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-02-27_wdqs_500_errors
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-02-27 wdqs 500 errors
source_version: '2278267'
published: '2025-02-27'
---

## Summary
For approximately 40 minutes, the percentage of failed queries to the Wikidata Query Service increased by 2x, reaching 12x at its peak. More details in this Etherpad

## Timeline
All times in UTC.
Note that this timeline assumes that today's Mediawiki extension deploy was the root cause. This has not been definitely proven, but I (Brian King) believe it's the best explanation based on the evidence.

14:04 This mediawiki extension CR was merged/deployed
14:10 WDQS query failure rate begins to rise
14:23 Alerts/pages on call FIRING: ATSBackendErrorsHigh: ATS: elevated 5xx errors from wdqs.discovery.wmnet
Problems with Mediawiki extension deploy noted in #wikimedia-operations:
[14:28:12] <kart_> TheresNoTime: There are exceptions in debug servers. Anything going with it?
[14:29:45] <TheresNoTime> kart_: ah, that looks related to your patch yes, shall we rollback?
14:41 CR reverted and revert deployed
14:50 WDQS query failure percentage begins to drop back to normal levels

## Detection
Issue first detected by: l FIRING: ATSBackendErrorsHigh: ATS: elevated 5xx errors from wdqs.discovery.wmnet
Did the appropriate alert(s) fire?
yes
Was the alert volume manageable?
yes
Did they point to the problem with as much accuracy as possible?
Not perfectly, but good enough

## Conclusions
### What went well?
The issue was spotted quickly, and rolled back quickly.

### What went poorly?
The issue wasn't spotted until it was rolled out in production.

### Where did we get lucky?
## Links to relevant documentation
Wikidata Query Service/Technical interactions#Constraints on using WDQS/WCQS as part of the Wikimedia Foundation use cases

## Actionables
WikimediaCampaignEvents seems to have a dependency on WDQS. Review this dependency with developers and Service Ops to ensure stakeholder expectations are in line with the constraints mentioned in WDQS docs.

## Scorecard
