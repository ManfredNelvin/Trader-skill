# Running Gold SMC Monitor on a free VPS

This moves the app off Render's free plan, which wipes the database on every deploy and sleeps after
15 idle minutes. On a VPS:

- **Data survives deploys.** The database lives in `~/gold-data/`, outside the git checkout, and is backed up daily.
- **It never sleeps.** The collector is its own service, starts on boot, and restarts if it crashes.
- **Pushing to `main` still deploys.** GitHub Actions runs the tests, and only if they pass it updates the server.

Takes about 30 minutes, most of it in Oracle's sign-up.

## 1. Create the server (Oracle Cloud Always Free)

1. Sign up at <https://www.oracle.com/cloud/free/>. Oracle asks for a card to verify you, but Always Free
   resources are not charged.
2. **Upgrade the account to Pay As You Go** (Billing > Upgrade). Always Free resources stay free, and
   it stops Oracle reclaiming "idle" free servers. This app uses little CPU, so on a free-only account it
   could be flagged as idle after a week.
3. Compute > Instances > **Create instance**:
   - Image: **Canonical Ubuntu 24.04**
   - Shape: **Ampere VM.Standard.A1.Flex**, 1 OCPU, 6 GB. If Oracle says "out of capacity", pick
     **VM.Standard.E2.1.Micro** instead; the setup adds swap for its 1 GB RAM.
   - Keep "Assign a public IPv4 address" on, and download the private SSH key it offers.
4. Note the server's **public IP**.

Any Ubuntu VPS works the same way (Hetzner, DigitalOcean and similar, about $4-6/month); just skip the Oracle steps.

## 2. Install the app

From your computer:

```bash
chmod 600 ~/Downloads/ssh-key-*.key
ssh -i ~/Downloads/ssh-key-*.key ubuntu@<server-ip>
```

Then, on the server:

```bash
curl -fsSL https://raw.githubusercontent.com/ManfredNelvin/Trader-skill/main/gold-monitor/deploy/setup.sh -o setup.sh
bash setup.sh
```

Optional: set your Twelve Data key for real spot prices (otherwise futures are shifted to spot automatically):

```bash
nano ~/Trader-skill/gold-monitor/.env      # set TWELVE_DATA_API_KEY=...
sudo systemctl restart gold-collector gold-dashboard
```

## 3. Open the dashboard

**Private (default):** from your computer, keep this running and open <http://127.0.0.1:8060>:

```bash
ssh -i ~/Downloads/ssh-key-*.key -L 8060:127.0.0.1:8060 ubuntu@<server-ip>
```

**Public:** the dashboard has no login, so anyone with the address can see your trades and trigger backtests.
If that's fine:

1. On the server, run `bash ~/Trader-skill/gold-monitor/deploy/setup.sh --public`.
2. In Oracle: Networking > Virtual cloud networks > your VCN > Security lists > Default > **Add ingress rule**:
   source `0.0.0.0/0`, TCP, destination port `8060`.
3. Open `http://<server-ip>:8060`.

## 4. Deploy automatically on every push to `main`

On the server:

```bash
bash ~/Trader-skill/gold-monitor/deploy/make-deploy-key.sh
```

It prints four values. In GitHub, go to the repo's **Settings > Secrets and variables > Actions > New repository
secret** and add each one: `VPS_HOST`, `VPS_USER`, `VPS_KNOWN_HOSTS`, `VPS_SSH_KEY`.

From then on, every push to `main` that touches `gold-monitor/`:

1. runs the test suite on GitHub,
2. if it passes, backs up the database, pulls the code and restarts both services on the server.

A failing test never reaches the server. Pushes to other branches only run the tests. The key can only run
the update script; it cannot open a shell on your server.

To update by hand instead: `bash ~/Trader-skill/gold-monitor/deploy/update.sh`.

## 5. Turn off Render

Otherwise Render keeps deploying on every push and runs a second, separate paper account.
In the Render dashboard: your service > Settings > **Suspend** (or delete it).

## Day to day

| Task | Command (on the server) |
|---|---|
| Live collector log | `journalctl -u gold-collector -f` |
| Service status | `systemctl status gold-collector gold-dashboard` |
| Back up now | `bash ~/Trader-skill/gold-monitor/deploy/backup.sh` |
| List backups | `ls -lh ~/gold-backups` |
| Restore a backup | `sudo systemctl stop gold-collector gold-dashboard && rm -f ~/gold-data/gold_smc.db-wal ~/gold-data/gold_smc.db-shm && gunzip -c ~/gold-backups/<file>.db.gz > ~/gold-data/gold_smc.db && sudo systemctl start gold-collector gold-dashboard` |
| Service files changed | rerun `bash ~/Trader-skill/gold-monitor/deploy/setup.sh` (keeps your data) |

If the server is down for a while (reboot, outage), the collector replays every missed 5M candle when it
comes back, so stops and targets hit during the outage are still recorded. A gap longer than the price feed
can supply is logged as a `WARN` in the Collector Activity page.
