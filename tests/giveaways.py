"""The words that would give each lab away, shared by test_klab.py (ticket, status, labs, first hint) and
test_site.py (tile, page, steps and drawing). Matched as plain text, case ignored, so a word must not hide
inside an ordinary one: " LTE" has its space because "filter" contains "lte"."""
from klab import blast, site, sites, snmp

GIVEAWAYS = {
    2: ["2055"],
    6: [sites.UPDATE_SERVER, "update", "storm"],
    7: [blast.C2, blast.S3, blast.HR_HOST, blast.ENG_HOST, blast.FS01, "beacon", "445", "smb", "S3", "scan", "upload", "exfil"],
    8: ["udp", "port 53", "flood", "reflection"],
    10: [site.COLD_DEST, site.DB_SERVER, "db-01", "port 22", "cold\""],
    11: [snmp.COMMUNITY],
    12: ["MPLS", " LTE", "backup", "failover", "linkDown", "UPDOWN", "GigabitEthernet0/0/0", "Gi0/0/0", "WAN primary",
         "20 Mbps"],
    13: ["apac-sdwan", "SD-WAN", "deny", "denied", "zone", "ethernet1/4", "security rule", "policy"],
}
