---
doc_id: pm-wikimedia-kafka-jumbo-mirror-makers-2023-09
title: 2023-09-27 Kafka-jumbo mirror-makers
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2023-09-27_Kafka-jumbo_mirror-makers
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2023-09-27 Kafka-jumbo mirror-makers
source_version: '2116523'
published: '2023-09-27'
---

## Summary
= Current status: resolved =

Responders: Luca Toscano ,Balthazar Rouberol, Steve Munene, Joseph Allemandou, David Causse (WDQS), Peter Fischer (WDQS)
Provide some bullet points communicating:

End users of mediawiki projects are not currently affected
We are seeing mirror makers crashing and restarting, when mirroring topics from main-eqiad to kafka-jumbo.
This may have a knock-on effect on our data processing pipelines, but we are not aware of any data loss at the moment.
Wikidata Query Service updates were lagging during the outage, leading to self-throttling of bots and stale data being returned to users.
The mirror-maker processes start up successfully, but then crash at some time afterwards.
They are restarted by systemd, but continue to crash in this loop.
We have not seen any other mirror-maker processes fail

## Timeline
All times in UTC.

20:00 UTC First set of crashes recorded by Icinga, affecting all main_eqiad_to_jumbo_eqiad@0 services
Processes restarted by puppet on each of the servers of the next 30 minutes
20:30 UTC Another slew of crashes followed by recoveries.
20:42 UTC we also received a ‘message rate too low’ alert
PROBLEM - Kafka MirrorMaker main-eqiad_to_jumbo-eqiad average message produce rate in last 30m on alert1001 is CRITICAL: 0 le 0
The topics were effectively blocked from replicating between 20:00 and around 08:08
07:08 UTC Steve Munene reponds on IRC and requests assistance. Luca Toscano and Balthazar Rouberol also begin investigating.
Tests seem to show that running with 9 mirror maker processes is stable, but if we increase the number of mirror maker processes to 15 (which is what puppet wants to do) then it becomes unstable again.
We have seen RecordTooLargeException messages on kafka-main1003. Only this broker.

First and last RecordTooLargeException messages from the /var/log/kafka/server.log file on kafka-main1003.These generation numbers appear generally in sequence, but there are some missing. I don’t know if this is relevant, but here is the list of missing generation numbers from .
10:30 UTC We have been running on 9 mirror maker processes for some time with no problems observed. There have been no more RecordTooLargeException errors on kafka-main1003 since the last one at 08:28
12:30 UTC elukey slowly started re-enabling the mirrormakers over the next 30 minutes
13:00 UTC as the mirrormaker for kafka-jumbo1015 was re-enabled it triggered another failure, with the same logs at the broker side.
13:10 We tried another test by stopping the mirrormaker on kafka-jumbo1001 and starting it on kafka-jumbo1015 - This was stable, which indicates that it is the 15th mirrormaker that causes the instability.
13:45 After some research, documented https://phabricator.wikimedia.org/T347481#9203313 we reason that the only way to fix this bug would be to increase the max.message.size on the kafka-main brokers. However, we don’t want to change this setting on the other clusters, so we have decided instead to limit the number of mirrormaker instances to 9 instead of 15.
14:00 Luca proposes a patch https://gerrit.wikimedia.org/r/c/operations/puppet/+/961397 to exclude mirrormaker from the soon-to-be-decommissioned hosts, kafka-jumbo100[1-6]
14:05 Ben merges and deploys the patch, runs puppet on all kafka-jumbo brokers and removes downtime. Incident resolved.

## Detection
The issue was first detected by Steve Munene and other engineers checking the #wikimedia-analytics IRC channel
We saw lots of Icinga messages like this:
PROBLEM - Kafka MirrorMaker main-eqiad_to_jumbo-eqiad@0 on kafka-jumbo1001 is CRITICAL: PROCS CRITICAL: 0 processes with command name java, regex args kafka.tools.MirrorMaker.+/etc/kafka/mirror/main-eqiad_to_jumbo-eqiad@0/producer\.properties https://wikitech.wikimedia.org/wiki/Kafka/Administration%23MirrorMaker
PROBLEM - Kafka MirrorMaker main-eqiad_to_jumbo-eqiad average message consume rate in last 30m on alert1001 is CRITICAL: 0 le 0 https://wikitech.wikimedia.org/wiki/Kafka/Administration%23MirrorMaker https://grafana.wikimedia.org/d/000000521/kafka-mirrormaker?var-datasource=eqiad+prometheus/ops&var-lag_datasource=eqiad+prometheus/ops&var-mirror_name=main-eqiad_to_jumbo-eqiad
PROBLEM - Kafka MirrorMaker main-eqiad_to_jumbo-eqiad average message produce rate in last 30m on alert1001 is CRITICAL: 0 le 0 https://wikitech.wikimedia.org/wiki/Kafka/Administration https://grafana.wikimedia.org/d/000000521/kafka-mirrormaker?var-datasource=eqiad+prometheus/ops&var-lag_datasource=eqiad+prometheus/ops&var-mirror_name=main-eqiad_to_jumbo-eqiad
We also saw AlertManager alerts like this:
(SystemdUnitCrashLoop) firing: (15)  crashloop on kafka-jumbo1001:9100 - TODO - https://grafana.wikimedia.org/d/g-AaZRFWk/systemd-status - https://alerts.wikimedia.org/?q=alertname%3DSystemdUnitCrashLoop

## Conclusions
We think that the root cause is a bug in our version of Kafka and/or Mirrormaker
This triggers when we increase the number of mirrormaker instances pulling from kafka-main-eqiad to kafka-jumbo to exactly 15 (or probably more)
There is a proposed workaround, but this requires changing the settings of kafka-main, which we did not want to do.

### What went well?
We believe that there was no data loss.

### What went poorly?
We had a period of almost 12 hours when messages weren't being replicated to kafka-jumbo from kafka-main-eqiad.
Poor sandboxing of the WDQS updater test instance caused the production WDQS updater to process too many reconciliation causing excessive lag in eqiad for 2 hours

### Where did we get lucky?
Nothing in particular.

## Links to relevant documentation
Kafka/Administration

## Actionables
Upgrade Kafka to 2.x or 3.x
We could consider whether we want to change the settings on kafka-main but for now we have just selected a smaller number of mirrormakers.
phab:T347515: better sandboxing of the WDQS updater test instance

## Scorecard
