# Cloudflare in front of the API (set up 2026-12-17)

Do the steps in order. Steps 1 and 2 change nothing that users see.

No app change and no new build is needed (the app does not pin certificates). The API container already
listens only on the server itself, so nginx is the only way in.

## 1. Server: read the real visitor address (safe to run now)

Without this, the server sees Cloudflare's address for everyone: Anchor's webhooks are rejected and all
users share one rate limit. It only acts on requests that really come from Cloudflare, so it does nothing
until Cloudflare is switched on.

```bash
{ for v in v4 v6; do curl -fsS https://www.cloudflare.com/ips-$v; echo; done | grep -E '^[0-9a-f.:]+/[0-9]+$' | sed 's/.*/set_real_ip_from &;/'; echo 'real_ip_header CF-Connecting-IP;'; } | sudo tee /etc/nginx/conf.d/cloudflare-realip.conf
```

```bash
sudo nginx -t && sudo systemctl reload nginx || sudo rm /etc/nginx/conf.d/cloudflare-realip.conf
```

Expected: `test is successful`. If it is not, the second command removes the file again; send the error.
The list above must show about 20 `set_real_ip_from` lines. If it shows only the last line, the download
failed: remove the file and run it again.

## 2. Cloudflare: prepare (before changing nameservers)

| Setting | Value |
|---|---|
| Add site | `timpbills.com` |
| DNS records | Compare every imported record with your current DNS. Email records (MX, SPF, DKIM, DMARC) matter most |
| API record(s), production and staging | **Proxied** (orange cloud) |
| Website records (Vercel) and email records | **DNS only** (grey cloud) |
| SSL/TLS mode | **Full (strict)**. Never "Flexible" |
| Bot Fight Mode | **Off**. On the free plan it cannot be skipped for chosen paths, so it can block webhooks and the app |
| Under Attack mode | Off |

At the domain registrar, turn **DNSSEC off** first if it is on.

## 3. Switch nameservers at the registrar

Change them to the two Cloudflare gives you. It can take a few hours.

## 4. Check

| Check | Expected |
|---|---|
| `curl -sI https://api.timpbills.com/health` | `200`, and a `server: cloudflare` line |
| Open the app on mobile data, then `sudo tail -n 5 /var/log/nginx/access.log` | your phone's address, not a Cloudflare one |
| Anchor dashboard, webhook **Test** | success |
| `sudo certbot renew --dry-run` | succeeds |

**Undo:** set the API record to DNS only (grey cloud). The nginx file can stay.

## 5. Later, after a day of it working: close the back door

Your server's address is already public, so someone can still reach it directly and skip Cloudflare.
Allow ports 80 and 443 only from Cloudflare's addresses. Do this with care (a wrong firewall rule can
lock you out), so ask for the exact commands when you are ready.

## Unaffected

Calls your server makes (to Anchor, Sogo, VTPass, Paystack) still leave from the server's own address,
so anything you whitelisted with them stays the same.
