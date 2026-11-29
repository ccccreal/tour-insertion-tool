# Deploying on a server

How the tool runs on a small server with HTTPS and one login per person.
Written along the first setup (Infomaniak VPS Lite, Ubuntu 26.04 LTS,
November 2026); any Linux server with Docker works the same way.

```
browser ──HTTPS──> Caddy (:443, logins, certificate) ──> 127.0.0.1:8000 ──> tool (Docker)
```

Only Caddy is reachable from the internet. The tool listens on 127.0.0.1
and keeps no uploads, plans or exports (see *Security and privacy* in the
README).

Placeholders: `tour.example.ch` = your domain, `tour-tool` = the SSH host
name on your computer, `<IPv4>` / `<IPv6>` = the server's addresses.

## 1. Server

- Order a VPS (unmanaged: you need root and Docker; a "managed cloud
  server" for PHP sites will not do). Linux, **Ubuntu LTS**.
- SSH key: create it on your own computer and import only the public part,
  so the private key never leaves your machine:
  ```bash
  ssh-keygen -t ed25519 -f ~/.ssh/tour_tool -C "tour-tool"    # with a passphrase
  pbcopy < ~/.ssh/tour_tool.pub                               # macOS: paste into the order form
  ```
- Backup and availability add-ons are not needed: nothing on the server
  is lost that cannot be rebuilt from git and your saved configuration
  (section 10).
- Data processing agreement with the hoster (Infomaniak: DPA in the
  Manager) and two-factor login for the hoster account.

SSH shortcut on your computer (`~/.ssh/config`):

```
Host tour-tool
  HostName <IPv4>
  User ubuntu
  IdentityFile ~/.ssh/tour_tool
  UseKeychain yes
  AddKeysToAgent yes
```

```bash
ssh-add --apple-use-keychain ~/.ssh/tour_tool     # macOS: passphrase into the keychain
ssh tour-tool
```

## 2. Firewall and DNS (hoster's web interface)

- Firewall, incoming TCP: **22** (SSH), **80** (HTTP, needed for the
  certificate and the redirect), **443** (HTTPS). Nothing else.
- DNS of your domain: `A` record `tour` → `<IPv4>`, `AAAA` record `tour` →
  `<IPv6>`. Check from your computer: `dig +short tour.example.ch A`.
  A new domain can take a while before it resolves.

## 3. Harden the server

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y unattended-upgrades
cat /etc/apt/apt.conf.d/20auto-upgrades           # both lines "1": security updates are automatic
cat /var/run/reboot-required 2>/dev/null || echo "no reboot needed"
```

SSH: keys only, no root login.

```bash
sudo sshd -T | grep -Ei '^(passwordauthentication|permitrootlogin|pubkeyauthentication|kbdinteractiveauthentication)'
# want: pubkeyauthentication yes, passwordauthentication no, kbdinteractiveauthentication no
echo "PermitRootLogin no" | sudo tee /etc/ssh/sshd_config.d/99-hardening.conf
sudo sshd -t && sudo systemctl reload ssh
```

Keep the session open and test `ssh tour-tool` in a second terminal
before closing it.

## 4. Docker

Official repository (not Ubuntu's older package):

```bash
sudo apt install -y ca-certificates curl
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | sudo tee /etc/apt/sources.list.d/docker.list > /dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo docker run --rm hello-world
```

Use `sudo docker …`; adding the user to the `docker` group would give it
root rights without a password.

## 5. The tool

```bash
sudo apt install -y git
sudo mkdir -p /srv/tour-tool && sudo chown ubuntu:ubuntu /srv/tour-tool
git clone https://github.com/ccccreal/tour-insertion-tool.git /srv/tour-tool
cd /srv/tour-tool
cp .env.example .env && chmod 600 .env
sed -i "s/^TOOL_CACHE_SECRET=.*/TOOL_CACHE_SECRET=$(openssl rand -hex 32)/" .env
sudo docker compose up -d --build
curl -s http://127.0.0.1:8000/api/health; echo          # "ok"
```

Save the `TOOL_CACHE_SECRET` value in your password manager.

Only the variables named in `compose.yaml` reach the container; a new line
in `.env` alone does nothing. `.env.example` lists the ones used on a
server (`TOOL_ACCESS_LOG=off`: Caddy's log is enough, see section 6).

To look at it before there is a domain, tunnel from your computer and open
`http://localhost:8080`:

```bash
ssh -N -L 8080:127.0.0.1:8000 tour-tool
```

## 6. Caddy: HTTPS and logins

Install (official repository):

```bash
sudo apt install --yes debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg
sudo chmod o+r /etc/apt/sources.list.d/caddy-stable.list
sudo apt update && sudo apt install caddy
```

One login per person: put the password in your password manager first,
then

```bash
caddy hash-password          # type the password twice -> $2a$14$...
```

Configuration: copy [`deploy/Caddyfile.example`](deploy/Caddyfile.example)
to `/etc/caddy/Caddyfile`, set the domain and the `name hash` lines, then

```bash
sudo -u caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl reload caddy
sudo systemctl status caddy --no-pager | head -3                   # active (running)
```

Validate as the `caddy` user. **Pitfall:** plain `sudo caddy validate`
creates the log file `/var/log/caddy/tour.log` as root; the `caddy`
service then cannot write it and the reload fails with `permission
denied`. Fix:

```bash
sudo chown -R caddy:caddy /var/log/caddy && sudo systemctl restart caddy
```

Caddy gets and renews the certificate by itself once DNS points to the
server (`journalctl -u caddy | grep -i certificate`).

Check from your computer:

```bash
curl -sI https://tour.example.ch | head -1           # HTTP/2 401: login required
curl -s  https://tour.example.ch/api/health; echo    # "ok": open for uptime checks
```

No rate limit for logins: Caddy needs a custom build with a plugin for
it. Long generated passwords stored as bcrypt hashes make guessing
hopeless; check the failed logins now and then (section 9) and add a rate
limit only if someone really tries.

## 7. Terms of use, privacy notice, imprint

Fill in the three HTML files (drafts are kept outside git), then on the
server:

```bash
mkdir -p /srv/tour-tool/legal
# from your computer:
scp terms.html privacy.html imprint.html tour-tool:/srv/tour-tool/legal/
# on the server:
cd /srv/tour-tool
cp deploy/compose.override.yaml.example compose.override.yaml
sudo docker compose up -d
```

On the next visit every user accepts the terms once; the footer links the
three pages. Any change to `terms.html` asks everyone again.

## 8. Street network routing (Valhalla)

Without it, travel times are crow-fly x detour factor. With it, the tool
asks a [Valhalla](https://github.com/valhalla/valhalla) service on the same
server (OpenStreetMap data of Switzerland, with elevation):

- cargo bikes: Valhalla's bicycle time on cycle routes, with the vehicle's
  speed as the speed on flat ground; slower uphill, faster downhill, and
  steep climbs are avoided where a flatter way is not much longer;
- cars: road distance / the vehicle's average speed.

Only coordinates go to Valhalla, inside the server; no addresses, and
nothing leaves the machine. A leg without a route (or Valhalla down) falls
back to crow-fly, and the page says so.

The first build (map + elevation tiles) needs about 3 GB of memory for
an hour or so. On a 2 GB server add a swap file for the build only:

```bash
sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile
sudo mkswap /swapfile && sudo swapon /swapfile
sudo mkdir -p /srv/valhalla && sudo chmod 777 /srv/valhalla
```

Add the `valhalla` service and `TOOL_ROUTER_URL` to `compose.override.yaml`
(see `deploy/compose.override.yaml.example`), with `force_rebuild: "True"`
for the first start only, then:

```bash
sudo docker compose up -d
sudo docker compose logs -f valhalla          # until the service answers
curl -s http://127.0.0.1:8002/status          # {"version": ...}
```

Afterwards: remove the `force_rebuild` line, `sudo docker compose up -d`,
and switch the swap off again (uploads must stay in memory, not on disk):

```bash
sudo swapoff /swapfile && sudo rm /swapfile
```

Valhalla answers at most 2500 pairs per matrix request by default. A plan
with 140 stops needs 140 x 140 pairs; split into small requests this
costs several times more in total. Raise the limit (the service reads it at
start):

```bash
sudo cp /srv/valhalla/valhalla.json /srv/valhalla/valhalla.json.bak
sudo python3 -c 'import json; p="/srv/valhalla/valhalla.json"; c=json.load(open(p)); c["service_limits"]["max_matrix_location_pairs"]=40000; json.dump(c, open(p, "w"), indent=2)'
sudo docker compose restart valhalla
```

and set `TOOL_ROUTER_MAX_PAIRS: "40000"` next to `TOOL_ROUTER_URL`. The
tool gives routing `TOOL_ROUTER_BUDGET` seconds per run (default 120);
whatever is not fetched by then is crow-fly, with a warning on the page.

Check from the server:

```bash
curl -s http://127.0.0.1:8002/sources_to_targets -d '{"sources":[{"lat":47.3769,"lon":8.5417}],
  "targets":[{"lat":47.3600,"lon":8.5600}],"costing":"bicycle","units":"kilometers"}'
```

New map data (monthly, with the routine in section 9): set
`force_rebuild: "True"` again with swap on, as above.

## 9. Day to day

| task | command (on the server, in /srv/tour-tool) |
|---|---|
| update to the latest code | `./deploy/update.sh` |
| add a login | `caddy hash-password`, add a line to `/etc/caddy/Caddyfile`, validate (section 6), `sudo systemctl reload caddy` |
| remove a login | delete its line, `sudo systemctl reload caddy` |
| is it running? | `sudo docker compose ps`, `sudo systemctl status caddy` |
| app log | `sudo docker compose logs --tail 50` |
| web log | `sudo tail -n 20 /var/log/caddy/tour.log` |
| reboot needed? | `cat /var/run/reboot-required` |
| failed logins (someone guessing?) | `sudo grep -c '"status":401' /var/log/caddy/tour.log` |
| is routing up? | `curl -s http://127.0.0.1:8002/status` (the page warns when it falls back to crow-fly) |

## 10. What to keep outside the server

Not secret (a note is fine): server IP, product, domain.
Secret (password manager): SSH key passphrase, hoster login,
`TOOL_CACHE_SECRET`, the login passwords.

Copies to keep (on your computer, not in git):

```bash
scp tour-tool:/etc/caddy/Caddyfile ./Caddyfile.server
scp tour-tool:/srv/tour-tool/.env ./env.server
ssh tour-tool 'cd /srv/tour-tool && sudo docker compose exec -T tool cat /data/terms_accepted.jsonl' > terms_accepted_$(date +%F).jsonl
```

If the server is lost: new server, sections 1–6 again, put back
`Caddyfile`, `.env`, `legal/` and `compose.override.yaml`. The geocoding
cache fills up again by itself.
