---
doc_id: pm-wikimedia-cloud-vps-security-groups-deleted-2025-05
title: 2025-05-07 cloud-vps security groups deleted
source_url: https://wikitech.wikimedia.org/wiki/Incidents/2025-05-07_cloud-vps_security_groups_deleted
license: CC-BY-SA-4.0
attribution: Wikimedia Foundation and Wikitech contributors
source_repo: https://wikitech.wikimedia.org/w/api.php
source_path: Incidents/2025-05-07 cloud-vps security groups deleted
source_version: '2299293'
published: '2025-05-07'
---

## Summary
A change in security groups (to fill up) causes outages on some cloud vps VMs and projects

This affects toolforge (build service down)
This affects quarry (webservice down)
This affects prometheus (grafana unable to get data from it)
Potentially others
As part of ongoing efforts to make all of cloud-vps work with IPv6, we just now ran an automated script to expand existing security group rules to ipv6 access. A bug in that script effectively destroyed existing rules rather than updating them, which caused many open doors to unceremoniously slam shut.
In order to recover from this as quickly as possible, we restored a backup of the network database from earlier today (04:28 UTC). This restored service but also wiped out any networking changes that might have been made during that time.

## Timeline
12:52 script to update security groups globally is run, something is not working as expected, “getting a bunch of failures for 'Quota exceeded for resources: ['security_group_rule'].'”
12:58 dcaro gets alert for quarry down, asks in chat  <- user-facing outage begins
13:02  Incident opened. Dcaro becomes IC.
13:09 testing db restore of the securitygrouprules table in codfw1
13:14 codfw1 looks ok, going to apply on eqiad
13:23 we do a full restore of the coludvps DB on eqiad (truncating the table only had too many foreign keys)
13:27 service partially restored (ex. grafana), quarry still down
13:36 restarted quarry web deployment, quarry restored, everything up  <- user-facing outage resolved
13:38 fullstack test passed, incident over

## Detection
The script that was meant to edit security group rules failed with a quota error. It was immediately clear that it was not editing rules but adding all new rules to the 'admin' project which immediately filled the admin project's quota for rules.
Taavi immediately recognized that this meant that rules were being deleted and not replaced.
Incident response began immediately; Quarry alerted a few minutes later, and Simon appeared in the IRC channel a few minutes later to ask about an outage in his service.

## Conclusions
### What went well?
Galera database backups saved us from a long, tedious recreation of the lost rules.
Quick recognition of the problem, multiple cloud-vps SREs online during the incident.

### What went poorly?
We initially attempted to selectively restore just the security-group rule table from the database, but got mired in multiple external key dependencies.
When restarting neutron services after the database restore, the restart cookbook restarted neutron on all cloudvirts (which was unimportant, and took forever) before restarting the service on the cloudcontrol nodes.
When trying to restart quarry web pods, had some trouble finding the right k8s certificate to connect to the cluster

### Where did we get lucky?
We were lucky that the backup of the Neutron database was recent (8 hours) and that no users seem to have created any major services during the lost time.

## Links to relevant documentation
## Actionables
[x] QuarryDown alert should be added to https://alerts.wikimedia.org/?q=team%3Dwmcs -- the alert emailed but didn't page or appear on the dashboard.
[] Update the wmcs.openstack.restart_openstack cookbook to prioritize control nodes for faster restoration of critical services.
[] Make it easier/less human-dependent to connect to the k8s cluster on quarry infra (ex. link the cert always in the root account in the default path so it always works from root by default)

## Scorecard
