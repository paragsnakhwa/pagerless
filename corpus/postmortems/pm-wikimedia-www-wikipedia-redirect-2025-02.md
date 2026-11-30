---
doc_id: pm-wikimedia-www-wikipedia-redirect-2025-02
title: 2025-02-28 www.wikipedia.org redirect
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-02-28_www.wikipedia.org_redirect
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-02-28 www.wikipedia.org redirect
source_version: '2281215'
published: '2025-02-28'
---

## Summary
An incorrect Apache configuration was deployed, which led to an infinite redirect of www.wikipedia.org to itself, preventing its access. Due to CDN cache this was not immediately apparent, as caches can last up to 24 hours. So during the following night, as cache servers expired its result code, it started making the page unavailable to some users, with a slow ramp up, starting around 3:30 for a small number of users and expanding to a majority (but not all) of users by around 9 am (all times in UTC). Actual wiki application (content reading and editing) was not affected, but due to the homepage being the entry point of searching content of some users (specially non-expert users), some people reported that Wikipedia was down due to the high visibility of the impact.

## Timeline
All times in UTC.
27-feb:

13:42 - deploy https://gerrit.wikimedia.org/r/c/operations/puppet/+/1080357 (due to caching, initial impact is efectually 0)
28-feb:

~3:30 excess 301 redirects start on eqiad VISIBLE OUTAGE STARTS HERE (very slow ramp up)
~4:42 excess 301 redirects start on drmrs
08:25 - Task opened Wikipedia central page (https://www.wikipedia.org) fails to load with Too Many Redirects error task T387549
09:29 jcrespo alerts on call responders: we have a full blown outage https://www.wikipedia.org/. Initial reproduction conversation starts, as it cannot be replicated reliably (due to cache)
09:36 - Status panel update Investigating - We are aware that many users are having trouble accessing the portal www.wikipedia.org for excessive redirects, and we are investigating.
09:43  Incident opened.  Jcrespo becomes IC.
09:45 - 09:50 Vgutierrez, Elukey and Joe narrow down the issue to not being cache layer, but mediawiki and point to yesterday's deploy https://gerrit.wikimedia.org/r/c/operations/puppet/+/1080357 The decision is to revert and purge caches.
10:05 Revert is merged after CI runs and deployment started
10:16 https://gerrit.wikimedia.org/r/c/operations/mediawiki-config/+/1123601 (unrelated) is causing errors, preventing a clean revert
10:20 Revert is merged on codfw, cache purging done. Issue is fixed on codfw an dependent caches, but continues on eqiad
10:35 Deploy to fix https://gerrit.wikimedia.org/r/c/operations/mediawiki-config/+/1123601  is done on both dcs, cache purged on eqiad OUTAGE FINISHES HERE
10:57 After several users confirm the issue is gone, the incident is considered resolved, status page and task updated

## Detection
No page or alert went off in the infrastructure. The issue was detected when users reported "wikipedia being down" on social media, and jcrespo pinged the people on call to start the incident response process.
A task was filed rather promptly, but it didn't reach SREs as it was (correctly) classified as a #Wikimedia-portals issue, but not with an SRE/Incident tag that was visible to real-time incident responders.

## Conclusions
### What went well?
When pinged, the right people with the right knowledge jumped in to help (on call, traffic, service ops, databases), even on domains people are not familiar with
Users reported promptly visible issues on external websites, social media and phabricator
Status page reflected reality relatively promptly and was seen being actively used in the wild to get information of the status of the fix

### What went poorly?
On change deploy, basic usability of the site was (if any) tested through the cache later, and not to the uncached mechanisms (command line, uncached web browser cache, etc.)
No page or alert went off both at mediawiki side or on cache side for a very visible entry point to our websites
A small amount of people have ever modified the status page, despite being demonstratively very useful to end users.
Incident documentation is hard to navigate and use, even by veteran incident responders
Tests in the commit were not thorough enough - such a scenario should have been included in httpbb tests instead of the more rudimentary tests given.

### Where did we get lucky?
If Jaime hadn't seen user complains on social media, how much time would have passed until incident response process was started?

## Links to relevant documentation
…
Add links to information that someone responding to this alert should have (runbook, plus supporting docs). If that documentation does not exist, add an action item to create it.

## Actionables
Rewrite a more thorough patch for the intended behavior that includes checks for infinite redirect (https://gerrit.wikimedia.org/r/c/operations/puppet/+/1123622)
Create a list of action items that will help prevent this from happening again as much as possible. Link to or create a Phabricator task for every step.
Add the #Sustainability (Incident Followup) and the #SRE-OnFire  Phabricator tag to these tasks.

## Scorecard
