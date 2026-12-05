"""The words that would give each lab away, shared by test_klab.py (ticket, status, labs, first hint) and
test_site.py (tile, page, steps and drawing). Matched as plain text, case ignored, so a word must not hide
inside an ordinary one: " LTE" has its space because "filter" contains "lte"."""
from klab import site, sites, snmp

GIVEAWAYS = {
    2: ["2055"],
    3: ["10.1.1.1", "GigabitEthernet0/0/4"],
    4: ["iptables", "DROP"],
    5: ["100", "sampl"],
    6: [sites.UPDATE_SERVER, "update", "storm"],
    7: [sites.DB_SERVER, "5432", "db-01", "trail", "upload"],
    8: ["udp", "port 53", "flood", "reflection"],
    9: [site.SCANNER, "scan"],
    10: [site.COLD_DEST, site.DB_SERVER, "db-01", "port 22", "cold\""],
    11: [snmp.COMMUNITY],
    12: ["MPLS", " LTE", "backup", "failover", "linkDown", "UPDOWN", "GigabitEthernet0/0/0", "Gi0/0/0", "WAN primary",
         "20 Mbps"],
}
