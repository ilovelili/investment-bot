# Tokyo Lightsail deployment

Pulumi manages a 2 GB Ubuntu Lightsail instance, an attached static IPv4 address,
and the firewall in `ap-northeast-1`. The firewall limits SSH to the configured
client IPv4 address and allows public HTTP and HTTPS. The application and MCP
ports bind to loopback. PostgreSQL stays on Docker’s private network.

## Pulumi

From this directory, run `npm ci`, then set the local backend and credentials.

```sh
export AWS_PROFILE=minamo
export PULUMI_BACKEND_URL="file://$PWD/.pulumi-state"
export PULUMI_CONFIG_PASSPHRASE_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/investment-bot/pulumi-passphrase"
pulumi stack select tokyo
pulumi preview
```

Keep the passphrase in your password manager or a private file outside the state backup.
Keep a private backup of the ignored `.pulumi-state` directory and
`Pulumi.tokyo.yaml`. The stack configuration requires `awsAccountId`,
`sshCidr` (one IPv4 address with a /32 mask), and `sshPublicKey`.
If your network address changes, update `sshCidr` and run `pulumi up`
after reviewing the preview. The AWS provider refuses credentials from a
different account.

## Public dashboard

`pulumi stack output dashboardUrl` returns the HTTPS URL. The separate Caddy
service uses a publicly trusted Let’s Encrypt IP certificate and renews it
automatically. It forwards dashboard reads and the pause/resume actions over
loopback to the existing login-protected application. The MCP endpoint and
order proposal actions use the SSH tunnel. Public Basic Auth attempts are
limited per client IP. Use a private browser window on shared devices and
close it when finished.

Copy `Caddyfile` and `dashboard.compose.yaml` to the same directory on the
instance. Save the Pulumi `publicIp` output as `DASHBOARD_IP` in that directory’s
`.env`, then run `docker compose -f dashboard.compose.yaml up -d`. Preserve the
proxy’s Docker volumes to retain its ACME account and certificates.

## Website

The server runs this project's Docker Compose stack in `~/investment-bot`.
GitHub Actions deploys dashboard code on pushes to `main`. Keep the runtime `.env`
private; use no build arguments or Pulumi stack outputs for broker credentials.

The GitHub-hosted test job runs the full suite with a disposable PostgreSQL
container. After it passes, a repository-scoped runner on Lightsail with the
`tokyo-dashboard` label rebuilds the dashboard, checks authenticated endpoints,
and restores the previous image if verification fails. The runner connects
outbound to GitHub, so Actions needs no SSH key or inbound firewall exception.
Keep this repository private and give workflow write access only to trusted
maintainers. The runner runs as the instance’s `ubuntu` user, which has Docker
access.

This workflow updates the dashboard container. Apply database migrations,
worker updates, MCP and proxy changes separately. Run infrastructure changes
through Pulumi as described above.

Use the SSH host key already recorded in the private state directory:

```sh
ssh -N -o ExitOnForwardFailure=yes -o UserKnownHostsFile="$PWD/.pulumi-state/known_hosts" \
  -i ~/.ssh/investment-lightsail -L 8767:127.0.0.1:8766 \
  "ubuntu@$(pulumi stack output publicIp)"
```

Open <http://localhost:8767/trading> with the configured dashboard login while
the tunnel is running. Closing the tunnel ends website access from your Mac.

When moving a worker, stop the previous worker before bringing its database
and execution settings online on the new host. Carry over tracked order IDs,
requests, decisions, and audit data; keep new submissions paused until the
broker and transferred records can be reconciled.
