# Kentik training labs

Hands-on labs for the Kentik training course. They live in the course's repo, in `labs/` (since Dec 3, 2026), and the course serves them at `/labs/`: the **Labs** button at the top right of the course. Students get this folder on their lab hosts from the public repo [kentik-training-labs](https://github.com/briandav22/kentik-training-labs), a copy of it, since the course repo is private. One command plays a made-up customer on your Linux host: seven devices in five sites send real NetFlow (or sFlow), SNMP, syslog and traps to the Kentik Universal Agent on the same host, and from there into your own Kentik portal. The same command adds those sites and devices to your portal through the Kentik API.

In every lab you are the SE and the lab plays the customer. A ticket arrives. You ask questions, look at the host, fix what's wrong, and confirm it in Kentik.

Python 3.4 or later (Ubuntu 14.04 and up), standard library only. Nothing to install.

## Before you start

- A Linux host (2 CPUs, 2 GB of memory is enough) with `python3`, `git`, `iproute2`, `iptables`, `tcpdump` and, for lab 11, `snmpd`. On a fresh Ubuntu or Debian machine, `sudo bash setup-host.sh` installs them all. It works the same on any provider.
- Your own Kentik portal. In class, make a new one at [kentik.com/get-started](https://www.kentik.com/get-started/) with your email and `+sesummit` before the @ (`you+sesummit@infoblox.com`), so it's separate from any portal you already have.
- The Kentik Universal Agent installed on that host from your portal, authorized, with its **Flow Proxy**, **SNMP**, **SNMP Trap Receiver** and **Syslog Server** capabilities on. It listens for flow on UDP 9995. On an older host that runs upstart instead of systemd (Ubuntu 14.04, such as the Launchpad hosts), Kentik's installer ends with an error. Run `sudo bash install-agent.sh` instead and paste the install command from your portal when it asks. It runs the installer, adds an upstart job for the agent (`/etc/init/kagent.conf`), removes the systemd unit the installer left, and starts the agent. It's safe to run again. To start over, `sudo bash install-agent.sh --remove` takes the agent off again ([below](#starting-over-with-the-agent)).
- Your portal's email and an API token from your portal. For NMS, optionally, your agent's ID and an SNMP credential you add in the portal: SNMP v2c, community `public`.

## Run it

Start it first: a new portal takes 15 to 20 minutes to show traffic, so the class sets it up, then comes back to it.

```bash
git clone https://github.com/briandav22/kentik-training-labs.git
cd kentik-training-labs
sudo python3 lab.py up --no-portal   # start the made-up network; nothing goes into your portal yet
```

Then add the lab network's three devices by hand, as a customer adds their first ones (Brian, Dec 7, 2026): in your portal, add an SNMP credential (v2c, community `public`), discover `10.1.0.1`, `10.1.0.2` and `10.2.0.1` through your agent, add the three devices it finds on the Free Flowpak Plan, keeping their names (edge-rtr-01, core-sw-01, branch-rtr-01), and give each its flow IP: the address it was found at. Then let the labs add the rest:

```bash
python3 lab.py portal set       # your email, API token and region; optionally the agent ID and SNMP credential
sudo python3 lab.py up          # add the six sites, the other four routers and the firewall
python3 lab.py status           # the sites, their routers, and what each device has sent
```

`up` finds the three you added by name, or by flow IP if you renamed them, and leaves them as they are; put them in the site Lab network yourself. Skipping the hand step is fine too: `up` then adds all eight.

`portal set` saves the details in `~/.kentik.env` as `export` lines and adds one line to `~/.bashrc` that reads them, so every new terminal has `KENTIK_EMAIL` and `KENTIK_API_TOKEN`. If they're already in your environment, those win. `up` adds only what your portal doesn't have yet, so running it again is safe; it ends with a check that all seven devices and five sites are there.

| Command | What it does |
|---|---|
| `sudo bash install-agent.sh` | Installs the Universal Agent on an upstart host (Ubuntu 14.04): paste the install command from your portal |
| `sudo bash install-agent.sh --remove` | Takes the agent off the host again, to start over ([below](#starting-over-with-the-agent)). It asks first; `--yes` doesn't |
| `python3 lab.py portal set` | Saves your Kentik email, API token, region and, for NMS, your agent's ID and SNMP credential name; then tests them |
| `sudo python3 lab.py up` | Starts the network (eight devices in six sites) and adds it to your portal. `up --no-portal` only starts it; `up --flow sflow` makes every device send sFlow instead of NetFlow ([below](#netflow-or-sflow)) |
| `python3 lab.py onboard` | Adds the sites and devices to your portal on its own. `--dry-run` prints what it would send; `--update` sets the devices back to how the labs add them; `--check` says whether the three devices you added by hand are there, each with its flow IP, and changes nothing (it needs `portal set` first, so the onboard page leaves it out) |
| `python3 lab.py portal reset` | Takes the labs' eight devices and six sites out of your portal, after asking (`--dry-run` only lists them). Your Universal Agent and anything else stays. `sudo python3 lab.py up` adds them again |
| `python3 lab.py status` | Whether the network is running and what it sends, which lab is open, and each site's clock |
| `python3 lab.py labs` | Lists the labs |
| `sudo python3 lab.py start <n>` | Opens lab n and shows its ticket. `start 0` is a healthy network |
| `python3 lab.py ticket` | Shows the open ticket again |
| `python3 lab.py ask` | Lists what you can ask the customer; `ask port` asks it |
| `sudo python3 lab.py tell …` | Asks the customer to change something on their devices |
| `sudo python3 lab.py fix` | The customer fixes what you found, in labs that offer it (lab 2) |
| `python3 lab.py hint` | A hint. `hint 2` and `hint 3` say more |
| `sudo python3 lab.py check` | Tells you whether the lab is solved on this host |
| `python3 lab.py snmp test <community>` | Lab 11: asks this host its name over SNMP, the way the agent would |
| `sudo python3 lab.py ui` | The lab site on this host (see below); `python3 lab.py ui --classroom` is the class copy |
| `sudo python3 lab.py down` | Stops everything and cleans up the host |

Commands that change something need `sudo`. Leave the network running between labs: your portal gets more useful the longer it collects.

## Starting over with the agent

`sudo bash install-agent.sh --remove` takes the Universal Agent off the host, whether the host runs upstart or systemd. Use it for a fresh start, or when the agent went in from the wrong portal. It lists what it found and asks first (`--yes` skips the question). Then it:

1. stops the agent and removes its service: `/etc/init/kagent.conf`, and `/etc/systemd/system/kagent.service` if it's there;
2. stops anything still running from `/opt/kentik`;
3. removes `/opt/kentik` and the agent's log;
4. removes the agent's `kentik` user and its group. A `kentik` account that a person made for themselves (UID 1000 or more, with a login shell) stays.

It leaves the training labs and `~/.kentik.env` alone. If the agent was installed as a package, it changes nothing and says how to remove the package with apt. At the end it warns if something else still listens on UDP 9995, and says what's next:

1. In your portal, delete the old agent.
2. Install it again with `sudo bash install-agent.sh`, then authorize it and turn on its four capabilities.
3. If you saved the old agent's ID for NMS, save the new one with `python3 lab.py portal set`, then run `python3 lab.py onboard --update` so the devices are polled through the new agent.

These are the steps Brian ran by hand on Dec 7, 2026. Kentik's own uninstall steps weren't available when this was written, so the script undoes what Kentik's installer and `install-agent.sh` put on the host.

## The lab site

Every lab is also a page in a browser: its ticket, its steps, the customer to ask, hints, and the commands to run. There are two ways to use it.

**In class, inside the course** (for lab hosts with only a terminal, such as the Launchpad hosts). The course's `python3 serve.py` serves the class copy at `/labs/`: the **Labs** button at the top right of the course opens it, and **Back to the course** comes back. The presenter's Labs button carries the presenter key, which shows the answers. Without the course, `python3 lab.py ui --classroom` serves the same class copy on its own (it prints a link for the room, and one with a key for you).

- Students open the labs. They read each lab there, ask the customer and take hints, and copy each command into their own lab host's terminal: `sudo python3 lab.py start 2`, `sudo python3 lab.py check`, and so on.
- The class copy runs nothing and keeps no one's portal details. Only the instructor's link, with the key, shows the answers (**Instructor view**, at the foot of the page).
- It needs no sudo and runs on any machine with Python 3, a Mac included.

**On the lab host itself**, where a browser can reach it:

```bash
sudo python3 lab.py ui          # prints a link with a key in it: open it in a browser
```

- On a lab's page, the left and right arrow keys go to the previous and next lab.
- On a lab's page, **Launch this lab** runs `lab.py up` (if the network isn't running) and `lab.py start <n>`. **Check my work** is `lab.py check`, **Back to healthy** is `start 0`, and **Stop the lab network** is `lab.py down`. What the host prints shows on the page.
- It listens on `127.0.0.1` only, and every call must carry the key from the link. To use it from a laptop: `ssh -L 8090:127.0.0.1:8090 <you>@<lab host>` and open the same link, or start it with `--host 0.0.0.0`, which prints a link with the host's address (anyone with that link who can reach the host can use it).
- Started without `sudo`, it shows every lab and gives you the command to run instead of launching.

**Your portal.** Each student uses their own Kentik portal and their own API token, saved on their lab host with `python3 lab.py portal set` (above). `python3 lab.py portal` shows what's saved and tests it again; `python3 lab.py portal forget` removes it, and the line in `~/.bashrc`. The file is readable only by you, and the details are never shown again: a page sees only the token's last four characters. `lab.py up` and `lab.py onboard` add the labs' sites and devices from the terminal; the lab site's own buttons still change nothing in your portal (`PORTAL_WRITES` in `klab/portal.py`).

**Reset** stops the lab network (`sudo python3 lab.py down`) and lists what the labs added to your portal. From your host's terminal, `python3 lab.py portal reset` takes out the eight devices and six sites; anything you made by hand in a lab (an alert policy, a test, a runbook) you remove by hand. Your Universal Agent always stays: the labs need it.

**Starting fresh:** `sudo python3 lab.py down`, then `python3 lab.py portal reset`, then `sudo python3 lab.py up`.

Steps you tick and labs you mark done are kept in your browser. Marking a lab done shows its takeaway.

## The network

Five sites, each one router or a small network, each a use case to filter on in Data Explorer. A site's name is its symptom, never its cause.

| Site | Device | Sends from | What happens there |
|---|---|---|---|
| Lab network | `edge-rtr-01` (router), `core-sw-01` (switch), `branch-rtr-01` (router) | `10.1.0.1`, `10.1.0.2`, `10.2.0.1` | The labs' own network: labs 1, 2, 9 and 10 change it |
| Slow internet | `slow-edge-01` | `10.11.0.1` | Case 1 (lab 6) |
| DNS alert | `dns-edge-01` | `10.12.0.1` | Case 2 (lab 7) |
| Website down | `web-edge-01` | `10.13.0.1` | Case 3 (lab 8) |
| Branch outage | `branch-edge-01` | `10.14.0.1` | Case 4 (lab 12) |

In the lab network, forty users at HQ (`10.1.20.0/24`) and fifteen at a branch (`10.2.20.0/24`) use a web shop, a CRM app, software updates and DNS on the internet, and an app and a database in the HQ server room (`10.1.60.0/24`). Every device a conversation crosses exports it, so the same traffic shows up on more than one device, as it does on a real network. It's the same practice network the course's lessons use.

Each of the four other sites has everyday traffic all day, and its trouble for ten minutes in every thirty, on the clock: Slow internet at :00 and :30, DNS alert at :10 and :40, Branch outage at :15 and :45, Website down at :20 and :50. Whenever the class comes back to the portal, the last hour shows a quiet stretch and the trouble side by side. Opening a site's lab starts its trouble again straight away. `lab.py status` shows each site's clock, never what the trouble is.

Every address is made up: private ranges inside, documentation ranges outside.

## The labs

| # | Ticket |
|---|---|
| 1 | First look: what the setup added to the portal, and how to see one site on its own |
| 2 | Still nothing: one device sends to the wrong port; `sudo python3 lab.py fix` has the customer fix it |
| 6 | The internet is crawling (the Slow internet site) |
| 7 | One DNS alert (the DNS alert site): Brian's blast radius lab, on the site's one router (`klab/blast.py`) |
| 8 | Under attack (the Website down site) |
| 10 | The cold case |
| 11 | The server with no health |
| 12 | The branch keeps cutting out (the Branch outage site) |
| 13 | The grid member keeps dropping (the Grid offline site): a Palo Alto firewall's own fields |

Labs 3 to 5 (a wrong sending address, a host firewall, sampling nobody mentioned) came out on Dec 11, 2026: one missing-flow lab is enough for the course. The overnight lab (9) came out the same day, so nothing has to run overnight. The other labs keep their numbers.

Grid offline (lab 13, Brian, Dec 11, 2026: his grid lab from `presentation-hub`, `labs/grid-lab`) is the sixth site: one Palo Alto firewall, dc-fw-01 (10.15.0.1), that sends PAN-OS NetFlow (`klab/panos.py`, the template and record layout of a real PAN-OS export, enterprise fields App-ID, User-ID and firewallEvent) whatever `--flow` says, and onboards as a Palo Alto device. Its story (`klab/grid.py`): the Sydney grid member's tunnel to the Grid Master moves from the APAC MPLS interface to a new APAC SD-WAN interface at :25 and :55, the firewall denies UDP 1194 and 2114 there for nine minutes while the office's HTTPS on the same interface is allowed, then the path moves back, the member exchanges keys and catches up. Students find it with Firewall Event, Destination Port and Input Interface; addresses keep the grid lab's 10.70, 10.80 and 10.20.

Case 2 (lab 7) became Brian's blast radius lab on Dec 11, 2026 (`presentation-hub`, `labs/blast-radius-lab`): a finance laptop, 10.42.7.23, is blocked looking up a known bad name at :10 and :40. The ten minutes before each block it calls 143.255.14.147 once a minute; the ten after, it scans the HR and eng VLANs, reads from the file server, uploads to S3 and tries payments-db; the next ten it's quarantined. It runs on the DNS alert site's one router, `dns-edge-01`, with the original's hosts and addresses, so `lab.py up` starts it with everything else. The C2 (143.255.14.147) and S3 (52.217.94.208) addresses are real on purpose, so Kentik's threat intelligence and public cloud dimensions name them; the lab never connects to them. Like case 1, it's done all in the portal: no command.

The tickets don't say what's wrong. That's the lab.

Lab 1 is a tour: nothing is wrong. Labs 2 to 5 are about getting flow into Kentik: something in the lab network's setup is wrong and you fix it on the host or in the portal; the four other sites keep sending meanwhile. Labs 6, 7, 8, 12 and 13 are cases on their own sites: the setup is fine and the answer is in the traffic, so you solve them in your portal and close them in the course. Lab 12 needs flow, NMS, syslog and traps together. Lab 10 is a case on the lab network. Lab 13 is solved in the portal with the firewall's own dimensions, Firewall Event first. Lab 11 turns on SNMP on the host itself, so the host can be added to Kentik NMS; it needs the `snmpd` package (`sudo apt-get install -y snmpd`).

## How it works

Kentik tells devices apart by the address their flow comes from. `lab.py up` adds each device's address to the host's loopback interface, and a background sender exports NetFlow v9 (or sFlow, below) from each address to the agent on `127.0.0.1`. Run as root, every device also answers SNMP v1 and v2c on its own address (UDP 161, community `public`: the system group, the interface tables with counters from the traffic it really carried, and a CPU and memory), and sends syslog (UDP 514) to the agent from its address; the Branch outage router also sends SNMP traps (UDP 162) when its link goes down and comes back. If the host's own snmpd answers on every address, no device could answer on UDP 161, so `up` makes snmpd answer on 127.0.0.1 only (lab 11 still works) and `down` puts it back ([below](#when-the-devices-dont-answer-snmp)). If something else holds port 161, that device skips SNMP and the sender's log says what holds it. Nothing leaves the host except what the agent sends to Kentik. `lab.py down` removes the addresses, the sender, and anything a lab added. After an update (`git pull`), `up` restarts a sender that is still running the old copy, which might not even have all seven devices.

`lab.py up` then adds six sites and the eight devices to your portal through the Kentik API (the Site and Device APIs), each device in its site and on your portal's Free Flowpak Plan, sending from its address, with NMS polling through your agent if you gave its ID and an SNMP credential's name. It only adds: nothing in your portal is changed or removed (`python3 lab.py portal reset` takes the labs' own devices and sites out again). Flow devices always go on the Free Flowpak Plan, because other plans can refuse them: a DNS Analytics plan takes only DNS Server devices. If your portal has no Free Flowpak Plan, `up` adds nothing to it and lists the plans it has; set `KENTIK_PLAN_ID` to pick one by hand.

## NetFlow or sFlow

Every device sends NetFlow v9 unless you ask for sFlow. `sudo python3 lab.py up --flow sflow` makes the seven routers and switches send sFlow version 5 instead (the grid lab's firewall always sends PAN-OS NetFlow, as a real one does), and `--flow netflow` switches back. On a running network the switch takes effect within a second. The choice stays until you change it, through `down` and `up` too, so the devices keep matching the sample rate your portal has for them. Both go to the agent's flow port, UDP 9995: the Universal Agent's Flow Proxy takes NetFlow, sFlow and IPFIX there (kb.kentik.com, Universal Agents, found by web search on Dec 5, 2026).

The two work the way real devices do:

- **NetFlow:** each device counts every packet into flow records and exports them every second. A device's first packet, and one every 30 seconds after it, carries the template a collector needs to read the records.
- **sFlow:** no flow cache and no template. Each device copies the first 128 bytes of one packet in N and sends it at once, with N in every sample, and sends its interface counters every 20 seconds. The rates:

  | Site | Devices | Samples one packet in |
  |---|---|---|
  | Lab network | edge-rtr-01, core-sw-01, branch-rtr-01 | 10 |
  | Slow internet | slow-edge-01 | 100 |
  | DNS alert | dns-edge-01 | 50 |
  | Website down | web-edge-01 | 500 |
  | Branch outage | branch-edge-01 | 100 |

  At these rates each device sends a few tens of samples a second, about as many as its NetFlow records. Onboarding sets each device's sample rate in the portal to the same number.

With sFlow:

- `lab.py status` counts samples instead of flow records, and `lab.py listen` reads both kinds.
- Small flows mostly go unseen, as with any sampling. On the DNS alert site, the laptop's once-a-minute check-ins (a few packets each) rarely show at 1 in 50; its file share read and its upload do.
- Devices that were already in your portal keep the sample rate they were added with. After switching, `python3 lab.py onboard --update` sets it again; it also undoes any lab fix made in the portal.

**Why try it.** Brian, Dec 5, 2026: would sFlow devices fill a new portal sooner, since there's no template to wait for? The template can delay a device's first flow by 30 seconds at most, so it probably isn't what makes a new portal take 15 to 20 minutes; timing both answers it. Use two fresh portals (a new sign-up for each), each with its own lab host and agent:

1. Install the agent from that portal, then save its details: `python3 lab.py portal set`.
2. Start the network: `sudo python3 lab.py up --flow sflow` on one host, `sudo python3 lab.py up --flow netflow` on the other. Note the time each one finishes adding the devices.
3. Every minute or two, note the time and run `python3 lab.py agent`. Its status page lists the addresses the agent hears from that match no device in Kentik; note when the eight addresses stop showing there.
4. In each portal, note when each device first shows traffic (Data Explorer, the last 15 minutes, by device).

## When the devices don't answer SNMP

Run as root, each device answers SNMP on its own address, UDP 161. Only one program can hold that port on an address, and a program that answers on every address (0.0.0.0) holds it on all of them. Brian's Launchpad host did (Dec 7, 2026): its own snmpd was set to answer on every address, so the sender's log said `Address already in use` for all seven devices and `0 of 7 devices answer`.

`sudo python3 lab.py up` deals with it. If the host's snmpd answers on every address, `up` comments out its `agentAddress` lines in `/etc/snmp/snmpd.conf` (each starting `#klab off: `), adds `agentAddress udp:127.0.0.1:161` under a `# klab listen` line, restarts snmpd and checks it answers on 127.0.0.1 only. A sender that is already running starts again, so its devices answer. `sudo python3 lab.py down` puts the file back as it was and restarts snmpd. Lab 11 does the same, since its snmpd couldn't start next to the devices otherwise.

If snmpd's address is set somewhere else (on Ubuntu 14.04, perhaps the options in `/etc/default/snmpd`), `up` leaves the file as it was and says so; and if another program holds the port, `up` names it and changes nothing. Flow, syslog and traps work either way. To see what holds the port:

```
sudo ss -ulnp | grep ':161 '
grep SNMP /var/tmp/klab/sender.log | tail -2
python3 lab.py status
```

## For the instructor

- `python3 lab.py status --reveal` shows what each lab has really changed. It gives the lab away.
- `python3 lab.py agent` prints the Universal Agent's own status page (seen on agent 5.0.29: plain text on `127.0.0.1:9996`). It lists the sending addresses the agent hears from and which of them match no device in Kentik, which makes labs 1 and 3 visible. How quickly it updates after a device is added is not known yet.
- `python3 lab.py listen` is a stand-in for the agent: it prints the flow that arrives on a port. Useful for trying a lab without a portal.
- On the lab site, **Instructor view** (at the foot of every page) adds each lab's answer to its page, and for the open lab what `status --reveal` shows. On the class copy it needs your link with the key; on a student's own host anyone can turn it on, so keep it off a shared screen.
- Tests: `python3 -m unittest discover -s tests`

## Status

Written Nov 11, 2026; sites, SNMP, syslog, traps and onboarding added Dec 5, 2026. Every lab was run end to end on Linux against the stand-in listener, and lab 11 against a real `snmpd`. On Dec 5 the whole network ran as root on a Linux host: all seven devices sent flow, answered SNMP and announced their syslog, and the branch's link went down and came back with its traps and syslog lines; lab 4's rule stopped the lab network's flow while the sites kept sending. **Onboarding first ran against a real portal on Dec 6**: the five sites went in, and the devices were refused on a DNS Analytics plan, so they now go on the Free Flowpak Plan, not yet tried in a real portal; and **labs 6 to 12 have not been run against a real Universal Agent or a Kentik portal yet**; labs 1 to 5 are being proven on a test host. sFlow (`up --flow sflow`, Dec 5, 2026) ran as root against the stand-in listener: all seven devices sent samples and counters from their own addresses, labs 2 to 4 played out as they do with NetFlow, and a running network switched both ways; it has not reached a real agent or portal yet. By default `core-sw-01` sends NetFlow; in the course it is an sFlow switch.

## Updating the students' copy

Students clone the public repo [kentik-training-labs](https://github.com/briandav22/kentik-training-labs), which is a copy of this folder. After merging a change to `labs/` into the course's `main`, publish it from the course repo:

```bash
git subtree push --prefix=labs https://github.com/briandav22/kentik-training-labs.git main
```

