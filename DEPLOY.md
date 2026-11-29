# Deploying on a server

How the tool runs on a small server with HTTPS and one login per person.
Written along the first setup (Infomaniak VPS Lite, Ubuntu 26.04 LTS,
November 2026); any Linux server with Docker works the same way.

```
browser ──HTTPS──> Caddy (:443, certificate) ──> 127.0.0.1:8000 ──> tool (Docker, logins)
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

Configuration: copy [`deploy/Caddyfile.example`](deploy/Caddyfile.example)
to `/etc/caddy/Caddyfile`, set the domain, then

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

### Logins

The tool has its own login page (`TOOL_AUTH=session` in `.env`, with
`TOOL_TRUST_PROXY=1`): one login per person, a session cookie valid for
7 days (HttpOnly, Secure, SameSite=Strict), **Sign out** at the top of the
page. The server keeps only bcrypt hashes of the passwords
(`/data/users.txt` in the container) and SHA-256 fingerprints of the
sessions. After 5 wrong logins within 15 minutes for one user name or one
network, logins from there are refused for 15 minutes.

Put the password in your password manager first (at least 10 characters,
better a generated one), then on the server:

```bash
cd /srv/tour-tool
sudo docker compose exec tool tour-users add anna       # asks for the password twice
sudo docker compose exec tool tour-users list
sudo docker compose exec tool tour-users passwd anna    # new password, ends her sessions
sudo docker compose exec tool tour-users remove anna    # ends her sessions at once
```

Changes count at once, no restart needed.

Moving from logins in Caddy (`basic_auth`) to the tool's login, keeping
all passwords:

```bash
cd /srv/tour-tool
sudo awk '/basic_auth/{f=1;next} f&&/}/{f=0} f{print $1, $2}' /etc/caddy/Caddyfile \
  | sudo docker compose exec -T tool tour-users import
sudo docker compose exec tool tour-users list
# .env: TOOL_AUTH=session, TOOL_TRUST_PROXY=1, TOOL_TRUST_REMOTE_USER=0
sudo docker compose up -d tool
# Caddyfile from deploy/Caddyfile.example (keep the old one as a copy)
sudo cp /etc/caddy/Caddyfile ~/Caddyfile.basic_auth
sudo -u caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile && sudo systemctl reload caddy
```

Back to the old way: copy `~/Caddyfile.basic_auth` back, `TOOL_AUTH=` and
`TOOL_TRUST_REMOTE_USER=1` in `.env`, `sudo docker compose up -d tool`,
reload Caddy.

Check from your computer:

```bash
curl -sI https://tour.example.ch | head -3           # 303, location: /login
curl -s  https://tour.example.ch/api/health; echo    # "ok": open for uptime checks
```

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

## 8. Street network routing (OSRM)

Without it, travel times are crow-fly x detour factor. With it, the tool
asks two [OSRM](https://github.com/Project-OSRM/osrm-backend) services on
the same server (OpenStreetMap data of Switzerland):

- cargo bike (`deploy/osrm/cargobike.lua`): cycle routes, no steps, and the
  slope of every street from swisstopo's terrain model (swissALTIRegio):
  slower uphill (a rider without motor keeps a steady power), a bit faster
  downhill (at most 22 km/h), steep climbs avoided where a flatter way is
  not much longer. Times are made for 15 km/h on flat ground and scaled to
  each vehicle's speed;
- car: road distance / the vehicle's average speed.

Only coordinates go to OSRM, inside the server. A leg without a route (or
OSRM down) falls back to crow-fly, and the page says so. 150 stops x 150
stops take well under a second.

**Preparing the networks needs about 8 GB memory**, more than the server
has, so it runs on your computer with Docker (Docker Desktop on a Mac; give
it 8 GB under Settings > Resources). Once, and again for new map data
(every 1-3 months is plenty; the elevation is kept):

```bash
cd ~/Documents/tour_insertion_tool
REGION=zuerich ./deploy/osrm/build.sh      # result in ~/tour-tool-osrm
./deploy/osrm/build.sh --upload tour-tool  # copy to /srv/osrm and restart OSRM
```

**Region:** on a 2 GB server, build only the region you deliver in
(`REGION=zuerich`: canton of Zurich with margin, or any box
`lon0,lat0,lon1,lat1`). All of Switzerland (no `REGION`) makes networks of
3.5 GB; on a 2 GB server OSRM then reads from disk without pause (tens of
GB in minutes) and the whole server becomes unusable. Stops more than
300 m from the network (outside the region) are crow-fly, with a warning.

The upload keeps the previous networks in `/srv/osrm/prev`; delete them once
the new ones work (`rm -rf /srv/osrm/prev`).

First time on the server: `sudo mkdir -p /srv/osrm && sudo chown ubuntu: /srv/osrm`,
then the upload above, then add the `osrm-bike` / `osrm-car` services and the
`TOOL_OSRM_*` lines to `compose.override.yaml` (see
`deploy/compose.override.yaml.example`) and `sudo docker compose up -d`.

OSRM reads the network files on demand (`--mmap`) and keeps as much of them
in memory as its limit allows (`mem_limit` in the override: 450 MB bike,
300 MB car on a 2 GB server). The limits together must leave enough memory
for the rest of the server; otherwise Linux keeps reloading files from disk
and the whole server hangs. More memory on the server allows higher limits.

Check from the server:

```bash
curl -s "http://127.0.0.1:5001/route/v1/driving/8.5403,47.3779;8.4919,47.3497?overview=false" | head -c 300; echo
curl -s "http://127.0.0.1:5001/route/v1/driving/8.4919,47.3497;8.5403,47.3779?overview=false" | head -c 300; echo
```

(main station to Uetliberg and back: "duration" uphill clearly longer).

## 9. Day to day

| task | command (on the server, in /srv/tour-tool) |
|---|---|
| update to the latest code | `./deploy/update.sh` |
| add a login | `sudo docker compose exec tool tour-users add NAME` (section 6) |
| change a password | `sudo docker compose exec tool tour-users passwd NAME` |
| remove a login | `sudo docker compose exec tool tour-users remove NAME` |
| is it running? | `sudo docker compose ps`, `sudo systemctl status caddy` |
| app log | `sudo docker compose logs --tail 50` |
| web log | `sudo tail -n 20 /var/log/caddy/tour.log` |
| reboot needed? | `cat /var/run/reboot-required` |
| failed logins (someone guessing?) | `sudo grep '/api/login' /var/log/caddy/tour.log \| grep -cE '"status":(401\|429)'` |
| is routing up? | `sudo docker compose ps` (osrm-bike, osrm-car "Up"); the page warns when it falls back to crow-fly |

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
