---
doc_id: pm-wikimedia-papal-announcement-traffic-surge-2025-05
title: 2025-05-08 Papal announcement traffic surge
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-05-08_Papal_announcement_traffic_surge
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-05-08 Papal announcement traffic surge
source_version: '2345734'
published: '2025-05-08'
---

## Summary
The announcement of the election of a new Pope is an event that has a reputation for causing sudden traffic surges against news sites, which then cause user-visible outages during peak demand -- Wikipedia included.

Readership reaching up to 800kreq/s (more than 6x usual traffic), sustaining at ~500k req/s
CDN egress bandwidth peaked at 134 gigabit/sec (more than 2x usual)
This breaks our previous all-time traffic record by more than 2x
Previous record was ~300kreq/s (at the time, 2x usual traffic), from 8 September 2022, when the death of Queen Elizabeth II was announced https://grafana.wikimedia.org/goto/bfAtojxHR
User-facing impacts were minimal, and much better than feared:
Some(?) European users received error pages or very slow loading speeds for a duration of about 10 minutes while our esams (Amsterdam) datacenter was overloaded
Many editors encountered edit conflicts, although this is largely unavoidable in breaking news events
Some users of on-wiki search received errors
In the past, papal election announcements have caused extended outages across all wikis, for causes similar to the Michael Jackson effect.
Mitigations made at the time:
Some traffic from esams (Amsterdam) was temporarily rebalanced to drmrs (Marseille)

## Conclusions
### What went well?
In essence: lots of engineering work over the past few years allowed us to remain online during this event.
Below is a list in approximate order of significance for handling this traffic surge, or for handling future exceptional load events.

We built drmrs, our datacenter site in Marseilles.  Without drmrs taking half the European load during the event, esams would certainly have failed – and that would give us the unpleasant decision between being hard-down for all of Europe until traffic relented, or risking potentially turning the European outage into a globally-cascading one, if we had attempted to distribute European load among the remaining global datacenters.
We wrote and have been deploying Liberica, our state-of-the-art load balancer, which includes Katran's scalable data plane.  During the event, our legacy IPVS load balancers in esams reported processing over 1 million packets per second and sustaining more than 5 million simultaneous connections – both of which we know to be at or beyond the architectural limits of IPVS as we use it.  We believe that IPVS is the component that overloaded and caused user-visible issues for esams traffic, which emphasizes the importance of continuing the liberica deployment and adopting Katran. Since this event, liberica/Katran has demonstrated handling over 6Mpps without any issues or degradation: https://grafana.wikimedia.org/goto/mWo5vuyNR
We built magru, our datacenter site in São Paulo.  Even though it presently handles traffic for only some of South America, magru traffic peaked at 90krps during the event – one eighth of global CDN traffic.  Without magru, this traffic would have hit a mix of codfw and eqiad, potentially causing an overload there as well.
Migration of the MediaWiki app layer to Kubernetes, in particular the change to using a larger number of instances with a smaller number of PHP-FPM workers per instance, allowed the app layer to sustain higher worker utilization without major user impact.  On bare metal, we could only reach 60% utilization of  PHP workers before starting to encounter serious latency degradation – so 60-65% was effectively our 'redline' utilization.  But on Kubernetes this isn't the case: utilization in eqiad peaked at 75% on mw-web and even exceeded 80% for a sustained period on mw-api-ext, without a serious latency hit.  In addition, although we did not do so here, Kubernetes also allows us to easily add app-layer capacity when needed in response to increased load.
We implemented MediaWiki Multi-DC, giving us extra capacity and resilience for read-only requests, even once the CDN edge cache is out of the picture.  At the time, our secondary dc (codfw) was handling about 5k rps, or between 1/3rd to 1/4th of the total global appserver traffic, which gave headroom for eqiad to absorb a +33% increase in load when the name was announced.
Request coalescing inside our CDN edges saved us about 2krps of traffic to the MediaWiki app layer.  Without this, the peak of the event would have increased app layer load by an additional 15% of its normal traffic.  With request coalescing, the event "only" increased app layer load by ~33% of its normal traffic.
Ongoing MediaWiki performance cleanups reduced lock contention, improved efficiency of DB queries, and removed bottlenecks before we run into them.  Some examples of this work are epics like T302623 and T322528, but there are many others.

(Please do note the differences above between CDN traffic and appserver traffic -- one appserver request is much more expensive than one CDN request.)

### What went poorly?
The announcement was during the European early evening, which is usually when the daily global peak in traffic occurs.

### Where did we get lucky?
The announcement was during the European early evening, which is during business hours for most of the WMF SRE team and other technical staff.

## Timeline
All times in UTC.

## Detection
Automated monitoring detected the esams outage. However, many humans were already watching very closely.

## Links to relevant documentation
Michael Jackson effect

## Actionables
…

## Scorecard
