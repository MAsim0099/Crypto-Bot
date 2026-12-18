# Free-server deployment (Oracle Cloud Always Free)

This bot can place real futures orders. The Compose service is opt-in (`live`
profile), and live startup is additionally blocked until `LIVE_TRADING_CONFIRM=YES`
and valid API keys are supplied. Do not expose the dashboard publicly.

## Provisioning

Create an Ubuntu VM in the OCI home region using an Always Free-eligible
Ampere A1 shape. OCI currently lists up to 2 OCPUs and 12 GB RAM as Always Free;
availability depends on region and capacity, and idle instances may be reclaimed.
Review the current OCI limits before provisioning.

Install Docker Engine and the Compose plugin on the VM. Upload the project
without `.env`, `.env.server`, `futures_state`, or `futures_logs`. The Docker
build also excludes these paths. Persistent Docker volumes are created for the
new VM's state and logs; this deployment does not migrate local trade history
or portfolio files.

## Configure and inspect (no trading)

```sh
cp .env.server.example .env.server
chmod 600 .env.server
```

Keep `LIVE_TRADING_CONFIRM=NO` while uploading and inspecting. Build and run the
read-only preflight:

```sh
docker compose build
docker compose run --rm futures-bot doctor
```

The `doctor` command does not submit orders. To launch live trading later, first
ensure the local engine is stopped and the exchange account has been reconciled;
use API keys with only the permissions the bot needs (never withdrawals), then
set `LIVE_TRADING_CONFIRM=YES` in `.env.server` and explicitly start the live
profile:

```sh
docker compose --profile live up -d
```

Monitor with `docker compose --profile live logs -f futures-bot`. Stop live
trading with `docker compose --profile live stop futures-bot`. Keep the VM's
SSH access restricted; the trading dashboard is not exposed by this container.
