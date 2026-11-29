---
doc_id: pm-wikimedia-missing-autocomplete-indices-2025-05
title: 2025-05-09 Missing autocomplete indices
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-05-09_Missing_autocomplete_indices
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-05-09 Missing autocomplete indices
source_version: '2300051'
published: '2025-05-09'
---

## Summary
During the incident, users typing in the Wikipedia search bar did not get expected results.

## Timeline
All times in UTC.

2025-05-07 0220 The daily job which creates our autocomplete indices fails (restricted link), causing a subset of English Wikipedia articles to disappear from autocomplete results.
2025-05-07 1554  Bking (Search Platform SRE) merges this patch as a part of our ongoing OpenSearch migration. As a result, the next day's daily job is cancelled and there is no opportunity for the job to fix the autocomplete results.
2025-05-07 1832 User thesavagenorwegian opens this Phab task to report the problem.
2025-05-08 0825 - Dcausse (Search Platform software engineer) routes traffic away from EQIAD. User impact stops.

## Detection
Issue first detected by: The community, see this Phab task.
Relevant alerts: Did not fire

## Conclusions
### What went well?
We (Search Platform) already had a plan to route traffic away from EQIAD, so it was easy to implement.

### What went poorly?
Several community members opened tickets, which suggests noticeable impact.

### Where did we get lucky?
We (Search Platform) already had a plan to route traffic away from EQIAD, so it was easy to implement.

## Links to relevant documentation
T363521 Completion suggester can promote a bad build

## Actionables
Follow up on:
T363521 Completion suggester can promote a bad build
T393786 Document review/refresh for DPE-owned OpenSearch clusters
T393523 Investigate CirrusSearch "Pool queue is full" errors
T393709 Consider hosting autocomplete indices in a separate OpenSearch cluster

## Scorecard
